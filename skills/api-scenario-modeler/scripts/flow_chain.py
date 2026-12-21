#!/usr/bin/env python3
"""flow_chain — 业务流程链加载、接口解析与候选链生成（P0）。

约束：
- 只读 registry/odg，不修改既有场景产物；
- 业务顺序只来自人工声明的 flow_chains.yaml 或资源生命周期模板（候选，draft）；
- ODG/param_flows 只用于参数生产者推断，不直接作为步骤顺序依据。
"""
from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path
from typing import Any

import yaml


def _load_normalizer():
    """复用 frontend_backend_matcher 的路径归一化（与前端匹配同口径）。"""
    try:
        api_root = Path(__file__).resolve().parents[2]
        scripts = api_root / "api-interface-detector" / "scripts"
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        from frontend_backend_matcher import _normalize_backend_url  # type: ignore
        return _normalize_backend_url
    except Exception:  # pragma: no cover - 兜底保持同口径
        def _fallback(url: str) -> str:
            u = (url or "").strip().rstrip("/")
            u = re.sub(r"^https?://[^/]+", "", u)
            u = re.sub(r"/\$\{[^}]+\}", "/{param}", u)
            u = re.sub(r"/:[\w]+", "/{param}", u)
            u = re.sub(r"/<[^>]+>", "/{param}", u)
            u = re.sub(r"/\{[^}]+\}", "/{param}", u)
            return u.lower()
        return _fallback


normalize_path = _load_normalizer()


def _match_norm(path: str) -> str:
    """匹配用归一化：数字 id → {param}，再走前端同口径归一化。"""
    concrete = re.sub(r"/\d+(?=/|$)", "/{param}", str(path or ""))
    return normalize_path(concrete)


def split_endpoint(ref: str) -> tuple[str, str]:
    """把 'GET /api/x' 或 api_id（'GET /api/x@C:1'）拆成 (method, path)。"""
    m = re.match(r"^\s*([A-Za-z]+)\s+(.+?)\s*$", str(ref or ""))
    if not m:
        return "", str(ref or "").strip()
    method, rest = m.group(1).upper(), m.group(2).strip()
    path = rest.split("@", 1)[0]
    return method, path


def _intf_path(intf: dict) -> str:
    return str(intf.get("full_path") or intf.get("path") or "")


def _dedup_by_id(items: list[dict]) -> list[dict]:
    """按 api id 去重并保持顺序。

    registry 可能因多次扫描产生同一接口的重复条目；这种重复不是业务歧义，
    不能因此把唯一接口误判为 ambiguous。
    """
    seen: set[str] = set()
    out: list[dict] = []
    for item in items:
        key = str(item.get("id") or id(item))
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def resolve_interface(ref: str, interfaces: list[dict]) -> tuple[dict | None, str]:
    """按 api_id 或 'METHOD /path' 解析接口；返回 (接口, 匹配方式)。"""
    ref = str(ref or "").strip()
    if not ref:
        return None, "empty"
    for intf in interfaces:
        if intf.get("id") == ref:
            return intf, "api_id"

    method, path = split_endpoint(ref)
    if not method:
        return None, "bad_ref"

    exact = _dedup_by_id([i for i in interfaces
                          if str(i.get("method", "")).upper() == method and _intf_path(i) == path])
    if len(exact) == 1:
        return exact[0], "method_path"
    if len(exact) > 1:
        return exact[0], "method_path_ambiguous"

    target = _match_norm(path)
    fuzzy = _dedup_by_id([i for i in interfaces
                          if str(i.get("method", "")).upper() == method
                          and _match_norm(_intf_path(i)) == target])
    if len(fuzzy) == 1:
        return fuzzy[0], "normalized"
    if len(fuzzy) > 1:
        return fuzzy[0], "normalized_ambiguous"
    return None, "not_found"


def load_flow_chains(path: str | None) -> list[dict]:
    """读取 flow_chains.yaml；文件不存在/格式错误返回空列表。"""
    if not path or not Path(path).is_file():
        return []
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return []
    chains = raw.get("chains") if isinstance(raw, dict) else None
    if not isinstance(chains, list):
        return []
    result: list[dict] = []
    for idx, chain in enumerate(chains):
        if not isinstance(chain, dict):
            continue
        steps = chain.get("steps") or []
        if not isinstance(steps, list) or not steps:
            continue
        norm_steps = []
        for s in steps:
            if isinstance(s, str):
                norm_steps.append({"api": s})
            elif isinstance(s, dict) and s.get("api"):
                norm_steps.append(dict(s))
        if not norm_steps:
            continue
        result.append({
            **chain,
            "id": str(chain.get("id") or f"chain_{idx}"),
            "steps": norm_steps,
        })
    return result


