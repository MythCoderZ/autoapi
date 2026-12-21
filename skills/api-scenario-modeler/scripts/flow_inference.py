#!/usr/bin/env python3
"""flow_inference — 流程步骤参数绑定推断（P0 最小规则版）。

层级（与方案 §8.5 对齐，P0 先实现前四层）：
1) 关系复用：registry.param_flows 中已存在的 (source_api, source_field) → 目标参数；
2) 路径参数强制匹配：同实体上游步骤响应 id；
3) 名称/类型/样本证据：样本响应值指纹 + 样本请求值命中；
4) 未解析 → user_input_required（不填默认值）。

约束：
- 不改写静态先验 confidence，不引入数值置信度；
- 只使用当前步骤之前的上游步骤作为候选来源，天然防自引用。
"""
from __future__ import annotations

from typing import Any

from flow_chain import normalize_path
from flow_data import singular_key as _singular_token
from flow_relations import lookup as relation_lookup, touch as relation_touch

# 分页/技术字段不参与 body 自动映射（与方案一致）
_TECH_BLACKLIST = {
    "requestid", "request_id", "traceid", "trace_id", "pagesize", "page_size",
    "pagenum", "page_num", "timestamp", "page", "limit", "offset", "size",
    "total", "current", "token", "nonce", "sign",
}


def _norm(name: str) -> str:
    return str(name or "").replace("_", "").replace("-", "").lower()


# ── 值指纹关联（V1）：用样本响应里的真实值反查下游参数来源 ──────────────────
# 只作第 3 层（名称/类型/样本证据）的增强证据：不越过关系复用与路径强制匹配，
# 不引入数值置信——同名命中升级为 bound，异名命中只标 need_review。
_VALUE_POOL_LIMIT = 200      # 单个响应展平上限，防大响应体拖慢
_VALUE_DEPTH_LIMIT = 6       # 展平最大深度
_NOISE_VALUES = {"0", "1", "-1", "200", "ok", "true", "false", "null", "none"}
_SENSITIVE_LEAF = ("password", "secret", "token", "credential", "privatekey",
                   "accesskey", "apikey", "signature")
_REDACTED_PREFIX = "***redacted("


def _is_redacted(value: Any) -> bool:
    """脱敏占位值（redact.fingerprint 产物）不得当作真实取值。"""
    return isinstance(value, str) and value.startswith(_REDACTED_PREFIX)


def _fingerprint_ok(value: Any) -> bool:
    """值指纹防护门：过滤布尔、噪声字面量、脱敏占位、过短值与短数字。"""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return False
    text = str(value).strip()
    if len(text) < 3:
        return False
    if text.lower() in _NOISE_VALUES or _is_redacted(text):
        return False
    digits = text.lstrip("-")
    return not (digits.isdigit() and len(digits) < 4)


def _flatten_response(payload: Any) -> list[tuple[str, str, Any]]:
    """展平响应体为 (json 路径, 叶子字段名, 值)。

    不进入数组：ctx 取值不支持下标，避免生成 runner 无法解析的表达式。
    """
    rows: list[tuple[str, str, Any]] = []

    def walk(node: Any, path: str, depth: int) -> None:
        if len(rows) >= _VALUE_POOL_LIMIT or depth > _VALUE_DEPTH_LIMIT:
            return
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{path}.{k}" if path else str(k), depth + 1)
        elif isinstance(node, list):
            return
        elif path:
            leaf = path.rsplit(".", 1)[-1]
            if any(h in leaf.lower().replace("_", "") for h in _SENSITIVE_LEAF):
                return
            rows.append((path, leaf, node))

    walk(payload, "", 0)
    return rows


def _sample_of(intf: dict, samples: dict | None) -> dict | None:
    if not samples:
        return None
    return samples.get(f"{str(intf.get('method', '')).upper()} "
                       f"{normalize_path(intf.get('full_path') or intf.get('path') or '')}")


def _sample_request_value(sample: dict | None, location: str, name: str) -> Any:
    """下游样本请求里该参数的取值（body/query）；无样本返回 None。"""
    req = (sample or {}).get("request") or {}
    container = req.get(location) if location in ("body", "query") else None
    return container.get(name) if isinstance(container, dict) else None


