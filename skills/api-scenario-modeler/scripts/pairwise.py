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
import logging
import sys
from typing import Any

log = logging.getLogger("pairwise")


def _normalize(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _pair_key(i: int, vi: Any, j: int, vj: Any) -> tuple[int, str, int, str]:
    """参数对唯一键（i<j 归一），避免 (a,b) 与 (b,a) 重复计数。"""
    if i < j:
        return (i, _normalize(vi), j, _normalize(vj))
    return (j, _normalize(vj), i, _normalize(vi))


def _pair_gain(combo: list, uncovered: set) -> int:
    """当前组合可新覆盖的未覆盖 pair 数（None 位置不参与）。"""
    gain = 0
    n = len(combo)
    for i in range(n):
        if combo[i] is None:
            continue
        for j in range(i + 1, n):
            if combo[j] is None:
                continue
            if _pair_key(i, combo[i], j, combo[j]) in uncovered:
                gain += 1
    return gain


def _greedy_fill(seed: dict[int, Any], all_values: list[list[Any]],
                 uncovered: set) -> list:
    """以 seed 为固定位置，逐参数贪心填满组合（增量构造，不物化全笛卡尔积）。"""
    n = len(all_values)
    combo: list = [None] * n
    for idx, val in seed.items():
        if 0 <= idx < n:
            combo[idx] = val
    for i in range(n):
        if combo[i] is not None:
            continue
        best_val, best_gain = all_values[i][0], -1
        for value in all_values[i]:
            combo[i] = value
            gain = _pair_gain(combo, uncovered)
            if gain > best_gain:
                best_val, best_gain = value, gain
        combo[i] = best_val
    return combo


def _satisfy_constraints(combo: list, all_values: list[list[Any]], check) -> list | None:
    """单值替换修复：约束不满足时逐参数尝试其它取值（有界，确定性）。"""
    if check(tuple(combo)):
        return combo
    for idx in range(len(combo)):
        original = combo[idx]
        for value in all_values[idx]:
            if value == original:
                continue
            combo[idx] = value
            if check(tuple(combo)):
                return combo
        combo[idx] = original
    return None


def _pairs_needed(all_values: list[list[Any]]) -> set[tuple[int, str, int, str]]:
    pairs: set[tuple[int, str, int, str]] = set()
    for i, j in itertools.combinations(range(len(all_values)), 2):
        for vi in all_values[i]:
            for vj in all_values[j]:
                pairs.add(_pair_key(i, vi, j, vj))
    return pairs


def _uncovered_detail(uncovered: set, param_names: list[str]) -> list[dict[str, Any]]:
    return [
        {"param_a": param_names[i], "value_a": vi,
         "param_b": param_names[j], "value_b": vj}
        for (i, vi, j, vj) in sorted(uncovered)[:200]
    ]


def generate_pairwise_meta(
    parameters: dict[str, list[Any]],
    constraints: list[str] | None = None,
    max_combinations: int | None = None,
) -> dict[str, Any]:
    """生成 pairwise 覆盖集并返回覆盖度元信息（B2：截断/无解时显式标 degraded）。

    与 generate_pairwise 的区别：不物化全笛卡尔积（B1），改用"未覆盖 pair 派生种子
    + 贪心填充"的增量构造；返回结果里给出未覆盖 pair 清单，避免截断后仍宣称 pairwise。
    """
    param_names = list(parameters.keys())
    if len(parameters) < 2:
        single = {name: values[0] for name, values in parameters.items() if values}
        return {
            "combinations": [single] if single else [],
            "degraded": False,
            "total_pairs": 0,
            "covered_pairs": 0,
            "uncovered_pairs": [],
            "note": "",
            "algorithm": "single_parameter",
        }

    all_values = [list(parameters[p]) for p in param_names]
    if any(not vals for vals in all_values):
        raise ValueError("No valid combinations after filtering constraints")

    pairs_needed = _pairs_needed(all_values)
    total_pairs = len(pairs_needed)
    index_of = {name: i for i, name in enumerate(param_names)}
    check = _compile_constraints(constraints, index_of, all_values) if constraints else None
    norm_lookup = [{_normalize(v): v for v in vals} for vals in all_values]

    selected: list[tuple] = []
    uncovered = pairs_needed.copy()
    while uncovered:
        if max_combinations and len(selected) >= max_combinations:
            break
        best_combo: list | None = None
        best_gain = 0
        # 种子只来自当前未覆盖 pair（最多 64 个），候选规模与参数量线性相关
        for key in itertools.islice(uncovered, 64):
            i, vi, j, vj = key
            seed = {i: norm_lookup[i].get(vi, all_values[i][0]),
                    j: norm_lookup[j].get(vj, all_values[j][0])}
            combo = _greedy_fill(seed, all_values, uncovered)
            if check is not None:
                combo = _satisfy_constraints(combo, all_values, check)
                if combo is None:
                    continue
            gain = _pair_gain(combo, uncovered)
            if gain > best_gain:
                best_combo, best_gain = combo, gain
        if best_combo is None or best_gain <= 0:
            break
        selected.append(tuple(best_combo))
        for key in list(uncovered):
            i, vi, j, vj = key
            if _normalize(best_combo[i]) == vi and _normalize(best_combo[j]) == vj:
                uncovered.discard(key)

    note = ""
    if uncovered and max_combinations:
        note = (f"max_combinations={max_combinations} 截断："
                f"{len(uncovered)}/{total_pairs} 个参数对未覆盖（结果标记 degraded）")
    elif uncovered:
        note = (f"约束无解或种子耗尽：{len(uncovered)}/{total_pairs} 个参数对未覆盖"
                f"（结果标记 degraded）")
    return {
        "combinations": [dict(zip(param_names, combo)) for combo in selected],
        "degraded": bool(uncovered),
        "total_pairs": total_pairs,
        "covered_pairs": total_pairs - len(uncovered),
        "uncovered_pairs": _uncovered_detail(uncovered, param_names),
        "note": note,
        "algorithm": "incremental_greedy",
    }


def generate_pairwise(
    parameters: dict[str, list[Any]],
    constraints: list[str] | None = None,
    max_combinations: int | None = None,
) -> list[dict[str, Any]]:
    """生成 pairwise 覆盖集（只返回组合列表；覆盖度详情见 generate_pairwise_meta）。"""
    return generate_pairwise_meta(parameters, constraints, max_combinations)["combinations"]


def _meta_from_combinations(
    parameters: dict[str, list[Any]],
    combos: list[Any],
    max_combinations: int | None = None,
    algorithm: str = "covertable",
    constrained: bool = False,
) -> dict[str, Any]:
    """把外部算法（covertable）产出的组合换算成统一的覆盖度元信息。"""
    param_names = list(parameters.keys())
    all_values = [list(parameters[p]) for p in param_names]
    pairs_needed = _pairs_needed(all_values)
    covered: set[tuple[int, str, int, str]] = set()
    selected: list[dict] = []
    for combo in combos:
        if max_combinations and len(selected) >= max_combinations:
            break
        if isinstance(combo, dict):
            row = {name: combo.get(name) for name in param_names}
        else:
            row = dict(zip(param_names, combo))
        selected.append(row)
        vals = [row.get(name) for name in param_names]
        for i, j in itertools.combinations(range(len(param_names)), 2):
            covered.add(_pair_key(i, vals[i], j, vals[j]))
    uncovered = pairs_needed - covered
    # 约束版：被约束显式禁止的参数对天然无法覆盖，不应据此判 degraded
    degraded = bool(uncovered) and not constrained
    if constrained and uncovered:
        note = (f"约束版：{len(uncovered)}/{len(pairs_needed)} 个参数对未覆盖"
                f"（其中含约束禁止的组合，不计 degraded）")
    elif uncovered:
        note = f"{len(uncovered)}/{len(pairs_needed)} 个参数对未覆盖（结果标记 degraded）"
    else:
        note = ""
    return {
        "combinations": selected,
        "degraded": degraded,
        "total_pairs": len(pairs_needed),
        "covered_pairs": len(pairs_needed) - len(uncovered),
        "uncovered_pairs": _uncovered_detail(uncovered, param_names),
        "coverage_scope": "constrained" if constrained else "unconstrained",
        "note": note,
        "algorithm": algorithm,
    }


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
    return generate_pairwise_constrained_meta(
        parameters, constraints, max_combinations, use_covertable)["combinations"]


def generate_pairwise_constrained_meta(
    parameters: dict[str, list[Any]],
    constraints: list[str] | None = None,
    max_combinations: int | None = None,
    use_covertable: bool = True,
) -> dict[str, Any]:
    """约束版 pairwise 的带覆盖度版本（B2：截断时同样标注 degraded）。"""
    if use_covertable and len(parameters) >= 2:
        try:
            combos = _generate_with_covertable(parameters, constraints)
        except ImportError:
            combos = None
        except Exception:  # 可选依赖异常一律降级，不影响主流程
            combos = None
        if combos:
            return _meta_from_combinations(
                parameters, combos, max_combinations,
                algorithm="covertable_constrained" if constraints else "covertable",
                constrained=bool(constraints))
    return generate_pairwise_meta(parameters, constraints, max_combinations)


def _covertable_entrypoint():
    """探测 covertable 的真实公开入口（各版本导出名不同，缺失则返回 None）。

    历史实现固定 `from covertable import generate`，该导出并不存在，导致
    ImportError 被吞、增强分支永远降级到自研实现；这里按常见导出名依次探测。
    """
    import covertable

    for name in ("pairwise", "generate", "make", "Coverter", "Covertable"):
        obj = getattr(covertable, name, None)
        if obj is not None and (callable(obj) or hasattr(obj, "make")):
            return obj
    return None


def _generate_with_covertable(
    parameters: dict[str, list[Any]],
    constraints: list[str] | None,
) -> list[Any] | None:
    """调用 covertable 生成约束满足的 pairwise 覆盖集；不可用/无解返回 None。

    B3：covertable 3.x 的 constraints 是「条件字典」而非可调用谓词，且 fn 类型
    （{"operator": "fn", "requires": [...], "evaluate": callable}）是官方支持的
    谓词入口。这里同时提供两种形态，按 attempts 顺序探测，兼容各版本。
    """
    entry = _covertable_entrypoint()
    if entry is None:
        return None

    param_names = list(parameters.keys())
    all_values = [list(parameters[p]) for p in param_names]

    # 先尝试带约束的形态，最后才是无约束（否则会先命中无约束调用，约束被静默丢弃）
    constraint_args: list[Any] = []
    if constraints:
        conds = [c for c in (_compile_covertable_condition(t, param_names)
                             for t in constraints) if c]
        preds = [p for p in (_compile_covertable_constraint(t) for t in constraints) if p]
        if conds:
            constraint_args.append(conds)
        if preds:
            constraint_args.append(preds)
    constraint_args.append(None)

    attempts = []
    for cons in constraint_args:
        attempts.extend([
            lambda c=cons: entry(parameters, constraints=c),
            lambda c=cons: entry(all_values, constraints=c),
            lambda c=cons: entry(parameters, c),
            lambda c=cons: entry(all_values, c),
        ])
    for call in attempts:
        try:
            combos = call()
        except Exception as exc:  # 版本/参数形态不匹配 → 尝试下一种
            log.debug("covertable 调用形态不匹配，降级尝试: %s", exc)
            continue
        if not combos:
            return None
        return [_to_dict_combo(c, param_names) for c in combos]
    return None


def _compile_covertable_condition(text: str, param_names: list[str]) -> dict | None:
    """把 PICT 风格 IF/THEN 约束转成 covertable 3.x 的 fn 条件字典。

    官方条件格式：{"operator": "fn", "requires": [字段...], "evaluate": callable(row)}。
    仅处理 IF/THEN（其余表达式交给自研实现，避免语义不一致）。
    """
    expr = str(text or "").strip().rstrip(";").strip()
    if not expr.upper().startswith("IF"):
        return None
    requires = [name for name in param_names
                if _re.search(r"\[\s*" + _re.escape(name) + r"\s*\]", expr)]
    return {
        "operator": "fn",
        "requires": requires,
        "evaluate": lambda row: bool(_eval_dict_if_then(expr, row)),
    }


def _to_dict_combo(combo: Any, param_names: list[str]) -> dict:
    if isinstance(combo, dict):
        return dict(combo)
    return dict(zip(param_names, combo))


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
    except Exception as exc:  # L5：约束无法编译时不剪枝，但留痕
        log.debug("covertable 约束编译失败（不剪枝）: %r (%s)", text, exc)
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


def _result_payload(params: dict, constraints: list[str], max_combinations: int | None) -> dict:
    """CLI 输出载荷：显式给出 pairwise 覆盖度与 degraded 标记（B2）。"""
    meta = generate_pairwise_meta(params, constraints, max_combinations)
    full = _count_full_combinations(params)
    return {
        "parameters_covered": list(params.keys()),
        "total_combinations_full": full,
        "total_combinations_pairwise": len(meta["combinations"]),
        "reduction_ratio": round(1 - len(meta["combinations"]) / max(full, 1), 3),
        "degraded": meta["degraded"],
        "pair_coverage": {
            "total_pairs": meta["total_pairs"],
            "covered_pairs": meta["covered_pairs"],
            "coverage_rate": (round(meta["covered_pairs"] / meta["total_pairs"], 4)
                              if meta["total_pairs"] else 1.0),
        },
        "uncovered_pairs": meta["uncovered_pairs"],
        "degradation_note": meta["note"],
        "combinations": meta["combinations"],
    }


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
        output = {"interface_id": interface.get("id", "unknown"),
                  **_result_payload(params, args.constraints, args.max)}
    elif args.inline:
        params = json.loads(args.inline)
        output = _result_payload(params, args.constraints, args.max)
    elif args.input:
        with open(args.input, encoding="utf-8") as f:
            data = json.load(f)
        if "parameters" in data:
            params = data["parameters"]
            constraints = data.get("constraints", args.constraints)
        else:
            params = data
            constraints = args.constraints
        output = _result_payload(params, constraints, args.max)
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
