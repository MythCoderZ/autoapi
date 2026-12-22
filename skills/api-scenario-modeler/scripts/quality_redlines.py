"""R12：质量红线可执行自检（落地 patterns/quality-red-lines.md 的 7 类清单）。

审查 10.4 指出：`quality-red-lines.md` 的 7 类自检（含「P0 无 DB 断言降 P1」
「覆盖 ≥ ODG 节点 × 70%」）没有执行代码。本模块把它变成产物门禁：
  - 默认生成 `quality_redlines.json` 并写入 modeling_notes.md 摘要，不阻断主流程；
  - `--strict-redlines` 下命中「一票否决项」时 modeler 返回 3，禁止交给 runner；
  - 明确两张定位：人工确认 `flow_chains.yaml`（scenarios/flow）= 业务验收主路径，
    自动 ODG/CRUD/pairwise 场景 = 补充覆盖，不得冒充业务验收。

自检只读，不改动场景。schema 严格校验（§1）在本模块前置执行，与 runner 侧
validate_scenario_schema 使用同一份 schema 文件与同一套校验库（jsonschema），
确保「Schema 校验失败绝对不能交给 runner」在产出前就 fail closed。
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
# 真实残留占位符：排除 ${var}（前面是 $ 的是合法变量引用，不是残留）
_PLACEHOLDER_RE = re.compile(r"(?<!\$)\{[A-Za-z_][A-Za-z0-9_]*\}")
_PRIORITIES = {"P0", "P1", "P2", "P3"}
_ON_FAILURE = {"abort", "continue"}
_BUILTIN_VARS = {"timestamp", "uuid", "rand4", "i"}
# 一票否决项（quality-red-lines.md 文末）：这些必须修复后才允许发布
VETO_CODES = {
    "schema_validation_failed", "variable_ref_broken", "p0_no_db_assert",
    "db_assert_bad_table", "depends_on_missing", "invalid_priority",
    "invalid_on_failure", "invalid_variable_name", "destructive_operation",
    "plaintext_credential",
}
_COVERAGE_RATIO_MIN = 0.70
_MAX_STEPS = 50
# §6 鲁棒性：step 未声明 timeout_ms 时 schema 默认 30000ms，属合规；
# 只有显式声明且超出合理区间才告警，避免对每个 step 制造噪声。
_TIMEOUT_MIN_MS = 1000
_TIMEOUT_MAX_MS = 300000
# 需 teardown 回滚的写操作（DB 写证据由 registry 提供，不只看 HTTP method）
_DB_WRITE_OPS = {"CREATE", "INSERT", "UPDATE", "DELETE", "WRITE"}


def _schema_validator() -> tuple[object | None, str]:
    """加载与 runner 同一份 scenario schema 的 Draft7Validator。

    返回 (validator, err)：jsonschema 不可用/schema 缺失时 validator=None，
    err 说明原因（此时 schema 校验降级为 warning，不误杀老环境）。
    """
    try:
        import jsonschema
        from jsonschema import Draft7Validator
    except ImportError as exc:
        return None, f"jsonschema 不可用: {exc}"
    schema_path = Path(__file__).resolve().parents[1] / "schemas" / "scenario_yaml.schema.json"
    if not schema_path.is_file():
        return None, f"schema 文件缺失: {schema_path}"
    try:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        Draft7Validator.check_schema(schema)
        return Draft7Validator(schema), ""
    except Exception as exc:  # schema 本身损坏 → 不静默跳过
        return None, f"schema 损坏: {exc}"


def _db_write_api_ids(registry: dict) -> set[str]:
    """registry 中带 DB 写证据的接口 id（用于收敛写操作告警）。"""
    out: set[str] = set()
    for intf in (registry or {}).get("interfaces") or []:
        ops = [str(t.get("operation") or "").upper()
               for t in ((intf.get("db") or {}).get("tables_touched") or [])
               if isinstance(t, dict)]
        if any(op in _DB_WRITE_OPS for op in ops):
            out.add(str(intf.get("id") or ""))
            out.add(f"{str(intf.get('method') or '').upper()} {intf.get('full_path') or ''}")
    return out


def _is_prep_step(st: dict) -> bool:
    """准备/清理步骤（如 prep_register）不算业务写证据，避免全场景误报。"""
    tags = {str(t) for t in (st.get("tags") or [])}
    name = str(st.get("name") or "")
    return bool(tags & {"prep", "teardown", "cleanup"}) or name.startswith(("prep_", "cleanup_"))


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


def check_scenario(sc: dict, registry: dict, odg: dict,
                   validator: object | None = None,
                   schema_err: str = "",
                   db_write_ids: set[str] | None = None) -> list[dict]:
    """单场景 1~6 类自检（第 7 类输出完整性在 run_quality_redlines 里做批次级检查）。

    validator/schema_err 由批次级入口一次性构造注入；db_write_ids 为 registry
    中有 DB 写证据的接口集合，用于区分「真写操作」与「HTTP 方法碰巧是 POST」。
    """
    sid = str(sc.get("scenario_id") or "")
    steps = _steps(sc)
    findings: list[dict] = []
    add = lambda cat, code, sev, step="", detail="": findings.append(  # noqa: E731
        _finding(cat, code, sev, sid, step, detail))

    # 1. 契约合规 —— §1 首条：JSON Schema 严格校验失败绝不交给 runner（一票否决）
    if validator is not None:
        errors = sorted(validator.iter_errors(sc), key=lambda e: list(e.path))
        if errors:
            brief = "; ".join(
                f"{'.'.join(str(p) for p in e.path) or '$'}: {e.message[:120]}"
                for e in errors[:5])
            add("1-contract", "schema_validation_failed", "error", "",
                f"schema 校验失败 {len(errors)} 处（禁止交给 runner）: {brief}")
    elif schema_err:
        add("1-contract", "schema_validator_unavailable", "warning", "",
            f"schema 校验不可用，本场景未做 schema 前置校验: {schema_err}")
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
        if _PLACEHOLDER_RE.search(str(st.get("path") or "")):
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
        api_id = str(st.get("_api_id") or st.get("api_id") or "")
        method_path = f"{method} {st.get('path') or ''}"
        # 仅当 registry 证明该接口确有 DB 写证据时才要求 db_asserts，
        # 避免把纯读/转发/无落库接口（如 register-prep、auth/logout）误判为「无法验证数据落地」。
        has_db_write = (db_write_ids is not None and not _is_prep_step(st)
                        and (api_id in db_write_ids or method_path in db_write_ids))
        if method in ("POST", "PUT", "PATCH", "DELETE") and not dba and has_db_write:
            add("3-assertion", "write_step_no_db_assert", "warning", sname,
                f"{method} 业务关键 step（registry 证有 DB 写）无 db_asserts，无法验证数据落地")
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
        # 仅当场景确有 DB 写证据时才要求清理；纯读/无落库场景不制造噪声。
        _sc_has_db_write = any(
            not _is_prep_step(st)
            and str(st.get("_api_id") or st.get("api_id") or "") in (db_write_ids or set())
            for st in steps)
        if _sc_has_db_write:
            add("5-security", "no_teardown_cleanup", "warning", "",
                "场景含 DB 写操作但 teardown 无 db_cleanup_after / cleanup 步骤，测试数据可能残留")
    # 6. 执行鲁棒性
    # 6.1 非幂等操作（有 DB 写证据的 POST/PUT/DELETE）在 teardown 中可回滚
    teardown = sc.get("teardown") or {}
    has_rollback = bool(teardown.get("db_cleanup_after")
                        or (sc.get("cleanup") or {}).get("steps"))
    write_steps = [
        st for st in steps
        if str(st.get("method") or "GET").upper() in ("POST", "PUT", "PATCH", "DELETE")
        and not _is_prep_step(st)
        and (db_write_ids is not None
             and (str(st.get("_api_id") or st.get("api_id") or "") in db_write_ids
                  or f"{str(st.get('method') or '').upper()} {st.get('path') or ''}" in db_write_ids))
    ]
    if write_steps and not has_rollback:
        add("6-robustness", "non_idempotent_no_rollback", "warning", "",
            f"含 {len(write_steps)} 个 DB 写操作但 teardown 无回滚（db_cleanup_after/cleanup steps）")
    # 6.2 外部依赖（remote_calls）在 setup 中有前置检查
    ext_calls = set()
    for st in steps:
        api_id = str(st.get("_api_id") or st.get("api_id") or "")
        for intf in (registry or {}).get("interfaces") or []:
            if str(intf.get("id") or "") == api_id:
                for rc in (intf.get("remote_calls") or []):
                    target = rc.get("target") or rc.get("name") or rc.get("url") or ""
                    if target:
                        ext_calls.add(str(target))
                break
    setup = sc.get("setup") or {}
    has_precheck = bool(setup.get("steps") or setup.get("prechecks")
                        or setup.get("health_check") or setup.get("external_checks"))
    if ext_calls and not has_precheck:
        add("6-robustness", "external_dependency_no_precheck", "warning", "",
            f"涉及外部调用 {sorted(ext_calls)[:3]} 但 setup 无前置检查")
    # 6.3 每 step 显式 timeout_ms 须合理（未声明走 schema 默认 30000ms，不告警）
    for st in steps:
        sname = str(st.get("name") or "")
        if "timeout_ms" in st:
            t = st["timeout_ms"]
            if not isinstance(t, (int, float)) or isinstance(t, bool) \
                    or t < _TIMEOUT_MIN_MS or t > _TIMEOUT_MAX_MS:
                add("6-robustness", "timeout_ms_unreasonable", "warning", sname,
                    f"timeout_ms={t!r} 不在 [{_TIMEOUT_MIN_MS}, {_TIMEOUT_MAX_MS}]")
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
    validator, schema_err = _schema_validator()
    db_write_ids = _db_write_api_ids(registry)
    for sc in scenarios or []:
        if isinstance(sc, dict):
            findings.extend(check_scenario(sc, registry, odg, validator=validator,
                                           schema_err=schema_err,
                                           db_write_ids=db_write_ids))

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
        "schema_check": {
            "enabled": validator is not None,
            "error": schema_err,
            "veto_codes": sorted(VETO_CODES),
        },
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
