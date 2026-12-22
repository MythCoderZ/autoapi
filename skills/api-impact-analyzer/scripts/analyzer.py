#!/usr/bin/env python3
"""api-impact-analyzer v5 — 从 api_registry.json 构建 ODG + 负向规则 + change_context。

用法:
    python analyzer.py --registry <api_registry.json> --output <out_dir>
            [--git-diff "main...feature/x"] [--repo-path <git_root>]

核心步骤:
    Step 1: ODG 基础构建（auth_flow + param_flows + DB FK）
    Step 2: 轻量级调用图（如有 git repo 则尝试）
    Step 3: N1~N8 负向规则匹配到每个接口
    Step 4: 增量变更分析（change_driven 模式）
    Step 5: 产出 odg.json / enriched_registry.json / change_context.json
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("impact")

# 环境依赖校验：bootstrap 位于 api-test-pipeline/（编排层），子项目单独运行也引用之。
try:
    _root = Path(__file__).resolve().parent.parent.parent  # API 根
    sys.path.insert(0, str(_root / "api-test-pipeline"))
    from bootstrap import ensure_deps
    if not ensure_deps():
        log.error("核心依赖缺失且自动安装失败，请手动安装：pip install PyYAML")
        sys.exit(3)
except ImportError:
    log.error("bootstrap 缺失，无法校验依赖；请确认 api-test-pipeline 包含 bootstrap.py")


def _load_json(fp: str) -> dict:
    with open(fp, encoding="utf-8") as f:
        return json.load(f)


# ── P1-1: 字段匹配规则（与 detector 共用 flow_rules，单一事实来源） ────
# 历史上 detector/analyzer 各有一份 n-gram + 同义词实现，导致 api_flows 与 ODG
# 判定不一致；现统一由 detector/scripts/flow_rules.py 提供。

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent
                       / "api-interface-detector" / "scripts"))
import flow_rules as _flow_rules  # noqa: E402

_char_ngrams = _flow_rules.char_ngrams
_jaccard = _flow_rules.jaccard
_normalize_field = _flow_rules.normalize_field
_load_field_synonyms = _flow_rules.load_field_synonyms
_get_synonym_group = _flow_rules.get_synonym_group
_fields_match = _flow_rules.fields_match
_collect_interface_params = _flow_rules.collect_interface_params


# --- P1-3 MoreST Resource 节点建模辅助函数 ---

_FK_RE = re.compile(
    r"FOREIGN\s+KEY\s*\([^)]+\)\s*REFERENCES\s+`?(\w+)`?\s*\([^)]+\)",
    re.IGNORECASE,
)
_CREATE_TABLE_NAME_RE = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?(\w+)`?", re.IGNORECASE)
_ALTER_TABLE_NAME_RE = re.compile(
    r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?`?(\w+)`?", re.IGNORECASE)


def _extract_fks_from_ddl(ddl: str) -> list[tuple[str, str]]:
    """从 CREATE TABLE / ALTER TABLE DDL 中解析 FK 关系，返回 [(child_table, parent_table), ...]。

    B8：按语句分段解析。旧实现用 `ddl[:fk.start()]` 找最近的 CREATE TABLE，
    一份 ddl 含多张表时，位于末尾的 `ALTER TABLE ... FOREIGN KEY` 会把 child
    错误归到最后一张 CREATE TABLE 上；分段后 CREATE 段取自身表名、ALTER 段取
    ALTER 的目标表名。
    """
    if not ddl:
        return []
    fks: list[tuple[str, str]] = []
    for stmt in ddl.split(";"):
        if not stmt.strip():
            continue
        header = _CREATE_TABLE_NAME_RE.search(stmt) or _ALTER_TABLE_NAME_RE.search(stmt)
        child = header.group(1) if header else ""
        if not child:
            continue
        for m in _FK_RE.finditer(stmt):
            parent = m.group(1)
            if parent and child != parent and (child, parent) not in fks:
                fks.append((child, parent))
    return fks


def _entity_from_path(path: str) -> str:
    """从 REST 路径推断 entity 名（实现见 flow_rules，保证与 detector 一致）。"""
    return _flow_rules.entity_from_path(path)


def _singularize(name: str) -> str:
    return _flow_rules.singularize(name)


def _plural_of(name: str) -> str:
    return _flow_rules.plural_of(name)


def _is_same_entity(a: str, b: str) -> bool:
    return _flow_rules.is_same_entity(a, b)


# ── Step 1: ODG 构建 ──────────────────────────────────────────────────

# ── 证据状态：claim(confidence) 与 verdict(state) 分离 ──
EDGE_STATES = ("unverified", "supported", "rejected", "flaky")

# ── 边置信度口径（统一命名，避免魔法数散落各处漂移） ──
CONF_AUTH_DEFAULT = 0.9        # auth_flow 可信时 auth_required 边的置信度
CONF_AUTH_SUSPICIOUS = 0.3     # login_endpoint 可疑时的降级置信度
CONF_FACT_THRESHOLD = 0.7      # >= 该阈值才算 fact 证据
CONF_AUTH_FLOW = 0.95          # register → login 链
CONF_INFERENCE_DEFAULT = 0.7   # 参数流 / DB 共现等推断边
CONF_RESOURCE_SAME_TABLE = 0.75  # 同表写→读共享边

# 破环时单轮最多删除的 param_match 边数：批量删但限幅，避免一次切掉过多依赖
_MAX_PARAM_EDGE_REMOVAL_PER_ROUND = 100
# L5：方法在原文件中的跨度终点哨兵（最后一个方法没有下一个起点时使用）
_MAX_METHOD_SPAN_END = 10 ** 9

# 调用图落盘的截断上限（防止超大仓库把 change_context 撑爆）
MAX_CALL_GRAPH_NODES = 2000
MAX_CALL_GRAPH_EDGES = 2000
MAX_IMPACT_PATHS = 200

_EDGE_EXPECTATIONS = {
    "auth_flow": "登录成功后应能访问需要鉴权的接口；失败返回 401/403",
    "auth_required": "先登录再携带凭证访问目标接口应 2xx；缺失凭证应 401/403",
    "param_match": "先调用前序接口、再用其响应字段调用后继接口应 2xx，且无参数缺失/类型错误",
    "db_write": "先写后读应能读到前序接口写入的数据",
    "fk_reference": "先创建被引用实体、再引用其主键应 2xx，且无外键约束错误",
    "prep": "准备步骤应先于主流程执行成功",
    "cleanup": "清理步骤应在主流程之后执行成功",
    "producer_consumer": "前序接口产出的资源应被后继接口消费（请求参数/body 可复现）",
}


def _expected_observation(edge: dict) -> str:
    """该边成立时应观察到的外部现象；用于判断探针结果是支持还是推翻。"""
    etype = edge.get("type", "")
    return _EDGE_EXPECTATIONS.get(
        etype,
        f"先调用 {edge.get('from', '?')} 再调用 {edge.get('to', '?')} 应 2xx 且无参数缺失",
    )


def decorate_edges(edges: list[dict]) -> list[dict]:
    """为每条边补齐状态字段。

    - confidence: 静态先验（规则算出，不随执行变化）
    - state: unverified / supported / rejected / flaky（外部检查的 verdict）
    - verifier: 产生 verdict 的检查（probe / execution / human）；静态规则为 None
    - authority: 谁有权把该边升级/降级（policy / human）
    - expected_observation: 可证伪声明
    """
    for e in edges:
        e.setdefault("state", "unverified")
        e.setdefault("verifier", None)
        e.setdefault("authority", "static-rule")
        e.setdefault("expected_observation", _expected_observation(e))
    return edges


def build_odg(registry: dict) -> dict:
    """Operation-Dependency Graph: 接口间显式依赖边 + 拓扑排序。"""
    interfaces = registry.get("interfaces", [])
    intf_by_id = {i["id"]: i for i in interfaces}
    edges: list[dict] = []
    in_degree: dict[str, int] = {i["id"]: 0 for i in interfaces}
    adj: dict[str, list[str]] = {i["id"]: [] for i in interfaces}

    # edges / adj / in_degree 为共享可变状态，由各段辅助函数按原有顺序原地追加
    _build_auth_edges(registry, interfaces, edges, adj, in_degree)
    _build_param_flow_edges(registry, edges, adj, in_degree)
    _build_ngram_param_edges(interfaces, edges, adj, in_degree)
    _build_group_inference_edges(interfaces, intf_by_id, edges, adj, in_degree)
    _build_db_cooccurrence_edges(interfaces, edges, adj, in_degree)
    _build_fk_reference_edges(registry, interfaces, edges, adj, in_degree)

    # ── P1-3 MoreST Resource 节点建模 ──
    resource_nodes, node_resource_meta = _build_resource_model(
        registry, interfaces, intf_by_id, edges, adj, in_degree)

    has_cycle, topo = _finalize_odg_graph(edges, adj, in_degree)
    nodes = _build_odg_nodes(interfaces, node_resource_meta)
    return _assemble_odg_result(nodes, edges, topo, has_cycle, resource_nodes)


def _resolve_ep(raw_id: str, adj: dict[str, list[str]]) -> str:
    """login_endpoint/register_endpoint 可能是旧 id 格式（不带 @controller:line 后缀），做模糊匹配。"""
    if not raw_id:
        return ""
    if raw_id in adj:
        return raw_id
    # 尝试 method+path 前缀匹配
    prefix = raw_id.split("@")[0]   # POST /admin/
    for iid in adj:
        if iid.startswith(prefix + "@") or iid == prefix:
            return iid
    return ""


def _build_auth_edges(registry: dict, interfaces: list[dict], edges: list[dict],
                      adj: dict[str, list[str]], in_degree: dict[str, int]) -> None:
    """auth_flow / auth_required 边（含 login_endpoint 质量门禁与置信度降级）。"""
    auth_flow = registry.get("auth_flow", {})
    login_ep = _resolve_ep(auth_flow.get("login_endpoint", ""), adj)
    register_ep = _resolve_ep(auth_flow.get("register_endpoint", ""), adj)

    # ── P0 质量门禁：校验 auth_flow 的 login_endpoint 是否可信 ──
    _auth_quality_warning = None
    _auth_confidence = CONF_AUTH_DEFAULT
    if login_ep:
        _login_path_lower = login_ep.lower()
        _suspicious_kw = ("checkloginname", "unique", "exist", "select", "find",
                          "query", "test", "hello", "demo", "count", "get", "list",
                          "all", "info", "status", "config", "settings", "captcha",
                          "code", "authinfo", "checklogin")
        if any(kw in _login_path_lower for kw in _suspicious_kw):
            _auth_quality_warning = f"login_endpoint 可疑（含业务关键词）: {login_ep}"
            _auth_confidence = CONF_AUTH_SUSPICIOUS  # 大幅降级，避免污染下游

    for i in interfaces:
        if i["auth_required"] and login_ep:
            if i["id"] != login_ep and i["id"] != register_ep:
                edges.append({
                    "from": login_ep, "to": i["id"],
                    "type": "auth_required",
                    "confidence": _auth_confidence,
                    "evidence_kind": "fact" if _auth_confidence >= CONF_FACT_THRESHOLD else "inference",
                    "source": "auth_flow",  # 新增：标识边来自 auth_flow 推断
                })
                adj[login_ep].append(i["id"])
                in_degree[i["id"]] += 1

    if register_ep and login_ep:
        edges.append({
            "from": register_ep, "to": login_ep,
            "type": "auth_flow", "confidence": CONF_AUTH_FLOW, "evidence_kind": "fact",
            "source": "auth_flow",
        })
        adj[register_ep].append(login_ep)
        in_degree[login_ep] += 1

    if _auth_quality_warning:
        log.warning("  ⚠ ODG auth_flow 质量: %s — auth_required 边已降级为 confidence=%.1f",
                    _auth_quality_warning, _auth_confidence)


def _build_param_flow_edges(registry: dict, edges: list[dict],
                            adj: dict[str, list[str]], in_degree: dict[str, int]) -> None:
    """registry.param_flows → param_match 边。"""
    for pf in registry.get("param_flows", []):
        frm_raw = pf.get("from", {}).get("api", "")
        to_raw = pf.get("to", {}).get("api", "")
        frm = _resolve_ep(frm_raw, adj)
        to = _resolve_ep(to_raw, adj)
        if frm and to and frm != to and frm in adj and to in adj:
            edges.append({"from": frm, "to": to, "type": "param_match", "param": pf.get("to", {}).get("param", ""), "confidence": CONF_INFERENCE_DEFAULT, "evidence_kind": "inference", "source": "param_flows"})
            adj[frm].append(to)
            in_degree[to] += 1


def _build_ngram_param_edges(interfaces: list[dict], edges: list[dict],
                             adj: dict[str, list[str]], in_degree: dict[str, int]) -> None:
    """P1-1: n-gram + 同义词表近似匹配补边（限定同 domain / 同 controller）。"""
    # 边界约束: 只在同一个 domain 或同一个 controller 内补 param_match 边，
    # 避免 "订单修改" 和 "商品查询" 因都有 id/name 字段而误连。
    existing_pairs: set[tuple[str, str]] = {(e["from"], e["to"]) for e in edges if e["type"] == "param_match"}

    def _domain_of(intf: dict) -> str:
        fp = intf.get("full_path", intf.get("path", ""))
        parts = [p for p in fp.split("/") if p]
        return parts[0] if parts else ""

    def _type_map(intf: dict) -> dict[str, str]:
        out: dict[str, str] = {}
        req = intf.get("request", {}) or {}
        for key in ("path_params", "query_params", "body_fields"):
            for p in req.get(key, []) or []:
                if isinstance(p, dict) and p.get("name"):
                    out[_normalize_field(p["name"])] = p.get("type", "")
        for f in (intf.get("response", {}) or {}).get("body_fields", []) or []:
            if isinstance(f, dict) and f.get("name"):
                out.setdefault(_normalize_field(f["name"]), f.get("type", ""))
        return out

    writer_intfs = [i for i in interfaces if i["method"] in ("POST", "PUT", "DELETE")]
    reader_intfs = [i for i in interfaces if _collect_interface_params(i)]
    ngram_added = 0
    for w in writer_intfs:
        w_params = _collect_interface_params(w)
        if not w_params:
            continue
        w_domain = _domain_of(w)
        w_ctrl = w.get("controller", "")
        w_types = _type_map(w)
        for r in reader_intfs:
            if w["id"] == r["id"]:
                continue
            if (w["id"], r["id"]) in existing_pairs:
                continue
            # ── Domain/Controller 边界约束 ──
            r_domain = _domain_of(r)
            r_ctrl = r.get("controller", "")
            if w_ctrl != r_ctrl and w_domain != r_domain:
                continue  # 不同 controller + 不同 domain → 跳过，避免跨域误连
            r_params = _collect_interface_params(r)
            if not r_params:
                continue
            r_entity = _entity_from_path(r.get("full_path", ""))
            r_types = _type_map(r)
            for wp in w_params:
                for rp in r_params:
                    # 资源标识白名单：pid/parentId 等父节点引用不能作为依赖依据
                    if _normalize_field(rp).endswith("id") \
                            and not _flow_rules.is_resource_identity(rp, r_entity):
                        continue
                    if not _flow_rules.types_compatible(
                            w_types.get(_normalize_field(wp), ""),
                            r_types.get(_normalize_field(rp), "")):
                        continue
                    matched, conf, ev = _fields_match(wp, rp)
                    if matched and conf >= CONF_FACT_THRESHOLD:
                        edges.append({
                            "from": w["id"], "to": r["id"],
                            "type": "param_match", "param": rp,
                            "confidence": conf,
                            "evidence_kind": "fact" if ev.startswith("synonym") else "inference",
                            "source": "rule_engine",
                            "match_method": ev,
                        })
                        adj[w["id"]].append(r["id"])
                        in_degree[r["id"]] += 1
                        existing_pairs.add((w["id"], r["id"]))
                        ngram_added += 1
                        break
                else:
                    continue
                break
    if ngram_added:
        log.info("  P1-1 n-gram + 同义词表补边 (domain 内): +%d 条 param_match", ngram_added)


def _build_group_inference_edges(interfaces: list[dict], intf_by_id: dict[str, dict],
                                 edges: list[dict], adj: dict[str, list[str]],
                                 in_degree: dict[str, int]) -> None:
    """P2-1: 同表/同 entity 的 producer→consumer 语义推断，兜底补 param_inferred 边。"""
    # 优先级低于 param_match/db_write，仅在前两步都没发现时兜底
    p21_added = 0
    param_match_pairs = {(e["from"], e["to"]) for e in edges if e["type"] in ("param_match", "param_inferred")}
    db_write_pairs = {(e["from"], e["to"]) for e in edges if e["type"] == "db_write"}

    _semantic_writers = {"POST", "PUT"}
    _semantic_readers = {"GET", "DELETE"}

    _tbl_groups: dict[str, list[str]] = {}
    _ent_groups: dict[str, list[str]] = {}
    for i in interfaces:
        for t in i.get("db", {}).get("tables_touched", []):
            tbl = t.get("table", "") if isinstance(t, dict) else str(t)
            if tbl:
                _tbl_groups.setdefault(tbl, []).append(i["id"])
        ent = _entity_from_path(i.get("path", ""))
        if ent:
            _ent_groups.setdefault(ent, []).append(i["id"])

    for group_map in (_tbl_groups, _ent_groups):
        for group_name, iids in group_map.items():
            if len(iids) < 2:
                continue
            for a in iids:
                a_intf = intf_by_id.get(a)
                if not a_intf:
                    continue
                for b in iids:
                    if a == b:
                        continue
                    if (a, b) in param_match_pairs or (a, b) in db_write_pairs:
                        continue
                    b_intf = intf_by_id.get(b)
                    if not b_intf:
                        continue
                    a_method = a_intf["method"]
                    b_method = b_intf["method"]
                    if a_method in _semantic_writers and b_method in _semantic_readers:
                        edges.append({
                            "from": a, "to": b,
                            "type": "param_inferred",
                            "via": "same_table" if group_map is _tbl_groups else "same_entity",
                            "confidence": 0.60,
                            "source": "group_inference",
                            "evidence_kind": "inference",
                        })
                        adj[a].append(b)
                        in_degree[b] += 1
                        param_match_pairs.add((a, b))
                        p21_added += 1

    if p21_added:
        log.info("  P2-1 规则引擎兜底: +%d 条 param_inferred (同表/同 entity 语义推断)", p21_added)


def _build_db_cooccurrence_edges(interfaces: list[dict], edges: list[dict],
                                 adj: dict[str, list[str]], in_degree: dict[str, int]) -> None:
    """同表 INSERT→READ/UPDATE/DELETE 共现补 db_write 边。"""
    tables_touched: dict[str, list[str]] = {}
    for i in interfaces:
        for t in i.get("db", {}).get("tables_touched", []):
            tbl = t.get("table", "")
            if tbl:
                tables_touched.setdefault(tbl, []).append((i["id"], t.get("operation", "")))

    for tbl, ops in tables_touched.items():
        writers = [api_id for api_id, op in ops if op == "INSERT"]
        updaters = [api_id for api_id, op in ops if op == "UPDATE"]
        readers = [api_id for api_id, op in ops if op == "READ"]
        deleters = [api_id for api_id, op in ops if op == "DELETE"]
        for w in writers:
            for r in readers:
                if w != r:
                    edges.append({"from": w, "to": r, "type": "db_write", "table": tbl, "confidence": 0.8, "evidence_kind": "inference", "source": "db_cooccurrence"})
                    adj[w].append(r)
                    in_degree[r] += 1
            for u in updaters:
                if w != u:
                    edges.append({"from": w, "to": u, "type": "db_write", "table": tbl, "confidence": CONF_INFERENCE_DEFAULT, "evidence_kind": "inference", "source": "db_cooccurrence"})
                    adj[w].append(u)
                    in_degree[u] += 1
            for d in deleters:
                if w != d:
                    edges.append({"from": w, "to": d, "type": "db_write", "table": tbl, "confidence": CONF_INFERENCE_DEFAULT, "evidence_kind": "inference", "source": "db_cooccurrence"})
                    adj[w].append(d)
                    in_degree[d] += 1


def _build_fk_reference_edges(registry: dict, interfaces: list[dict], edges: list[dict],
                              adj: dict[str, list[str]], in_degree: dict[str, int]) -> None:
    """registry.cross_table_deps → fk_reference 边（子表写操作依赖父表接口）。"""
    for dep in registry.get("cross_table_deps", []):
        from_tbl = dep.get("from", "")
        to_tbl = dep.get("to", "")
        for i in interfaces:
            for t in i.get("db", {}).get("tables_touched", []):
                if t.get("table") == to_tbl and t.get("operation") in ("INSERT", "UPDATE", "DELETE"):
                    for j in interfaces:
                        if j["id"] == i["id"]:
                            continue
                        for tj in j.get("db", {}).get("tables_touched", []):
                            if tj.get("table") == from_tbl:
                                edges.append({"from": j["id"], "to": i["id"], "type": "fk_reference", "from_table": from_tbl, "to_table": to_tbl, "confidence": 0.85, "evidence_kind": "inference", "source": "fk_inference"})
                                adj[j["id"]].append(i["id"])
                                in_degree[i["id"]] += 1

    # ── P1-3 MoreST Resource 节点建模 ──


def _collect_table_fks(registry: dict) -> list[tuple[str, str]]:
    """收集 DDL 中的 FK 与 detector 产出的 cross_table_deps，合并为 (child, parent) 列表。"""
    table_fks: list[tuple[str, str]] = []

    for tbl in registry.get("tables", []):
        ddl = tbl.get("ddl", "") or ""
        fks = _extract_fks_from_ddl(ddl)
        table_fks.extend(fks)

    # 合并 detector 产出的 cross_table_deps（如存在）
    for dep in registry.get("cross_table_deps", []):
        ft = dep.get("from", "")
        tt = dep.get("to", "")
        if ft and tt and (tt, ft) not in {(c, p) for c, p in table_fks}:
            table_fks.append((tt, ft))

    return table_fks


def _init_table_resources(interfaces: list[dict], table_fks: list[tuple[str, str]],
                          resource_nodes: list[dict],
                          intf_to_resources: dict[str, list[str]]) -> None:
    """Step P1-3a/3b：构建 resource 节点（优先 DB 表；无 DB 数据时按路径 entity 推断）。"""
    # Step P1-3a: 构建显式 table resource（有 DB 数据）
    resource_op_map: dict[str, dict[str, str]] = {}
    for i in interfaces:
        rt = i.get("db", {}).get("tables_touched", []) or []
        for t in rt:
            tbl_name = t.get("table", "") if isinstance(t, dict) else str(t)
            op = t.get("operation", "") if isinstance(t, dict) else ""
            if not tbl_name:
                continue
            rid = f"tbl:{tbl_name}"
            if not any(r["id"] == rid for r in resource_nodes):
                resource_nodes.append({
                    "id": rid,
                    "table_name": tbl_name,
                    "entity_name": _singularize(tbl_name),
                    "evidence_kind": "ddl" if table_fks else "detector",
                    "kind": "database_table",
                })
            intf_to_resources.setdefault(i["id"], []).append(rid)
            if rid not in resource_op_map or op == "INSERT":
                resource_op_map[rid] = {
                    "producer": rid if op in ("INSERT", "UPDATE") else "",
                    "consumers": resource_op_map.get(rid, {}).get("consumers", []),
                }

    # Step P1-3b: 当无 DB 数据时，从路径 entity 推断 implicit resource
    if not resource_nodes:
        path_resources: dict[str, list[str]] = {}
        for i in interfaces:
            ent = _entity_from_path(i.get("path", ""))
            if not ent:
                continue
            rid = f"ent:{ent}"
            path_resources.setdefault(ent, []).append(i["id"])
            if not any(r["id"] == rid for r in resource_nodes):
                resource_nodes.append({
                    "id": rid,
                    "table_name": ent,
                    "entity_name": _singularize(ent),
                    "evidence_kind": "path_inference",
                    "kind": "implicit_entity",
                })
            intf_to_resources.setdefault(i["id"], []).append(rid)


def _build_same_table_edges(intf_by_id: dict[str, dict], intf_to_resources: dict[str, list[str]],
                            edges: list[dict], adj: dict[str, list[str]],
                            in_degree: dict[str, int]) -> tuple[dict[str, list[str]], int]:
    """Step P1-3c：同表 resource 共享边（resource_same_table）。"""
    tbl_to_intfs: dict[str, list[str]] = {}
    for iid, rids in intf_to_resources.items():
        for rid in rids:
            tbl_to_intfs.setdefault(rid, []).append(iid)
    same_table_added = 0
    # C4: 边去重集合在循环外预建并随新增同步，避免每对 (writer, reader) 都全量重建
    edge_pairs: set[tuple[str, str]] = {(e["from"], e["to"]) for e in edges}
    for rid, iids in tbl_to_intfs.items():
        writers = [iid for iid in iids if intf_by_id.get(iid, {}).get("method") in ("POST", "PUT", "DELETE")]
        readers = [iid for iid in iids if intf_by_id.get(iid, {}).get("method") == "GET"]
        for w in writers:
            for r in readers:
                if w != r and (w, r) not in edge_pairs:
                    edges.append({
                        "from": w, "to": r,
                        "type": "resource_same_table",
                        "resource_id": rid,
                        "confidence": CONF_RESOURCE_SAME_TABLE,
                        "source": "resource_inference",
                        "evidence_kind": "inference",
                    })
                    edge_pairs.add((w, r))
                    adj[w].append(r)
                    in_degree[r] += 1
                    same_table_added += 1

    return tbl_to_intfs, same_table_added


def _link_fk_resources(table_fks: list[tuple[str, str]],
                       resource_nodes: list[dict]) -> int:
    """Step P1-3d：FK 链（跨表依赖）的 resource 节点补齐。"""
    fk_edges_added = 0
    for child_table, parent_table in table_fks:
        parent_rid = f"tbl:{parent_table}"
        child_rid = f"tbl:{child_table}"
        if not any(r["id"] == parent_rid for r in resource_nodes):
            resource_nodes.append({
                "id": parent_rid, "table_name": parent_table,
                "entity_name": _singularize(parent_table),
                "evidence_kind": "fk_inference", "kind": "database_table",
            })
        if not any(r["id"] == child_rid for r in resource_nodes):
            resource_nodes.append({
                "id": child_rid, "table_name": child_table,
                "entity_name": _singularize(child_table),
                "evidence_kind": "fk_inference", "kind": "database_table",
            })

    return fk_edges_added


def _annotate_resource_nodes(resource_nodes: list[dict], tbl_to_intfs: dict[str, list[str]],
                             intf_to_resources: dict[str, list[str]],
                             intf_by_id: dict[str, dict]) -> None:
    """为 resource 节点补齐 operations / produced_by / consumed_by。"""
    if resource_nodes:
        for rn in resource_nodes:
            rn_id = rn["id"]
            rn_intfs = tbl_to_intfs.get(rn_id, [])
            if not rn_intfs:
                for iid, rids in intf_to_resources.items():
                    if rn_id in rids:
                        rn_intfs.append(iid)
            rn["operations"] = sorted(set(
                intf_by_id[iid]["method"] for iid in rn_intfs if iid in intf_by_id
            ))
            rn["produced_by"] = [iid for iid in rn_intfs if intf_by_id.get(iid, {}).get("method") in ("POST", "PUT")]
            rn["consumed_by"] = [iid for iid in rn_intfs if intf_by_id.get(iid, {}).get("method") in ("GET", "DELETE")]


def _build_node_resource_meta(interfaces: list[dict], intf_to_resources: dict[str, list[str]],
                              resource_nodes: list[dict]) -> dict[str, dict]:
    """为 operation 节点注入 resource_produces / resource_consumes 元数据（稍后写入 nodes）。"""
    node_resource_meta: dict[str, dict] = {}
    for i in interfaces:
        meta: dict[str, list[str]] = {"resource_produces": [], "resource_consumes": []}
        for rid in intf_to_resources.get(i["id"], []):
            rn = next((r for r in resource_nodes if r["id"] == rid), None)
            if not rn:
                continue
            method = i["method"]
            if method in ("POST", "PUT"):
                if rid not in meta["resource_produces"]:
                    meta["resource_produces"].append(rid)
            if method in ("GET", "DELETE") or rn.get("entity_name"):
                if rid not in meta["resource_consumes"]:
                    meta["resource_consumes"].append(rid)
        node_resource_meta[i["id"]] = meta

    return node_resource_meta


def _build_resource_model(registry: dict, interfaces: list[dict], intf_by_id: dict[str, dict],
                          edges: list[dict], adj: dict[str, list[str]],
                          in_degree: dict[str, int]) -> tuple[list[dict], dict[str, dict]]:
    """P1-3a~d：resource 节点 / same_table 边 / FK 链 / operation 侧 resource 元数据。"""
    resource_nodes: list[dict] = []
    table_fks = _collect_table_fks(registry)
    intf_to_resources: dict[str, list[str]] = {}
    _init_table_resources(interfaces, table_fks, resource_nodes, intf_to_resources)
    tbl_to_intfs, same_table_added = _build_same_table_edges(
        intf_by_id, intf_to_resources, edges, adj, in_degree)
    fk_edges_added = _link_fk_resources(table_fks, resource_nodes)
    _annotate_resource_nodes(resource_nodes, tbl_to_intfs, intf_to_resources, intf_by_id)
    node_resource_meta = _build_node_resource_meta(interfaces, intf_to_resources, resource_nodes)

    if resource_nodes:
        log.info("  P1-3 MoreST Resource: %d resource nodes, +%d same_table edges, %d FK chains",
                 len(resource_nodes), same_table_added, fk_edges_added)
    return resource_nodes, node_resource_meta


def _finalize_odg_graph(edges: list[dict], adj: dict[str, list[str]],
                        in_degree: dict[str, int]) -> tuple[bool, list[str]]:
    """破环 + has_cycle(Tarjan) + 拓扑序(Kahn)。"""
    _break_cycles(edges, adj, in_degree)
    # has_cycle 用 Tarjan 判断（比 Kahn 更可靠，Kahn 偶发因入度数组漏 key 误判）
    _adj_set_check: dict[str, set[str]] = {n: set(adj.get(n, [])) for n in adj}
    _tgts = {t for ts in _adj_set_check.values() for t in ts}
    for _t in _tgts:
        _adj_set_check.setdefault(_t, set())
    _sccs = _tarjan_scc(sorted(_adj_set_check.keys()), _adj_set_check)
    has_cycle = any(len(s) > 1 for s in _sccs)
    # 拓扑序仍用 Kahn（即使图有环也能给出部分顺序 + 环节点追加）
    _, topo = _topo_sort(adj, in_degree)
    return has_cycle, topo


def _build_odg_nodes(interfaces: list[dict], node_resource_meta: dict[str, dict]) -> list[dict]:
    """构造 ODG 的 operation 节点。"""
    nodes = []
    for i in interfaces:
        meta = node_resource_meta.get(i["id"], {})
        nodes.append({
            "id": i["id"],
            "controller": i["controller"],
            "method": i["method"],
            "path": i["path"],
            "full_path": i["full_path"],
            "auth_required": i["auth_required"],
            "async": i.get("async", False),
            "tables_touched": [t.get("table", "") for t in i.get("db", {}).get("tables_touched", [])],
            "resource_produces": meta.get("resource_produces", []),
            "resource_consumes": meta.get("resource_consumes", []),
        })

    return nodes


def _assemble_odg_result(nodes: list[dict], edges: list[dict], topo: list[str],
                         has_cycle: bool, resource_nodes: list[dict]) -> dict:
    """组装结果：边装饰 + 轻量调用图 + resource 节点。"""
    decorate_edges(edges)

    call_graph_edges = [
        {
            "from": e["from"], "to": e["to"], "type": e["type"],
            "confidence": e["confidence"],
            # P2-1: 保留证据来源，避免调用图边无法追溯到源码/SQL/路径推断
            "source": e.get("source", ""),
            "evidence": e.get("evidence", ""),
        }
        for e in edges
    ]

    result: dict[str, Any] = {
        "nodes": nodes,
        "edges": edges,
        "topological_order": topo,
        "has_cycle": has_cycle,
        "lightweight_call_graph": {"nodes": [n["id"] for n in nodes], "edges": call_graph_edges},
    }
    if resource_nodes:
        result["resource_nodes"] = resource_nodes
    return result


def _topo_sort(adj: dict[str, list[str]], in_degree: dict[str, int]) -> tuple[bool, list[str]]:
    queue = [n for n, d in in_degree.items() if d == 0]
    order = []
    remaining = dict(in_degree)
    while queue:
        queue.sort()
        node = queue.pop(0)
        order.append(node)
        for nb in adj.get(node, []):
            remaining[nb] -= 1
            if remaining[nb] == 0:
                queue.append(nb)
    if len(order) != len(adj):
        cycle_nodes = [n for n, d in remaining.items() if d > 0]
        return True, order + cycle_nodes
    return False, order


def _break_cycles(edges: list[dict],
                  adj: dict[str, list[str]],
                  in_degree: dict[str, int]) -> int:
    """Tarjan SCC 找环 + 批量删除最低置信度非 fact 边直到无环。"""
    removed = 0
    max_iter = 100
    log.info("  _break_cycles start: adj keys=%d, edges=%d, in_degree keys=%d",
             len(adj), len(edges), len(in_degree))

    def _adj_set() -> tuple[dict[str, set[str]], list[str]]:
        aset: dict[str, set[str]] = {n: set(adj.get(n, [])) for n in adj}
        all_targets = {t for ts in adj.values() for t in ts}
        for t in all_targets:
            aset.setdefault(t, set())
        return aset, sorted(aset.keys())

    def _weak_rank(e: dict) -> int:
        """边可信度排序：越小越弱先删。"""
        t = e.get("type", "")
        if t == "param_match":
            return 0
        if t == "param_inferred":
            return 1
        if t == "auth_flow":
            return 2
        if t == "auth_required":
            return 3
        if t == "db_write":
            return 4
        return 5

    for _ in range(max_iter):
        aset, nodes = _adj_set()
        if not nodes:
            break

        sccs = _tarjan_scc(nodes, aset)
        big_cycles = [s for s in sccs if len(s) > 1]
        self_loop_nodes = [n for n in nodes if n in aset.get(n, set())]
        if not big_cycles and not self_loop_nodes:
            break

        # 收集所有环相关的边对
        cycle_pairs: set[tuple[str, str]] = set()
        for scc in big_cycles:
            sset = set(scc)
            for n in scc:
                for nb in aset.get(n, set()):
                    if nb in sset:
                        cycle_pairs.add((n, nb))
        for n in self_loop_nodes:
            cycle_pairs.add((n, n))

        cycle_edges = [e for e in edges if (e["from"], e["to"]) in cycle_pairs]
        if not cycle_edges:
            break

        # 优先删最不可靠的边
        removable = [e for e in cycle_edges if e.get("evidence_kind") != "fact"]
        if not removable:
            log.warning("  环内全是 fact 边，跳过破环")
            break

        removable.sort(key=lambda e: (_weak_rank(e), e.get("confidence", 1.0)))

        # 批量删：优先把最弱类型的环边（param_match）全部删掉
        # 而不是每次只删一条——效率高得多
        weak_type = removable[0].get("type", "")
        batch = [e for e in removable if e.get("type", "") == weak_type]

        if weak_type == "param_match" and len(batch) > 1:
            # param_match 批量删，最多每次删 100 条，避免过度切割
            victims = batch[:_MAX_PARAM_EDGE_REMOVAL_PER_ROUND]
        else:
            victims = [removable[0]]

        for victim in victims:
            _remove_edge(victim, edges, adj, in_degree)
            removed += 1

    if removed > 0:
        log.info("  破环: 删除 %d 条最低置信度非 fact 边", removed)
    return removed


def _tarjan_scc(nodes: list[str], adj: dict[str, set[str]]) -> list[list[str]]:
    """Tarjan 强连通分量（迭代实现）。

    原递归版本在接口数达到数千时会触发 RecursionError；迭代版用显式栈保存
    (节点, 邻接迭代器) 帧，语义与递归版一致，并对邻居排序保证结果稳定。
    """
    index_counter = [0]
    stack: list[str] = []
    lowlink: dict[str, int] = {}
    index: dict[str, int] = {}
    on_stack: dict[str, bool] = {}
    result: list[list[str]] = []

    for root in nodes:
        if root in index:
            continue
        index[root] = lowlink[root] = index_counter[0]
        index_counter[0] += 1
        stack.append(root)
        on_stack[root] = True
        work: list[tuple[str, Any]] = [(root, iter(sorted(adj.get(root, set()))))]

        while work:
            v, it = work[-1]
            advanced = False
            for w in it:
                if w not in index:
                    # 发现新节点：入栈并压入子帧，等其处理完再回填 lowlink
                    index[w] = lowlink[w] = index_counter[0]
                    index_counter[0] += 1
                    stack.append(w)
                    on_stack[w] = True
                    work.append((w, iter(sorted(adj.get(w, set())))))
                    advanced = True
                    break
                if on_stack.get(w, False):
                    lowlink[v] = min(lowlink[v], index[w])
            if advanced:
                continue

            # v 的所有邻居已处理完，收尾当前 SCC
            work.pop()
            if lowlink[v] == index[v]:
                comp: list[str] = []
                while True:
                    w = stack.pop()
                    on_stack[w] = False
                    comp.append(w)
                    if w == v:
                        break
                result.append(comp)
            if work:
                parent = work[-1][0]
                lowlink[parent] = min(lowlink[parent], lowlink[v])
    return result


def _remove_edge(victim: dict,
                 edges: list[dict],
                 adj: dict[str, list[str]],
                 in_degree: dict[str, int]) -> None:
    edges.remove(victim)
    frm, to = victim["from"], victim["to"]
    if frm in adj and to in adj[frm]:
        adj[frm].remove(to)
    if to in in_degree and in_degree[to] > 0:
        in_degree[to] -= 1


# ── Step 2: N1~N8 负向规则匹配 ──────────────────────────────────────

NEGATIVE_RULE_LIB = {
    "N1": {"name": "参数校验", "rules": [
        {"code": "N1_001", "desc": "缺失必填 body 字段", "expected": 400},
        {"code": "N1_002", "desc": "path 参数非法值", "expected": 400},
        {"code": "N1_003", "desc": "query 参数缺失/非法", "expected": 400},
        {"code": "N1_004", "desc": "必填字段空串/空白串（@NotBlank/@NotEmpty）", "expected": 400},
    ]},
    "N2": {"name": "鉴权安全", "rules": [
        # P2-2: 显式 is_auth_rule 元数据（解耦字符串前缀耦合）。N2 类规则需「无合法
        # token」才能触发，生成时不得注入 auth_ref；子规则号变动（如新增 N2_004）
        # 不再影响 neg_modeler 的门控判定（其 _is_auth_rule 优先读此字段）。
        {"code": "N2_001", "desc": "未授权访问", "expected": 401,
         "is_auth_rule": True, "risk_level": "P0"},
        {"code": "N2_002", "desc": "过期/无效 token", "expected": 401,
         "is_auth_rule": True, "risk_level": "P0"},
        {"code": "N2_003", "desc": "空 token", "expected": 401,
         "is_auth_rule": True, "risk_level": "P0"},
    ]},
    "N3": {"name": "Body 格式", "rules": [
        {"code": "N3_001", "desc": "body 字段类型错误", "expected": 400},
        {"code": "N3_002", "desc": "body JSON 格式错误", "expected": 400},
        {"code": "N3_003", "desc": "Content-Type 错误", "expected": 415},
    ]},
    "N4": {"name": "唯一性约束", "rules": [
        {"code": "N4_001", "desc": "唯一字段冲突（重复创建）", "expected": 409},
    ]},
    "N5": {"name": "资源不存在", "rules": [
        {"code": "N5_001", "desc": "更新不存在记录", "expected": 404},
        {"code": "N5_002", "desc": "删除不存在记录", "expected": 404},
        {"code": "N5_003", "desc": "查询不存在记录", "expected": 404},
    ]},
    "N6": {"name": "权限隔离", "rules": [
        {"code": "N6_001", "desc": "跨用户数据访问（越权）", "expected": 403},
    ]},
    "N7": {"name": "边界条件", "rules": [
        {"code": "N7_001", "desc": "请求体过大", "expected": 413},
        {"code": "N7_002", "desc": "空 body", "expected": 400},
    ]},
    "N8": {"name": "HTTP 方法", "rules": [
        {"code": "N8_001", "desc": "HTTP 方法不支持", "expected": 405},
    ]},
}


MIN_ATTEMPTS_SUPPORT = 5
MIN_ATTEMPTS_REJECT = 3


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _transition(e: dict, state: str, reason: str, authority: str,
                verifier: str = "execution") -> None:
    """执行一次已授权的状态迁移；静态先验 confidence 保持不变。"""
    if e.get("state") == state:
        e["state_reason"] = reason
        return
    e["previous_state"] = e.get("state", "unverified")
    e["state"] = state
    e["state_reason"] = reason
    e["verifier"] = verifier
    e["authority"] = authority
    e["state_changed_at"] = _now_iso()


def _merge_feedback(odg: dict, feedback_path: str) -> dict:
    """把 runner feedback.json 合并为已授权的状态迁移（不再改静态 confidence）。

    规则（Wilson 下界 + 最小样本，避免小样本噪声）:
      - attempts >= 5 且 Wilson 下界 >= 0.6 → state=supported
      - attempts >= 3 且 (Wilson 下界 < 0.2 或 success_rate<0.5 的依赖失败) → rejected
      - 其余 → 保持 unverified（证据不充分）
    """
    fb = _load_json(feedback_path)
    fb_edges = fb.get("edges", [])
    if not fb_edges:
        return odg

    fb_map: dict[tuple[str, str, str], dict] = {}
    for fe in fb_edges:
        fb_map[(fe["from"], fe["to"], fe.get("type") or "")] = fe

    counts = {"supported": 0, "rejected": 0, "unverified": 0}
    for e in odg.get("edges", []):
        # 优先按 (from, to, type) 精确匹配；旧格式无 type 时回退到仅按 pair
        fe = fb_map.get((e["from"], e["to"], e.get("type", ""))) \
            or fb_map.get((e["from"], e["to"], ""))
        if not fe:
            continue
        sr = fe.get("success_rate", 0.5)
        attempts = fe.get("attempts", 0) or fe.get("appearances", 0) \
            or (fe.get("passed", 0) + fe.get("failed", 0))
        successes = fe.get("successes", fe.get("passed", 0))
        lb = fe.get("wilson_lower_bound")
        if lb is None:
            lb = _flow_rules.wilson_lower_bound(successes, attempts)
        lb = float(lb or 0.0)
        e["exec_success_rate"] = sr
        e["exec_appearances"] = attempts
        e["exec_wilson_lower_bound"] = round(lb, 3)

        if lb >= 0.6 and attempts >= MIN_ATTEMPTS_SUPPORT:
            _transition(e, "supported",
                        f"wilson_lb={lb:.2f}, success_rate={sr:.2f}, attempts={attempts}",
                        "policy:wilson_lb>=0.6&attempts>=5")
            e.setdefault("tags", []).append("exec_verified")
            counts["supported"] += 1
        elif attempts >= MIN_ATTEMPTS_REJECT and (lb < 0.2 or sr < 0.5):
            _transition(e, "rejected",
                        f"wilson_lb={lb:.2f}, success_rate={sr:.2f}, attempts={attempts}",
                        "policy:wilson_lb<0.2|success<0.5&attempts>=3")
            e.setdefault("tags", []).append("exec_failure")
            counts["rejected"] += 1
        elif lb >= 0.6:
            e["state_reason"] = f"insufficient_samples(attempts={attempts}<5)"
            e.setdefault("tags", []).append("exec_insufficient_samples")
            counts["unverified"] += 1
        else:
            e["state_reason"] = f"partial_execution(success_rate={sr:.2f}, wilson_lb={lb:.2f})"
            e.setdefault("tags", []).append("exec_partial")
            counts["unverified"] += 1

    log.info("    feedback merge: supported=%d, rejected=%d, unverified=%d",
             counts["supported"], counts["rejected"], counts["unverified"])
    return odg


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def build_receipt(odg: dict, registry_path: str, feedback_path: str | None,
                  out_dir: Path) -> dict:
    """生成可回放回执：固定输入 hash、规则版本、检查项与状态分布。"""
    counts: dict[str, int] = {}
    for e in odg.get("edges", []):
        s = e.get("state", "unverified")
        counts[s] = counts.get(s, 0) + 1
    total = sum(counts.values())
    inputs: dict[str, Any] = {
        "registry": {"path": registry_path, "sha256": _file_sha256(registry_path)},
    }
    if feedback_path and os.path.isfile(feedback_path):
        inputs["feedback"] = {"path": feedback_path, "sha256": _file_sha256(feedback_path)}
    probe_path = out_dir / "probe_report.json"
    rule_version = "sha256:" + _file_sha256(__file__)[:12]
    return {
        "artifact": "odg.json",
        "generated_at": _now_iso(),
        "generator": {"name": "api-impact-analyzer", "rule_version": rule_version},
        "inputs": inputs,
        "checks": {
            "static_rules": "ok",
            "feedback": "applied" if "feedback" in inputs else "absent",
            "probe_report": "present" if probe_path.is_file() else "absent",
        },
        "state_counts": counts,
        "unverified_ratio": round(counts.get("unverified", 0) / total, 4) if total else 0.0,
        "recoverable": bool(inputs["registry"].get("sha256") and rule_version),
    }


def match_negative_rules(registry: dict, odg: dict) -> dict:
    """按 N1~N8 规则库为每个接口匹配适用的负向规则。"""
    # 同路径已注册方法集合：N8_001 需据此挑选真正"不支持"的方法
    path_methods: dict[str, set[str]] = {}
    for i in registry["interfaces"]:
        path_methods.setdefault(i.get("full_path", ""), set()).add(i["method"])

    for i in registry["interfaces"]:
        existing = {nr["rule"] for nr in i.get("negative_scenarios", [])}
        matched = list(i.get("negative_scenarios", []))
        registered = path_methods.get(i.get("full_path", ""), set())

        has_body = bool(i["request"].get("body_type"))
        has_path_params = bool(i["request"].get("path_params"))
        has_query_params = bool(i["request"].get("query_params"))
        auth = i["auth_required"]
        method = i["method"]

        if has_body:
            for r in NEGATIVE_RULE_LIB["N3"]["rules"]:
                if r["code"] not in existing:
                    matched.append(_make_neg_scenario(i, r, "body 存在"))
                    existing.add(r["code"])
            for r in NEGATIVE_RULE_LIB["N7"]["rules"]:
                if r["code"] not in existing:
                    matched.append(_make_neg_scenario(i, r, "body 存在"))
                    existing.add(r["code"])

        if auth:
            for r in NEGATIVE_RULE_LIB["N2"]["rules"]:
                if r["code"] not in existing:
                    matched.append(_make_neg_scenario(i, r, "auth_required=true"))
                    existing.add(r["code"])

        if method == "POST":
            for r in NEGATIVE_RULE_LIB["N4"]["rules"]:
                if r["code"] not in existing:
                    matched.append(_make_neg_scenario(i, r, "POST 方法"))
                    existing.add(r["code"])

        if method == "PUT" or method == "PATCH":
            if has_path_params:
                for r in NEGATIVE_RULE_LIB["N5"]["rules"][:1]:
                    if r["code"] not in existing:
                        matched.append(_make_neg_scenario(i, r, "更新方法"))
                        existing.add(r["code"])

        if method == "DELETE":
            if has_path_params:
                for r in NEGATIVE_RULE_LIB["N5"]["rules"][1:2]:
                    if r["code"] not in existing:
                        matched.append(_make_neg_scenario(i, r, "删除方法"))
                        existing.add(r["code"])

        if method == "GET" and has_path_params:
            for r in NEGATIVE_RULE_LIB["N5"]["rules"][2:3]:
                if r["code"] not in existing:
                    matched.append(_make_neg_scenario(i, r, "GET + path 参数"))
                    existing.add(r["code"])

        if has_path_params:
            for r in NEGATIVE_RULE_LIB["N1"]["rules"][:2]:
                if r["code"] not in existing:
                    matched.append(_make_neg_scenario(i, r, "path 参数"))
                    existing.add(r["code"])
        if has_query_params:
            for r in NEGATIVE_RULE_LIB["N1"]["rules"][2:3]:
                if r["code"] not in existing:
                    matched.append(_make_neg_scenario(i, r, "query 参数"))
                    existing.add(r["code"])

        # P1-1: N6 跨用户数据隔离仅对“鉴权 + 有路径参数指向资源”的接口生成，
        # 避免对公开/无资源接口生成不可能成立的越权断言
        if auth and has_path_params:
            for r in NEGATIVE_RULE_LIB["N6"]["rules"]:
                if r["code"] not in existing:
                    matched.append(_make_neg_scenario(i, r, "多租户场景假设"))
                    existing.add(r["code"])

        for r in NEGATIVE_RULE_LIB["N8"]["rules"]:
            if r["code"] not in existing:
                sc = _make_neg_scenario(i, r, "method mismatch", registered)
                if sc:
                    matched.append(sc)
                    existing.add(r["code"])

        i["negative_scenarios"] = matched

    return registry


def _make_neg_scenario(intf: dict, rule: dict, evidence: str,
                       registered_methods: set[str] | None = None) -> dict:
    m_override = None
    if rule["code"] == "N8_001":
        # P0-5: 方法不支持规则必须换一个"同路径未注册"的方法，否则会命中真实映射
        # （例如对 DELETE /api/x/{id} 用 GET，而该路径确实有 GET → 500 而非 405）。
        registered = registered_methods or set()
        alt_methods = [m for m in ("POST", "PUT", "PATCH", "DELETE", "GET")
                       if m != intf["method"] and m not in registered]
        m_override = alt_methods[0] if alt_methods else None
        if not m_override:
            return {}
    return {
        "rule": rule["code"],
        "description": rule["desc"],
        "param_override": {},
        "method_override": m_override,
        "expected_status": rule["expected"],
        "evidence": evidence,
        "evidence_kind": "inference",
        # P2-2: 透传显式鉴权元数据，供 neg_modeler._is_auth_rule 优先读取，
        # 消除「仅靠字符串前缀识别 N2」的门控脆弱耦合。
        "is_auth_rule": rule.get("is_auth_rule", False),
        # P2-2: 透传风险等级（N2 鉴权/N5-N6 参数破坏默认 P0），供生成场景标注。
        "risk_level": rule.get("risk_level"),
    }


# ── Step 3: 增量变更分析 ────────────────────────────────────────────

def _opentia_available() -> bool:
    """opentia 是可选增强（4.2）：未安装则降级到 lightweight_call_graph。

    评估文档指定的 opentia 在 PyPI 不可用（假设名称），实现为可插拔：
    已安装 → 使用；未安装 → 打日志并回退现有正则+作用域调用图。
    """
    try:
        import opentia  # noqa: F401
        return True
    except ImportError:
        return False


def _apply_opentia_if_available(repo_path: str | None, git_diff_range: str | None) -> dict | None:
    """4.2: 尝试用 opentia 分析 git diff，输出受影响测试集合。

    返回 {"available": bool, "affected_tests": [...], "note": ...} 或 None（不可用）。
    与 api_references 的交叉验证由调用方完成。
    """
    if not _opentia_available():
        return None
    try:
        import opentia
        if not repo_path or not os.path.isdir(repo_path):
            return {"available": True, "affected_tests": [], "note": "no repo_path"}
        result = opentia.analyze(repo_path, git_diff_range) if hasattr(opentia, "analyze") else None
        if result is None:
            return {"available": True, "affected_tests": [], "note": "opentia.analyze not callable"}
        affected = result.get("affected_tests", []) if isinstance(result, dict) else list(result)
        return {"available": True, "affected_tests": affected, "note": "opentia"}
    except Exception as e:  # opentia 失败不得中断流水线
        log.warning("  opentia 分析失败（降级 lightweight_call_graph）: %s", e)
        return {"available": False, "affected_tests": [], "note": f"error:{e}"}


def _semadiff_impact(registry: dict, change_context: dict | None) -> list[dict]:
    """4.2 SemaDiff 语义级判定（借鉴 SemaDiff）。

    对「仅改实现不改签名」的变更，判定行为是否变化。纯静态实现：把
    changed_symbols 中与接口 controller/service 关联的类标记为 sema_changed，
    供下游减少「误报回归」。此处只做标记，不执行差分（保持零重型依赖）。
    """
    if not change_context:
        return []
    changed_syms = set(change_context.get("changed_symbols", []))
    sema: list[dict] = []
    for i in registry.get("interfaces", []):
        ctrl = i.get("controller", "")
        svc = i.get("service", "")
        if any(s == ctrl or (s and ctrl and s in ctrl) for s in changed_syms):
            sema.append({"api_id": i["id"], "changed_symbol": ctrl, "sema_changed": True})
        elif svc and any(s == svc or (s and s in svc) for s in changed_syms):
            sema.append({"api_id": i["id"], "changed_symbol": svc, "sema_changed": True})
    return sema


def _propagate_indirect_impact_via_call_graph(
    repo_path: str, git_diff_range: str, registry: dict,
    direct_refs: list[str],
) -> tuple[list[str], list[dict], dict]:
    """用 collect_repository_impact 反向调用图，从 Service/其他层变更向上追溯到 Controller。

    桥接链路:
      changed_symbol (e.g. "OrderService")
        → collect_repository_impact.impact_paths 取 caller class symbol (e.g. "OrderController")
        → registry.interfaces 中 controller 匹配 symbol 的接口 → 标记为 indirect

    P1-4/P1-5：额外回写调用图与扫描完整性，使下游能区分
    not_applicable / no_impact / complete / partial / degraded，而不是把
    “本来就没有间接影响”误标为 degraded。

    返回 (间接 api_id 列表, 带来源标记的记录, 调用图/扫描状态)。
    """
    trace: dict[str, Any] = {
        "scan_status": "degraded",
        "reason": "",
        "scan_complete": False,
        "changed_node_count": 0,
        "caller_symbols": [],
        "call_graph": {"nodes": [], "edges": [], "impact_paths": []},
    }
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import importlib.util as _ilu
        _crit_fp = str(Path(__file__).resolve().parent / "collect_repository_impact.py")
        _spec = _ilu.spec_from_file_location("collect_repository_impact", _crit_fp)
        if _spec is None or _spec.loader is None:
            log.info("  collect_repository_impact.py 未找到 → 跳过间接影响传播")
            trace["reason"] = "collector_not_found"
            return [], [], trace
        _crit = _ilu.module_from_spec(_spec)
        # P0-1 修复: frozen dataclass 内部会查 sys.modules[cls.__module__]，
        # 动态加载必须先注册模块，否则 AttributeError: 'NoneType' object has no attribute '__dict__'
        sys.modules[_spec.name] = _crit
        _spec.loader.exec_module(_crit)
    except Exception as exc:
        log.info("  collect_repository_impact 导入失败（降级）: %s", exc)
        trace["reason"] = f"collector_import_failed:{exc}"
        return [], [], trace

    try:
        impact = _crit.collect_impact(
            Path(repo_path).expanduser().resolve(),
            git_diff_range,
            max_results=500,
            max_per_object=30,
            timeout=45,
        )
    except Exception as exc:
        log.warning("  collect_repository_impact 执行异常（降级）: %s", exc)
        trace["reason"] = f"collector_exec_failed:{exc}"
        return [], [], trace

    call_graph = impact.get("lightweight_call_graph") or {}
    impact_paths = call_graph.get("impact_paths") or []
    graph_nodes = call_graph.get("nodes") or []
    graph_edges = call_graph.get("edges") or []
    # repository_scan 在 collect_impact 顶层返回；兼容旧版嵌在 call_graph 内
    repo_scan = impact.get("repository_scan") or call_graph.get("repository_scan") or {}
    changed_node_ids = {
        n.get("id") for n in graph_nodes
        if isinstance(n, dict) and n.get("changed")
    }
    trace["changed_node_count"] = len(changed_node_ids)
    trace["scan_complete"] = bool(repo_scan.get("scan_complete"))
    # 调用图落盘做总量上限，避免 change_context 被超大仓库撑爆
    trace["call_graph"] = {
        "nodes": graph_nodes[:MAX_CALL_GRAPH_NODES],
        "edges": graph_edges[:MAX_CALL_GRAPH_EDGES],
        "impact_paths": impact_paths[:MAX_IMPACT_PATHS],
        "repository_scan": repo_scan,
        "truncated": len(graph_nodes) > MAX_CALL_GRAPH_NODES
                     or len(graph_edges) > MAX_CALL_GRAPH_EDGES,
    }

    # path 里每个 step 是 {id, symbol, file, line}；我们取非 changed 的 caller class 名
    # P0-1 修复: Controller 层节点的 symbol 常常是 <module> 或方法名（非大驼峰类名），
    # 需要从 file 路径（如 "controller/OrderController.java"）提取类名
    candidate_callers: set[tuple[str, str]] = set()   # (symbol, depth)
    _CLASS_FILE_RE = re.compile(r"([A-Z][A-Za-z0-9]+)\.java$")
    for path_entry in impact_paths:
        depth = path_entry.get("depth", 1)
        for step in path_entry.get("path") or []:
            sid = step.get("id", "")
            if sid in changed_node_ids:
                continue   # 跳过 changed 节点本身，只取其 callers
            symbol = step.get("symbol", "")
            file_path = step.get("file", "")
            # 优先用 symbol（如果它就是大驼峰类名）
            if symbol and re.match(r"^[A-Z][A-Za-z0-9]+$", symbol):
                candidate_callers.add((symbol, depth))
                continue
            # 否则从 file 路径提取类名（如 "AddressController.java" → "AddressController"）
            m = _CLASS_FILE_RE.search(file_path)
            if m:
                candidate_callers.add((m.group(1), depth))

    trace["caller_symbols"] = sorted({sym for sym, _d in candidate_callers})

    if not candidate_callers:
        log.info("  反向调用图: 无可用 caller class symbol → 跳过间接传播")
        # P1-5：扫描完整且确实没有 caller → no_impact；扫描不完整才是 degraded
        if trace["scan_complete"]:
            trace["scan_status"] = "no_impact"
            trace["reason"] = "no_caller_symbol"
        else:
            trace["scan_status"] = "degraded"
            trace["reason"] = "scan_incomplete_no_caller_symbol"
        return [], [], trace

    # symbol → registry.interfaces 的 bridge
    intfs = registry.get("interfaces", [])
    indirect_ids: list[str] = []
    with_source: list[dict] = []
    direct_set = set(direct_refs)

    for symbol, depth in sorted(candidate_callers):
        matched = []
        for i in intfs:
            ctrl = i.get("controller", "")
            if not ctrl:
                continue
            # 精确匹配优先，类名后缀匹配兜底（registry.controller 可能带 @method:line 后缀）
            if symbol == ctrl or ctrl.startswith(symbol + "@") or ctrl.startswith(symbol + ":"):
                if i["id"] in direct_set:
                    continue   # 直接命中已包含，不重复标记
                matched.append(i["id"])
        for api_id in matched:
            indirect_ids.append(api_id)
            with_source.append({
                "id": api_id,
                "source": "indirect",
                "via_caller_symbol": symbol,
                "propagation_depth": depth,
                "evidence": "reverse_call_graph",
            })

    indirect_ids = list(dict.fromkeys(indirect_ids))
    if indirect_ids:
        trace["scan_status"] = "complete" if trace["scan_complete"] else "partial"
    else:
        # 找到 caller 但 registry 中没有可桥接接口 → 事实上的 no_impact（若扫描完整）
        if trace["scan_complete"]:
            trace["scan_status"] = "no_impact"
            trace["reason"] = "caller_not_bridged_to_registry"
        else:
            trace["scan_status"] = "degraded"
            trace["reason"] = "scan_incomplete_no_bridge"
    log.info("  反向调用图间接传播: %d 个 caller symbol → %d 个间接受影响接口（scan_status=%s）",
             len(candidate_callers), len(indirect_ids), trace["scan_status"])
    return indirect_ids, with_source, trace


def _git_ref_sha(repo_path: str, ref: str) -> str | None:
    """取 ref 的完整 SHA；失败返回 None（不阻断分析）。"""
    try:
        r = subprocess.run(["git", "rev-parse", ref], cwd=repo_path,
                           capture_output=True, text=True, timeout=15)
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None
    except (OSError, subprocess.SubprocessError):
        return None


def _git_range_shas(repo_path: str, git_diff_range: str) -> tuple[str | None, str | None]:
    """从 'base...head' / 'base..head' 解析 base/head SHA，用于复现与审计。"""
    raw = str(git_diff_range or "")
    sep = "..." if "..." in raw else (".." if ".." in raw else None)
    if not sep:
        return _git_ref_sha(repo_path, raw) if raw else None, None
    base, head = raw.split(sep, 1)
    base = base or "HEAD"
    head = head or "HEAD"
    return _git_ref_sha(repo_path, base), _git_ref_sha(repo_path, head)


# ── P1-6: 方法级变更选择（务实版） ──────────────────────────────────
# 解析 `git diff -U0` 的新文件侧变更行号，与 registry 中接口的 `@Controller:line`
# 行号对齐：命中方法区间即只选该 Controller 方法；命中方法之外（类注解/字段/构造器）
# 视为结构性变更，回退整类；无法解析 diff 时同样回退整类并记录原因。

_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_INTF_LINE_SUFFIX_RE = re.compile(r":(\d+)$")
_JAVA_TYPE_DECL_RE = re.compile(r"(?:class|interface)\s+(\w+)")


def parse_changed_line_ranges(diff_text: str) -> list[tuple[int, int]]:
    """从 `git diff -U0` 输出解析新文件侧被修改的行号区间（1-based，闭区间）。"""
    ranges: list[tuple[int, int]] = []
    for line in str(diff_text or "").splitlines():
        m = _HUNK_HEADER_RE.match(line)
        if not m:
            continue
        start = int(m.group(1))
        count = int(m.group(2) if m.group(2) is not None else 1)
        if count <= 0:      # 纯删除：新文件侧无新增行，无法定位到具体方法
            continue
        ranges.append((start, start + count - 1))
    return ranges


def _method_spans(starts: dict[str, int]) -> list[tuple[int, int, str]]:
    """按接口起始行号推导方法区间：到下一个方法起始行前一行结束，最后一个到文件尾。"""
    ordered = sorted(starts.items(), key=lambda kv: kv[1])
    spans: list[tuple[int, int, str]] = []
    for idx, (api_id, start) in enumerate(ordered):
        end = ordered[idx + 1][1] - 1 if idx + 1 < len(ordered) else _MAX_METHOD_SPAN_END
        spans.append((start, max(start, end), api_id))
    return spans


def select_method_level_interfaces(
        intfs: list[dict], changed_ranges: list[tuple[int, int]]) -> tuple[list[str], str, str]:
    """按变更行号在 Controller 内选接口。

    返回 (选中接口 id 列表, 粒度, 回退原因)：
      - method_level：成功定位到具体方法，只返回命中方法的接口
      - class_level：无法定位（缺行号信息 / 纯删除 / 结构性变更），返回整类接口
    """
    ordered_ids = [str(i.get("id", "")) for i in intfs]
    starts: dict[str, int] = {}
    for i in intfs:
        api_id = str(i.get("id", ""))
        m = _INTF_LINE_SUFFIX_RE.search(api_id)
        if not m:
            return ordered_ids, "class_level", "missing_line_info"
        starts[api_id] = int(m.group(1))
    if not changed_ranges:
        return ordered_ids, "class_level", "no_effective_line_change"

    hit: set[str] = set()
    for cs, ce in changed_ranges:
        matched = False
        for start, end, api_id in _method_spans(starts):
            if cs <= end and ce >= start:
                hit.add(api_id)
                matched = True
        if not matched:
            # 变更落在方法区间之外（类注解/字段/构造器等），影响面覆盖整类
            return ordered_ids, "class_level", "structural_change_outside_methods"
    return [api_id for api_id in ordered_ids if api_id in hit], "method_level", ""


def _valid_git_range(git_diff_range: str | None) -> bool:
    """L3：git revision range 语法校验（挡住以 '-' 开头的值被当成 git 选项）。"""
    raw = str(git_diff_range or "").strip()
    if not raw:
        return False
    return not raw.startswith("-") and not re.search(r"[\s\x00]", raw)


def _git_changed_line_ranges(repo_path: str, git_diff_range: str,
                             file_path: str) -> list[tuple[int, int]] | None:
    """取单个文件的变更行号区间；git 失败返回 None（触发整类回退）。"""
    if not _valid_git_range(git_diff_range):
        log.warning("  git range 非法，跳过变更行号定位: %r", git_diff_range)
        return None
    try:
        r = subprocess.run(
            ["git", "diff", "-U0", git_diff_range, "--", file_path],
            cwd=repo_path, capture_output=True, text=True, timeout=30,
        )
        if r.returncode != 0:
            return None
        return parse_changed_line_ranges(r.stdout)
    except (OSError, subprocess.SubprocessError):
        return None


def _controller_matches(intf: dict, symbol: str) -> bool:
    ctrl = str(intf.get("controller", ""))
    if not ctrl or not symbol:
        return False
    return ctrl == symbol or ctrl.startswith(symbol + "@") or ctrl.startswith(symbol + ":")


def focus_match_path(file_path: str, focus_globs: list[str] | None) -> bool:
    """判断 git diff 中的文件是否命中 --focus glob（与 detector 的 glob 语义对齐）。

    仅用于“变更影响选择”，不参与 registry 构建：registry 始终全量，
    这样 Service-only 变更仍可通过反向调用图传播到 Controller。
    """
    if not focus_globs:
        return False
    p = str(file_path).replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    for raw in focus_globs:
        g = str(raw).replace("\\", "/").strip()
        while g.startswith("./"):
            g = g[2:]
        if not g:
            continue
        if (fnmatch.fnmatch(p, g)
                or fnmatch.fnmatch(p, "**/" + g)
                or fnmatch.fnmatch(os.path.basename(p), g)):
            return True
    return False


def build_change_context(repo_path: str | None, git_diff_range: str | None,
                         registry: dict, use_opentia: bool = False,
                         focus_globs: list[str] | None = None) -> dict | None:
    """change_driven 模式: 执行 git diff → 推导 changed_files / changed_symbols / api_references。

    变更影响分两层:
      - direct: git diff 命中的 Controller 类名 → 其暴露的接口
      - indirect: Service/其他层变更 → collect_repository_impact 反向调用图
        向上追溯到 Controller class → 其暴露的接口

    full 模式（无 git_diff_range）产出空上下文；git 失败返回 None，
    显式表示「无法确定变更范围」，禁止向下游传递被静默收窄的 api_references。
    """
    ctx: dict[str, Any] = {
        "mode": "change_driven" if git_diff_range else "full",
        "changed_files": [],
        "changed_symbols": [],
        "api_references": [],
        "api_references_with_source": [],
        # P1-6：显式声明 Controller 变更的选择粒度（method_level / class_level / mixed）
        "selection_granularity": "class_level",
        "selection_notes": [],
        "git_base_sha": None,
        "git_head_sha": None,
        "impact_propagation": {
            "direct_count": 0,
            "indirect_count": 0,
            "indirect_method": "reverse_call_graph",
            "scan_status": "not_applicable",
            "scan_complete": False,
            "reason": "",
            "indirect_degraded": False,
        },
        "lightweight_call_graph": {"nodes": [], "edges": [], "impact_paths": []},
        # 4.2 增强：opentia 可选 + SemaDiff 语义标记
        "opentia": None,
        "sema_impact": [],
    }
    if not git_diff_range:
        log.info("  full 模式：跳过 git diff，change_context.api_references 保持为空")
        return ctx
    if not repo_path or not os.path.isdir(repo_path):
        log.warning("  change_driven 模式缺少有效 repo_path → change_context=null")
        return None
    # L3：range 先过语法校验，避免以 '-' 开头的值被 git 当成选项（`--` 只能隔离 pathspec）
    if not _valid_git_range(git_diff_range):
        log.error("  git range 非法（不得以 '-' 开头或含空白）: %r → change_context=null",
                  git_diff_range)
        return None
    try:
        result = subprocess.run(
            # S5：`--` 分隔 revision range 与路径，避免以 '-' 开头的值被 git 当选项
            ["git", "diff", "--name-only", git_diff_range, "--"],
            cwd=repo_path, capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0:
            log.warning("  git diff 失败 (%s): %s → change_context=null",
                        git_diff_range, result.stderr.strip()[:200])
            return None
        changed_files = [l.strip() for l in result.stdout.splitlines() if l.strip()]
        # --focus 只收窄“参与影响分析的变更文件”，registry 仍为全量，
        # 保证 Service-only 变更的反向调用图传播不会因 focus 而断裂。
        if focus_globs:
            focused_files = [f for f in changed_files
                             if focus_match_path(f, focus_globs)]
            ctx["focus_filter"] = {
                "applied": True,
                "globs": list(focus_globs),
                "changed_files_before": len(changed_files),
                "changed_files_after": len(focused_files),
                # 保留过滤前清单，便于审计 focus 是否漏掉了本次真实变更
                "changed_files_unfiltered": list(changed_files),
            }
            log.info("  focus 过滤变更文件: %d → %d (globs=%s)",
                     len(changed_files), len(focused_files), ",".join(focus_globs))
            changed_files = focused_files
        ctx["changed_files"] = changed_files
        ctx["git_base_sha"], ctx["git_head_sha"] = _git_range_shas(repo_path, git_diff_range)
        changed_symbols = []
        file_symbols: dict[str, str] = {}
        for fp in changed_files:
            if fp.endswith(".java"):
                full = os.path.join(repo_path, fp)
                if os.path.isfile(full):
                    try:
                        with open(full, encoding="utf-8", errors="ignore") as f:
                            content = f.read()
                        for cm in re.finditer(r"(?:class|interface)\s+(\w+)", content):
                            changed_symbols.append(cm.group(1))
                        top = _JAVA_TYPE_DECL_RE.search(content)
                        if top:
                            file_symbols[fp] = top.group(1)
                    except OSError:
                        pass
        ctx["changed_symbols"] = changed_symbols

        # 无任何变更文件 → 没有可分析的影响面，明确标记 not_applicable
        if not changed_files:
            ctx["impact_propagation"].update({
                "scan_status": "not_applicable",
                "reason": "no_changed_files",
            })
            log.info("  git diff 无变更文件 → impact scan_status=not_applicable")
            return ctx

        # ── 第一层: 直接命中 Controller → 方法级选择（P1-6） ──
        # 优先按 `git diff -U0` 的变更行号定位到 Controller 内具体方法；无法定位
        # （纯删除 / 结构性变更 / 读取失败）时按整类回退，并在 selection_notes 留痕。
        direct_refs: list[str] = []
        interfaces = list(registry.get("interfaces", []))
        covered_symbols: set[str] = set()
        granularities: list[str] = []

        for fp, sym in file_symbols.items():
            intfs = [i for i in interfaces if _controller_matches(i, sym)]
            if not intfs:
                continue
            covered_symbols.add(sym)
            ranges = _git_changed_line_ranges(repo_path, git_diff_range, fp)
            if ranges is None:
                selected, gran, reason = [str(i["id"]) for i in intfs], "class_level", "git_diff_unavailable"
            else:
                selected, gran, reason = select_method_level_interfaces(intfs, ranges)
            granularities.append(gran)
            if reason:
                ctx["selection_notes"].append({"file": fp, "symbol": sym,
                                               "granularity": gran, "reason": reason})
                log.info("  P1-6 方法级选择回退整类: %s (%s)", fp, reason)
            for api_id in selected:
                if api_id in direct_refs:
                    continue
                direct_refs.append(api_id)
                ctx["api_references_with_source"].append({
                    "id": api_id,
                    "source": "direct",
                    "changed_symbol": sym,
                    "file_in_diff": True,
                    "selection_granularity": gran,
                })

        # 兜底：变更文件不可读或符号未能落到文件映射时，沿用整类匹配
        for sym in changed_symbols:
            if sym in covered_symbols:
                continue
            for i in interfaces:
                if _controller_matches(i, sym):
                    if i["id"] not in direct_refs:
                        direct_refs.append(i["id"])
                        ctx["api_references_with_source"].append({
                            "id": i["id"],
                            "source": "direct",
                            "changed_symbol": sym,
                            "file_in_diff": True,
                            "selection_granularity": "class_level",
                        })
                    ctx["selection_notes"].append({
                        "file": "", "symbol": sym,
                        "granularity": "class_level", "reason": "unmapped_changed_symbol",
                    })
                    granularities.append("class_level")
                    break

        if not granularities:
            ctx["selection_granularity"] = "class_level"
        elif all(g == "method_level" for g in granularities):
            ctx["selection_granularity"] = "method_level"
        elif all(g == "class_level" for g in granularities):
            ctx["selection_granularity"] = "class_level"
        else:
            ctx["selection_granularity"] = "mixed"

        # ── 第二层: 反向调用图 → 间接传播到 Service 等层变更影响的接口 ──
        indirect_refs, indirect_records, trace = _propagate_indirect_impact_via_call_graph(
            repo_path, git_diff_range, registry, direct_refs,
        )
        ctx["api_references_with_source"].extend(indirect_records)

        # 合并 + 去重（保持顺序: direct 在前，indirect 在后）
        merged = list(dict.fromkeys(direct_refs + indirect_refs))
        ctx["api_references"] = merged
        # P1-4：回写调用图与扫描完整性，供负向回归/审计/后续建模复用
        ctx["lightweight_call_graph"] = trace.get("call_graph") or {
            "nodes": [], "edges": [], "impact_paths": []}
        ctx["impact_propagation"].update({
            "direct_count": len(direct_refs),
            "indirect_count": len(indirect_refs),
            "scan_status": trace.get("scan_status", "degraded"),
            "scan_complete": bool(trace.get("scan_complete")),
            "reason": trace.get("reason", ""),
            "changed_node_count": trace.get("changed_node_count", 0),
            "caller_symbols": trace.get("caller_symbols", []),
            # P1-5：只有扫描不完整/失败才标 degraded；确无间接影响不是异常
            "indirect_degraded": trace.get("scan_status") in ("partial", "degraded"),
        })

        log.info(
            "  git diff: %d changed_files, %d changed_symbols → direct=%d, indirect=%d, "
            "total api_references=%d, scan_status=%s",
            len(changed_files), len(changed_symbols),
            len(direct_refs), len(indirect_refs), len(merged),
            ctx["impact_propagation"]["scan_status"],
        )

        # 4.2: opentia 交叉验证 + SemaDiff 语义标记
        if use_opentia:
            op = _apply_opentia_if_available(repo_path, git_diff_range)
            if op is not None:
                ctx["opentia"] = op
                affected = set(op.get("affected_tests", []))
                if affected:
                    log.info("  opentia 受影响测试: %d 个（与 api_references 交叉验证）", len(affected))
                    ctx["opentia"]["cross_verified_api_refs"] = sorted(set(merged) | affected)
        ctx["sema_impact"] = _semadiff_impact(registry, ctx)
        if ctx["sema_impact"]:
            log.info("  SemaDiff: %d 个接口标记 sema_changed", len(ctx["sema_impact"]))
    except Exception as e:
        log.warning("  git 解析异常: %s → change_context=null", e)
        return None
    return ctx


# ── Step 4: diff_report（Breaking Change） ──────────────────────────

def build_diff_report(registry: dict, prev_registry_path: str | None) -> dict:
    if not prev_registry_path or not os.path.isfile(prev_registry_path):
        return {"breaking_changes": [], "new_interfaces": [], "removed_interfaces": [], "modified_interfaces": []}
    log.info("  调用 detect_breaking_changes.py 做字段级 Breaking Change 检测")
    import importlib.util
    script_dir = os.path.dirname(os.path.abspath(__file__))
    detect_fp = os.path.join(script_dir, "detect_breaking_changes.py")
    if os.path.isfile(detect_fp):
        spec = importlib.util.spec_from_file_location("detect_breaking_changes", detect_fp)
        detect_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(detect_mod)
        result = detect_mod.detect_from_registry(
            detect_mod.load_json(prev_registry_path), registry
        )
        all_changes = result.get("all_changes", [])
        new_interfaces = [c.get("api", "") for c in all_changes if c.get("type") == "interface_added"]
        removed_interfaces = [c.get("api", "") for c in all_changes if c.get("type") in ("interface_removed", "db_table_removed")]
        modified_interfaces = sorted({
            c.get("api", "") for c in all_changes
            if c.get("api") not in new_interfaces and c.get("api") not in removed_interfaces
        })
        breaking_changes = result.get("breaking_changes", [])
        log.info("    检测到 %d 条变更: breaking=%d, added=%d, removed=%d, modified=%d",
                 len(all_changes), len(breaking_changes), len(new_interfaces), len(removed_interfaces), len(modified_interfaces))
        return {
            "breaking_changes": breaking_changes,
            "new_interfaces": new_interfaces,
            "removed_interfaces": removed_interfaces,
            "modified_interfaces": modified_interfaces,
            "all_changes": all_changes,
            "summary": result.get("summary", {}),
            "source": "detect_breaking_changes.py (field-level)",
        }
    log.warning("  detect_breaking_changes.py 不存在, 退化为 ID 级 diff")
    prev = _load_json(prev_registry_path)
    curr_ids = {i["id"] for i in registry["interfaces"]}
    prev_ids = {i["id"] for i in prev["interfaces"]}
    removed = prev_ids - curr_ids
    added = curr_ids - prev_ids
    return {
        "breaking_changes": [{"type": "removed_interface", "interface": r, "severity": "high"} for r in removed],
        "new_interfaces": list(added),
        "removed_interfaces": list(removed),
        "modified_interfaces": [],
        "source": "id_only (fallback)",
    }


# ── 主入口 ──────────────────────────────────────────────────────────

# ── A6: ODG schema 校验 ───────────────────────────────────────────────

def validate_odg_schema(odg: dict) -> list[str]:
    """按 schemas/odg.schema.json 校验 ODG，返回错误描述列表（空=通过）。

    M6：jsonschema 是硬依赖（见 pyproject.toml）——缺失时不再静默跳过校验，
    而是返回错误由调用方按 rc=3 阻断，避免「声明校验、实际从不校验」。
    schema 文件不可读同样 fail closed；校验到漂移时由调用方按 rc=3 阻断。
    """
    try:
        import jsonschema
    except ImportError:
        log.error("  jsonschema 未安装（硬依赖）→ 无法校验 ODG schema（pip install jsonschema）")
        return ["<root>: jsonschema 未安装，ODG schema 校验无法执行（硬依赖，fail closed）"]
    schema_path = Path(__file__).resolve().parent.parent / "schemas" / "odg.schema.json"
    try:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.error("  odg.schema.json 读取失败 → 无法校验（fail closed）: %s", exc)
        return [f"<root>: odg.schema.json 不可读（{exc}）"]
    validator = jsonschema.Draft7Validator(schema)
    errors = sorted(validator.iter_errors(odg), key=lambda e: list(e.path))
    return [f"{'/'.join(str(p) for p in e.path) or '<root>'}: {e.message}" for e in errors]


def main() -> int:
    ap = argparse.ArgumentParser(description="api-impact-analyzer v5")
    ap.add_argument("--registry", required=True, help="api_registry.json 路径")
    ap.add_argument("--prev-registry", default=None, help="上一版 api_registry.json（diff 用）")
    ap.add_argument("--git-diff", default=None, help="Git diff range (e.g. main...feature/x)")
    ap.add_argument("--repo-path", default=None, help="Git 仓库路径（仅 change_driven 模式使用）")
    ap.add_argument("--git-diff-policy", default="fail", choices=["fail", "allow_full"],
                    help="P1-8: 变更范围不可用时的策略。fail=阻断（默认，fail closed）；"
                         "allow_full=降级为全量并显式告警")
    ap.add_argument("--focus", default=None,
                    help="变更影响选择 glob（逗号分隔）。仅过滤参与分析的 changed_files，"
                         "不缩小 registry，保证间接影响传播完整。")
    ap.add_argument("--pipeline-mode", default="auto", choices=["auto", "full", "change_driven"],
                    help="full: 跳过 change_context；change_driven: 仅显式 git-diff 或该模式下才启用 git")
    ap.add_argument("--change-context", default=None, help="已有的 change_context.json 路径（structured 模式）")
    ap.add_argument("--feedback", default=None, help="上一轮 runner→analyzer 反馈 feedback.json 路径")
    ap.add_argument("--output", required=True, help="输出目录")
    # 4.2: 可选 opentia（测试选择器）+ SemaDiff 语义级判定
    ap.add_argument("--use-opentia", action="store_true",
                    help="4.2: 优先用 opentia 分析 git diff 做受影响测试选择（未安装则降级 lightweight_call_graph）")
    args = ap.parse_args()

    if not os.path.isfile(args.registry):
        log.error("registry 不存在: %s", args.registry)
        return 2

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)

    log.info("加载 api_registry.json")
    registry = _load_json(args.registry)
    log.info("  接口数: %d  表数: %d", len(registry.get("interfaces", [])), len(registry.get("tables", [])))

    log.info("Step 1: ODG 构建")
    odg = build_odg(registry)
    log.info("  节点: %d  边: %d  拓扑序长度: %d  有环: %s",
             len(odg["nodes"]), len(odg["edges"]), len(odg["topological_order"]), odg["has_cycle"])

    if args.feedback and os.path.isfile(args.feedback):
        log.info("  P2-2 Feedback 合并: %s", args.feedback)
        odg = _merge_feedback(odg, args.feedback)

    log.info("Step 2: N1~N8 负向规则匹配")
    registry = match_negative_rules(registry, odg)
    total_neg = sum(len(i.get("negative_scenarios", [])) for i in registry["interfaces"])
    log.info("  匹配 %d 条负向规则（平均 %.1f/接口）", total_neg,
             total_neg / max(len(registry["interfaces"]), 1))

    log.info("Step 3: change_context 构建")
    pipeline_mode = args.pipeline_mode
    if pipeline_mode == "auto":
        pipeline_mode = "change_driven" if (args.git_diff or args.change_context) else "full"
    if pipeline_mode == "full" and args.git_diff:
        log.info("  收到显式 --git-diff → 按 change_driven 处理")
        pipeline_mode = "change_driven"
    log.info("  pipeline_mode = %s", pipeline_mode)

    if args.change_context and os.path.isfile(args.change_context):
        with open(args.change_context, encoding="utf-8") as f:
            change_context = json.load(f)
        log.info("  使用外部 change_context.json")
    elif pipeline_mode == "full":
        # 契约: full 模式跳过 git diff，绝不把「全量」静默收窄为「变更定向」
        change_context = build_change_context(None, None, registry)
    else:
        _git_diff = args.git_diff
        if (not _git_diff and args.repo_path
                and os.path.isdir(os.path.join(args.repo_path, ".git"))):
            _git_diff = "HEAD~1..HEAD"
            log.info("  自动启用 git-diff=%s (change_driven, repo_path=%s)",
                     _git_diff, args.repo_path)
        change_context = build_change_context(
            args.repo_path, _git_diff, registry,
            use_opentia=args.use_opentia,
            focus_globs=[f.strip() for f in (args.focus or "").split(",") if f.strip()])
        if change_context is None:
            # P1-8：默认 fail closed，防止预期的小回归静默变成昂贵全量回归
            if args.git_diff_policy == "fail":
                log.error("  git 变更范围不可用（range=%s）→ 按 --git-diff-policy=fail 阻断",
                          _git_diff)
                return 5
            log.warning("  git 变更范围不可用 → change_context=null，按 allow_full 降级为全量")

    log.info("Step 4: diff_report")
    diff_report = build_diff_report(registry, args.prev_registry)

    enriched = json.loads(json.dumps(registry))

    # A6：落盘前按 schemas/odg.schema.json 校验，schema 漂移显式阻断（rc=3），
    # 不再只靠文档声明"odg.json 通过 schema 校验"。
    odg_errors = validate_odg_schema(odg)
    if odg_errors:
        for msg in odg_errors[:10]:
            log.error("  ODG schema 漂移: %s", msg)
        log.error("  odg.json 不符合 odg.schema.json（%d 处）→ 阻断（rc=3）；"
                  "产物留档 odg.invalid.json 供排查", len(odg_errors))
        with open(out_dir / "odg.invalid.json", "w", encoding="utf-8") as f:
            json.dump(odg, f, ensure_ascii=False, indent=2)
        return 3

    with open(out_dir / "odg.json", "w", encoding="utf-8") as f:
        json.dump(odg, f, ensure_ascii=False, indent=2)
    receipt = build_receipt(odg, args.registry, args.feedback, out_dir)
    with open(out_dir / "odg_receipt.json", "w", encoding="utf-8") as f:
        json.dump(receipt, f, ensure_ascii=False, indent=2)
    with open(out_dir / "enriched_registry.json", "w", encoding="utf-8") as f:
        json.dump(enriched, f, ensure_ascii=False, indent=2)
    with open(out_dir / "change_context.json", "w", encoding="utf-8") as f:
        json.dump(change_context, f, ensure_ascii=False, indent=2)
    with open(out_dir / "diff_report.json", "w", encoding="utf-8") as f:
        json.dump(diff_report, f, ensure_ascii=False, indent=2)

    log.info("✓ odg.json / odg_receipt.json / enriched_registry.json / change_context.json / diff_report.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
