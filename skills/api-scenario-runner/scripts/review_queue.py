#!/usr/bin/env python3
"""review_queue — 统一"待人工确认"队列（只读聚合，不做任何决策）。

把分散在各产物中的待人工处理项汇总为一个文件，对应 LoopForge 的 Needs review：
- draft 已知问题（failure_state.json → known_issues[status=draft]）
- 机器候选业务知识（execution_report.candidate_business_knowledge）
- 未确认业务知识条目（business_knowledge.json entries 缺 by/confirmed_by）
- 低置信诊断假设（diagnosis_report.json hypotheses.confidence < 阈值）
- flaky_watch / quarantined 失败簇（execution_report.failure_trend）

输出: review_queue.json + review_queue.md

用法:
    python review_queue.py [--execution-report <r.json>] [--failure-state <s.json>] \
        [--diagnosis-report <d.json>] [--business-knowledge <k.json>] \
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
            low_confidence: float, flow_plan: dict | None = None) -> list[dict]:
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
                _add(items, "flow_binding_pending",
                     step.get("api_id") or "-",
                     f"{b.get('target_key')}: {b.get('reason') or '待确认'}",
                     "人工确认参数来源后写入 flow_relations / flow_data，或改 flow_chains",
                     scenario_id=chain.get("scenario_id"),
                     target_key=b.get("target_key"))
    for u in (flow_plan or {}).get("user_input_required") or []:
        _add(items, "flow_data_required", u.get("key") or "-",
             u.get("question") or "",
             "在 flow_data.yaml 的 values 中补充后重跑",
             api_id=u.get("api_id"), target_key=u.get("target_key"),
             blocking=u.get("blocking"))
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
          flow_plan: dict | None = None) -> dict:
    items = collect(execution, state, diagnosis, business_knowledge, low_confidence,
                    flow_plan)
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
    ap.add_argument("--output", default=None)
    ap.add_argument("--low-confidence", type=float, default=0.6)
    ap.add_argument("--no-markdown", action="store_true")
    args = ap.parse_args()

    result = build(
        _load(args.execution_report), _load(args.failure_state),
        _load(args.diagnosis_report), _load(args.business_knowledge),
        args.low_confidence, _load(args.flow_plan))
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