_ACTION_VERBS = {
    "pay", "cancel", "review", "approve", "reject", "claim", "use", "restore",
    "login", "logout", "refresh", "register", "upload", "mine", "detail", "list",
    "add", "remove", "update", "delete", "create", "checkout", "ship", "confirm",
}


def business_entity(path: str) -> str:
    """业务实体名：跳过路径参数与动作段，取最近的非参数资源段。

    例：/api/orders/{id}/pay → orders；/api/addresses/{id} → addresses；
        /api/coupons/{id}/claim → coupons；/api/users/{id} → users。
    """
    segs = [p for p in str(path or "").split("/") if p]
    for seg in reversed(segs):
        low = seg.lower()
        if seg.startswith("{"):  # 路径参数（含 {id}、{filename:.+}）
            continue
        if low in _ACTION_VERBS:
            continue
        return seg
    return "resource"


def _entity_of(path: str) -> str:
    return business_entity(path)


def _pick(interfaces: list[dict], method: str, *, has_param: bool | None = None) -> list[dict]:
    out = []
    for intf in interfaces:
        if str(intf.get("method", "")).upper() != method:
            continue
        path = _intf_path(intf)
        if has_param is True and not re.search(r"\{[^}]+\}", path):
            continue
        if has_param is False and re.search(r"\{[^}]+\}", path):
            continue
        out.append(intf)
    return out


def _chain_score(steps: list[dict], has_create: bool) -> float:
    """候选评分（仅排序，不写入 Evidence Contract）。"""
    coverage = min(len(steps), 5) / 5.0
    dependency = 1.0 if has_create else 0.0
    template = 1.0
    risk_penalty = 0.1 if any(s.get("method") == "DELETE" for s in steps) else 0.0
    return round(0.35 * coverage + 0.25 * dependency + 0.10 * template + 0.30 - risk_penalty, 4)


def build_candidates(registry: dict, top_k: int | None = 3) -> list[dict]:
    """按资源生命周期模板生成候选链（create → read → update → delete）。

    P1-2: top_k=None 时不截断，返回完整候选集；由调用方先做变更过滤再按来源配额裁剪，
    避免相关链在过滤前就被全局 top_k 丢掉。
    """
    interfaces = list(registry.get("interfaces") or [])
    by_entity: dict[str, list[dict]] = {}
    for intf in interfaces:
        entity = _entity_of(_intf_path(intf))
        if not entity or entity == "resource":
            continue
        by_entity.setdefault(entity, []).append(intf)

    candidates: list[dict] = []
    for entity, items in by_entity.items():
        creates = [i for i in _pick(items, "POST", has_param=False)
                   if not re.search(r"/(login|register|logout|refresh|upload|pay|cancel|claim)$",
                                    _intf_path(i).rstrip("/"))]
        if not creates:
            continue
        create = sorted(creates, key=lambda i: len(_intf_path(i)))[0]
        reads = _pick(items, "GET", has_param=True) + _pick(items, "GET", has_param=False)
        updates = _pick(items, "PUT", has_param=True)
        deletes = _pick(items, "DELETE", has_param=True)

        steps: list[dict] = [create]
        if reads:
            steps.append(sorted(reads, key=lambda i: 0 if re.search(r"\{[^}]+\}", _intf_path(i)) else 1)[0])
        if updates:
            steps.append(updates[0])
        if deletes:
            steps.append(deletes[0])
        if len(steps) < 2:
            continue

        api_ids = [i["id"] for i in steps]
        digest = hashlib.sha256("|".join(api_ids).encode("utf-8")).hexdigest()[:8]
        candidates.append({
            "id": f"candidate_{re.sub(r'[^a-z0-9]+', '_', entity.lower())}_{digest}",
            "name": f"{entity} 资源生命周期候选链",
            "target_api": steps[-1]["id"],
            "order_source": "crud_template",
            "status": "draft",
            "score": _chain_score(steps, True),
            "evidence": [f"registry:{api_id}" for api_id in api_ids],
            "steps": [{"api": api_id} for api_id in api_ids],
        })

    # P2：基于跨表依赖的父子链（create parent → create child → read child）
    candidates.extend(_fk_candidates(interfaces, registry, top_k))
    dedup: dict[tuple, dict] = {}
    for c in candidates:
        key = tuple(s.get("api") for s in c.get("steps") or [])
        if key not in dedup or c.get("score", 0) > dedup[key].get("score", 0):
            dedup[key] = c
    candidates = sorted(dedup.values(), key=lambda c: c.get("score", 0), reverse=True)
    if top_k is None:
        return candidates
    return candidates[:max(int(top_k or 3), 1)]


