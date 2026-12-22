"""R12：质量红线可执行自检（落地 patterns/quality-red-lines.md 的 7 类清单）。

审查 10.4 指出：`quality-red-lines.md` 的 7 类自检（含「P0 无 DB 断言降 P1」
「覆盖 ≥ ODG 节点 × 70%」）没有执行代码。本模块把它变成产物门禁：
  - 默认生成 `quality_redlines.json` 并写入 modeling_notes.md 摘要，不阻断主流程；
  - `--strict-redlines` 下命中「一票否决项」时 modeler 返回 3，禁止交给 runner；
  - 明确两张定位：人工确认 `flow_chains.yaml`（scenarios/flow）= 业务验收主路径，
    自动 ODG/CRUD/pairwise 场景 = 补充覆盖，不得冒充业务验收。

自检只读，不改动场景；schema 严格校验仍由 runner 侧 validate_scenario_schema 负责。
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SECRET_KEY_RE = re.compile(
    r'"(pass(?:word|wd)?|secret|token|access[_-]?key|private[_-]?key)"\s*:\s*"([^"]*)"',
    re.I,
)
_DESTRUCTIVE_RE = re.compile(r"\b(DROP\s+TABLE|TRUNCATE\s+TABLE|DROP\s+DATABASE)\b", re.I)
_PRIORITIES = {"P0", "P1", "P2", "P3"}
_ON_FAILURE = {"abort", "continue"}
_BUILTIN_VARS = {"timestamp", "uuid", "rand4", "i"}
# 一票否决项（quality-red-lines.md 文末）：这些必须修复后才允许发布
VETO_CODES = {
    "variable_ref_broken", "p0_no_db_assert", "db_assert_bad_table",
    "depends_on_missing", "invalid_priority", "invalid_on_failure",
    "invalid_variable_name", "destructive_operation", "plaintext_credential",
}
_COVERAGE_RATIO_MIN = 0.70
_MAX_STEPS = 50


def _finding(category: str, code: str, severity: str,
             scenario_id: str = "", step: str = "", detail: str = "") -> dict:
    return {"category": category, "code": code, "severity": severity,
            "scenario_id": scenario_id, "step": step, "detail": detail}


def _steps(sc: dict) -> list[dict]:
    out = []
    for s in (sc.get("steps") or []):
        if isinstance(s, dict):
            out.append(s)
    return out


def _var_definitions(sc: dict) -> set[str]:
    names = set(_BUILTIN_VARS)
    variables = sc.get("variables") or {}
    if isinstance(variables, dict):
        names.update(str(k) for k in variables)
    elif isinstance(variables, list):
        for v in variables:
            if isinstance(v, dict) and v.get("name"):
                names.add(str(v["name"]))
    return names


def _extract_names(steps: list[dict]) -> set[str]:
    names: set[str] = set()
    for st in steps:
        for item in st.get("extract") or []:
            if isinstance(item, dict) and item.get("name"):
                names.add(str(item["name"]))
    return names


def _registry_tables(registry: dict) -> set[str]:
    """registry 中出现的 DB 表名（含 implicit_constraints 与接口 tables_touched）。"""
    tables: set[str] = set()
    for t in (((registry or {}).get("implicit_constraints") or {}).get("tables") or {}):
        tables.add(str(t).lower())
    for intf in (registry or {}).get("interfaces") or []:
        for touch in ((intf.get("db") or {}).get("tables_touched") or []):
            if isinstance(touch, dict) and touch.get("table"):
                tables.add(str(touch["table"]).lower())
    return tables


def _odg_node_ids(odg: dict) -> set[str]:
    ids = set()
    for n in (odg or {}).get("nodes") or []:
        if isinstance(n, dict) and n.get("id"):
            ids.add(str(n["id"]))
        elif isinstance(n, str):
            ids.add(n)
    return ids


def check_scenario(sc: dict, registry: dict, odg: dict) -> list[dict]:
    """单场景 1~6 类自检（第 7 类输出完整性在 run_quality_redlines 里做批次级检查）。"""
    sid = str(sc.get("scenario_id") or "")
    steps = _steps(sc)
    findings: list[dict] = []
    add = lambda cat, code, sev, step="", detail="": findings.append(  # noqa: E731
        _finding(cat, code, sev, sid, step, detail))

    # 1. 契约合规
    if sc.get("priority") not in _PRIORITIES:
        add("1-contract", "invalid_priority", "error",
            detail=f"priority={sc.get('priority')!r} 不在 P0/P1/P2/P3")
    if sc.get("on_failure") not in _ON_FAILURE:
        add("1-contract", "invalid_on_failure", "error",
            detail=f"on_failure={sc.get('on_failure')!r} 不在 abort/continue")
    for name in _var_definitions(sc) - _BUILTIN_VARS:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            add("1-contract", "invalid_variable_name", "error",
                detail=f"变量名 {name!r} 不合规")
    defined = _var_definitions(sc)
    produced: set[str] = set()
    for idx, st in enumerate(steps):
        sname = str(st.get("name") or f"step[{idx}]")
        text = json.dumps({"path": st.get("path"), "request": st.get("request"),
                           "assertions": st.get("assertions")}, ensure_ascii=False)
        for var in _VAR_RE.findall(text):
            if var not in defined and var not in produced:
                add("1-contract", "variable_ref_broken", "error", sname,
                    f"${{{var}}} 无 variables/上游 extract 定义（runner 启动即报错）")
        for item in st.get("extract") or []:
            if isinstance(item, dict) and item.get("name"):
                produced.add(str(item["name"]))
        if re.search(r"\{[A-Za-z_][A-Za-z0-9_]*\}", str(st.get("path") or "")):
            add("1-contract", "path_placeholder_left", "warning", sname,
                "path 残留 {param} 占位符，应替换为 ${var}")
    # 2. 依赖图合规
    names = {str(st.get("name")) for st in steps if st.get("name")}
    for st in steps:
        for dep in st.get("depends_on") or []:
            if str(dep) not in names:
                add("2-dependency", "depends_on_missing", "error",
                    str(st.get("name") or ""), f"depends_on 指向不存在的 step {dep!r}")
    # 3. 断言完整性
    db_count = 0
    for st in steps:
        sname = str(st.get("name") or "")
        assertions = st.get("assertions") or {}
        if isinstance(assertions, dict) and "status_code" not in assertions:
            add("3-assertion", "missing_status_code", "warning", sname,
                "step 无 status_code 断言")
        dba = st.get("db_asserts") or []
        db_count += len(dba)
        method = str(st.get("method") or "GET").upper()
        if method in ("POST", "PUT", "PATCH", "DELETE") and not dba:
            add("3-assertion", "write_step_no_db_assert", "warning", sname,
                f"{method} 业务关键 step 无 db_asserts，无法验证数据落地")
        for da in dba:
            if not isinstance(da, dict):
                continue
            if not da.get("anchor") and not (
                    da.get("query_params") or "${ctx:" in str(da.get("query") or "")):
                add("3-assertion", "db_assert_unanchored", "warning", sname,
                    "db_asserts 未声明 anchor/时间窗，runner 默认按弱证据 fail closed")
    if sc.get("priority") == "P0" and db_count == 0:
        add("3-assertion", "p0_no_db_assert", "error", "",
            "一票否决：P0 场景无 DB 断言，须补断言或降为 P1")
    tables = _registry_tables(registry)
    if tables:
        for st in steps:
            for da in st.get("db_asserts") or []:
                if isinstance(da, dict) and da.get("table") \
                        and str(da["table"]).lower() not in tables:
                    add("3-assertion", "db_assert_bad_table", "error",
                        str(st.get("name") or ""),
                        f"db_asserts.table={da['table']!r} 疑似 Entity 名而非 DB 表名")
    # 4. 变量流转正确性（jsonpath 语法粗检 + 顺序）
    seen_extract: set[str] = set()
    for st in steps:
        sname = str(st.get("name") or "")
        for item in st.get("extract") or []:
            if not isinstance(item, dict):
                continue
            jp = str(item.get("jsonpath") or "")
            if jp and not jp.startswith("$"):
                add("4-variables", "jsonpath_invalid", "warning", sname,
                    f"extract.jsonpath={jp!r} 未以 $ 起始")
            if item.get("name"):
                seen_extract.add(str(item["name"]))
    # 5. 安全合规
    scan = json.dumps({"steps": steps, "setup": sc.get("setup") or {},
                       "teardown": sc.get("teardown") or {}}, ensure_ascii=False)
    for m in _SECRET_KEY_RE.finditer(scan):
        value = m.group(2) or ""
        if value.strip() and "${" not in value:
            add("5-security", "plaintext_credential", "error", "",
                f"疑似明文凭证字段 {m.group(1)}（值已隐藏）")
    if _DESTRUCTIVE_RE.search(scan):
        add("5-security", "destructive_operation", "error", "",
            "场景包含 DROP TABLE / TRUNCATE 等破坏性操作")
    teardown = sc.get("teardown") or {}
    if not (teardown.get("db_cleanup_after") or (sc.get("cleanup") or {}).get("steps")):
        add("5-security", "no_teardown_cleanup", "warning", "",
            "teardown 无 db_cleanup_after / cleanup 步骤，测试数据可能残留")
    # 6. 执行鲁棒性
    if len(steps) > _MAX_STEPS:
        add("6-robustness", "too_many_steps", "warning", "",
            f"场景 {len(steps)} 步 > {_MAX_STEPS}，建议拆分")
    return findings


def run_quality_redlines(scenarios: list[dict], registry: dict, odg: dict,
                         out_dir: Path, breaking: dict | None = None,
                         strict: bool = False) -> dict:
    """批次级自检，落盘 quality_redlines.json 并返回结构化结论。"""
    out_dir = Path(out_dir)
    findings: list[dict] = []
    for sc in scenarios or []:
        if isinstance(sc, dict):
            findings.extend(check_scenario(sc, registry, odg))

    # 2 类：覆盖率 ≥ ODG 节点 × 70%
    covered = {str(st.get("_api_id") or st.get("api_id"))
               for sc in scenarios or [] if isinstance(sc, dict)
               for st in _steps(sc) if (st.get("_api_id") or st.get("api_id"))}
    nodes = _odg_node_ids(odg)
    ratio = len(covered & nodes) / max(len(nodes), 1)
    if nodes and ratio < _COVERAGE_RATIO_MIN:
        findings.append(_finding("2-dependency", "coverage_below_redline", "warning",
                                 detail=f"场景覆盖接口 {len(covered & nodes)}/{len(nodes)} "
                                        f"= {ratio:.1%} < {_COVERAGE_RATIO_MIN:.0%}"))

    # 7 类：输出完整性
    for fname in ("modeling_notes.md", "coverage_gap_report.md"):
        if not (out_dir / fname).is_file():
            findings.append(_finding("7-output", "missing_artifact", "warning",
                                     detail=f"{fname} 未生成"))
    notes_path = out_dir / "modeling_notes.md"
    if notes_path.is_file() and (breaking or {}).get("breaking"):
        try:
            if "Breaking Change" not in notes_path.read_text(encoding="utf-8"):
                findings.append(_finding("7-output", "breaking_summary_missing", "warning",
                                         detail="存在 breaking 变更但 modeling_notes 无摘要"))
        except OSError:
            pass

    # 场景定位：人工链 = 业务验收；自动 CRUD = 补充覆盖
    flow_dir = out_dir / "scenarios" / "flow"
    published = sorted(p.name for p in flow_dir.glob("*.yaml")) if flow_dir.is_dir() else []
    roles = {
        "business_acceptance": {
            "source": "人工确认 flow_chains.yaml（scenarios/flow）",
            "published_scenarios": published,
            "ready": bool(published),
        },
        "supplementary_coverage": {
            "source": "ODG 拓扑 / CRUD 模板 / pairwise 自动生成",
            "scenario_ids": [str(sc.get("scenario_id")) for sc in scenarios or []
                             if isinstance(sc, dict)],
            "count": len(scenarios or []),
        },
        "note": "自动 CRUD 场景定位为补充覆盖，不得冒充业务验收；业务验收以人工确认链为主路径",
    }
    if not published:
        findings.append(_finding("7-output", "no_business_acceptance_chain", "warning",
                                 detail="未发现已发布的 flow 链场景，自动场景仅作补充覆盖"))

    veto = [f for f in findings if f["code"] in VETO_CODES and f["severity"] == "error"]
    counts = {"error": sum(1 for f in findings if f["severity"] == "error"),
              "warning": sum(1 for f in findings if f["severity"] == "warning"),
              "total": len(findings)}
    result = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "strict": strict,
        "passed": not veto,
        "veto": veto,
        "counts": counts,
        "coverage_ratio": round(ratio, 4),
        "coverage_redline": _COVERAGE_RATIO_MIN,
        "scenario_roles": roles,
        "findings": findings,
    }
    (out_dir / "quality_redlines.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def summary_lines(result: dict) -> list[str]:
    """写入 modeling_notes.md 的红线自检摘要。"""
    c = result["counts"]
    roles = result["scenario_roles"]
    lines = ["## 六、质量红线自检（R12）", "",
             f"- 结论：{'通过' if result['passed'] else '命中一票否决项（严格模式下阻断）'}；"
             f"error={c['error']} warning={c['warning']}；严格模式={result['strict']}",
             f"- 接口覆盖：{result['coverage_ratio']:.1%}（红线 {result['coverage_redline']:.0%}）",
             f"- 业务验收主路径：{roles['business_acceptance']['source']}"
             f"（已发布 {len(roles['business_acceptance']['published_scenarios'])} 个）",
             f"- 补充覆盖：{roles['supplementary_coverage']['source']}"
             f"（{roles['supplementary_coverage']['count']} 个）", ""]
    if result["veto"]:
        lines += ["一票否决项：", ""]
        lines += [f"- `{f['code']}` {f['scenario_id']} {f['step']}: {f['detail']}"
                  for f in result["veto"][:30]]
        lines.append("")
    lines += ["完整清单见 `quality_redlines.json`。", ""]
    return lines
