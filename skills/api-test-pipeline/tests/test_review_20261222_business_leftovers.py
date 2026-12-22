"""审查文档第 13 章末尾「仍未处理」项的回归测试（2026-12-22 第二轮）。

对应第 12.8 节第 5 条 / 第 10.3、10.4、10.5 节：
  - R1 cleanup 失败影响结论（默认阻断，--allow-cleanup-failure 降级）
  - R2 DB 断言默认要求 anchor（弱证据 fail closed，--allow-unanchored-db-asserts 降级）
  - R3 造数语义校验（状态前置 / 枚举合法性 / 唯一约束）
  - R4 质量红线可执行自检 + 人工链业务验收 / 自动 CRUD 补充覆盖定位
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for _p in (
    ROOT / "skills" / "api-test-pipeline" / "scripts",
    ROOT / "skills" / "api-scenario-runner" / "scripts",
    ROOT / "skills" / "api-scenario-modeler" / "scripts",
):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from engine.variable_pool import VariablesPool  # noqa: E402
from engine.db_helper import DbHelper, run_db_asserts  # noqa: E402
from engine.auth_handler import AuthHandler  # noqa: E402
from engine import step_executor  # noqa: E402
from engine.preflight_lint import lint_scenario  # noqa: E402
from engine_runner import run_scenario  # noqa: E402


class _FakeDb(DbHelper):
    def __init__(self, connected: bool = True, rows: list[dict] | None = None):
        super().__init__(None)
        self.connected = connected
        self.rows = rows or []
        self.sqls: list[tuple[str, tuple]] = []

    def connect(self) -> bool:  # noqa: D102
        return self.connected

    def query(self, sql: str, params: tuple = ()) -> list[dict]:  # noqa: D102
        self.sqls.append((sql, params))
        return self.rows


class _Resp:
    status_code = 200
    headers = {"Content-Type": "application/json"}
    text = '{"code":0}'

    def json(self):  # noqa: D102
        return {"code": 0}


def _auth():
    return AuthHandler(VariablesPool(), base_url="http://127.0.0.1:1")


def _cleanup_scenario() -> dict:
    """空主链路 + 一条必然失败的清理 SQL（无 WHERE 被安全门拒绝，不连库）。"""
    return {
        "scenario_id": "cleanup_failure_probe", "priority": "P1",
        "steps": [], "variables": {},
        "teardown": {"db_cleanup_after": ["DELETE FROM orders"]},
    }


# ── R2：DB 断言默认要求锚定本次链路 ────────────────────────────────

class TestDbAnchorRequired:
    def test_unanchored_assert_is_rejected_by_default(self):
        db = _FakeDb(connected=True, rows=[{"val": "PAID"}])
        res = run_db_asserts(db, [
            {"table": "orders", "operator": "eq", "column": "status", "expect": "PAID"}],
            VariablesPool())
        assert db.sqls == []
        assert res[0]["state"] == "unavailable"
        assert res[0]["anchor_required"] is True
        assert res[0]["evidence_strength"] == "weak"
        assert "fail closed" in res[0]["details"]

    def test_explicit_opt_in_restores_query(self):
        db = _FakeDb(connected=True, rows=[{"val": "PAID"}])
        res = run_db_asserts(db, [
            {"table": "orders", "operator": "eq", "column": "status", "expect": "PAID"}],
            VariablesPool(), require_anchor=False)
        assert res[0]["state"] == "verified"
        assert db.sqls[-1] == (
            "SELECT status AS val FROM orders WHERE status = %s LIMIT 1", ("PAID",))

    def test_anchored_assert_still_passes_by_default(self):
        pool = VariablesPool()
        pool.set("order_id", 42)
        db = _FakeDb(connected=True, rows=[{"val": "PAID"}])
        res = run_db_asserts(db, [{
            "table": "orders", "operator": "eq", "column": "status", "expect": "PAID",
            "anchor": {"from_step": "create", "from_field": "order_id"}}], pool)
        assert res[0]["state"] == "verified"
        assert res[0]["anchored"] is True
        assert db.sqls[-1][1] == (42,)

    def test_step_with_unanchored_assert_is_not_verified(self, monkeypatch):
        monkeypatch.setattr(step_executor, "_do_http_request", lambda *a, **k: _Resp())
        step = {
            "name": "verify", "method": "GET", "path": "/orders",
            "assertions": {"status_code": 200},
            "db_asserts": [{"table": "orders", "operator": "eq",
                            "column": "status", "expect": "PAID"}],
        }
        sr = step_executor.execute_step(step, "http://127.0.0.1:1", VariablesPool(),
                                        _auth(), _FakeDb(connected=True))
        assert sr["status"] == "not_verified"
        assert sr["data_evidence"]["unanchored"] >= 1
        assert sr["data_evidence"]["unavailable"]

    def test_preflight_lint_anchor_is_error_by_default(self):
        scenario = {"scenario_id": "s1", "steps": [{
            "name": "v", "db_asserts": [{"table": "orders", "operator": "eq",
                                        "column": "status", "expect": "PAID"}]}]}
        strict = lint_scenario(scenario)
        assert strict["anchor_required"] is True
        assert any(f["code"] == "db_assert_missing_anchor" and f["severity"] == "error"
                   for f in strict["findings"])
        assert strict["passed"] is False
        relaxed = lint_scenario(scenario, require_anchor=False)
        assert any(f["code"] == "db_assert_missing_anchor" and f["severity"] == "warning"
                   for f in relaxed["findings"])
        assert relaxed["passed"] is True

    def test_cli_and_orchestrator_have_escape_hatch(self):
        import orchestrator
        args = orchestrator.build_arg_parser().parse_args(
            ["--pipeline", "full", "--repo-path", "."])
        assert args.allow_unanchored_db_asserts is False
        assert args.allow_cleanup_failure is False
        # runner CLI 同样默认严格
        import engine_runner
        p = engine_runner.main.__globals__  # 不直接调用 main，仅确认模块可加载
        assert "run_scenario" in p


# ── R1：cleanup 失败影响结论 ────────────────────────────────────────

class TestCleanupFailureBlocking:
    def test_cleanup_failure_blocks_passed_conclusion(self, tmp_path):
        report = run_scenario(_cleanup_scenario(), "http://127.0.0.1:1", str(tmp_path))
        assert report["summary"]["cleanup_failed"] is True
        assert report["summary"]["cleanup_blocking"] is True
        assert report["final_status"] == "cleanup_failed"
        assert report["cleanup_failure_detail"]["failed_sql"]
        assert report["cleanup_failure_detail"]["blocking"] is True

    def test_explicit_escape_hatch_downgrades_to_advisory(self, tmp_path):
        report = run_scenario(_cleanup_scenario(), "http://127.0.0.1:1", str(tmp_path),
                              allow_cleanup_failure=True)
        assert report["final_status"] == "passed"
        assert report["summary"]["cleanup_blocking"] is False
        assert report["cleanup_failure_detail"]["advisory"] is True

    def test_no_cleanup_failure_keeps_original_conclusion(self, tmp_path):
        scenario = {"scenario_id": "clean", "priority": "P1", "steps": [], "variables": {}}
        report = run_scenario(scenario, "http://127.0.0.1:1", str(tmp_path))
        assert report["summary"]["cleanup_failed"] is False
        assert report["final_status"] == "passed"

    def test_orchestrator_does_not_downgrade_cleanup_failure(self, tmp_path):
        import orchestrator
        rep = tmp_path / "execution_report.json"
        rep.write_text(json.dumps({
            "failed_scenarios": 0, "defect_scenarios": 0,
            "cleanup_failed_scenarios": 1,
            "scenarios": [{"status": "not_verified"}],
        }, ensure_ascii=False), encoding="utf-8")
        assert orchestrator._engine_failures_are_quality_only(tmp_path) is False
        rep.write_text(json.dumps({
            "failed_scenarios": 0, "defect_scenarios": 0,
            "scenarios": [{"status": "not_verified"}],
        }, ensure_ascii=False), encoding="utf-8")
        assert orchestrator._engine_failures_are_quality_only(tmp_path) is True


# ── R3：造数语义校验 ────────────────────────────────────────────────

class TestResolutionConstraints:
    def _resolution(self, value, name="status", kind="sample"):
        row = {"step_index": 0, "target_type": "body", "target_path": name,
               "target_key": f"body.{name}", "value": value, "source_kind": kind}
        return {"resolutions": {f"0:body:{name}": row}, "data_resolutions": [row]}

    def test_enum_violation_is_rejected(self):
        import flow_data
        intf = {"request": {"body_fields": [
            {"name": "status", "type": "string", "enum_values": ["PAID", "UNPAID"]}]}}
        out = flow_data.validate_resolution_constraints(
            self._resolution("EXPIRED"), [intf])
        assert out["rejected"] == 1
        assert out["accepted"] == 0
        assert out["resolutions"] == {}
        assert "enum_violation" in out["violations"][0]["violations"]

    def test_legal_enum_value_is_kept(self):
        import flow_data
        intf = {"request": {"body_fields": [
            {"name": "status", "enum_values": ["PAID", "UNPAID"]}]}}
        out = flow_data.validate_resolution_constraints(
            self._resolution("PAID"), [intf])
        assert out["rejected"] == 0 and out["accepted"] == 1

    def test_state_precondition_and_unique_column(self):
        import flow_data
        intf = {"request": {"body_fields": [{"name": "status"}, {"name": "order_no"}]}}
        resolution = self._resolution("CANCELLED")
        row = {"step_index": 0, "target_type": "body", "target_path": "order_no",
               "target_key": "body.order_no", "value": "A-1", "source_kind": "db_query"}
        resolution["resolutions"]["0:body:order_no"] = row
        resolution["data_resolutions"].append(row)
        registry = {"implicit_constraints": {"tables": {
            "orders": {"unique_columns": ["order_no"]}}}}
        db_config = {"state_constraints": {"status": ["AVAILABLE", "PAID"]}}
        out = flow_data.validate_resolution_constraints(
            resolution, [intf], registry, db_config)
        assert out["rejected"] == 1
        assert out["flagged"] == 1
        codes = [v for v in out["violations"]]
        assert any("state_precondition_violation" in v["violations"] for v in codes)
        assert any(v.get("action") == "flagged" and v.get("requires_precheck") for v in codes)

    def test_resolve_values_filters_illegal_sample_value(self):
        import flow_data
        intf = {"id": "POST /orders", "method": "POST", "full_path": "/orders",
                "request": {"body_fields": [
                    {"name": "status", "type": "string", "enum_values": ["PAID"]}]}}
        samples = {"POST /orders": {"request": {"body": {"status": "EXPIRED"}}}}
        out = flow_data.resolve_values([intf], {}, samples, {}, {})
        assert out["stats"]["constraint_rejected"] == 1
        assert out["data_resolutions"] == []
        assert out["constraint_violations"][0]["action"] == "rejected"

    def test_flow_stage_tracks_violations(self, tmp_path, monkeypatch):
        import flow_stage
        plan = {}
        flow_stage._collect_resolution(plan, {
            "data_resolutions": [{"target_key": "body.status"}],
            "stats": {"resolved": 1, "constraint_rejected": 1},
            "constraint_violations": [{"action": "rejected", "violations": ["enum_violation"]}],
        })
        assert plan["data_constraint_violations"][0]["action"] == "rejected"
        assert plan["data_stats"]["constraint_rejected"] == 1


# ── R4：质量红线可执行自检与场景定位 ────────────────────────────────

class TestQualityRedlines:
    def _scenario(self, **kw):
        sc = {"scenario_id": "auto_crud_1", "priority": "P0", "on_failure": "abort",
              "variables": {}, "steps": [{
                  "name": "create_order", "method": "POST", "path": "/orders",
                  "assertions": {"status_code": 200}, "request": {"body": {"name": "x"}},
                  "db_asserts": [{"table": "orders", "operator": "exists",
                                  "column": "id", "expect": 1}],
              }],
              "teardown": {"db_cleanup_after": ["DELETE FROM orders WHERE id = 1"]}}
        sc.update(kw)
        return sc

    def test_p0_without_db_assert_is_veto(self, tmp_path):
        import quality_redlines as qr
        sc = self._scenario()
        sc["steps"][0].pop("db_asserts")
        result = qr.run_quality_redlines([sc], {}, {}, tmp_path)
        assert result["passed"] is False
        assert any(v["code"] == "p0_no_db_assert" for v in result["veto"])
        assert (tmp_path / "quality_redlines.json").is_file()

    def test_broken_variable_ref_is_veto(self, tmp_path):
        import quality_redlines as qr
        sc = self._scenario()
        sc["steps"][0]["path"] = "/orders/${missing_id}"
        result = qr.run_quality_redlines([sc], {}, {}, tmp_path)
        assert any(v["code"] == "variable_ref_broken" for v in result["veto"])

    def test_coverage_redline_and_scenario_roles(self, tmp_path):
        import quality_redlines as qr
        odg = {"nodes": [{"id": f"api_{i}"} for i in range(10)], "edges": []}
        sc = self._scenario()
        sc["steps"][0]["_api_id"] = "api_1"
        result = qr.run_quality_redlines([sc], {}, odg, tmp_path)
        assert any(f["code"] == "coverage_below_redline" for f in result["findings"])
        assert result["coverage_ratio"] == pytest.approx(0.1)
        roles = result["scenario_roles"]
        assert roles["business_acceptance"]["ready"] is False
        assert roles["supplementary_coverage"]["count"] == 1
        assert "补充覆盖" in roles["note"]

    def test_db_assert_bad_table_is_veto(self, tmp_path):
        import quality_redlines as qr
        sc = self._scenario()
        sc["steps"][0]["db_asserts"][0]["table"] = "OrderEntity"
        registry = {"implicit_constraints": {"tables": {"orders": {}}}}
        result = qr.run_quality_redlines([sc], registry, {}, tmp_path)
        assert any(v["code"] == "db_assert_bad_table" for v in result["veto"])

    def test_strict_flag_is_recorded_and_summary_written(self, tmp_path):
        import quality_redlines as qr
        (tmp_path / "modeling_notes.md").write_text("# notes\n", encoding="utf-8")
        (tmp_path / "coverage_gap_report.md").write_text("# gap\n", encoding="utf-8")
        result = qr.run_quality_redlines([], {}, {}, tmp_path, strict=True)
        assert result["strict"] is True
        assert result["passed"] is True
        lines = "\n".join(qr.summary_lines(result))
        assert "业务验收主路径" in lines and "补充覆盖" in lines

    def test_modeler_passes_strict_redlines_flag(self, tmp_path, monkeypatch):
        import orchestrator
        captured = {}

        def fake_run(cmd, *a, **k):
            captured["cmd"] = cmd
            return 0, ""

        monkeypatch.setattr(orchestrator, "_run", fake_run)
        ok = orchestrator.step_modeler(
            tmp_path / "registry.json", tmp_path / "odg.json", None,
            None, "auto", tmp_path, strict_redlines=True)
        assert ok is True
        assert "--strict-redlines" in captured["cmd"]

    def test_strict_redlines_default_on_with_downgrade_flag(self, tmp_path, monkeypatch):
        """第 17 章：11 项否决清零后 strict-redlines 默认开启，降级口必须显式下发。"""
        import orchestrator
        captured = {}

        def fake_run(cmd, *a, **k):
            captured["cmd"] = cmd
            return 0, ""

        monkeypatch.setattr(orchestrator, "_run", fake_run)
        base = ["--pipeline", "full", "--repo-path", str(tmp_path)]
        args = orchestrator.build_arg_parser().parse_args(base)
        assert args.strict_redlines is True
        assert orchestrator.build_arg_parser().parse_args(
            base + ["--no-strict-redlines"]).strict_redlines is False

        # step_modeler 函数默认值也必须严格，且不传参时不能漏掉 flag
        assert orchestrator.step_modeler(
            tmp_path / "registry.json", tmp_path / "odg.json", None,
            None, "auto", tmp_path) is True
        assert "--strict-redlines" in captured["cmd"]

        assert orchestrator.step_modeler(
            tmp_path / "registry.json", tmp_path / "odg.json", None,
            None, "auto", tmp_path, strict_redlines=False) is True
        assert "--no-strict-redlines" in captured["cmd"]
        assert "--strict-redlines" not in captured["cmd"]

    def test_modeling_notes_declares_positioning(self, tmp_path):
        import modeler
        path = modeler.write_modeling_notes(tmp_path, {}, {}, [], "odg_topology", {})
        text = path.read_text(encoding="utf-8")
        assert "补充覆盖" in text
        assert "业务验收" in text
