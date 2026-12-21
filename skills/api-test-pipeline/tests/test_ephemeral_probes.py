"""K4 探针单独记账测试：ephemeral 场景不污染常规产物。

覆盖：
  - ephemeral 场景在报告与 step 上打标（供覆盖率排除）
  - 非 ephemeral 场景不新增任何字段（默认路径产物不变）
"""
from __future__ import annotations

import sys
from pathlib import Path

RUNNER_SCRIPTS = Path(__file__).resolve().parents[3] / "skills" / "api-scenario-runner" / "scripts"
if str(RUNNER_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(RUNNER_SCRIPTS))

import engine_runner  # noqa: E402


def _fake_execute(step, base_url, vars_pool, auth_handler, db_helper,
                  evidence_kind="fact", phase="steps", failed_producers=None,
                  scenario=None, **_kwargs):
    return {
        "name": step.get("name"),
        "phase": phase,
        "api_id": step.get("_api_id", ""),
        "method": step.get("method"),
        "path": step.get("path"),
        "evidence_kind": evidence_kind,
        "status": "passed",
        "evidence_state": "executed",
        "assertions": [{"type": "status_code", "passed": True, "actual": 200, "expected": 200}],
        "http_response": {"status_code": 200},
        "extract_results": [],
        "db_results": [],
        "consumed_vars": {},
        "retry": {"attempts": 1, "total_ms": 1},
    }


def _scenario(ephemeral: bool) -> dict:
    sc = {
        "scenario_id": "scenario_diff_probe_demo001",
        "scenario_type": "negative",
        "description": "demo",
        "priority": "P1",
        "steps": [{
            "name": "probe_step",
            "method": "POST",
            "path": "/api/orders",
            "_api_id": "POST /api/orders@OrderController:20",
            "evidence_kind": "fact",
            "assertions": {"status_code": {"operator": "in", "expected": [200, 400]}},
        }],
    }
    if ephemeral:
        sc["ephemeral"] = True
    return sc


def test_ephemeral_marks_report_and_steps(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_runner, "execute_step_with_self_heal", _fake_execute)
    report = engine_runner.run_scenario(_scenario(True), "http://127.0.0.1:1", str(tmp_path))
    assert report["ephemeral"] is True
    assert report["steps"][0]["ephemeral"] is True


def test_non_ephemeral_has_no_ephemeral_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_runner, "execute_step_with_self_heal", _fake_execute)
    report = engine_runner.run_scenario(_scenario(False), "http://127.0.0.1:1", str(tmp_path))
    assert "ephemeral" not in report
    assert all("ephemeral" not in s for s in report["steps"])