def _interfaces_for_table(interfaces: list[dict], table: str) -> list[dict]:
    out = []
    for intf in interfaces:
        for touch in (intf.get("db") or {}).get("tables_touched") or []:
            if str(touch.get("table") or "").lower() == table.lower():
                out.append(intf)
                break
    return out


def _fk_candidates(interfaces: list[dict], registry: dict, top_k: int | None) -> list[dict]:
    """按 FK 依赖构造 parent→child 候选链（draft）。top_k=None 不截断。"""
    out: list[dict] = []
    for dep in registry.get("cross_table_deps") or []:
        parent, child = str(dep.get("from") or ""), str(dep.get("to") or "")
        if not parent or not child:
            continue
        p_items = _interfaces_for_table(interfaces, parent)
        c_items = _interfaces_for_table(interfaces, child)
        creates = lambda items: [i for i in _pick(items, "POST", has_param=False)
                                 if "login" not in _intf_path(i).lower()]
        p_create = sorted(creates(p_items), key=lambda i: len(_intf_path(i)))
        c_create = sorted(creates(c_items), key=lambda i: len(_intf_path(i)))
        c_reads = _pick(c_items, "GET", has_param=True)
        if not p_create or not c_create:
            continue
        steps = [p_create[0], c_create[0]]
        if c_reads:
            steps.append(sorted(c_reads, key=lambda i: len(_intf_path(i)))[0])
        if len(steps) < 2:
            continue
        api_ids = [i["id"] for i in steps]
        digest = hashlib.sha256("|".join(api_ids).encode("utf-8")).hexdigest()[:8]
        out.append({
            "id": f"candidate_fk_{_safe_entity(parent)}_{_safe_entity(child)}_{digest}",
            "name": f"{parent} → {child} 依赖候选链",
            "target_api": steps[-1]["id"],
            "order_source": "fk_graph",
            "status": "draft",
            "score": 0.55 if len(steps) >= 3 else 0.45,
            "evidence": [f"cross_table_deps:{parent}->{child}"] + [
                f"registry:{a}" for a in api_ids],
            "steps": [{"api": a} for a in api_ids],
        })
        if top_k is not None and len(out) >= max(int(top_k or 3), 1):
            break
    return out


def _safe_entity(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(name or "").lower()).strip("_") or "entity"


# ── M1：反向流程编排（从目标接口反推依赖链） ─────────────────────────────

def _norm_key(name: Any) -> str:
    return str(name or "").replace("_", "").replace("-", "").lower()


def _has_id_response(intf: dict) -> bool:
    for f in (intf.get("response") or {}).get("body_fields") or []:
        if isinstance(f, dict) and _norm_key(f.get("json_name") or f.get("name")) == "id":
            return True
    return "id" in str((intf.get("response") or {}).get("primary_type") or "").lower()


def _path_is_prefix(short_path: str, long_path: str) -> bool:
    """字面前缀判定：/api/orders 是 /api/orders/{id}/refund 的资源前缀。

    仅做逐段字面比较（不折叠占位符），保守避免跨资源误判。
    """
    short = [s for s in str(short_path or "").split("/") if s]
    long = [s for s in str(long_path or "").split("/") if s]
    return bool(short) and len(short) < len(long) and long[:len(short)] == short


def _required_params(intf: dict) -> list[tuple[str, str]]:
    """目标接口的必需入参（位置, 名称）：路径占位符 + required 的 body 字段。

    只反推「必需」参数，避免为可选字段编造依赖；路径占位符一律视为必需。
    """
    out: list[tuple[str, str]] = []
    for name in re.findall(r"\{([^}:]+)", _intf_path(intf)):
        out.append(("path", name))
    for f in (intf.get("request") or {}).get("body_fields") or []:
        if not isinstance(f, dict) or not f.get("required"):
            continue
        name = f.get("json_name") or f.get("name")
        if name:
            out.append(("body", str(name)))
    return out