def _sample_path_value(step_interfaces: list[dict], idx: int, name: str,
                       sample: dict | None) -> Any:
    """从下游样本的具象 path 取出路径参数值（按模板段位对齐）。"""
    concrete = str((sample or {}).get("path") or "")
    tpl = str(step_interfaces[idx].get("full_path") or step_interfaces[idx].get("path") or "")
    tpl_segs = [s for s in tpl.split("/") if s]
    con_segs = [s for s in concrete.split("/") if s]
    if not concrete or len(tpl_segs) != len(con_segs):
        return None
    for tpl_seg, con_seg in zip(tpl_segs, con_segs):
        if not tpl_seg.startswith(("{", "${")):
            continue
        if _norm(tpl_seg.strip("${}")) == _norm(name):
            return con_seg
    return None


def _field_names(intf: dict, section: str) -> list[str]:
    fields = ((intf.get("request") or {}).get(section) or [])
    names: list[str] = []
    for f in fields:
        if isinstance(f, dict):
            names.append(f.get("json_name") or f.get("name") or "")
        else:
            names.append(str(f))
    return [n for n in names if n]


def _response_field_names(intf: dict) -> set[str]:
    names = set()
    for f in (intf.get("response") or {}).get("body_fields") or []:
        if isinstance(f, dict):
            n = f.get("json_name") or f.get("name")
            if n:
                names.add(str(n))
    return names


def _resolve_producer_field(producer: dict, field: str) -> str:
    """修正 analyzer 启发式字段（如 data.apiId → data.id）到真实响应字段。"""
    if not field:
        return field
    names = _response_field_names(producer)
    if not names:
        return field
    parts = field.split(".")
    leaf = parts[-1]
    if leaf in names:
        return field
    if leaf.lower().endswith("apiid") and "id" in names:
        return ".".join(parts[:-1] + ["id"])
    return field


def _response_has_id(intf: dict) -> bool:
    for f in (intf.get("response") or {}).get("body_fields") or []:
        if isinstance(f, dict) and _norm(f.get("json_name") or f.get("name")) == "id":
            return True
    return "id" in str((intf.get("response") or {}).get("primary_type") or "").lower()


def _entity_of(path: str) -> str:
    from flow_chain import business_entity
    return business_entity(path)


def _data_field(registry: dict) -> str:
    rf = registry.get("response_format") or {}
    return str(rf.get("data_field") or "") if rf.get("detected") else ""


def _with_wrapper(field: str, registry: dict) -> str:
    field = str(field or "").lstrip("$.")
    if field.startswith("data.") or not _data_field(registry):
        return field
    return f"{_data_field(registry)}.{field}" if field else _data_field(registry)


def _type_hint(intf: dict, section: str, name: str) -> str:
    for f in ((intf.get("request") or {}).get(section) or []):
        if isinstance(f, dict) and name in (f.get("json_name"), f.get("name")):
            raw = str(f.get("type") or "").lower()
            if any(t in raw for t in ("int", "long", "short", "integer")):
                return "number"
            if "bool" in raw:
                return "boolean"
            return "string"
    return "string"


def _example_for(hint: str) -> Any:
    return {"number": 10001, "boolean": True}.get(hint, "example_value")


