#!/usr/bin/env python3
"""flow_case_builder — 把流程链 + 参数绑定编译成可执行场景 YAML（P0）。

复用 modeler 既有 _build_scenario_yaml（角色/登录/资源前置/基础断言），
再按绑定结果覆盖 path/query/body 的取值来源：
- step_response → ${ctx:<producer_api>:<field>}（沿用 runner 既有语法）
- user_input → ${user_input:<key>} + needs_input（runner 默认拒绝发送）
- sample / code_infer → 保留 modeler 生成值
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any


def _sanitize(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(s or "")).strip("_") or "flow"


def _norm(name: str) -> str:
    return str(name or "").replace("_", "").replace("-", "").lower()


# 被探测器误归为 query 的请求头（保持兼容：flow 场景按 header 注入）
_HEADER_ALIASES = {
    "idempotencykey": "Idempotency-Key",
    "xrequestid": "X-Request-Id",
    "xtraceid": "X-Trace-Id",
}


def _runner_expr(binding: dict, step_interfaces: list[dict]) -> str | None:
    if binding.get("source_kind") != "step_response":
        return None
    expr = str(binding.get("source_expr") or "")
    m = re.match(r"^\$\.step_(\d+)\.response\.(.+)$", expr)
    if not m:
        return None
    p_idx, field = int(m.group(1)), m.group(2)
    if p_idx >= len(step_interfaces):
        return None
    producer_api = step_interfaces[p_idx].get("id") or ""
    return f"${{ctx:{producer_api}:{field}}}"


def _set_path_param(step: dict, name: str, value: str,
                    replace_existing_ctx: bool = False) -> str | None:
    """替换路径参数；返回被替换掉的旧 ctx 表达式（供同步元数据）。"""
    path = str(step.get("path") or "")
    dollar = "${" + name + "}"
    bare = "{" + name + "}"
    if dollar in path or bare in path:
        step["path"] = path.replace(dollar, value).replace(bare, value)
        return None
    if replace_existing_ctx:
        m = re.search(r"\$\{ctx:[^}]+\}", path)
        if m:
            old = m.group(0)
            step["path"] = path.replace(old, value, 1)
            return old
    return None


def _set_path_from_interface(step: dict, intf: dict, name: str,
                             value: str) -> None:
    """以接口模板为基准重写路径，避免在已注入的 ctx 字符串上做局部替换。"""
    tpl = str(intf.get("full_path") or "")
    if "{" + name + "}" in tpl:
        step["path"] = tpl.replace("{" + name + "}", value)
        return
    _set_path_param(step, name, value, True)


def _rewrite_ctx_refs(scenario: dict, old: str, new: str) -> None:
    """modeler 预注入的 ctx 表达式被更精确来源替换后，同步描述性元数据。"""
    for cb in scenario.get("context_bindings") or []:
        if cb.get("ref") == old:
            cb["ref"] = new
    for s in scenario.get("steps") or []:
        for c in s.get("consumes_context") or []:
            if c.get("ref") == old:
                c["ref"] = new


def _set_request_param(step: dict, location: str, name: str, value: Any) -> None:
    req = step.setdefault("request", {})
    container = req.get(location)
    if location == "query":
        if not isinstance(container, dict):
            container = {}
            req["query"] = container
        container[name] = value
    elif location == "body":
        if isinstance(container, dict) and name in container:
            container[name] = value
    elif location == "header":
        if not isinstance(container, dict):
            container = {}
            req["headers"] = container
        container[name] = value


_ECHO_SKIP = {
    "requestid", "request_id", "traceid", "trace_id", "version", "createdat",
    "created_at", "updatedat", "updated_at", "paidat", "paid_at", "password",
}


def _entity_of(path: str) -> str:
    from flow_chain import business_entity
    return business_entity(path)


def _resp_fields(intf: dict) -> list[str]:
    out = []
    for f in (intf.get("response") or {}).get("body_fields") or []:
        if isinstance(f, dict):
            name = f.get("json_name") or f.get("name")
            if name:
                out.append(str(name))
    return out


def _data_field(registry: dict) -> str:
    rf = registry.get("response_format") or {}
    return str(rf.get("data_field") or "") if rf.get("detected") else ""


def _find_detail_read(entity: str, write_intf: dict, registry: dict) -> dict | None:
    write_path = str(write_intf.get("full_path") or "")
    prefix = "/".join(write_path.strip("/").split("/")[:2])
    best, best_score = None, None
    for intf in registry.get("interfaces") or []:
        if str(intf.get("method", "")).upper() != "GET":
            continue
        path = str(intf.get("full_path") or "")
        if len(re.findall(r"\{[^}]+\}", path)) != 1:
            continue
        if _entity_of(path) != entity:
            continue
        if intf.get("id") == write_intf.get("id"):
            continue
        read_prefix = "/".join(path.strip("/").split("/")[:2])
        score = (1 if read_prefix == prefix else 0,
                 1 if bool(intf.get("auth_required")) == bool(write_intf.get("auth_required")) else 0,
                 -len(path))
        if best_score is None or score > best_score:
            best, best_score = intf, score
    return best


def _add_echo_assertions(step: dict, write_intf: dict, read_intf: dict,
                         write_idx: int, registry: dict,
                         write_step: dict | None = None) -> int:
    """把读响应字段与写响应字段做 ctx 等值断言（expected_ref 同步留证）。"""
    data_field = _data_field(registry)
    write_fields = set(_resp_fields(write_intf))
    common = [f for f in _resp_fields(read_intf)
              if f in write_fields and f.lower() not in _ECHO_SKIP][:4]
    if not common:
        return 0
    jp = step.setdefault("assertions", {}).setdefault("jsonpath", [])
    def _key(a: dict) -> tuple:
        return (a.get("path"), json.dumps(a.get("expected"), ensure_ascii=False, default=str))
    existing = {_key(a) for a in jp if isinstance(a, dict)}
    added = 0
    for field_name in common:
        full = f"{data_field}.{field_name}" if data_field else field_name
        path = f"$.{full}"
        expected = f"${{ctx:{write_intf.get('id')}:{full}}}"
        if (path, json.dumps(expected, ensure_ascii=False)) in existing:
            continue
        jp.append({
            "path": path,
            "operator": "eq",
            "expected": expected,
            "expected_ref": f"$.step_{write_idx}.response.{full}",
            "message": f"写后读回显：{field_name} 与写入响应一致",
        })
        if write_step is not None:
            pc = write_step.setdefault("produces_context", [])
            if not any(x.get("field") == full for x in pc):
                pc.append({"field": full, "for_step": step.get("name"),
                           "for_param": "__echo__", "transform": "direct"})
        added += 1
    return added


def recompute_signature(scenario: dict) -> None:
    signature_src = json.dumps(
        {"scenario_id": scenario.get("scenario_id"), "steps": scenario.get("steps") or [],
         "variables": scenario.get("variables") or []},
        ensure_ascii=False, sort_keys=True, default=str,
    )
    scenario["case_signature"] = "sha256:" + hashlib.sha256(
        signature_src.encode("utf-8")).hexdigest()


def make_anchor_variant(scenario: dict) -> dict | None:
    """锚点变体：把首个业务写步骤 body 中的文本字段替换为唯一值（跳过前置/鉴权步骤）。"""
    variant = copy.deepcopy(scenario)
    for step in variant.get("steps") or []:
        name = str(step.get("name") or "")
        tags = set(step.get("tags") or [])
        path = str(step.get("path") or "")
        if name.startswith("prep_") or "prep" in tags or "/auth/" in path:
            continue
        if str(step.get("method", "")).upper() not in ("POST", "PUT", "PATCH"):
            continue
        body = (step.get("request") or {}).get("body")
        if not isinstance(body, dict):
            continue
        for key, val in body.items():
            if isinstance(val, str) and val and not val.startswith("${"):
                # 用内建 rand8 生成短唯一锚点（避免超出字段长度约束，如 2-20）
                body[key] = "${rand8}"
                variant["scenario_id"] = scenario["scenario_id"] + "_anchor"
                variant["description"] = str(scenario.get("description") or "") + "（锚点变体）"
                variant["variant_of"] = scenario["scenario_id"]
                variant["variant_kind"] = "anchor"
                variant["anchor_field"] = key
                variant["anchor_value"] = "${rand8}"
                recompute_signature(variant)
                return variant
    return None


def make_branch_variants(scenario: dict, step_interfaces: list[dict],
                         registry: dict, max_variants: int = 2) -> list[dict]:
    """分支变体：对枚举字段的其它合法取值生成草稿。"""
    variants: list[dict] = []
    for step in scenario.get("steps") or []:
        api_id = step.get("_api_id")
        intf = next((i for i in step_interfaces if i.get("id") == api_id), None)
        if not intf or str(intf.get("method", "")).upper() not in ("POST", "PUT", "PATCH"):
            continue
        body = (step.get("request") or {}).get("body")
        if not isinstance(body, dict):
            continue
        for f in (intf.get("request") or {}).get("body_fields") or []:
            name = f.get("json_name") if isinstance(f, dict) else str(f)
            values = f.get("enum_values") if isinstance(f, dict) else None
            if not name or name not in body or not isinstance(values, list) or len(values) < 2:
                continue
            for i, val in enumerate([v for v in values if v != body[name]][:max_variants], 1):
                variant = copy.deepcopy(scenario)
                for vs in variant.get("steps") or []:
                    if vs.get("_api_id") == api_id and isinstance(
                            (vs.get("request") or {}).get("body"), dict):
                        vs["request"]["body"][name] = val
                        break
                variant["scenario_id"] = f"{scenario['scenario_id']}_branch_{i}"
                variant["description"] = f"{scenario.get('description') or ''}（分支 {name}={val}）"
                variant["variant_of"] = scenario["scenario_id"]
                variant["variant_kind"] = "branch"
                variant["branch_field"] = f"{name}={val}"
                recompute_signature(variant)
                variants.append(variant)
    return variants


_CTX_VALUE_RE = re.compile(r"\$\{ctx:([^}]+):([A-Za-z_][\w.]*)\}")


def _sync_ctx_bindings(steps: list[dict]) -> None:
    """请求中已存在的 ctx 注入（前置资源/回显）回填为 step_response 绑定，避免误报 code_infer。"""
    for s in steps:
        for b in s.get("param_bindings") or []:
            if b.get("source_kind") not in (None, "", "code_infer"):
                continue
            loc = b.get("target_type")
            name = b.get("target_path")
            if loc == "path":
                val = s.get("path")
            elif loc in ("query", "body"):
                val = ((s.get("request") or {}).get(loc) or {}).get(name)
            elif loc == "header":
                val = ((s.get("request") or {}).get("headers") or {}).get(name)
            else:
                val = None
            m = _CTX_VALUE_RE.search(str(val or ""))
            if not m:
                continue
            b["source_kind"] = "step_response"
            b["source_expr"] = f"ctx:{m.group(1)}:{m.group(2)}"
            b["reason"] = "请求中已存在上游 ctx 注入（前置资源/回显）"
            b["evidence"] = list(b.get("evidence") or []) + [f"ctx:{m.group(1)}"]


def _norm_table(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(name or "").lower())


_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _singular_token(token: str) -> str:
    """表名/列名单数化（替代 rstrip("s")，避免 status→statu、address 类误删）。"""
    t = str(token or "").lower()
    if t.endswith("ies") and len(t) > 3:
        return t[:-3] + "y"
    if t.endswith(("ses", "xes", "ches", "shes")):
        return t[:-2]
    if t.endswith("s") and not t.endswith(("ss", "us", "is")) and len(t) > 1:
        return t[:-1]
    return t


def _table_meta_for(table: str, table_meta: dict) -> dict:
    for key, val in (table_meta or {}).items():
        if _norm_table(key) == _norm_table(table):
            return val
    return {}


def _generate_cleanup(steps: list[dict], registry: dict,
                      table_meta: dict) -> dict:
    """按子→父逆序生成基于 ctx 的清理 SQL；无法定位唯一键时转 manual。"""
    intf_by_id = {i.get("id"): i for i in registry.get("interfaces") or []}
    direct: dict[str, dict] = {}
    secondary: dict[str, str] = {}
    deleted: set[str] = set()
    for s in steps:
        api = s.get("_api_id")
        intf = intf_by_id.get(api)
        if not intf:
            continue
        if str(s.get("method", "")).upper() == "DELETE":
            for t in (intf.get("db") or {}).get("tables_touched") or []:
                if str(t.get("operation") or "").upper() == "DELETE" and t.get("table"):
                    deleted.add(str(t["table"]).lower())
            continue
        if str(s.get("method", "")).upper() not in ("POST", "PUT", "PATCH"):
            continue
        inserts = [str(t.get("table")) for t in (intf.get("db") or {}).get("tables_touched") or []
                   if str(t.get("operation") or "").upper() == "INSERT" and t.get("table")]
        if not inserts:
            continue
        id_field = ""
        for pc in s.get("produces_context") or []:
            f = str(pc.get("field") or "")
            if f.split(".")[-1] == "id":
                id_field = f
                break
        if not id_field:
            continue
        from flow_chain import business_entity
        forms = {_norm_table(business_entity(str(intf.get("full_path") or "")))}
        forms |= {_singular_token(f) for f in forms}
        primary = next((t for t in inserts if _singular_token(_norm_table(t)) in forms), None)
        if primary is None and len(inserts) == 1:
            primary = inserts[0]
        if primary and primary not in direct:  # 先出现的创建步骤优先，后置写步骤不覆盖
            direct[primary] = {"api": api, "field": id_field}
        for t in inserts:
            if primary and t != primary and t not in secondary:
                secondary[t] = primary

    sqls: list[str] = []
    tables: list[str] = []
    manual: list[str] = []
    ctx = {t: f"${{ctx:{v['api']}:{v['field']}}}" for t, v in direct.items()}

    def _fk_col(table: str, parent: str) -> str:
        meta = _table_meta_for(table, table_meta)
        for fk in meta.get("fks") or []:
            ref = _norm_table(fk.get("ref_table"))
            if ref == _norm_table(parent):
                col = str(fk.get("column") or "")
                if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", col):
                    return col
        stem = _singular_token(_norm_table(parent))
        for col in meta.get("columns") or []:
            if _singular_token(_norm_table(col)) == stem + "id" or _norm_table(col) == stem + "id":
                return str(col)
        return ""

    cleanup_tables = [t for t in secondary
                      if secondary[t] in direct and t.lower() not in deleted
                      and secondary[t].lower() not in deleted]
    cleanup_tables += [t for t in direct if t.lower() not in deleted]
    cleanup_tables = list(dict.fromkeys(cleanup_tables))

    # FK 依赖图（child → parents），用于子→父逆序清理
    parents: dict[str, set[str]] = {t: set() for t in cleanup_tables}
    for t in secondary:
        if t in parents and secondary[t] in parents:
            parents[t].add(secondary[t])
    for t in cleanup_tables:
        meta = _table_meta_for(t, table_meta)
        for fk in meta.get("fks") or []:
            ref = next((x for x in cleanup_tables
                        if _norm_table(x) == _norm_table(fk.get("ref_table"))), "")
            if ref and ref != t:
                parents[t].add(ref)
            elif not ref:
                stem = _singular_token(_norm_table(fk.get("ref_table")))
                ref = next((x for x in cleanup_tables
                            if _singular_token(_norm_table(x)) == stem), "")
                if ref and ref != t:
                    parents[t].add(ref)
        # 无显式 FK 时按 <parent>_id 列推断（仅用于清理顺序，不生成外键断言）
        for col in meta.get("columns") or []:
            cn = _norm_table(col)
            if not cn.endswith("id") or cn == "id":
                continue
            stem = cn[:-2]
            ref = next((x for x in cleanup_tables
                        if x != t and _singular_token(_norm_table(x)) == stem), "")
            if ref:
                parents[t].add(ref)

    order: list[str] = []
    state: dict[str, int] = {}

    def _visit(t: str) -> None:
        if state.get(t) == 1:  # 成环：保留一条边，避免死循环
            return
        if state.get(t) == 2:
            return
        state[t] = 1
        for p in sorted(parents.get(t, ())):
            _visit(p)
        state[t] = 2
        order.append(t)

    for t in cleanup_tables:
        _visit(t)
    order.reverse()  # 父→子的 DFS 逆序 = 子→父

    for table in order:
        # S8：表名来自 registry（含推断/LLM 产物），插值进 DELETE 语句前必须过标识符白名单，
        # 非法表名转 manual，避免 registry 被污染时把清理 SQL 变成注入入口。
        if not _IDENT_RE.match(str(table)):
            manual.append(table)
            continue
        if table in secondary and secondary[table] in direct:
            parent = secondary[table]
            col = _fk_col(table, parent)
            if not col or not _IDENT_RE.match(col):
                manual.append(table)
                continue
            sqls.append(f"DELETE FROM {table} WHERE {col} = {ctx[parent]}")
            tables.append(table)
        elif table in direct:
            meta = _table_meta_for(table, table_meta)
            pk = str((meta.get("pk") or ["id"])[0] or "id")
            if not _IDENT_RE.match(pk):
                manual.append(table)
                continue
            sqls.append(f"DELETE FROM {table} WHERE {pk} = {ctx[table]}")
            tables.append(table)

    if not cleanup_tables:
        return {"strategy": "none", "sql": [], "tables": [], "manual_tables": []}
    return {"strategy": "partial" if manual else ("ctx_reverse" if sqls else "manual"),
            "sql": sqls, "tables": tables, "manual_tables": manual}


def build_flow_scenario(chain: dict, step_interfaces: list[dict], registry: dict,
                        odg: dict, inference: dict,
                        data_values: dict | None = None,
                        table_meta: dict | None = None) -> tuple[dict, dict]:
    """返回 (scenario, plan_entry)。"""
    from modeler import _build_scenario_yaml  # 延迟导入，避免循环依赖

    data_values = data_values or {}
    table_meta = table_meta or {}
    chain_id = str(chain.get("id") or "flow")
    joined = "|".join(str(i.get("id")) for i in step_interfaces)
    digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()[:8]
    base_id = _sanitize(chain_id)
    scenario_id = (f"scenario_flow_{base_id}" if base_id.endswith(digest)
                   else f"scenario_flow_{base_id}_{digest}")

    scenario = _build_scenario_yaml(
        scenario_id,
        f"{chain.get('name') or chain_id}（flow 链，{len(step_interfaces)} 步）",
        str(chain.get("priority") or "P0"),
        ["P0", "flow", "order_source:" + str(chain.get("order_source") or "flow_chains.yaml")],
        step_interfaces, registry, odg,
    )
    scenario["scenario_type"] = "positive"
    scenario["order_source"] = str(chain.get("order_source") or "flow_chains.yaml")

    steps = scenario.get("steps") or []

    # 链中已包含的接口，不再保留 modeler 启发式插入的同接口前置步骤（避免重复创建）
    chain_ids = {i.get("id") for i in step_interfaces}
    steps = [
        s for s in steps
        if not (str(s.get("name", "")).startswith("prep_")
                and s.get("_api_id") in chain_ids)
    ]
    scenario["steps"] = steps

    # 链步骤 → 最终 steps 的位置（考虑 prep/资源前置插入）
    positions: dict[int, int] = {}
    search_from = 0
    for idx, intf in enumerate(step_interfaces):
        for j in range(search_from, len(steps)):
            if steps[j].get("_api_id") == intf.get("id"):
                positions[idx] = j
                search_from = j + 1
                break

    # 清理 modeler 生成的占位 body：只保留接口真实声明的字段，避免误传无关字段
    for idx, intf in enumerate(step_interfaces):
        j = positions.get(idx)
        if j is None:
            continue
        req = steps[j].get("request")
        body = req.get("body") if isinstance(req, dict) else None
        if not isinstance(body, dict):
            continue
        allowed = {str(f.get("json_name") or f.get("name"))
                   for f in (intf.get("request") or {}).get("body_fields") or []
                   if isinstance(f, dict)}
        for key in list(body):
            if key not in allowed:
                body.pop(key)
        if not body:
            req.pop("body", None)

    by_step: dict[int, list[dict]] = {}
    for b in inference.get("bindings") or []:
        by_step.setdefault(int(b.get("step_index", -1)), []).append(b)

    unresolved_keys: dict[int, str] = {u.get("step_index"): u.get("key")
                                       for u in inference.get("unresolved") or []}
    bound_var_names: set[str] = set()
    warnings: list[str] = []
    resolved_keys: set[str] = set()
    all_bindings: list[dict] = []

    for idx, bindings in by_step.items():
        j = positions.get(idx)
        if j is None:
            warnings.append(f"步骤 {idx} 未在生成场景中定位，绑定未应用")
            continue
        step = steps[j]
        clean_bindings = []
        for b in bindings:
            location = b.get("target_type") or ""
            name = b.get("target_path") or ""
            status = b.get("status") or "bound"
            runner_expr = _runner_expr(b, step_interfaces)

            if location == "path":
                if status in ("bound", "need_review") and runner_expr:
                    _set_path_from_interface(step, step_interfaces[idx], name, runner_expr)
                    bound_var_names.add(name)
                elif status in ("bound", "need_review") and b.get("value") is not None:
                    _set_path_from_interface(step, step_interfaces[idx], name, str(b["value"]))
                    bound_var_names.add(name)
                elif status == "user_input_required":
                    key = unresolved_keys.get(idx) or f"{idx}_{name}"
                    manual = data_values.get(key, data_values.get(name))
                    if manual is not None:
                        var_name = f"flow_{_sanitize(key)}"
                        scenario.setdefault("variables", []).append(
                            {"name": var_name, "value": str(manual),
                             "strategy": "literal"})
                        _set_path_from_interface(step, step_interfaces[idx], name,
                                                 "${" + var_name + "}")
                        b["status"] = "user_provided"
                        b["source_kind"] = "manual"
                        b["source_expr"] = f"flow_data.yaml#{key}"
                        resolved_keys.add(key)
                        bound_var_names.add(name)
                    else:
                        _set_path_from_interface(step, step_interfaces[idx], name,
                                                 "${user_input:" + key + "}")
                        step["needs_input"] = True
                        step["input_key"] = key
                        bound_var_names.add(name)
            elif location == "query" and _norm(name) in _HEADER_ALIASES:
                # 探测器把 @RequestHeader 误归为 query：改为 header 注入并生成唯一值
                alias = _HEADER_ALIASES[_norm(name)]
                var_name = f"flow_hdr_{_sanitize(name)}_{idx}"
                if not any(v.get("name") == var_name for v in scenario.get("variables") or []):
                    scenario.setdefault("variables", []).append(
                        {"name": var_name, "value": "", "strategy": "uuid"})
                req = step.setdefault("request", {})
                if isinstance(req.get("query"), dict):
                    req["query"].pop(name, None)
                req.setdefault("headers", {})[alias] = "${" + var_name + "}"
                b["target_type"] = "header"
                b["target_key"] = f"header.{alias}"
                location = "header"
                b["source_kind"] = "code_infer"
                b["source_expr"] = "uuid"
                b["status"] = "bound"
            elif location in ("query", "body"):
                if status in ("bound", "need_review") and runner_expr:
                    _set_request_param(step, location, name, runner_expr)
                elif status in ("bound", "need_review") and b.get("value") is not None:
                    _set_request_param(step, location, name, b["value"])
                elif status == "user_input_required":
                    key = unresolved_keys.get(idx) or f"{idx}_{name}"
                    manual = data_values.get(key, data_values.get(name))
                    if manual is not None:
                        _set_request_param(step, location, name, manual)
                        b["status"] = "user_provided"
                        b["source_kind"] = "manual"
                        b["source_expr"] = f"flow_data.yaml#{key}"
                        resolved_keys.add(key)

            clean_bindings.append({
                "target_key": b.get("target_key"),
                "target_type": location,
                "source_kind": b.get("source_kind"),
                "source_expr": b.get("source_expr"),
                "status": b.get("status"),
                "reason": b.get("reason"),
                "evidence": b.get("evidence") or [],
                # V2：候选来源留档（仅待确认项、且存在备选时输出，其余与现状一致）
                **({"alternatives": b["alternatives"]} if b.get("alternatives") else {}),
            })
        if clean_bindings:
            step["param_bindings"] = clean_bindings
            all_bindings.extend(clean_bindings)
            # runner 仅对 produces_context 非空的步骤保存响应供 ctx 消费
            for cb in clean_bindings:
                if cb.get("source_kind") != "step_response":
                    continue
                m = re.match(r"^\$\.step_(\d+)\.response\.(.+)$",
                             str(cb.get("source_expr") or ""))
                if not m:
                    continue
                p_pos = positions.get(int(m.group(1)))
                if p_pos is None:
                    continue
                producer_step = steps[p_pos]
                pc = producer_step.setdefault("produces_context", [])
                if not any(x.get("field") == m.group(2) for x in pc):
                    pc.append({"field": m.group(2),
                               "for_step": steps[j].get("_api_id"),
                               "for_param": cb.get("target_path"),
                               "transform": "direct"})
        if step.get("needs_input") and idx in unresolved_keys:
            step["input_key"] = unresolved_keys[idx]

    # ── P1：写后读回显 ──
    # 1) 链内已有详情读：把回显断言挂到该读步骤（对比最近一次写响应）；
    # 2) 没有详情读：在写步骤后追加一个回显读步骤（最多 2 个）。
    echo_insertions: list[tuple[int, dict]] = []
    echo_enriched = 0
    write_idxs = [i for i, x in enumerate(step_interfaces)
                  if str(x.get("method", "")).upper() in ("POST", "PUT", "PATCH")]
    handled_writes: set[int] = set()
    for read_idx, read_intf in enumerate(step_interfaces):
        if str(read_intf.get("method", "")).upper() != "GET":
            continue
        if len(re.findall(r"\{[^}]+\}", str(read_intf.get("full_path") or ""))) != 1:
            continue
        prev_write = next((i for i in reversed(write_idxs) if i < read_idx), None)
        if prev_write is None:
            continue
        step = steps[positions[read_idx]] if read_idx in positions else None
        if not step:
            continue
        if _add_echo_assertions(step, step_interfaces[prev_write], read_intf,
                                prev_write, registry,
                                steps[positions[prev_write]] if prev_write in positions else None):
            echo_enriched += 1
            handled_writes.add(prev_write)

    try:
        from modeler import _build_step
    except Exception:
        _build_step = None
    if _build_step:
        for idx in write_idxs:
            if len(echo_insertions) >= 2 or idx in handled_writes:
                continue
            intf = step_interfaces[idx]
            j = positions.get(idx)
            if j is None or steps[j].get("needs_input"):
                continue
            entity = _entity_of(intf.get("full_path") or "")
            if any(str(i.get("method", "")).upper() == "GET"
                   and len(re.findall(r"\{[^}]+\}", str(i.get("full_path") or ""))) == 1
                   and _entity_of(i.get("full_path") or "") == entity
                   for i in step_interfaces[idx + 1:]):
                continue
            read_intf = _find_detail_read(entity, intf, registry)
            if not read_intf:
                continue
            read_step = _build_step(read_intf, steps[j].get("auth_ref") or "",
                                    registry, len(steps))
            read_step["name"] = str(read_step.get("name") or "read") + "_echo"
            pps = (read_intf.get("request") or {}).get("path_params") or []
            pname = (pps[0].get("name") if isinstance(pps[0], dict) else str(pps[0])) if pps else ""
            if not pname:
                tv = re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}",
                                str(read_intf.get("full_path") or ""))
                pname = tv[0] if tv else ""
            data_field = _data_field(registry)
            id_field = f"{data_field}.id" if data_field else "id"
            if pname:
                _set_path_from_interface(read_step, read_intf, pname,
                                         f"${{ctx:{intf.get('id')}:{id_field}}}")
                read_step["param_bindings"] = [{
                    "target_key": f"path.{pname}",
                    "target_type": "path",
                    "source_kind": "step_response",
                    "source_expr": f"$.step_{idx}.response.{id_field}",
                    "status": "bound",
                    "reason": "写后读回显：读取刚写入的资源",
                    "evidence": [f"registry:{intf.get('id')}"],
                }]
            if not _add_echo_assertions(read_step, intf, read_intf, idx, registry,
                                        steps[j]):
                continue
            echo_insertions.append((j, read_step))

    for j, read_step in sorted(echo_insertions, reverse=True):
        steps.insert(j + 1, read_step)

    if echo_insertions:
        # 插入回显步骤后重算链步骤在最终 steps 中的位置
        positions = {}
        search_from = 0
        for idx, intf in enumerate(step_interfaces):
            for j in range(search_from, len(steps)):
                if steps[j].get("_api_id") == intf.get("id"):
                    positions[idx] = j
                    search_from = j + 1
                    break

    # 移除被绑定/待输入路径参数的字面量 '1' 变量，避免 runner 静默兜底绕过绑定
    if bound_var_names:
        scenario["variables"] = [
            v for v in scenario.get("variables") or []
            if v.get("name") not in bound_var_names
        ]

    # 同一接口在链中出现多次时，确保 step name 唯一（runner 依赖 name 记录状态）
    seen_names: dict[str, int] = {}
    for s in steps:
        name = str(s.get("name") or "step")
        if name in seen_names:
            seen_names[name] += 1
            s["name"] = f"{name}_{seen_names[name]}"
        else:
            seen_names[name] = 1

    # 清理 / DB 断言若依赖已移除的变量（如臆造 id），直接移除并转人工，避免误删数据
    declared = {v.get("name") for v in scenario.get("variables") or []}

    def _unsafe_sql(sql: Any) -> bool:
        return any(n not in declared for n in re.findall(r"\$\{([^}]+)\}", str(sql or "")))

    for section, key in ((scenario.get("setup") or {}, "db_cleanup_before"),
                         (scenario.get("teardown") or {}, "db_cleanup_after")):
        items = section.get(key) or []
        kept = [sql for sql in items if not _unsafe_sql(sql)]
        for sql in items:
            if _unsafe_sql(sql):
                warnings.append(f"清理语句依赖未解析变量，已移除: {sql}")
        if key in section:
            section[key] = kept

    for s in steps:
        db_asserts = s.get("db_asserts") or []
        if not db_asserts:
            continue
        kept_asserts = []
        for a in db_asserts:
            if _unsafe_sql(a.get("where")) or _unsafe_sql(a.get("query")):
                warnings.append(f"{s.get('name')} 的 db_assert 依赖未解析变量，已移除")
                continue
            kept_asserts.append(a)
        s["db_asserts"] = kept_asserts

    # 路径参数全部由上游真实产出时，收紧业务码断言（取消“合法拒绝码”放宽）
    try:
        from modeler import _success_value
        success_value = _success_value(registry)
    except Exception:
        success_value = None
    code_field = (registry.get("response_format") or {}).get("code_field") or "code"
    if success_value is not None:
        for s in steps:
            path_bindings = [b for b in s.get("param_bindings") or []
                             if b.get("target_type") == "path"]
            if not path_bindings or s.get("needs_input"):
                continue
            if any(b.get("status") not in ("bound", "need_review") for b in path_bindings):
                continue
            for a in (s.get("assertions") or {}).get("jsonpath") or []:
                if (a.get("path") == f"$.{code_field}" and a.get("operator") == "in"
                        and success_value in (a.get("expected") or [])):
                    a["operator"] = "eq"
                    a["expected"] = success_value
                    a["message"] = f"$.{code_field} 应为成功码 {success_value}（路径参数由上游真实产出）"

    # 已绑定参数不再保留 unbound_dependencies 噪声
    for s in steps:
        consumed = {str(b.get("target_path")) for b in s.get("param_bindings") or []}
        if not consumed or "unbound_dependencies" not in s:
            continue
        kept_deps = [d for d in s.get("unbound_dependencies") or []
                     if d.get("request_param") not in consumed]
        if kept_deps:
            s["unbound_dependencies"] = kept_deps
        else:
            s.pop("unbound_dependencies", None)

    # 请求中已存在的 ctx 注入回填为 step_response，避免参数来源误报
    _sync_ctx_bindings(steps)

    # ── M6：流程级跨表清理（子→父逆序，基于 ctx；无法定位唯一键转 manual） ──
    cleanup = _generate_cleanup(steps, registry, table_meta)
    if cleanup["sql"]:
        teardown = scenario.setdefault("teardown", {})
        existing = [str(x) for x in teardown.get("db_cleanup_after") or []]
        teardown["db_cleanup_after"] = list(dict.fromkeys(existing + cleanup["sql"]))
    scenario.setdefault("cleanup", {})["strategy"] = cleanup["strategy"]
    for table in cleanup["manual_tables"]:
        warnings.append(f"清理策略待人工确认（无法定位唯一键）: {table}")

    scenario["template_version"] = 1
    signature_src = json.dumps(
        {"scenario_id": scenario_id, "steps": steps,
         "variables": scenario.get("variables") or []},
        ensure_ascii=False, sort_keys=True, default=str,
    )
    scenario["case_signature"] = "sha256:" + hashlib.sha256(
        signature_src.encode("utf-8")).hexdigest()

    summary = {
        "total": len(all_bindings),
        "bound": sum(1 for b in all_bindings if b.get("status") == "bound"),
        "need_review": sum(1 for b in all_bindings if b.get("status") == "need_review"),
        "user_input_required": sum(1 for b in all_bindings
                                   if b.get("status") == "user_input_required"),
        # V1 值指纹：本链有多少绑定来自上游响应值反查（证据可核对）
        "value_fingerprint": sum(
            1 for b in all_bindings
            if any(str(e).startswith("sample_response:") for e in b.get("evidence") or [])),
    }
    # V2：待确认绑定中带候选来源的数量（无候选时不输出该键，保持默认产物不变）
    _alt_count = sum(1 for b in all_bindings
                     if b.get("status") == "need_review" and b.get("alternatives"))
    if _alt_count:
        summary["need_review_with_alternatives"] = _alt_count
    remaining_unresolved = [u for u in inference.get("unresolved") or []
                            if str(u.get("key")) not in resolved_keys]
    plan_entry = {
        "chain_id": chain_id,
        "name": chain.get("name") or chain_id,
        "order_source": scenario["order_source"],
        "status": "draft",
        "scenario_id": scenario_id,
        "api_ids": [i.get("id") for i in step_interfaces],
        "steps": [
            {
                "index": pos,
                "chain_index": idx,
                "api_id": steps[pos].get("_api_id"),
                "param_bindings": steps[pos].get("param_bindings") or [],
                "needs_input": bool(steps[pos].get("needs_input")),
            }
            for idx, pos in sorted(positions.items())
        ],
        "unresolved": remaining_unresolved,
        "echo_steps": echo_enriched + len(echo_insertions),
        "cleanup": cleanup,
        "summary": summary,
        "warnings": warnings,
    }
    return scenario, plan_entry
