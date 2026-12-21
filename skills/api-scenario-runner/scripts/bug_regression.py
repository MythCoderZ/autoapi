#!/usr/bin/env python3
"""bug_regression — 缺陷确认 → 回归用例反哺（K2，借鉴 AI 接口测试平台第 5 篇）。

定位：只读输入 + 显式生成两段式。
  1. 未提供 `--confirmed-bugs` 时：只输出候选清单（bug_regression_candidates.json/md），
     不生成任何用例，避免把「机器猜测」固化成回归资产。
  2. 提供人工确认清单时：仅把 `decision=confirmed` 的 real_bug 转为永久 regression 场景。

关键约束（不可违反）：
  - 断言取**失败时的期望**（场景声明的断言 / 报告里的 expected），绝不取实际观测值，
    否则等于把 Bug 固化成期望。
  - 脱敏占位（`***redacted(...)`）字段一律剔除，并记入 needs_manual_fill，不静默发请求。
  - 默认不接入主流水线：由 engine_runner `--bug-regression` 显式开启。

用法：
  python bug_regression.py --execution-report <execution_report.json> --output <dir> \
      [--report-dir <逐场景报告目录>] [--scenario-dir <场景目录>] [--confirmed-bugs <json>]
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import re
import sys
from pathlib import Path
from typing import Any

import yaml

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("bug_regression")

_REDACTED_RE = re.compile(r"\*\*\*redacted")
_UNRESOLVED_RE = re.compile(r"\$\{|(?<!\{)\{[A-Za-z_][A-Za-z0-9_]*\}(?!\})")
_SENSITIVE_HEADERS = {"authorization", "cookie", "set-cookie", "x-token", "token"}
_CONFIRM_DECISIONS = {"confirmed", "accept", "accepted", "true", "yes"}


def _load_json(path: str | Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _short_hash(*parts: Any, n: int = 8) -> str:
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:n]


def _iter_candidates(report: dict) -> list[dict]:
    """从失败明细中筛出 real_bug 候选（环境/脚本问题不进入反哺）。"""
    items: list[dict] = []
    for f in report.get("failure_summaries") or []:
        cat = (f.get("failure_classification") or {}).get("category")
        if cat != "real_bug":
            continue
        items.append({
            "candidate_id": _short_hash(f.get("scenario_id"), f.get("step_name"),
                                        f.get("method"), f.get("path")),
            "scenario_id": f.get("scenario_id"),
            "step_name": f.get("step_name"),
            "api_id": f.get("api_id"),
            "method": f.get("method"),
            "path": f.get("path"),
            "status_code": (f.get("http_response") or {}).get("status_code"),
            "evidence": (f.get("failure_classification") or {}).get("evidence") or [],
        })
    return items


def _load_confirmations(path: str | None) -> dict[tuple, dict]:
    if not path:
        return {}
    data = _load_json(path)
    entries = data.get("bugs") if isinstance(data, dict) else data
    confirmed: dict[tuple, dict] = {}
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        decision = str(e.get("decision", "")).strip().lower()
        if decision not in _CONFIRM_DECISIONS:
            continue
        key = (e.get("scenario_id"), e.get("step_name"))
        if key[0] and key[1]:
            confirmed[key] = e
    return confirmed


def _find_scenario(scenario_dir: str | None, scenario_id: str) -> tuple[dict | None, Path | None]:
    """在场景目录中按 scenario_id 找回源场景（缺失时返回 None，不阻断）。"""
    if not scenario_dir:
        return None, None
    root = Path(scenario_dir)
    if root.is_file():
        files = [root]
    elif root.is_dir():
        files = list(root.rglob("*.yaml")) + list(root.rglob("*.yml"))
    else:
        return None, None
    for fp in files:
        try:
            with open(fp, encoding="utf-8-sig") as f:
                sc = yaml.safe_load(f)
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(sc, dict) and sc.get("scenario_id") == scenario_id:
            return sc, fp
    return None, None


def _source_step(source_scenario: dict | None, step_name: str) -> dict:
    for s in (source_scenario or {}).get("steps") or []:
        if s.get("name") == step_name:
            return s
    return {}


def _report_step(report_dir: str | None, scenario_id: str, step_name: str) -> dict:
    if not report_dir:
        return {}
    fp = Path(report_dir) / f"{scenario_id}_report.json"
    if not fp.is_file():
        return {}
    try:
        report = _load_json(fp)
    except (OSError, ValueError):
        return {}
    for s in report.get("steps") or []:
        if s.get("name") == step_name:
            return s
    return {}


def _clean_value(value: Any, manual: list[str], key: str) -> Any:
    """剔除脱敏占位与未解析变量，并把需要人工补齐的字段留痕。"""
    if isinstance(value, str):
        if _REDACTED_RE.search(value):
            manual.append(key)
            return None
        if _UNRESOLVED_RE.search(value):
            manual.append(key)
            return None
        return value
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            cleaned = _clean_value(v, manual, f"{key}.{k}" if key else str(k))
            if cleaned is not None:
                out[k] = cleaned
        return out
    if isinstance(value, list):
        out = [_clean_value(v, manual, f"{key}[]") for v in value]
        return [v for v in out if v is not None]
    return value


def _expected_status(source_step: dict, report_step: dict) -> Any:
    """取「期望」，绝不取实际观测。"""
    assertions = source_step.get("assertions") or {}
    exp = assertions.get("status_code")
    if exp is not None:
        return exp
    if source_step.get("expected_status") is not None:
        return source_step["expected_status"]
    for a in report_step.get("assertions") or []:
        if a.get("type") == "status_code" and not a.get("passed", True):
            expected = a.get("expected")
            if expected is not None:
                return expected
    return None


def _build_assertions(source_step: dict, report_step: dict) -> dict:
    assertions: dict[str, Any] = {}
    expected = _expected_status(source_step, report_step)
    if expected is not None:
        assertions["status_code"] = expected
    kept = []
    for jp in (source_step.get("assertions") or {}).get("jsonpath") or []:
        if not isinstance(jp, dict):
            continue
        if jp.get("operator") not in ("eq", "ne", "in", "exists", "not_exists", "contains", "regex"):
            continue
        if _REDACTED_RE.search(str(jp.get("expected", ""))):
            continue
        kept.append(jp)
    if kept:
        assertions["jsonpath"] = kept
    return assertions


def _build_scenario(cand: dict, confirmed: dict, source_scenario: dict | None,
                    source_step: dict, report_step: dict) -> tuple[dict, list[str]]:
    manual: list[str] = []
    req = source_step.get("request") or {}
    headers: dict = {}
    for k, v in (req.get("headers") or {}).items():
        if str(k).lower() in _SENSITIVE_HEADERS:
            manual.append(f"request.headers.{k}")
            continue
        headers[k] = v
    headers = _clean_value(headers, manual, "request.headers") or {}
    query = _clean_value(req.get("query") or {}, manual, "request.query") or {}
    body = _clean_value(req.get("body"), manual, "request.body")
    # 请求上下文缺失时退回失败明细里的脱敏快照（同样剔除占位）
    if not req:
        snap = report_step.get("request_body")
        body = _clean_value(snap, manual, "request.body") if snap is not None else None
        snap_q = report_step.get("request_query") or {}
        query = _clean_value(snap_q, manual, "request.query") or {}

    path = source_step.get("path") or cand.get("path") or "/"
    if _UNRESOLVED_RE.search(str(path)):
        snapshot_path = cand.get("path")
        if snapshot_path and not _UNRESOLVED_RE.search(str(snapshot_path)):
            # 模板路径未解析：退回失败现场的具体路径，并显式留痕（数据可能已变化）
            path = snapshot_path
            manual.append("path(已用失败现场具体路径，需确认数据仍存在)")
        else:
            manual.append("path")

    assertions = _build_assertions(source_step, report_step)
    scenario_id = f"regression_bug_{cand['candidate_id']}"
    priority = (confirmed.get("priority") or (source_scenario or {}).get("priority")
                or (report_step.get("risk_level") if report_step.get("risk_level") in ("P0", "P1", "P2") else None)
                or "P1")
    step: dict[str, Any] = {
        "name": f"{scenario_id}_step",
        "method": (cand.get("method") or source_step.get("method") or "GET").upper(),
        "path": path,
        "_api_id": cand.get("api_id") or source_step.get("_api_id") or "",
        "description": f"缺陷反哺：复现 {cand.get('scenario_id')} / {cand.get('step_name')}",
        "evidence_kind": "fact",
        "request": {
            "headers": headers or {"Content-Type": "application/json"},
            **({"query": query} if query else {}),
            **({"body": body} if body is not None else {}),
        },
        "assertions": assertions,
        "validation_method": "按缺陷现场复放请求，断言契约期望（status/jsonpath）成立，即视为该缺陷未回归",
        "close_condition": "该用例连续通过，且缺陷单已关闭",
        "tags": ["regression", "bug_derived"],
    }
    if source_step.get("auth_ref"):
        step["auth_ref"] = source_step["auth_ref"]
    if manual:
        step["needs_manual_fill"] = sorted(set(manual))

    scenario: dict[str, Any] = {
        "scenario_id": scenario_id,
        "scenario_type": "regression",
        "description": f"缺陷反哺回归 — {step['method']} {path}（来源 {cand.get('scenario_id')}:{cand.get('step_name')}）",
        "priority": priority,
        "tags": ["regression", "bug_derived"],
        "source": f"bug:{cand.get('scenario_id')}:{cand.get('step_name')}",
        "evidence_state": "not_run",
        "on_failure": "abort",
        "steps": [step],
    }
    if confirmed.get("ticket"):
        scenario["bug_ticket"] = confirmed["ticket"]
    # 复用源场景的鉴权与变量，避免新用例无法登录
    for key in ("roles", "variables", "owner", "self_heal", "setup", "teardown"):
        if source_scenario and source_scenario.get(key):
            scenario[key] = source_scenario[key]
    return scenario, sorted(set(manual))


def _render_markdown(payload: dict) -> str:
    lines = ["# 缺陷反哺回归用例报告\n"]
    lines.append(f"- 生成时间: {payload['generated_at']}")
    lines.append(f"- 模式: {payload['mode']}")
    lines.append(f"- real_bug 候选数: {len(payload['candidates'])}")
    lines.append(f"- 已确认: {len(payload['generated'])}, 跳过: {payload['skipped_count']}\n")
    if payload["mode"] == "candidates_only":
        lines.append("> 未提供 `--confirmed-bugs`：仅列候选，未生成任何用例。")
        lines.append("> 确认后把 `decision` 改为 `confirmed` 再执行一次即可生成。\n")
    for c in payload["candidates"]:
        lines.append(f"## {c['candidate_id']} {c['method']} {c['path']} (status={c['status_code']})")
        lines.append(f"- 来源: `{c['scenario_id']}` / `{c['step_name']}`")
        for ev in c["evidence"][:3]:
            lines.append(f"- 证据: {ev}")
        lines.append("")
    if payload["generated"]:
        lines.append("\n## 已生成用例")
        for g in payload["generated"]:
            lines.append(f"- `{g['scenario_id']}` ← {g['source']}"
                         + (f"（需人工补齐: {', '.join(g['needs_manual_fill'])}）"
                            if g["needs_manual_fill"] else ""))
    if payload["skipped"]:
        lines.append("\n## 跳过")
        for s in payload["skipped"]:
            lines.append(f"- {s['scenario_id']} / {s['step_name']}: {s['reason']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="缺陷确认 → 回归用例反哺（K2）")
    ap.add_argument("--execution-report", required=True, help="execution_report.json")
    ap.add_argument("--output", required=True, help="输出目录")
    ap.add_argument("--report-dir", default=None, help="逐场景 {scenario_id}_report.json 所在目录")
    ap.add_argument("--scenario-dir", default=None, help="源场景目录（复用 roles/variables 与声明断言）")
    ap.add_argument("--confirmed-bugs", default=None, help="人工确认清单 JSON")
    args = ap.parse_args(argv)

    try:
        report = _load_json(args.execution_report)
    except (OSError, ValueError) as exc:
        log.error("读取 execution_report 失败: %s", exc)
        return 2

    candidates = _iter_candidates(report)
    confirmed = _load_confirmations(args.confirmed_bugs)
    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)

    payload: dict[str, Any] = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "mode": "candidates_only" if not args.confirmed_bugs else "generate",
        "candidates": candidates,
        "generated": [],
        "skipped": [],
        "skipped_count": 0,
    }

    if args.confirmed_bugs:
        sc_dir = out_dir / "scenarios" / "regression"
        for cand in candidates:
            key = (cand["scenario_id"], cand["step_name"])
            conf = confirmed.get(key)
            if not conf:
                payload["skipped"].append({
                    "scenario_id": cand["scenario_id"], "step_name": cand["step_name"],
                    "reason": "未在确认清单中标记 confirmed（不生成用例）",
                })
                continue
            source_scenario, _ = _find_scenario(args.scenario_dir, cand["scenario_id"])
            source_step = _source_step(source_scenario, cand["step_name"])
            report_step = _report_step(args.report_dir, cand["scenario_id"], cand["step_name"])
            scenario, manual = _build_scenario(cand, conf, source_scenario, source_step, report_step)
            if not scenario["steps"][0]["assertions"]:
                payload["skipped"].append({
                    "scenario_id": cand["scenario_id"], "step_name": cand["step_name"],
                    "reason": "取不到契约期望（无声明断言/无 expected），拒绝用实际观测值造断言",
                })
                continue
            sc_dir.mkdir(parents=True, exist_ok=True)
            fp = sc_dir / f"{scenario['scenario_id']}.yaml"
            with open(fp, "w", encoding="utf-8") as f:
                yaml.safe_dump(scenario, f, allow_unicode=True, sort_keys=False)
            payload["generated"].append({
                "scenario_id": scenario["scenario_id"],
                "source": scenario["source"],
                "path": str(fp),
                "needs_manual_fill": manual,
            })

    payload["skipped_count"] = len(payload["skipped"])
    with open(out_dir / "bug_regression_report.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    with open(out_dir / "bug_regression_report.md", "w", encoding="utf-8") as f:
        f.write(_render_markdown(payload))
    log.info("bug_regression: 候选 %d / 生成 %d / 跳过 %d → %s",
             len(candidates), len(payload["generated"]), payload["skipped_count"], out_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
