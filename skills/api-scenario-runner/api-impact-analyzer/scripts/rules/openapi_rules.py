"""OpenAPI 3.x 对比规则（纯标准库，零依赖）。

从 detect_breaking_changes.py 拆分而来。依赖本包 constants，以及 rules.engine 的
规则引擎入口（_run_enhanced_openapi_rules）。
"""

from __future__ import annotations

from .constants import RULE_CATEGORY_RESPONSE, RULE_CATEGORY_SECURITY, SEVERITY_BREAKING, SEVERITY_MAJOR, SEVERITY_MINOR
from .engine import _run_enhanced_openapi_rules
from .schema_rules import _rule_schema_enum_shrunk, _rule_schema_required_field_added


def _extract_openapi_schema(content: dict) -> dict | None:
    if not content:
        return None
    if "schema" in content:
        return content["schema"]
    if "content" in content:
        for media in content.values():
            if isinstance(media, dict) and "schema" in media:
                return media["schema"]
    return None


def _compare_openapi_schema(api_id: str, schema_label: str, old_schema: dict, new_schema: dict) -> list[dict]:
    changes = []

    old_props = old_schema.get("properties", {}) or {}
    new_props = new_schema.get("properties", {}) or {}
    old_required = set(old_schema.get("required", []))
    new_required = set(new_schema.get("required", []))

    for fname in sorted(set(old_props.keys()) - set(new_props.keys())):
        changes.append({
            "type": f"{schema_label}_field_removed",
            "api": api_id,
            "field": fname,
            "severity": SEVERITY_BREAKING,
            "impact": f"{schema_label} 字段 {fname} 被移除",
            "evidence": "OpenAPI properties 对比",
        })

    for fname in sorted(set(new_props.keys()) - set(old_props.keys())):
        is_required = fname in new_required and fname not in old_required
        severity = SEVERITY_BREAKING if is_required else SEVERITY_MINOR
        changes.append({
            "type": f"{schema_label}_field_added_required" if is_required else f"{schema_label}_field_added_optional",
            "api": api_id,
            "field": fname,
            "severity": severity,
            "impact": f"{schema_label} 新增{'必填' if is_required else '可选'}字段 {fname}",
            "evidence": "OpenAPI properties 对比",
        })

    for fname in sorted(set(old_props.keys()) & set(new_props.keys())):
        ot = old_props[fname].get("type", "") if isinstance(old_props[fname], dict) else ""
        nt = new_props[fname].get("type", "") if isinstance(new_props[fname], dict) else ""
        if ot and nt and ot != nt:
            changes.append({
                "type": f"{schema_label}_field_type_changed",
                "api": api_id,
                "field": fname,
                "old_type": ot,
                "new_type": nt,
                "severity": SEVERITY_MAJOR,
                "impact": f"{schema_label}.{fname} 类型 {ot} → {nt}",
                "evidence": "OpenAPI field.type 对比",
            })

    for fname in sorted(new_required - old_required):
        if fname in old_props and fname in new_props:
            changes.append({
                "type": f"{schema_label}_field_became_required",
                "api": api_id,
                "field": fname,
                "severity": SEVERITY_BREAKING,
                "impact": f"{schema_label}.{fname} 从可选变为必填",
                "evidence": "required 列表对比",
            })

    return changes


