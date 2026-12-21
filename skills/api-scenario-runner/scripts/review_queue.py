#!/usr/bin/env python3
"""review_queue — 统一"待人工确认"队列（只读聚合，不做任何决策）。

把分散在各产物中的待人工处理项汇总为一个文件，对应 LoopForge 的 Needs review：
- draft 已知问题（failure_state.json → known_issues[status=draft]）
- 机器候选业务知识（execution_report.candidate_business_knowledge）
- 未确认业务知识条目（business_knowledge.json entries 缺 by/confirmed_by）
- 低置信诊断假设（diagnosis_report.json hypotheses.confidence < 阈值）
- flaky_watch / quarantined 失败簇（execution_report.failure_trend）
- 生成数据取值待确认（场景/报告 step.data_provenance[need_review]）
- 生成数据缺失待补充（execution_report.unresolved_links，needs_input 门禁回执）

输出: review_queue.json + review_queue.md

用法:
    python review_queue.py [--execution-report <r.json>] [--failure-state <s.json>] \
        [--diagnosis-report <d.json>] [--business-knowledge <k.json>] \
        [--scenarios-dir <dir>] \
        [--output <dir>] [--low-confidence 0.6] [--no-markdown]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime, timezone
from typing import Any

import yaml

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("review_queue")

_TYPE_LABEL = {
    "known_issue_draft": "已知问题待确认",
    "business_knowledge_candidate": "业务知识机器候选",
    "business_knowledge_pending": "业务知识待确认",
    "diagnosis_low_confidence": "低置信诊断假设",
    "flaky_cluster": "flaky / 隔离簇待复核",
    "flow_chain_candidate": "业务流程候选链待确认",
    "flow_binding_pending": "流程参数绑定待确认",
    "flow_data_required": "流程深层数据待提供",
    "data_value_pending": "生成数据取值待确认",
    "data_input_required": "生成数据缺失待补充",
}


def _load(path: str | None) -> dict | None:
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError) as exc:
        log.warning("读取失败 %s: %s", path, exc)
        return None


def _load_scenarios(root: str | None) -> list[dict]:
    """读取场景目录（yaml/json，递归）。场景文件是默认产物，取其中的 need_review 留痕。"""
    if not root or not os.path.isdir(root):
        return []
    scenarios: list[dict] = []
    for dirpath, _dirs, names in os.walk(root):
        for name in sorted(names):
            if not name.endswith((".yaml", ".yml", ".json")):
                continue
            path = os.path.join(dirpath, name)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f) if name.endswith(".json") else yaml.safe_load(f)
            except (OSError, ValueError, yaml.YAMLError) as exc:
                log.warning("场景读取失败 %s: %s", path, exc)
                continue
            if isinstance(data, dict):
                data.setdefault("scenario_id", os.path.splitext(name)[0])
                scenarios.append(data)
    return scenarios


def _iter_need_review(execution: dict | None,
                      scenarios: list[dict] | None) -> list[tuple[str, str, dict]]:
    """收集"取值证据不足"的字段（D1/D4）。

    场景文件默认带 data_provenance，执行报告仅在 --data-provenance 时带；
    两处都读并按 (场景, 步骤, 字段, 来源) 去重，避免重复入队。
    """
    blocks: list[tuple[str, str, dict]] = []
    for sc in (execution or {}).get("scenarios") or []:
        if not isinstance(sc, dict):
            continue
        sid = sc.get("scenario_id") or "-"
        for st in sc.get("steps") or []:
            if isinstance(st, dict):
                blocks.extend((sid, st.get("name") or "-", p)
                              for p in st.get("data_provenance") or [])
    for st in (execution or {}).get("steps") or []:
        if isinstance(st, dict):
            blocks.extend(("-", st.get("name") or "-", p)
                          for p in st.get("data_provenance") or [])
    for sc in scenarios or []:
        sid = sc.get("scenario_id") or "-"
        for st in sc.get("steps") or []:
            if isinstance(st, dict):
                blocks.extend((sid, st.get("name") or "-", p)
                              for p in st.get("data_provenance") or [])

    seen: set[tuple] = set()
    result: list[tuple[str, str, dict]] = []
    for sid, step_name, prov in blocks:
        if not isinstance(prov, dict) or not prov.get("need_review"):
            continue
        key = (sid, step_name, prov.get("field"), prov.get("source"))
        if key in seen:
            continue
        seen.add(key)
        result.append((sid, step_name, prov))
    return result


def _add(items: list[dict], type_: str, ref: str, evidence: str,
         action: str, **extra: Any) -> None:
    items.append({
        "type": type_,
        "type_label": _TYPE_LABEL.get(type_, type_),
        "ref": ref,
        "evidence": evidence,
        "suggested_action": action,
        **extra,
    })


def collect(execution: dict | None, state: dict | None,
            diagnosis: dict | None, business_knowledge: dict | None,
            low_confidence: float, flow_plan: dict | None = None,
            scenarios: list[dict] | None = None) -> list[dict]:
    items: list[dict] = []

    # 1) draft 已知问题：需人工决定 publish 还是关闭
    for rec in ((state or {}).get("known_issues") or {}).values():
        if rec.get("status") != "draft":
            continue
        _add(items, "known_issue_draft", rec.get("id") or rec.get("api_id") or "-",
             rec.get("description") or "",
             "确认后 known_issues.py publish，否则关闭/删除",
             api_id=rec.get("api_id"), category=rec.get("category"))

    # 2) 机器候选业务知识：需人工确认后写入知识库
    for c in (execution or {}).get("candidate_business_knowledge") or []:
        _add(items, "business_knowledge_candidate",
             c.get("api_id") or "-", c.get("claim") or "",
             "核实后经 business_knowledge.py add 写入，或忽略",
             scenario_id=c.get("scenario_id"), kind=c.get("kind"))

    # 3) 业务知识待确认条目（缺人工署名）
    for e in (business_knowledge or {}).get("entries") or []:
        if e.get("by") or e.get("confirmed_by"):
            continue
        _add(items, "business_knowledge_pending",
             e.get("api_id") or e.get("id") or "-", e.get("claim") or "",
             "补充 confirmed_by/by 后重新合并，或丢弃",
             field=e.get("field"))

    # 4) 低置信诊断假设
    for item in (diagnosis or {}).get("items") or []:
        for h in item.get("hypotheses") or []:
            conf = h.get("confidence")
            if not isinstance(conf, (int, float)) or conf >= low_confidence:
                continue
            _add(items, "diagnosis_low_confidence",
                 item.get("api_id") or item.get("scenario_id") or "-",
                 f"[{h.get('layer')}] {h.get('hypothesis')} (置信度 {conf})",
                 "人工结合日志 / 验证请求确认根因",
                 scenario_id=item.get("scenario_id"),
                 repro_curl=item.get("repro_curl"))

    # 5) flaky / 隔离簇
    for cl in (execution or {}).get("failure_trend") or []:
        if cl.get("status") not in ("flaky_watch", "quarantined"):
            continue
        _add(items, "flaky_cluster", cl.get("api_id") or "-",
             f"status={cl.get('status')} 连续失败 {cl.get('consecutive_fail', 0)} 次，"
             f"最后分类 {cl.get('last_category') or '-'}",
             "复核是否为环境抖动或真实缺陷，决定恢复/继续隔离")

    # 6) flow 待确认：候选链 / 参数绑定 / 深层数据
    for chain in (flow_plan or {}).get("chains") or []:
        if chain.get("status") == "draft":
            _add(items, "flow_chain_candidate", chain.get("chain_id") or "-",
                 f"来源 {chain.get('order_source') or '-'}，步骤 {len(chain.get('steps') or [])}",
                 "确认顺序与接口后写入 flow_chains.yaml（confirmed: true）再发布",
                 scenario_id=chain.get("scenario_id"),
                 draft_path=chain.get("draft_path"))
        for step in chain.get("steps") or []:
            for b in step.get("param_bindings") or []:
                if b.get("status") != "need_review":
                    continue
                # V2：候选来源清单随待确认项一起展示，人工改选不必反查 registry
                alternatives = [
                    f"{a.get('api_id')}@{a.get('field')}（{a.get('rule')}）"
                    for a in b.get("alternatives") or []
                    if isinstance(a, dict)
                ]
                _add(items, "flow_binding_pending",
                     step.get("api_id") or "-",
                     f"{b.get('target_key')}: {b.get('reason') or '待确认'}"
                     + (f"；备选来源: {' / '.join(alternatives)}" if alternatives else ""),
                     "人工确认参数来源后写入 flow_relations / flow_data，或改 flow_chains",
                     scenario_id=chain.get("scenario_id"),
                     target_key=b.get("target_key"),
                     **({"alternatives": b["alternatives"]} if alternatives else {}))
    for u in (flow_plan or {}).get("user_input_required") or []:
        _add(items, "flow_data_required", u.get("key") or "-",
             u.get("question") or "",
             "在 flow_data.yaml 的 values 中补充后重跑",
             api_id=u.get("api_id"), target_key=u.get("target_key"),
             blocking=u.get("blocking"))

    # 7) 生成数据取值待确认（D1/D4）：源码/业务证据不足的值必须人工收口，
    # 否则"猜出来的值"会一路走到 passed，与"每个值都能回答为什么"相违背。
    for sid, step_name, prov in _iter_need_review(execution, scenarios):
        _add(items, "data_value_pending", f"{sid}/{step_name}",
             f"字段 {prov.get('field') or '-'} 取值来源 {prov.get('source') or '-'}，"
             "缺失可判定证据（need_review）",
             "人工确认取值：补 business_knowledge 的 data_constraint、补枚举状态机证据，"
             "或关闭 --data-contract 恢复历史取值",
             scenario_id=sid, step=step_name, field=prov.get("field"),
             source=prov.get("source"), guessed=prov.get("guessed"))

    # 8) 生成数据缺失待补充（D6/D8）：外键/必需入参无可信来源时该步不发请求，
    # 需人工补数（input_key）后重跑；这是"不回退默认值"的执行期回执。
    _seen_inputs: set[tuple] = set()
    for link in (execution or {}).get("unresolved_links") or []:
        if not isinstance(link, dict):
            continue
        key = (link.get("scenario_id"), link.get("step_name"), link.get("input_key"))
        if key in _seen_inputs:
            continue
        _seen_inputs.add(key)
        _add(items, "data_input_required",
             f"{link.get('scenario_id') or '-'}/{link.get('step_name') or '-'}",
             f"input_key={link.get('input_key') or '-'}（{link.get('note') or '缺少可信来源'}）",
             "补充该 input_key 的真实数据（flow_data.yaml values 或测试数据夹具）后重跑",
             scenario_id=link.get("scenario_id"), step=link.get("step_name"),
             api_id=link.get("api_id"), input_key=link.get("input_key"),
             blocking=True)
    return items


def render_markdown(result: dict) -> str:
    counts = result.get("counts") or {}
    lines = [
        "# 待人工确认队列",
        "",
        f"> 生成时间：{result.get('generated_at', '')}",
        f"> 待办总数：{result.get('total', 0)}",
        "",
        "## 按类型统计",
        "",
        "| 类型 | 数量 |",
        "|------|------|",
    ]
    for t, cnt in counts.items():
        lines.append(f"| {_TYPE_LABEL.get(t, t)} | {cnt} |")
    if not counts:
        lines.append("| （无） | 0 |")
    lines += ["", "## 明细", ""]
    if not result.get("items"):
        lines.append("> 无待人工确认项。")
        return "\n".join(lines) + "\n"
    lines += ["| # | 类型 | 对象 | 证据 | 建议动作 |",
              "|---|------|------|------|----------|"]
    for i, it in enumerate(result["items"], 1):
        ev = (it.get("evidence") or "").replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {i} | {it.get('type_label')} | `{it.get('ref')}` | {ev} | "
                     f"{it.get('suggested_action')} |")
    return "\n".join(lines) + "\n"


def build(execution: dict | None, state: dict | None, diagnosis: dict | None,
          business_knowledge: dict | None, low_confidence: float,
          flow_plan: dict | None = None,
          scenarios: list[dict] | None = None) -> dict:
    items = collect(execution, state, diagnosis, business_knowledge, low_confidence,
                    flow_plan, scenarios)
    counts: dict[str, int] = {}
    for it in items:
        counts[it["type"]] = counts.get(it["type"], 0) + 1
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total": len(items),
        "counts": counts,
        "items": items,
        "note": "只读聚合，不自动决策；确认动作仍走既有 CLI（known_issues.py / business_knowledge.py）",
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="统一待人工确认队列（只读）")
    ap.add_argument("--execution-report", default=None)
    ap.add_argument("--failure-state", default=None)
    ap.add_argument("--diagnosis-report", default=None)
    ap.add_argument("--business-knowledge", default=None)
    ap.add_argument("--flow-plan", default=None, help="modeler flow_plan.json（flow 待确认项）")
    ap.add_argument("--scenarios-dir", default=None,
                    help="modeler 场景目录（取 step.data_provenance 的 need_review 项）")
    ap.add_argument("--output", default=None)
    ap.add_argument("--low-confidence", type=float, default=0.6)
    ap.add_argument("--no-markdown", action="store_true")
    args = ap.parse_args()

    result = build(
        _load(args.execution_report), _load(args.failure_state),
        _load(args.diagnosis_report), _load(args.business_knowledge),
        args.low_confidence, _load(args.flow_plan), _load_scenarios(args.scenarios_dir))
    if args.output:
        out_dir = args.output
    elif args.execution_report:
        out_dir = os.path.dirname(os.path.abspath(args.execution_report))
    else:
        out_dir = "."
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "review_queue.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    if not args.no_markdown:
        with open(os.path.join(out_dir, "review_queue.md"), "w", encoding="utf-8") as f:
            f.write(render_markdown(result))
    log.info("待人工确认队列：%d 项 -> %s", result["total"], out_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
