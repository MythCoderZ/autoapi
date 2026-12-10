"""Schema 相关 breaking change 规则（纯标准库，零依赖）。

从 detect_breaking_changes.py 拆分而来。只依赖本包 constants，无其他规则模块依赖。
"""

from __future__ import annotations

from .constants import RULE_CATEGORY_SCHEMA, SEVERITY_BREAKING, SEVERITY_MAJOR


def _schema_fields(schema: dict | None) -> list[dict]:
    if not isinstance(schema, dict):
        return []
    props = schema.get("properties")
    if isinstance(props, list):
        return [f for f in props if isinstance(f, dict)]
    if isinstance(props, dict):
        direct = props.get("fields")
        if isinstance(direct, list):
            return [f for f in direct if isinstance(f, dict)]
        return [{"name": k, **(v if isinstance(v, dict) else {})} for k, v in props.items()]
    direct = schema.get("fields")
    if isinstance(direct, list):
        return [f for f in direct if isinstance(f, dict)]
    body_fields = schema.get("body_fields")
    if isinstance(body_fields, list):
        return [f if isinstance(f, dict) else {"name": str(f)} for f in body_fields]
    return []


def _rule_schema_type_changed(api_id: str, schema_label: str, old_schema: dict, new_schema: dict) -> list[dict]:
    old_fields = {f.get("name"): f for f in _schema_fields(old_schema)}
    new_fields = {f.get("name"): f for f in _schema_fields(new_schema)}
    results = []
    for fname in sorted(set(old_fields.keys()) & set(new_fields.keys())):
        of = old_fields[fname]
        nf = new_fields[fname]
        ot = (of.get("type") or "").lower()
        nt = (nf.get("type") or "").lower()
        if ot and nt and ot != nt:
            results.append({
                "rule_id": "schema_type_changed",
                "type": "schema_type_changed",
                "api": api_id,
                "severity": SEVERITY_BREAKING,
                "category": RULE_CATEGORY_SCHEMA,
                "schema_label": schema_label,
                "field": fname,
                "old_type": ot,
                "new_type": nt,
                "impact": f"{schema_label} 字段 {fname} 类型从 {ot} 变为 {nt}，反序列化失败",
                "evidence": f"type: {ot} -> {nt}",
            })
    return results


def _rule_schema_required_field_added(api_id: str, schema_label: str, old_schema: dict, new_schema: dict) -> list[dict]:
    old_fields = {f.get("name"): f for f in _schema_fields(old_schema)}
    new_fields = {f.get("name"): f for f in _schema_fields(new_schema)}
    results = []
    required_list = set()
    if isinstance(new_schema, dict):
        required_list = set(new_schema.get("required") or [])
    for fname in sorted(set(new_fields.keys()) - set(old_fields.keys())):
        nf = new_fields[fname]
        is_req = bool(nf.get("required", False)) or fname in required_list
        if is_req:
            results.append({
                "rule_id": "schema_required_field_added",
                "type": "schema_required_field_added",
                "api": api_id,
                "severity": SEVERITY_BREAKING,
                "category": RULE_CATEGORY_SCHEMA,
                "schema_label": schema_label,
                "field": fname,
                "impact": f"{schema_label} 新增必填字段 {fname}，旧客户端不提供将被服务端拒绝",
                "evidence": "old schema 无此字段 / new schema required=true",
            })
    return results


def _rule_response_field_became_required(api_id: str, old_schema: dict, new_schema: dict) -> list[dict]:
    old_fields = {f.get("name"): f for f in _schema_fields(old_schema)}
    new_fields = {f.get("name"): f for f in _schema_fields(new_schema)}
    old_req = set()
    new_req = set()
    if isinstance(old_schema, dict):
        old_req = set(old_schema.get("required") or [])
    if isinstance(new_schema, dict):
        new_req = set(new_schema.get("required") or [])
    results = []
    for fname in sorted(set(new_fields.keys()) & set(old_fields.keys())):
        was_req = bool(old_fields[fname].get("required", False)) or fname in old_req
        now_req = bool(new_fields[fname].get("required", False)) or fname in new_req
        if not was_req and now_req:
            results.append({
                "rule_id": "response_field_became_required",
                "type": "response_field_became_required",
                "api": api_id,
                "severity": SEVERITY_MAJOR,
                "category": RULE_CATEGORY_SCHEMA,
                "schema_label": "response",
                "field": fname,
                "impact": f"响应字段 {fname} 从可选变为必填，下游消费者若做严格校验将出错",
                "evidence": f"required: false -> true",
            })
    return results


