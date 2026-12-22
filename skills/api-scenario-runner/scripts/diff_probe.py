#!/usr/bin/env python3
"""diff_probe — Meta JiT 变更即时探测（K4，借鉴 AI 接口测试平台第 5 篇）。

定位：针对**本次 git diff 波及的接口**生成一次性变异探针，用完即弃：
  - 只命中 `change_context.api_references`（变更影响选择的结果），不铺全量；
  - DRS 变更风险分（0–100）只用于**排序与预算**，不写入任何静态 confidence；
  - 探针断言「不得出现 5xx」，命中即视为强捕获（strong catch），未命中者在
    `diff_probe_result.json` 中记为 discarded，不落永久用例库；
  - 命中真实缺陷的探针可经 K2（bug_regression）人工确认后沉淀为回归用例。

两种模式：
  生成：python diff_probe.py --change-context <json> --registry <enriched_registry.json> \
            --output <dir> [--repo <repo> --diff-range <range>] [--max-probes 20]
  汇总：python diff_probe.py --summarize --plan <dir>/diff_probe_plan.json \
            --execution-report <runner>/execution_report.json --output <dir>

安全边界：不做越权/未授权探测（由专项工具负责）；不生成写操作的正常业务数据；
路径参数无法解析的接口直接跳过（禁止臆造 id）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("diff_probe")

_DOMAIN_KEYWORDS = ("pay", "order", "refund", "auth", "permission", "price", "stock", "status")
_SENSITIVE_FIELDS = ("password", "passwd", "secret", "token", "credential", "sign", "private")
_IMMUTABLE_METHODS = ("HEAD", "OPTIONS")
# 探针可接受状态：出现 5xx（未处理异常/服务端崩溃）即视为强捕获
_ACCEPTED_STATUS = [200, 400, 401, 403, 404, 405, 409, 412, 413, 415, 422, 429]


def _short_hash(*parts: Any, n: int = 8) -> str:
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:n]


def _load_json(path: str | Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _is_sensitive(name: str) -> bool:
    low = (name or "").lower()
    return any(k in low for k in _SENSITIVE_FIELDS)


def _field_kind(type_str: str) -> str:
    t = (type_str or "").lower()
    if "boolean" in t or t == "bool":
        return "bool"
    if any(k in t for k in ("int", "long", "short", "double", "float", "bigdecimal")):
        return "number"
    return "string"


def _default_value(kind: str) -> Any:
    return {"number": 1, "bool": True}.get(kind, "test_value")


def _mutation(kind: str) -> tuple[str, Any]:
    if kind == "number":
        return "out_of_range", -1
    if kind == "bool":
        return "type_mismatch", "not_a_boolean"
    return "invalid_enum", "__invalid_enum__"


def changed_line_stats(repo: str | None, diff_range: str | None) -> tuple[int, int]:
    """变更行数（added, removed）；不可用返回 (0, 0)，不阻断。"""
    if not repo or not diff_range:
        return 0, 0
    # L3：range 先过语法校验，避免以 '-' 开头的值被 git 当成选项
    raw_range = str(diff_range).strip()
    if not raw_range or raw_range.startswith("-") or re.search(r"[\s\x00]", raw_range):
        return 0, 0
    try:
        out = subprocess.run(
            ["git", "-C", repo, "diff", "--numstat", raw_range],
            capture_output=True, text=True, timeout=30, check=False,
        )
        added = removed = 0
        for line in (out.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                added += int(parts[0])
                removed += int(parts[1])
        return added, removed
    except (OSError, subprocess.SubprocessError):
        return 0, 0


def compute_drs(changed_files: list[str], targets: list[str], added: int,
                removed: int, indirect: int) -> dict:
    """DRS 变更风险分：高危域 + 波及接口数 + 变更文件数 + 改动行数 + 间接传播。"""
    haystack = " ".join([str(f).lower() for f in changed_files] +
                        [str(t).lower() for t in targets])
    hit_keywords = sorted({k for k in _DOMAIN_KEYWORDS if k in haystack})
    line_count = added + removed
    score = 0
    if hit_keywords:
        score += 25
    score += min(30, len(targets) * 5)
    score += min(20, len(changed_files) * 4)
    score += min(15, line_count // 20)
    if indirect > 0:
        score += 10
    score = min(100, score)
    level = "high" if score >= 60 else ("medium" if score >= 30 else "low")
    return {
        "score": score,
        "level": level,
        "factors": {
            "high_risk_domains": hit_keywords,
            "target_apis": len(targets),
            "changed_files": len(changed_files),
            "changed_lines": line_count,
            "indirect_affected": indirect,
        },
        "note": "DRS 仅用于探针优先级与预算，不是置信度，不写入静态 confidence",
    }


def _target_ids(change_context: dict) -> tuple[list[str], int]:
    raw = change_context.get("api_references") or []
    ids: list[str] = []
    for item in raw:
        if isinstance(item, dict):
            value = item.get("id") or item.get("api_id")
        else:
            value = item
        if value and value not in ids:
            ids.append(str(value))
    sources = change_context.get("api_references_with_source") or []
    indirect = sum(1 for s in sources
                   if isinstance(s, dict) and s.get("source") not in (None, "direct"))
    return ids, indirect


def _probe_requests(intf: dict) -> tuple[list[dict], str | None]:
    """为一个接口生成探针请求体；不可探测时返回 (空, 跳过原因)。"""
    method = str(intf.get("method") or "GET").upper()
    if method in _IMMUTABLE_METHODS:
        return [], "immutable_method"
    if intf.get("request", {}).get("path_params"):
        # 禁止臆造路径 id（项目既有反模式），缺前置数据的接口不探
        return [], "path_params_unresolved"
    req = intf.get("request") or {}
    fields = [f for f in (req.get("body_fields") or req.get("fields") or [])
              if isinstance(f, dict) and not f.get("ignored")
              and not _is_sensitive(str(f.get("json_name") or f.get("name")))]
    in_body = bool(fields) and method in ("POST", "PUT", "PATCH")
    if not in_body:
        fields = [f for f in (req.get("query_params") or []) if isinstance(f, dict)
                  and not _is_sensitive(str(f.get("name")))]
    if not fields:
        return [], "no_mutable_params"

    probes: list[dict] = []
    for f in sorted(fields, key=lambda x: str(x.get("json_name") or x.get("name")))[:2]:
        name = str(f.get("json_name") or f.get("name"))
        kind = _field_kind(str(f.get("type") or ""))
        base = {str(x.get("json_name") or x.get("name")): _default_value(_field_kind(str(x.get("type") or "")))
                for x in fields[:8]}
        mutation, bad = _mutation(kind)
        if in_body:
            body = dict(base)
            body[name] = bad
            probes.append({"mutation": mutation, "field": name, "body": body, "query": {}})
        else:
            query = dict(base)
            query[name] = bad
            probes.append({"mutation": mutation, "field": name, "body": None, "query": query})
    return probes, None


def _build_scenario(intf: dict, probe: dict, drs: dict) -> dict:
    api_id = str(intf.get("id"))
    path = str(intf.get("full_path") or intf.get("path") or "/")
    sid = f"scenario_diff_probe_{_short_hash(api_id, probe['mutation'], probe['field'])}"
    request: dict[str, Any] = {"headers": {"Content-Type": "application/json"}}
    if probe.get("query"):
        request["query"] = probe["query"]
    if probe.get("body") is not None:
        request["body"] = probe["body"]
    return {
        "scenario_id": sid,
        "scenario_type": "negative",
        "description": f"Meta JiT 变更探针 — {probe['mutation']} on {probe['field']} "
                       f"({intf.get('method')} {path}, DRS {drs['score']}/{drs['level']})",
        "priority": "P0" if drs["level"] == "high" else "P1",
        "ephemeral": True,
        "tags": ["diff_probe", "ephemeral", probe["mutation"]],
        "on_failure": "continue",
        "evidence_state": "not_run",
        "steps": [{
            "name": f"{sid}_step",
            "method": str(intf.get("method") or "GET").upper(),
            "path": path,
            "_api_id": api_id,
            "description": f"变更面变异: {probe['field']} → {probe['mutation']}",
            "request": request,
            "assertions": {"status_code": {"operator": "in", "expected": _ACCEPTED_STATUS}},
            "evidence_kind": "fact",
            "risk_level": "P0" if drs["level"] == "high" else "P1",
            "validation_method": "变更面变异探针：仅用于捕获 5xx/未处理异常，命中后需人工复核",
            "close_condition": "该探针不再返回 5xx，且缺陷单关闭",
            "tags": ["diff_probe", "ephemeral", probe["mutation"]],
        }],
    }


def generate(change_context: dict, registry: dict, output: str,
             max_probes: int = 20, repo: str | None = None,
             diff_range: str | None = None) -> dict:
    out_dir = Path(output)
    sc_dir = out_dir / "scenarios" / "diff_probe"
    sc_dir.mkdir(parents=True, exist_ok=True)

    changed_files = [str(f) for f in (change_context.get("changed_files") or [])]
    target_ids, indirect = _target_ids(change_context)
    added, removed = changed_line_stats(repo, diff_range)
    drs = compute_drs(changed_files, target_ids, added, removed, indirect)

    index = {str(i.get("id")): i for i in (registry.get("interfaces") or [])
             if isinstance(i, dict) and i.get("id")}
    plan: dict[str, Any] = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "mode": "generate",
        "drs": drs,
        "changed_files": changed_files,
        "target_apis": target_ids,
        "field_scope": "interface_level",
        "field_scope_note": "未解析 Java diff 到字段级，按变更接口的可变入参抽样，不宣称字段级覆盖",
        "max_probes": max_probes,
        "probes": [],
        "skipped": [],
    }

    budget = max(0, int(max_probes))
    for api_id in target_ids:
        if budget <= 0:
            break
        intf = index.get(api_id)
        if not intf:
            plan["skipped"].append({"api_id": api_id, "reason": "registry_missing"})
            continue
        probes, reason = _probe_requests(intf)
        if reason:
            plan["skipped"].append({"api_id": api_id, "reason": reason})
            continue
        for probe in probes:
            if budget <= 0:
                break
            scenario = _build_scenario(intf, probe, drs)
            fp = sc_dir / f"{scenario['scenario_id']}.yaml"
            with open(fp, "w", encoding="utf-8") as f:
                yaml.safe_dump(scenario, f, allow_unicode=True, sort_keys=False)
            plan["probes"].append({
                "scenario_id": scenario["scenario_id"],
                "api_id": api_id,
                "method": scenario["steps"][0]["method"],
                "path": scenario["steps"][0]["path"],
                "mutation": probe["mutation"],
                "field": probe["field"],
                "priority": scenario["priority"],
                "file": str(fp),
            })
            budget -= 1

    with open(out_dir / "diff_probe_plan.json", "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=2)
    log.info("diff_probe: DRS %s/%s, 探针 %d, 跳过 %d → %s",
             drs["score"], drs["level"], len(plan["probes"]), len(plan["skipped"]), out_dir)
    return plan


def summarize(plan_path: str, execution_report: str, output: str) -> dict:
    plan = _load_json(plan_path)
    report = _load_json(execution_report)
    status_by_id = {s.get("scenario_id"): s.get("status")
                    for s in (report.get("scenarios") or [])}
    caught, discarded, not_run = [], [], []
    for p in plan.get("probes") or []:
        status = status_by_id.get(p["scenario_id"])
        item = {**p, "status": status}
        if status == "defect_found":
            caught.append(item)
        elif status is None:
            not_run.append(item)
        else:
            discarded.append(item)
    result = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "mode": "summarize",
        "drs": plan.get("drs"),
        "probe_count": len(plan.get("probes") or []),
        "caught_count": len(caught),
        "discarded_count": len(discarded),
        "not_run_count": len(not_run),
        "caught": caught,
        "discarded_scenario_ids": [d["scenario_id"] for d in discarded],
        "note": "探针用完即弃：仅 caught（real_bug）建议经 K2 人工确认后沉淀为回归用例",
    }
    out_dir = Path(output)
    out_dir.mkdir(parents=True, exist_ok=True)
    with open(out_dir / "diff_probe_result.json", "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    log.info("diff_probe summarize: 探针 %d / 捕获 %d / 丢弃 %d",
             result["probe_count"], result["caught_count"], result["discarded_count"])
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Meta JiT 变更即时探测（K4）")
    ap.add_argument("--change-context", help="analyzer change_context.json")
    ap.add_argument("--registry", help="enriched_registry.json / api_registry.json")
    ap.add_argument("--output", required=True, help="输出目录")
    ap.add_argument("--max-probes", type=int, default=20, help="探针总数上限（默认 20）")
    ap.add_argument("--repo", default=None, help="仓库路径（用于统计变更行数，可选）")
    ap.add_argument("--diff-range", default=None, help="git diff 范围（如 main...feature）")
    ap.add_argument("--summarize", action="store_true", help="汇总模式：统计捕获/丢弃")
    ap.add_argument("--plan", default=None, help="汇总模式：diff_probe_plan.json")
    ap.add_argument("--execution-report", default=None, help="汇总模式：execution_report.json")
    args = ap.parse_args(argv)

    if args.summarize:
        if not args.plan or not args.execution_report:
            log.error("--summarize 需要 --plan 与 --execution-report")
            return 2
        try:
            summarize(args.plan, args.execution_report, args.output)
        except (OSError, ValueError) as exc:
            log.warning("diff_probe summarize 失败（不阻断）: %s", exc)
            return 1
        return 0

    if not args.change_context or not args.registry:
        log.error("生成模式需要 --change-context 与 --registry")
        return 2
    try:
        change_context = _load_json(args.change_context)
        registry = _load_json(args.registry)
    except (OSError, ValueError) as exc:
        log.error("读取输入失败: %s", exc)
        return 2
    generate(change_context, registry, args.output, max_probes=args.max_probes,
             repo=args.repo, diff_range=args.diff_range)
    return 0


if __name__ == "__main__":
    sys.exit(main())
