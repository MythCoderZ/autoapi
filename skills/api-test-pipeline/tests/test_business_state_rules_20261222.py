"""业务状态机反例规则机制回归（第 17 章）。

守护 neg_modeler 的 `--business-state-rules` 加载/匹配/断言机制：
  - 通用示例模板可加载、字段完整、api_exact 精确匹配
  - `expected_biz_code` 收紧为 $.code == <code>，不是「非成功码即通过」
  - 非法数值在加载期 fail closed

注意：具体项目的业务规则（含业务码）属于该项目自身资产，不在 skills 内置。
本测试只用 `patterns/business_state_rules.example.yaml` 这份**通用示例模板**
验证机制，不绑定任何靶场的业务码。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
for _p in (ROOT / "skills" / "api-negative-scenario-modeler" / "scripts",
           ROOT / "skills" / "api-test-pipeline" / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import neg_modeler  # noqa: E402

EXAMPLE_PATH = (ROOT / "skills" / "api-negative-scenario-modeler" / "patterns"
                / "business_state_rules.example.yaml")


def _intf(method: str, path: str) -> dict:
    return {
        "id": f"{method} {path}@DemoController:1", "controller": "DemoController",
        "method": method, "path": path, "full_path": path, "auth_required": True,
        "annotation_sources": [], "db": {"tables_touched": []},
        "request": {"body_type": "", "body_fields": [], "path_params": [],
                    "query_params": [], "fields": []},
        "response": {"status_codes": [200], "body_fields": []},
    }


def _registry_from_rules() -> dict:
    rules = neg_modeler.load_business_state_rules(str(EXAMPLE_PATH))
    seen: dict[str, dict] = {}
    for r in rules:
        method, path = str(r["api"]).split(" ", 1)
        seen.setdefault(f"{method} {path}", _intf(method, path))
    return {
        "interfaces": list(seen.values()),
        "http_status": {"strategy": "body_code", "success_code": 0},
        "response_format": {"code_field": "code", "success_value": 0},
    }


class TestBusinessStateRulesMechanism:
    def test_example_template_load_and_field_completeness(self):
        rules = neg_modeler.load_business_state_rules(str(EXAMPLE_PATH))
        assert len(rules) >= 1
        ids = [r["id"] for r in rules]
        assert len(ids) == len(set(ids)), "规则 id 必须唯一（决定 BIZ_STATE variant）"
        for r in rules:
            for field in ("id", "api", "description", "precondition",
                          "expected_status", "expected_biz_code", "risk_level"):
                assert r.get(field) not in (None, ""), f"{r['id']} 缺少 {field}"
            assert r["api_exact"] is True, f"{r['id']} 必须 api_exact 避免子串误命中"
            assert isinstance(r["expected_biz_code"], int)
            assert r["risk_level"] in ("P0", "P1")

    def test_all_rules_match_exactly_one_interface(self):
        rules = neg_modeler.load_business_state_rules(str(EXAMPLE_PATH))
        audit = neg_modeler.business_state_audit(rules, _registry_from_rules())
        assert audit["total"] == len(rules)
        assert audit["unmatched"] == []
        assert len(audit["matched"]) == len(rules)
        for item in audit["matched"]:
            assert len(item["matched_apis"]) == 1, \
                f"{item['id']} 命中多个接口：{item['matched_apis']}"

    def test_api_exact_blocks_prefix_leak(self):
        """POST /api/orders 的规则不得误命中 /api/orders/{id}/pay。"""
        rules = neg_modeler.load_business_state_rules(str(EXAMPLE_PATH))
        rule = next(r for r in rules if r["api"] == "POST /api/orders")
        create = _intf("POST", "/api/orders")
        pay = _intf("POST", "/api/orders/{id}/pay")
        assert neg_modeler._biz_rule_matches_intf(rule, create) is True
        assert neg_modeler._biz_rule_matches_intf(rule, pay) is False
        loose = dict(rule)
        loose.pop("api_exact")
        assert neg_modeler._biz_rule_matches_intf(loose, pay) is True, \
            "去掉 api_exact 应恢复子串兜底（守护该开关的存在意义）"

    def test_expected_biz_code_is_exact_assertion(self):
        rules = neg_modeler.load_business_state_rules(str(EXAMPLE_PATH))
        registry = _registry_from_rules()
        negative, _ = neg_modeler.build_negative_scenarios(
            registry, {"edges": []}, None, rules)
        biz_steps = [s for sc in negative for s in sc["steps"]
                     if "BIZ_STATE" in (s.get("tags") or [])]
        assert len(biz_steps) == len(rules)
        expected = {int(r["expected_biz_code"]) for r in rules}
        seen: set[int] = set()
        for st in biz_steps:
            jp = st["assertions"].get("jsonpath") or []
            eq = [a for a in jp if a.get("operator") == "eq"]
            assert len(eq) == 1, f"{st['name']} 应有一条精确业务码断言"
            assert eq[0]["path"] == "$.code"
            seen.add(eq[0]["expected"])
            assert st["evidence_kind"] == "plan"
            assert f"业务码 {eq[0]['expected']}" in st["close_condition"]
        assert seen == expected

    def test_invalid_numeric_field_fails_closed(self, tmp_path: Path):
        bad = tmp_path / "bad.yaml"
        bad.write_text(yaml.safe_dump({"rules": [
            {"id": "BSX", "api": "POST /api/orders", "expected_biz_code": "not-an-int"}
        ]}, allow_unicode=True), encoding="utf-8")
        with pytest.raises(ValueError, match="expected_biz_code"):
            neg_modeler.load_business_state_rules(str(bad))

    def test_skills_has_no_range_business_rules(self):
        """skills/ 不得内置具体项目的业务状态机规则，只允许通用示例模板。"""
        patterns = ROOT / "skills" / "api-negative-scenario-modeler" / "patterns"
        concrete = patterns / "business_state_rules.yaml"
        assert not concrete.exists(), \
            "skills 中不应存在具体项目规则；请放到该项目自身目录（如 project/）"
        assert (patterns / "business_state_rules.example.yaml").exists()
