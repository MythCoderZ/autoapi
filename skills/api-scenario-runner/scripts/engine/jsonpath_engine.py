"""简化 JsonPath — 纯 Python 实现, 支持 $.a.b[0].c 和 [?condition] filter。

如果环境中安装了 jsonpath_ng, 会自动使用它替代自实现版本, 获得完整 JsonPath 语法支持。
"""
from __future__ import annotations

import logging
import re
from typing import Any

log = logging.getLogger("engine.jsonpath")

_JSONPATH_RE = re.compile(r'\.(\w+)|\[(\d+|\"[^\"]*\")\]')

_USE_JSONPATH_NG = False
try:
    from jsonpath_ng.ext import parse as _jp_ext_parse
    _USE_JSONPATH_NG = True
except ImportError:
    pass


def jsonpath_get(data: Any, path: str) -> tuple[bool, Any]:
    """JsonPath 求值, 返回 (found, value)。

    优先使用 jsonpath_ng (如果已安装), 回退到自实现版本。
    """
    if not path or path == "$":
        return True, data

    if _USE_JSONPATH_NG:
        return _jsonpath_ng_get(data, path)
    return _native_jsonpath_get(data, path)


def _jsonpath_ng_get(data: Any, path: str) -> tuple[bool, Any]:
    try:
        expr = _jp_ext_parse(path)
        matches = [m.value for m in expr.find(data)]
        if not matches:
            return False, None
        if len(matches) == 1:
            return True, matches[0]
        return True, matches
    except Exception as exc:
        log.debug("jsonpath_ng 解析失败 '%s', 回退原生实现: %s", path, exc)
        return _native_jsonpath_get(data, path)


def _native_jsonpath_get(data: Any, path: str) -> tuple[bool, Any]:
    if not path.startswith("$"):
        path = "$" + path

    current = data
    pos = 1
    n = len(path)

    while pos < n:
        ch = path[pos]

        if ch == ".":
            pos += 1
            key_start = pos
            while pos < n and (path[pos].isalnum() or path[pos] in "_"):
                pos += 1
            key = path[key_start:pos]
            if not key:
                continue
            if isinstance(current, dict) and key in current:
                current = current[key]
            else:
                return False, None

        elif ch == "[":
            pos += 1
            bracket_content_start = pos
            depth = 1
            in_str = False
            str_char = ""
            while pos < n and depth > 0:
                c = path[pos]
                if in_str:
                    if c == "\\":
                        pos += 1
                    elif c == str_char:
                        in_str = False
                else:
                    if c in ("'", '"'):
                        in_str = True
                        str_char = c
                    elif c == "[":
                        depth += 1
                    elif c == "]":
                        depth -= 1
                pos += 1
            bracket_content = path[bracket_content_start:pos - 1]

            if bracket_content.startswith("?"):
                filter_expr = bracket_content[1:].strip()
                if isinstance(current, list):
                    current = _apply_filter(current, filter_expr)
                    if isinstance(current, list) and len(current) == 0:
                        return False, []
                    if isinstance(current, list) and len(current) == 1:
                        current = current[0]
                else:
                    return False, None
            else:
                idx_str = bracket_content
                if idx_str.startswith('"') or idx_str.startswith("'"):
                    key = idx_str.strip('"\'')
                    if isinstance(current, dict) and key in current:
                        current = current[key]
                    else:
                        return False, None
                else:
                    try:
                        idx = int(idx_str)
                    except ValueError:
                        return False, None
                    if isinstance(current, list) and 0 <= idx < len(current):
                        current = current[idx]
                    else:
                        return False, None

            if pos < n and path[pos] == ".":
                pos += 1

        else:
            pos += 1

    return True, current


def _apply_filter(items: list[Any], expr: str) -> list[Any]:
    results: list[Any] = []

    op_match = re.match(
        r'@\.([A-Za-z_][A-Za-z0-9_.]*)\s*(==|!=|>=|<=|>|<|contains|exists)\s*(.*)',
        expr.strip()
    )

    if not op_match:
        return items

    field_path = op_match.group(1)
    operator = op_match.group(2)
    raw_value = op_match.group(3).strip()

    parsed_value: Any = raw_value
    if raw_value.startswith(("'", '"')) and raw_value.endswith(("'", '"')):
        parsed_value = raw_value[1:-1]
    elif raw_value.lower() == "true":
        parsed_value = True
    elif raw_value.lower() == "false":
        parsed_value = False
    elif raw_value.lower() in ("null", "none"):
        parsed_value = None
    else:
        try:
            parsed_value = float(raw_value) if "." in raw_value else int(raw_value)
        except ValueError:
            parsed_value = raw_value

    for item in items:
        found, field_value = _native_jsonpath_get(item, "$." + field_path)
        if operator == "exists":
            if found:
                results.append(item)
            continue
        if not found:
            continue
        ok = False
        if operator == "==":
            ok = field_value == parsed_value
        elif operator == "!=":
            ok = field_value != parsed_value
        elif operator == ">":
            try:
                ok = float(field_value) > float(parsed_value)
            except (TypeError, ValueError):
                ok = False
        elif operator == ">=":
            try:
                ok = float(field_value) >= float(parsed_value)
            except (TypeError, ValueError):
                ok = False
        elif operator == "<":
            try:
                ok = float(field_value) < float(parsed_value)
            except (TypeError, ValueError):
                ok = False
        elif operator == "<=":
            try:
                ok = float(field_value) <= float(parsed_value)
            except (TypeError, ValueError):
                ok = False
        elif operator == "contains":
            ok = str(parsed_value) in str(field_value) if field_value is not None else False
        if ok:
            results.append(item)

    return results