def _producer_for(registry: dict, interfaces: list[dict], consumer: dict,
                  location: str, name: str) -> tuple[dict, str, str] | None:
    """为一个必需入参查找上游生产者：(生产者接口, 响应字段, 命中规则)。

    规则只有两条可达边：registry.param_flows 显式源码推断、同实体创建型上游响应 id；
    未命中返回 None（调用方记入 unresolved_required，不填默认值）。
    """
    consumer_id = consumer.get("id")
    for pf in registry.get("param_flows") or []:
        to, frm = pf.get("to") or {}, pf.get("from") or {}
        if to.get("api") != consumer_id:
            continue
        if _norm_key(to.get("param")) != _norm_key(name):
            continue
        producer, _how = resolve_interface(str(frm.get("api") or ""), interfaces)
        if not producer or producer.get("id") == consumer_id:
            continue
        field = str(frm.get("field") or "")
        if field:
            return producer, field, "param_flows"
    if location not in ("path", "body"):
        return None
    entity = business_entity(_intf_path(consumer))
    consumer_path = _intf_path(consumer)
    if not entity or entity == "resource":
        return None
    # body 侧只反推 id 类字段：非 id 字段（nonce/amount…）无法由「创建响应 id」供给，
    # 必须落到 unresolved_required 交人工，不得用 id 顶替。
    id_like = _norm_key(name) == "id" or _norm_key(name).endswith("id")
    if location == "body" and not id_like:
        return None
    best: dict | None = None
    for intf in interfaces:
        if intf.get("id") == consumer_id:
            continue
        method = str(intf.get("method", "")).upper()
        if method not in ("POST", "PUT"):
            continue
        producer_path = _intf_path(intf)
        # 同实体：业务实体名一致；或生产路径是该目标路径的资源前缀
        # （如 /api/orders 之于 /api/orders/{id}/refund，避免动作动词未收录时漏判）
        if business_entity(producer_path) != entity and not _path_is_prefix(producer_path,
                                                                         consumer_path):
            continue
        # 子资源写接口（/orders/{id}/items）不是该实体的创建者
        if method == "POST" and re.search(r"\{[^}]+\}", producer_path):
            continue
        if not _has_id_response(intf):
            continue
        if best is None or (method == "POST" and str(best.get("method", "")).upper() != "POST"):
            best = intf
    if best is None:
        return None
    return best, "id", "same_entity_create"


def build_reverse_chain(registry: dict, target_ref: str, *,
                        max_depth: int = 4, max_steps: int = 8) -> dict | None:
    """M1：以目标接口为根反推依赖链，返回候选链 dict（draft，不发布）。

    与 build_candidates 的「按实体正向分组」互补：入口是「我要测这个接口」，
    沿 registry.param_flows + 同实体创建型上游递归解析必需入参来源，按拓扑序排列。
    无法解析的必需参数不跳步、不填默认值，记入 unresolved_required 由调用方显式标注。
    """
    interfaces = list(registry.get("interfaces") or [])
    target, _how = resolve_interface(target_ref, interfaces)
    if not target:
        return None
    ordered: list[dict] = []
    ordered_ids: set[str] = set()
    edges: list[dict] = []
    unresolved: list[dict] = []
    visiting: set[str] = set()

    def visit(intf: dict, depth: int) -> None:
        api_id = str(intf.get("id") or "")
        if not api_id or api_id in visiting or depth > max_depth:
            return
        if len(ordered) >= max_steps and api_id not in ordered_ids:
            return
        visiting.add(api_id)
        for location, name in _required_params(intf):
            producer = _producer_for(registry, interfaces, intf, location, name)
            if not producer:
                unresolved.append({
                    "api_id": api_id, "location": location, "param": name,
                    "reason": "无上游生产者（param_flows / 同实体创建均未命中）",
                })
                continue
            producer_intf, field, rule = producer
            edges.append({
                "api_id": api_id, "location": location, "param": name,
                "from_api": producer_intf.get("id"), "from_field": field, "rule": rule,
            })
            visit(producer_intf, depth + 1)
        visiting.discard(api_id)
        if api_id not in ordered_ids:
            ordered_ids.add(api_id)
            ordered.append(intf)

    visit(target, 0)
    # 单步链没有流程价值：交回既有策略，避免产出「1 接口场景」
    if len(ordered) < 2:
        return None
    api_ids = [str(i.get("id")) for i in ordered]
    digest = hashlib.sha256("|".join(api_ids).encode("utf-8")).hexdigest()[:8]
    entity = _safe_entity(business_entity(_intf_path(target)))
    return {
        "id": f"candidate_reverse_{entity}_{digest}",
        "name": f"目标 {target.get('id')} 反向依赖链",
        "target_api": target.get("id"),
        "order_source": "reverse_target",
        "status": "draft",
        "score": round(0.4 + min(len(ordered), 5) / 5.0 * 0.4, 4),
        "evidence": [f"reverse_target:{target.get('id')}"] + [
            f"edge:{e['from_api']}->{e['api_id']}:{e['param']}({e['rule']})"
            for e in edges],
        "steps": [{"api": api_id} for api_id in api_ids],
        "dependencies": edges,
        "unresolved_required": unresolved,
    }


def write_candidates(candidates: list[dict], out_dir: Path) -> list[Path]:
    written: list[Path] = []
    if not candidates:
        return written
    out_dir.mkdir(parents=True, exist_ok=True)
    for cand in candidates:
        fp = out_dir / f"{cand['id']}.yaml"
        fp.write_text(
            yaml.safe_dump(cand, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        written.append(fp)
    return written
