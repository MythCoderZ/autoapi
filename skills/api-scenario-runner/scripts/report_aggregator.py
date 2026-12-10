#!/usr/bin/env python3
"""report_aggregator — 跨运行汇总报告（趋势视图，只读）。

扫描 --reports-dir 下所有 execution_report*.json（含 N24 时间戳留档）与
coverage_report*.json，按 generated_at 升序聚合，输出：
- 运行序列：每次的 scenario_pass_rate / defect_scenarios / failed_steps / self_healed
- 趋势：pass_rate 走势、defect 累计、覆盖率增长（相对首份或 --coverage-baseline）
- 接口维度：反复失败接口 Top N
- 缺陷分类分布：按 failure_classification.category 统计占比

输出: trend_report.json + trend_report.md

用法:
    python report_aggregator.py --reports-dir <dir> [--output <dir>] \
        [--coverage-baseline <coverage_report.json>] [--top-n 10] [--no-markdown]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("aggregate")


def _load_json(path: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as exc:
        log.warning("读取失败 %s: %s", path, exc)
        return None


def _collect_reports(reports_dir: str) -> list[dict]:
    """收集目录下所有 execution_report*.json，按 generated_at 升序。

    P1-13：固定名与时间戳副本是同一轮运行，按 run_id 去重（优先保留固定名），
    避免趋势把同一轮重复计入；无 run_id 的旧报告按 (generated_at, 内容) 兜底去重。
    """
    reports: list[dict] = []
    if not os.path.isdir(reports_dir):
        return reports
    for name in os.listdir(reports_dir):
        if not name.startswith("execution_report") or not name.endswith(".json"):
            continue
        data = _load_json(os.path.join(reports_dir, name))
        if not isinstance(data, dict):
            continue
        data["_source_file"] = name
        reports.append(data)

    # 稳定名优先：execution_report.json 排在同 run_id 的时间戳副本之前
    reports.sort(key=lambda r: (r.get("_source_file") != "execution_report.json",
                                r.get("_source_file") or ""))
    deduped: list[dict] = []
    seen_run_ids: set[str] = set()
    seen_fallback: set[tuple] = set()
    for r in reports:
        rid = r.get("run_id")
        if rid:
            if rid in seen_run_ids:
                continue
            seen_run_ids.add(rid)
        else:
            key = (r.get("generated_at"), r.get("total_scenarios"),
                   r.get("passed_scenarios"), r.get("failed_steps"))
            if key in seen_fallback:
                continue
            seen_fallback.add(key)
        deduped.append(r)
    deduped.sort(key=lambda r: r.get("generated_at") or "")
    return deduped


def _collect_coverage(reports_dir: str) -> list[dict]:
    """收集目录下所有 coverage_report*.json，按 generated_at 升序。"""
    covs: list[dict] = []
    if not os.path.isdir(reports_dir):
        return covs
    for name in os.listdir(reports_dir):
        if not name.startswith("coverage_report") or not name.endswith(".json"):
            continue
        data = _load_json(os.path.join(reports_dir, name))
        if isinstance(data, dict):
            covs.append(data)
    covs.sort(key=lambda c: c.get("generated_at") or "")
    return covs


def _run_series(reports: list[dict]) -> list[dict]:
    series = []
    for r in reports:
        fp = r.get("config_fingerprint") if isinstance(r.get("config_fingerprint"), dict) else None
        series.append({
            "run_id": r.get("run_id"),
            "generated_at": r.get("generated_at"),
            "source_file": r.get("_source_file"),
            "total_scenarios": r.get("total_scenarios"),
            "passed_scenarios": r.get("passed_scenarios"),
            "defect_scenarios": r.get("defect_scenarios"),
            "failed_scenarios": r.get("failed_scenarios"),
            "scenario_pass_rate": r.get("scenario_pass_rate"),
            "failed_steps": r.get("failed_steps"),
            "self_healed": r.get("self_healed"),
            # L1：结转（未在本轮执行）的场景数，不得当本轮证据
            "stale_scenario_count": r.get("stale_scenario_count"),
            # L2：配置内容指纹
            "config_fingerprint": fp,
        })
    return series


def _fp_key(fp: dict | None) -> tuple | None:
    if not isinstance(fp, dict):
        return None
    # P1-13：与 engine_runner.config_fingerprint 字段保持同步
    return tuple((k, fp.get(k)) for k in
                 ("scenarios", "registry", "known_issues", "business_knowledge",
                  "base_url", "python_version", "tool_version", "git_head"))


def _config_drift(series: list[dict]) -> dict:
    """L2：相邻两次运行的配置指纹不一致即视为配置漂移，提示不可直接比较。"""
    events: list[dict] = []
    for prev, cur in zip(series, series[1:]):
        a, b = _fp_key(prev.get("config_fingerprint")), _fp_key(cur.get("config_fingerprint"))
        if a is None or b is None:
            continue
        if a != b:
            changed = [k for (k, va), (_, vb) in zip(a, b) if va != vb]
            events.append({
                "from": prev.get("generated_at"),
                "to": cur.get("generated_at"),
                "changed": changed,
            })
    return {
        "detected": bool(events),
        "events": events,
        "note": ("存在配置漂移：相邻运行的场景集 / registry / 已知问题发生变更，"
                 "通过率不可直接比较" if events else "未检测到配置漂移（或历史报告缺少指纹）"),
    }


def _coverage_series(covs: list[dict], baseline: dict | None) -> dict:
    points = [{
        "generated_at": c.get("generated_at"),
        "covered_apis": c.get("covered_apis"),
        "total_apis_in_registry": c.get("total_apis_in_registry"),
        "coverage_rate": c.get("coverage_rate"),
    } for c in covs]
    growth = None
    if points:
        base_rate = None
        if baseline is not None:
            base_rate = baseline.get("coverage_rate")
        elif len(points) >= 1:
            base_rate = points[0].get("coverage_rate")
        last_rate = points[-1].get("coverage_rate")
        if base_rate is not None and last_rate is not None:
            growth = round(last_rate - base_rate, 4)
    return {"points": points, "growth": growth}


def _repeated_failures(reports: list[dict], top_n: int) -> list[dict]:
    """聚合所有失败 step 的 api_id，输出反复失败接口 Top N。"""
    counter: Counter = Counter()
    for r in reports:
        for f in r.get("failure_summaries") or []:
            api_id = f.get("api_id")
            if api_id:
                counter[api_id] += 1
        # 回退：无 failure_summaries 时按场景级无法定位 api_id，跳过
    return [{"api_id": k, "fail_count": v} for k, v in counter.most_common(top_n)]


def _category_distribution(reports: list[dict]) -> dict:
    counter: Counter = Counter()
    for r in reports:
        for f in r.get("failure_summaries") or []:
            cat = (f.get("failure_classification") or {}).get("category") or "unknown"
            counter[cat] += 1
    total = sum(counter.values())
    return {
        "counts": dict(counter),
        "ratios": {k: round(v / total, 4) for k, v in counter.items()} if total else {},
        "total": total,
    }


def _trend_text(series: list[dict]) -> str:
    rates = [s.get("scenario_pass_rate") for s in series
             if s.get("scenario_pass_rate") is not None]
    if len(rates) < 2:
        return "运行次数不足，无法判断趋势"
    delta = rates[-1] - rates[0]
    if delta > 0.02:
        return f"通过率上升（{rates[0]:.2%} → {rates[-1]:.2%}）"
    if delta < -0.02:
        return f"通过率下降（{rates[0]:.2%} → {rates[-1]:.2%}）"
    return f"通过率基本持平（{rates[0]:.2%} → {rates[-1]:.2%}）"


def aggregate(reports_dir: str, coverage_baseline: str | None, top_n: int) -> dict:
    reports = _collect_reports(reports_dir)
    covs = _collect_coverage(reports_dir)
    baseline = _load_json(coverage_baseline) if coverage_baseline else None
    series = _run_series(reports)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "reports_dir": reports_dir,
        "run_count": len(reports),
        "run_series": series,
        "trend": {
            "pass_rate_text": _trend_text(series),
            "defect_total": sum((s.get("defect_scenarios") or 0) for s in series),
        },
        # L2：配置漂移提示
        "config_drift": _config_drift(series),
        "coverage": _coverage_series(covs, baseline),
        "repeated_failures": _repeated_failures(reports, top_n),
        "category_distribution": _category_distribution(reports),
    }


def render_markdown(result: dict) -> str:
    lines = [
        "# 跨运行趋势报告",
        "",
        f"> 生成时间：{result.get('generated_at', '')}",
        f"> 报告目录：{result.get('reports_dir', '')}",
        f"> 运行次数：{result.get('run_count', 0)}",
        "",
        "## 通过率趋势",
        "",
        f"- {result['trend']['pass_rate_text']}",
        f"- 缺陷累计：{result['trend']['defect_total']}",
        "",
        "| 运行时间 | 场景总数 | 通过 | 缺陷 | 失败 | 通过率 | 失败步骤 | 自愈 | 结转(stale) | 配置指纹 |",
        "|----------|----------|------|------|------|--------|----------|------|-------------|----------|",
    ]
    for s in result.get("run_series", []):
        rate = s.get("scenario_pass_rate")
        rate_s = f"{rate:.2%}" if isinstance(rate, (int, float)) else "-"
        fp = s.get("config_fingerprint") or {}
        fp_s = (fp.get("scenarios") or "-")[:8]
        stale = s.get("stale_scenario_count")
        lines.append(
            f"| {s.get('generated_at', '')} | {s.get('total_scenarios', '-')} | "
            f"{s.get('passed_scenarios', '-')} | {s.get('defect_scenarios', '-')} | "
            f"{s.get('failed_scenarios', '-')} | {rate_s} | "
            f"{s.get('failed_steps', '-')} | {s.get('self_healed', '-')} | "
            f"{stale if stale is not None else '-'} | {fp_s} |")
    if not result.get("run_series"):
        lines.append("| （无历史报告） | - | - | - | - | - | - | - | - | - |")

    drift = result.get("config_drift") or {}
    lines += ["", "## 配置漂移", "", f"- {drift.get('note', '')}"]
    for ev in drift.get("events") or []:
        lines.append(f"- {ev.get('from', '')} → {ev.get('to', '')}：变更字段 "
                     f"{', '.join(ev.get('changed') or [])}")

    cov = result.get("coverage") or {}
    lines += ["", "## 覆盖率增长", ""]
    if cov.get("points"):
        for p in cov["points"]:
            rate = p.get("coverage_rate")
            rate_s = f"{rate:.2%}" if isinstance(rate, (int, float)) else "-"
            lines.append(f"- {p.get('generated_at', '')}: {p.get('covered_apis', '-')}"
                         f"/{p.get('total_apis_in_registry', '-')}（{rate_s}）")
        if cov.get("growth") is not None:
            lines.append(f"- 相对基线增长：{cov['growth']:+.2%}")
    else:
        lines.append("- （无覆盖率报告）")

    lines += ["", "## 反复失败接口 Top N", "",
              "| 接口 | 失败次数 |", "|------|----------|"]
    for item in result.get("repeated_failures", []):
        lines.append(f"| `{item['api_id']}` | {item['fail_count']} |")
    if not result.get("repeated_failures"):
        lines.append("| （无） | - |")

    dist = result.get("category_distribution") or {}
    lines += ["", "## 缺陷分类分布", "", "| 类别 | 次数 | 占比 |", "|------|------|------|"]
    for cat, cnt in (dist.get("counts") or {}).items():
        ratio = (dist.get("ratios") or {}).get(cat, 0)
        lines.append(f"| {cat} | {cnt} | {ratio:.2%} |")
    if not dist.get("counts"):
        lines.append("| （无） | - | - |")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="跨运行趋势聚合（只读）")
    ap.add_argument("--reports-dir", required=True, help="历史报告目录（含 execution_report*.json）")
    ap.add_argument("--output", default=None, help="输出目录（默认同 reports-dir）")
    ap.add_argument("--coverage-baseline", default=None, help="覆盖率基线 coverage_report.json")
    ap.add_argument("--top-n", type=int, default=10, help="反复失败接口 Top N（默认 10）")
    ap.add_argument("--no-markdown", action="store_true", help="只输出 JSON，不生成 md")
    args = ap.parse_args()

    result = aggregate(args.reports_dir, args.coverage_baseline, args.top_n)
    out_dir = args.output or args.reports_dir
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "trend_report.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    if not args.no_markdown:
        with open(os.path.join(out_dir, "trend_report.md"), "w", encoding="utf-8") as f:
            f.write(render_markdown(result))
    log.info("趋势聚合完成：%d 次运行 -> %s", result["run_count"], out_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