def infer_bindings(step_interfaces: list[dict], registry: dict,
                   samples: dict[str, dict] | None = None,
                   relations: dict | None = None,
                   resolutions: dict | None = None) -> dict:
    """为一条链推断每个入参的来源，返回 bindings / unresolved / summary。"""
    flows = registry.get("param_flows") or []
    resolutions = resolutions or {}
    id_to_index = {i.get("id"): idx for idx, i in enumerate(step_interfaces)}
    bindings: list[dict] = []
    unresolved: list[dict] = []

    def add(step_idx: int, target_type: str, target_path: str, *, source_kind: str,
            source_expr: str, status: str, reason: str,
            evidence: list[str] | None = None) -> None:
        bindings.append({
            "step_index": step_idx,
            "target_key": f"{target_type}.{target_path}",
            "target_type": target_type,
            "target_path": target_path,
            "source_kind": source_kind,
            "source_expr": source_expr,
            "status": status,
            "reason": reason,
            "evidence": evidence or [],
        })

    def resolved(step_idx: int, loc: str, name: str) -> dict | None:
        return resolutions.get(f"{step_idx}:{loc}:{name}")

    def add_resolved(step_idx: int, loc: str, name: str, res: dict) -> None:
        add(step_idx, loc, name, source_kind=str(res.get("source_kind") or "fixed"),
            source_expr=str(res.get("source_expr") or "fixed"),
            status="bound",
            reason="只读数据解析：样本/代码枚举/DB 模板命中",
            evidence=list(res.get("evidence") or []))
        bindings[-1]["value"] = res.get("value")

    # ── 值指纹：上游样本响应值池（按步骤缓存展平结果，避免重复遍历大响应体）──
    flat_cache: dict[int, list[tuple[str, str, Any]]] = {}

    def upstream_pool(step_idx: int) -> list[tuple[int, str, str, Any]]:
        if not samples:
            return []
        pool: list[tuple[int, str, str, Any]] = []
        for p_idx in range(step_idx):
            rows = flat_cache.get(p_idx)
            if rows is None:
                rows = _flatten_response(
                    (_sample_of(step_interfaces[p_idx], samples) or {}).get("response"))
                flat_cache[p_idx] = rows
            pool.extend((p_idx, leaf, path, val) for path, leaf, val in rows)
        return pool

    def fingerprint(name: str, value: Any,
                    pool: list[tuple[int, str, str, Any]]) -> tuple[int, str, Any, bool] | None:
        """在值池中反查入参取值来自哪个上游响应字段（就近优先，同名优先）。

        返回 (上游步骤, 响应字段路径, 值, 是否同名字段)；无命中返回 None。
        """
        if not pool or not _fingerprint_ok(value):
            return None
        text = str(value).strip()
        same_hit: tuple[int, str, Any, bool] | None = None
        any_hit: tuple[int, str, Any, bool] | None = None
        for p_idx, leaf, path, val in reversed(pool):
            if str(val).strip() != text:
                continue
            if _norm(leaf) == _norm(name):
                if same_hit is None:
                    same_hit = (p_idx, path, val, True)
            elif any_hit is None:
                any_hit = (p_idx, path, val, False)
        return same_hit or any_hit

    def add_fingerprint(step_idx: int, loc: str, name: str, hit: tuple) -> None:
        p_idx, field, _value, same = hit
        add(step_idx, loc, name, source_kind="step_response",
            source_expr=f"$.step_{p_idx}.response.{field}",
            status="bound" if same else "need_review",
            reason=("样本响应值指纹：上游响应字段取值与入参一致" if same
                    else "样本响应值指纹（上游字段名不一致，待确认）"),
            evidence=[f"sample_response:{step_interfaces[p_idx].get('id')}:{field}"])

    def flow_source(step_idx: int, target_type: str, name: str) -> tuple[int, str] | None:
        """查找当前步骤之前的生产者：已沉淀关系优先，其次 registry.param_flows。"""
        consumer_api = step_interfaces[step_idx].get("id")
        # 1) 关系资产复用（confirmed > draft，ignored 不参与）
        if relations:
            for p_idx in range(step_idx - 1, -1, -1):
                rel = relation_lookup(relations, step_interfaces[p_idx].get("id") or "",
                                      consumer_api, name)
                if not rel:
                    continue
                relation_touch(relations, rel)
                field = _resolve_producer_field(step_interfaces[p_idx],
                                                rel.get("from_field") or "")
                if field:
                    return p_idx, field
        # 2) registry.param_flows 源码推断：多个生产者时取离当前步骤最近的上游
        #    （与关系复用分支同口径，避免绑到状态机早期步骤的旧值）；
        #    优先选响应里确实含该字段的生产者，避免就近绑到不返回该值的接口。
        candidates: list[tuple[int, str, bool]] = []
        for pf in flows:
            to = pf.get("to") or {}
            frm = pf.get("from") or {}
            if to.get("api") != consumer_api:
                continue
            if _norm(to.get("param")) != _norm(name):
                continue
            p_idx = id_to_index.get(frm.get("api"))
            if p_idx is None or p_idx >= step_idx:
                continue
            field = _with_wrapper(frm.get("field") or "", registry)
            field = _resolve_producer_field(step_interfaces[p_idx], field)
            if not field:
                continue
            names = _response_field_names(step_interfaces[p_idx])
            candidates.append((p_idx, field, not names or field.split(".")[-1] in names))
        if not candidates:
            return None
        verified = [c for c in candidates if c[2]] or candidates
        best = max(verified, key=lambda c: c[0])
        return best[0], best[1]

    for idx, intf in enumerate(step_interfaces):
        api_id = intf.get("id") or ""
        sample = _sample_of(intf, samples)
        sample_body = ((sample or {}).get("request") or {}).get("body") or {}
        sample_query = ((sample or {}).get("request") or {}).get("query") or {}
        pool = upstream_pool(idx)

        # ── path 参数：关系复用 → 值指纹(同名) → 同实体上游 id → 值指纹(异名) → 未解析 ──
        for name in _field_names(intf, "path_params"):
            src = flow_source(idx, "path", name)
            if src:
                p_idx, field = src
                add(idx, "path", name, source_kind="step_response",
                    source_expr=f"$.step_{p_idx}.response.{field}",
                    status="bound",
                    reason=f"param_flows：步骤 {p_idx} 的上游响应字段",
                    evidence=[f"registry:param_flows:{step_interfaces[p_idx].get('id')}"])
                continue
            hit = fingerprint(name,
                              _sample_path_value(step_interfaces, idx, name, sample), pool)
            if hit and hit[3]:
                add_fingerprint(idx, "path", name, hit)
                continue
            heuristic = _path_heuristic(step_interfaces, idx, name, registry)
            if heuristic:
                p_idx, field, exact = heuristic
                add(idx, "path", name, source_kind="step_response",
                    source_expr=f"$.step_{p_idx}.response.{field}",
                    status="bound" if exact else "need_review",
                    reason=("同一实体上游步骤返回 id" if exact
                            else "同实体上游响应 id（字段名不完全一致，待确认）"),
                    evidence=[f"registry:path_param:{step_interfaces[p_idx].get('id')}"])
                continue
            if hit:
                add_fingerprint(idx, "path", name, hit)
                continue
            res = resolved(idx, "path", name)
            if res:
                add_resolved(idx, "path", name, res)
                continue
            _add_unresolved(idx, api_id, "path", name, intf, unresolved)
            add(idx, "path", name, source_kind="user_input",
                source_expr=f"flow_data.yaml#{idx}_{name}",
                status="user_input_required",
                reason="无上游生产者，且无可信样本/代码默认值")

        # ── query 参数：关系复用 → 值指纹 → 样本 → 代码默认 ──
        for name in _field_names(intf, "query_params"):
            src = flow_source(idx, "query", name)
            if src:
                p_idx, field = src
                add(idx, "query", name, source_kind="step_response",
                    source_expr=f"$.step_{p_idx}.response.{field}",
                    status="bound", reason="param_flows：上游响应字段",
                    evidence=[f"registry:param_flows:{step_interfaces[p_idx].get('id')}"])
                continue
            hit = fingerprint(name,
                              _sample_request_value(sample, "query", name), pool)
            if hit:
                add_fingerprint(idx, "query", name, hit)
            elif name in sample_query and sample_query[name] not in (None, ""):
                add(idx, "query", name, source_kind="sample",
                    source_expr=f"sample:{sample.get('sample_id')}",
                    status="bound",
                    reason=("样本请求 query 命中但值已脱敏，仅作字段存在证据"
                            if _is_redacted(sample_query[name])
                            else "样本请求 query 中取值一致"),
                    evidence=[f"sample:{sample.get('sample_id')}"])
            elif (res := resolved(idx, "query", name)):
                add_resolved(idx, "query", name, res)
            else:
                add(idx, "query", name, source_kind="code_infer",
                    source_expr="default", status="bound",
                    reason="按字段类型生成默认值")

        # ── header 参数：关系复用 → 样本 → 未解析（仅当 registry 显式识别） ──
        # 注：header 多为凭据类注入，不参与值指纹，避免用响应值冒充 token
        for name in _field_names(intf, "header_params"):
            src = flow_source(idx, "header", name)
            if src:
                p_idx, field = src
                add(idx, "header", name, source_kind="step_response",
                    source_expr=f"$.step_{p_idx}.response.{field}",
                    status="bound", reason="param_flows：上游响应字段（header 注入）",
                    evidence=[f"registry:param_flows:{step_interfaces[p_idx].get('id')}"])
                continue
            if (res := resolved(idx, "header", name)):
                add_resolved(idx, "header", name, res)
                continue
            add(idx, "header", name, source_kind="user_input",
                source_expr=f"flow_data.yaml#{idx}_{name}",
                status="user_input_required",
                reason="header 无上游生产者，需人工提供")
            _add_unresolved(idx, api_id, "header", name, intf, unresolved)

        # ── body 字段：关系复用 → 值指纹 → 实体 id → 样本 → 代码默认（仅写方法带 body） ──
        has_body = str(intf.get("method", "")).upper() in ("POST", "PUT", "PATCH")
        for name in (_field_names(intf, "body_fields") if has_body else []):
            if _norm(name) in _TECH_BLACKLIST:
                add(idx, "body", name, source_kind="code_infer",
                    source_expr="default", status="bound",
                    reason="分页/技术字段，不参与自动映射，仅生成占位值")
                continue
            src = flow_source(idx, "body", name)
            if src:
                p_idx, field = src
                add(idx, "body", name, source_kind="step_response",
                    source_expr=f"$.step_{p_idx}.response.{field}",
                    status="bound", reason="param_flows：上游响应字段",
                    evidence=[f"registry:param_flows:{step_interfaces[p_idx].get('id')}"])
                continue
            hit = fingerprint(name,
                              _sample_request_value(sample, "body", name), pool)
            if hit:
                add_fingerprint(idx, "body", name, hit)
            elif (heuristic := _entity_id_source(step_interfaces, idx, name, registry)):
                p_idx, field = heuristic
                add(idx, "body", name, source_kind="step_response",
                    source_expr=f"$.step_{p_idx}.response.{field}",
                    status="need_review",
                    reason="字段名 + 同实体上游响应 id（建议人工确认）",
                    evidence=[f"registry:entity_id:{step_interfaces[p_idx].get('id')}"])
            elif name in sample_body and sample_body[name] not in (None, "", [], {}):
                add(idx, "body", name, source_kind="sample",
                    source_expr=f"sample:{sample.get('sample_id')}",
                    status="bound",
                    reason=("样本请求 body 命中但值已脱敏，仅作字段存在证据"
                            if _is_redacted(sample_body[name])
                            else "样本请求 body 中取值一致"),
                    evidence=[f"sample:{sample.get('sample_id')}"])
            elif (res := resolved(idx, "body", name)):
                add_resolved(idx, "body", name, res)
            else:
                add(idx, "body", name, source_kind="code_infer",
                    source_expr="default", status="bound",
                    reason="按字段类型/约束生成默认值")

    # ── V2：待确认绑定附候选来源留档 ─────────────────────────────────────────
    # 纯增量字段：不改主选 source_expr、不改 status、不参与打分、不进执行产物；
    # 只为人工改选提供「还有哪些上游能产出该参数」，避免反查 registry。
    def alternatives_for(binding: dict) -> list[dict]:
        step_idx = int(binding.get("step_index", -1))
        name = str(binding.get("target_path") or "")
        loc = str(binding.get("target_type") or "")
        if step_idx < 0 or step_idx >= len(step_interfaces):
            return []
        consumer = step_interfaces[step_idx]
        cands: list[dict] = []

        def push(p_idx: int, field: str, rule: str, evidence_kind: str) -> None:
            cands.append({
                "api_id": step_interfaces[p_idx].get("id"),
                "step_index": p_idx,
                "field": field,
                "source_expr": f"$.step_{p_idx}.response.{field}",
                "rule": rule,
                "evidence_kind": evidence_kind,
            })

        # 1) 已沉淀关系（人工确认过、但本次未被主选采用）
        if relations:
            for p_idx in range(step_idx - 1, -1, -1):
                rel = relation_lookup(relations, step_interfaces[p_idx].get("id") or "",
                                      consumer.get("id") or "", name)
                if not rel:
                    continue
                field = _resolve_producer_field(step_interfaces[p_idx],
                                                rel.get("from_field") or "")
                if field:
                    push(p_idx, field, "flow_relations", "relation")
        # 2) registry.param_flows 的其它生产者（多生产者时列出全部，主选仍取最近）
        for pf in flows:
            to, frm = pf.get("to") or {}, pf.get("from") or {}
            if to.get("api") != consumer.get("id"):
                continue
            if _norm(to.get("param")) != _norm(name):
                continue
            p_idx = id_to_index.get(frm.get("api"))
            if p_idx is None or p_idx >= step_idx:
                continue
            field = _resolve_producer_field(
                step_interfaces[p_idx], _with_wrapper(frm.get("field") or "", registry))
            if field:
                push(p_idx, field, "registry.param_flows", "source_inferred")
        # 3) 同实体上游响应 id（路径参数 / 实体 id 字段）
        if loc == "path":
            heuristic = _path_heuristic(step_interfaces, step_idx, name, registry)
            if heuristic:
                push(heuristic[0], heuristic[1], "registry.entity_id", "inference")
        elif loc == "body":
            heuristic = _entity_id_source(step_interfaces, step_idx, name, registry)
            if heuristic:
                push(heuristic[0], heuristic[1], "registry.entity_id", "inference")
        # 4) 值指纹：上游响应中与下游取值相同的其它字段（含异名）
        sample = _sample_of(consumer, samples)
        value = (_sample_path_value(step_interfaces, step_idx, name, sample)
                 if loc == "path" else _sample_request_value(sample, loc, name))
        if _fingerprint_ok(value):
            text = str(value).strip()
            for p_idx, _leaf, path, val in reversed(upstream_pool(step_idx)):
                if str(val).strip() == text:
                    push(p_idx, path, "sample_response", "sample_response")

        order = {"flow_relations": 0, "registry.param_flows": 1,
                 "registry.entity_id": 2, "sample_response": 3}
        primary = str(binding.get("source_expr") or "")
        seen: set[str] = {primary}
        out: list[dict] = []
        for cand in sorted(cands, key=lambda c: (order.get(c["rule"], 9),
                                                 -int(c["step_index"]))):
            if cand["source_expr"] in seen:
                continue
            seen.add(cand["source_expr"])
            out.append(cand)
            if len(out) >= 3:
                break
        return out

    for binding in bindings:
        if binding.get("status") != "need_review":
            continue
        alternatives = alternatives_for(binding)
        if alternatives:
            binding["alternatives"] = alternatives

    summary = {
        "total": len(bindings),
        "bound": sum(1 for b in bindings if b["status"] == "bound"),
        "need_review": sum(1 for b in bindings if b["status"] == "need_review"),
        "user_input_required": sum(1 for b in bindings
                                   if b["status"] == "user_input_required"),
        # V1 值指纹命中数（同名 bound + 异名 need_review）：供报告核对证据来源占比
        "value_fingerprint": sum(1 for b in bindings
                                 if any(str(e).startswith("sample_response:")
                                        for e in b.get("evidence") or [])),
    }
    return {"bindings": bindings, "unresolved": unresolved, "summary": summary}