def _rule_schema_enum_shrunk(api_id: str, schema_label: str, old_schema: dict, new_schema: dict) -> list[dict]:
    old_fields = {f.get("name"): f for f in _schema_fields(old_schema)}
    new_fields = {f.get("name"): f for f in _schema_fields(new_schema)}
    results = []
    for fname in sorted(set(old_fields.keys()) & set(new_fields.keys())):
        of = old_fields[fname]
        nf = new_fields[fname]
        old_enum = set((of.get("enum") or of.get("values") or []))
        new_enum = set((nf.get("enum") or nf.get("values") or []))
        removed = old_enum - new_enum
        if removed:
            results.append({
                "rule_id": "schema_enum_shrunk",
                "type": "schema_enum_shrunk",
                "api": api_id,
                "severity": SEVERITY_BREAKING,
                "category": RULE_CATEGORY_SCHEMA,
                "schema_label": schema_label,
                "field": fname,
                "removed_values": sorted(str(v) for v in removed),
                "impact": f"{schema_label} 字段 {fname} 枚举值收缩，移除 {removed}",
                "evidence": f"old enum: {sorted(old_enum)}, new enum: {sorted(new_enum)}",
            })
    return results


def _rule_composed_schema_narrowed(api_id: str, schema_label: str, old_schema: dict, new_schema: dict) -> list[dict]:
    results = []
    for comp in ("oneOf", "anyOf", "allOf"):
        old_items = old_schema.get(comp) if isinstance(old_schema, dict) else None
        new_items = new_schema.get(comp) if isinstance(new_schema, dict) else None
        if old_items is None or new_items is None:
            continue
        old_refs = []
        new_refs = []
        for item in old_items:
            if isinstance(item, dict):
                old_refs.append(item.get("$ref") or str(item))
        for item in new_items:
            if isinstance(item, dict):
                new_refs.append(item.get("$ref") or str(item))
        removed = set(old_refs) - set(new_refs)
        if removed:
            results.append({
                "rule_id": "composed_schema_narrowed",
                "type": "composed_schema_narrowed",
                "api": api_id,
                "severity": SEVERITY_BREAKING,
                "category": RULE_CATEGORY_SCHEMA,
                "schema_label": schema_label,
                "composition": comp,
                "removed_members": sorted(removed),
                "impact": f"{schema_label}.{comp} 成员收缩，移除 {removed}",
                "evidence": f"{comp} members: {len(old_refs)} -> {len(new_refs)}",
            })
    return results


def _rule_discriminator_field_removed(api_id: str, schema_label: str, old_schema: dict, new_schema: dict) -> dict | None:
    if not isinstance(old_schema, dict) or not isinstance(new_schema, dict):
        return None
    old_disc = old_schema.get("discriminator")
    new_disc = new_schema.get("discriminator")
    if old_disc and not new_disc:
        prop = old_disc.get("propertyName", "") if isinstance(old_disc, dict) else str(old_disc)
        return {
            "rule_id": "discriminator_removed",
            "type": "discriminator_removed",
            "api": api_id,
            "severity": SEVERITY_BREAKING,
            "category": RULE_CATEGORY_SCHEMA,
            "schema_label": schema_label,
            "discriminator_property": prop,
            "impact": f"{schema_label} discriminator 字段 {prop} 被删除，多态反序列化失败",
            "evidence": f"old has discriminator, new has none",
        }
    return None
