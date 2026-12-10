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
      "by": "QA-张三",
      "reason": "manual_test_2026-12",
      "timestamp": "2026-12-07T15:00:00"
    }
  ]
}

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

_KIND_ORDER = {"override": 3, "behavior_correction": 3, "note": 2, "conflict_mark": 2}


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
            if field:
                _set_field(iface, field, entry.get("value"))
                applied += 1
            iface["human_confirmations"].append({
                "kind": kind,
                "field": field,
                "claim": entry.get("claim", ""),
                "by": entry.get("by", ""),
                "reason": entry.get("reason", ""),
                "timestamp": entry.get("timestamp", ""),
            })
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


def _has_inference_evidence(iface: dict) -> bool:
    """接口是否带有源码推断证据（inference/fact），用于判断是否构成冲突。"""
    kind = iface.get("evidence_kind")
    if kind in ("fact", "inference", "plan"):
        return True
    return False


def render_markdown(registry: dict, bk: dict) -> str:
    """生成「人工确认业务知识」章节，供 api_knowledge_base.md 追加。"""
    entries = bk.get("entries", []) or []
    if not entries:
        return ""
    lines = ["\n## 人工确认业务知识\n"]
    lines.append("> 来源：人工沉淀，优先级高于源码推断。不修改静态先验 confidence。\n")
    for e in entries:
        lines.append(f"- **{e.get('api_id', '?')}** `{e.get('kind', 'note')}` "
                     f"`{e.get('field', '')}` = `{e.get('value', '')}`")
        if e.get("claim"):
            lines.append(f"    - 说明: {e['claim']}")
        if e.get("by"):
            lines.append(f"    - 确认人: {e['by']} ({e.get('reason', '')})")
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
                     choices=["behavior_correction", "override", "note", "conflict_mark"])
    add.add_argument("--field", required=True, help="目标字段（点分路径），如 auth_required")
    add.add_argument("--value", required=True, help="字段值（true/false/数字/字符串）")
    add.add_argument("--claim", default=None, help="人工结论说明")
    add.add_argument("--by", default=None, help="确认人")
    add.add_argument("--reason", default=None, help="确认依据/来源")
    add.add_argument("--kb", default=None, help="知识库文件路径（默认 business_knowledge.json）")
    add.add_argument("--force", action="store_true", help="覆盖同 api_id+field 已有条目")
    args = ap.parse_args(argv)
    if args.cmd == "add":
        return cmd_add(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
