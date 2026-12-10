#!/usr/bin/env python3
"""flow_inference — 流程步骤参数绑定推断（P0 最小规则版）。

层级（与方案 §8.5 对齐，P0 先实现前四层）：
1) 关系复用：registry.param_flows 中已存在的 (source_api, source_field) → 目标参数；
2) 路径参数强制匹配：同实体上游步骤响应 id；
3) 名称/类型/样本证据：样本请求值命中；
4) 未解析 → user_input_required（不填默认值）。

约束：
- 不改写静态先验 confidence，不引入数值置信度；
- 只使用当前步骤之前的上游步骤作为候选来源，天然防自引用。
"""
from __future__ import annotations

from typing import Any

from flow_chain import normalize_path
from flow_relations import lookup as relation_lookup, touch as relation_touch

# 分页/技术字段不参与 body 自动映射（与方案一致）
_TECH_BLACKLIST = {
    "requestid", "request_id", "traceid", "trace_id", "pagesize", "page_size",
    "pagenum", "page_num", "timestamp", "page", "limit", "offset", "size",
    "total", "current", "token", "nonce", "sign",
}


def _norm(name: str) -> str:
    return str(name or "").replace("_", "").replace("-", "").lower()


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
        # 2) registry.param_flows 源码推断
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
            if field:
                return p_idx, field
        return None

    for idx, intf in enumerate(step_interfaces):
        api_id = intf.get("id") or ""
        sample = (samples or {}).get(
            f"{str(intf.get('method', '')).upper()} "
            f"{normalize_path(intf.get('full_path') or intf.get('path') or '')}"
        )
        sample_body = ((sample or {}).get("request") or {}).get("body") or {}
        sample_query = ((sample or {}).get("request") or {}).get("query") or {}

        # ── path 参数：关系复用 → 同实体上游 id → 未解析 ──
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
            res = resolved(idx, "path", name)
            if res:
                add_resolved(idx, "path", name, res)
                continue
            _add_unresolved(idx, api_id, "path", name, intf, unresolved)
            add(idx, "path", name, source_kind="user_input",
                source_expr=f"flow_data.yaml#{idx}_{name}",
                status="user_input_required",
                reason="无上游生产者，且无可信样本/代码默认值")

        # ── query 参数：关系复用 → 样本 → 代码默认 ──
        for name in _field_names(intf, "query_params"):
            src = flow_source(idx, "query", name)
            if src:
                p_idx, field = src
                add(idx, "query", name, source_kind="step_response",
                    source_expr=f"$.step_{p_idx}.response.{field}",
                    status="bound", reason="param_flows：上游响应字段",
                    evidence=[f"registry:param_flows:{step_interfaces[p_idx].get('id')}"])
            elif name in sample_query and sample_query[name] not in (None, ""):
                add(idx, "query", name, source_kind="sample",
                    source_expr=f"sample:{sample.get('sample_id')}",
                    status="bound", reason="样本请求 query 中取值一致",
                    evidence=[f"sample:{sample.get('sample_id')}"])
            elif (res := resolved(idx, "query", name)):
                add_resolved(idx, "query", name, res)
            else:
                add(idx, "query", name, source_kind="code_infer",
                    source_expr="default", status="bound",
                    reason="按字段类型生成默认值")

        # ── header 参数：关系复用 → 样本 → 未解析（仅当 registry 显式识别） ──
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

        # ── body 字段：关系复用 → 样本 → 代码默认（仅写方法实际带 body） ──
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
                    status="bound", reason="样本请求 body 中取值一致",
                    evidence=[f"sample:{sample.get('sample_id')}"])
            elif (res := resolved(idx, "body", name)):
                add_resolved(idx, "body", name, res)
            else:
                add(idx, "body", name, source_kind="code_infer",
                    source_expr="default", status="bound",
                    reason="按字段类型/约束生成默认值")

    summary = {
        "total": len(bindings),
        "bound": sum(1 for b in bindings if b["status"] == "bound"),
        "need_review": sum(1 for b in bindings if b["status"] == "need_review"),
        "user_input_required": sum(1 for b in bindings
                                   if b["status"] == "user_input_required"),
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
        if not entity or not (entity == stem or entity.rstrip("s") == stem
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
