"""规则引擎聚合层（纯标准库，零依赖）。

从 detect_breaking_changes.py 拆分而来。将 path / param / schema / response 各规则族
按"接口级"与"OpenAPI 操作级"两条路径聚合执行，供 registry_rules 与 openapi_rules 调用。
"""

from __future__ import annotations

from .constants import RULE_CATEGORY_RESPONSE, RULE_CATEGORY_SECURITY, SEVERITY_BREAKING, SEVERITY_MAJOR
from .param_rules import (
    _rule_header_required_added,
    _rule_param_enum_shrunk,
    _rule_param_location_changed,
    _rule_param_maxlength_decreased,
    _rule_param_range_narrowed,
    _rule_param_required_added,
    _rule_param_style_changed,
    _rule_param_type_changed,
)
from .path_rules import (
    _rule_path_param_renamed,
    _rule_path_params_count_changed,
    _rule_path_segment_constant_changed,
)
from .schema_rules import (
    _rule_composed_schema_narrowed,
    _rule_discriminator_field_removed,
    _rule_response_field_became_required,
    _rule_schema_enum_shrunk,
    _rule_schema_required_field_added,
    _rule_schema_type_changed,
)


def _run_enhanced_interface_rules(
    api_id: str,
    old_iface: dict,
    new_iface: dict,
) -> list[dict]:
    results = []

    old_path = old_iface.get("path", "")
    new_path = new_iface.get("path", "")
    if old_path and new_path and old_path != new_path:
        r = _rule_path_param_renamed(api_id, old_path, new_path)
        if r:
            results.append(r)
        r = _rule_path_segment_constant_changed(api_id, old_path, new_path)
        if r:
            results.append(r)
        r = _rule_path_params_count_changed(api_id, old_path, new_path)
        if r:
            results.append(r)

    old_req = old_iface.get("request", {}) or {}
    new_req = new_iface.get("request", {}) or {}
    old_path_p = old_req.get("path_params", []) or []
    new_path_p = new_req.get("path_params", []) or []
    old_query = old_req.get("query_params", []) or []
    new_query = new_req.get("query_params", []) or []
    old_headers = old_req.get("headers", []) or []
    new_headers = new_req.get("headers", []) or []

    for old_p, new_p, lbl in [
        (old_path_p, new_path_p, "path"),
        (old_query, new_query, "query"),
    ]:
        results.extend(_rule_param_required_added(api_id, old_p, new_p, lbl))
        results.extend(_rule_param_type_changed(api_id, old_p, new_p, lbl))
        results.extend(_rule_param_enum_shrunk(api_id, old_p, new_p, lbl))
        results.extend(_rule_param_range_narrowed(api_id, old_p, new_p, lbl))
        results.extend(_rule_param_maxlength_decreased(api_id, old_p, new_p, lbl))
        results.extend(_rule_param_style_changed(api_id, old_p, new_p, lbl))
    results.extend(_rule_param_location_changed(api_id, old_path_p + old_query, new_path_p + new_query))
    results.extend(_rule_header_required_added(api_id, old_headers, new_headers))

    old_resp_schema = (old_iface.get("response", {}) or {}).get("schema", {}) or {}
    new_resp_schema = (new_iface.get("response", {}) or {}).get("schema", {}) or {}
    if old_resp_schema or new_resp_schema:
        results.extend(_rule_schema_type_changed(api_id, "response", old_resp_schema, new_resp_schema))
        results.extend(_rule_schema_required_field_added(api_id, "response", old_resp_schema, new_resp_schema))
        results.extend(_rule_response_field_became_required(api_id, old_resp_schema, new_resp_schema))
        results.extend(_rule_schema_enum_shrunk(api_id, "response", old_resp_schema, new_resp_schema))
        results.extend(_rule_composed_schema_narrowed(api_id, "response", old_resp_schema, new_resp_schema))
        r = _rule_discriminator_field_removed(api_id, "response", old_resp_schema, new_resp_schema)
        if r:
            results.append(r)

    old_req_schema = old_req.get("schema", {}) or {}
    new_req_schema = new_req.get("schema", {}) or {}
    if old_req_schema or new_req_schema:
        results.extend(_rule_schema_type_changed(api_id, "request", old_req_schema, new_req_schema))
        results.extend(_rule_schema_required_field_added(api_id, "request", old_req_schema, new_req_schema))
        results.extend(_rule_schema_enum_shrunk(api_id, "request", old_req_schema, new_req_schema))
        results.extend(_rule_composed_schema_narrowed(api_id, "request", old_req_schema, new_req_schema))
        r = _rule_discriminator_field_removed(api_id, "request", old_req_schema, new_req_schema)
        if r:
            results.append(r)

    return results


