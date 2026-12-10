#!/usr/bin/env python3
"""flow_assets — 流程资产（flow_chains.yaml / flow_plan.json）只读盘点与人工确认。

阶段 C：把「草稿 → 待确认 → 已发布」的流程资产盘点做成显式 CLI，默认只读；
只有 ``confirm`` 子命令会写回 flow_chains.yaml（且保留原注释与格式）。

用法:
    python flow_assets.py list   [--chains flow_chains.yaml] [--plan flow_plan.json] [--json]
    python flow_assets.py stats  [--chains flow_chains.yaml] [--plan flow_plan.json] [--json]
    python flow_assets.py confirm <chain_id> [--chains flow_chains.yaml] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from flow_chain import load_flow_chains

# 与 flow_stage 输出保持一致的候选计划位置
_PLAN_CANDIDATES = (
    ("pipeline_output", "modeler", "flow_plan.json"),
    ("flow_plan.json",),
)

_ID_LINE_RE = re.compile(r"^(\s*)-\s*id:\s*[\"']?([^\"'\s#]+)[\"']?\s*(?:#.*)?$")
_CONFIRMED_RE = re.compile(r"^(\s*)confirmed:\s*(\S+)(.*)$")


def _find_plan(chains_path: str, plan_path: str | None) -> str | None:
    """定位 flow_plan.json：显式参数优先，其次链文件目录 / 当前目录。"""
    candidates: list[Path] = []
    if plan_path:
        candidates.append(Path(plan_path))
    for base in (Path(chains_path).resolve().parent, Path.cwd()):
        for parts in _PLAN_CANDIDATES:
            candidates.append(base.joinpath(*parts))
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def _load_plan(plan_path: str | None) -> list[dict]:
    if not plan_path or not Path(plan_path).is_file():
        return []
    try:
        data = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    chains = data.get("chains") if isinstance(data, dict) else None
    return [c for c in chains if isinstance(c, dict)] if isinstance(chains, list) else []


def build_report(chains: list[dict], plan_chains: list[dict]) -> dict[str, Any]:
    """合并人工声明链与上次 flow_plan 的运行状态，输出盘点结果。"""
    by_chain: dict[str, dict] = {}
    for entry in plan_chains:
        if entry.get("variant_of"):
            continue  # 变体不参与链级发布率统计
        cid = str(entry.get("chain_id") or "")
        if cid and cid not in by_chain:
            by_chain[cid] = entry

    rows: list[dict] = []
    for chain in chains:
        cid = str(chain.get("id"))
        plan = by_chain.get(cid) or {}
        plan_status = plan.get("status")
        status = plan_status or ("confirmed" if chain.get("confirmed") else "unconfirmed")
        rows.append({
            "id": cid,
            "name": chain.get("name") or cid,
            "confirmed": bool(chain.get("confirmed")),
            "steps": len(chain.get("steps") or []),
            "status": status,
            "plan_status": plan_status,
            "published": status == "published",
            "needs_review": status == "needs_review",
            "scenario_path": plan.get("scenario_path") or "",
        })

    total = len(rows)
    published = sum(1 for r in rows if r["published"])
    confirmed = sum(1 for r in rows if r["confirmed"] or r["published"])
    return {
        "total": total,
        "confirmed": confirmed,
        "published": published,
        "drafts": sum(1 for r in rows if not r["published"]),
        "needs_review": sum(1 for r in rows if r["needs_review"]),
        "confirm_rate": round(confirmed / total, 4) if total else 0.0,
        "publish_rate": round(published / total, 4) if total else 0.0,
        "chains": rows,
    }


def confirm_chain_text(text: str, chain_id: str) -> tuple[str, str]:
    """在 flow_chains.yaml 原文中把指定链标记为 confirmed。

    采用行级编辑以保留注释与排版；返回 (新文本, 结果)：
      - updated / already_confirmed / not_found
    """
    lines = text.splitlines(keepends=True)
    target_idx: int | None = None
    indent = ""
    for idx, line in enumerate(lines):
        m = _ID_LINE_RE.match(line.rstrip("\r\n"))
        if not m or m.group(2) != chain_id:
            continue
        if target_idx is not None:
            return text, "duplicate"
        target_idx, indent = idx, m.group(1)
    if target_idx is None:
        return text, "not_found"

    block_end = len(lines)
    for j in range(target_idx + 1, len(lines)):
        m = _ID_LINE_RE.match(lines[j].rstrip("\r\n"))
        if m and len(m.group(1)) <= len(indent):
            block_end = j
            break

    for j in range(target_idx + 1, block_end):
        m = _CONFIRMED_RE.match(lines[j].rstrip("\r\n"))
        if not m:
            continue
        if m.group(2).strip().lower() == "true":
            return text, "already_confirmed"
        newline = "\r\n" if lines[j].endswith("\r\n") else "\n"
        lines[j] = f"{m.group(1)}confirmed: true{m.group(3)}{newline}"
        return "".join(lines), "updated"

    if not lines[target_idx].endswith(("\n", "\r")):
        lines[target_idx] += "\n"
    newline = "\r\n" if "\r\n" in lines[target_idx] else "\n"
    lines.insert(target_idx + 1, f"{indent}  confirmed: true{newline}")
    return "".join(lines), "updated"


def confirm_chain(chains_path: str, chain_id: str, dry_run: bool = False) -> dict[str, Any]:
    """把指定链写回 confirmed: true（只改这一行，不动其他内容）。"""
    path = Path(chains_path)
    if not path.is_file():
        return {"chain_id": chain_id, "result": "chains_file_missing", "path": str(path)}
    text = path.read_text(encoding="utf-8")
    new_text, result = confirm_chain_text(text, chain_id)
    if result == "updated" and not dry_run:
        path.write_text(new_text, encoding="utf-8")
    return {
        "chain_id": chain_id,
        "result": result,
        "dry_run": dry_run,
        "path": str(path),
        "written": result == "updated" and not dry_run,
    }


def _print_report(report: dict[str, Any]) -> None:
    print(f"流程资产: {report['total']} 条链 | 已确认 {report['confirmed']} | "
          f"已发布 {report['published']} | 待评审 {report['needs_review']} | "
          f"发布率 {report['publish_rate']:.1%}")
    for r in report["chains"]:
        mark = "✓" if r["confirmed"] else "·"
        published = "published" if r["published"] else r["status"]
        print(f"  {mark} {r['id']:<28} [{published}] {r['steps']} 步  {r['name']}")


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--chains", default="flow_chains.yaml", help="flow_chains.yaml 路径")
    p.add_argument("--plan", default=None, help="flow_plan.json 路径（默认自动发现）")
    p.add_argument("--json", action="store_true", help="输出 JSON")


def _cmd_list(args: argparse.Namespace) -> int:
    chains = load_flow_chains(args.chains)
    if not chains:
        print(f"未找到可用链: {args.chains}", file=sys.stderr)
        return 2
    report = build_report(chains, _load_plan(_find_plan(args.chains, args.plan)))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_report(report)
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    chains = load_flow_chains(args.chains)
    report = build_report(chains, _load_plan(_find_plan(args.chains, args.plan)))
    summary = {k: report[k] for k in
               ("total", "confirmed", "published", "drafts", "needs_review",
                "confirm_rate", "publish_rate")}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _cmd_confirm(args: argparse.Namespace) -> int:
    result = confirm_chain(args.chains, args.chain_id, dry_run=args.dry_run)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["result"] in ("updated", "already_confirmed") else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="流程资产盘点与人工确认（默认只读）")
    sub = ap.add_subparsers(dest="cmd")

    p_list = sub.add_parser("list", help="列出链状态与发布率")
    _add_common(p_list)
    p_list.set_defaults(func=_cmd_list)

    p_stats = sub.add_parser("stats", help="输出统计摘要")
    _add_common(p_stats)
    p_stats.set_defaults(func=_cmd_stats)

    p_confirm = sub.add_parser("confirm", help="将指定链标记为 confirmed")
    p_confirm.add_argument("chain_id")
    p_confirm.add_argument("--chains", default="flow_chains.yaml")
    p_confirm.add_argument("--dry-run", action="store_true", help="只预览不写回")
    p_confirm.set_defaults(func=_cmd_confirm)

    args = ap.parse_args(argv)
    if not getattr(args, "func", None):
        args.cmd = "list"
        args.chains, args.plan, args.json = "flow_chains.yaml", None, False
        return _cmd_list(args)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
