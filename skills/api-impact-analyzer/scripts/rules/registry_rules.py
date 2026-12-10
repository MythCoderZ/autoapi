"""Registry（api_registry.json）对比规则（纯标准库，零依赖）。

从 detect_breaking_changes.py 拆分而来。依赖本包 constants，以及 rules.engine 的
规则引擎入口（_run_enhanced_interface_rules）。
"""

from __future__ import annotations

from .constants import SEVERITY_BREAKING, SEVERITY_INFO, SEVERITY_MAJOR, SEVERITY_MINOR
from .engine import _run_enhanced_interface_rules


def _index_interfaces(registry: dict) -> dict[str, dict]:
    result = {}
    for iface in registry.get("interfaces", []):
        iid = iface.get("id") or f"{iface.get('method', '')} {iface.get('path', '')}"
        result[iid] = iface
    return result


def _index_tables(registry: dict) -> dict[str, dict]:
    result = {}
    for tbl in registry.get("tables", []):
        tname = tbl.get("name")
        if tname:
            result[tname] = tbl
    return result


def _compare_single_interface(old_iface: dict, new_iface: dict) -> list[dict]:
    changes = []
    api_id = old_iface.get("id", new_iface.get("id", "unknown"))

    old_req_fields = old_iface.get("request", {}).get("fields", []) or []
    new_req_fields = new_iface.get("request", {}).get("fields", []) or []
    old_field_map = {f.get("name"): f for f in old_req_fields}
    new_field_map = {f.get("name"): f for f in new_req_fields}
    all_fields = set(old_field_map.keys()) | set(new_field_map.keys())

    for fname in sorted(all_fields):
        of = old_field_map.get(fname)
        nf = new_field_map.get(fname)

        if of and not nf:
            changes.append({
                "type": "request_field_removed",
                "api": api_id,
                "field": fname,
                "severity": SEVERITY_BREAKING,
                "impact": f"请求字段 {fname} 被移除，依赖此字段的旧客户端将收到 400 或业务逻辑异常",
                "evidence": f"old.request.fields 有 / new 无",
            })
            continue

        if not of and nf:
            required = nf.get("required", False)
            severity = SEVERITY_BREAKING if required else SEVERITY_MINOR
            changes.append({
                "type": "request_field_added_required" if required else "request_field_added_optional",
                "api": api_id,
                "field": fname,
                "severity": severity,
                "impact": (
                    f"新增必填请求字段 {fname}，旧客户端不发此字段将收到 400"
                    if required else
                    f"新增可选请求字段 {fname}，向后兼容"
                ),
                "evidence": f"old 无 / new.request.fields 有 required={required}",
            })
            continue

        old_type = (of.get("type") or "").lower()
        new_type = (nf.get("type") or "").lower()
        if old_type and new_type and old_type != new_type:
            changes.append({
                "type": "request_field_type_changed",
                "api": api_id,
                "field": fname,
                "old_type": old_type,
                "new_type": new_type,
                "severity": SEVERITY_MAJOR,
                "impact": f"请求字段 {fname} 类型从 {old_type} 变为 {new_type}，部分客户端反序列化可能失败",
                "evidence": f"field.type: {old_type} → {new_type}",
            })

        old_req = of.get("required", False)
        new_req = nf.get("required", False)
        if not old_req and new_req:
            changes.append({
                "type": "request_field_became_required",
                "api": api_id,
                "field": fname,
                "severity": SEVERITY_BREAKING,
                "impact": f"请求字段 {fname} 从可选变为必填，旧客户端不发此字段将收到 400",
                "evidence": f"required: false → true",
            })

    old_resp = old_iface.get("response", {}) or {}
    new_resp = new_iface.get("response", {}) or {}
    changes.extend(_compare_schema_fields(api_id, "response", old_resp, new_resp))

    if old_iface.get("method") != new_iface.get("method"):
        changes.append({
            "type": "http_method_changed",
            "api": api_id,
            "severity": SEVERITY_BREAKING,
            "impact": f"HTTP 方法从 {old_iface.get('method')} 变为 {new_iface.get('method')}，请求体不再被接受",
            "evidence": f"method: {old_iface.get('method')} → {new_iface.get('method')}",
        })

    if old_iface.get("path") != new_iface.get("path"):
        changes.append({
            "type": "path_changed",
            "api": api_id,
            "severity": SEVERITY_BREAKING,
            "impact": f"接口路径变更 {old_iface.get('path')} → {new_iface.get('path')}，调用方路由将 404",
            "evidence": f"path changed",
        })

    changes.extend(_run_enhanced_interface_rules(api_id, old_iface, new_iface))

    return changes


def _compare_schema_fields(api_id: str, schema_type: str, old_schema: dict, new_schema: dict) -> list[dict]:
    changes = []
    old_props = old_schema.get("properties", {}) or {}
    new_props = new_schema.get("properties", {}) or {}

    old_fields = old_props.get("fields", []) if isinstance(old_props, dict) else []
    new_fields = new_props.get("fields", []) if isinstance(new_props, dict) else []
    if not old_fields and not new_fields and isinstance(old_props, dict) and isinstance(new_props, dict):
        old_field_map = {k: {"type": v.get("type")} if isinstance(v, dict) else {} for k, v in old_props.items()}
        new_field_map = {k: {"type": v.get("type")} if isinstance(v, dict) else {} for k, v in new_props.items()}
    else:
        old_field_map = {f.get("name"): f for f in old_fields}
        new_field_map = {f.get("name"): f for f in new_fields}

    all_fields = set(old_field_map.keys()) | set(new_field_map.keys())
    for fname in sorted(all_fields):
        of = old_field_map.get(fname)
        nf = new_field_map.get(fname)
        if of and not nf:
            changes.append({
                "type": f"{schema_type}_field_removed",
                "api": api_id,
                "field": fname,
                "severity": SEVERITY_BREAKING if schema_type == "response" else SEVERITY_BREAKING,
                "impact": f"响应字段 {fname} 被移除，前端读取该字段将 undefined/崩溃",
                "evidence": f"{schema_type}.field removed",
            })
            continue
        if not of or not nf:
            continue
        ot = (of.get("type") or "").lower()
        nt = (nf.get("type") or "").lower()
        if ot and nt and ot != nt:
            changes.append({
                "type": f"{schema_type}_field_type_changed",
                "api": api_id,
                "field": fname,
                "old_type": ot,
                "new_type": nt,
                "severity": SEVERITY_MAJOR,
                "impact": f"响应字段 {fname} 类型从 {ot} 变为 {nt}，前端类型断言可能失败",
                "evidence": f"field.type: {ot} → {nt}",
            })

    return changes