def _run_enhanced_openapi_rules(
    api_id: str,
    old_op: dict,
    new_op: dict,
) -> list[dict]:
    results = []

    old_params = old_op.get("parameters", []) or []
    new_params = new_op.get("parameters", []) or []

    for rule in (
        _rule_param_required_added,
        _rule_param_type_changed,
        _rule_param_enum_shrunk,
        _rule_param_range_narrowed,
        _rule_param_maxlength_decreased,
        _rule_param_style_changed,
    ):
        results.extend(rule(api_id, old_params, new_params, "param"))
    results.extend(_rule_param_location_changed(api_id, old_params, new_params))

    old_security = old_op.get("security", []) or []
    new_security = new_op.get("security", []) or []
    if not old_security and new_security:
        results.append({
            "rule_id": "global_auth_added",
            "type": "global_auth_added",
            "api": api_id,
            "severity": SEVERITY_BREAKING,
            "category": RULE_CATEGORY_SECURITY,
            "impact": "接口新增 security 要求，未带 token 的调用将收到 401/403",
            "evidence": f"old.security 为空, new.security={new_security}",
        })

    old_responses = old_op.get("responses", {}) or {}
    new_responses = new_op.get("responses", {}) or {}
    old_codes = set(str(c) for c in old_responses.keys())
    new_codes = set(str(c) for c in new_responses.keys())

    removed_success = [c for c in sorted(old_codes - new_codes) if c.startswith("2") or c == "default"]
    for code in removed_success:
        results.append({
            "rule_id": "response_success_code_removed",
            "type": "response_success_code_removed",
            "api": api_id,
            "severity": SEVERITY_BREAKING,
            "category": RULE_CATEGORY_RESPONSE,
            "response_code": code,
            "impact": f"成功响应码 {code} 被删除，依赖该状态码的客户端逻辑将失败",
            "evidence": f"old.responses 有 {code}, new 无",
        })

    for code in sorted(old_codes & new_codes):
        old_resp = old_responses[code] or {}
        new_resp = new_responses[code] or {}
        old_content = old_resp.get("content", {}) or {}
        new_content = new_resp.get("content", {}) or {}
        old_types = set(old_content.keys())
        new_types = set(new_content.keys())
        removed_types = old_types - new_types
        for mt in sorted(removed_types):
            results.append({
                "rule_id": "response_media_type_removed",
                "type": "response_media_type_removed",
                "api": api_id,
                "severity": SEVERITY_BREAKING,
                "category": RULE_CATEGORY_RESPONSE,
                "response_code": code,
                "media_type": mt,
                "impact": f"响应 {code} 中 media type {mt} 被删除",
                "evidence": f"old content 有 {mt}, new 无",
            })

    old_2xx = {c for c in old_codes if c.startswith("2")}
    new_error = {c for c in new_codes if c.startswith(("4", "5"))}
    lost_success = old_2xx - new_codes
    if lost_success and new_error:
        for old_code in sorted(lost_success):
            results.append({
                "rule_id": "response_status_code_downgraded",
                "type": "response_status_code_downgraded",
                "api": api_id,
                "severity": SEVERITY_BREAKING,
                "category": RULE_CATEGORY_RESPONSE,
                "old_code": old_code,
                "new_error_codes": sorted(new_error),
                "impact": f"成功响应 {old_code} 被移除，new 仅保留 {sorted(new_error)}，客户端成功路径可能永远不触发",
                "evidence": f"old 有 {old_code}(2xx), new 仅 {sorted(new_error)}(4xx/5xx)",
            })

    for code in sorted(old_codes & new_codes):
        if not code.startswith(("4", "5")):
            continue
        old_schema = old_responses[code].get("content", {}).get("application/json", {}).get("schema", {}) if isinstance(old_responses[code], dict) else {}
        new_schema = new_responses[code].get("content", {}).get("application/json", {}).get("schema", {}) if isinstance(new_responses[code], dict) else {}
        for r in _rule_schema_required_field_added(api_id, f"error_response_{code}", old_schema, new_schema):
            r["rule_id"] = "error_response_schema_tightened"
            r["type"] = "error_response_schema_tightened"
            r["severity"] = SEVERITY_MAJOR
            r["category"] = RULE_CATEGORY_RESPONSE
            results.append(r)
        for r in _rule_schema_enum_shrunk(api_id, f"error_response_{code}", old_schema, new_schema):
            r["rule_id"] = "error_response_schema_tightened"
            r["type"] = "error_response_schema_tightened"
            r["severity"] = SEVERITY_MAJOR
            r["category"] = RULE_CATEGORY_RESPONSE
            results.append(r)

    return results
