"""变量提取 + 安全条件求值器 + 步骤 loop 展开。"""
from __future__ import annotations

import json
import logging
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


def extract_vars(response: requests.Response, extract_list: list[dict] | None,
                 vars_pool: VariablesPool, producer: str = "") -> list[dict]:
    """按 extract 定义从响应中提取变量。

    支持三种取值来源（source 可省略，按字段自动推断）：
      - body（默认，jsonpath）
      - header（如 Location / X-Resource-Id）
      - status（HTTP 状态码）
    可选后处理：regex 单捕获组、default 兜底、transform 类型/模板转换。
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
                            "required": required, "error": error, "producer": producer})
            continue

        try:
            value = _apply_transform(value, item.get("transform", ""))
        except (TypeError, ValueError) as exc:
            results.append({"name": name, "source": source, "extracted": False,
                            "required": required, "producer": producer,
                            "error": f"transform 失败: {exc}"})
            continue

        vars_pool.set(name, value, source=producer or None)
        results.append({"name": name, "source": source, "extracted": True,
                        "required": required,
                        "value": redact_scalar(name, _safe_truncate(value, 100)),
                        "producer": producer})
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

_ALLOWED_VAR_RE = re.compile(r"^[\w.\[\]]+$")


class ConditionEvaluationError(ValueError):
    """条件表达式无法安全求值。P1-11：调用方应阻断该步骤，而不是默认放行。"""


def _safe_eval_condition(expr: str, context: dict) -> bool:
    if not expr or not isinstance(expr, str):
        return True

    for pat in _ALLOWED_EXPR_PATTERNS:
        if pat.match(expr.strip()):
            break
    else:
        raise ConditionEvaluationError(f"不支持的条件表达式: {expr}")

    try:
        code = compile(expr, "<condition>", "eval")
        for const in code.co_consts:
            if isinstance(const, str) and ("import" in const or "__" in const):
                raise ConditionEvaluationError(f"条件表达式包含非法内容: {expr}")
        for name in code.co_names:
            if not _ALLOWED_VAR_RE.match(name):
                raise ConditionEvaluationError(f"条件表达式包含非法标识符: {name}")

        env = {k: v for k, v in context.items()
               if _ALLOWED_VAR_RE.match(k) and not isinstance(v, (dict, list))
               or _ALLOWED_VAR_RE.match(k)}
        result = eval(code, {"__builtins__": {}}, env)
        return bool(result)
    except ConditionEvaluationError:
        raise
    except Exception as exc:  # 求值异常 → fail closed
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
