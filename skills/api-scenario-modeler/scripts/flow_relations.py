#!/usr/bin/env python3
"""flow_relations — 流程参数关系资产（P1）。

来源优先级：人工确认(confirmed) > 源码推断(source) > 机器反馈/试运行(machine)。
约束：
- 只沉淀 step_response 关系，不写入 registry 静态 confidence；
- 已 ignored 的关系永不复活；
- confirmed 关系不被草稿覆盖。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

VALID_STATUS = {"draft", "confirmed", "ignored"}
VALID_SOURCE = {"param_flows", "path_param", "sample", "trial", "manual"}


def _rel_id(from_api: str, from_field: str, target_api: str, target_param: str) -> str:
    raw = "|".join([from_api or "", from_field or "", target_api or "", target_param or ""])
    return "rel_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def load_relations(path: str | None) -> dict:
    empty = {"version": 1, "relations": [], "by_id": {}}
    if not path or not Path(path).is_file():
        return empty
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return empty
    relations = [r for r in raw.get("relations") or [] if isinstance(r, dict)]
    for r in relations:
        r.setdefault("id", _rel_id(r.get("from_api", ""), r.get("from_field", ""),
                                   r.get("target_api", ""), r.get("target_param", "")))
        r["status"] = r.get("status") if r.get("status") in VALID_STATUS else "draft"
        r["source"] = r.get("source") if r.get("source") in VALID_SOURCE else "machine"
        r["hit_count"] = int(r.get("hit_count") or 0)
    return {"version": 1, "relations": relations,
            "by_id": {r["id"]: r for r in relations}}


def lookup(relations: dict, from_api: str, target_api: str, target_param: str) -> dict | None:
    found = []
    for r in relations.get("relations") or []:
        if r.get("status") == "ignored":
            continue
        if r.get("from_api") != from_api:
            continue
        if r.get("target_api") != target_api:
            continue
        if str(r.get("target_param")).replace("_", "").lower() \
                != str(target_param).replace("_", "").lower():
            continue
        found.append(r)
    if not found:
        return None
    found.sort(key=lambda r: (r.get("status") != "confirmed", -int(r.get("hit_count") or 0)))
    return found[0]


def touch(relations: dict, relation: dict) -> None:
    relation["hit_count"] = int(relation.get("hit_count") or 0) + 1
    relation["last_used_at"] = datetime.now(timezone.utc).isoformat()


def precipitate(relations: dict, from_api: str, from_field: str,
                target_api: str, target_param: str,
                source: str = "machine") -> dict | None:
    """沉淀 step_response 关系；ignored 永不复活，confirmed 保留状态。"""
    rid = _rel_id(from_api, from_field, target_api, target_param)
    existing = relations.get("by_id", {}).get(rid)
    if existing:
        if existing.get("status") == "ignored":
            return None
        if source == "manual" and existing.get("status") != "confirmed":
            existing["status"] = "confirmed"
            existing["source"] = "manual"
        return existing
    rel = {
        "id": rid,
        "from_api": from_api,
        "from_field": from_field,
        "target_api": target_api,
        "target_param": target_param,
        "status": "confirmed" if source == "manual" else "draft",
        "source": source if source in VALID_SOURCE else "trial",
        "hit_count": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    relations.setdefault("relations", []).append(rel)
    relations.setdefault("by_id", {})[rid] = rel
    return rel


def save_relations(path: Path, relations: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "relations": sorted(relations.get("relations") or [],
                            key=lambda r: (r.get("target_api", ""), r.get("target_param", ""))),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
