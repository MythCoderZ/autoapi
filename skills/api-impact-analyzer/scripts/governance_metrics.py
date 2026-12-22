#!/usr/bin/env python3
"""governance_metrics — 链路证据治理指标。

对应 assurance 模式的 5 个 QA 指标，全部从已有产物计算，不引入新依赖：
  - unverified_claims / unverified_ratio   未验证断言的数量与占比
  - unsupported_promotions                 无外部检查却被判为 supported 的边数（目标 0）
  - evidence_missing_blocks                高置信（>=0.9）但仍 unverified 的边数（目标 0）
  - verdict_reversals / ratio              静态置信 >=0.7 却被探针推翻的边数
  - traceable_verdicts / ratio             已判定边中带可追溯检查记录的占比
  - receipt_recoverable                    回执是否完整（输入 hash + 规则版本 + 检查项）

用法:
  python governance_metrics.py --odg <odg.json> [--probe <probe_report.json>]
      [--receipt <odg_receipt.json>] [--out <governance_metrics.json>] [--strict]

--strict: 存在 unsupported promotion 或 evidence missing 时返回 1（可接 CI 门禁）。
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

log = logging.getLogger("governance_metrics")

HIGH_CONFIDENCE = 0.9
REVERSAL_CONFIDENCE = 0.7
# L2：字符串置信度的语义映射。历史产物里 confidence 可能是 high/medium/low，
# 直接降为 0.0 会让这类边永不计入 evidence_missing（高置信未验证边）。
_CONFIDENCE_LABELS = {
    "high": 0.9,
    "medium": 0.6,
    "low": 0.3,
}
_PROBE_TO_STATE = {
    "verified": "supported",
    "rejected": "rejected",
    "flaky_probe": "flaky",
    "unverified": "unverified",
}


def _load(path: str) -> dict:
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def _as_float(value: object, default: float = 0.0) -> float:
    """数值兼容：confidence 历史上既有 0.7 也有 "medium" 等字符串写法。

    L2：字符串按 high=0.9 / medium=0.6 / low=0.3 映射（此前统一降为 0.0，
    导致这类高置信边永不计入 evidence_missing，指标失真）；未知字符串/异常
    仍降级为 default，避免 float() 抛 ValueError 让指标计算整体崩溃。
    """
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        label = _CONFIDENCE_LABELS.get(value.strip().lower())
        if label is not None:
            return label
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _edge_rows(odg: dict, probe: dict | None) -> list[dict]:
    """归一化每条边的 verdict；旧版 odg 无 state 时用 probe_report 回填。"""
    probe_map = {}
    if probe:
        for r in probe.get("edges", []):
            probe_map[(r.get("from"), r.get("to"))] = r

    rows = []
    for e in odg.get("edges", []):
        state = e.get("state")
        verifier = e.get("verifier")
        has_record = bool(e.get("verification") or e.get("exec_success_rate") is not None)
        if not state:
            r = probe_map.get((e.get("from"), e.get("to")))
            state = _PROBE_TO_STATE.get((r or {}).get("status", ""), "unverified")
            if r:
                verifier = "probe"
                has_record = True
        rows.append({
            "edge": e,
            "state": state,
            "prior": _as_float(e.get("confidence", 0)),
            "verifier": verifier,
            "has_record": has_record,
        })
    return rows


def compute(odg: dict, probe: dict | None, receipt: dict | None) -> dict:
    rows = _edge_rows(odg, probe)
    total = len(rows)

    counts: dict[str, int] = {}
    for r in rows:
        counts[r["state"]] = counts.get(r["state"], 0) + 1

    supported = [r for r in rows if r["state"] == "supported"]
    unsupported = [r for r in supported if not r["verifier"] or not r["has_record"]]
    evidence_missing = [r for r in rows
                        if r["state"] == "unverified" and r["prior"] >= HIGH_CONFIDENCE]
    reversals = [r for r in rows
                 if r["state"] == "rejected" and r["prior"] >= REVERSAL_CONFIDENCE]
    decided = [r for r in rows if r["state"] != "unverified"]
    traceable = [r for r in decided if r["verifier"] and r["has_record"]]

    receipt_ok = bool(receipt and receipt.get("recoverable"))
    if receipt_ok and receipt.get("inputs"):
        receipt_ok = all(
            Path(v.get("path", "")).is_file()
            for v in receipt["inputs"].values()
            if isinstance(v, dict) and v.get("path")
        )

    def _ratio(n: int, d: int) -> float:
        return round(n / d, 4) if d else 0.0

    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "total_edges": total,
        "state_counts": counts,
        "metrics": {
            "unverified_claims": counts.get("unverified", 0),
            "unverified_ratio": _ratio(counts.get("unverified", 0), total),
            "unsupported_promotions": len(unsupported),
            "evidence_missing_blocks": len(evidence_missing),
            "verdict_reversals": len(reversals),
            "verdict_reversal_ratio": _ratio(len(reversals), len(decided)),
            "traceable_verdicts": len(traceable),
            "traceable_verdict_ratio": _ratio(len(traceable), len(decided)),
            "receipt_recoverable": receipt_ok,
        },
        "violations": {
            "unsupported_promotions": [
                f"{r['edge'].get('from')} → {r['edge'].get('to')}" for r in unsupported],
            "evidence_missing": [
                f"{r['edge'].get('from')} → {r['edge'].get('to')} (conf={r['prior']})"
                for r in evidence_missing],
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="链路证据治理指标")
    ap.add_argument("--odg", required=True)
    ap.add_argument("--probe", default=None, help="probe_report.json（可选）")
    ap.add_argument("--receipt", default=None,
                    help="odg_receipt.json（默认取 odg 同目录）")
    ap.add_argument("--out", default=None,
                    help="输出路径（默认 odg 同目录 governance_metrics.json）")
    ap.add_argument("--strict", action="store_true",
                    help="存在 unsupported promotion / evidence missing 时返回 1")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    odg = _load(args.odg)
    probe = _load(args.probe) if args.probe else None
    odg_dir = Path(args.odg).resolve().parent
    receipt_path = args.receipt or str(odg_dir / "odg_receipt.json")
    receipt = _load(receipt_path) if Path(receipt_path).is_file() else None

    result = compute(odg, probe, receipt)
    result["source"] = {"odg": args.odg, "probe": args.probe, "receipt": receipt_path}

    out = Path(args.out) if args.out else odg_dir / "governance_metrics.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    m = result["metrics"]
    log.info("edges=%s  states=%s", result["total_edges"], result["state_counts"])
    log.info("unverified          %s (%s)", m["unverified_claims"], f"{m['unverified_ratio']:.1%}")
    log.info("unsupported promote %s   (target 0)", m["unsupported_promotions"])
    log.info("evidence missing    %s   (target 0)", m["evidence_missing_blocks"])
    log.info("verdict reversals   %s (%s)", m["verdict_reversals"], f"{m['verdict_reversal_ratio']:.1%}")
    log.info("traceable verdicts  %s (%s)", m["traceable_verdicts"], f"{m['traceable_verdict_ratio']:.1%}")
    log.info("receipt recoverable %s", m["receipt_recoverable"])
    log.info("→ %s", out)

    if args.strict and (m["unsupported_promotions"] or m["evidence_missing_blocks"]):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
