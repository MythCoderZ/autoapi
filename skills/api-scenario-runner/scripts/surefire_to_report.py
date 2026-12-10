#!/usr/bin/env python3
"""surefire_to_report — 把 Maven Surefire JUnit XML 回填为步骤级 execution_report。

背景：
    codegen 模式只生成 Java/TestNG 代码，本身不知道执行结果，导致
    pipeline 的 feedback 闭环在 codegen 路径恒为空。本脚本读取
    codegen_runner 生成的 `<scenario_id>_plan.json`（含 test_method → api_id），
    再把 target/surefire-reports/TEST-*.xml 的用例结果回填成与 engine 同构的
    `<scenario_id>_report.json`，orchestrator 的 step_feedback 可直接消费。

用法:
    python surefire_to_report.py \
        --plan ./gen/reports \
        --surefire ./gen/target/surefire-reports \
        --output ./gen/reports
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


_LOGGER = f"[{Path(__file__).stem}]"


def _load_plans(plan_dir: Path) -> tuple[dict[tuple[str, str], dict], dict[str, dict]]:
    """解析 plan 报告。

    返回:
      by_method: (scenario_class, test_method) -> step
      by_class:  scenario_class -> plan
    """
    by_method: dict[tuple[str, str], dict] = {}
    by_class: dict[str, dict] = {}
    for plan_file in sorted(plan_dir.rglob("*_plan.json")):
        try:
            plan = json.loads(plan_file.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"{_LOGGER} skip {plan_file}: {exc}", file=sys.stderr)
            continue
        cls = plan.get("scenario_class", "")
        by_class[cls] = plan
        for step in plan.get("steps", []):
            method = step.get("test_method", "")
            if method:
                by_method[(cls, method)] = step
    return by_method, by_class


# 计入"产品缺陷"的失败分类（与 engine_runner.DEFECT_CATEGORIES 对齐）
_DEFECT_CATEGORIES = {"real_bug"}


def _classify(message: str) -> str:
    m = (message or "").lower()
    if any(k in m for k in ("expected", "assert", "status code", "jsonpath")):
        # 断言失败需结合失败信息细分：服务返回业务码错误（被测服务未拒绝非法输入）
        # 归 real_bug（产品缺陷）；其余断言失败归 test_fragile（脚本脆弱）。
        if any(k in m for k in ("business code", "code != 0", "business_error",
                                "expected success", "not reject")):
            return "real_bug"
        return "test_fragile"
    if any(k in m for k in ("extract", "nullpointer", "ctx:", "resolvevars")):
        return "dependency_extract_failed"
    if any(k in m for k in ("connectexception", "unknownhost", "connection refused", "timeout")):
        return "environment_unavailable"
    if "env" in m or "drift" in m:
        return "env_drift"
    if "auth" in m or "401" in m or "403" in m or "token" in m:
        return "auth_missing"
    if "skipped" in m or "depends on" in m:
        return "dependency_skipped"
    return "unknown_failure"


def _testcase_status(case: ET.Element) -> tuple[str, str]:
    for tag in ("failure", "error"):
        node = case.find(tag)
        if node is not None:
            msg = (node.get("message") or "") + "\n" + (node.text or "")
            return "failed", _classify(msg)
    if case.find("skipped") is not None:
        return "skipped", "test_skipped"
    return "passed", ""


def convert(plan_dir: Path, surefire_dir: Path, output_dir: Path,
            state_path: str | None = None) -> list[Path]:
    """回填 report。state_path 提供时启用失败治理状态机（N2），与 engine 侧对称。"""
    from engine.failure_tracker import FailureTracker
    tracker = FailureTracker(state_path=state_path)

    by_method, by_class = _load_plans(plan_dir)
    if not by_method:
        print(f"{_LOGGER} no *_plan.json under {plan_dir}", file=sys.stderr)
        return []

    # scenario_class -> {test_method: (status, classification, time)}
    results: dict[str, dict[str, tuple[str, str, float]]] = {}
    for xml_file in sorted(surefire_dir.rglob("TEST-*.xml")):
        try:
            root = ET.parse(xml_file).getroot()
        except Exception as exc:
            print(f"{_LOGGER} skip {xml_file}: {exc}", file=sys.stderr)
            continue
        for case in root.iter("testcase"):
            cls = (case.get("classname") or "").split(".")[-1]
            method = (case.get("name") or "").split("(")[0]
            if (cls, method) not in by_method:
                continue
            status, classification = _testcase_status(case)
            try:
                duration = float(case.get("time") or 0) * 1000
            except ValueError:
                duration = 0.0
            results.setdefault(cls, {})[method] = (status, classification, duration)

    written: list[Path] = []
    for cls, plan in by_class.items():
        if cls not in results:
            continue
        sid = plan.get("scenario_id", cls)
        steps = []
        passed = failed = skipped = 0
        defects = observations = 0
        for step in plan.get("steps", []):
            method = step.get("test_method", "")
            status, classification, duration = results[cls].get(method, ("skipped", "not_run", 0.0))
            entry = {
                "name": step.get("name", ""),
                "phase": step.get("phase", "main"),
                "api_id": step.get("api_id", ""),
                "method": step.get("method", ""),
                "path": step.get("path", ""),
                "test_method": method,
                "status": status,
                "duration_ms": round(duration, 1),
            }
            if classification:
                entry["failure_classification"] = classification
            steps.append(entry)
            if status == "passed":
                passed += 1
            elif status == "failed":
                failed += 1
                # N1：按失败分类分桶，仅产品缺陷计缺陷，其余为观察项
                if classification in _DEFECT_CATEGORIES:
                    defects += 1
                else:
                    observations += 1
            else:
                skipped += 1
        # N1：场景结论由缺陷决定。仅缺陷 -> failed；仅观察 -> passed_with_skips（observe 不造假绿灯）
        if defects > 0:
            final_status = "defect_found" if observations == 0 else "failed"
        elif observations > 0 and passed > 0:
            final_status = "passed_with_skips"
        elif passed > 0:
            final_status = "passed"
        else:
            final_status = "failed"
        # N2：按步骤 api_id 更新失败轨迹（与 engine 侧对称）
        for st in steps:
            api_id = st.get("api_id", "")
            if not api_id:
                continue
            if st.get("status") == "passed":
                tracker.update(api_id, "pass")
            elif st.get("status") == "failed":
                tracker.update(api_id, st.get("failure_classification") or "")
        if state_path:
            tracker.save()
        report = {
            "scenario_id": sid,
            "source": "surefire",
            "surefire_dir": str(surefire_dir),
            "started_at": None,
            "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "steps": steps,
            "summary": {
                "total": len(steps),
                "passed": passed,
                "failed": defects,  # summary.failed 语义改为缺陷数（N1）
                "defects": defects,
                "observations": observations,
                "skipped": skipped,
            },
            "final_status": final_status,
            # N2：失败治理状态机趋势（列出 flaky_watch / quarantined 簇）
            "failure_trend": tracker.get_trend(),
        }
        output_dir.mkdir(parents=True, exist_ok=True)
        out_file = output_dir / f"{sid}_report.json"
        out_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        written.append(out_file)
        print(f"{_LOGGER} + {out_file}  passed={passed} failed={failed} skipped={skipped}")
    return written


def main() -> int:
    ap = argparse.ArgumentParser(description="Surefire JUnit XML -> execution_report（codegen 反馈闭环）")
    ap.add_argument("--plan", required=True, help="codegen_runner 的 plan 报告目录")
    ap.add_argument("--surefire", required=True, help="Maven surefire-reports 目录")
    ap.add_argument("--output", required=True, help="execution_report 输出目录")
    ap.add_argument("--state-path", default=None, help="失败治理状态机持久化路径（N2，提供则启用隔离）")
    args = ap.parse_args()

    plan_dir = Path(args.plan)
    surefire_dir = Path(args.surefire)
    if not plan_dir.is_dir():
        print(f"{_LOGGER} plan dir not found: {plan_dir}", file=sys.stderr)
        return 2
    if not surefire_dir.is_dir():
        print(f"{_LOGGER} surefire dir not found: {surefire_dir}", file=sys.stderr)
        return 2

    written = convert(plan_dir, surefire_dir, Path(args.output), state_path=args.state_path)
    if not written:
        print(f"{_LOGGER} no report generated", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
