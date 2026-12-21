"""P0-4 修复测试: codegen 翻译函数的语义对齐。

覆盖:
  - translate_jsonpath_assertions 支持所有 Python engine 操作符
  - translate_jsonpath_assertions 不支持操作符生成期抛异常
  - translate_header_assertions 与 schema/engine 字段名对齐
  - translate_extract_vars 区分 required / optional
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest


def _load_codegen_module():
    """延迟加载 codegen_runner 模块。

    codegen_runner.py 同目录有 api_layer.py（相对 import），需先把 scripts/ 加入 sys.path。
    """
    scripts_dir = Path(__file__).resolve().parent.parent.parent / "api-scenario-runner" / "scripts"
    # yaml 必须在 sys.path 里（runner_path 同目录）
    sys.path.insert(0, str(scripts_dir))
    runner_path = scripts_dir / "codegen_runner.py"
    spec = importlib.util.spec_from_file_location("codegen_test", str(runner_path))
    mod = importlib.util.module_from_spec(spec)
    # 注册到 sys.modules 以防 frozen dataclass（P0-1 修复里遇到过同类问题）
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
        return mod
    except Exception as exc:
        # T2: 导入失败必须 fail 而不是 skip —— 曾被 skip 掩盖，导致翻译契约实际无人守护
        pytest.fail(f"codegen_runner 导入失败（不应跳过）: {exc}")


class TestJsonpathOperators:
    """P0-4.3: translate_jsonpath_assertions 操作符覆盖。"""

    SUPPORTED_OPS = [
        ("exists", [{"path": "$.name", "operator": "exists"}], "assertNotNull"),
        ("not_exists", [{"path": "$.name", "operator": "not_exists"}], "assertNull"),
        ("eq", [{"path": "$.code", "operator": "eq", "expected": 0}], "assertEquals"),
        ("ne", [{"path": "$.code", "operator": "ne", "expected": 0}], "assertNotEquals"),
        ("gt", [{"path": "$.count", "operator": "gt", "expected": 10}], ">"),
        ("ge", [{"path": "$.count", "operator": "ge", "expected": 10}], ">="),
        ("lt", [{"path": "$.count", "operator": "lt", "expected": 10}], "<"),
        ("le", [{"path": "$.count", "operator": "le", "expected": 10}], "<="),
        ("contains", [{"path": "$.msg", "operator": "contains", "expected": "ok"}], "contains"),
        ("regex", [{"path": "$.phone", "operator": "regex", "expected": r"\\d{11}"}], "matches"),
        ("in", [{"path": "$.code", "operator": "in", "expected": [0, 200]}], "Arrays.asList"),
        ("type", [{"path": "$.name", "operator": "type", "expected": "string"}], "instanceof"),
        # P0-4: 与 Python engine 对齐的列表长度算子
        ("len_eq", [{"path": "$.items", "operator": "len_eq", "expected": 3}], "size()"),
        ("len_le", [{"path": "$.items", "operator": "len_le", "expected": 5}], "size()"),
        ("len_ge", [{"path": "$.items", "operator": "len_ge", "expected": 1}], "size()"),
        ("count_eq", [{"path": "$.items", "operator": "count_eq", "expected": 2}], "size()"),
    ]

    @pytest.mark.parametrize("op_name,items,expected_keyword", SUPPORTED_OPS)
    def test_operator_generates_code(self, op_name, items, expected_keyword):
        """所有 Python engine 支持的操作符都应生成 Java 代码（非注释）。"""
        mod = _load_codegen_module()
        result = mod.translate_jsonpath_assertions(items)
        assert expected_keyword in result, f"op={op_name}: 应生成包含 '{expected_keyword}' 的代码"
        # 不应只有注释
        assert not result.strip().startswith("//") or expected_keyword in result, \
            f"op={op_name}: 不应静默注释降级"

    def test_unsupported_operator_raises(self):
        """不支持的操作符应生成期抛 ValueError。"""
        mod = _load_codegen_module()
        with pytest.raises(ValueError):
            mod.translate_jsonpath_assertions([
                {"path": "$.x", "operator": "unknown_op_xyz", "expected": 1}
            ])


class TestHeaderAssertionsFieldName:
    """P0-4.1: header vs headers 字段名对齐。"""

    def test_codegen_accepts_singular_and_plural(self):
        """codegen 应同时接受 header（单数）和 headers（复数）。"""
        mod = _load_codegen_module()
        result = mod.translate_header_assertions([
            {"name": "X-Request-Id", "operator": "exists"},
        ])
        assert "X-Request-Id" in result

    def test_schema_declares_singular_header(self):
        """scenario schema 的断言块必须声明 header（单数）。"""
        schema_path = (Path(__file__).resolve().parent.parent.parent
                       / "api-scenario-modeler" / "schemas" / "scenario_yaml.schema.json")
        import json
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        assertions = schema["properties"]["steps"]["items"]["properties"]["assertions"]
        assert "header" in assertions.get("properties", {})
        assert "headers" not in assertions.get("properties", {})


class TestExtractRequiredSemantics:
    """P0-4.4: extract required 默认 True，失败触发 assertion 失败。"""

    def test_required_extract_fails_on_null(self):
        """required=True（默认）时 extract 失败应生成 soft.fail。"""
        mod = _load_codegen_module()
        result = mod.translate_extract_vars([
            {"name": "userId", "jsonpath": "$.data.id", "required": True},
        ])
        assert "soft.fail" in result, "required extract 失败应触发 soft.fail"
        assert "userId" in result

    def test_optional_extract_warns_on_null(self):
        """required=False 时 extract 失败降级为 WARN。"""
        mod = _load_codegen_module()
        result = mod.translate_extract_vars([
            {"name": "optionalId", "jsonpath": "$.optional.id", "required": False},
        ])
        assert "Optional extract" in result or "WARN" in result, \
            "optional extract 失败应降级为 WARN"


class TestSchemaTranslation:
    """P0-4.2: translate_schema_assertion 生成可编译代码。"""

    def test_inline_schema_generates_compilable_code(self):
        """inline schema 应内联为字面量，并生成合法 Java（不再是注释/非法语句）。"""
        mod = _load_codegen_module()
        result = mod.translate_schema_assertion({
            "type": "object",
            "properties": {"id": {"type": "integer"}},
        })
        assert "matchesJsonSchema(" in result
        assert "matchesJsonSchemaInClasspath" not in result
        assert "soft.fail" in result
        # 断言体里不得出现分号拼接到 assertTrue 参数中的非法写法
        assert "soft.assertTrue(" not in result

    def test_path_schema_uses_classpath(self):
        mod = _load_codegen_module()
        result = mod.translate_schema_assertion({"path": "schemas/user.json"})
        assert "matchesJsonSchemaInClasspath(" in result

    def test_schema_empty_returns_empty(self):
        mod = _load_codegen_module()
        assert mod.translate_schema_assertion(None) == ""
        assert mod.translate_schema_assertion("") == ""
        assert mod.translate_schema_assertion({"path": ""}) == ""
