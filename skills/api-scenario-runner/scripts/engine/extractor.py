"""变量提取 + 安全条件求值器 + 步骤 loop 展开。"""
from __future__ import annotations

import ast
import json
import logging
import operator
import re
from typing import Any

import requests

from .assertion_engine import _safe_truncate
from .jsonpath_engine import jsonpath_get
from .redact import redact_scalar
from .variable_pool import VariablesPool

log = logging.getLogger("engine.extractor")


def _apply_transform(value: Any, transform: str) -> Any:
    if not transform:
        return value
    if transform == "toString":
        return str(value)
    if transform == "toInt":
        return int(value)
    if transform == "toFloat":
        return float(value)
    # 模板式转换：如 "Bearer {value}" / "Bearer {}"
    if "{value}" in transform:
        return transform.replace("{value}", str(value))
    if "{}" in transform:
        return transform.replace("{}", str(value), 1)
    return value


def _extract_header(response: requests.Response, header_name: str) -> tuple[bool, Any]:
    if not header_name:
        return False, None
    raw = response.headers.get(header_name)
    if raw is None:
        for hk, hv in response.headers.items():
            if hk.lower() == header_name.lower():
                raw = hv
                break
    if raw is None:
        return False, None
    return True, raw


def _last_key(path_expr: str) -> str:
    parts = [p for p in re.split(r"[.\-\[\]]", path_expr or "") if p and p not in ("$", "*")]
    return parts[-1] if parts else ""


def _deep_search(obj: Any, key: str, max_nodes: int = 5000) -> tuple[bool, Any, str]:
    """按末级字段名 BFS 深搜（K6 兜底）：只返回首个非空命中及其可读路径。"""
    if not key:
        return False, None, ""
    queue: list[tuple[str, Any]] = [("", obj)]
    seen = 0
    while queue:
        prefix, node = queue.pop(0)
        seen += 1
        if seen > max_nodes:
            break
        if isinstance(node, dict):
            if key in node and node[key] is not None:
                return True, node[key], f"{prefix}.{key}".lstrip(".")
            for k, v in node.items():
                if isinstance(v, (dict, list)):
                    queue.append((f"{prefix}.{k}", v))
        elif isinstance(node, list):
            for idx, v in enumerate(node):
                if isinstance(v, (dict, list)):
                    queue.append((f"{prefix}[{idx}]", v))
    return False, None, ""


def extract_vars(response: requests.Response, extract_list: list[dict] | None,
                 vars_pool: VariablesPool, producer: str = "",
                 allow_deep_search: bool = False) -> list[dict]:
    """按 extract 定义从响应中提取变量。

    支持三种取值来源（source 可省略，按字段自动推断）：
      - body（默认，jsonpath）
      - header（如 Location / X-Resource-Id）
      - status（HTTP 状态码）
    可选后处理：regex 单捕获组、default 兜底、transform 类型/模板转换。

    K6：body 精确路径未命中时按末级字段名深搜，命中结果写入 `fallback_candidate`
    （默认只留痕、不注入）；`allow_deep_search=True` 才参与渲染，且标记 inference 证据。
    """
    results: list[dict] = []
    if not extract_list:
        return results

    body: Any = None
    body_error = ""

    for item in extract_list:
        name = item.get("name", "")
        required = bool(item.get("required", True))
        source = item.get("source") or ("header" if item.get("header") else "body")
        found, value, error = False, None, ""
        extra: dict = {}

        if source == "header":
            found, value = _extract_header(response, item.get("header", ""))
            if not found:
                error = f"header '{item.get('header', '')}' not found"
        elif source == "status":
            found, value = True, response.status_code
        else:
            if body is None and not body_error:
                try:
                    body = response.json()
                except (ValueError, json.JSONDecodeError):
                    body_error = "response 不是 JSON"
            if body_error:
                error = body_error
            else:
                jsonpath_expr = item.get("jsonpath", "")
                found, value = jsonpath_get(body, jsonpath_expr)
                if not found:
                    error = f"path '{jsonpath_expr}' not found"
                    # K6：末级字段深搜兜底（记录候选；是否注入由调用方策略决定）
                    cand_found, cand_value, cand_path = _deep_search(
                        body, _last_key(jsonpath_expr))
                    if cand_found:
                        extra = {
                            "fallback_candidate": {
                                "strategy": "deep_search",
                                "path": cand_path,
                                "value": redact_scalar(name, _safe_truncate(cand_value, 100)),
                            },
                            "evidence_kind": "inference",
                        }
                        if allow_deep_search:
                            found, value, error = True, cand_value, ""
                            extra["extraction_fallback"] = "deep_search"

        if found and item.get("regex"):
            match = re.search(item["regex"], str(value))
            if match:
                value = match.group(1) if match.groups() else match.group(0)
            else:
                found, value = False, None
                error = f"regex '{item['regex']}' not matched in {str(value)[:50]}"

        if not found and "default" in item:
            found, value, error = True, item.get("default"), ""

        if not found:
            results.append({"name": name, "source": source, "extracted": False,
                            "required": required, "error": error, "producer": producer,
                            **extra})
            continue

        try:
            value = _apply_transform(value, item.get("transform", ""))
        except (TypeError, ValueError) as exc:
            results.append({"name": name, "source": source, "extracted": False,
                            "required": required, "producer": producer,
                            "error": f"transform 失败: {exc}", **extra})
            continue

        vars_pool.set(name, value, source=producer or None)
        results.append({"name": name, "source": source, "extracted": True,
                        "required": required,
                        "value": redact_scalar(name, _safe_truncate(value, 100)),
                        "producer": producer, **extra})
    return results


