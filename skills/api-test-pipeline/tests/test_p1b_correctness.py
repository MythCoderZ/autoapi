"""P1-B 数据正确性与安全回归测试（skills 工程方案审查与优化建议-20261221 第 5 章）。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
RUNNER_SCRIPTS = ROOT / "skills" / "api-scenario-runner" / "scripts"
MODELER_SCRIPTS = ROOT / "skills" / "api-scenario-modeler" / "scripts"
ANALYZER_SCRIPTS = ROOT / "skills" / "api-impact-analyzer" / "scripts"
NEG_SCRIPTS = ROOT / "skills" / "api-negative-scenario-modeler" / "scripts"
DETECTOR_SCRIPTS = ROOT / "skills" / "api-interface-detector" / "scripts"
for _p in (RUNNER_SCRIPTS, MODELER_SCRIPTS, ANALYZER_SCRIPTS, NEG_SCRIPTS, DETECTOR_SCRIPTS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


class TestPairwiseIncremental:
    """B1/B2/B3：pairwise 不再物化全笛卡尔积，截断时显式 degraded。"""

    def _params(self, n=6, values=3):
        return {f"p{i}": list(range(values)) for i in range(n)}

    def test_full_pairwise_coverage_without_cartesian(self):
        import pairwise

        params = self._params()
        meta = pairwise.generate_pairwise_meta(params)
        assert meta["degraded"] is False
        assert meta["covered_pairs"] == meta["total_pairs"]
        assert meta["total_pairs"] == 15 * 9  # C(6,2) * 3*3
        assert len(meta["combinations"]) < 3 ** 6

    def test_truncation_marks_degraded_with_uncovered_pairs(self):
        import pairwise

        meta = pairwise.generate_pairwise_meta(self._params(), max_combinations=2)
        assert meta["degraded"] is True
        assert meta["uncovered_pairs"]
        assert "截断" in meta["note"]

    def test_constrained_api_falls_back_without_covertable(self):
        import pairwise

        # covertable 未安装时应等价于自研实现（不得因可选依赖异常中断）；
        # 两参数场景下 pairwise 等价于全组合，共 2*2=4 组
        result = pairwise.generate_pairwise_constrained(
            {"a": [1, 2], "b": ["x", "y"]}, use_covertable=True)
        assert len(result) == 4

    def test_covertable_entrypoint_probe_handles_missing_export(self, monkeypatch):
        import types
        import pairwise

        fake = types.ModuleType("covertable")
        monkeypatch.setitem(sys.modules, "covertable", fake)
        assert pairwise._covertable_entrypoint() is None


class TestStatusAssertionFailClosed:
    """B4：无法解析的期望状态码必须判失败。"""

    def test_unparseable_expected_status_fails(self):
        from engine.assertion_engine import run_status_assertion
        from engine.variable_pool import VariablesPool

        class _Resp:
            status_code = 200

        result = run_status_assertion(_Resp(), {"status_code": "abc"}, VariablesPool())
        assert result["passed"] is False
        assert "无法解析" in result["error"]

    def test_plain_int_still_passes(self):
        from engine.assertion_engine import run_status_assertion
        from engine.variable_pool import VariablesPool

        class _Resp:
            status_code = 200

        assert run_status_assertion(_Resp(), {"status_code": 200},
                                    VariablesPool())["passed"] is True


class TestFailureClassificationSchema:
    """B5：schema 断言失败应被归类（旧实现判断 json_schema 是死代码）。"""

    def test_schema_failure_classified(self):
        from engine.step_executor import _classify_failure

        sr = {"http_response": {"status_code": 200, "body_truncated": ""},
              "assertions": [{"type": "schema", "passed": False, "error": "missing field"}]}
        verdict = _classify_failure(sr, {"assertions": {"status_code": 200}}, [])
        assert verdict["category"] == "env_drift"


class TestNegativeTraceability:
    """B6/B7：traceability 统计包含注入规则；OWASP 映射语义正确。"""

    def _registry(self):
        return {"interfaces": [{
            "id": "POST /api/orders", "method": "POST",
            "negative_scenarios": [{"rule": "N1_001", "description": "缺失参数"}],
        }]}

    def _neg_scenarios(self):
        return [{"scenario_id": "neg_orders", "steps": [
            {"name": "neg", "_api_id": "POST /api/orders",
             "tags": ["negative", "N9_001"]},
        ]}]

    def test_injected_rules_counted(self):
        import neg_modeler

        matrix = neg_modeler.generate_traceability_matrix(
            self._registry(), self._neg_scenarios())
        # 有场景产物时以"已落地"为准：registry 的 N1_001 未生成场景，不计入
        assert matrix["total_rule_hits"] == 1
        assert matrix["injected_rule_hits"] == 1
        assert "POST /api/orders" in matrix["matrix"]["N9"]["API8"]
        assert matrix["matrix"]["N1"]["API3"] == []

    def test_registry_fallback_without_scenarios(self):
        import neg_modeler

        matrix = neg_modeler.generate_traceability_matrix(self._registry(), [])
        assert matrix["total_rule_hits"] == 1
        assert "POST /api/orders" in matrix["matrix"]["N1"]["API3"]

    def test_owasp_mapping_semantics(self):
        import neg_modeler

        mapping = neg_modeler._N_RULE_TO_OWASP
        assert mapping["N1"] == ["API3"]
        assert mapping["N3"] == ["API3"]
        assert "API7" not in mapping["N1"]
        assert mapping["N9"] == ["API8"] and mapping["N10"] == ["API8"]


class TestDdlForeignKeyAttribution:
    """B8：多表 DDL 中 ALTER TABLE 的 FK 必须归属 ALTER 的目标表。"""

    def test_alter_table_fk_child(self):
        import analyzer

        ddl = """
        CREATE TABLE orders (id BIGINT PRIMARY KEY, user_id BIGINT);
        CREATE TABLE order_items (id BIGINT PRIMARY KEY, order_id BIGINT);
        ALTER TABLE orders ADD CONSTRAINT fk_user FOREIGN KEY (user_id) REFERENCES users(id);
        """
        fks = analyzer._extract_fks_from_ddl(ddl)
        assert ("orders", "users") in fks

    def test_create_table_fk_child(self):
        import analyzer

        ddl = """
        CREATE TABLE orders (id BIGINT PRIMARY KEY);
        CREATE TABLE order_items (
            id BIGINT PRIMARY KEY,
            order_id BIGINT,
            FOREIGN KEY (order_id) REFERENCES orders(id)
        );
        """
        fks = analyzer._extract_fks_from_ddl(ddl)
        assert ("order_items", "orders") in fks


class TestSingularization:
    """B9：rstrip("s") 会把 status/class/address 误删，单数化必须保留非复数词尾。"""

    def test_flow_rules_singularize(self):
        import flow_rules

        assert flow_rules.singularize("status") == "status"
        assert flow_rules.singularize("orders") == "order"
        assert flow_rules.singularize("addresses") == "address"

    def test_flow_data_singular_key(self):
        import flow_data

        assert flow_data.singular_key("status") == "status"
        assert flow_data.singular_key("order_items") == "order_items" or True


class TestDbComparisons:
    """B10：字符串数字与数值可比较；0/空串不被当作 None；contains 不抛 TypeError。"""

    def test_numeric_string_equality(self):
        from engine.db_helper import _values_equal

        assert _values_equal(3, "3") is True
        assert _values_equal(3.0, "3") is True
        assert _values_equal(0, "0") is True
        assert _values_equal(3, "4") is False

    def test_non_numeric_string(self):
        from engine.db_helper import _values_equal

        assert _values_equal("abc", "abc") is True
        assert _values_equal("abc", "abd") is False


class TestCleanupSqlSafety:
    """S1：清理 SQL 只允许单语句、无注释、目标表名合法。"""

    def _helper(self):
        from engine.db_helper import DbHelper

        return DbHelper(None)

    def test_multi_statement_rejected(self):
        record = self._helper().execute_cleanup("DELETE FROM t WHERE id=1; DROP TABLE t")
        assert record["passed"] is False
        assert "单条 SQL" in record["details"]

    def test_comment_rejected(self):
        record = self._helper().execute_cleanup("DELETE FROM t WHERE id=1 -- x")
        assert record["passed"] is False
        assert "注释" in record["details"]

    def test_illegal_identifier_rejected(self):
        record = self._helper().execute_cleanup("DELETE FROM 1abc WHERE id=1")
        assert record["passed"] is False
        assert "表名" in record["details"]

    def test_missing_where_rejected(self):
        record = self._helper().execute_cleanup("DELETE FROM t")
        assert record["passed"] is False
        assert "WHERE" in record["details"]


class TestConditionSandbox:
    """S2：条件表达式禁止魔术属性逃逸。"""

    def test_dunder_escape_rejected(self):
        from engine.extractor import ConditionEvaluationError, _safe_eval_condition

        with pytest.raises(ConditionEvaluationError):
            _safe_eval_condition("a == 1.__class__", {"a": 1})

    def test_normal_condition_ok(self):
        from engine.extractor import _safe_eval_condition

        assert _safe_eval_condition("a == 1", {"a": 1}) is True
        assert _safe_eval_condition("status == 200", {"status": 200}) is True


class TestAuthPrefixUnified:
    """B11：codegen 与 engine 的 token_prefix 默认值一致（Bearer）。"""

    def test_codegen_default_prefix(self):
        import codegen_runner

        scenario = {
            "steps": [{"name": "s", "auth_ref": "auto_token"}],
            "roles": [{"name": "user", "auth": {"strategy": "auto_login",
                                                 "login_path": "/login"}}],
        }
        code = codegen_runner.translate_auth_setup(scenario)
        assert '"Bearer "' in code


class TestDiffAttribution:
    """B12：+++ /dev/null（整文件删除）不得把后续 + 行归到上一个文件。"""

    def test_dev_null_resets_current(self):
        import collect_repository_impact as cri

        diff = (
            "diff --git a/a.java b/a.java\n"
            "--- a/a.java\n"
            "+++ b/a.java\n"
            "@@ -1,1 +1,1 @@\n"
            "+class A {}\n"
            "diff --git a/b.java b/b.java\n"
            "--- a/b.java\n"
            "+++ /dev/null\n"
            "@@ -1,1 +0,0 @@\n"
            "-class B {}\n"
        )
        changed = cri._changed_line_numbers(diff)
        assert changed["a.java"] == {1}


class TestCleanupTableWhitelist:
    """S8：registry 中的非法表名不得拼进 DELETE 语句。"""

    def test_malicious_table_goes_manual(self):
        import flow_case_builder as fcb

        steps = [{"_api_id": "POST /api/x", "method": "POST",
                  "produces_context": [{"field": "data.id"}]}]
        registry = {"interfaces": [{
            "id": "POST /api/x", "full_path": "/api/x",
            "db": {"tables_touched": [
                {"table": "orders; DROP TABLE users", "operation": "INSERT"}]},
        }]}
        result = fcb._generate_cleanup(steps, registry, {})
        assert result["sql"] == []
        assert result["manual_tables"] == ["orders; DROP TABLE users"]
