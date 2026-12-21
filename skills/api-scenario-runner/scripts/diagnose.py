#!/usr/bin/env python3
"""diagnose — 失败步骤根因诊断（只读，不重新执行，不发请求）。

读取 execution_report.json，对所有 real_bug（DEFECT_CATEGORIES）失败 step 输出：
- 最小复现 curl（剥离前置依赖变量）
- 基线对比（同 api_id 曾通过 vs 本次失败，逐字段 diff）
- 根因假设（按置信度排序），每条含 layer（network/request/business/performance）+ suggestions
- 验证请求 + 修复建议方向

输出: diagnosis_report.json + diagnosis_report.md

用法:
    python diagnose.py --execution-report <report.json> [--registry <api_registry.json>] \
        [--scenario-id <id>] [--output <dir>] [--no-markdown]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("diagnose")

DEFECT_CATEGORIES = {"real_bug"}
# 网络/性能类根因由本模块补充（_classify_failure 未覆盖层）
_NETWORK_HINTS = ("timeout", "timed out", "connection refused", "connectionreset",
                  "ssl", "certificate", "dns", "unreachable", "resolve")
_PERF_THRESHOLD_MS = 5000  # 单 step 超过则标记 performance 层


def load_report(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _collect_failures(report: dict) -> list[dict]:
    """从报告收集失败 step 信息。

    优先用 `failure_summaries`（engine_runner 新增持久化的紧凑失败明细），
    否则回退扫描 `scenarios`（仅聚合，无法逐 step，best-effort）。
    """
    failures: list[dict] = []
    if isinstance(report.get("failure_summaries"), list):
        for f in report["failure_summaries"]:
            cat = (f.get("failure_classification") or {}).get("category")
            # real_bug 必诊断；环境异常（未收到响应）也纳入，便于区分"环境问题"与"真缺陷"
            if cat in DEFECT_CATEGORIES or cat == "environment_unavailable":
                failures.append(f)
        return failures

    # 回退：scenarios 只有聚合计数，无法定位具体 step；按场景级给出诊断入口
    for sc in report.get("scenarios", []) or []:
        if (sc.get("summary") or {}).get("defects", 0) > 0:
            failures.append({
                "scenario_id": sc.get("scenario_id"),
                "status": sc.get("status"),
                "api_id": None,
                "step_name": None,
                "method": None,
                "path": None,
                "http_response": {},
                "failure_classification": {"category": "real_bug", "confidence": 0.5,
                                           "evidence": ["场景级缺陷聚合，需逐 step 明细"]},
            })
    return failures


def _build_curl(f: dict, base_url: str) -> str:
    method = (f.get("method") or "GET").upper()
    path = f.get("path") or "/"
    url = base_url.rstrip("/") + path
    if not url.startswith("http"):
        url = "http://" + url
    body = f.get("request_body")
    parts = [f"curl -sS -X {method} '{url}'"]
    headers = f.get("request_headers") or {}
    for k, v in headers.items():
        parts.append(f"-H '{k}: {v}'")
    if body:
        parts.append(f"-d '{json.dumps(body, ensure_ascii=False)}'")
    return " \\\n  ".join(parts)


def _baseline_diff(f: dict, registry: dict) -> dict:
    """对比 registry 静态期望 vs 本次实际响应（契约漂移检测）。"""
    diff = {"note": None, "fields": []}
    api_id = f.get("api_id")
    if not api_id or not registry:
        diff["note"] = "无 registry 或 api_id，跳过基线对比"
        return diff
    iface = None
    for i in registry.get("interfaces", []) or []:
        if i.get("id") == api_id or (i.get("method") + " " + i.get("full_path")) == api_id:
            iface = i
            break
    if not iface:
        diff["note"] = f"registry 未找到 {api_id}"
        return diff
    resp = f.get("http_response") or {}
    actual_status = resp.get("status_code")
    expected = (iface.get("response") or {}).get("status_codes") or [200]
    if actual_status not in expected:
        diff["fields"].append({
            "field": "status_code",
            "expected": expected,
            "actual": actual_status,
            "delta": "状态码不在期望集合内",
        })
    # 业务异常体（若响应体含 code!=0 或 message）
    body = resp.get("body") or resp.get("text") or ""
    if isinstance(body, str) and re.search(r'"(code|status)"\s*:\s*(?!0|200)\d+', body):
        diff["fields"].append({"field": "business_code", "expected": "0/200", "actual": body[:120],
                               "delta": "响应体含非零业务码"})
    return diff


# K3（借鉴 AI 接口测试平台第 5 篇）：诊断红线。
# 假设一律标「待验证」；报告区分「已观测事实 / 待验证推演 / 缺失信息」，并做断言词自检。
_ASSERTIVE_TERMS = ("已确认", "确实", "必然", "一定是", "确定是", "根因是", "就是")
_HYPOTHESIS_STATUS = "待验证"


def _build_facts(f: dict, diff: dict) -> list[str]:
    """只引用报告已观测字段，禁止把推演写成事实。"""
    facts: list[str] = []
    resp = f.get("http_response") or {}
    status = resp.get("status_code")
    if status is not None:
        facts.append(f"HTTP {status}")
    else:
        facts.append("未收到 HTTP 响应")
    dur = f.get("duration_ms")
    if dur:
        facts.append(f"耗时 {dur}ms")
    fc = f.get("failure_classification") or {}
    for ev in (fc.get("evidence") or [])[:3]:
        facts.append(f"分类证据: {ev}")
    for df in (diff.get("fields") or [])[:5]:
        facts.append(f"基线差异 {df.get('field')}: 期望 {df.get('expected')} / 实际 {df.get('actual')}")
    return facts


def _build_inferences(hypotheses: list[dict]) -> list[dict]:
    """把假设统一转成「待验证」推演条目，供人工按 verify_by 复核。"""
    return [
        {
            "layer": h.get("layer"),
            "hypothesis": h.get("hypothesis"),
            "status": _HYPOTHESIS_STATUS,
            "verify_by": h.get("verify_request"),
        }
        for h in hypotheses
    ]


def _missing_info(f: dict, report: dict) -> list[str]:
    """按报告实际字段推导缺失信息，不做无依据断言。"""
    missing: list[str] = []
    resp = f.get("http_response") or {}
    status = resp.get("status_code")
    if status is None:
        missing.append("缺服务端响应（未收到 HTTP 响应，需确认服务存活与网络）")
    elif isinstance(status, int) and status >= 500:
        missing.append("缺服务端日志栈（需服务端按 traceId 检索异常）")
    if not ((report.get("config_fingerprint") or {}).get("git_head")):
        missing.append("缺被测服务版本 / commit 标识")
    missing.append("缺复现率（本轮仅单次执行，未做重复观测）")
    missing.append("缺服务端 trace id（响应头未持久化到失败明细）")
    return missing


def _self_check(texts: list[str]) -> dict:
    """自检：发现无证据断言词即降级为待验证并留痕。"""
    hits: list[str] = []
    for text in texts:
        for term in _ASSERTIVE_TERMS:
            if term in (text or ""):
                hits.append(term)
    return {
        "assertive_terms_found": sorted(set(hits)),
        "adjusted": len(hits),
        "note": "命中无证据断言词时，结论一律降级为「待验证」，不得直接对外称已确认",
    }


def _hypotheses(f: dict, diff: dict) -> list[dict]:
    """生成按置信度排序的根因假设，每条含 layer + suggestions + 验证请求 + 修复建议。"""
    resp = f.get("http_response") or {}
    status = resp.get("status_code")
    # 环境异常（未收到响应）时错误信息在 failure_classification.evidence 中，
    # 一并纳入文本匹配，否则 network 层假设无法命中。
    _fc = f.get("failure_classification") or {}
    err_text = str(f.get("error") or resp.get("error")
                   or " ".join(str(e) for e in (_fc.get("evidence") or [])))
    lower = (err_text or "").lower()
    hypotheses: list[dict] = []

    # 1. network 层
    if any(h in lower for h in _NETWORK_HINTS):
        hypotheses.append({
            "layer": "network",
            "confidence": 0.9,
            "hypothesis": "网络层失败（超时/连接拒绝/SSL）",
            "evidence": err_text[:200] or f"status={status}",
            "suggestions": [
                "检查目标服务是否存活与端口可达",
                "检查网关/防火墙/代理是否拦截",
                "若为偶发超时，重试或增大客户端超时",
            ],
            "verify_request": "curl -sS -w '%{http_code}' <url> --max-time 5",
            "fix_direction": "运维/网络配置，非被测代码缺陷",
        })

    # 2. performance 层
    dur = f.get("duration_ms") or 0
    if dur and dur > _PERF_THRESHOLD_MS:
        hypotheses.append({
            "layer": "performance",
            "confidence": 0.7,
            "hypothesis": f"响应超阈值（{dur}ms > {_PERF_THRESHOLD_MS}ms）",
            "evidence": f"duration_ms={dur}",
            "suggestions": [
                "检查慢 SQL / N+1 查询",
                "检查外部调用（Feign/Redis）耗时",
                "对比基线响应时间，确认是否性能回归",
            ],
            "verify_request": "重复调用并采集响应时间分布",
            "fix_direction": "性能优化（索引/缓存/异步化）",
        })

    # 3. request 层（客户端构造）
    if status in (400, 401, 403, 404, 405) or "invalid" in lower or "not found" in lower:
        hypotheses.append({
            "layer": "request",
            "confidence": 0.6,
            "hypothesis": "请求构造或路径/鉴权参数问题",
            "evidence": f"status={status} {err_text[:160]}",
            "suggestions": [
                "核对 method/path 与 registry 是否一致",
                "核对必填参数、Content-Type、鉴权头",
                "检查是否误用负向（negative）参数",
            ],
            "verify_request": "按 registry 模板重建请求并对照 openapi.json 校验",
            "fix_direction": "修正脚本构造或确认被测服务契约",
        })

    # 4. business 层（被测服务行为）
    if status in (500, 502, 503, 504) or "exception" in lower or "error" in lower:
        hypotheses.append({
            "layer": "business",
            "confidence": 0.8,
            "hypothesis": "被测服务业务异常（5xx/抛异常）",
            "evidence": f"status={status} {err_text[:200]}",
            "suggestions": [
                "查看服务端日志栈（@ControllerAdvice 处理异常）",
                "检查 diff 中的业务码/状态码漂移",
                "对比基线是否新引入回归",
            ],
            "verify_request": "复现并抓取服务端日志",
            "fix_direction": "被测代码缺陷（@RestControllerAdvice/业务校验）",
        })

    # 5. 契约漂移兜底
    if diff.get("fields"):
        hypotheses.append({
            "layer": "business",
            "confidence": 0.55,
            "hypothesis": "契约漂移（响应结构与 registry 期望不一致）",
            "evidence": json.dumps(diff["fields"], ensure_ascii=False)[:200],
            "suggestions": ["核对 DTO 字段变更", "核对状态码集合变更", "确认是否有意变更契约"],
            "verify_request": "对照 openapi.json 校验响应 schema",
            "fix_direction": "更新 registry 期望或修复被测代码",
        })

    if not hypotheses:
        hypotheses.append({
            "layer": "unknown",
            "confidence": 0.3,
            "hypothesis": "未分类失败，需人工结合日志",
            "evidence": err_text[:200] or f"status={status}",
            "suggestions": ["采集服务端日志", "复现并抓包对比"],
            "verify_request": "复现请求 + 日志定位",
            "fix_direction": "待人工确认",
        })

    hypotheses.sort(key=lambda h: h["confidence"], reverse=True)
    # K3：所有假设强制「待验证」，修复方向不得写成已确认结论。
    for h in hypotheses:
        h["status"] = _HYPOTHESIS_STATUS
        _fd = str(h.get("fix_direction") or "")
        if not _fd.startswith("待验证方向："):
            h["fix_direction"] = f"待验证方向：{_fd}" if _fd else "待验证方向：待人工确认"
    return hypotheses


def diagnose(report: dict, registry: dict | None, scenario_id: str | None) -> dict:
    failures = _collect_failures(report)
    if scenario_id:
        failures = [f for f in failures if f.get("scenario_id") == scenario_id]

    items = []
    for f in failures:
        diff = _baseline_diff(f, registry or {})
        hypotheses = _hypotheses(f, diff)
        item = {
            "scenario_id": f.get("scenario_id"),
            "api_id": f.get("api_id"),
            "step_name": f.get("step_name"),
            "method": f.get("method"),
            "path": f.get("path"),
            "status_code": (f.get("http_response") or {}).get("status_code"),
            "duration_ms": f.get("duration_ms"),
            "repro_curl": _build_curl(f, report.get("base_url", "")),
            "baseline_diff": diff,
            "hypotheses": hypotheses,
            # K3：事实 / 待验证推演 / 缺失信息三栏 + 自检（纯增量字段）
            "facts": _build_facts(f, diff),
            "inferences": _build_inferences(hypotheses),
            "missing_info": _missing_info(f, report),
        }
        item["self_check"] = _self_check(
            [h.get("hypothesis", "") + h.get("fix_direction", "") for h in hypotheses])
        items.append(item)

    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "base_url": report.get("base_url", ""),
        "real_bug_count": len(items),
        "items": items,
        "no_defect": len(items) == 0,
    }
    return result


def _render_markdown(result: dict) -> str:
    lines = ["# 失败根因诊断报告\n"]
    lines.append(f"- 生成时间: {result['generated_at']}")
    lines.append(f"- 基准地址: {result['base_url']}")
    lines.append(f"- real_bug 失败数: {result['real_bug_count']}\n")
    if result["no_defect"]:
        lines.append("> 无 real_bug 失败，无需诊断。\n")
        return "\n".join(lines)
    for i, item in enumerate(result["items"], 1):
        lines.append(f"## {i}. {item['method']} {item['path']}  (status={item['status_code']})")
        lines.append(f"- 场景: `{item['scenario_id']}`")
        if item.get("api_id"):
            lines.append(f"- api_id: `{item['api_id']}`")
        lines.append(f"- 耗时: {item['duration_ms']}ms\n")
        lines.append("### 最小复现")
        lines.append("```bash")
        lines.append(item["repro_curl"])
        lines.append("```\n")
        lines.append("### 基线对比")
        if item["baseline_diff"].get("note"):
            lines.append(f"- {item['baseline_diff']['note']}")
        for df in item["baseline_diff"].get("fields", []):
            lines.append(f"- `{df['field']}`: 期望 `{df['expected']}` vs 实际 `{df['actual']}` → {df['delta']}")
        lines.append("\n### 已观测事实")
        for fact in item.get("facts") or []:
            lines.append(f"- {fact}")
        lines.append("\n### 缺失信息（补齐后再下结论）")
        for mi in item.get("missing_info") or []:
            lines.append(f"- {mi}")
        lines.append("\n### 待验证推演（不得当作定论）")
        lines.append(f"- 推演条数: {len(item.get('inferences') or [])}，全部标 `{_HYPOTHESIS_STATUS}`")
        _sc = item.get("self_check") or {}
        if _sc.get("adjusted"):
            lines.append(f"- 自检降级: {_sc.get('adjusted')} 处命中无证据断言词 "
                         f"({', '.join(_sc.get('assertive_terms_found') or [])})")
        lines.append("\n### 根因假设（按置信度排序）")
        for h in item["hypotheses"]:
            lines.append(f"- **[{h['layer']}]** (置信度 {h['confidence']} / "
                         f"{h.get('status', _HYPOTHESIS_STATUS)}) {h['hypothesis']}")
            for s in h["suggestions"]:
                lines.append(f"  - 建议: {s}")
            lines.append(f"  - 验证: `{h['verify_request']}`")
            lines.append(f"  - 修复方向: {h['fix_direction']}")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="失败根因诊断")
    ap.add_argument("--execution-report", required=True, help="execution_report.json 路径")
    ap.add_argument("--registry", default=None, help="可选 api_registry.json 路径（基线对比）")
    ap.add_argument("--scenario-id", default=None, help="可选：仅诊断指定场景")
    ap.add_argument("--output", default=None, help="输出目录（默认取报告同目录）")
    ap.add_argument("--no-markdown", action="store_true", help="不输出 markdown")
    args = ap.parse_args(argv)

    try:
        report = load_report(args.execution_report)
    except (OSError, json.JSONDecodeError) as exc:
        log.error("读取 execution_report 失败: %s", exc)
        return 2

    registry = None
    if args.registry and os.path.isfile(args.registry):
        try:
            registry = load_report(args.registry)
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("读取 registry 失败，退化为无接口上下文: %s", exc)

    result = diagnose(report, registry, args.scenario_id)
    out_dir = Path(args.output) if args.output else Path(args.execution_report).parent
    out_dir.mkdir(parents=True, exist_ok=True)
    with open(out_dir / "diagnosis_report.json", "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    if not args.no_markdown:
        with open(out_dir / "diagnosis_report.md", "w", encoding="utf-8") as f:
            f.write(_render_markdown(result))
    log.info("诊断完成: %d 条 real_bug 失败 → %s", result["real_bug_count"], out_dir / "diagnosis_report.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