_ALLOWED_EXPR_PATTERNS = [
    re.compile(r"^\w+\s*==\s*\S+$"),
    re.compile(r"^\w+\s*!=\s*\S+$"),
    re.compile(r"^\w+\s*(>=|<=|>|<)\s*\S+$"),
    re.compile(r"^\w+\s+in\s+\[.*\]$"),
    re.compile(r"^\w+\s+(and|or)\s+\w+$"),
    re.compile(r"^not\s+\w+$"),
    re.compile(r"^\w+\s*$"),
]

# S2：标识符白名单收紧到"字母开头、无下划线前缀"，杜绝 __class__/__subclasses__ 等
# 魔术属性借 eval 逃逸沙箱（旧实现允许 \w 前缀下划线，`(1).__class__...` 可绕过）。
_ALLOWED_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_MAX_CONDITION_LEN = 300


class ConditionEvaluationError(ValueError):
    """条件表达式无法安全求值。P1-11：调用方应阻断该步骤，而不是默认放行。"""


# L4：条件求值改为 AST 白名单解释执行（不再走 eval）——只允许
# 名称/常量/列表比较/布尔组合/not，属性访问、调用、推导式、下标一律拒绝。
_ALLOWED_CMP_OPS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}


def _eval_condition_node(node: ast.AST, env: dict) -> Any:
    """按白名单解释 AST 节点；不在白名单内的语法直接抛 ConditionEvaluationError。"""
    if isinstance(node, ast.Expression):
        return _eval_condition_node(node.body, env)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if not _ALLOWED_NAME_RE.match(node.id) or node.id not in env:
            raise ConditionEvaluationError(f"条件表达式引用了不可用变量: {node.id}")
        return env[node.id]
    if isinstance(node, (ast.List, ast.Tuple)):
        return [_eval_condition_node(e, env) for e in node.elts]
    if isinstance(node, ast.BoolOp):
        values = [_eval_condition_node(v, env) for v in node.values]
        return all(values) if isinstance(node.op, ast.And) else any(values)
    if isinstance(node, ast.UnaryOp):
        if isinstance(node.op, ast.Not):
            return not _eval_condition_node(node.operand, env)
        if isinstance(node.op, ast.USub):
            value = _eval_condition_node(node.operand, env)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return -value
    if isinstance(node, ast.Compare):
        left = _eval_condition_node(node.left, env)
        for op, comparator in zip(node.ops, node.comparators):
            fn = _ALLOWED_CMP_OPS.get(type(op))
            if fn is None:
                raise ConditionEvaluationError(
                    f"条件表达式包含不允许的比较运算符: {type(op).__name__}")
            right = _eval_condition_node(comparator, env)
            if not fn(left, right):
                return False
            left = right
        return True
    raise ConditionEvaluationError(f"条件表达式包含不允许的语法: {type(node).__name__}")


def _safe_eval_condition(expr: str, context: dict) -> bool:
    if not expr or not isinstance(expr, str):
        return True

    stripped = expr.strip()
    # S2：语法预检 —— 出现魔术名/调用/分组括号一律拒绝（合法表达式无需它们）
    if (len(stripped) > _MAX_CONDITION_LEN
            or "__" in stripped
            or "(" in stripped or ")" in stripped or "}" in stripped):
        raise ConditionEvaluationError(f"条件表达式包含不允许的语法: {expr}")

    for pat in _ALLOWED_EXPR_PATTERNS:
        if pat.match(stripped):
            break
    else:
        raise ConditionEvaluationError(f"不支持的条件表达式: {expr}")

    try:
        tree = ast.parse(stripped, mode="eval")
        env = {k: v for k, v in context.items() if _ALLOWED_NAME_RE.match(k)}
        return bool(_eval_condition_node(tree, env))
    except ConditionEvaluationError:
        raise
    except Exception as exc:  # 解析/求值异常 → fail closed
        raise ConditionEvaluationError(f"条件表达式求值失败: {expr} ({exc})") from exc


def _expand_steps(steps: list[dict], vars_pool: VariablesPool, _depth: int = 0) -> list[dict]:
    if _depth > 5:
        return steps

    expanded: list[dict] = []
    for step in steps:
        if "loop" in step:
            loop_cfg = step["loop"]
            loop_steps = loop_cfg.get("steps", [])
            times = loop_cfg.get("times", 1)
            loop_var = loop_cfg.get("loop_var", "i")
            if isinstance(times, str) and times.startswith("${"):
                times_raw = vars_pool.resolve(times)
                try:
                    times = int(times_raw)
                except Exception:
                    times = 1
            for idx in range(int(times)):
                vars_pool.set(loop_var, idx)
                for ls in loop_steps:
                    expanded.append(ls)
            vars_pool.clear(loop_var)
        else:
            expanded.append(step)
    return expanded
