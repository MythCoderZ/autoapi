#!/usr/bin/env python3
"""health_scorer — API 综合健康评分（100 分制 5 层加权）。

聚合 execution_report + coverage_report + governance_metrics，输出：
- 功能 30 / 性能 20 / 证据可信度 20 / 稳定性 15 / 契约 15 = 100
  （安全层替换为证据可信度层，安全由专项工具负责）
- 5 级等级：优秀 90+ / 良好 80+ / 一般 60+ / 较差 40+ / 危险 <40
- P0/P1/P2 问题清单

输出: health_score.json + health_report.md

用法:
    python health_scorer.py --execution-report <r.json> [--coverage-report <c.json>] \
        [--governance-metrics <g.json>] [--output <dir>] [--no-markdown]
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("health_scorer")

# 5 层权重（安全层替换为证据可信度层）
WEIGHTS = {
    "functional": 30,
    "performance": 20,
    "evidence": 20,
    "stability": 15,
    "contract": 15,
}
PERF_P95_THRESHOLD_MS = 2000  # P95 超过则性能层扣分


def _load(path: str | None) -> dict | None:
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("读取 %s 失败: %s", path, exc)
        return None


def _score_functional(execution: dict | None) -> tuple[float, list[dict]]:
    """功能层：场景通过率 + 缺陷惩罚。返回 0-1 归一化分。"""
    issues = []
    if not execution:
        return 0.5, [{"level": "P2", "layer": "functional", "msg": "无 execution_report，功能层取中性分"}]
    total = execution.get("total_scenarios", 0) or 0
    passed = execution.get("passed_scenarios", 0) or 0
    defects = execution.get("defect_scenarios", 0) or 0
    failed = execution.get("failed_scenarios", 0) or 0
    if total == 0:
        return 0.5, [{"level": "P2", "layer": "functional", "msg": "无场景，功能层取中性分"}]
    pass_rate = passed / total
    # 缺陷额外惩罚：每个 real_bug 场景扣 0.05（最多扣到 0）
    penalty = min(defects * 0.05, pass_rate)
    score = max(0.0, pass_rate - penalty)
    if defects > 0:
        issues.append({"level": "P0", "layer": "functional", "msg": f"{defects} 个场景存在真实缺陷(real_bug)"})
    if failed > 0:
        issues.append({"level": "P1", "layer": "functional", "msg": f"{failed} 个场景执行失败"})
    return score, issues


def _score_performance(execution: dict | None) -> tuple[float, list[dict]]:
    """性能层：基于 step 耗时 P95（无数据取中性分）。"""
    issues = []
    if not execution:
        return 0.5, [{"level": "P2", "layer": "performance", "msg": "无 execution_report，性能层取中性分"}]
    durations = []
    for sc in execution.get("scenarios", []) or []:
        d = sc.get("duration_ms")
        if isinstance(d, (int, float)) and d > 0:
            durations.append(d)
    if not durations:
        return 0.5, [{"level": "P2", "layer": "performance", "msg": "无耗时数据，性能层取中性分"}]
    durations.sort()
    idx = min(len(durations) - 1, int(round(0.95 * (len(durations) - 1))))
    p95 = durations[idx]
    if p95 <= PERF_P95_THRESHOLD_MS:
        score = 1.0
    else:
        # 超阈值线性衰减，2x 阈值归零
        score = max(0.0, 1.0 - (p95 - PERF_P95_THRESHOLD_MS) / PERF_P95_THRESHOLD_MS)
        issues.append({"level": "P1", "layer": "performance",
                       "msg": f"场景耗时 P95={p95}ms 超过阈值 {PERF_P95_THRESHOLD_MS}ms"})
    return score, issues


def _score_evidence(governance: dict | None) -> tuple[float, list[dict]]:
    """证据可信度层（替换安全层）：基于 governance_metrics 的 unverified_ratio / reversal_ratio。"""
    issues = []
    if not governance:
        return 0.5, [{"level": "P2", "layer": "evidence", "msg": "无 governance_metrics，证据层取中性分"}]
    m = governance.get("metrics", {}) or {}
    unverified = m.get("unverified_ratio", 0.0) or 0.0
    reversal = m.get("verdict_reversal_ratio", 0.0) or 0.0
    traceable = m.get("traceable_verdict_ratio", 1.0)
    if traceable is None:
        traceable = 1.0
    # 证据层 = 可追溯率 - 未验证率 - 反转率（下限 0）
    score = max(0.0, traceable - unverified - reversal)
    if unverified > 0.2:
        issues.append({"level": "P1", "layer": "evidence", "msg": f"未验证断言占比 {unverified:.0%} 偏高"})
    if reversal > 0.1:
        issues.append({"level": "P1", "layer": "evidence", "msg": f"判定反转率 {reversal:.0%} 偏高"})
    return score, issues


def _score_stability(execution: dict | None) -> tuple[float, list[dict]]:
    """稳定性层：step 通过率 + 自愈/重试情况。"""
    issues = []
    if not execution:
        return 0.5, [{"level": "P2", "layer": "stability", "msg": "无 execution_report，稳定性层取中性分"}]
    total = execution.get("total_steps", 0) or 0
    passed = execution.get("passed_steps", 0) or 0
    if total == 0:
        return 0.5, [{"level": "P2", "layer": "stability", "msg": "无 step，稳定性层取中性分"}]
    score = passed / total
    error_steps = execution.get("error_steps", 0) or 0
    if error_steps > 0:
        issues.append({"level": "P1", "layer": "stability", "msg": f"{error_steps} 个 step 执行错误"})
    return score, issues


def _score_contract(coverage: dict | None) -> tuple[float, list[dict]]:
    """契约层：覆盖率（优先 passed_coverage，回退 coverage_rate）。

    engine_runner 产出的 passed_coverage 是对象（含 coverage_rate），旧版报告
    可能是裸数值，两种形态都要兼容，避免把 dict 当数值比较导致崩溃。
    """
    issues = []
    if not coverage:
        return 0.5, [{"level": "P2", "layer": "contract", "msg": "无 coverage_report，契约层取中性分"}]
    rate = coverage.get("passed_coverage")
    if isinstance(rate, dict):
        rate = rate.get("coverage_rate")
    if rate is None:
        rate = coverage.get("coverage_rate", 0.0) or 0.0
    try:
        rate = float(rate)
    except (TypeError, ValueError):
        rate = 0.0
    if rate < 0.8:
        issues.append({"level": "P1", "layer": "contract", "msg": f"接口通过覆盖率 {rate:.0%} 低于 80%"})
    return rate, issues


def _grade(score: float) -> str:
    if score >= 90:
        return "优秀"
    if score >= 80:
        return "良好"
    if score >= 60:
        return "一般"
    if score >= 40:
        return "较差"
    return "危险"


def compute(execution: dict | None, coverage: dict | None, governance: dict | None) -> dict:
    layers = {}
    all_issues: list[dict] = []
    for name, fn in (
        ("functional", _score_functional),
        ("performance", _score_performance),
        ("evidence", _score_evidence),
        ("stability", _score_stability),
        ("contract", _score_contract),
    ):
        arg = {"functional": execution, "performance": execution, "evidence": governance,
               "stability": execution, "contract": coverage}[name]
        norm, issues = fn(arg)
        norm = max(0.0, min(1.0, norm))
        weighted = round(norm * WEIGHTS[name], 2)
        layers[name] = {
            "weight": WEIGHTS[name],
            "normalized": round(norm, 4),
            "score": weighted,
        }
        all_issues.extend(issues)

    total = round(sum(v["score"] for v in layers.values()), 2)
    # 问题按 P0>P1>P2 排序
    order = {"P0": 0, "P1": 1, "P2": 2}
    all_issues.sort(key=lambda x: order.get(x["level"], 9))
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_score": total,
        "grade": _grade(total),
        "layers": layers,
        "issues": all_issues,
        "weights": WEIGHTS,
    }


def _render_markdown(result: dict) -> str:
    lines = ["# API 综合健康评分报告\n"]
    lines.append(f"- 生成时间: {result['generated_at']}")
    lines.append(f"- **总分: {result['total_score']} / 100（{result['grade']}）**\n")
    lines.append("## 分层得分\n")
    lines.append("| 层 | 权重 | 归一化 | 得分 |")
    lines.append("|---|---|---|---|")
    name_cn = {"functional": "功能", "performance": "性能", "evidence": "证据可信度",
               "stability": "稳定性", "contract": "契约"}
    for name, v in result["layers"].items():
        lines.append(f"| {name_cn.get(name, name)} | {v['weight']} | {v['normalized']:.2%} | {v['score']} |")
    lines.append("\n## 问题清单\n")
    if not result["issues"]:
        lines.append("> 无问题。\n")
    for it in result["issues"]:
        lines.append(f"- **[{it['level']}]** ({it['layer']}) {it['msg']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="API 综合健康评分")
    ap.add_argument("--execution-report", default=None)
    ap.add_argument("--coverage-report", default=None)
    ap.add_argument("--governance-metrics", default=None)
    ap.add_argument("--output", default=None, help="输出目录（默认取 execution_report 同目录）")
    ap.add_argument("--no-markdown", action="store_true")
    args = ap.parse_args(argv)

    execution = _load(args.execution_report)
    coverage = _load(args.coverage_report)
    governance = _load(args.governance_metrics)

    result = compute(execution, coverage, governance)
    out_dir = Path(args.output) if args.output else (
        Path(args.execution_report).parent if args.execution_report else Path("."))
    out_dir.mkdir(parents=True, exist_ok=True)
    with open(out_dir / "health_score.json", "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    if not args.no_markdown:
        with open(out_dir / "health_report.md", "w", encoding="utf-8") as f:
            f.write(_render_markdown(result))
    log.info("健康评分: %.2f (%s) → %s", result["total_score"], result["grade"], out_dir / "health_score.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
