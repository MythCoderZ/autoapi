"""Z4：场景执行前静态自检（只读 lint，不替代运行期门控）。

把「跑第 N 步才发现」的形态问题提前到提交前暴露：
  1. step 重名（depends_on 会按最后一次状态解析，易误判）
  2. `${ctx:producer:field}` 引用断链：producer 不存在 / 顺序靠后 /
     字段不在 producer 的 extract 声明中
  3. `db_asserts` 缺 `anchor`（仅按期望值匹配历史残留数据也可能命中）
  4. 场景/配置里的明文凭证、DSN、内网地址

约束：lint 只是提前反馈，**不得**替代运行期 `needs_input` /
`dependency_unresolved` 门控；默认只告警，`--strict-preflight` 才阻断。
prep / cleanup / fixtures 产出的变量不算缺失，避免误报。
"""
from __future__ import annotations

import json
import re
from typing import Any

_CTX_RE = re.compile(r"\$\{ctx:([^:}]+):([^}|]+)")
_SECRET_KEY_RE = re.compile(
    r'"(pass(?:word|wd)?|secret|token|access[_-]?key|private[_-]?key|credential)"\s*:\s*"([^"]*)"',
    re.I,
)
_DSN_RE = re.compile(r"(jdbc:[a-z0-9]+://[^\s\"']+|(?:mysql|postgres(?:ql)?)://[^\s\"']+)", re.I)
_INTERNAL_IP_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
)


def _finding(code: str, severity: str, step: str, detail: str) -> dict:
    return {"code": code, "severity": severity, "step": step or "", "detail": detail}


def summarize_findings(findings: list[dict]) -> dict:
    counts = {"error": 0, "warning": 0, "info": 0}
    for f in findings:
        sev = f.get("severity") or "info"
        counts[sev] = counts.get(sev, 0) + 1
    counts["total"] = len(findings)
    return counts


def _flat_steps(scenario: dict) -> list[tuple[str, dict]]:
    """按执行顺序展开 prep → steps → cleanup（含 parallel 子步骤）。"""
    ordered: list[tuple[str, dict]] = []
    for phase in ("prep", "steps", "cleanup"):
        if phase == "steps":
            raw = scenario.get("steps") or []
        else:
            raw = (scenario.get(phase) or {}).get("steps") or []
        for step in raw:
            if not isinstance(step, dict):
                continue
            ordered.append((phase, step))
            parallel = step.get("parallel")
            if isinstance(parallel, dict):
                for ps in parallel.get("steps") or []:
                    if isinstance(ps, dict):
                        ordered.append((phase + ".parallel", ps))
    return ordered


def _iter_ctx_refs(step: dict) -> list[tuple[str, str]]:
    refs: list[tuple[str, str]] = []
    for m in _CTX_RE.finditer(json.dumps(step, ensure_ascii=False)):
        producer, field = m.group(1), m.group(2)
        if (producer, field) not in refs:
            refs.append((producer, field))
    return refs


def _check_duplicate_steps(ordered: list[tuple[str, dict]]) -> list[dict]:
    findings: list[dict] = []
    seen: dict[str, str] = {}
    for phase, step in ordered:
        name = step.get("name")
        if not name:
            continue
        if name in seen:
            findings.append(_finding(
                "step_duplicate_name", "warning", name,
                f"step 重名（{seen[name]} 与 {phase}）：depends_on 将按最后一次状态解析",
            ))
        else:
            seen[name] = phase
    return findings


def _extract_names(step: dict) -> tuple[set[str], list[str]]:
    names: set[str] = set()
    paths: list[str] = []
    for item in step.get("extract") or []:
        if not isinstance(item, dict):
            continue
        if item.get("name"):
            names.add(str(item["name"]))
        if item.get("jsonpath"):
            paths.append(str(item["jsonpath"]))
    return names, paths


def _check_ctx_refs(scenario: dict, ordered: list[tuple[str, dict]]) -> list[dict]:
    findings: list[dict] = []
    producers: dict[str, int] = {}
    for idx, (_phase, step) in enumerate(ordered):
        aid = step.get("_api_id") or step.get("api_id")
        if aid and aid not in producers:
            producers[str(aid)] = idx

    for idx, (phase, step) in enumerate(ordered):
        step_name = step.get("name") or ""
        for producer, field in _iter_ctx_refs(step):
            if producer not in producers:
                findings.append(_finding(
                    "ctx_producer_missing", "error", step_name,
                    f"引用的 producer '{producer}' 不在本场景 prep/steps/cleanup 任何 step 中",
                ))
                continue
            pidx = producers[producer]
            if pidx >= idx:
                findings.append(_finding(
                    "ctx_producer_order", "error", step_name,
                    f"producer '{producer}' 首次出现在 {ordered[pidx][0]} 且不早于本步骤"
                    f"（{phase}），运行期将因依赖未解析被阻断",
                ))
                continue
            producer_step = ordered[pidx][1]
            names, paths = _extract_names(producer_step)
            if not names and not paths:
                # producer 未声明 extract：字段可达性只能在运行期判定，不误报
                continue
            base = str(field).split(".")[-1]
            if field in names or base in names or any(str(field) in p for p in paths):
                continue
            findings.append(_finding(
                "ctx_field_not_extracted", "warning", step_name,
                f"'{field}' 不在 producer '{producer}' 的 extract 声明中（{sorted(names)}），"
                "字段名称疑似猜错",
            ))
    return findings


