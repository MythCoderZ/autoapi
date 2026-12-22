"""端到端实测发现的隐形缺陷回归（2026-12-22 第三轮）。

对应真实服务全流程验证中暴露、静态审查与既有单测都未覆盖的问题：
  - H1 场景含 db_asserts 且取证不可用（DB 未连接/未锚定）时不得判 passed
  - H2 编排层对 data_evidence_unavailable 场景阻断
  - H3 property_explore 不得变异认证/前置步骤引用的变量（避免鉴权假红）
  - H4 HTTP 200 包装的业务码鉴权失败归 auth_missing，不判 real_bug
  - H5 passed_scenarios 只计真 passed；passed_with_skips 单列
  - H6 覆盖率三态分区自洽（covered + not_generated = total，uncovered 不做简单相加）
  - H7 passed_with_skips + 观察性失败步骤不再被审计误报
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
):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import engine_runner  # noqa: E402
import orchestrator  # noqa: E402
import property_explore  # noqa: E402
import verify_artifacts as va  # noqa: E402
from engine import step_executor  # noqa: E402


class _Resp:
    status_code = 200
    headers = {"Content-Type": "application/json"}
    text = '{"code":0,"msg":"ok","data":{}}'

    def json(self):  # noqa: D102
        return {"code": 0, "msg": "ok", "data": {}}


# ── H1：DB 取证不可用不得判场景 passed ─────────────────────────────

class TestDbEvidenceUnavailable:
    def _scenario(self) -> dict:
        return {
            "scenario_id": "db_evidence_probe", "priority": "P1", "variables": [],
            "steps": [
                {"name": "get_item", "method": "GET", "path": "/items/1",
                 "_api_id": "GET /items/1", "evidence_kind": "fact",
                 "assertions": {"status_code": 200, "jsonpath": [
                     {"path": "$.code", "operator": "eq", "expected": 0}]}},
                {"name": "create_item", "method": "POST", "path": "/items",
                 "_api_id": "POST /items", "evidence_kind": "fact",
                 "request": {"body": {"name": "x"}},
                 "assertions": {"status_code": 200, "jsonpath": [
                     {"path": "$.code", "operator": "eq", "expected": 0}]},
                 "db_asserts": [{"table": "items", "operator": "exists",
                                 "where": "id = 1"}]},
            ],
        }

    def test_scenario_with_unavailable_db_evidence_is_not_passed(
            self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(step_executor, "_do_http_request",
                            lambda *a, **k: _Resp())
        rep = engine_runner.run_scenario(self._scenario(), "http://127.0.0.1:1",
                                         str(tmp_path))
        assert rep["steps"][1]["status"] == "not_verified"
        assert rep["steps"][1]["data_evidence"]["unavailable"]
        assert rep["summary"]["data_evidence_unavailable"] == 1
        assert rep["final_status"] == "not_verified"

    def test_gate_blocks_data_evidence_unavailable(self, tmp_path: Path):
        payload = {
            "run_id": "r", "data_evidence_unavailable_scenarios": 2,
            "scenarios": [{"scenario_id": "s1", "status": "not_verified"}],
        }
        (tmp_path / "execution_report.json").write_text(
            json.dumps(payload), encoding="utf-8")
        gate = orchestrator._write_gate_decision(
            tmp_path, "full", {"runner": True}, tmp_path, {})
        assert gate["decision"] == "blocked"
        assert "data_evidence_unavailable:2" in gate["blockers"]


# ── H3：属性探索不得破坏认证链 ─────────────────────────────────────

class TestPropertyExploreKeepsAuthChain:
    def _scenario(self, with_business_var: bool) -> dict:
        variables = [
            {"name": "test_username", "value": "test_${rand8}", "strategy": "literal"},
            {"name": "test_password", "value": "Test@1234", "strategy": "literal"},
            {"name": "auto_token", "value": "", "strategy": "literal"},
        ]
        if with_business_var:
            variables.append({"name": "page_size", "value": 10, "strategy": "literal"})
        return {
            "scenario_id": "auth_probe", "priority": "P1",
            "variables": variables,
            "roles": [{"name": "default", "auth": {
                "login_path": "/api/auth/login",
                "login_body": {"username": "${test_username}",
                               "password": "${test_password}"},
            }}],
            "steps": [
                {"name": "prep_register", "method": "POST",
                 "path": "/api/auth/register", "assertions": {"status_code": 200},
                 "request": {"body": {"username": "${test_username}",
                                      "password": "${test_password}"}}},
                {"name": "list_orders", "method": "GET",
                 "path": "/api/orders?size=${page_size}",
                 "assertions": {"status_code": 200}},
            ],
        }

    def test_auth_vars_are_never_mutated(self):
        variants = property_explore.explore_scenario(self._scenario(True),
                                                     max_variants=3)
        assert variants
        for v in variants:
            vals = {x["name"]: x.get("value") for x in v["variables"]}
            assert vals["test_username"] == "test_${rand8}"
            assert vals["test_password"] == "Test@1234"
            assert vals["auto_token"] == ""
            assert v["property_variant"]["name"] == "page_size"

    def test_scenario_with_only_auth_vars_has_no_variants(self):
        assert property_explore.explore_scenario(
            self._scenario(False), max_variants=3) == []


# ── H4：业务码包装的鉴权失败 ───────────────────────────────────────

class TestAuthWrappedBusinessCode:
    def _classify(self, body: str) -> dict:
        sr = {
            "http_response": {"status_code": 200, "body_truncated": body},
            "assertions": [{"passed": False, "type": "jsonpath",
                            "operator": "eq", "path": "$.code",
                            "expected": 0, "actual": 1}],
        }
        step = {"name": "q", "method": "GET", "path": "/x",
                "assertions": {"status_code": 200}, "tags": []}
        return step_executor._classify_failure(sr, step, [])

    @pytest.mark.parametrize("body", [
        json.dumps({"code": 40101, "msg": "未认证或 token 无效/过期"}, ensure_ascii=False),
        json.dumps({"code": 40301, "msg": "未授权 AccessDenied"}, ensure_ascii=False),
        json.dumps({"code": 40001, "msg": "token 已过期"}, ensure_ascii=False),
    ])
    def test_auth_wrapped_failure_is_not_real_bug(self, body: str):
        assert self._classify(body)["category"] == "auth_missing"

    def test_non_auth_business_failure_stays_real_bug(self):
        body = json.dumps({"code": 50000, "msg": "未知异常"}, ensure_ascii=False)
        assert self._classify(body)["category"] == "real_bug"


# ── H5/H7：通过率与审计一致性 ───────────────────────────────────────

class TestPassRateAndAuditConsistency:
    def test_passed_scenarios_excludes_passed_with_skips(self):
        audit = va.Audit()
        doc = {
            "total_scenarios": 2, "passed_scenarios": 1,
            "passed_with_skips_scenarios": 1, "observed_scenarios": 1,
            "scenarios": [{"status": "passed"},
                          {"status": "passed_with_skips"}],
        }
        va._check_aggregate(doc, "execution_report.json", audit)
        assert audit.errors == []
        doc["passed_scenarios"] = 2  # 旧口径：把 passed_with_skips 也算 passed
        va._check_aggregate(doc, "execution_report.json", audit)
        assert any("passed_scenarios" in e["message"] for e in audit.errors)

    def test_passed_with_skips_with_observation_failure_is_consistent(self):
        audit = va.Audit()
        doc = {
            "scenario_id": "s1", "final_status": "passed_with_skips",
            "summary": {"total": 2, "passed": 1, "failed": 0,
                        "defects": None, "observations": 1},
            "steps": [
                {"name": "prep", "status": "passed"},
                {"name": "x", "status": "failed",
                 "failure_classification": {"category": "unknown"}},
            ],
        }
        va._check_scenario_report(doc, "s1_report.json", audit)
        assert audit.errors == []

    def test_passed_with_skips_with_real_bug_is_error(self):
        audit = va.Audit()
        doc = {
            "scenario_id": "s1", "final_status": "passed_with_skips",
            "summary": {"total": 1, "passed": 0, "failed": 1},
            "steps": [
                {"name": "x", "status": "failed",
                 "failure_classification": {"category": "real_bug"}},
            ],
        }
        va._check_scenario_report(doc, "s1_report.json", audit)
        assert any("真实缺陷步骤" in e["message"] for e in audit.errors)

    def test_passed_with_db_unavailable_is_error(self):
        audit = va.Audit()
        doc = {
            "scenario_id": "s1", "final_status": "passed",
            "summary": {"total": 1, "passed": 1, "failed": 0},
            "steps": [
                {"name": "x", "status": "not_verified",
                 "data_evidence": {"unavailable": [{"table": "t", "reason": "DB 未连接"}]}},
            ],
        }
        va._check_scenario_report(doc, "s1_report.json", audit)
        assert any("数据侧取证不可用" in e["message"] for e in audit.errors)


# ── H6：覆盖率分区自洽 ──────────────────────────────────────────────

class TestCoveragePartition:
    def _doc(self) -> dict:
        # 2 个接口：A 生成且通过；B 生成但失败
        return {
            "total_apis_in_registry": 3,
            "covered_apis": 2,
            "covered_api_ids": ["GET /a", "GET /b"],
            "coverage_rate": round(2 / 3, 4),
            "generated_coverage": {"covered_apis": 2, "coverage_rate": round(2 / 3, 4),
                                   "covered_api_ids": ["GET /a", "GET /b"]},
            "passed_coverage": {"passed_apis": 1, "coverage_rate": round(1 / 3, 4),
                                "covered_api_ids": ["GET /a"]},
            "unverified_coverage": {"unverified_apis": 0, "coverage_rate": 0.0,
                                    "covered_api_ids": []},
            "failed_apis": 1,
            "failed_api_ids": ["GET /b"],
            "uncovered_api_ids": ["GET /b", "GET /c"],
            "uncovered_count": 2,
            "uncovered_reason": {
                "not_generated": ["GET /c"],
                "generated_but_failed": ["GET /b"],
                "not_generated_count": 1,
                "generated_but_failed_count": 1,
            },
            "excluded_quarantined": ["GET /c"],
        }

    def test_valid_partition_has_no_error(self):
        audit = va.Audit()
        va._check_coverage(self._doc(), "coverage_report.json", audit)
        assert audit.errors == []

    def test_covered_and_not_generated_overlap_is_error(self):
        doc = self._doc()
        doc["uncovered_reason"]["not_generated"] = ["GET /a"]
        doc["uncovered_api_ids"] = ["GET /a", "GET /b"]
        audit = va.Audit()
        va._check_coverage(doc, "coverage_report.json", audit)
        assert any("交集" in e["message"] for e in audit.errors)

    def test_uncovered_reason_union_mismatch_is_error(self):
        doc = self._doc()
        doc["uncovered_api_ids"] = ["GET /b"]
        audit = va.Audit()
        va._check_coverage(doc, "coverage_report.json", audit)
        assert any("uncovered_reason" in e["message"] for e in audit.errors)
