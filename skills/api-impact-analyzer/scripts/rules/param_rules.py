"""参数类 breaking change 规则（纯标准库，零依赖）。

从 detect_breaking_changes.py 拆分而来。只依赖本包 constants，无其他规则模块依赖。
"""

from __future__ import annotations

from .constants import RULE_CATEGORY_PARAM, SEVERITY_BREAKING


def _param_entry_name(entry) -> str:
    if isinstance(entry, dict):
        return entry.get("name", "")
    return str(entry)


def _param_entry_required(entry) -> bool:
    if isinstance(entry, dict):
        return bool(entry.get("required", False))
    return False


def _param_entry_type(entry) -> str:
    if isinstance(entry, dict):
        return (entry.get("type") or "").lower()
    return ""


def _param_entry_location(entry) -> str:
    if isinstance(entry, dict):
        return (entry.get("source") or entry.get("in") or "").lower()
    return ""


def _rule_param_required_added(api_id: str, old_params: list, new_params: list, label: str = "query") -> list[dict]:
    old_map = {_param_entry_name(p): p for p in old_params}
    new_map = {_param_entry_name(p): p for p in new_params}
    results = []
    for name in sorted(new_map.keys()):
        op = old_map.get(name)
        np_ = new_map[name]
        if op is None:
            continue
        if not _param_entry_required(op) and _param_entry_required(np_):
            results.append({
                "rule_id": "param_required_added",
                "type": "param_required_added",
                "api": api_id,
                "severity": SEVERITY_BREAKING,
                "category": RULE_CATEGORY_PARAM,
                "parameter": name,
                "parameter_location": label,
                "impact": f"{label} 参数 {name} 从可选变为必填，旧客户端不发将收到 400",
                "evidence": f"required: false -> true",
            })
    return results


def _rule_param_type_changed(api_id: str, old_params: list, new_params: list, label: str = "query") -> list[dict]:
    old_map = {_param_entry_name(p): p for p in old_params}
    new_map = {_param_entry_name(p): p for p in new_params}
    results = []
    for name in sorted(new_map.keys()):
        op = old_map.get(name)
        np_ = new_map[name]
        if op is None:
            continue
        ot = _param_entry_type(op)
        nt = _param_entry_type(np_)
        if ot and nt and ot != nt:
            results.append({
                "rule_id": "param_type_changed",
                "type": "param_type_changed",
                "api": api_id,
                "severity": SEVERITY_BREAKING,
                "category": RULE_CATEGORY_PARAM,
                "parameter": name,
                "parameter_location": label,
                "old_type": ot,
                "new_type": nt,
                "impact": f"{label} 参数 {name} 类型从 {ot} 变为 {nt}，反序列化可能失败",
                "evidence": f"type: {ot} -> {nt}",
            })
    return results


def _rule_param_location_changed(api_id: str, old_params: list, new_params: list) -> list[dict]:
    old_map = {_param_entry_name(p): p for p in old_params}
    new_map = {_param_entry_name(p): p for p in new_params}
    results = []
    for name in sorted(set(old_map.keys()) & set(new_map.keys())):
        ol = _param_entry_location(old_map[name])
        nl = _param_entry_location(new_map[name])
        if ol and nl and ol != nl:
            results.append({
                "rule_id": "param_location_changed",
                "type": "param_location_changed",
                "api": api_id,
                "severity": SEVERITY_BREAKING,
                "category": RULE_CATEGORY_PARAM,
                "parameter": name,
                "old_location": ol,
                "new_location": nl,
                "impact": f"参数 {name} 位置从 {ol} 变为 {nl}，旧客户端构造请求错误",
                "evidence": f"location: {ol} -> {nl}",
            })
    return results


def _rule_param_enum_shrunk(api_id: str, old_params: list, new_params: list, label: str = "query") -> list[dict]:
    old_map = {_param_entry_name(p): p for p in old_params}
    new_map = {_param_entry_name(p): p for p in new_params}
    results = []
    for name in sorted(set(old_map.keys()) & set(new_map.keys())):
        op = old_map[name]
        np_ = new_map[name]
        if not isinstance(op, dict) or not isinstance(np_, dict):
            continue
        old_enum = set(op.get("enum") or op.get("values") or [])
        new_enum = set(np_.get("enum") or np_.get("values") or [])
        removed = old_enum - new_enum
        if removed:
            results.append({
                "rule_id": "param_enum_shrunk",
                "type": "param_enum_shrunk",
                "api": api_id,
                "severity": SEVERITY_BREAKING,
                "category": RULE_CATEGORY_PARAM,
                "parameter": name,
                "parameter_location": label,
                "removed_values": sorted(str(v) for v in removed),
                "impact": f"{label} 参数 {name} 枚举值收缩，移除 {removed}，旧客户端发送被拒绝",
                "evidence": f"old enum: {sorted(old_enum)}, new enum: {sorted(new_enum)}",
            })
    return results