def _path_heuristic(step_interfaces: list[dict], idx: int, name: str,
                    registry: dict) -> tuple[int, str, bool] | None:
    """同实体上游步骤响应 id 作为路径参数来源（取最近的生产者）。"""
    target_entity = _entity_of(step_interfaces[idx].get("full_path")
                               or step_interfaces[idx].get("path") or "")
    for p_idx in range(idx - 1, -1, -1):
        producer = step_interfaces[p_idx]
        if _entity_of(producer.get("full_path") or producer.get("path") or "") != target_entity:
            continue
        if not _response_has_id(producer):
            continue
        field = _with_wrapper("id", registry)
        exact = _norm(name) in ("id", _norm(target_entity) + "id")
        return p_idx, field, exact
    return None


def _entity_id_source(step_interfaces: list[dict], idx: int, name: str,
                      registry: dict) -> tuple[int, str] | None:
    """body.<entity>Id 绑定到同实体上游步骤的响应 id（P1 名称+证据）。"""
    low = str(name or "").lower()
    if not low.endswith("id") or len(low) <= 3:
        return None
    stem = low[:-2]
    for p_idx in range(idx - 1, -1, -1):
        producer = step_interfaces[p_idx]
        entity = _entity_of(producer.get("full_path") or producer.get("path") or "")
        entity = str(entity or "").lower()
        if not entity or not (entity == stem or _singular_token(entity) == stem
                              or entity == stem + "s"):
            continue
        if not _response_has_id(producer):
            continue
        return p_idx, _with_wrapper("id", registry)
    return None


def _add_unresolved(idx: int, api_id: str, location: str, name: str,
                    intf: dict, unresolved: list[dict]) -> None:
    hint = _type_hint(intf, f"{location}_params", name)
    unresolved.append({
        "key": f"{idx}_{name}",
        "step_index": idx,
        "api_id": api_id,
        "target_key": f"{location}.{name}",
        "type": hint,
        "question": f"请提供 {api_id} 的 {location}.{name} 有效值"
                    "（无法从代码/DB/样本推断）",
        "example": _example_for(hint),
        "blocking": True,
    })
