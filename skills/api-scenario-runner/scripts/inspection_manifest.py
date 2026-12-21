#!/usr/bin/env python3
"""inspection_manifest — 巡检清单与巡检口径（K5，借鉴 AI 接口测试平台第 5 篇）。

定位：**只读汇总**。把「稳定用例集合 + 覆盖接口数 + 最近结果 + 连续失败 + 建议频率 +
告警阈值」固化成一份 manifest，交给外部 cron / CI 定时调用 runner。

设计边界（与文章相反）：
  - 不自建守护线程、不做告警通道，定时由 CI/cron 负责；
  - 不替代 runner 的 `--select-*` 过滤器，manifest 只表达「巡检集合与口径」；
  - 不传 `--inspection-manifest` 时 runner 行为完全不变。

用法：
  python inspection_manifest.py --scenario-dir <dir> [--scenario-dir <dir2>] \
      [--history <reports 目录>] [--registry <api_registry.json>] \
      --output <dir> [--alarm-consecutive 2]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import sys
from pathlib import Path
from typing import Any

import yaml

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("inspection_manifest")

_PRIORITY_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


def _load_json(path: str | Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _iter_scenarios(dirs: list[str]) -> list[dict]:
    out: list[dict] = []
    for d in dirs:
        root = Path(d)
        files = [root] if root.is_file() else list(root.rglob("*.yaml")) + list(root.rglob("*.yml"))
        for fp in files:
            try:
                with open(fp, encoding="utf-8-sig") as f:
                    sc = yaml.safe_load(f)
            except (OSError, yaml.YAMLError) as exc:
                log.warning("读取场景失败 %s: %s", fp, exc)
                continue
            if isinstance(sc, dict) and sc.get("scenario_id"):
                out.append(sc)
    return out


def _history_reports(history_dir: str | None) -> list[dict]:
    if not history_dir:
        return []
    root = Path(history_dir)
    if not root.is_dir():
        return []
    reports: list[dict] = []
    for fp in sorted(root.glob("execution_report*.json")):
        try:
            reports.append(_load_json(fp))
        except (OSError, ValueError):
            continue
    reports.sort(key=lambda r: str(r.get("generated_at") or ""))
    return reports


def build(scenario_dirs: list[str], history_dir: str | None,
          registry_path: str | None, alarm_consecutive: int = 2) -> dict:
    scenarios = _iter_scenarios(scenario_dirs)
    reports = _history_reports(history_dir)
    latest = reports[-1] if reports else {}

    status_by_id: dict[str, str] = {}
    for sc in latest.get("scenarios") or []:
        if sc.get("scenario_id"):
            status_by_id[sc["scenario_id"]] = str(sc.get("status") or "")

    # 连续失败：从最近一次往前累计，遇到非失败状态即停止计数
    failure_statuses = {"failed", "defect_found", "error", "not_verified"}
    consecutive: dict[str, int] = {}
    finalized: set[str] = set()
    for report in reversed(reports):
        for sc in report.get("scenarios") or []:
            sid = sc.get("scenario_id")
            if not sid or sid in finalized:
                continue
            status = str(sc.get("status") or "")
            if status in failure_statuses:
                consecutive[sid] = consecutive.get(sid, 0) + 1
            else:
                consecutive[sid] = 0
                finalized.add(sid)

    entries: list[dict] = []
    covered: set[str] = set()
    for sc in scenarios:
        sid = str(sc["scenario_id"])
        api_ids = sorted({str(s.get("_api_id") or s.get("api_id"))
                          for s in (sc.get("steps") or [])
                          if s.get("_api_id") or s.get("api_id")})
        covered.update(api_ids)
        priority = str(sc.get("priority") or "P1")
        last_status = status_by_id.get(sid)
        entries.append({
            "scenario_id": sid,
            "priority": priority,
            "scenario_type": sc.get("scenario_type") or "positive",
            "tags": sc.get("tags") or [],
            "api_ids": api_ids,
            "enabled": True,
            "last_status": last_status,
            "consecutive_failures": consecutive.get(sid, 0),
            "alarm": consecutive.get(sid, 0) >= alarm_consecutive,
        })
    entries.sort(key=lambda e: (_PRIORITY_ORDER.get(e["priority"], 9), e["scenario_id"]))

    registry_total = 0
    if registry_path and Path(registry_path).is_file():
        try:
            registry_total = len(_load_json(registry_path).get("interfaces") or [])
        except (OSError, ValueError):
            registry_total = 0

    total = len(entries)
    alarm_entries = [e["scenario_id"] for e in entries if e["alarm"]]
    has_p0 = any(e["priority"] == "P0" for e in entries)
    return {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "entries": entries,
        "kpis": {
            "total_scenarios": total,
            "enabled_scenarios": sum(1 for e in entries if e["enabled"]),
            "covered_apis": len(covered),
            "covered_api_rate": round(len(covered) / max(registry_total, 1), 4) if registry_total else None,
            "recent_abnormal_scenarios": sum(
                1 for e in entries if e["last_status"] in failure_statuses),
            "alarm_scenarios": alarm_entries,
        },
        "alarm_thresholds": {"consecutive_failures": alarm_consecutive},
        "suggested_frequency": "hourly" if has_p0 else "daily_0900",
        "source": {
            "scenario_dirs": [str(d) for d in scenario_dirs],
            "history_dir": history_dir,
            "registry": registry_path,
            "history_reports": len(reports),
        },
        "note": "本清单只描述巡检集合与口径；定时与告警由外部 CI/cron 承担，不新建守护进程",
    }


def _render_markdown(payload: dict) -> str:
    k = payload["kpis"]
    lines = ["# 巡检清单（inspection manifest）\n"]
    lines.append(f"- 生成时间: {payload['generated_at']}")
    lines.append(f"- 用例总数: {k['total_scenarios']}（启用 {k['enabled_scenarios']}）")
    lines.append(f"- 覆盖接口数: {k['covered_apis']}"
                 + (f"（覆盖率 {k['covered_api_rate']}）" if k["covered_api_rate"] is not None else ""))
    lines.append(f"- 最近异常场景: {k['recent_abnormal_scenarios']}")
    lines.append(f"- 触发告警: {len(k['alarm_scenarios'])}")
    lines.append(f"- 建议频率: {payload['suggested_frequency']}\n")
    if k["alarm_scenarios"]:
        lines.append("## 告警清单（连续失败达阈值）\n")
        for sid in k["alarm_scenarios"]:
            lines.append(f"- `{sid}`")
        lines.append("")
    lines.append("## 巡检集合\n")
    lines.append("| 优先级 | 场景 | 类型 | 最近结果 | 连续失败 |")
    lines.append("|---|---|---|---|---|")
    for e in payload["entries"]:
        lines.append(f"| {e['priority']} | `{e['scenario_id']}` | {e['scenario_type']} "
                     f"| {e['last_status'] or '-'} | {e['consecutive_failures']} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="巡检清单 manifest（K5，只读汇总）")
    ap.add_argument("--scenario-dir", action="append", required=True,
                    help="场景目录或文件（可重复）")
    ap.add_argument("--history", default=None, help="历史报告目录（execution_report*.json）")
    ap.add_argument("--registry", default=None, help="api_registry.json（用于覆盖率分母）")
    ap.add_argument("--output", required=True, help="输出目录")
    ap.add_argument("--alarm-consecutive", type=int, default=2,
                    help="连续失败告警阈值（默认 2）")
    args = ap.parse_args(argv)

    payload = build(args.scenario_dir, args.history, args.registry, args.alarm_consecutive)
    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    with open(out_dir / "inspection_manifest.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    with open(out_dir / "inspection_manifest.md", "w", encoding="utf-8") as f:
        f.write(_render_markdown(payload))
    log.info("inspection_manifest: 用例 %d / 覆盖接口 %d / 告警 %d → %s",
             payload["kpis"]["total_scenarios"], payload["kpis"]["covered_apis"],
             len(payload["kpis"]["alarm_scenarios"]), out_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