def _compare_table(tbl_name: str, old_tbl: dict, new_tbl: dict) -> list[dict]:
    changes = []
    old_cols = {c.get("name"): c for c in (old_tbl.get("columns") or [])}
    new_cols = {c.get("name"): c for c in (new_tbl.get("columns") or [])}

    for cname in sorted(set(old_cols.keys()) - set(new_cols.keys())):
        changes.append({
            "type": "column_removed",
            "api": tbl_name,
            "field": cname,
            "severity": SEVERITY_BREAKING,
            "impact": f"数据表 {tbl_name} 的列 {cname} 被移除，Entity 字段引用失效 → 运行时异常",
            "evidence": f"table.columns 对比",
        })

    for cname in sorted(set(old_cols.keys()) & set(new_cols.keys())):
        oc = old_cols[cname]
        nc = new_cols[cname]
        ot = oc.get("type", "")
        nt = nc.get("type", "")
        if ot != nt:
            changes.append({
                "type": "column_type_changed",
                "api": tbl_name,
                "field": cname,
                "old_type": ot,
                "new_type": nt,
                "severity": SEVERITY_MAJOR if _is_type_narrowing(ot, nt) else SEVERITY_MINOR,
                "impact": f"列类型 {ot} → {nt}",
                "evidence": f"column.type changed",
            })
        old_nn = oc.get("nullable", True)
        new_nn = nc.get("nullable", True)
        if old_nn and not new_nn:
            changes.append({
                "type": "column_not_null_upgraded",
                "api": tbl_name,
                "field": cname,
                "severity": SEVERITY_BREAKING,
                "impact": f"列 {cname} 从可空变为 NOT NULL，旧数据可能违反约束导致 INSERT 失败",
                "evidence": f"nullable: true → false",
            })

    return changes


def _is_type_narrowing(old: str, new: str) -> bool:
    wide_to_narrow = {
        "bigint": {"int", "integer", "smallint", "tinyint"},
        "bigdecimal": {"decimal", "numeric", "float", "double"},
        "text": {"varchar", "char"},
        "json": {"varchar", "text"},
    }
    old_lower = old.lower()
    new_lower = new.lower()
    return new_lower in wide_to_narrow.get(old_lower, set())


def _extract_auth_rules(registry: dict) -> dict:
    rules = {}
    for iface in registry.get("interfaces", []):
        iid = iface.get("id") or f"{iface.get('method', '')} {iface.get('path', '')}"
        auth = iface.get("auth", {}) or {}
        rules[iid] = {
            "auth_required": auth.get("auth_required", iface.get("auth_required", False)),
            "roles": set(auth.get("roles", []) or []),
            "permit_all": auth.get("permit_all", False),
        }
    return rules


def _compare_auth_rules(old_rules: dict, new_rules: dict) -> list[dict]:
    changes = []
    all_ids = set(old_rules.keys()) | set(new_rules.keys())

    for iid in sorted(all_ids):
        old_r = old_rules.get(iid, {"auth_required": False, "roles": set(), "permit_all": True})
        new_r = new_rules.get(iid, {"auth_required": False, "roles": set(), "permit_all": True})

        old_auth = old_r["auth_required"]
        new_auth = new_r["auth_required"]
        old_permit = old_r["permit_all"]
        new_permit = new_r["permit_all"]

        if old_permit and not new_permit and new_auth:
            changes.append({
                "type": "auth_permitall_to_authenticated",
                "api": iid,
                "severity": SEVERITY_BREAKING,
                "impact": f"接口从免登录变为需鉴权，未带 Token 的前端调用将收到 401",
                "evidence": "auth config changed",
            })
        elif not old_permit and new_permit and not new_auth:
            changes.append({
                "type": "auth_authenticated_to_permitall",
                "api": iid,
                "severity": SEVERITY_INFO,
                "impact": f"接口从需鉴权变为免登录，安全收敛（但可能是误操作）",
                "evidence": "auth config changed",
            })

        added_roles = new_r["roles"] - old_r["roles"]
        removed_roles = old_r["roles"] - new_r["roles"]
        if added_roles and not removed_roles and old_r["roles"] < new_r["roles"]:
            changes.append({
                "type": "auth_roles_tightened",
                "api": iid,
                "severity": SEVERITY_BREAKING,
                "impact": f"角色要求收紧：新增 {added_roles}",
                "evidence": f"roles: {old_r['roles']} → {new_r['roles']}",
            })
        elif removed_roles and not added_roles and new_r["roles"] < old_r["roles"]:
            changes.append({
                "type": "auth_roles_relaxed",
                "api": iid,
                "severity": SEVERITY_INFO,
                "impact": f"角色要求放宽：移除 {removed_roles}",
                "evidence": f"roles: {old_r['roles']} → {new_r['roles']}",
            })

    return changes
