#!/usr/bin/env python3
"""business_knowledge — 人工确认业务知识沉淀层。

允许 QA / 开发将对接口的人工结论沉淀为 `business_knowledge.json`，在
api-interface-detector 构建 registry 时按 **人工确认 > 源码推断 > 机器反馈**
优先级合并，且不改写静态先验 confidence 数值（用 source 字段区分证据来源）。

文件格式（business_knowledge.json）:
{
  "version": 1,
  "entries": [
    {
      "api_id": "GET /system/user/{userId}",
      "kind": "behavior_correction",     # 或 "override"/"note"/"conflict_mark"
      "field": "auth_required",          # 目标字段（点分路径）
      "value": false,
      "claim": "该接口实际允许匿名访问（登录页公开查询）",
      "layer": "eligibility",            # 可选：eligibility/ordering/runtime
      "by": "QA-张三",
      "reason": "manual_test_2026-12",
      "timestamp": "2026-12-07T15:00:00"
    }
  ]
}

`layer`（A4，可选）把人工规则按业务语义分层，避免把「准入」和「排序」混成一条：
- eligibility 资格过滤：候选对象能否进入业务链路（前置校验、状态门槛、黑白名单）
- ordering    候选排序：谁先被处理；可附 8 列排序细则 `sort_detail`
  （顺序字段 / 排序方向 / 空值处理 / 并列键 / 来源比较器 / 后置过滤 / 终止条件 / 备注）
- runtime     运行时控制：限额、去重、并发锁、下游调用与失败回滚

不填 `layer` 的旧条目行为完全不变（Markdown 渲染与 registry 内容均与历史一致）。

用法:
    python business_knowledge.py add --api-id "GET /system/user/{userId}" \
        --field auth_required --value false --claim "..." --by "QA-张三" \
        --kb <path> [--force]
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("business_knowledge")

# 证据优先级：人工确认 > 源码推断 > 机器反馈
_PRIORITY = {"human_confirmed": 3, "inference": 2, "wilson": 1, "fact": 2, "execution": 1}

_KIND_ORDER = {"override": 3, "behavior_correction": 3, "note": 2, "conflict_mark": 2,
               # D7：业务数据契约（源码表达不了的"金额≥0.01""时间不早于今天"等）
               "data_constraint": 3}

# A4：规则分层（资格过滤 / 候选排序 / 运行时控制）；不填时按旧格式渲染
_LAYERS = {
    "eligibility": "资格过滤",
    "ordering": "候选排序",
    "runtime": "运行时控制",
}
_LAYER_ORDER = ("eligibility", "ordering", "runtime")
# 排序规则的 8 列细则（key, 展示名）
_SORT_COLUMNS = (
    ("field", "顺序字段"), ("direction", "排序方向"), ("nulls", "空值处理"),
    ("tiebreaker", "并列键"), ("source", "来源比较器"), ("post_filter", "后置过滤"),
    ("stop_condition", "终止条件"), ("note", "备注"),
)


def load(path: str | None) -> dict[str, Any]:
    """加载知识库；不存在返回空模板且不报错。"""
    if not path:
        return _empty()
    p = Path(path)
    if not p.exists():
        return _empty()
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return _empty()
        data.setdefault("version", 1)
        data.setdefault("entries", [])
        return data
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("business_knowledge 读取失败，按空模板处理: %s", exc)
        return _empty()


def _empty() -> dict[str, Any]:
    return {"version": 1, "entries": []}


def _api_id_of(iface: dict) -> str:
    return iface.get("id") or f"{iface.get('method', 'GET')} {iface.get('full_path') or iface.get('path', '')}"


def _set_field(obj: dict, field: str, value: Any) -> bool:
    """按点分路径写入字段；支持 request.fields、response.status_codes 等。"""
    parts = [p for p in field.split(".") if p]
    if not parts:
        return False
    cur = obj
    for p in parts[:-1]:
        nxt = cur.get(p)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[p] = nxt
        cur = nxt
    cur[parts[-1]] = value
    return True


def apply(registry: dict, bk: dict) -> dict:
    """将人工确认知识库合并进 registry。

    优先级：人工确认 > 源码推断 > 机器反馈。
    不改写 confidence；用 `source=human_confirmed` 区分。
    冲突时两者保留，接口下打 `knowledge_conflicts` 标注「存疑」。
    """
    entries = bk.get("entries", []) or []
    if not entries:
        return registry
    issues = _layer_issues(entries)
    if issues:
        registry.setdefault("business_knowledge_layer_issues", []).extend(issues)
        for it in issues:
            log.warning("知识库分层问题: %s | %s", it.get("api_id"), it.get("issue"))

    interfaces = registry.setdefault("interfaces", [])
    by_api: dict[str, list[dict]] = {}
    for entry in entries:
        api_id = entry.get("api_id", "")
        if api_id:
            by_api.setdefault(api_id, []).append(entry)

    applied = 0
    conflicts = 0
    for iface in interfaces:
        iid = _api_id_of(iface)
        entry_list = by_api.get(iid, [])
        if not entry_list:
            continue
        iface.setdefault("source", None)
        # 标记人工确认来源（不改写已有 inference confidence）
        iface["source"] = "human_confirmed"
        iface.setdefault("human_confirmations", [])

        for entry in entry_list:
            kind = entry.get("kind", "override")
            field = entry.get("field")
            # D7：data_constraint 描述的是"测试数据的业务合法性"，不是接口字段覆盖，
            # 因此不写回接口字段，单独收集供 modeler 取值时优先采用。
            if kind == "data_constraint":
                iface.setdefault("data_constraints", []).append({
                    "field": field or "",
                    "value": entry.get("value"),
                    "claim": entry.get("claim", ""),
                    "by": entry.get("by", ""),
                    "reason": entry.get("reason", ""),
                    "timestamp": entry.get("timestamp", ""),
                })
                applied += 1
                continue
            if field:
                _set_field(iface, field, entry.get("value"))
                applied += 1
            record = {
                "kind": kind,
                "field": field,
                "claim": entry.get("claim", ""),
                "by": entry.get("by", ""),
                "reason": entry.get("reason", ""),
                "timestamp": entry.get("timestamp", ""),
            }
            # A4：只有显式分层时才写 layer/sort_detail，旧知识库产物字节级不变
            if entry.get("layer"):
                record["layer"] = entry["layer"]
            if entry.get("sort_detail"):
                record["sort_detail"] = entry["sort_detail"]
            iface["human_confirmations"].append(record)
            # 标注存疑：该接口同时存在源码推断证据 + 人工纠正
            if kind in ("behavior_correction", "override") and _has_inference_evidence(iface):
                iface.setdefault("knowledge_conflicts", [])
                iface["knowledge_conflicts"].append({
                    "field": field,
                    "note": "存疑：人工确认与源码推断并存，未静默丢弃源码事实",
                })
                conflicts += 1

    if applied or conflicts:
        registry["business_knowledge_applied"] = applied
        registry["business_knowledge_conflicts"] = conflicts
        registry.setdefault("changelog", [])
        registry["changelog"].append({
            "ts": datetime.now(timezone.utc).isoformat(),
            "action": "business_knowledge_merge",
            "applied": applied,
            "conflicts": conflicts,
            "note": "人工确认 > 源码推断 > 机器反馈；confidence 未改写",
        })
        log.info("business_knowledge 合并: 应用 %d 条, 冲突标注 %d 条", applied, conflicts)
    return registry


def _layer_issues(entries: list[dict]) -> list[dict]:
    """A4 分层合法性检查：未知 layer、非 ordering 却带排序细则。

    只记录问题，不丢弃条目、不改 value —— 与「冲突不静默选边」保持一致。
    """
    issues: list[dict] = []
    for e in entries:
        layer = e.get("layer")
        api_id = e.get("api_id", "?")
        if layer and layer not in _LAYERS:
            issues.append({"api_id": api_id, "issue": f"未知 layer '{layer}'，按未分层渲染"})
        if e.get("sort_detail") and layer != "ordering":
            issues.append({"api_id": api_id,
                           "issue": "sort_detail 仅对 layer=ordering 生效，当前未生效"})
        if e.get("sort_detail") and not isinstance(e["sort_detail"], dict):
            issues.append({"api_id": api_id, "issue": "sort_detail 必须是对象"})
    return issues


def _has_inference_evidence(iface: dict) -> bool:
    """接口是否带有源码推断证据（inference/fact），用于判断是否构成冲突。"""
    kind = iface.get("evidence_kind")
    if kind in ("fact", "inference", "plan"):
        return True
    return False


def _render_entry(e: dict) -> list[str]:
    """单条知识条目的 Markdown 渲染（旧格式与分层格式共用）。"""
    lines = [f"- **{e.get('api_id', '?')}** `{e.get('kind', 'note')}` "
             f"`{e.get('field', '')}` = `{e.get('value', '')}`"]
    if e.get("claim"):
        lines.append(f"    - 说明: {e['claim']}")
    if e.get("by"):
        lines.append(f"    - 确认人: {e['by']} ({e.get('reason', '')})")
    detail = e.get("sort_detail") or {}
    if isinstance(detail, dict) and detail and e.get("layer") == "ordering":
        parts = [f"{label}={detail[key]}" for key, label in _SORT_COLUMNS if detail.get(key)]
        if parts:
            lines.append(f"    - 排序细则: {'；'.join(parts)}")
    return lines


def render_markdown(registry: dict, bk: dict) -> str:
    """生成「人工确认业务知识」章节，供 api_knowledge_base.md 追加。

    A4：任一条目带 layer 时按 资格过滤 / 候选排序 / 运行时控制 分组渲染；
    全部不带 layer 时输出与历史版本完全一致。
    """
    entries = bk.get("entries", []) or []
    if not entries:
        return ""
    lines = ["\n## 人工确认业务知识\n"]
    lines.append("> 来源：人工沉淀，优先级高于源码推断。不修改静态先验 confidence。\n")
    if not any(e.get("layer") for e in entries):
        for e in entries:
            lines.extend(_render_entry(e))
        return "\n".join(lines)

    groups: dict[str, list[dict]] = {code: [] for code in _LAYER_ORDER}
    unlayered: list[dict] = []
    for e in entries:
        layer = e.get("layer")
        (groups[layer] if layer in groups else unlayered).append(e)
    for code in _LAYER_ORDER:
        if not groups[code]:
            continue
        lines.append(f"\n### {_LAYERS[code]}（{code}）\n")
        for e in groups[code]:
            lines.extend(_render_entry(e))
    if unlayered:
        lines.append("\n### 未分层\n")
        for e in unlayered:
            lines.extend(_render_entry(e))
    return "\n".join(lines)


def cmd_add(args: argparse.Namespace) -> int:
    """CLI add 子命令：追加一条人工确认条目。"""
    p = Path(args.kb) if args.kb else Path("business_knowledge.json")
    data = load(str(p)) if p.exists() else _empty()
    entry = {
        "api_id": args.api_id,
        "kind": args.kind,
        "field": args.field,
        "value": _coerce_value(args.value),
        "claim": args.claim or "",
        "by": args.by or "",
        "reason": args.reason or "",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if args.layer:
        entry["layer"] = args.layer
    if args.sort_spec:
        try:
            entry["sort_detail"] = json.loads(args.sort_spec)
        except ValueError:
            log.error("--sort-spec 不是合法 JSON: %s", args.sort_spec)
            return 2
    # 幂等：同 api_id+field+value 去重（除非 --force）
    exists = any(
        e.get("api_id") == entry["api_id"] and e.get("field") == entry["field"]
        and e.get("value") == entry["value"]
        for e in data.get("entries", [])
    )
    if exists and not args.force:
        log.info("已存在相同条目（--force 可覆盖）: %s %s=%s", entry["api_id"], entry["field"], entry["value"])
        return 0
    if exists and args.force:
        data["entries"] = [e for e in data["entries"]
                           if not (e.get("api_id") == entry["api_id"] and e.get("field") == entry["field"])]
    data.setdefault("entries", []).append(entry)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    log.info("已追加人工确认条目 → %s (共 %d 条)", p, len(data["entries"]))
    return 0


def _coerce_value(raw: str) -> Any:
    raw = raw.strip()
    if raw.lower() in ("true", "false"):
        return raw.lower() == "true"
    if raw.isdigit():
        return int(raw)
    try:
        return float(raw)
    except ValueError:
        return raw


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="人工确认业务知识沉淀层")
    sub = ap.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add", help="追加一条人工确认条目")
    add.add_argument("--api-id", required=True, help="接口 id，如 GET /system/user/{userId}")
    add.add_argument("--kind", default="behavior_correction",
                     choices=["behavior_correction", "override", "note", "conflict_mark",
                              "data_constraint"])
    add.add_argument("--field", required=True, help="目标字段（点分路径），如 auth_required")
    add.add_argument("--value", required=True, help="字段值（true/false/数字/字符串）")
    add.add_argument("--claim", default=None, help="人工结论说明")
    add.add_argument("--by", default=None, help="确认人")
    add.add_argument("--reason", default=None, help="确认依据/来源")
    add.add_argument("--layer", default=None,
                     choices=["eligibility", "ordering", "runtime"],
                     help="A4 规则分层：资格过滤 / 候选排序 / 运行时控制（可选）")
    add.add_argument("--sort-spec", default=None,
                     help="ordering 层的 8 列排序细则（JSON），如 "
                          "'{\"field\":\"create_time\",\"direction\":\"desc\",\"nulls\":\"last\"}'")
    add.add_argument("--kb", default=None, help="知识库文件路径（默认 business_knowledge.json）")
    add.add_argument("--force", action="store_true", help="覆盖同 api_id+field 已有条目")
    args = ap.parse_args(argv)
    if args.cmd == "add":
        return cmd_add(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