def _compare_openapi_operation(api_id: str, old_op: dict, new_op: dict) -> list[dict]:
    changes = []

    old_params = old_op.get("parameters", []) or []
    new_params = new_op.get("parameters", []) or []

    old_body = old_op.get("requestBody", {})
    new_body = new_op.get("requestBody", {})
    old_schema = _extract_openapi_schema(old_body)
    new_schema = _extract_openapi_schema(new_body)

    if old_schema and new_schema:
        changes.extend(_compare_openapi_schema(api_id, "request", old_schema, new_schema))
    elif old_schema and not new_schema:
        changes.append({
            "type": "request_body_schema_removed",
            "api": api_id,
            "severity": SEVERITY_BREAKING,
            "impact": "请求体 schema 被移除或类型变更，旧客户端反序列化可能失败",
            "evidence": "requestBody schema removed",
        })

    old_responses = old_op.get("responses", {})
    new_responses = new_op.get("responses", {})
    for code in sorted(set(old_responses.keys()) | set(new_responses.keys())):
        old_resp = old_responses.get(code, {})
        new_resp = new_responses.get(code, {})
        old_resp_schema = _extract_openapi_schema(old_resp)
        new_resp_schema = _extract_openapi_schema(new_resp)
        if old_resp_schema and new_resp_schema:
            changes.extend(_compare_openapi_schema(api_id, f"response:{code}", old_resp_schema, new_resp_schema))

    changes.extend(_run_enhanced_openapi_rules(api_id, old_op, new_op))

    return changes


def _run_global_openapi_security_rules(old_doc: dict, new_doc: dict) -> list[dict]:
    results = []
    old_sec = old_doc.get("security", []) or []
    new_sec = new_doc.get("security", []) or []
    if not old_sec and new_sec:
        results.append({
            "rule_id": "global_auth_added",
            "type": "global_auth_added",
            "api": "<global>",
            "severity": SEVERITY_BREAKING,
            "category": RULE_CATEGORY_SECURITY,
            "impact": "全局新增 security 要求，所有接口默认需要认证",
            "evidence": f"old.global.security 为空, new={new_sec}",
        })

    old_schemes = (old_doc.get("components", {}) or {}).get("securitySchemes", {}) or {}
    new_schemes = (new_doc.get("components", {}) or {}).get("securitySchemes", {}) or {}
    for sname in sorted(set(old_schemes.keys()) & set(new_schemes.keys())):
        os_ = old_schemes[sname] or {}
        ns_ = new_schemes[sname] or {}
        if os_.get("type") and ns_.get("type") and os_["type"] != ns_["type"]:
            results.append({
                "rule_id": "security_scheme_type_changed",
                "type": "security_scheme_type_changed",
                "api": "<global>",
                "severity": SEVERITY_BREAKING,
                "category": RULE_CATEGORY_SECURITY,
                "scheme_name": sname,
                "old_type": os_["type"],
                "new_type": ns_["type"],
                "impact": f"security scheme {sname} 类型从 {os_['type']} 变为 {ns_['type']}",
                "evidence": f"type: {os_['type']} -> {ns_['type']}",
            })
        if os_.get("type") == "apiKey" and ns_.get("type") == "apiKey":
            old_in = os_.get("in")
            new_in = ns_.get("in")
            if old_in and new_in and old_in != new_in:
                results.append({
                    "rule_id": "apikey_location_changed",
                    "type": "apikey_location_changed",
                    "api": "<global>",
                    "severity": SEVERITY_BREAKING,
                    "category": RULE_CATEGORY_SECURITY,
                    "scheme_name": sname,
                    "old_in": old_in,
                    "new_in": new_in,
                    "impact": f"apiKey {sname} 位置从 {old_in} 变为 {new_in}",
                    "evidence": f"in: {old_in} -> {new_in}",
                })

        # oauth_scope_shrunk: OAuth2 scheme 的 scopes 缩减
        if (os_.get("type") in ("oauth2", "openIdConnect")
                and ns_.get("type") in ("oauth2", "openIdConnect")):
            old_scopes = set((os_.get("scopes") or {}).keys())
            new_scopes = set((ns_.get("scopes") or {}).keys())
            removed = old_scopes - new_scopes
            if removed:
                results.append({
                    "rule_id": "oauth_scope_shrunk",
                    "type": "oauth_scope_shrunk",
                    "api": "<global>",
                    "severity": SEVERITY_BREAKING,
                    "category": RULE_CATEGORY_SECURITY,
                    "scheme_name": sname,
                    "removed_scopes": sorted(removed),
                    "impact": f"OAuth2 scheme {sname} 移除了 scopes: {sorted(removed)}",
                    "evidence": f"old scopes={sorted(old_scopes)}, new scopes={sorted(new_scopes)}",
                })

    return results