def _rule_param_range_narrowed(api_id: str, old_params: list, new_params: list, label: str = "query") -> list[dict]:
    old_map = {_param_entry_name(p): p for p in old_params}
    new_map = {_param_entry_name(p): p for p in new_params}
    results = []
    for name in sorted(set(old_map.keys()) & set(new_map.keys())):
        op = old_map[name]
        np_ = new_map[name]
        if not isinstance(op, dict) or not isinstance(np_, dict):
            continue
        narrowed = []
        old_min = op.get("minimum")
        new_min = np_.get("minimum")
        old_max = op.get("maximum")
        new_max = np_.get("maximum")
        if old_min is not None and new_min is not None and new_min > old_min:
            narrowed.append(f"minimum: {old_min} -> {new_min}")
        if old_max is not None and new_max is not None and new_max < old_max:
            narrowed.append(f"maximum: {old_max} -> {new_max}")
        if narrowed:
            results.append({
                "rule_id": "param_range_narrowed",
                "type": "param_range_narrowed",
                "api": api_id,
                "severity": SEVERITY_BREAKING,
                "category": RULE_CATEGORY_PARAM,
                "parameter": name,
                "parameter_location": label,
                "changes": narrowed,
                "impact": f"{label} 参数 {name} 数值范围收紧 ({', '.join(narrowed)})，旧客户端合法值被拒",
                "evidence": "; ".join(narrowed),
            })
    return results


def _rule_param_maxlength_decreased(api_id: str, old_params: list, new_params: list, label: str = "query") -> list[dict]:
    old_map = {_param_entry_name(p): p for p in old_params}
    new_map = {_param_entry_name(p): p for p in new_params}
    results = []
    for name in sorted(set(old_map.keys()) & set(new_map.keys())):
        op = old_map[name]
        np_ = new_map[name]
        if not isinstance(op, dict) or not isinstance(np_, dict):
            continue
        old_ml = op.get("maxLength")
        new_ml = np_.get("maxLength")
        if old_ml is not None and new_ml is not None and new_ml < old_ml:
            results.append({
                "rule_id": "param_maxlength_decreased",
                "type": "param_maxlength_decreased",
                "api": api_id,
                "severity": SEVERITY_BREAKING,
                "category": RULE_CATEGORY_PARAM,
                "parameter": name,
                "parameter_location": label,
                "old_maxlength": old_ml,
                "new_maxlength": new_ml,
                "impact": f"{label} 参数 {name} maxLength 从 {old_ml} 减小到 {new_ml}，长字符串被拒",
                "evidence": f"maxLength: {old_ml} -> {new_ml}",
            })
    return results


def _rule_header_required_added(api_id: str, old_headers: list, new_headers: list) -> list[dict]:
    return _rule_param_required_added(api_id, old_headers, new_headers, label="header")


def _rule_param_style_changed(api_id: str, old_params: list, new_params: list, label: str = "query") -> list[dict]:
    old_map = {_param_entry_name(p): p for p in old_params}
    new_map = {_param_entry_name(p): p for p in new_params}
    results = []
    for name in sorted(set(old_map.keys()) & set(new_map.keys())):
        op = old_map[name]
        np_ = new_map[name]
        if not isinstance(op, dict) or not isinstance(np_, dict):
            continue
        old_style = op.get("style") or op.get("collection_format")
        new_style = np_.get("style") or np_.get("collection_format")
        if old_style and new_style and old_style != new_style:
            results.append({
                "rule_id": "param_style_changed",
                "type": "param_style_changed",
                "api": api_id,
                "severity": SEVERITY_BREAKING,
                "category": RULE_CATEGORY_PARAM,
                "parameter": name,
                "parameter_location": label,
                "old_style": old_style,
                "new_style": new_style,
                "impact": f"{label} 多值参数 {name} 分隔格式变更 {old_style} -> {new_style}",
                "evidence": f"style/collection_format: {old_style} -> {new_style}",
            })
    return results