def _check_db_anchor(ordered: list[tuple[str, dict]],
                     require_anchor: bool = True) -> list[dict]:
    """R2：DB 断言默认要求锚定本次链路，缺 anchor 为阻断级（error）。

    --allow-unanchored-db-asserts 显式降级时回到 warning（历史口径），
    运行期仍会按弱证据记账，避免「告警了但报告照常通过」的两套真相。
    """
    findings: list[dict] = []
    for _phase, step in ordered:
        for da in step.get("db_asserts") or []:
            if not isinstance(da, dict) or da.get("anchor"):
                continue
            _query_anchored = bool(da.get("query")) and (
                bool(da.get("query_params")) or "${ctx:" in str(da.get("query")))
            if _query_anchored:
                continue
            findings.append(_finding(
                "db_assert_missing_anchor",
                "error" if require_anchor else "warning",
                step.get("name") or "",
                f"db_asserts({da.get('table') or da.get('query') or '-'}) 未声明 anchor/时间窗："
                "仅按期望值匹配，历史残留数据也可能命中"
                + ("（fail closed：运行期记 unavailable，不计入通过）" if require_anchor else
                   "（已显式降级为弱证据）"),
            ))
    return findings


def _scan_text(text: str, where: str) -> list[dict]:
    findings: list[dict] = []
    for m in _SECRET_KEY_RE.finditer(text):
        value = m.group(2) or ""
        if not value.strip() or "${" in value:
            continue
        findings.append(_finding(
            "plaintext_credential", "error", where,
            f"疑似明文凭证字段 {m.group(1)}（值已隐藏，请改用 ${{变量}} 或环境注入）",
        ))
    for m in _DSN_RE.finditer(text):
        dsn = m.group(1)
        if "${" in dsn:
            continue
        severity = "error" if "@" in dsn else "warning"
        findings.append(_finding(
            "plaintext_dsn", severity, where,
            f"疑似明文 DSN（已隐藏）：provider={dsn.split(':', 1)[0]}",
        ))
    for m in _INTERNAL_IP_RE.finditer(text):
        findings.append(_finding(
            "internal_address", "warning", where,
            f"疑似内网地址 {m.group(0)}（跨环境执行会指向错误主机）",
        ))
    return findings


def _check_secrets(scenario: dict, config_files: dict[str, str] | None) -> list[dict]:
    # 只扫执行体（steps/prep/cleanup/setup/teardown）；variables 里的测试账号是
    # 声明式变量，不算明文凭证，避免把每个生成场景都误报。
    scan_target = {
        "steps": scenario.get("steps") or [],
        "prep": scenario.get("prep") or {},
        "cleanup": scenario.get("cleanup") or {},
        "setup": scenario.get("setup") or {},
        "teardown": scenario.get("teardown") or {},
    }
    findings = _scan_text(json.dumps(scan_target, ensure_ascii=False), "scenario")
    for path, text in (config_files or {}).items():
        findings.extend(_scan_text(str(text or ""), path))
    return findings


def lint_scenario(scenario: dict, config_files: dict[str, str] | None = None,
                  require_anchor: bool = True) -> dict:
    """对单个场景执行只读 lint，返回 {scenario_id, findings, counts, passed}。"""
    ordered = _flat_steps(scenario)
    findings: list[dict] = []
    findings.extend(_check_duplicate_steps(ordered))
    findings.extend(_check_ctx_refs(scenario, ordered))
    findings.extend(_check_db_anchor(ordered, require_anchor))
    findings.extend(_check_secrets(scenario, config_files))
    counts = summarize_findings(findings)
    return {
        "scenario_id": scenario.get("scenario_id", ""),
        "findings": findings,
        "counts": counts,
        "anchor_required": require_anchor,
        # passed 仅表示"没有阻断级问题"；warning 仍会输出但不阻断
        "passed": counts.get("error", 0) == 0,
    }


def aggregate(results: list[dict]) -> dict:
    """汇总多个场景的 lint 结果。"""
    findings: list[dict] = []
    for r in results:
        for f in r.get("findings") or []:
            findings.append({**f, "scenario_id": r.get("scenario_id", "")})
    return {"counts": summarize_findings(findings), "findings": findings}


def load_config_texts(paths: list[str] | None) -> dict[str, Any]:
    """读取待扫描的配置文本（只读，读不到就跳过）。"""
    texts: dict[str, str] = {}
    for p in paths or []:
        try:
            with open(p, encoding="utf-8", errors="ignore") as f:
                texts[p] = f.read()
        except OSError:
            continue
    return texts
