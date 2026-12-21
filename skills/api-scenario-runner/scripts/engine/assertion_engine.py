"""断言引擎 — status_code / jsonpath / header / schema 四类断言 + 通用 _compare。"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

import requests

from .jsonpath_engine import jsonpath_get
from .variable_pool import VariablesPool

log = logging.getLogger("engine.assertion")

try:
    import jsonschema
    from jsonschema import validate as js_validate
except ImportError:
    js_validate = None


def _compare(actual: Any, operator: str, expected: Any) -> tuple[bool, str]:
    if operator == "eq":
        # 变量池解析后可能得到字符串（如 "0"），与数字期望值做宽松比较
        if isinstance(actual, str) and isinstance(expected, (int, float)) \
                and not isinstance(expected, bool):
            try:
                return float(actual) == float(expected), f"{actual} == {expected}"
            except ValueError:
                pass
        return actual == expected, f"{actual} == {expected}"
    if operator == "in":
        if isinstance(expected, (list, tuple, set)):
            if actual in expected:
                return True, f"{actual} in {list(expected)}"
            # 类型不一致时按数值/字符串宽松比较（"0" vs 0）
            for e in expected:
                if str(actual) == str(e):
                    return True, f"{actual} in {list(expected)}"
            return False, f"{actual} in {list(expected)}"
        return False, f"in 操作符要求 expected 为列表"
    if operator == "ne":
        if actual != expected and str(actual) != str(expected):
            return True, f"{actual} != {expected}"
        return False, f"{actual} != {expected}"
    if operator == "gt":
        return actual > expected, f"{actual} > {expected}"
    if operator == "ge":
        return actual >= expected, f"{actual} >= {expected}"
    if operator == "lt":
        return actual < expected, f"{actual} < {expected}"
    if operator == "le":
        return actual <= expected, f"{actual} <= {expected}"
    if operator == "contains":
        if isinstance(actual, str) and isinstance(expected, str):
            return expected in actual, f"'{expected}' in '{actual[:50]}'"
        if isinstance(actual, list):
            return expected in actual, f"{expected} in list"
        return False, f"contains 不支持类型 {type(actual).__name__}"
    if operator == "regex":
        try:
            return bool(re.search(str(expected), str(actual))), f"regex match '{expected}' vs '{str(actual)[:50]}'"
        except re.error as exc:
            return False, f"invalid regex: {exc}"
    if operator == "exists":
        return actual is not None, f"value exists (actual={actual})"
    if operator == "not_exists":
        return actual is None, f"value is None"
    if operator == "type":
        type_map = {
            "string": str, "integer": int, "number": (int, float),
            "boolean": bool, "array": list, "object": dict, "null": type(None),
        }
        expected_cls = type_map.get(str(expected).lower())
        if expected_cls is None:
            return False, f"unknown type '{expected}'"
        ok = isinstance(actual, expected_cls)
        if expected_cls is int and isinstance(actual, bool):
            ok = False
        return ok, f"type={type(actual).__name__} vs expected={expected}"
    if operator == "len_eq":
        ok = len(actual) == expected
        return ok, f"len={len(actual)} == {expected}"
    if operator == "len_gt":
        ok = len(actual) > expected
        return ok, f"len={len(actual)} > {expected}"
    if operator == "len_ge":
        ok = len(actual) >= expected
        return ok, f"len={len(actual)} >= {expected}"
    if operator == "len_le":
        ok = len(actual) <= expected
        return ok, f"len={len(actual)} <= {expected}"
    if operator == "count_eq":
        ok = len(actual) == expected
        return ok, f"count={len(actual)} == {expected}"
    return False, f"unknown operator '{operator}'"


def _safe_truncate(value: Any, limit: int = 200) -> Any:
    s = json.dumps(value, ensure_ascii=False, default=str)
    if len(s) > limit:
        return s[:limit] + "..."
    return value if not isinstance(value, str) else s


def run_status_assertion(response: requests.Response, assertions: dict, vars_pool: VariablesPool) -> dict:
    result = {"type": "status_code", "passed": True, "actual": response.status_code,
              "expected": None, "details": "", "placeholder": True}
    if "status_code" not in assertions:
        return result
    result["placeholder"] = False

    expected_raw = assertions["status_code"]
    if isinstance(expected_raw, str):
        # 变量引用（如 "${expected_status}"）解析后可能是字符串形式的数字
        resolved = vars_pool.resolve(expected_raw)
        try:
            expected_raw = int(resolved)
        except (TypeError, ValueError):
            expected_raw = resolved
    if isinstance(expected_raw, int):
        expected = vars_pool.resolve(expected_raw)
        result["expected"] = expected
        result["passed"] = response.status_code == expected
        result["details"] = f"HTTP {response.status_code} == {expected}"
    elif isinstance(expected_raw, dict) and expected_raw.get("operator") == "in":
        expected = expected_raw.get("expected", [])
        result["expected"] = expected
        result["passed"] = response.status_code in expected
        result["details"] = f"HTTP {response.status_code} in {expected}"
    else:
        # B4：期望值无法解析（非法字面量/不支持的类型）必须 fail closed。
        # 旧实现无 else 分支，passed 保持默认 True，把"断言配置错误"记成通过。
        result["passed"] = False
        result["expected"] = expected_raw
        result["error"] = f"无法解析期望 status_code: {expected_raw!r}"
        result["details"] = "期望 status_code 需为整数或 {operator: in, expected: [...]}"
    return result


def run_jsonpath_assertions(response: requests.Response, assertions: dict, vars_pool: VariablesPool) -> list[dict]:
    results: list[dict] = []
    if "jsonpath" not in assertions:
        return results

    try:
        body = response.json()
    except (ValueError, json.JSONDecodeError):
        for item in assertions["jsonpath"]:
            results.append({"type": "jsonpath", "path": item.get("path"), "passed": False,
                           "error": "response body 不是有效 JSON", "message": item.get("message", "")})
        return results

    for item in assertions["jsonpath"]:
        path = item.get("path", "")
        # 兼容 op/value 与 operator/expected 两种写法（modeler 历史版本混用）
        operator = item.get("operator") or item.get("op") or "eq"
        expected = vars_pool.resolve(
            item.get("expected") if "expected" in item else item.get("value")
        )
        # 变量池会把标量统一转成字符串（"0"），数字期望值需还原为数字再比较
        found, actual = jsonpath_get(body, path)
        if isinstance(expected, str) and isinstance(actual, (int, float)) \
                and not isinstance(actual, bool):
            try:
                expected = float(expected) if "." in expected else int(expected)
            except ValueError:
                pass
        # 反向：期望是数字、实际是数字字符串（如 "0"）时同样按数值比较
        if isinstance(actual, str) and isinstance(expected, (int, float)) \
                and not isinstance(expected, bool):
            try:
                actual = float(actual) if "." in actual else int(actual)
            except ValueError:
                pass
        message = item.get("message", "")

        if not found and operator != "not_exists":
            results.append({"type": "jsonpath", "path": path, "operator": operator,
                           "passed": False, "actual": None, "expected": expected,
                           "details": f"path '{path}' not found", "message": message})
            continue

        passed, details = _compare(actual, operator, expected)
        results.append({"type": "jsonpath", "path": path, "operator": operator,
                       "passed": passed, "actual": _safe_truncate(actual), "expected": expected,
                       "details": details, "message": message})
    return results


def run_header_assertions(response: requests.Response, assertions: dict) -> list[dict]:
    results: list[dict] = []
    if "header" not in assertions:
        return results

    for item in assertions["header"]:
        name = item.get("name", "")
        operator = item.get("operator", "eq")
        expected = item.get("expected")
        message = item.get("message", "")
        actual = response.headers.get(name)

        if actual is None and operator == "not_exists":
            results.append({"type": "header", "name": name, "operator": operator,
                           "passed": True, "actual": None, "expected": expected,
                           "details": f"header '{name}' absent", "message": message})
            continue
        if actual is None:
            results.append({"type": "header", "name": name, "operator": operator,
                           "passed": False, "actual": None, "expected": expected,
                           "details": f"header '{name}' not found", "message": message})
            continue

        passed, details = _compare(actual, operator, expected)
        results.append({"type": "header", "name": name, "operator": operator,
                       "passed": passed, "actual": actual, "expected": expected,
                       "details": details, "message": message})
    return results


def run_schema_assertion(response: requests.Response, assertions: dict) -> dict:
    result = {"type": "schema", "passed": True, "details": "", "placeholder": True}
    if "schema" not in assertions:
        return result
    result["placeholder"] = False
    if js_validate is None:
        result["passed"] = False
        result["details"] = "jsonschema 库未安装 (pip install jsonschema)"
        return result

    try:
        body = response.json()
    except (ValueError, json.JSONDecodeError):
        result["passed"] = False
        result["details"] = "response body 不是有效 JSON"
        return result

    try:
        js_validate(instance=body, schema=assertions["schema"])
        result["passed"] = True
        result["details"] = "schema 校验通过"
    except jsonschema.ValidationError as exc:
        result["passed"] = False
        result["details"] = f"schema 校验失败: {exc.message}"
    except jsonschema.SchemaError as exc:
        result["passed"] = False
        result["details"] = f"schema 本身不合法: {exc.message}"
    return result
