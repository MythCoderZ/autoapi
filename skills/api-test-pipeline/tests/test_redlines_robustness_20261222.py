"""质量红线自检增强 + 自动业务链回归（审查文档第 19 章）。

守护：
  - §1 JSON Schema 校验失败是一票否决（veto），schema 库/文件缺失降级为 warning
  - §6 三项鲁棒性自检（非幂等回滚 / 外部依赖前置检查 / timeout_ms 合理性）
  - `path_placeholder_left` 不再把 ${var} 误报为残留占位符
  - 写操作告警按 registry DB 证据能力收敛，prep 步骤不误报
  - 自动业务链只取 DDL 证据资源族、多步骤、step name 唯一、补充覆盖定位
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for _p in (ROOT / "skills" / "api-scenario-modeler" / "scripts",
           ROOT / "skills" / "api-test-pipeline" / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import quality_redlines as qr  # noqa: E402
import modeler  # noqa: E402


def _scenario(**over):
    sc = {
        "scenario_id": "scenario_test",
        "description": "红线自检测试场景",
        "priority": "P1",
        "on_failure": "continue",
        "variables": [{"name": "id", "value": "1", "strategy": "literal"}],
        "steps": [{
            "name": "get_one", "method": "GET", "path": "/api/items/${id}",
            "_api_id": "GET /api/items", "evidence_kind": "fact",
            "assertions": {"status_code": 200},
        }],
    }
    sc.update(over)
    return sc


class TestSchemaRedline:
    def test_schema_validation_failed_is_veto(self):
        validator, err = qr._schema_validator()
        assert validator is not None, err
        bad = _scenario(priority="NOT_A_PRIORITY")
        findings = qr.check_scenario(bad, {}, {}, validator=validator, schema_err=err)
        codes = {f["code"] for f in findings}
        assert "schema_validation_failed" in codes
        assert "schema_validation_failed" in qr.VETO_CODES
        veto = [f for f in findings
                if f["code"] in qr.VETO_CODES and f["severity"] == "error"]
        assert veto

    def test_valid_scenario_passes_schema(self):
        validator, err = qr._schema_validator()
        assert validator is not None, err
        assert qr.check_scenario(_scenario(), {}, {}, validator=validator) == []

    def test_schema_unavailable_is_warning_not_veto(self):
        findings = qr.check_scenario(_scenario(), {}, {}, validator=None,
                                     schema_err="jsonschema missing")
        assert any(f["code"] == "schema_validator_unavailable"
                   and f["severity"] == "warning" for f in findings)


class TestPlaceholderFalsePositive:
    def test_dollar_var_is_not_placeholder(self):
        findings = qr.check_scenario(_scenario(), {}, {}, validator=None)
        assert not any(f["code"] == "path_placeholder_left" for f in findings)

    def test_real_placeholder_is_flagged(self):
        sc = _scenario()
        sc["steps"][0]["path"] = "/api/items/{id}"
        findings = qr.check_scenario(sc, {}, {}, validator=None)
        assert any(f["code"] == "path_placeholder_left" for f in findings)


class TestRobustnessChecks:
    def test_write_no_rollback_flagged(self):
        reg = {"interfaces": [{"id": "POST /api/items",
                               "db": {"tables_touched": [
                                   {"table": "items", "operation": "INSERT"}]}}]}
        sc = _scenario(steps=[{
            "name": "create", "method": "POST", "path": "/api/items",
            "_api_id": "POST /api/items", "assertions": {"status_code": 200},
        }])
        findings = qr.check_scenario(sc, reg, {}, validator=None,
                                     db_write_ids=qr._db_write_api_ids(reg))
        assert any(f["code"] == "non_idempotent_no_rollback" for f in findings)
        assert any(f["code"] == "no_teardown_cleanup" for f in findings)

    def test_prep_write_is_not_flagged(self):
        reg = {"interfaces": [{"id": "POST /api/auth/register",
                               "db": {"tables_touched": [
                                   {"table": "sys_user", "operation": "INSERT"}]}}]}
        sc = _scenario(steps=[{
            "name": "prep_register", "method": "POST", "path": "/api/auth/register",
            "_api_id": "POST /api/auth/register", "tags": ["prep", "register"],
            "assertions": {"status_code": 200},
        }])
        findings = qr.check_scenario(sc, reg, {}, validator=None,
                                     db_write_ids=qr._db_write_api_ids(reg))
        codes = {f["code"] for f in findings}
        assert "non_idempotent_no_rollback" not in codes
        assert "no_teardown_cleanup" not in codes

    def test_timeout_ms_out_of_range_flagged(self):
        sc = _scenario(steps=[{
            "name": "slow", "method": "GET", "path": "/api/items",
            "assertions": {"status_code": 200}, "timeout_ms": 10,
        }])
        findings = qr.check_scenario(sc, {}, {}, validator=None)
        assert any(f["code"] == "timeout_ms_unreasonable" for f in findings)

    def test_timeout_ms_absent_is_fine(self):
        findings = qr.check_scenario(_scenario(), {}, {}, validator=None)
        assert not any(f["code"] == "timeout_ms_unreasonable" for f in findings)

    def test_external_call_without_precheck_flagged(self):
        reg = {"interfaces": [{
            "id": "GET /api/items",
            "remote_calls": [{"target": "payment-service"}],
        }]}
        sc = _scenario(steps=[{
            "name": "get", "method": "GET", "path": "/api/items",
            "_api_id": "GET /api/items", "assertions": {"status_code": 200},
        }])
        findings = qr.check_scenario(sc, reg, {}, validator=None)
        assert any(f["code"] == "external_dependency_no_precheck" for f in findings)


@pytest.fixture(scope="module")
def fixtures():
    registry = json.loads((ROOT / "_p1_verify" / "analyzer" /
                           "enriched_registry.json").read_text(encoding="utf-8"))
    odg = json.loads((ROOT / "_p1_verify" / "analyzer" /
                      "odg.json").read_text(encoding="utf-8"))
    return registry, odg


class TestAutoBusinessChains:
    def test_only_ddl_resource_families(self, fixtures):
        registry, odg = fixtures
        chains = modeler.generate_auto_business_chains(
            registry["interfaces"], odg, registry)
        assert chains, "应生成至少一条自动业务链"
        for sc in chains:
            assert sc["chain_source"]["evidence_kind"] == "ddl"
            assert "supplementary" in sc["tags"]
            assert "auto_business_chain" in sc["tags"]

    def test_orders_chain_is_multi_step_and_ordered(self, fixtures):
        registry, odg = fixtures
        chains = modeler.generate_auto_business_chains(
            registry["interfaces"], odg, registry)
        orders = next((c for c in chains
                       if c["chain_source"]["resource_table"] == "orders"), None)
        assert orders is not None
        paths = [s["path"] for s in orders["steps"]]
        create = next(i for i, p in enumerate(paths) if p == "/api/orders")
        pay = next(i for i, p in enumerate(paths) if "/pay" in p)
        assert create < pay, "下单必须在支付之前"

    def test_step_names_unique(self, fixtures):
        registry, odg = fixtures
        chains = modeler.generate_auto_business_chains(
            registry["interfaces"], odg, registry)
        for sc in chains:
            names = [s["name"] for s in sc["steps"]]
            assert len(names) == len(set(names)), f"{sc['scenario_id']} 存在重名 step"

    def test_context_binding_present(self, fixtures):
        registry, odg = fixtures
        chains = modeler.generate_auto_business_chains(
            registry["interfaces"], odg, registry)
        orders = next(c for c in chains
                      if c["chain_source"]["resource_table"] == "orders")
        assert orders.get("context_bindings"), "下单→查单应有 ctx 绑定"
