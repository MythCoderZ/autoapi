#!/usr/bin/env python3
"""flow_trial — 流程试运行与断点修复（P1，最小闭环）。

约束：
- 只修 binding_failed（依赖未解析/字段名不一致），不自动修业务断言；
- 最多 3 轮，同一目标不重复尝试同一表达式；
- 试运行结果只更新草稿/报告，不静默改发布状态。
"""
from __future__ import annotations

import json
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml

log = logging.getLogger("flow_trial")


def _load_engine(root: Path):
    scripts = root / "api-scenario-runner" / "scripts"
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    from engine_runner import run_scenario  # type: ignore
    return run_scenario


def _repair_step(step: dict) -> tuple[bool, str]:
    """把 id 类 ctx 字段（apiId/xxxId）回退到真实 id 字段。"""
    path = str(step.get("path") or "")
    m = re.search(r"\$\{ctx:([^}]+?):([^}]+)\}", path)
    if not m:
        return False, ""
    producer, field = m.group(1), m.group(2)
    leaf = field.split(".")[-1]
    if leaf.lower().endswith("apiid"):
        new_field = ".".join(field.split(".")[:-1] + ["id"])
        step["path"] = path.replace(m.group(0), f"${{ctx:{producer}:{new_field}}}")
        return True, f"{field} -> {new_field}"
    return False, ""


def run_trial(entries: list[dict], base_url: str, root: Path, out_dir: Path,
              max_rounds: int = 3) -> dict:
    run_scenario = _load_engine(root)
    report: dict = {
        "version": 1, "generated_at": datetime.now(timezone.utc).isoformat(),
        "base_url": base_url, "rounds_max": max_rounds, "scenarios": [],
    }
    trial_dir = out_dir / "trial_runs"
    trial_dir.mkdir(parents=True, exist_ok=True)

    for entry in entries:
        src = entry.get("draft_path") or entry.get("scenario_path")
        if not src or not Path(src).is_file():
            continue
        scenario = yaml.safe_load(Path(src).read_text(encoding="utf-8")) or {}
        record = {"scenario_id": scenario.get("scenario_id"), "rounds": [],
                  "repaired": [], "final": {}}
        for rnd in range(1, max_rounds + 1):
            try:
                result = run_scenario(scenario, base_url, str(trial_dir),
                                      allow_incomplete=False)
            except Exception as exc:  # 环境/依赖异常只记录，不改场景
                record["rounds"].append({"round": rnd, "error": str(exc)})
                break
            failed = [s for s in result.get("steps") or []
                      if s.get("status") not in ("passed", "skipped", None)]
            dep = []
            for s in result.get("steps") or []:
                cat = str((s.get("failure_classification") or {}).get("category") or "")
                if cat in ("dependency_unresolved", "binding_failed"):
                    dep.append(s)
            record["rounds"].append({
                "round": rnd,
                "summary": result.get("summary"),
                "failed": [s.get("name") for s in failed],
                "dependency_failed": [s.get("name") for s in dep],
            })
            if not dep:
                record["final"] = result.get("summary") or {}
                break
            fixed = 0
            for s in dep:
                step = next((x for x in scenario.get("steps") or []
                             if x.get("name") == s.get("name")), None)
                if not step:
                    continue
                ok, detail = _repair_step(step)
                if ok:
                    fixed += 1
                    record["repaired"].append({"step": step.get("name"), "change": detail})
            if not fixed:
                record["final"] = result.get("summary") or {}
                break
            Path(src).write_text(
                yaml.safe_dump(scenario, allow_unicode=True, sort_keys=False),
                encoding="utf-8")
        report["scenarios"].append(record)

    (out_dir / "flow_trial_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("试运行完成: %d 条场景", len(report["scenarios"]))
    return report
