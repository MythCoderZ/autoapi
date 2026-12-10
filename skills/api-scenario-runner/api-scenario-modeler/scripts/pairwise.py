#!/usr/bin/env python3
"""Greedy Pairwise Independent Combinatorial Testing generator (纯 Python 标准库, 零依赖).

对多参数请求生成最小覆盖集，保证每个参数对的所有值组合至少出现一次。
贪心算法：每次选择覆盖最多未覆盖 pair 的组合。

用法:
    python pairwise.py --input params.json --output pairs.json
    python pairwise.py --inline '{"productType":["book","electronics"],"payment":["credit","alipay","cod"]}'
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
from typing import Any


def _normalize(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def generate_pairwise(
    parameters: dict[str, list[Any]],
    constraints: list[str] | None = None,
    max_combinations: int | None = None,
) -> list[dict[str, Any]]:
    """Generate pairwise covering set using greedy algorithm.

    Args:
        parameters: {"param_name": [value1, value2, ...], ...}
        constraints: list of constraint expressions (PICT-style IF/THEN).
            Supported syntax:
                IF [P1] = "v1" THEN [P2] <> "v2";
                IF [P1] IN {"v1","v2"} THEN [P3] = "v3";
        max_combinations: hard cap on output size.

    Returns:
        list of parameter dicts, each covering all its parameter values.
    """
    if len(parameters) < 2:
        return [{name: values[0] for name, values in parameters.items()}]

    param_names = list(parameters.keys())
    all_values = [list(parameters[p]) for p in param_names]
    index_of = {name: i for i, name in enumerate(param_names)}

    if constraints:
        constraint_fn = _compile_constraints(constraints, index_of, all_values)
    else:
        constraint_fn = None

    combos = list(itertools.product(*all_values))
    if constraint_fn:
        combos = [c for c in combos if constraint_fn(c)]
    if not combos:
        raise ValueError("No valid combinations after filtering constraints")

    pairs_needed: set[tuple[int, str, int, str]] = set()
    for i, j in itertools.combinations(range(len(param_names)), 2):
        for vi, vj in itertools.product(all_values[i], all_values[j]):
            pairs_needed.add((i, _normalize(vi), j, _normalize(vj)))

    selected: list[tuple] = []
    uncovered = pairs_needed.copy()

    while uncovered:
        if max_combinations and len(selected) >= max_combinations:
            break
        best_combo = None
        best_gain = -1
        for combo in combos:
            gain = 0
            for i, j in itertools.combinations(range(len(param_names)), 2):
                pair = (i, _normalize(combo[i]), j, _normalize(combo[j]))
                if pair in uncovered:
                    gain += 1
            if gain > best_gain:
                best_gain = gain
                best_combo = combo
                if gain == len(uncovered):
                    break
        if best_combo is None or best_gain == 0:
            break
        selected.append(best_combo)
        for i, j in itertools.combinations(range(len(param_names)), 2):
            uncovered.discard((i, _normalize(best_combo[i]), j, _normalize(best_combo[j])))

    return [dict(zip(param_names, combo)) for combo in selected]


def generate_pairwise_constrained(
    parameters: dict[str, list[Any]],
    constraints: list[str] | None = None,
    max_combinations: int | None = None,
    use_covertable: bool = True,
) -> list[dict[str, Any]]:
    """阶段4（4.1）: covertable 约束版 pairwise。

    优先用 covertable（可选依赖，Apache 2.0，纯 Python 无编译依赖）做三值逻辑
    约束求解；covertable 未安装或求解失败时回退到自研 generate_pairwise（向后兼容）。

    Args:
        parameters: {"param_name": [value1, value2, ...], ...}
        constraints: 同 generate_pairwise 的 PICT 风格约束，附加三值逻辑支持
            （covertable 原生处理 None/True/False 谓词）。
        max_combinations: 输出上限。
        use_covertable: 是否优先尝试 covertable（默认 True；CI 无网络时可关）。

    Returns:
        list of parameter dicts。若 covertable 不可用，等价于 generate_pairwise。
    """
    try:
        if use_covertable and len(parameters) >= 2:
            # 延迟导入：covertable 是可选依赖
            import covertable  # noqa: F401  (仅探活)

            result = _generate_with_covertable(parameters, constraints, max_combinations)
            if result is not None:
                return result
            # 求解返回 None（无可行解）时回退自研
    except ImportError:
        pass  # covertable 未安装 → 降级
    except Exception:
        pass  # 任何 covertable 异常 → 降级（不因可选依赖中断）

    return generate_pairwise(parameters, constraints, max_combinations)


def _generate_with_covertable(
    parameters: dict[str, list[Any]],
    constraints: list[str] | None,
    max_combinations: int | None,
) -> list[dict[str, Any]] | None:
    """调用 covertable 生成约束满足的 pairwise 覆盖集。

    covertable 的谓词模型：每个参数值组合满足约束返回 True/False/None（三值逻辑）。
    我们将其 constraints 转换为 covertable 接受的谓词集合；若 covertable 的公开
    API 与预期不符（版本差异），抛出异常由上层降级。

    Returns:
        combinations list，或 None（covertable 判定无可行组合）。
    """
    from covertable import generate as _covertable_generate  # 常见 API: covertable.generate

    # covertable 约束为 callable(combination: dict) -> bool|None
    constraint_fns: list = []
    if constraints:
        for text in constraints:
            fn = _compile_covertable_constraint(text)
            if fn is not None:
                constraint_fns.append(fn)

    # 兜底：covertable.generate 签名随版本不同，尝试常见调用形态
    try:
        combos = _covertable_generate(parameters, constraints=constraint_fns)
    except TypeError:
        combos = _covertable_generate(parameters, constraint_fns)

    if not combos:
        return None
    if max_combinations and len(combos) > max_combinations:
        combos = combos[:max_combinations]
    return list(combos)


def _compile_covertable_constraint(text: str):
    """把 PICT 风格约束文本转为 covertable 谓词（dict -> bool|None）。

    复用 _compile_constraints 的解析：covertable 三值逻辑下，
    约束不满足返回 False；无约束信息返回 None（未知，不剪枝）。
    """
    try:
        compiled_text = text.strip().rstrip(";").strip()

        def predicate(combination: dict) -> bool | None:
            if not compiled_text.upper().startswith("IF"):
                return None
            return _eval_dict_if_then(compiled_text, combination)
        return predicate
    except Exception:
        return None


def _eval_dict_if_then(expr: str, combination: dict) -> bool:
    """对 dict 形式的组合求值 IF/THEN 约束（covertable 谓词内部使用）。

    用绝对偏移解析 IF/THEN 两段，避免 IF 关键字自切片与空格错位问题。
    """
    if_match = _re.search(r"\bIF\b", expr, _re.IGNORECASE)
    if if_match is None:
        return True
    after_if = expr[if_match.end():]
    then_match = _re.search(r"\bTHEN\b", after_if, _re.IGNORECASE)
    if then_match is None:
        return True
    abs_then_start = if_match.end() + then_match.start()
    abs_then_end = if_match.end() + then_match.end()
    if_expr = expr[if_match.end():abs_then_start].strip()
    then_expr = expr[abs_then_end:].strip()
    if _eval_dict_clause(if_expr, combination):
        return _eval_dict_clause(then_expr, combination)
    return True


def _eval_dict_clause(clause: str, combination: dict) -> bool:
    m = _re.match(r'\[([^\]]+)\]\s*(=|<>|!=|IN|NOT\s+IN)\s*(.+)', clause.strip(), _re.IGNORECASE)
    if not m:
        return True
    param_name = m.group(1).strip()
    op = m.group(2).strip().upper().replace(" ", "")
    rhs = m.group(3).strip()
    actual = _normalize(combination.get(param_name))
    if op in ("=", "=="):
        return actual == rhs.strip('"').strip("'")
    if op in ("<>", "!="):
        return actual != rhs.strip('"').strip("'")
    if op == "IN":
        return actual in _parse_set(rhs)
    if op == "NOTIN":
        return actual not in _parse_set(rhs)
    return True


def _compile_constraints(
    constraint_texts: list[str],
    index_of: dict[str, int],
    all_values: list[list[Any]],
):
    """Compile PICT-style constraint expressions into a callable(combo) -> bool."""
    compiled = []
    for text in constraint_texts:
        text = text.strip().rstrip(";").strip()
        if not text.upper().startswith("IF"):
            continue
        compiled.append(text)

    def check(combo: tuple) -> bool:
        for expr in compiled:
            if not _eval_if_then(expr, combo, index_of, all_values):
                return False
        return True

    return check


def _eval_if_then(expr: str, combo: tuple, index_of: dict, all_values: list) -> bool:
    """Evaluate IF [P1] = v1 THEN [P2] <> v2 against a combo tuple.
    Returns True if constraint is satisfied (IF false → vacuously true, THEN must hold when IF true).
    """
    if_match = _parse_clause(expr, "IF", "THEN")
    if if_match is None:
        return True
    after_if = expr[if_match.end():]
    then_match = _parse_clause(after_if.strip(), "THEN", None)
    if then_match is None:
        return True
    # 绝对偏移：after_if.strip() 去掉了前导空格，需补偿回原字符串偏移
    lead = len(after_if) - len(after_if.lstrip())
    abs_then_start = if_match.end() + lead + then_match.start()
    abs_then_end = if_match.end() + lead + then_match.end()

    if_expr = expr[if_match.end():abs_then_start].strip()
    then_expr = expr[abs_then_end:].strip()

    if_result = _eval_clause(if_expr, combo, index_of)
    if not if_result:
        return True
    return _eval_clause(then_expr, combo, index_of)


import re as _re


def _parse_clause(text: str, keyword: str, next_keyword: str | None):
    pattern = rf"\b{keyword}\b"
    match = _re.search(pattern, text, _re.IGNORECASE)
    return match


def _eval_clause(clause: str, combo: tuple, index_of: dict) -> bool:
    """Evaluate a single comparison or membership clause.
    Forms:
        [P1] = "v"        [P1] <> "v"
        [P1] IN {"a","b"}  [P1] NOT IN {"a","b"}
        [P1] != "v"
    """
    m = _re.match(r'\[([^\]]+)\]\s*(=|<>|!=|IN|NOT\s+IN)\s*(.+)', clause.strip(), _re.IGNORECASE)
    if not m:
        return True
    param_name = m.group(1).strip()
    op = m.group(2).strip().upper().replace(" ", "")
    rhs = m.group(3).strip()

    idx = index_of.get(param_name)
    if idx is None:
        return True
    actual = _normalize(combo[idx])

    if op in ("=", "=="):
        expected = rhs.strip('"').strip("'")
        return actual == expected
    elif op in ("<>", "!="):
        expected = rhs.strip('"').strip("'")
        return actual != expected
    elif op == "IN":
        values = _parse_set(rhs)
        return actual in values
    elif op == "NOTIN":
        values = _parse_set(rhs)
        return actual not in values
    return True


def _parse_set(rhs: str) -> set[str]:
    inner = rhs.strip()
    if inner.startswith("{") and inner.endswith("}"):
        inner = inner[1:-1]
    items = _re.findall(r'"([^"]*)"|\'([^\']*)\'|([^,]+)', inner)
    result = set()
    for a, b, c in items:
        val = a or b or c
        if val:
            result.add(val.strip())
    return result


def load_params_from_registry(interface: dict[str, Any]) -> dict[str, list[Any]] | None:
    """Extract parameters with discrete value lists from detector's interface entry.

    Looks at request.body + path params + query params for enum values / type constraints
    that can map to discrete pairwise inputs.

    Handles both path_params/query_params formats:
      - array of strings (["userId", "orderId"]) — schema v4 default
      - array of objects ([{"name": "userId", "type": "integer", ...}]) — rich metadata

    Returns None if not enough parameters (need >= 2 with enumerable values).
    """
    params: dict[str, list[Any]] = {}
    request = interface.get("request") or {}

    request_fields = request.get("fields") or []
    field_by_name: dict[str, dict] = {}
    for field in request_fields:
        if isinstance(field, dict):
            values = _extract_values_from_field(field)
            fname = field.get("name", "")
            if len(values) >= 2 and fname:
                params[fname] = values
            field_by_name[fname] = field

    request = interface.get("request") or {}
    path_params_raw = request.get("path_params") or interface.get("path_params") or []
    query_params_raw = request.get("query_params") or interface.get("query_params") or []

    for pp in path_params_raw:
        values, name = _resolve_param_entry(pp, field_by_name)
        if len(values) >= 2 and name:
            params[name] = values

    for qp in query_params_raw:
        values, name = _resolve_param_entry(qp, field_by_name)
        if len(values) >= 2 and name:
            params[name] = values

    return params if len(params) >= 2 else None


def _resolve_param_entry(entry: Any, field_by_name: dict[str, dict]) -> tuple[list[Any], str]:
    """Handle both string and dict param entries.

    Returns (discrete_values, param_name).
    """
    if isinstance(entry, dict):
        name = entry.get("name", "")
        values = _extract_values_from_field(entry)
        return values, name
    if isinstance(entry, str):
        name = entry
        field_meta = field_by_name.get(name)
        if field_meta:
            values = _extract_values_from_field(field_meta)
            return values, name
        if entry.isdigit():
            return [], name
        return [], name
    return [], ""


def _extract_values_from_field(field: dict[str, Any]) -> list[Any]:
    """Extract candidate discrete values from a field definition.

    Sources: enum_values, java_enum, constraint hints, type-driven defaults.
    """
    values: list[Any] = []

    if "enum_values" in field and field["enum_values"]:
        values.extend(field["enum_values"])
    elif "java_enum" in field and field["java_enum"]:
        values.extend(field["java_enum"])

    if "constraints" in field:
        c = field["constraints"]
        if "size" in c:
            size = c["size"]
            if isinstance(size, dict):
                min_v = size.get("min", 0)
                max_v = size.get("max", 100)
                values.extend([min_v, (min_v + max_v) // 2, max_v])
        if "min" in c and "max" in c and field.get("type", "").lower() in ("integer", "long", "int"):
            values.extend([c["min"], (c["min"] + c["max"]) // 2, c["max"]])

    ftype = field.get("type", "").lower()
    if ftype in ("boolean", "bool") and not values:
        values.extend([True, False])

    return values


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", help="JSON file with parameter definitions")
    parser.add_argument("--inline", help='Inline JSON string, e.g. \'{"p1":["a","b"],"p2":[1,2]}\'')
    parser.add_argument("--constraints", action="append", default=[],
                        help="Constraint expression (can repeat), e.g. 'IF [p1] = \"a\" THEN [p2] <> \"2\"'")
    parser.add_argument("--max", type=int, default=None, help="Max combinations cap")
    parser.add_argument("--output", default=None, help="Output JSON path (default stdout)")
    parser.add_argument("--interface-json", help="Single interface entry from enriched_registry.json")
    args = parser.parse_args()

    if args.interface_json:
        with open(args.interface_json, encoding="utf-8") as f:
            interface = json.load(f)
        params = load_params_from_registry(interface)
        if params is None:
            print("Not enough enumerable parameters for pairwise (need >= 2)", file=sys.stderr)
            return 1
        result = generate_pairwise(params, args.constraints, args.max)
        output = {
            "interface_id": interface.get("id", "unknown"),
            "parameters_covered": list(params.keys()),
            "total_combinations_full": _count_full_combinations(params),
            "total_combinations_pairwise": len(result),
            "reduction_ratio": round(1 - len(result) / max(_count_full_combinations(params), 1), 3),
            "combinations": result,
        }
    elif args.inline:
        params = json.loads(args.inline)
        result = generate_pairwise(params, args.constraints, args.max)
        output = {
            "parameters_covered": list(params.keys()),
            "total_combinations_full": _count_full_combinations(params),
            "total_combinations_pairwise": len(result),
            "reduction_ratio": round(1 - len(result) / max(_count_full_combinations(params), 1), 3),
            "combinations": result,
        }
    elif args.input:
        with open(args.input, encoding="utf-8") as f:
            data = json.load(f)
        if "parameters" in data:
            params = data["parameters"]
            constraints = data.get("constraints", args.constraints)
        else:
            params = data
            constraints = args.constraints
        result = generate_pairwise(params, constraints, args.max)
        output = {
            "parameters_covered": list(params.keys()),
            "total_combinations_full": _count_full_combinations(params),
            "total_combinations_pairwise": len(result),
            "reduction_ratio": round(1 - len(result) / max(_count_full_combinations(params), 1), 3),
            "combinations": result,
        }
    else:
        parser.print_help()
        return 2

    text = json.dumps(output, ensure_ascii=False, indent=2)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        print(text)
    return 0


def _count_full_combinations(params: dict) -> int:
    count = 1
    for values in params.values():
        count *= len(values)
    return count


if __name__ == "__main__":
    raise SystemExit(main())
