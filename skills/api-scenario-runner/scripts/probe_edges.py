#!/usr/bin/env python3
"""probe_edges — L5 依赖边的执行验证（probe → promote / prune）。

对 odg.json 中低置信度的推断边（param_inferred / param_match / db_write /
fk_reference），按"生产者调用 → 提取资源 id → 注入消费者"的最小链路真实执行一次，
把结果写回三态：verified / rejected / unverified。

用法:
  python probe_edges.py \
      --odg <odg.json> --registry <api_registry.json> \
      --base-url http://127.0.0.1:8080 --output <dir> \
      [--max-edges 20] [--types param_inferred,param_match] \
      [--seed seed.json] [--auth-token <token>] [--cleanup-sql "DELETE ... WHERE id=${__probe_id}"] \
      [--dry-run]

判定规则（与 patterns/dependency-verification.md §2 对齐）:
  2xx          → state=supported  （confidence 保持静态先验，不被执行结果改写）
  400/404/409  → state=rejected
  401/403      → state=unverified（先修鉴权再重探）
  5xx          → state=flaky（自动重试 1 次）
  其他/构造失败 → state=unverified（附 reason）

每条被探测边同时写入 verifier=probe、authority=probe:<status>、state_reason，
并保留 previous_state，用于追溯"谁把这条边升级/降级"。

输出:
  <output>/probe_report.json   每次探测的明细与统计
  <output>/odg_probed.json     在输入 ODG 上标注 verification 三态后的副本
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import logging
import re
import sys
from pathlib import Path
from typing import Any

import requests  # noqa: F401  (engine.step_executor 依赖)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from engine.variable_pool import VariablesPool
from engine.auth_handler import AuthHandler
from engine.db_helper import DbHelper
from engine.step_executor import execute_step

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("probe")

_ID_RE = re.compile(r"^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(\S+?)@")
_IDENTITY_RE = re.compile(r"(?:^id$|id$)", re.IGNORECASE)
_SKIP_TYPES = {"auth_required", "auth_flow"}


def _load_json(path: str) -> dict:
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def _parse_api_id(api_id: str) -> tuple[str, str]:
    m = _ID_RE.match(api_id or "")
    if not m:
        return "", ""
    return m.group(1), m.group(2)


def _interface_map(registry: dict) -> dict[str, dict]:
    return {i.get("id", ""): i for i in registry.get("interfaces", [])}


def _dummy(name: str, typ: str) -> Any:
    typ = (typ or "").lower()
    if "int" in typ or "long" in typ:
        return 1
    if "bool" in typ:
        return True
    if "double" in typ or "float" in typ or "number" in typ:
        return 1.0
    if "date" in typ or "time" in typ:
        return "2026-01-01 00:00:00"
    if "id" in name.lower():
        return "1"
    return "probe"


def _fill_fields(fields: list, seed: dict) -> dict:
    out: dict = {}
    for f in fields or []:
        if not isinstance(f, dict) or not f.get("name"):
            continue
        name = f["name"]
        out[name] = seed.get(name, _dummy(name, f.get("type", "")))
    return out


def build_request(intf: dict, seed: dict) -> tuple[str, dict, str]:
    """按 registry 的 request 定义构造最小合法请求，返回 (path, request, 失败原因)。"""
    method = intf.get("method", "GET")
    path = intf.get("path", "") or intf.get("full_path", "")
    request = intf.get("request", {}) or {}

    for p in request.get("path_params", []) or []:
        pname = p.get("name", "") if isinstance(p, dict) else str(p)
        if pname:
            path = path.replace("{" + pname + "}", str(seed.get(pname, "1")))

    query = _fill_fields(request.get("query_params", []), seed)
    headers = {"Content-Type": "application/json"} if method in ("POST", "PUT", "PATCH") else {}

    body = None
    if method in ("POST", "PUT", "PATCH"):
        body_fields = [f for f in (request.get("body_fields") or []) if not f.get("ignored")]
        if body_fields:
            body = _fill_fields(body_fields, seed)
        elif request.get("body_type"):
            return path, {}, f"body_schema_unresolved:{request.get('body_type')}"

    return path, {"query": query, "headers": headers, "body": body}, ""


def _extract_candidates(intf: dict, identity_param: str = "") -> list[dict]:
    """从响应中尝试提取资源 id：Location 头优先，其次常见 JSONPath。

    identity_param 是消费者侧待填充的参数名（如 configId），其同名响应字段
    通常就是最可靠的提取目标，因此排在最前。
    """
    entity = ""
    segs = [s for s in (intf.get("path", "") or "").split("/") if s and "{" not in s]
    if segs:
        entity = segs[0]
    singular = entity[:-1] if entity.endswith("s") and len(entity) > 2 else entity

    defs = [
        {"name": "__probe_id", "source": "header", "header": "Location",
         "regex": r"([0-9a-zA-Z-]+)/?\s*$", "required": False},
    ]
    jsonpaths = []
    if identity_param:
        jsonpaths += [f"$.data.{identity_param}", f"$.{identity_param}"]
    jsonpaths += ["$.data.id", "$.id", "$.result.id",
                  f"$.data.{singular}Id", f"$.{singular}Id", f"$.data.{entity}Id"]
    for idx, jp in enumerate(dict.fromkeys(jsonpaths)):
        defs.append({"name": f"__probe_body_{idx}", "jsonpath": jp, "required": False})
    return defs


def _producer_step(api_id: str, method: str, path: str, request: dict,
                   identity_param: str = "") -> dict:
    return {
        "name": f"probe_producer_{method}_{path}",
        "_api_id": api_id,
        "method": method,
        "path": path,
        "request": request,
        "extract": _extract_candidates({"path": path}, identity_param),
        "evidence_kind": "inference",
    }


def _identity_param(intf: dict) -> tuple[str, str]:
    """返回 (来源, 参数名)，来源取值 path/query。"""
    request = intf.get("request", {}) or {}
    for key in ("path_params", "query_params"):
        for p in request.get(key, []) or []:
            pname = p.get("name", "") if isinstance(p, dict) else str(p)
            if pname and _IDENTITY_RE.search(pname):
                return ("path" if key == "path_params" else "query"), pname
    return "", ""


def _classify(status: int) -> str:
    if 200 <= status < 300:
        return "verified"
    if status in (400, 404, 409, 422):
        return "rejected"
    if status in (401, 403):
        return "unverified"
    if status >= 500:
        return "flaky_probe"
    return "unverified"


def probe_edge(edge: dict, registry_map: dict, base_url: str, seed: dict,
               auth_token: str, cleanup_sql: list[str]) -> dict:
    frm, to = edge.get("from", ""), edge.get("to", "")
    result = {"from": frm, "to": to, "type": edge.get("type", ""), "status": "unverified"}

    producer = registry_map.get(frm, {})
    consumer = registry_map.get(to, {})
    if not producer or not consumer:
        result["reason"] = "interface_not_found_in_registry"
        return result

    p_method, p_path = _parse_api_id(frm)
    c_method, c_path = _parse_api_id(to)
    if not (p_method and c_method):
        result["reason"] = "api_id_unparsable"
        return result

    p_path, p_req, reason = build_request(producer, seed)
    if reason:
        result["reason"] = reason
        return result

    where, pname = _identity_param(consumer)
    if not where:
        result["reason"] = "consumer_has_no_identity_param"
        return result

    vars_pool = VariablesPool()
    auth = AuthHandler(vars_pool, base_url=base_url)
    db = DbHelper(None)
    if auth_token:
        p_req.setdefault("headers", {})["Authorization"] = (
            auth_token if auth_token.startswith("Bearer ") else "Bearer " + auth_token)

    p_step = _producer_step(frm, p_method, p_path, p_req, pname)
    p_report = execute_step(p_step, base_url, vars_pool, auth, db, evidence_kind="inference")
    p_status = (p_report.get("http_response") or {}).get("status_code", 0)
    result["producer_status"] = p_status

    extracted = None
    for er in p_report.get("extract_results", []):
        if er.get("extracted"):
            extracted = vars_pool.get(er.get("name"))
            if extracted is not None:
                result["extracted_from"] = er.get("name")
                break
    if not (200 <= p_status < 300):
        result["status"] = _classify(p_status)
        result["reason"] = f"producer_http_{p_status}"
        return result
    if extracted is None:
        result["reason"] = "cannot_extract_resource_id"
        return result

    # 直接把提取到的 id 作为消费者参数种子，避免先被 seed 默认值 "1" 填充后无法覆盖
    c_path, c_req, reason = build_request(consumer, {**seed, pname: extracted})
    if reason:
        result["reason"] = reason
        return result
    c_step = {
        "name": f"probe_consumer_{c_method}_{c_path}",
        "_api_id": to,
        "method": c_method,
        "path": c_path,
        "request": c_req,
        "evidence_kind": "inference",
    }
    vars_pool.set("__probe_id", extracted, source=frm)
    c_report = execute_step(c_step, base_url, vars_pool, auth, db, evidence_kind="inference")
    c_status = (c_report.get("http_response") or {}).get("status_code", 0)
    result["consumer_status"] = c_status
    result["injected"] = f"{where}:{pname}"
    result["value_preview"] = str(extracted)[:40]
    result["status"] = _classify(c_status)

    if result["status"] == "flaky_probe":  # 5xx 重试 1 次
        retry = execute_step(dict(c_step, name=c_step["name"] + "_retry"), base_url,
                             vars_pool, auth, db, evidence_kind="inference")
        retry_status = (retry.get("http_response") or {}).get("status_code", 0)
        result["retry_status"] = retry_status
        result["status"] = _classify(retry_status) if 200 <= retry_status < 500 else "flaky_probe"

    for sql in cleanup_sql:
        res = db.execute_cleanup(sql.replace("${__probe_id}", str(extracted)), vars_pool)
        result.setdefault("cleanup", []).append(res)

    db.close()
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description="L5 依赖边执行验证（probe）")
    ap.add_argument("--odg", required=True)
    ap.add_argument("--registry", required=True)
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--types", default="param_inferred,param_match,db_write,fk_reference")
    ap.add_argument("--max-edges", type=int, default=20)
    ap.add_argument("--seed", default=None, help="JSON 文件：参数名 → 种子值（已存在的资源 id 等）")
    ap.add_argument("--auth-token", default=None)
    ap.add_argument("--cleanup-sql", action="append", default=[],
                    help="探测后执行的清理 SQL（可重复；支持 ${__probe_id}）")
    ap.add_argument("--dry-run", action="store_true", help="只列出待探测边，不发请求")
    args = ap.parse_args()

    odg = _load_json(args.odg)
    registry_map = _interface_map(_load_json(args.registry))
    seed = _load_json(args.seed) if args.seed else {}
    types = {t.strip() for t in args.types.split(",") if t.strip()}

    candidates = [e for e in odg.get("edges", [])
                  if e.get("type") in types and e.get("type") not in _SKIP_TYPES]
    candidates = candidates[: max(0, args.max_edges)]

    log.info("待探测边: %d 条（types=%s）", len(candidates), sorted(types))
    if args.dry_run:
        for e in candidates:
            print(f"  {e.get('type')}: {e.get('from')} → {e.get('to')}")
        return 0

    results = []
    for e in candidates:
        log.info("probe %s → %s", e.get("from"), e.get("to"))
        try:
            results.append(probe_edge(e, registry_map, args.base_url, seed,
                                      args.auth_token, args.cleanup_sql))
        except Exception as exc:  # 单边异常不影响整体探测
            results.append({"from": e.get("from"), "to": e.get("to"),
                            "type": e.get("type"), "status": "unverified",
                            "reason": f"probe_exception:{type(exc).__name__}:{exc}"})

    summary: dict[str, int] = {}
    for r in results:
        summary[r["status"]] = summary.get(r["status"], 0) + 1

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    report = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "base_url": args.base_url,
        "probed_edges": len(results),
        "summary": summary,
        "edges": results,
    }
    (out_dir / "probe_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    probed = copy.deepcopy(odg)
    # 有 type 的报告按 (from, to, type) 精确匹配；旧报告无 type 才回退到 pair
    by_key = {(r["from"], r["to"], r["type"]): r for r in results if r.get("type")}
    by_pair = {(r["from"], r["to"]): r for r in results if not r.get("type")}
    _STATE_MAP = {"verified": "supported", "rejected": "rejected",
                  "flaky_probe": "flaky", "unverified": "unverified"}
    for e in probed.get("edges", []):
        r = by_key.get((e.get("from"), e.get("to"), e.get("type", ""))) \
            or by_pair.get((e.get("from"), e.get("to")))
        if not r:
            continue
        status = r["status"]
        if status == "unverified":
            # 证据不足 ≠ 反证：保留既有 verdict，只记录本次尝试
            e["probe_attempt"] = {
                "status": status,
                "reason": r.get("reason", ""),
                "at": report["generated_at"],
            }
        else:
            e["previous_state"] = e.get("state", "unverified")
            e["state"] = _STATE_MAP.get(status, "unverified")
            e["state_reason"] = r.get("reason") or f"probe_{status}"
            e["verifier"] = "probe"
            e["authority"] = f"probe:{status}"
            e["state_changed_at"] = report["generated_at"]
        e["verification"] = {"status": status,
                             "probed_at": report["generated_at"],
                             "http_status": r.get("consumer_status", r.get("producer_status"))}
    (out_dir / "odg_probed.json").write_text(
        json.dumps(probed, ensure_ascii=False, indent=2), encoding="utf-8")

    log.info("probe 完成: %s", summary)
    log.info("输出: %s", out_dir / "probe_report.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
