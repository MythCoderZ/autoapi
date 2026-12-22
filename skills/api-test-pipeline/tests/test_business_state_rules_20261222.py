"""内置业务状态机反例规则内容回归（第 17 章）。

守护 `api-negative-scenario-modeler/patterns/business_state_rules.yaml`：
  - 规则可加载、字段完整、业务码来自 ResultCode.java 真实枚举
  - 每条规则精确命中且只命中一个接口（api_exact 关掉子串兜底）
  - `expected_biz_code` 收紧为 $.code == <code>，不是「非成功码即通过」
  - 非法数值在加载期 fail closed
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

RULES_PATH = (ROOT / "skills" / "api-negative-scenario-modeler" / "patterns"
              / "business_state_rules.yaml")
# ResultCode.java 中与业务状态迁移相关的码，规则文件不得臆造其它值
KNOWN_BIZ_CODES = {40005, 40006, 40007, 40009, 40010, 40011}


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
    rules = neg_modeler.load_business_state_rules(str(RULES_PATH))
    seen: dict[str, dict] = {}
    for r in rules:
        method, path = str(r["api"]).split(" ", 1)
        seen.setdefault(f"{method} {path}", _intf(method, path))
    return {
        "interfaces": list(seen.values()),
        "http_status": {"strategy": "body_code", "success_code": 0},
        "response_format": {"code_field": "code", "success_value": 0},
    }


class TestBuiltinBusinessStateRules:
    def test_load_and_field_completeness(self):
        rules = neg_modeler.load_business_state_rules(str(RULES_PATH))
        assert len(rules) >= 16
        ids = [r["id"] for r in rules]
        assert len(ids) == len(set(ids)), "规则 id 必须唯一（决定 BIZ_STATE variant）"
        for r in rules:
            for field in ("id", "api", "description", "precondition",
                          "expected_status", "expected_biz_code", "risk_level"):
                assert r.get(field) not in (None, ""), f"{r['id']} 缺少 {field}"
            assert r["api_exact"] is True, f"{r['id']} 必须 api_exact 避免子串误命中"
            assert int(r["expected_biz_code"]) in KNOWN_BIZ_CODES, \
                f"{r['id']} 业务码不在 ResultCode.java 中"
            assert r["risk_level"] in ("P0", "P1")

    def test_all_rules_match_exactly_one_interface(self):
        rules = neg_modeler.load_business_state_rules(str(RULES_PATH))
        audit = neg_modeler.business_state_audit(rules, _registry_from_rules())
        assert audit["total"] == len(rules)
        assert audit["unmatched"] == []
        assert len(audit["matched"]) == len(rules)
        for item in audit["matched"]:
            assert len(item["matched_apis"]) == 1, \
                f"{item['id']} 命中多个接口：{item['matched_apis']}"

    def test_api_exact_blocks_prefix_leak(self):
        """POST /api/orders 的规则不得误命中 /api/orders/{id}/pay。"""
        rules = neg_modeler.load_business_state_rules(str(RULES_PATH))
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
        rules = neg_modeler.load_business_state_rules(str(RULES_PATH))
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
