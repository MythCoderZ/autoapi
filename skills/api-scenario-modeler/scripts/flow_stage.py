#!/usr/bin/env python3
"""flow_stage — flow 附加阶段编排（P0）。

输入 registry/odg（+ 可选 flow_chains.yaml / samples / flow_data.yaml），输出：
- flow_candidates/*.yaml（候选链，draft）
- flow_drafts/*.yaml（待确认场景草稿）
- scenarios/flow/*.yaml（仅已确认/显式发布）
- flow_plan.json / flow_generation_events.jsonl

任何子能力失败都静默降级，不影响既有主流程与退出码。
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from flow_chain import (build_candidates, build_reverse_chain, load_flow_chains,
                        resolve_interface, write_candidates)
from flow_case_builder import (build_flow_scenario, make_anchor_variant,
                               make_branch_variants)
from flow_data import (load_flow_data, load_har_sequences, load_samples,
                       resolve_values)
from flow_inference import infer_bindings
from flow_relations import (load_relations, precipitate, save_relations)
from sql_parser import attach_columns, parse_project
from db_schema import introspect, load_db_config, validate_registry

log = logging.getLogger("flow_stage")

FLOW_TOP_K = 3


class _Events:
    def __init__(self, path: Path, enabled: bool):
        self.path = path
        self.enabled = enabled
        self.rows: list[dict] = []

    def add(self, stage: str, message: str, **data: Any) -> None:
        self.rows.append({
            "ts": datetime.now(timezone.utc).isoformat(),
            "stage": stage,
            "message": message,
            "data": data,
        })

    def flush(self) -> None:
        if not self.enabled:
            return
        try:
            self.path.write_text(
                "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in self.rows),
                encoding="utf-8",
            )
        except OSError as exc:  # 失败无感
            log.warning("flow 事件写入失败: %s", exc)


def _discover(path: str | None, out_dir: Path, filename: str) -> str | None:
    candidates = [path, str(out_dir / filename), str(Path.cwd() / filename)]
    for cand in candidates:
        if cand and Path(cand).is_file():
            return str(cand)
    return None


def _resolve_chain(chain: dict, interfaces: list[dict],
                   events: _Events) -> tuple[list[dict] | None, bool]:
    """解析链中的接口引用。返回 (接口列表, 是否存在歧义)。

    P1-3: 歧义接口不再“默认取第一个”后静默发布；调用方必须据此阻断发布。
    """
    resolved: list[dict] = []
    ambiguous = False
    for step in chain.get("steps") or []:
        ref = step.get("api") if isinstance(step, dict) else step
        intf, how = resolve_interface(ref, interfaces)
        if not intf:
            events.add("chain", f"接口无法解析: {ref}", chain_id=chain.get("id"), match=how)
            return None, False
        if how.endswith("ambiguous"):
            ambiguous = True
            events.add("chain", f"接口匹配存在歧义（禁止自动发布）: {ref}",
                       chain_id=chain.get("id"), match=how, api_id=intf.get("id"))
        resolved.append(intf)
    return resolved, ambiguous


def _apply_source_quota(candidates: list[dict], per_source: int) -> list[dict]:
    """P1-2: 按 order_source 分别保留 top_k，避免单一来源挤占全部候选。"""
    kept: dict[str, int] = {}
    out: list[dict] = []
    for cand in candidates:  # 输入已按 score 降序
        src = str(cand.get("order_source") or "unknown")
        if kept.get(src, 0) >= per_source:
            continue
        kept[src] = kept.get(src, 0) + 1
        out.append(cand)
    return out


def _safe_id(value: Any) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "")).strip("_") or "flow"


def _cleanup_plan(plan: dict, registry: dict, interfaces: list[dict]) -> list[dict]:
    """按跨表依赖给出反向清理顺序（只给顺序，不执行）。"""
    api_ids = set()
    for chain in plan.get("chains") or []:
        api_ids.update(chain.get("api_ids") or [])
    tables = set()
    for intf in interfaces:
        if intf.get("id") not in api_ids:
            continue
        for touch in (intf.get("db") or {}).get("tables_touched") or []:
            if touch.get("table"):
                tables.add(str(touch["table"]))
    children: dict[str, set[str]] = {}
    indeg = {t: 0 for t in tables}
    for dep in registry.get("cross_table_deps") or []:
        a, b = str(dep.get("from") or ""), str(dep.get("to") or "")
        if a in tables and b in tables and b not in children.get(a, set()):
            children.setdefault(a, set()).add(b)
            indeg[b] = indeg.get(b, 0) + 1
    # 初始入度为 0 的表按字典序入队，并保持先进先出：
    # tables 是 set，直接迭代会随哈希种子变化，导致同一份输入多次运行顺序不同。
    queue = sorted(t for t in tables if indeg.get(t, 0) == 0)
    order: list[str] = []
    while queue:
        t = queue.pop(0)
        order.append(t)
        for ch in sorted(children.get(t, set())):
            indeg[ch] -= 1
            if indeg[ch] == 0:
                queue.append(ch)
    order += [t for t in sorted(tables) if t not in order]
    return [{"table": t, "action": "DELETE", "order": i + 1, "mode": "manual",
             "reason": "P2 只给出清理顺序；执行需真实主键值或只读 DSN"}
            for i, t in enumerate(reversed(order))]


def _merge_stats(dst: dict, src: dict) -> None:
    for key, val in (src or {}).items():
        if isinstance(val, (int, float)):
            dst[key] = dst.get(key, 0) + val
        else:
            dst[key] = val


def _collect_resolution(plan: dict, resolution: dict) -> None:
    """R3：统一汇总解析值、统计与造数约束违规，避免多处 extend 漏记 violations。"""
    plan.setdefault("data_resolutions", []).extend(resolution["data_resolutions"])
    _merge_stats(plan.setdefault("data_stats", {}), resolution["stats"])
    plan.setdefault("data_constraint_violations", []).extend(
        resolution.get("constraint_violations") or [])


def _build_table_meta(sql_index: dict, schema: dict) -> dict:
    """合并 schema 快照与 JPA 列级解析：table → {pk, columns, fks}。"""
    meta: dict[str, dict] = {}
    for table, info in (sql_index.get("tables") or {}).items():
        cols = list((info.get("columns") or {}).values()) if isinstance(
            info.get("columns"), dict) else list(info.get("columns") or [])
        meta[str(table).lower()] = {
            "pk": list(info.get("pk") or []),
            "columns": sorted(set(str(c) for c in cols)),
            "fks": [],
        }
    for table, info in (schema.get("tables") or {}).items():
        key = str(table).lower()
        entry = meta.setdefault(key, {"pk": [], "columns": [], "fks": []})
        if info.get("pk"):
            entry["pk"] = list(info["pk"])
        if info.get("columns"):
            entry["columns"] = sorted(set(entry["columns"]) | set(info["columns"]))
        if info.get("fks"):
            entry["fks"] = list(info["fks"])
    return meta


def _write_yaml(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
                    encoding="utf-8")


def _precipitate_relations(inference: dict, step_interfaces: list[dict],
                           relations: dict) -> int:
    """把本次 step_response 绑定沉淀为关系草稿（不覆盖 confirmed）。"""
    added = 0
    for b in inference.get("bindings") or []:
        if b.get("source_kind") != "step_response":
            continue
        m = re.match(r"^\$\.step_(\d+)\.response\.(.+)$", str(b.get("source_expr") or ""))
        if not m:
            continue
        idx = int(m.group(1))
        if idx >= len(step_interfaces) or b.get("step_index") is None:
            continue
        target_api = step_interfaces[int(b["step_index"])].get("id") or ""
        rel = precipitate(relations, step_interfaces[idx].get("id") or "", m.group(2),
                          target_api, b.get("target_path") or "", source="trial")
        if rel:
            added += 1
    return added


def run_flow_stage(registry: dict, odg: dict, out_dir: Path, *,
                   chains_path: str | None = None,
                   publish: str = "draft",
                   candidates_enabled: bool = True,
                   samples_paths: tuple[str | None, ...] = (),
                   flow_data_path: str | None = None,
                   relations_path: str | None = None,
                   variants_enabled: bool = True,
                   db_config_path: str | None = None,
                   trial_env: str | None = None,
                   events_enabled: bool = True,
                   samples_enabled: bool = True,
                   flow_data_enabled: bool = True,
                   relations_enabled: bool = True,
                   sql_columns_enabled: bool = True,
                   db_schema_enabled: bool = True,
                   target_ref: str | None = None,
                   change_context: dict | None = None) -> dict:
    out_dir = Path(out_dir)
    events = _Events(out_dir / "flow_generation_events.jsonl", events_enabled)
    interfaces = list(registry.get("interfaces") or [])
    plan: dict[str, Any] = {
        "version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "chains": [],
        "user_input_required": [],
        "warnings": [],
        "summary": {},
    }

    chains_file = _discover(chains_path, out_dir, "flow_chains.yaml")
    chains = load_flow_chains(chains_file)
    events.add("load", "flow 阶段开始",
               chains_file=chains_file, chains=len(chains), publish=publish)

    # change_context 变更聚焦: change_driven 模式下只保留与变更接口有交集的候选链
    change_api_ids: set[str] = set()
    if change_context and change_context.get("api_references"):
        change_api_ids = set(change_context["api_references"])
        events.add("focus",
                   f"change_context 变更接口 {len(change_api_ids)} 个，flow 候选链按此过滤",
                   count=len(change_api_ids))

    samples = (load_samples(*samples_paths, str(out_dir / "samples"),
                            str(Path.cwd() / "samples")) if samples_enabled else {})
    data_file = _discover(flow_data_path, out_dir, "flow_data.yaml") if flow_data_enabled else None
    data_values = load_flow_data(data_file)
    relations_file = (_discover(relations_path, out_dir, "flow_relations.json")
                      if relations_enabled else None)
    relations = load_relations(relations_file) if relations_enabled else {
        "version": 1, "relations": [], "by_id": {}}
    events.add("load", "样本/人工数据加载完成",
               samples=len(samples), flow_data=bool(data_values),
               flow_data_file=data_file, relations=len(relations.get("relations") or []))

    # ── P1：列级 SQL/ORM 证据（只读源码解析） ──
    src_root = (registry.get("project") or {}).get("path")
    sql_index = {"tables": {}, "repositories": {}, "mybatis": [], "stats": {"parsed": False}}
    if sql_columns_enabled:
        try:
            sql_index = parse_project(src_root) if src_root else sql_index
            attach_columns(registry, sql_index)
            (out_dir / "flow_sql_index.json").write_text(
                json.dumps(sql_index, ensure_ascii=False, indent=2), encoding="utf-8")
            events.add("sql", "列级 SQL/ORM 解析完成", **sql_index.get("stats", {}))
        except Exception as exc:
            plan["warnings"].append(f"SQL 列级解析失败: {exc}")

    # ── P1：只读 schema 校验（无 DSN / 驱动缺失时静默降级） ──
    db_config_path = _discover(db_config_path, out_dir, "flow_db.yaml")
    db_config = load_db_config(db_config_path)
    schema = introspect(db_config) if db_schema_enabled else {
        "status": "disabled", "tables": {}, "provider": ""}
    if schema.get("status") == "ok":
        db_report = validate_registry(registry, schema,
                                      db_config.get("tables") or db_config.get("whitelist_tables"))
        plan["db_validation"] = db_report
        (out_dir / "flow_db_validation.json").write_text(
            json.dumps(db_report, ensure_ascii=False, indent=2), encoding="utf-8")
        events.add("db", "schema 校验完成", **db_report.get("summary", {}))
    else:
        events.add("db", "schema 校验跳过", status=schema.get("status"))

    # 清理顺序/唯一键依据：schema 快照优先，其次 JPA 列级解析
    table_meta = _build_table_meta(sql_index, schema)

    # ── 手工链：顺序来自 flow_chains.yaml，可直接发布（confirmed 或 --flow-publish auto）──
    for chain in chains:
        step_interfaces, ambiguous = _resolve_chain(chain, interfaces, events)
        if not step_interfaces:
            plan["warnings"].append(f"链 {chain.get('id')} 存在无法解析的接口，已跳过")
            continue
        chain_data = {**(chain.get("data") or {}), **data_values}
        resolution = resolve_values(step_interfaces, registry, samples, chain_data, db_config)
        _collect_resolution(plan, resolution)
        inference = infer_bindings(step_interfaces, registry, samples, relations,
                                   resolution["resolutions"])
        _precipitate_relations(inference, step_interfaces, relations)
        scenario, entry = build_flow_scenario(
            chain, step_interfaces, registry, odg, inference, chain_data, table_meta)
        sid = scenario["scenario_id"]
        draft_path = out_dir / "flow_drafts" / f"{sid}.yaml"
        _write_yaml(draft_path, scenario)
        entry["draft_path"] = str(draft_path)
        entry["ambiguous"] = ambiguous

        confirmed = bool(chain.get("confirmed")) or publish == "auto"
        if confirmed and ambiguous:
            # P1-3：歧义接口必须人工选择，禁止自动发布
            entry["scenario_path"] = ""
            entry["status"] = "needs_review"
            entry["review_reason"] = "ambiguous_interface"
            plan["warnings"].append(
                f"链 {chain.get('id')} 存在歧义接口匹配，已阻断发布，需人工确认")
            events.add("block", f"链 {chain.get('id')} 因接口匹配歧义阻断发布", scenario_id=sid)
        elif confirmed:
            pub_path = out_dir / "scenarios" / "flow" / f"{sid}.yaml"
            _write_yaml(pub_path, scenario)
            entry["status"] = "published"
            entry["scenario_path"] = str(pub_path)
            events.add("publish", f"链 {chain.get('id')} 已发布", scenario_id=sid)
        else:
            entry["scenario_path"] = ""
            events.add("draft", f"链 {chain.get('id')} 生成草稿（待确认）", scenario_id=sid)
        plan["chains"].append(entry)
        plan["user_input_required"].extend(entry.get("unresolved") or [])

        # ── P2：锚点 / 分支变体（只产 draft） ──
        if variants_enabled:
            variants = []
            anchor = make_anchor_variant(scenario)
            if anchor:
                variants.append(anchor)
            variants.extend(make_branch_variants(scenario, step_interfaces, registry))
            for variant in variants:
                vsid = variant["scenario_id"]
                vpath = out_dir / "flow_drafts" / f"{vsid}.yaml"
                _write_yaml(vpath, variant)
                ventry = dict(entry)
                ventry.update({
                    "scenario_id": vsid, "status": "draft", "scenario_path": "",
                    "draft_path": str(vpath), "variant_of": scenario["scenario_id"],
                    "variant_kind": variant.get("variant_kind"),
                })
                plan["chains"].append(ventry)
                events.add("variant", f"生成变体 {vsid}", kind=variant.get("variant_kind"))

    # ── 候选链：只产 draft，不发布 ──
    if candidates_enabled:
        # P1-2: 先构建完整候选集，再做变更过滤，最后按来源配额裁剪；
        # 避免“先全局 top_k 截断”导致与变更相关的链在过滤前就被丢弃。
        all_candidates = build_candidates(registry, top_k=None)
        events.add("candidates_build", f"构建完整候选链 {len(all_candidates)} 条",
                   count=len(all_candidates))
        candidates = all_candidates
        # change_driven 聚焦: 只保留与变更接口有交集的候选链；过少则降级回全量
        if change_api_ids:
            filtered = []
            for cand in all_candidates:
                step_intfs, _amb = _resolve_chain(cand, interfaces, events)
                if step_intfs and any(i["id"] in change_api_ids for i in step_intfs):
                    filtered.append(cand)
            if len(filtered) >= 2:
                candidates = filtered
            events.add("focus",
                       f"候选链过滤: 全量 {len(all_candidates)} 条，命中变更 {len(filtered)} 条，"
                       f"采用 {len(candidates)} 条")
        candidates = _apply_source_quota(candidates, FLOW_TOP_K)
        events.add("candidates_quota",
                   f"按来源配额裁剪后 {len(candidates)} 条（每来源最多 {FLOW_TOP_K}）",
                   count=len(candidates))
        written = write_candidates(candidates, out_dir / "flow_candidates")
        events.add("candidates", f"生成 {len(written)} 条候选链", count=len(written))
        for cand in candidates:
            step_interfaces, ambiguous = _resolve_chain(cand, interfaces, events)
            if not step_interfaces:
                continue
            resolution = resolve_values(step_interfaces, registry, samples, data_values, db_config)
            _collect_resolution(plan, resolution)
            inference = infer_bindings(step_interfaces, registry, samples, relations,
                                       resolution["resolutions"])
            _precipitate_relations(inference, step_interfaces, relations)
            scenario, entry = build_flow_scenario(
                cand, step_interfaces, registry, odg, inference, data_values, table_meta)
            sid = scenario["scenario_id"]
            draft_path = out_dir / "flow_drafts" / f"{sid}.yaml"
            _write_yaml(draft_path, scenario)
            entry.update({"draft_path": str(draft_path), "status": "draft",
                          "scenario_path": "", "ambiguous": ambiguous})
            if ambiguous:
                plan["warnings"].append(f"候选链 {cand.get('id')} 接口匹配歧义，仅保留草稿")
            plan["chains"].append(entry)
            plan["user_input_required"].extend(entry.get("unresolved") or [])

    # ── M1：反向编排（仅 --flow-target 显式开启；默认不生成任何 flow 产物） ──
    if target_ref:
        try:
            reverse = build_reverse_chain(registry, target_ref)
        except Exception as exc:  # 非阻断辅助能力：失败无感
            reverse = None
            plan["warnings"].append(f"反向编排失败（已降级）: {exc}")
        if not reverse:
            plan["warnings"].append(
                f"目标接口 {target_ref} 无法反推出依赖链（未解析或无可达上游），已跳过")
            events.add("reverse", f"反向编排跳过: {target_ref}", target=target_ref)
        else:
            step_interfaces, ambiguous = _resolve_chain(reverse, interfaces, events)
            if not step_interfaces:
                plan["warnings"].append("反向链存在无法解析的接口，已跳过")
            else:
                write_candidates([reverse], out_dir / "flow_candidates")
                resolution = resolve_values(step_interfaces, registry, samples,
                                            data_values, db_config)
                _collect_resolution(plan, resolution)
                inference = infer_bindings(step_interfaces, registry, samples, relations,
                                           resolution["resolutions"])
                _precipitate_relations(inference, step_interfaces, relations)
                scenario, entry = build_flow_scenario(
                    reverse, step_interfaces, registry, odg, inference,
                    data_values, table_meta)
                sid = scenario["scenario_id"]
                draft_path = out_dir / "flow_drafts" / f"{sid}.yaml"
                _write_yaml(draft_path, scenario)
                entry.update({"draft_path": str(draft_path), "ambiguous": ambiguous})
                if ambiguous:
                    # 歧义接口必须人工选择，禁止自动发布（与既有链同口径）
                    entry.update({"status": "needs_review", "scenario_path": "",
                                  "review_reason": "ambiguous_interface"})
                    plan["warnings"].append("反向链接口匹配歧义，已阻断发布，仅保留草稿")
                else:
                    pub_path = out_dir / "scenarios" / "flow" / f"{sid}.yaml"
                    _write_yaml(pub_path, scenario)
                    entry.update({"status": "published", "scenario_path": str(pub_path)})
                plan["chains"].append(entry)
                plan["user_input_required"].extend(entry.get("unresolved") or [])
                plan["reverse_chain"] = {
                    "target": reverse.get("target_api"),
                    "chain_id": reverse.get("id"),
                    "steps": [i.get("id") for i in step_interfaces],
                    "dependencies": reverse.get("dependencies") or [],
                    "unresolved_required": reverse.get("unresolved_required") or [],
                    "scenario_id": sid,
                    "scenario_path": entry.get("scenario_path") or "",
                }
                for item in reverse.get("unresolved_required") or []:
                    plan["warnings"].append(
                        "反向链必需参数无来源（不填默认值）: "
                        f"{item.get('api_id')} {item.get('location')}.{item.get('param')}")
                events.add("reverse", f"反向编排完成: {reverse.get('target_api')}",
                           steps=len(step_interfaces),
                           unresolved=len(reverse.get("unresolved_required") or []))

    # ── P2：HAR 真实调用顺序候选链（只产 draft） ──
    try:
        sequences = load_har_sequences(*samples_paths, out_dir / "samples",
                                       Path.cwd() / "samples", limit=FLOW_TOP_K)
        har_added = 0
        for i, seq in enumerate(sequences):
            if har_added >= FLOW_TOP_K:
                break
            step_interfaces = []
            for ref in seq.get("apis") or []:
                intf, _how = resolve_interface(ref, interfaces)
                if intf:
                    step_interfaces.append(intf)
            if len(step_interfaces) < 2:
                continue
            # change_driven 聚焦: HAR 链必须与变更接口有交集
            if change_api_ids and not any(i["id"] in change_api_ids for i in step_interfaces):
                continue
            chain = {
                "id": f"har_{_safe_id(seq.get('source'))}_{i}",
                "name": f"HAR 顺序候选（{seq.get('source')}）",
                "order_source": "har_traffic",
                "steps": [{"api": i.get("id")} for i in step_interfaces],
            }
            write_candidates([chain], out_dir / "flow_candidates")
            resolution = resolve_values(step_interfaces, registry, samples, data_values, db_config)
            _collect_resolution(plan, resolution)
            inference = infer_bindings(step_interfaces, registry, samples, relations,
                                       resolution["resolutions"])
            _precipitate_relations(inference, step_interfaces, relations)
            scenario, entry = build_flow_scenario(
                chain, step_interfaces, registry, odg, inference, data_values, table_meta)
            sid = scenario["scenario_id"]
            draft_path = out_dir / "flow_drafts" / f"{sid}.yaml"
            _write_yaml(draft_path, scenario)
            entry.update({"draft_path": str(draft_path), "status": "draft",
                          "scenario_path": ""})
            plan["chains"].append(entry)
            plan["user_input_required"].extend(entry.get("unresolved") or [])
            har_added += 1
    except Exception as exc:
        plan["warnings"].append(f"HAR 顺序候选生成失败: {exc}")

    # 去重待输入清单（同一 key 只列一次）
    seen: set[str] = set()
    unique_unresolved = []
    for item in plan["user_input_required"]:
        key = str(item.get("key"))
        if key and key not in seen:
            seen.add(key)
            unique_unresolved.append(item)
    plan["user_input_required"] = unique_unresolved

    total = {"bound": 0, "need_review": 0, "user_input_required": 0,
             "value_fingerprint": 0}
    for entry in plan["chains"]:
        for k in total:
            total[k] += int((entry.get("summary") or {}).get(k, 0))
    by_source: dict[str, int] = {}
    by_kind: dict[str, int] = {}
    for entry in plan["chains"]:
        src = str(entry.get("order_source") or "unknown")
        by_source[src] = by_source.get(src, 0) + 1
        for step in entry.get("steps") or []:
            for b in step.get("param_bindings") or []:
                kind = str(b.get("source_kind") or "unknown")
                by_kind[kind] = by_kind.get(kind, 0) + 1
    echo_steps = sum(int(c.get("echo_steps") or 0) for c in plan["chains"])
    plan["cleanup_plan"] = _cleanup_plan(plan, registry, interfaces)
    plan["summary"] = {
        "chains": len(plan["chains"]),
        "drafts": sum(1 for c in plan["chains"] if c.get("status") == "draft"),
        "published": sum(1 for c in plan["chains"] if c.get("status") == "published"),
        # P1-3：歧义接口被阻断发布，进入人工评审
        "needs_review": sum(1 for c in plan["chains"] if c.get("status") == "needs_review"),
        "ambiguous": sum(1 for c in plan["chains"] if c.get("ambiguous")),
        "variants": sum(1 for c in plan["chains"] if c.get("variant_of")),
        "echo_steps": echo_steps,
        **total,
    }
    _violations = plan.get("data_constraint_violations") or []
    plan["metrics"] = {"by_source": by_source, "bindings_by_kind": by_kind,
                       "variants": plan["summary"]["variants"],
                       "data_resolutions": len(plan.get("data_resolutions") or []),
                       "db_data": (plan.get("data_stats") or {}).get("db_query", 0),
                       # R3：造数语义门结果（拒绝值数 / 唯一列弱证据标记数）
                       "constraint_rejected": (plan.get("data_stats") or {}).get(
                           "constraint_rejected", 0),
                       "constraint_flagged": (plan.get("data_stats") or {}).get(
                           "constraint_flagged", 0),
                       "constraint_violations": len(_violations)}
    plan["summary"]["constraint_rejected"] = plan["metrics"]["constraint_rejected"]
    plan["summary"]["constraint_flagged"] = plan["metrics"]["constraint_flagged"]
    if plan.get("data_resolutions"):
        (out_dir / "flow_data_resolutions.json").write_text(
            json.dumps(plan["data_resolutions"], ensure_ascii=False, indent=2),
            encoding="utf-8")
    if _violations:
        (out_dir / "flow_data_constraints.json").write_text(
            json.dumps(_violations, ensure_ascii=False, indent=2), encoding="utf-8")

    try:
        save_relations(Path(relations_file) if relations_file
                       else out_dir / "flow_relations.json", relations)
        plan["summary"]["relations"] = len(relations.get("relations") or [])
    except OSError as exc:
        plan["warnings"].append(f"关系资产写入失败: {exc}")

    # ── P1：试运行与 binding_failed 断点修复（显式 --trial-env 才启用） ──
    if trial_env:
        try:
            from flow_trial import run_trial
            targets = [c for c in plan["chains"] if c.get("draft_path")][:6]
            trial = run_trial(targets, trial_env, Path(__file__).resolve().parents[2],
                              out_dir)
            for chain in targets:
                if chain.get("status") == "published" and chain.get("scenario_path"):
                    src = Path(chain.get("draft_path"))
                    if src.is_file():
                        Path(chain["scenario_path"]).write_text(
                            src.read_text(encoding="utf-8"), encoding="utf-8")
            plan["trial"] = {"scenarios": len(trial.get("scenarios") or []),
                             "rounds_max": trial.get("rounds_max")}
            events.add("trial", "试运行完成", **plan["trial"])
        except Exception as exc:
            plan["warnings"].append(f"试运行失败（已降级）: {exc}")

    (out_dir / "flow_plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "flow_metrics.json").write_text(
        json.dumps({"summary": plan["summary"], **plan["metrics"]},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    if unique_unresolved and not data_file:
        example = out_dir / "flow_data.example.yaml"
        if not example.exists():
            example.write_text(
                yaml.safe_dump({"version": 1, "values": {},
                                "user_input_required": unique_unresolved},
                               allow_unicode=True, sort_keys=False),
                encoding="utf-8")

    events.add("done", "flow 阶段完成", **plan["summary"])
    events.flush()
    log.info("flow: %s", plan["summary"])
    return plan
