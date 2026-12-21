#!/usr/bin/env python3
"""flow_metrics — 业务流程候选链路的统一统计口径（快照 / 指标 / 回归对比）。

为什么需要它：
    同一份 api_flows.md，按"总链路"或"仅 basis=table"统计会得到不同数字，
    导致"准确率提升"无法证伪。本脚本把统计口径固定下来，并支持：
      1. 测量已有产物（api_flows.md）；
      2. 把 api_registry.json 压成小体量快照 fixture（离线可重放）；
      3. 重放快照生成链路，与基线指标对比，可接入 CI 门禁。

用法:
    # 1) 测量一批 detector 产物
    python flow_metrics.py --root out/verify_doc --output out/flow_metrics.json

    # 2) 生成快照 fixture
    python flow_metrics.py --snapshot <detector_out_dir> \
        --snapshot-out tests/fixtures/RuoYi-Vue/flow_snapshot.json

    # 3) 重放快照（不需要源码）
    python flow_metrics.py --replay tests/fixtures/RuoYi-Vue/flow_snapshot.json

    # 4) 与基线对比，链路数下降超过 5% 时退出码 3
    python flow_metrics.py --replay <snapshot.json> --baseline <metrics.json> \
        --fail-on-regression 5
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

DETECTOR_SCRIPTS = Path(__file__).resolve().parent


# ── api_flows.md 解析 ───────────────────────────────────────────────

_RE_INTERFACES = re.compile(r"接口总数\*\*:\s*(\d+)")
_RE_CHAINS = re.compile(r"候选流程链路\*\*:\s*(\d+)")
_RE_BASIS = re.compile(r"证据分布\*\*:\s*(.+)")


def metrics_from_markdown(md_path: Path) -> dict:
    """从 api_flows.md 解析出与 basis / 链长 / 置信度相关的指标。"""
    text = md_path.read_text(encoding="utf-8")
    interfaces = int(_RE_INTERFACES.search(text).group(1)) if _RE_INTERFACES.search(text) else 0
    chains_header = int(_RE_CHAINS.search(text).group(1)) if _RE_CHAINS.search(text) else 0

    by_basis_header: dict[str, int] = {}
    m = _RE_BASIS.search(text)
    if m:
        for part in m.group(1).split("/"):
            part = part.strip()
            if not part or " " not in part:
                continue
            label, count = part.rsplit(" ", 1)
            try:
                by_basis_header[_basis_key(label)] = int(count)
            except ValueError:
                continue

    by_length: dict[str, int] = {}
    by_confidence: dict[str, int] = {}
    by_basis_inferred: dict[str, int] = {}
    # P0-5：默认先初始化，避免 api_flows.md 无「#### 流程」块时
    # 下方 by_basis.get(...) 触发 UnboundLocalError 导致 measure_root 崩溃。
    by_basis: dict[str, int] = {}
    chain_count = 0
    lifecycle_pairs = 0
    exec_verified = 0
    current_steps = 0
    current_basis = ""
    in_chain = False

    def _close_chain() -> None:
        nonlocal chain_count, current_steps, current_basis
        if not in_chain:
            return
        key = str(current_steps) if current_steps > 0 else "unknown"
        by_length[key] = by_length.get(key, 0) + 1
        basis = current_basis or "table"
        by_basis_inferred[basis] = by_basis_inferred.get(basis, 0) + 1
        chain_count += 1
        current_steps = 0
        current_basis = ""

    for line in text.splitlines():
        if line.startswith("#### 流程"):
            _close_chain()
            in_chain = True
            continue
        if line.startswith("### ") or line.startswith("## "):
            _close_chain()
            in_chain = False
            continue
        if not in_chain:
            continue
        if line.startswith("> 置信度:"):
            lm = re.search(r"\*\*(高|中|低)\*\*", line)
            if lm:
                label = {"高": "high", "中": "medium", "低": "low"}[lm.group(1)]
                by_confidence[label] = by_confidence.get(label, 0) + 1
            current_basis = _infer_basis(line) or current_basis
        elif line.startswith("> ♻️"):
            lifecycle_pairs += 1
        elif line.startswith("> ✅ 已通过执行反馈"):
            exec_verified += 1
        elif line.startswith("> "):
            current_basis = _infer_basis(line) or current_basis
        elif re.match(r"^\|\s*\d+\s*\|", line):
            current_steps += 1
    _close_chain()

    by_basis = by_basis_inferred
    total_steps = sum(int(k) * v for k, v in by_length.items() if k.isdigit())
    return {
        "project": md_path.parent.parent.name if md_path.parent.name == "detector" else md_path.parent.name,
        "interfaces": interfaces,
        "chains": chains_header or chain_count,
        "chain_blocks": chain_count,
        "by_basis": by_basis,
        "by_basis_header": by_basis_header,
        "by_length": by_length,
        "by_confidence": by_confidence,
        "avg_len": round(total_steps / chain_count, 2) if chain_count else 0.0,
        "two_step_ratio": round(by_length.get("2", 0) / chain_count, 3) if chain_count else 0.0,
        "param_edge_count": by_basis.get("param", 0),
        "frontend_edge_count": by_basis.get("frontend", 0),
        "lifecycle_pair_count": lifecycle_pairs,
        "exec_verified_count": exec_verified,
    }


def _basis_key(label: str) -> str:
    return {
        "表因果": "table", "字段级": "param", "前端顺序": "frontend",
        "实体传播": "semantic_entity", "语义推断": "semantic_verb",
    }.get(label, label)


def _infer_basis(line: str) -> str:
    if "字段级参数匹配" in line:
        return "param"
    if "前端调用顺序证据" in line or "前端 then_chain" in line or "前端 conditional_chain" in line:
        return "frontend"
    if "实体字段传播" in line:
        return "semantic_entity"
    if "路径动词阶段" in line or "路径动词语义" in line:
        return "semantic_verb"
    return ""


# ── 快照 / 重放 ─────────────────────────────────────────────────────

def snapshot_from_registry(registry_path: Path) -> dict:
    """把 registry 压缩成可离线重放的最小快照（不含源码路径与鉴权细节）。"""
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    interfaces = []
    for i in registry.get("interfaces", []):
        req = i.get("request", {}) or {}
        resp = i.get("response", {}) or {}
        interfaces.append({
            "id": i.get("id", ""),
            "controller": i.get("controller", ""),
            "method": i.get("method", ""),
            "path": i.get("path", ""),
            "full_path": i.get("full_path", ""),
            "auth_required": bool(i.get("auth_required")),
            "db": {"tables_touched": [
                {"table": t.get("table", ""), "operation": t.get("operation", "")}
                for t in (i.get("db", {}) or {}).get("tables_touched", []) or []
            ]},
            "request": {
                "path_params": [_slim_param(p) for p in req.get("path_params", []) or []],
                "query_params": [_slim_param(p) for p in req.get("query_params", []) or []],
                "body_fields": [_slim_field(f) for f in req.get("body_fields", []) or []],
            },
            "response": {
                "body_fields": [_slim_field(f) for f in resp.get("body_fields", []) or []],
            },
        })
    project = registry_path.parent.parent.name if registry_path.parent.name == "detector" \
        else registry_path.parent.name
    return {
        "project": project,
        "generated_from": str(registry_path),
        "interfaces": interfaces,
        "param_flows": registry.get("param_flows", []) or [],
        "frontend_flow_edges": registry.get("frontend_flow_edges", []) or [],
        # 与 detector 生成 api_flows.md 时的入参保持一致：feedback 决定边的剪枝/晋升，
        # 快照若不带它，离线重放会产出比原始产物更多的链路（replay 侧已按此键读取）。
        "feedback": registry.get("_feedback"),
    }


def _slim_param(p) -> dict:
    if not isinstance(p, dict):
        return {"name": str(p), "type": ""}
    return {"name": p.get("name", ""), "type": p.get("type", "")}


def _slim_field(f) -> dict:
    if not isinstance(f, dict):
        return {"name": str(f), "type": ""}
    return {"name": f.get("name", ""), "type": f.get("type", "")}


def replay_snapshot(snapshot_path: Path) -> dict:
    """离线重放快照，走与 detector 完全相同的链路生成函数。"""
    sys.path.insert(0, str(DETECTOR_SCRIPTS))
    import detector  # noqa: E402

    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    chains = detector._build_business_flow_chains(
        snapshot.get("interfaces", []),
        snapshot.get("param_flows", []),
        flow_edges=snapshot.get("frontend_flow_edges", []),
        feedback=snapshot.get("feedback"),
    )
    by_basis: dict[str, int] = {}
    by_length: dict[str, int] = {}
    by_confidence: dict[str, int] = {}
    lifecycle = exec_verified = 0
    for c in chains:
        by_basis[c.get("basis") or "table"] = by_basis.get(c.get("basis") or "table", 0) + 1
        key = str(len(c.get("steps", [])))
        by_length[key] = by_length.get(key, 0) + 1
        conf = c.get("confidence", "medium")
        by_confidence[conf] = by_confidence.get(conf, 0) + 1
        if c.get("lifecycle_pair"):
            lifecycle += 1
        if c.get("exec_verified"):
            exec_verified += 1
    total = len(chains)
    return {
        "project": snapshot.get("project", snapshot_path.parent.name),
        "interfaces": len(snapshot.get("interfaces", [])),
        "chains": total,
        "by_basis": by_basis,
        "by_length": by_length,
        "by_confidence": by_confidence,
        "avg_len": round(sum(len(c.get("steps", [])) for c in chains) / total, 2) if total else 0.0,
        "two_step_ratio": round(by_length.get("2", 0) / total, 3) if total else 0.0,
        "param_edge_count": by_basis.get("param", 0),
        "frontend_edge_count": by_basis.get("frontend", 0),
        "lifecycle_pair_count": lifecycle,
        "exec_verified_count": exec_verified,
    }


# ── 批量测量 / 对比 ─────────────────────────────────────────────────

def measure_root(root: Path) -> dict:
    results = {}
    for md in sorted(root.rglob("detector/api_flows.md")):
        m = metrics_from_markdown(md)
        results[m["project"]] = m
    return results


def compare(baseline: dict, current: dict) -> dict:
    """按链路数 / 各 basis 数量对比，返回变化率。"""
    out: dict[str, dict] = {}
    names = set(baseline) | set(current)
    for name in sorted(names):
        b = baseline.get(name) or {}
        c = current.get(name) or {}
        b_chains = b.get("chains", 0)
        c_chains = c.get("chains", 0)
        out[name] = {
            "chains_before": b_chains,
            "chains_after": c_chains,
            "chains_delta": c_chains - b_chains,
            "chains_delta_ratio": round((c_chains - b_chains) / b_chains, 3) if b_chains else None,
            "by_basis_before": b.get("by_basis", {}),
            "by_basis_after": c.get("by_basis", {}),
        }
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="业务流程链路统一指标 / 快照 / 重放")
    ap.add_argument("--root", help="包含 <project>/detector/api_flows.md 的根目录")
    ap.add_argument("--detector-dir", action="append", default=[],
                    help="单个 detector 输出目录（可重复）")
    ap.add_argument("--output", help="指标 JSON 输出路径")
    ap.add_argument("--snapshot", help="从 detector 输出目录生成快照")
    ap.add_argument("--snapshot-out", help="快照输出路径")
    ap.add_argument("--replay", help="离线重放快照并输出指标")
    ap.add_argument("--baseline", help="基线指标 JSON（与 --replay/--root 对比）")
    ap.add_argument("--fail-on-regression", type=float, default=None,
                    help="链路数下降超过该百分比时退出码 3（如 5）")
    args = ap.parse_args()

    if args.snapshot:
        src = Path(args.snapshot)
        registry = src / "api_registry.json" if src.is_dir() else src
        if not registry.is_file():
            print(f"[flow_metrics] registry not found: {registry}", file=sys.stderr)
            return 2
        snapshot = snapshot_from_registry(registry)
        out_path = Path(args.snapshot_out or (src / "flow_snapshot.json"))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")),
                            encoding="utf-8")
        print(f"[flow_metrics] snapshot -> {out_path} "
              f"({len(snapshot['interfaces'])} interfaces, {out_path.stat().st_size} bytes)")
        return 0

    if args.replay:
        metrics = replay_snapshot(Path(args.replay))
        payload = {metrics["project"]: metrics}
        comparison = None
        if args.baseline and Path(args.baseline).is_file():
            baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
            comparison = compare(baseline, payload)
        _emit(payload, comparison, args.output)
        if comparison and args.fail_on_regression is not None:
            # 只对"本次测量到的项目"判断下降；新增证据（param/frontend）导致的增长不算回归
            worst_decay = max(
                (-(comparison.get(name, {}).get("chains_delta_ratio") or 0) for name in payload),
                default=0)
            if worst_decay * 100 > args.fail_on_regression:
                print(f"[flow_metrics] REGRESSION: chains dropped {worst_decay*100:.1f}% "
                      f"> {args.fail_on_regression}%", file=sys.stderr)
                return 3
        return 0

    if args.root or args.detector_dir:
        payload: dict[str, dict] = {}
        if args.root:
            payload.update(measure_root(Path(args.root)))
        for d in args.detector_dir:
            md = Path(d) / "api_flows.md"
            if md.is_file():
                m = metrics_from_markdown(md)
                payload[m["project"]] = m
        comparison = None
        if args.baseline and Path(args.baseline).is_file():
            baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
            comparison = compare(baseline, payload)
        _emit(payload, comparison, args.output)
        return 0

    ap.print_help()
    return 1


def _emit(payload: dict, comparison: dict | None, output: str | None) -> None:
    if comparison is not None:
        payload = {"projects": payload, "comparison": comparison}
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if output:
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        Path(output).write_text(text, encoding="utf-8")
        print(f"[flow_metrics] -> {output}")
    else:
        print(text)


if __name__ == "__main__":
    sys.exit(main())
