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
