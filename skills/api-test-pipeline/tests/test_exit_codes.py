"""P0-2 修复测试: 直接调用 orchestrator 真实函数验证门禁与空场景语义。

覆盖:
  - `_write_gate_decision` 对 defect_found / failed / real_bug 产出 blocked
  - not_verified 属报告质量，只进 advisories，不阻断主流程
  - 门禁 blocked 会参与最终退出码（main 判据）
  - 空场景默认阻断，仅在显式 allow_empty 时放行
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _orchestrator():
    """导入真实 orchestrator 模块（而非内联复制逻辑）。"""
    import orchestrator
    return orchestrator


def _write_execution_report(directory: Path, scenarios: list[dict], **extra) -> Path:
    report = {"run_id": "run-test", "scenarios": scenarios}
    report.update(extra)
    path = directory / "execution_report.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    return path


class TestGateDecision:
    """P0-2.1: 场景结论 → gate_decision。"""

    @pytest.mark.parametrize("status", ["defect_found", "failed", "real_bug"])
    def test_bad_scenario_status_blocks(self, tmp_path: Path, status: str):
        _write_execution_report(tmp_path, [{"scenario_id": "s1", "status": status}])
        gate = _orchestrator()._write_gate_decision(
            tmp_path, "full", {"runner": True}, tmp_path, {})
        assert gate["decision"] == "blocked", f"status={status} 应阻断"
        assert any(status in b for b in gate["blockers"])

    def test_not_verified_is_advisory(self, tmp_path: Path):
        """报告质量不阻断主流程：not_verified 只记录在 advisories。"""
        _write_execution_report(
            tmp_path, [{"scenario_id": "s1", "status": "not_verified"}],
            not_verified_scenarios=1)
        gate = _orchestrator()._write_gate_decision(
            tmp_path, "full", {"runner": True}, tmp_path, {})
        assert gate["decision"] == "passed"
        assert gate["blockers"] == []
        assert "scenario_status:not_verified" in gate["advisories"]
        assert "not_verified_scenarios:1" in gate["advisories"]

    def test_passed_allows(self, tmp_path: Path):
        _write_execution_report(tmp_path, [{"scenario_id": "s1", "status": "passed"}])
        gate = _orchestrator()._write_gate_decision(
            tmp_path, "full", {"runner": True}, tmp_path, {})
        assert gate["decision"] == "passed"
        assert gate["blockers"] == []

    def test_stage_failure_blocks(self, tmp_path: Path):
        gate = _orchestrator()._write_gate_decision(
            tmp_path, "full", {"detector": False, "runner": True}, None, {})
        assert gate["decision"] == "blocked"
        assert "stage_failed:detector" in gate["blockers"]

    def test_defect_count_blocks_even_without_scenario_detail(self, tmp_path: Path):
        _write_execution_report(
            tmp_path, [], defect_scenarios=2, not_verified_scenarios=1)
        gate = _orchestrator()._write_gate_decision(
            tmp_path, "full", {"runner": True}, tmp_path, {})
        assert gate["decision"] == "blocked"
        assert "defect_scenarios:2" in gate["blockers"]
        # 报告质量只告警：not_verified 不影响阻断，但必须被记录
        assert "not_verified_scenarios:1" in gate["advisories"]


class TestArtifactGateDefault:
    """第零批：产出物门禁 error 默认阻断（--no-strict-artifacts 才降级为告警）。"""

    def _write_audit(self, directory: Path, errors: int = 1, gaps: int = 0) -> None:
        audit = {
            "summary": {"errors": errors, "warnings": 0},
            "rule_coverage": {
                "apis_missing_negative_scenario": [f"api-{i}" for i in range(gaps)],
                "apis_without_assertion": [],
            },
        }
        (directory / "artifact_audit.json").write_text(json.dumps(audit), encoding="utf-8")

    def test_artifact_errors_block_by_default(self, tmp_path: Path):
        self._write_audit(tmp_path, errors=2)
        gate = _orchestrator()._write_gate_decision(
            tmp_path, "full", {"runner": True}, None, {}, strict_artifacts=True)
        assert gate["decision"] == "blocked"
        assert "artifact_audit_errors:2" in gate["blockers"]

    def test_artifact_errors_advisory_when_disabled(self, tmp_path: Path):
        self._write_audit(tmp_path, errors=2)
        gate = _orchestrator()._write_gate_decision(
            tmp_path, "full", {"runner": True}, None, {}, strict_artifacts=False)
        assert gate["decision"] == "passed"
        assert "artifact_audit_errors:2" in gate["advisories"]

    def test_rule_gaps_block_only_when_strict(self, tmp_path: Path):
        self._write_audit(tmp_path, errors=0, gaps=3)
        strict = _orchestrator()._write_gate_decision(
            tmp_path, "full", {"runner": True}, None, {}, strict_rule=True)
        assert strict["decision"] == "blocked"
        assert "rule_coverage_gaps:3" in strict["blockers"]

        loose = _orchestrator()._write_gate_decision(
            tmp_path, "full", {"runner": True}, None, {})
        assert loose["decision"] == "passed"
        assert "rule_coverage_gaps:3" in loose["advisories"]


class TestEmptyScenarioDirs:
    """P0-2.3: 空场景目录的真实函数行为。"""

    def test_engine_blocks_empty_by_default(self, tmp_path: Path):
        ok, _ = _orchestrator().step_engine_runner(
            [], "http://localhost:8080", None, tmp_path)
        assert ok is False

    def test_engine_allows_empty_when_explicit(self, tmp_path: Path):
        ok, _ = _orchestrator().step_engine_runner(
            [], "http://localhost:8080", None, tmp_path, allow_empty=True)
        assert ok is True

    def test_codegen_blocks_empty_by_default(self, tmp_path: Path):
        ok, _ = _orchestrator().step_codegen_runner(
            [], "restassured_testng", str(tmp_path / "gen"), tmp_path)
        assert ok is False


class TestChangeScopeEmpty:
    """P0-2.3: 仅“变更范围确实无接口”才允许零场景。"""

    def test_missing_change_context_is_not_empty(self, tmp_path: Path):
        assert _orchestrator()._change_scope_is_empty(tmp_path / "missing.json") is False

    def test_empty_api_references(self, tmp_path: Path):
        cc = tmp_path / "change_context.json"
        cc.write_text(json.dumps({"api_references": []}), encoding="utf-8")
        assert _orchestrator()._change_scope_is_empty(cc) is True

    def test_non_empty_api_references(self, tmp_path: Path):
        cc = tmp_path / "change_context.json"
        cc.write_text(json.dumps({"api_references": ["GET /api/orders"]}), encoding="utf-8")
        assert _orchestrator()._change_scope_is_empty(cc) is False
