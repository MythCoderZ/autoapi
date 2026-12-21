#!/usr/bin/env python3
"""html_report — 把流水线 JSON 报告渲染为单文件静态 HTML（只读，无外链）。

聚合各步骤产物（存在即渲染，缺失则跳过）：
- execution_report.json / coverage_report.json（runner 目录）
- trend_report.json（aggregate 目录）
- health_score.json（health 目录）
- review_queue.json（review_queue 目录）

输出一个自包含 HTML（内联 CSS，无 JS、无外链），便于离线归档与评审。

用法:
    python html_report.py --input-dir <pipeline_out> [--runner-dir <engine_out>] \
        [--output <report.html>]
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("html_report")

_CSS = """
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC',
'Microsoft YaHei',sans-serif;margin:0;background:#f5f6f8;color:#1f2329}
.wrap{max-width:1080px;margin:0 auto;padding:32px 20px 60px}
h1{font-size:24px;margin:0 0 6px}h2{font-size:18px;margin:28px 0 12px}
.sub{color:#646a73;font-size:13px;margin-bottom:20px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px}
.card{background:#fff;border:1px solid #e5e6eb;border-radius:10px;padding:16px}
.card .k{font-size:12px;color:#646a73}.card .v{font-size:26px;font-weight:600;margin-top:6px}
.card .v small{font-size:13px;font-weight:400;color:#646a73}
table{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e5e6eb;
border-radius:10px;overflow:hidden;font-size:13px}
th,td{padding:8px 10px;text-align:left;border-bottom:1px solid #eef0f3}
th{background:#fafbfc;color:#646a73;font-weight:500}
tr:last-child td{border-bottom:none}
.banner{background:#fff3e0;border:1px solid #ffd591;color:#ad6800;padding:10px 14px;
border-radius:8px;margin:14px 0;font-size:13px}
.ok{color:#0f8a5f}.warn{color:#c77700}.bad{color:#c9342c}
.bar{background:#eef0f3;border-radius:6px;height:10px;overflow:hidden}
.bar>span{display:block;height:100%;background:#3370ff}
.note{color:#646a73;font-size:12px;margin:8px 0}
"""


def _load(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError) as exc:
        log.warning("读取失败 %s: %s", path, exc)
        return None


def _pct(v) -> str:
    return f"{v:.2%}" if isinstance(v, (int, float)) else "-"


def _esc(v) -> str:
    return html.escape("" if v is None else str(v))


def _card(label: str, value: str, extra: str = "") -> str:
    return (f'<div class="card"><div class="k">{_esc(label)}</div>'
            f'<div class="v">{value}{extra}</div></div>')


def _scenario_table(execution: dict) -> str:
    rows = []
    for sc in execution.get("scenarios") or []:
        status = sc.get("status") or "-"
        cls = "ok" if status == "passed" else ("bad" if status in ("failed", "error") else "warn")
        stale = ' <small>(stale)</small>' if sc.get("stale") else ""
        rows.append(
            f"<tr><td>{_esc(sc.get('scenario_id'))}{stale}</td>"
            f"<td class='{cls}'>{_esc(status)}</td>"
            f"<td>{_esc(sc.get('steps_passed'))}/{_esc(sc.get('steps_total'))}</td>"
            f"<td>{_esc(sc.get('duration_ms'))}</td></tr>")
    if not rows:
        rows.append("<tr><td colspan='4'>（无场景）</td></tr>")
    return ("<table><thead><tr><th>场景</th><th>状态</th><th>通过步骤</th>"
            "<th>耗时(ms)</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>")


def _trend_section(trend: dict) -> str:
    rows = []
    for s in trend.get("run_series") or []:
        rows.append(
            f"<tr><td>{_esc(s.get('generated_at'))}</td>"
            f"<td>{_esc(s.get('total_scenarios'))}</td>"
            f"<td>{_esc(s.get('passed_scenarios'))}</td>"
            f"<td>{_esc(s.get('defect_scenarios'))}</td>"
            f"<td>{_pct(s.get('scenario_pass_rate'))}</td></tr>")
    if not rows:
        rows.append("<tr><td colspan='5'>（无历史报告）</td></tr>")
    drift = trend.get("config_drift") or {}
    drift_html = ""
    if drift.get("detected"):
        drift_html = f"<div class='banner'>配置漂移：{_esc(drift.get('note'))}</div>"
    return (drift_html + "<table><thead><tr><th>运行时间</th><th>场景</th><th>通过</th>"
            "<th>缺陷</th><th>通过率</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>")


def _health_section(health: dict) -> str:
    name_cn = {"functional": "功能", "performance": "性能", "evidence": "证据可信度",
               "stability": "稳定性", "contract": "契约"}
    bars = []
    for name, v in (health.get("layers") or {}).items():
        normalized = v.get("normalized") if isinstance(v, dict) else None
        width = max(0.0, min(1.0, normalized or 0.0)) * 100
        bars.append(
            f"<div class='note'>{_esc(name_cn.get(name, name))} "
            f"（{_esc(v.get('score') if isinstance(v, dict) else '-')} 分）</div>"
            f"<div class='bar'><span style='width:{width:.1f}%'></span></div>")
    issues = health.get("issues") or []
    issue_rows = "".join(
        f"<tr><td>{_esc(i.get('level'))}</td><td>{_esc(i.get('message') or i.get('detail') or '')}</td></tr>"
        for i in issues) or "<tr><td colspan='2'>（无）</td></tr>"
    return ("".join(bars) +
            "<table style='margin-top:12px'><thead><tr><th>级别</th><th>问题</th></tr></thead>"
            f"<tbody>{issue_rows}</tbody></table>")


def render(input_dir: Path, runner_dir: Path) -> str:
    execution = _load(runner_dir / "execution_report.json") or {}
    coverage = _load(runner_dir / "coverage_report.json") or {}
    trend = _load(input_dir / "aggregate" / "trend_report.json") or {}
    health = _load(input_dir / "health" / "health_score.json") or {}
    review = _load(input_dir / "review_queue" / "review_queue.json") or {}

    cards = [
        _card("场景通过率", _pct(execution.get("scenario_pass_rate"))),
        _card("步骤通过率", _pct(execution.get("step_pass_rate"))),
        _card("缺陷场景", _esc(execution.get("defect_scenarios", "-"))),
        _card("覆盖率", _pct(coverage.get("coverage_rate"))),
        _card("健康分", _esc(health.get("total_score", "-")),
              f" <small>{_esc(health.get('grade', ''))}</small>"),
        _card("待人工确认", _esc(review.get("total", "-"))),
    ]
    banners = []
    stale = execution.get("stale_scenario_count")
    if stale:
        banners.append(f"<div class='banner'>本轮有 {stale} 个结转（stale）场景未实际执行，"
                       "不可当作本轮证据。</div>")
    if execution.get("rerun_merged"):
        ri = execution["rerun_merged"]
        # S3：这两个计数来自 JSON 输入，可能被污染为字符串/HTML，必须转义
        banners.append(f"<div class='banner'>失败子集重跑：本轮执行 "
                       f"{_esc(ri.get('rerun_scenarios'))} 个，"
                       f"结转 {_esc(ri.get('carried_scenarios'))} 个。</div>")

    sections = [
        ("执行概览", "".join(cards) + "".join(banners)),
        ("场景结果", _scenario_table(execution)),
        ("覆盖率", f"<div class='note'>接口 {_esc(coverage.get('covered_apis', '-'))}"
                  f"/{_esc(coverage.get('total_apis_in_registry', '-'))}"
                  f"（{_pct(coverage.get('coverage_rate'))}）</div>"),
        ("健康评分", _health_section(health) if health else "<div class='note'>（无健康评分）</div>"),
        ("跨运行趋势", _trend_section(trend) if trend else "<div class='note'>（无趋势报告）</div>"),
    ]
    body = "".join(f"<h2>{_esc(title)}</h2>{content}" for title, content in sections)
    generated = datetime.now(timezone.utc).isoformat()
    return ("<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>API 测试报告</title><style>{_CSS}</style></head><body><div class='wrap'>"
            "<h1>API 测试执行报告</h1>"
            f"<div class='sub'>生成时间 {_esc(generated)} · base_url {_esc(execution.get('base_url', '-'))}</div>"
            f"{body}</div></body></html>")


def main() -> int:
    ap = argparse.ArgumentParser(description="单文件静态 HTML 报告（只读）")
    ap.add_argument("--input-dir", required=True, help="流水线输出根目录")
    ap.add_argument("--runner-dir", default=None, help="runner 输出目录（默认 input-dir/engine）")
    ap.add_argument("--output", default=None, help="输出 HTML（默认 input-dir/report.html）")
    args = ap.parse_args()

    input_dir = Path(args.input_dir)
    runner_dir = Path(args.runner_dir) if args.runner_dir else (input_dir / "engine")
    output = Path(args.output) if args.output else (input_dir / "report.html")
    os.makedirs(output.parent, exist_ok=True)
    output.write_text(render(input_dir, runner_dir), encoding="utf-8")
    log.info("HTML 报告已生成 -> %s", output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
