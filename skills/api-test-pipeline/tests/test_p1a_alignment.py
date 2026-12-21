"""P1-A 声明与实现对齐回归测试（skills 工程方案审查与优化建议-20261221 第 4 章）。

覆盖：
  - A2：checkpoint 配置指纹计算 / 落盘 / 指纹不一致时拒绝复用
  - A3：modeler 消费 diff_report（剔除已移除接口 + breaking 明细进入待澄清项）
  - A4：modeling_notes.md / coverage_gap_report.md 真实产出
  - A5：neg_modeler 不再暴露未实现的 --base-scenarios
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
PIPELINE_SCRIPTS = ROOT / "skills" / "api-test-pipeline" / "scripts"
MODELER_SCRIPTS = ROOT / "skills" / "api-scenario-modeler" / "scripts"
NEG_SCRIPTS = ROOT / "skills" / "api-negative-scenario-modeler" / "scripts"
for _p in (PIPELINE_SCRIPTS, MODELER_SCRIPTS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _args(**overrides) -> argparse.Namespace:
    base = dict(
        repo_path=str(ROOT), branch=None, git_diff=None, change_context=None,
        pipeline="full", frontend=None, focus=None, user_stories=None,
        flow_chains=None, runner="engine", codegen_framework="restassured_testng",
    )
    base.update(overrides)
    return argparse.Namespace(**base)


class TestCheckpointFingerprint:
    """A2：checkpoint 指纹 —— 配置变化必须失效上游复用。"""

    def test_same_inputs_same_fingerprint(self):
        import orchestrator

        assert orchestrator.config_fingerprint(_args()) == \
            orchestrator.config_fingerprint(_args())

    @pytest.mark.parametrize("field,value", [
        ("pipeline", "change_driven"),
        ("git_diff", "main..feature"),
        ("focus", "**/controller/**"),
        ("runner", "codegen"),
        ("codegen_framework", "junit5"),
    ])
    def test_changed_input_changes_fingerprint(self, field, value):
        import orchestrator

        assert orchestrator.config_fingerprint(_args()) != \
            orchestrator.config_fingerprint(_args(**{field: value}))

    def test_checkpoint_roundtrip_and_merge(self, tmp_path: Path):
        import orchestrator

        orchestrator.write_checkpoint(tmp_path, "fp-1", {"detect": True})
        data = orchestrator.load_checkpoint(tmp_path)
        assert data["fingerprint"] == "fp-1"
        assert data["stages"]["detect"] is True

        # None 保留历史值，便于分阶段增量写入
        orchestrator.write_checkpoint(tmp_path, "fp-1", {"detect": None, "impact": True})
        data = orchestrator.load_checkpoint(tmp_path)
        assert data["stages"] == {"detect": True, "impact": True}

    def test_may_skip_semantics(self):
        import orchestrator

        # 无 checkpoint：允许（向后兼容）
        assert orchestrator.may_skip_stage("detect", None, "fp") is True
        # 指纹一致：允许
        assert orchestrator.may_skip_stage("detect", "fp", "fp") is True
        # 指纹不一致：拒绝（invalidate_on_change）
        assert orchestrator.may_skip_stage("detect", "old", "new") is False


DIFF_REPORT = {
    "summary": {"added_interfaces": 1, "removed_interfaces": 1,
                "changed_interfaces": 2, "breaking_changes": 1},
    "removed": [{"type": "interface_removed", "api": "GET /api/orders/{id}",
                 "severity": "breaking"}],
    "breaking_changes": [{"type": "response_field_removed",
                          "api": "GET /api/users/{id}", "field": "email",
                          "severity": "breaking"}],
    "major_changes": [],
}


class TestModelerDiffReport:
    """A3：--diff-report 必须真正被消费（此前接收后从未读取）。"""

    def test_load_breaking_changes(self, tmp_path: Path):
        import modeler

        path = tmp_path / "diff_report.json"
        path.write_text(json.dumps(DIFF_REPORT), encoding="utf-8")
        breaking = modeler.load_breaking_changes(str(path))
        assert breaking["removed_apis"] == {"GET /api/orders/{id}"}
        assert breaking["breaking"][0]["field"] == "email"
        assert "删除 1" in modeler._breaking_summary(breaking)

    def test_missing_diff_report_is_noop(self):
        import modeler

        assert modeler.load_breaking_changes(None) == {}
        assert modeler.load_breaking_changes("no_such_file.json") == {}


class TestModelerArtifacts:
    """A4：modeling_notes.md / coverage_gap_report.md 必须有真实内容。"""

    def _registry(self) -> dict:
        return {
            "interfaces": [
                {"id": "GET /api/orders/{id}", "method": "GET",
                 "full_path": "/api/orders/{id}",
                 "db": {"tables_touched": [{"table": "orders", "operation": "SELECT"}]}},
                {"id": "POST /api/orders", "method": "POST",
                 "full_path": "/api/orders",
                 "db": {"tables_touched": [{"table": "orders", "operation": "INSERT"}]}},
                {"id": "GET /api/users/{id}", "method": "GET",
                 "full_path": "/api/users/{id}",
                 "db": {"tables_touched": [{"table": "users", "operation": "SELECT"}]}},
            ]
        }

    def _odg(self) -> dict:
        return {"edges": [
            {"from": "POST /api/orders", "to": "GET /api/orders/{id}",
             "type": "db_write"},
            {"from": "POST /api/orders", "to": "GET /api/users/{id}",
             "type": "param_match"},
        ]}

    def _scenarios(self) -> list[dict]:
        return [{
            "scenario_id": "scenario_orders",
            "priority": "P0",
            "steps": [
                {"name": "create_order", "method": "POST", "path": "/api/orders",
                 "_api_id": "POST /api/orders",
                 "db_asserts": [{"table": "orders", "operator": "exists"}]},
                {"name": "get_order", "method": "GET", "path": "/api/orders/${id}",
                 "_api_id": "GET /api/orders/{id}"},
            ],
        }]

    def test_notes_and_gap_report_written(self, tmp_path: Path):
        import modeler

        notes = modeler.write_modeling_notes(
            tmp_path, self._registry(), self._odg(), self._scenarios(),
            "odg_topology", {"summary": {"removed_interfaces": 0},
                             "breaking": [], "major": []})
        gap = modeler.write_coverage_gap_report(
            tmp_path, self._registry(), self._odg(), self._scenarios())

        notes_text = notes.read_text(encoding="utf-8")
        assert "graph LR" in notes_text and "scenario_orders" in notes_text
        gap_text = gap.read_text(encoding="utf-8")
        assert "覆盖率缺口报告" in gap_text
        # users 表 / GET /api/users/{id} 未被场景覆盖，必须出现在缺口清单里
        assert "GET /api/users/{id}" in gap_text
        assert "`users`" in gap_text


class TestNegModelerParams:
    """A5：未实现的 --base-scenarios 已移除，避免死参数误导。"""

    def test_base_scenarios_arg_removed(self):
        src = (NEG_SCRIPTS / "neg_modeler.py").read_text(encoding="utf-8")
        assert '"--base-scenarios"' not in src


class TestOdgSchemaValidation:
    """A6/A7：odg.json 落盘前按 schema 校验；param 字段与 dependency-injected 边类型已对齐。"""

    @pytest.fixture(autouse=True)
    def _analyzer(self):
        analyzer_scripts = ROOT / "skills" / "api-impact-analyzer" / "scripts"
        if str(analyzer_scripts) not in sys.path:
            sys.path.insert(0, str(analyzer_scripts))
        self.analyzer = pytest.importorskip("analyzer")

    def test_valid_odg_passes(self):
        odg = {"nodes": [], "edges": [], "topological_order": []}
        assert self.analyzer.validate_odg_schema(odg) == []

    def test_param_field_and_dependency_injected_edge_valid(self):
        odg = {
            "nodes": [{"id": "GET /a"}],
            "edges": [{"from": "GET /a", "to": "POST /b",
                       "type": "dependency-injected", "param": "id"}],
            "topological_order": ["GET /a"],
        }
        assert self.analyzer.validate_odg_schema(odg) == []

    def test_invalid_edge_type_detected(self):
        odg = {
            "nodes": [{"id": "GET /a"}],
            "edges": [{"from": "GET /a", "to": "POST /b", "type": "not_a_real_edge"}],
            "topological_order": ["GET /a"],
        }
        errors = self.analyzer.validate_odg_schema(odg)
        assert errors and "not_a_real_edge" in " ".join(errors)
