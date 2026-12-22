"""API Scenario Runner — 主入口。

已拆分为 engine/ 子模块:
  engine.variable_pool  → VariablesPool
  engine.auth_handler   → AuthHandler
  engine.jsonpath_engine → jsonpath_get
  engine.assertion_engine → run_*_assertion, _compare, _safe_truncate
  engine.db_helper      → DbHelper, run_db_asserts
  engine.extractor      → extract_vars, _safe_eval_condition, _expand_steps
  engine.step_executor  → execute_step, _classify_failure, _do_http_request, _quick_assert
  engine.security_check → _env_safety_check, _step_safety_check

公开 API 保持不变: run_scenario(), execute_step(), VariablesPool, AuthHandler, DbHelper, jsonpath_get, etc.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import yaml

# 环境依赖校验：bootstrap 位于 api-test-pipeline/（编排层），子项目单独运行也引用之。
try:
    _broot = Path(__file__).resolve().parent.parent.parent  # API 根
    sys.path.insert(0, str(_broot / "api-test-pipeline"))
    from bootstrap import ensure_deps
    if not ensure_deps(require_http=True):
        log.error("engine 执行所需依赖缺失且自动安装失败，请手动安装：pip install requests jsonschema")
        sys.exit(3)
except ImportError:
    log.error("bootstrap 缺失，无法校验依赖；请确认 api-test-pipeline 包含 bootstrap.py")

from engine.variable_pool import VariablesPool
from engine.auth_handler import AuthHandler
from engine.jsonpath_engine import jsonpath_get
from engine.assertion_engine import (
    _compare,
    _safe_truncate,
    run_header_assertions,
    run_jsonpath_assertions,
    run_schema_assertion,
    run_status_assertion,
)
from engine.db_helper import DbHelper, run_db_asserts
from engine.extractor import (
    ConditionEvaluationError,
    _expand_steps,
    _safe_eval_condition,
    extract_vars,
)
from engine.security_check import _env_safety_check, _step_safety_check
from engine.step_executor import (
    _classify_failure,
    _collect_var_refs,
    _do_http_request,
    _quick_assert,
    configure_throttle,
    current_throttle,
    execute_step,
)
from engine.self_heal import execute_step_with_self_heal
from engine.preflight_lint import aggregate, lint_scenario
from engine.output_lock import OutputLock, OutputLockError
from engine.failure_tracker import FailureTracker
from engine.predict import Predictor
from engine.evolution import EvolutionEngine
from engine.capability_matrix import reconcile as reconcile_capabilities
from engine.selector import select_cases
from engine.hermetic import hermetic_validate
from engine.telemetry import LLMCostLedger
from engine.fixtures import load_fixtures
from engine.confidence import build_confidence, summarize_confidence

try:
    from schema_validator import validate as validate_scenario_schema
except ImportError:  # pragma: no cover - 直接以包方式导入时兜底
    validate_scenario_schema = None

SCENARIO_SCHEMA_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "api-scenario-modeler", "schemas", "scenario_yaml.schema.json",
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("engine")


# ──────────────────────────────────────────────────────────────────────────────
# 失败治理：缺陷 vs 观察 分桶口径（N1）
# 仅"产品缺陷"（real_bug）计入缺陷，其余（环境/脚本/未知等）作为观察项，
# 避免环境/鉴权异常被误判为接口缺陷、压低成功率、误导 detector 剪枝。
# ──────────────────────────────────────────────────────────────────────────────
DEFECT_CATEGORIES = {"real_bug"}

# N26：depends_on 视为满足的上游状态（其余状态一律级联跳过，不计缺陷）
_DEPENDENCY_OK = {"passed", "SELF_HEALED"}


def _skipped_step(step: dict, evidence_kind: str, category: str,
                  evidence: list[str], extra: dict | None = None) -> dict:
    """构造"未执行"步骤报告（fixture 未解析 / 上游依赖未通过）。"""
    sr = {
        "name": step.get("name"),
        "phase": "steps",
        "api_id": step.get("_api_id", ""),
        "method": step.get("method", "GET"),
        "path": step.get("path", "/"),
        "evidence_kind": evidence_kind,
        "status": "skipped",
        "evidence_state": "not_run",
        "dependency_skipped": True,
        "assertions": [],
        "failure_classification": {
            "category": category,
            "evidence": evidence,
            "confidence": 0.9,
        },
        "message": evidence[-1] if evidence else "",
        "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    if extra:
        sr.update(extra)
    return sr


def _fold_path_template(api_id: str) -> str:
    """将接口 id 归一化为 'METHOD /path'，并把路径段的数字/占位符折叠为 {param}。

    例：'GET /api/orders/123@OrderController:53' -> 'GET /api/orders/{param}'
        'GET /api/orders/{id}@OrderController:53' -> 'GET /api/orders/{param}'
        'GET /api/files/{filename:.+}@FileController:34' -> 'GET /api/files/{param}'

    B2：多段占位符（如 {module:.+} / {path:**}）可匹配一段或多段，折叠为 {param+}，
    与单段 {param} 区分，避免把多段动态前缀误判为未覆盖；仅在模板声明多段占位时启用。
    """
    prefix = api_id.split("@")[0] if "@" in api_id else api_id
    parts = prefix.split()
    if len(parts) != 2:
        return prefix
    method, path = parts
    segs = []
    for seg in path.split("/"):
        if not seg:
            segs.append(seg)
            continue
        # 多段占位符：{module:.+} / {path:**} / {rest:.*} 等（正则含 .+ / .* / **）
        if "{" in seg and any(tok in seg for tok in (":.+", ":.*", ":**", "**")):
            segs.append("{param+}")
        # 单段占位符形态：{id} / {id:.+} 等；数字形态：123 / 42
        elif "{" in seg or seg.isdigit():
            segs.append("{param}")
        else:
            segs.append(seg)
    return f"{method} {'/'.join(segs)}"


def _path_matches(step_prefix: str, registry_prefix: str) -> bool:
    """B2：判断 step 归一化前缀是否匹配 registry 前缀（支持多段 {param+} 通配）。

    保守策略：仅当 registry 前缀含 {param+} 时启用多段通配，其余走精确相等，
    避免过度合并不同端点。多段 {param+} 匹配 1 段或多段。
    """
    if step_prefix == registry_prefix:
        return True
    if "{param+}" not in registry_prefix:
        return False
    try:
        sp = step_prefix.split()
        rp = registry_prefix.split()
        if len(sp) != 2 or len(rp) != 2 or sp[0] != rp[0]:
            return False
        s_segs = sp[1].split("/")
        r_segs = rp[1].split("/")
        # 递归匹配：{param+} 可吞掉 1..N 段
        def _match(si: int, ri: int) -> bool:
            if ri == len(r_segs):
                return si == len(s_segs)
            r = r_segs[ri]
            if r == "{param+}":
                # 吞掉至少 1 段，尝试所有可能长度
                for k in range(si + 1, len(s_segs) + 1):
                    if _match(k, ri + 1):
                        return True
                return False
            if si >= len(s_segs):
                return False
            s = s_segs[si]
            if r in ("{param}",) or s == r:
                return _match(si + 1, ri + 1)
            return False
        return _match(0, 0)
    except Exception as exc:  # L5：前缀格式异常按不匹配处理，但留痕便于排查
        log.debug("prefix 匹配降级为不匹配: step=%r registry=%r (%s)",
                  step_prefix, registry_prefix, exc)
        return False


def _effective_assertion_count(step: dict) -> int:
    """有效断言数（N16）：忽略 status_code/schema 的占位断言（未声明断言时默认返回）。"""
    count = 0
    for a in step.get("assertions") or []:
        if a.get("placeholder"):
            continue
        count += 1
    return count + len(step.get("db_results") or [])


_WEAK_ASSERTION_TYPES = {"status_code"}


def _assertion_strength(step: dict, allow_weak: bool = False) -> str:
    """断言强度（N29）：verified / weak / not_verified / not_executed。

    weak = 只声明了 status_code 这类「HTTP 成功即通过」的弱断言（占位断言不计）；
    verified = 至少一条业务断言（jsonpath/header/body/db/非占位 schema 等）。
    allow_weak=True 为显式逃生口：把 weak 按 verified 记账，恢复历史口径。
    """
    if step.get("evidence_state") != "executed":
        return "not_executed"
    # Z1：数据侧取证不可用（声明了 db_asserts 但查不了库/锚定值缺失）→ 不计 verified
    if (step.get("data_evidence") or {}).get("unavailable"):
        return "not_verified"
    if step.get("db_results"):
        return "verified"
    effective = [a for a in step.get("assertions") or [] if not a.get("placeholder")]
    if not effective:
        return "not_verified"
    if all(a.get("type") in _WEAK_ASSERTION_TYPES for a in effective):
        return "verified" if allow_weak else "weak"
    return "verified"


def _match_known_issue(tracker, api_id: str) -> dict | None:
    """N5/N12：按原始 id 与归一化前缀匹配已发布已知问题。"""
    if tracker is None or not api_id:
        return None
    for candidate in {api_id, _fold_path_template(api_id)}:
        hit = tracker.match_known_issue(candidate)
        if hit:
            return hit
    return None


def _api_is_quarantined(tracker, api_id: str) -> bool:
    """N2 隔离判定：状态机可能以原始 id 或归一化前缀为键，两者都查。

    与 _match_known_issue 同构，避免"更新用原始 id、查询用折叠前缀"造成漏判。
    """
    if tracker is None or not api_id:
        return False
    return any(tracker.is_quarantined(candidate)
               for candidate in {api_id, _fold_path_template(api_id)})


def _scenario_api_ids(scenario: dict) -> list[str]:
    """收集场景内所有 step 声明的接口 id（去重，保持顺序）。"""
    ids: list[str] = []
    for s in scenario.get("steps") or []:
        aid = s.get("_api_id") or s.get("api_id")
        if aid and aid not in ids:
            ids.append(aid)
    return ids


def _scenario_is_quarantined(tracker, scenario: dict) -> bool:
    """场景是否属于隔离簇：所有声明接口都已被隔离才算（避免误杀混合场景）。"""
    ids = _scenario_api_ids(scenario)
    if tracker is None or not ids:
        return False
    return all(_api_is_quarantined(tracker, a) for a in ids)


# ──────────────────────────────────────────────────────────────────────────────
# 8. 场景主执行流程
# ──────────────────────────────────────────────────────────────────────────────

def collect_runtime_knowledge(business_knowledge: dict | None,
                              reports: list[dict]) -> list[dict]:
    """A4：把 `layer=runtime`（运行时控制）的人工业务规则挂到本轮执行过的接口上。

    只做运行时提醒与留证：不自动生成断言、不改静态 confidence、不阻断执行；
    条目未落到本轮接口时不出现在结果里，默认（无 business_knowledge）返回空。
    """
    entries = [e for e in (business_knowledge or {}).get("entries") or []
               if isinstance(e, dict) and e.get("layer") == "runtime"]
    if not entries:
        return []
    executed: set[str] = set()
    for report in reports or []:
        for step in report.get("steps") or []:
            api_id = step.get("api_id") or step.get("_api_id")
            if api_id:
                executed.add(str(api_id))
    out: list[dict] = []
    for entry in entries:
        api_id = str(entry.get("api_id") or "")
        if api_id not in executed:
            continue
        out.append({
            "api_id": api_id,
            "kind": entry.get("kind"),
            "field": entry.get("field"),
            "claim": entry.get("claim"),
            "confirmed_by": entry.get("confirmed_by") or entry.get("by") or "",
            "status": "unverified",
            "note": "运行时人工规则：本轮未自动断言，需在断言/flow_data 中显式落实后核对",
        })
    return out


def collect_unresolved_links(reports: list[dict]) -> list[dict]:
    """M2：收集未解析必需入参（flow 模式禁止静默填默认值，runner 侧留证）。

    仅统计被 `needs_input` 门禁阻断、请求未发送的步骤；默认路径（无此类步骤）返回空，
    报告不新增字段。条数与 review_queue 的 `flow_data_required` 一一对应（同一 input_key），
    二者以 modeler 的 flow_plan 为单一事实来源，此处只做执行期回执，不重复建账。
    """
    links: list[dict] = []
    for report in reports or []:
        for step in report.get("steps") or []:
            if not step.get("needs_input"):
                continue
            links.append({
                "scenario_id": report.get("scenario_id"),
                "step_name": step.get("name"),
                "api_id": step.get("api_id") or step.get("_api_id") or "",
                "input_key": step.get("input_key") or "",
                "path": step.get("path") or "",
                "status": step.get("status") or "",
                "note": "缺少可信来源：未填默认值、未发请求；补充 flow_data.yaml 后重跑",
            })
    return links

def _run_phase_steps(steps: list[dict], phase_name: str, base_url: str,
                     vars_pool: VariablesPool, auth_handler: AuthHandler,
                     db_helper: DbHelper, abort_on_failure: bool,
                     env_blocked_heuristic: bool = True,
                     allow_extract_deep_search: bool = False,
                     require_db_anchor: bool = True) -> tuple[list[dict], bool]:
    """执行 prep / cleanup 阶段步骤，返回 (结果列表, 是否失败)。"""
    results: list[dict] = []
    failed = False
    for step in steps:
        evidence_kind = step.get("evidence_kind", "fact")
        if evidence_kind == "plan":
            results.append({"name": step.get("name"), "phase": phase_name,
                            "status": "SKIPPED_PLAN_ONLY", "evidence_kind": "plan"})
            continue
        try:
            sr = execute_step(step, base_url, vars_pool, auth_handler, db_helper,
                              evidence_kind, phase=phase_name,
                              env_blocked_heuristic=env_blocked_heuristic,
                              allow_extract_deep_search=allow_extract_deep_search,
                              require_db_anchor=require_db_anchor)
        except Exception as exc:
            sr = {"name": step.get("name"), "phase": phase_name, "status": "failed",
                  "evidence_kind": evidence_kind,
                  "error": {"type": type(exc).__name__, "message": str(exc)}}
        if sr["status"] in ("failed", "failed_inference_assertion"):
            sr["failure_classification"] = _classify_failure(
                sr, step, results, env_blocked_heuristic=env_blocked_heuristic)
            failed = True
        results.append(sr)
        if failed and abort_on_failure:
            break
    return results, failed


def run_scenario(scenario: dict, base_url: str, output_dir: str,
                 db_config: dict | None = None,
                 role_name: str = "default",
                 state_path: str | None = None,
                 tracker: "FailureTracker | None" = None,
                 dry_run: bool = False,
                 allow_incomplete: bool = False,
                 allow_weak_assertions: bool = False,
                 env_blocked_heuristic: bool = True,
                 allow_extract_deep_search: bool = False,
                 data_provenance: bool = False,
                 require_db_anchor: bool = True,
                 allow_cleanup_failure: bool = False) -> dict:
    """完整执行一个 scenario yaml, 返回 execution_report。

    R2：require_db_anchor 默认 True，DB 断言必须锚定本次链路（或显式降级）。
    R1：allow_cleanup_failure 默认 False，cleanup 失败影响场景结论与退出码。
    """
    scenario_id = scenario.get("scenario_id", "unknown")
    description = scenario.get("description", "")
    priority = scenario.get("priority", "P1")
    steps = scenario.get("steps", [])
    on_failure = scenario.get("on_failure", "abort")

    vars_pool = VariablesPool()
    vars_pool.load_from_scenario(scenario.get("variables"))

    auth_handler = AuthHandler(vars_pool, base_url=base_url, roles=scenario.get("roles"))
    db_helper = DbHelper(db_config)

    ec_dist = {"fact": 0, "inference": 0, "plan": 0, "missing": 0}
    for step in steps:
        ek = step.get("evidence_kind", "fact")
        ec_dist[ek] = ec_dist.get(ek, 0) + 1

    safety_warnings = _env_safety_check(base_url)

    execution_report: dict = {
        "scenario_id": scenario_id,
        "role": role_name,
        "evidence_kind": "execution",
        "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "base_url": base_url,
        "priority": priority,
        "description": description,
        "on_failure": on_failure,
        "evidence_distribution": ec_dist,
        "safety_warnings": safety_warnings,
        "steps": [],
        "setup": [],
        "teardown": [],
        "summary": {"total": len(steps), "passed": 0, "failed": 0, "skipped_plan": 0},
        "final_status": "unknown",
    }
    # K4：一次性变更探针（ephemeral）。标记后不进入覆盖率分子/分母，单独记账。
    _ephemeral = bool(scenario.get("ephemeral"))
    if _ephemeral:
        execution_report["ephemeral"] = True

    setup = scenario.get("setup") or {}
    for api_dbl in setup.get("api_double_check", []):
        try:
            resp = _do_http_request(api_dbl.get("method", "GET"),
                                    base_url + api_dbl.get("path", "/"), {}, {}, None, 10)
            execution_report["setup"].append({"name": api_dbl.get("name"), "passed": resp.status_code < 500,
                                             "status_code": resp.status_code})
        except Exception as exc:
            execution_report["setup"].append({"name": api_dbl.get("name"), "passed": False, "error": str(exc)})

    for sql in setup.get("db_cleanup_before", []) or []:
        execution_report["setup"].append(
            {"name": "db_cleanup_before", **db_helper.execute_cleanup(sql, vars_pool)}
        )

    # N25：数据构造三档分类（A 构造 / B 真实 / C 可复用）。放在 setup 清理之后、
    # 任何 step 执行之前统一求值，避免 B 档查到的真实数据被清理语句删除。
    fixtures_info = load_fixtures(scenario.get("fixtures"), vars_pool, db_helper)
    blocked_fixture_vars = set(fixtures_info.get("unresolved") or [])
    execution_report["fixtures"] = fixtures_info

    # ── prep 阶段：依赖准备链（register/login → create FK 资源），失败则主链路不执行 ──
    prep_cfg = scenario.get("prep") or {}
    prep_steps = _expand_steps(prep_cfg.get("steps") or [], vars_pool)
    prep_results, prep_failed = _run_phase_steps(
        prep_steps, "prep", base_url, vars_pool, auth_handler, db_helper, abort_on_failure=True,
        env_blocked_heuristic=env_blocked_heuristic,
        allow_extract_deep_search=allow_extract_deep_search,
        require_db_anchor=require_db_anchor
    )
    execution_report["prep"] = {"strategy": prep_cfg.get("strategy", ""), "steps": prep_results}

    steps = _expand_steps(steps, vars_pool)

    if prep_failed:
        for step in steps:
            execution_report["steps"].append({
                "name": step.get("name"), "status": "SKIPPED_PREP_FAILED",
                "evidence_kind": step.get("evidence_kind", "fact"),
                "message": "prep 阶段失败，主链路未执行",
            })
        steps = []

    should_abort = False
    condition_context: dict = {}
    _failed_producers: set[str] = set()
    # N26：按 step 名称记录已执行状态，供 depends_on 级联判定（重名时最后一次状态生效）
    prev_status: dict[str, str] = {}
    if len({s.get("name") for s in steps}) != len(steps):
        log.warning("场景 %s 存在重名 step，depends_on 将按最后一次状态解析", scenario_id)

    for i, step in enumerate(steps):
        if should_abort:
            sr = {"name": step.get("name"), "status": "SKIPPED_ABORTED", "evidence_kind": step.get("evidence_kind", "fact")}
            execution_report["steps"].append(sr)
            prev_status[step.get("name")] = sr["status"]
            continue

        cond = step.get("condition") or step.get("if")
        if cond:
            try:
                _cond_ok = _safe_eval_condition(str(cond), condition_context)
            except ConditionEvaluationError as exc:
                # P1-11：条件表达式无效/求值异常 → fail closed，阻断该步骤而非默认执行
                sr = {"name": step.get("name"), "status": "blocked",
                      "evidence_kind": step.get("evidence_kind", "fact"),
                      "evidence_state": "blocked",
                      "condition": cond,
                      "message": f"condition 无法求值（fail-closed）: {exc}",
                      "failure_classification": {
                          "category": "invalid_condition",
                          "evidence": [f"condition: {cond}", str(exc),
                                       "未执行：无效条件不应默认放行"],
                          "confidence": 0.95,
                      }}
                execution_report["steps"].append(sr)
                prev_status[step.get("name")] = sr["status"]
                continue
            if not _cond_ok:
                sr = {"name": step.get("name"), "status": "SKIPPED_CONDITION",
                      "evidence_kind": step.get("evidence_kind", "fact"),
                      "condition": cond,
                      "message": "condition 不满足 → 跳过"}
                execution_report["steps"].append(sr)
                prev_status[step.get("name")] = sr["status"]
                continue

        parallel_cfg = step.get("parallel")
        if isinstance(parallel_cfg, dict) and parallel_cfg.get("steps"):
            para_steps = parallel_cfg["steps"]
            para_name = step.get("name", "parallel_block")
            continue_on_error = parallel_cfg.get("continue_on_error", False)
            max_workers = parallel_cfg.get("max_workers", min(8, len(para_steps)))

            def _run_one(ps):
                try:
                    return execute_step_with_self_heal(
                        ps, base_url, vars_pool, auth_handler, db_helper,
                        ps.get("evidence_kind", "fact"), scenario=scenario,
                        env_blocked_heuristic=env_blocked_heuristic,
                        allow_extract_deep_search=allow_extract_deep_search,
                        require_db_anchor=require_db_anchor)
                except Exception as exc:
                    return {"name": ps.get("name"), "status": "failed",
                            "evidence_kind": ps.get("evidence_kind", "fact"),
                            "error": {"type": type(exc).__name__, "message": str(exc)}}

            pre_count = len(execution_report["steps"])
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = {pool.submit(_run_one, ps): ps for ps in para_steps}
                for fut in as_completed(futures):
                    ps = futures[fut]
                    sr = fut.result()
                    sr["parallel_of"] = para_name
                    evidence_kind = ps.get("evidence_kind", "fact")
                    if sr["status"] in ("failed", "failed_inference_assertion"):
                        sr["failure_classification"] = _classify_failure(
                            sr, ps, execution_report["steps"][:pre_count],
                            env_blocked_heuristic=env_blocked_heuristic
                        )
                        _known = _match_known_issue(
                            tracker, sr.get("api_id") or ps.get("_api_id", ""))
                        if _known:
                            sr["failure_classification"] = {
                                "category": "known_issue",
                                "evidence": [f"命中已发布已知问题 {_known.get('id')}"],
                                "confidence": 0.95,
                                "known_issue_id": _known.get("id"),
                            }
                    execution_report["steps"].append(sr)
                    prev_status[sr.get("name")] = sr.get("status", "")

            failed_in_para = [s for s in execution_report["steps"][pre_count:]
                              if s.get("status") in ("failed", "failed_inference_assertion")]
            if failed_in_para and not continue_on_error:
                should_abort = True
            condition_context["parallel_failed"] = bool(failed_in_para)
            continue

        evidence_kind = step.get("evidence_kind", "fact")

        # flow 模式：存在未解析必需入参的步骤默认拒绝发送，避免用臆造默认值制造假通过。
        # 仅显式 --allow-incomplete 才执行，且该步结果标 blocked/不计入通过率。
        if step.get("needs_input") and not allow_incomplete:
            sr = _skipped_step(
                step, evidence_kind, "user_input_required",
                [f"缺少用户提供的必需入参: {step.get('input_key') or '-'}",
                 "请求未发送，需在 flow_data.yaml 补充后重跑"],
                {"evidence_state": "blocked", "needs_input": True,
                 "input_key": step.get("input_key") or ""},
            )
            execution_report["steps"].append(sr)
            prev_status[step.get("name")] = sr["status"]
            continue

        if evidence_kind == "plan":
            sr = {"name": step.get("name"), "status": "SKIPPED_PLAN_ONLY",
                  "evidence_kind": "plan", "message": "Evidence Contract: plan 类型 step 跳过执行"}
            execution_report["steps"].append(sr)
            execution_report["summary"]["skipped_plan"] += 1
            prev_status[step.get("name")] = sr["status"]
            continue

        # P2-3: 负向规则前提可满足性运行期复核 —— schema 硬校验通过 ≠ 规则前提成立。
        # 生成期标记 not_reproducible（如 N8_001 需 HiddenHttpMethodFilter、N5_003 资源
        # id 与种子冲突）的步骤，其前提与目标应用实际行为不符，断言必然落空，只会
        # 产生系统性假失败。此处跳过并显式标注，不计入失败统计，避免污染缺陷率。
        applicability = step.get("applicability")
        if applicability == "not_reproducible":
            sr = {"name": step.get("name"), "status": "SKIPPED_NOT_REPRODUCIBLE",
                  "evidence_kind": evidence_kind,
                  "applicability": applicability,
                  "message": step.get("applicability_reason")
                            or "负向规则前提与目标应用实际行为不符，跳过执行"}
            execution_report["steps"].append(sr)
            prev_status[step.get("name")] = sr["status"]
            continue

        # N25：required fixture 未解析 → 消费该变量的 step 不执行（前置数据缺失，非接口缺陷）
        if blocked_fixture_vars:
            refs = _collect_var_refs({
                "path": step.get("path"),
                "request": step.get("request") or {},
                "param_override": step.get("param_override") or {},
            })
            hit = sorted(set(refs) & blocked_fixture_vars)
            if hit:
                sr = _skipped_step(
                    step, evidence_kind, "dependency_skipped",
                    [f"fixture 未解析: {', '.join(hit)}",
                     "测试数据前置条件不满足，跳过（不计缺陷）"],
                    {"skipped_by_fixture": hit},
                )
                execution_report["steps"].append(sr)
                prev_status[step.get("name")] = sr["status"]
                continue

        # N26：显式 depends_on 级联 —— 上游未通过则本 step 不执行，标 dependency_skipped。
        deps = step.get("depends_on") or []
        if deps:
            missing = [d for d in deps if d not in prev_status]
            not_ok = [d for d in deps
                      if d in prev_status and prev_status[d] not in _DEPENDENCY_OK]
            if missing or not_ok:
                if missing:
                    category = "dependency_unresolved"
                    evidence = [f"前置 step 未定义或尚未执行: {', '.join(missing)}",
                                "请求未发送（依赖声明不成立，非接口缺陷）"]
                else:
                    category = "dependency_skipped"
                    evidence = [f"上游 step 未通过: "
                                + ", ".join(f"{d}={prev_status[d]}" for d in not_ok),
                                "级联跳过（不计缺陷）"]
                sr = _skipped_step(
                    step, evidence_kind, category, evidence,
                    {"depends_on": deps, "skipped_by": missing + not_ok},
                )
                execution_report["steps"].append(sr)
                prev_status[step.get("name")] = sr["status"]
                continue

        sr = execute_step_with_self_heal(step, base_url, vars_pool, auth_handler, db_helper,
                                         evidence_kind, failed_producers=_failed_producers,
                                         scenario=scenario,
                                         env_blocked_heuristic=env_blocked_heuristic,
                                         allow_extract_deep_search=allow_extract_deep_search,
                                         require_db_anchor=require_db_anchor)
        if _ephemeral:
            sr["ephemeral"] = True

        # D3：值来源留痕（默认不输出）。猜出来的值可以发请求，但需单独记账，
        # 不与"约束/真实数据推导"的值混为一谈。
        if data_provenance and step.get("data_provenance"):
            _prov = [p for p in step["data_provenance"] if isinstance(p, dict)]
            sr["data_provenance"] = _prov
            _guessed = [p for p in _prov if p.get("guessed")]
            if _guessed:
                sr["data_evidence"] = {
                    **(sr.get("data_evidence") or {}),
                    "guessed_fields": [p.get("field") for p in _guessed],
                    "guessed_note": "猜测值不作为通过证据（不代表接口正确性）",
                }
        # D5：业务一致性候选随 --data-provenance 一并留痕（断言引擎不支持算术，
        # 故只是待人工确认的候选，不参与 passed 判定）。
        if data_provenance and step.get("consistency_candidates"):
            sr["consistency_candidates"] = [
                c for c in step["consistency_candidates"] if isinstance(c, dict)]

        if sr["status"] in ("failed", "failed_inference_assertion"):
            sr["failure_classification"] = _classify_failure(
                sr, step, execution_report["steps"],
                env_blocked_heuristic=env_blocked_heuristic
            )
            # N5/N12：命中已发布已知问题 → 直接归 known_issue（观察项，不计缺陷）。
            # draft 不参与匹配，避免"未确认的猜测"掩盖真实回归。
            _known = _match_known_issue(tracker, sr.get("api_id") or step.get("_api_id", ""))
            if _known:
                sr["failure_classification"] = {
                    "category": "known_issue",
                    "evidence": [
                        f"命中已发布已知问题 {_known.get('id')}"
                        + (f": {_known.get('description')}" if _known.get("description") else "")
                    ],
                    "confidence": 0.95,
                    "known_issue_id": _known.get("id"),
                }
            # P0-7: 记录失败的生产者，供下游 ctx 依赖步骤判定为 skipped
            _failed_producers.add(f"{step.get('method', 'GET').upper()} {step.get('path', '')}")
            if step.get("api_id"):
                _failed_producers.add(step["api_id"])

        execution_report["steps"].append(sr)
        prev_status[step.get("name")] = sr["status"]

        http_resp = sr.get("http_response", {})
        if http_resp:
            condition_context["status_code"] = http_resp.get("status_code", 0)
        condition_context["step_passed"] = sr["status"] in ("passed", "SELF_HEALED")
        condition_context["i"] = vars_pool.get("i", i)

        if sr["status"] in ("failed", "failed_inference_assertion"):
            # N1 失败治理：按失败分类分桶。仅 product_defect（real_bug）计入缺陷，
            # 其余（环境/脚本/未知/依赖）作为观察项，不计入缺陷，避免误判。
            # 推断型步骤（evidence_kind=inference）的失败只作推断告警，不计缺陷——
            # 否则 summary.defects 与最终降级结论自相矛盾。
            _cat = (sr.get("failure_classification") or {}).get("category")
            _is_inference_step = step.get("evidence_kind") == "inference"
            if _cat in DEFECT_CATEGORIES and not _is_inference_step:
                execution_report["summary"]["defects"] = \
                    execution_report["summary"].get("defects", 0) + 1
            else:
                execution_report["summary"]["observations"] = \
                    execution_report["summary"].get("observations", 0) + 1
            # summary.failed 语义改为缺陷数（= defects，兼容既有消费方取值）
            execution_report["summary"]["failed"] = \
                execution_report["summary"].get("defects", 0)
            # 推断型步骤（evidence_kind=inference）失败只记录不判定：其断言基于
            # 源码/经验推断，失败多为测试脆弱而非被测服务缺陷。
            if _is_inference_step:
                execution_report["summary"]["inference_warnings"] = \
                    execution_report["summary"].get("inference_warnings", 0) + 1
            step_on_failure = step.get("on_failure", on_failure)
            if step_on_failure == "abort":
                should_abort = True
        elif sr["status"] == "skipped":
            # P0-7: 依赖未满足跳过，不计入 passed/failed
            pass
        elif sr["status"] == "not_verified":
            # Z1：数据侧取证不可用 → 真实执行但无有效数据证据，不计入 passed
            execution_report["summary"]["not_verified"] = \
                execution_report["summary"].get("not_verified", 0) + 1
        elif sr["status"] in ("error", "blocked", "not_run") or str(sr["status"]).startswith("SKIPPED"):
            # 未真实执行（环境异常/依赖阻断/各类跳过）不得计入 passed
            _key = sr["status"] if sr["status"] in ("error", "blocked") else "skipped_other"
            execution_report["summary"][_key] = execution_report["summary"].get(_key, 0) + 1
        else:
            execution_report["summary"]["passed"] += 1

    # ── cleanup 阶段：反向依赖清理链（先删子表/子资源，再删父资源） ──
    # R1：清洗失败不再只记日志 —— 脏数据残留会被下一轮「采样首行」命中串数据，
    # 因此默认影响场景结论与退出码；--allow-cleanup-failure 才降级为 advisory。
    cleanup_cfg = scenario.get("cleanup") or {}
    cleanup_steps = _expand_steps(cleanup_cfg.get("steps") or [], vars_pool)
    cleanup_results, cleanup_failed = _run_phase_steps(
        cleanup_steps, "cleanup", base_url, vars_pool, auth_handler, db_helper, abort_on_failure=False,
        env_blocked_heuristic=env_blocked_heuristic,
        allow_extract_deep_search=allow_extract_deep_search,
        require_db_anchor=require_db_anchor
    )
    execution_report["cleanup"] = {"strategy": cleanup_cfg.get("strategy", ""), "steps": cleanup_results}

    teardown = scenario.get("teardown") or {}
    cleanup_sql_results = []
    for sql in teardown.get("db_cleanup_after", []) or []:
        cleanup_sql_results.append(db_helper.execute_cleanup(sql, vars_pool))
    execution_report["teardown"] = {
        "db_cleanup_after": teardown.get("db_cleanup_after", []),
        "db_cleanup_results": cleanup_sql_results,
    }

    db_helper.close()
    vars_pool.clear_token_vars()

    execution_report["summary"]["total_ms"] = round(
        sum(s.get("retry", {}).get("total_ms", 0) for s in execution_report["steps"]
            if s.get("status") not in ("SKIPPED_PLAN_ONLY", "SKIPPED_ABORTED")), 1)
    # R1：清理链步骤失败 + teardown 清理 SQL 执行失败合并成「清洗失败」。
    # 只 skipped（未配库/空 SQL）记 advisory，不误杀未配库项目。
    _cleanup_step_failed = [
        r.get("name") for r in cleanup_results
        if isinstance(r, dict) and r.get("status") in ("failed", "failed_inference_assertion")]
    _cleanup_sql_failed = [
        r for r in cleanup_sql_results
        if isinstance(r, dict) and r.get("passed") is False and not r.get("skipped")]
    _cleanup_skipped = [
        r.get("details", "") for r in cleanup_sql_results
        if isinstance(r, dict) and r.get("skipped")]
    _cleanup_issue = bool(cleanup_failed or _cleanup_sql_failed)
    execution_report["summary"]["prep_failed"] = prep_failed
    execution_report["summary"]["cleanup_failed"] = _cleanup_issue
    execution_report["summary"]["cleanup_blocking"] = _cleanup_issue and not allow_cleanup_failure
    execution_report["summary"]["cleanup_skipped"] = len(_cleanup_skipped)
    if _cleanup_issue:
        execution_report["cleanup_failure_detail"] = {
            "failed_steps": _cleanup_step_failed,
            "failed_sql": [r.get("details") or "清理 SQL 执行失败" for r in _cleanup_sql_failed],
            "blocking": not allow_cleanup_failure,
            "note": "清洗失败会残留脏数据，下一轮可能被采样首行命中串数据",
        }
    # P0-7: 依赖未满足而跳过的步骤不计入失败，但需在汇总中可见
    execution_report["summary"]["skipped_dependency"] = sum(
        1 for s in execution_report["steps"] if s.get("status") == "skipped"
    )
    # 阶段3: 自愈统计。self_heal_attempted 表示该 step 至少触发过一次自愈重试；
    # self_healed 只在重跑真正通过时置位。"尝试"与"成功"分开统计，避免把尝试
    # 过自愈计成自愈成功（observe 不造假绿灯）。
    self_heal_attempted_steps = [s for s in execution_report["steps"]
                                 if s.get("self_heal_attempted") or s.get("self_healed")]
    self_healed_steps = [s for s in execution_report["steps"] if s.get("self_healed")]
    execution_report["summary"]["self_heal_attempted"] = len(self_heal_attempted_steps)
    execution_report["summary"]["self_healed"] = len(self_healed_steps)
    if self_heal_attempted_steps:
        execution_report["summary"]["self_heal_detail"] = [
            {"name": s.get("name"), "attempt": s.get("self_heal_attempt"),
             "aborted": s.get("self_heal_aborted"),
             "healed": bool(s.get("self_healed")),
             # N3 observe 不造假绿灯：自愈重试成功不代表场景断言正确，未回写断言
             "note": "自愈成功≠场景正确，未回写断言"}
            for s in self_heal_attempted_steps
        ]
    # N1 失败治理：场景结论由"缺陷"决定，观察项（环境/脚本/未知）不置 failed。
    # - 无缺陷且无观察：passed
    # - 无缺陷但有观察：passed_with_skips（observe 不造假绿灯，仅观察项不置 failed）
    # - 有缺陷：failed（后续可再降级为 passed_with_skips / defect_found）
    _defects = execution_report["summary"].get("defects", 0)
    _observations = execution_report["summary"].get("observations", 0)
    if _defects == 0 and not prep_failed:
        execution_report["final_status"] = (
            "passed_with_skips" if _observations > 0 else "passed"
        )
    else:
        execution_report["final_status"] = "failed"
    # 推断型步骤失败（evidence_kind=inference）不构成场景失败：断言本身是推断，
    # 失败只作为告警记录。全部失败步骤均为推断型时，场景降级为 passed_with_skips。
    if execution_report["final_status"] == "failed":
        failed_steps = [s for s in execution_report["steps"]
                        if s.get("status") in ("failed", "failed_inference_assertion")]
        if failed_steps and all(
                s.get("evidence_kind") == "inference" for s in failed_steps):
            execution_report["final_status"] = "passed_with_skips"
            execution_report["summary"]["failed"] = 0
            execution_report["summary"]["inference_warnings"] = len(failed_steps)
    # N1：仅观察项失败（无缺陷）时，场景不置 failed，降级为 passed_with_skips，
    # 与"observe 不造假绿灯"一致——观察项允许红灯待查，但不作为测试失败。
    if execution_report["final_status"] == "failed" and _defects == 0 and _observations > 0:
        execution_report["final_status"] = "passed_with_skips"
    # 负向场景中"被测服务未拒绝非法输入"属于被测服务缺陷（real_bug），
    # 不是测试用例本身的问题：场景标记为 defect_found，与测试失败区分开。
    if execution_report["final_status"] == "failed" and scenario.get("scenario_type") == "negative":
        failed_steps = [s for s in execution_report["steps"]
                        if s.get("status") in ("failed", "failed_inference_assertion")]
        if failed_steps and all(
                (s.get("failure_classification") or {}).get("category") == "real_bug"
                for s in failed_steps):
            execution_report["final_status"] = "defect_found"
    # P0-7: 依赖未满足而跳过的步骤（如生产者返回业务拒绝码）不构成场景失败，
    # 但需在报告中显式标注，避免"全部通过"掩盖前置条件缺失。
    if execution_report["summary"].get("skipped_dependency") \
            and execution_report["final_status"] == "passed":
        execution_report["final_status"] = "passed_with_skips"

    # N27：结论可信度三问。skipped/blocked/error/plan 不计入真实执行；
    # 若整场景没有任何 step 真实执行，则不得给出 passed 结论（防止假绿灯）。
    execution_report["summary"]["not_executed_steps"] = sum(
        1 for s in execution_report["steps"] if s.get("evidence_state") != "executed")
    _non_plan_steps = [s for s in execution_report["steps"]
                       if s.get("evidence_kind") != "plan"]
    _executed_steps = [s for s in execution_report["steps"]
                       if s.get("evidence_state") == "executed"]
    if (_non_plan_steps and not _executed_steps
            and execution_report["final_status"] in ("passed", "passed_with_skips")):
        execution_report["final_status"] = "error"

    # N16/N29：结论回执态 —— 真实执行但零有效断言标 not_verified；
    # 只声明 status_code 这类弱断言标 weak（同样不算 verified），
    # 防止"无断言即通过"和"只查 HTTP 200 即通过"两种假绿灯。
    for _s in execution_report["steps"]:
        _s["verification_status"] = _assertion_strength(_s, allow_weak_assertions)
    _verified_steps = [s for s in execution_report["steps"]
                       if s.get("verification_status") == "verified"]
    _weak_steps = [s for s in execution_report["steps"]
                   if s.get("verification_status") == "weak"]
    _not_verified_steps = [s for s in execution_report["steps"]
                           if s.get("verification_status") == "not_verified"]
    execution_report["summary"]["verified_steps"] = len(_verified_steps)
    execution_report["summary"]["weak_steps"] = len(_weak_steps)
    execution_report["summary"]["not_verified_steps"] = len(_not_verified_steps)
    execution_report["verification_receipt"] = {
        "status": ("verified" if _verified_steps else
                   ("weak" if _weak_steps else
                    ("not_verified" if _not_verified_steps else "not_executed"))),
        "verified_steps": [s.get("name") for s in _verified_steps],
        "weak_steps": [s.get("name") for s in _weak_steps],
        "not_verified_steps": [s.get("name") for s in _not_verified_steps],
        "effective_assertions": sum(_effective_assertion_count(s) for s in _verified_steps),
        "note": "not_verified = 真实执行但零有效断言；weak = 仅 status_code 弱断言；二者均不算 verified",
    }
    if (execution_report["final_status"] in ("passed", "passed_with_skips")
            and not _verified_steps and (_weak_steps or _not_verified_steps)):
        execution_report["final_status"] = "not_verified"

    # Z1 收口（端到端隐形假绿修复）：场景内只要存在「声明了 db_asserts 但数据侧
    # 取证不可用」的步骤（如 runner 未配置 DB 连接），场景结论不得停留在
    # passed / passed_with_skips —— 否则 DB 断言整段静默跳过仍会显示场景通过。
    _db_unavailable_steps = [
        s for s in execution_report["steps"]
        if (s.get("data_evidence") or {}).get("unavailable")
    ]
    if _db_unavailable_steps:
        execution_report["summary"]["data_evidence_unavailable"] = len(_db_unavailable_steps)
        if execution_report["final_status"] in ("passed", "passed_with_skips"):
            execution_report["final_status"] = "not_verified"

    # R1：清洗失败影响结论。默认把「通过类」结论改判 cleanup_failed（退出码非 0），
    # 但不掩盖已有的业务缺陷/失败结论；显式逃生口只降级为 advisory。
    if _cleanup_issue:
        if not allow_cleanup_failure:
            if execution_report["final_status"] in ("passed", "passed_with_skips"):
                execution_report["final_status"] = "cleanup_failed"
        else:
            execution_report["cleanup_failure_detail"]["advisory"] = True

    # Z1/Z2：数据侧取证记账（只在确有内容时输出，老场景报告字节不变）。
    # unavailable = 声明了 db_asserts 但查不了库/锚定值缺失；unanchored = 仅按期望值匹配。
    _data_unavailable: list[dict] = []
    _data_unanchored = 0
    for _s in execution_report["steps"]:
        _de = _s.get("data_evidence") or {}
        for _item in _de.get("unavailable") or []:
            _data_unavailable.append({"step": _s.get("name"), **_item})
        _data_unanchored += int(_de.get("unanchored") or 0)
    if _data_unavailable or _data_unanchored:
        execution_report["data_evidence"] = {
            "unavailable": _data_unavailable,
            "unanchored": _data_unanchored,
            "note": "DB 取证不可用不计入通过（记 not_verified）；未锚定断言属弱证据",
        }

    execution_report["confidence"] = build_confidence(
        scenario_id, execution_report["steps"],
        report_file=f"{scenario_id}_report.json")

    # N26：显式依赖图（step → depends_on → 执行状态），供报告追溯级联跳过原因
    _declared = {s.get("name"): list(s.get("depends_on") or []) for s in steps}
    execution_report["dependency_graph"] = [
        {
            "step": s.get("name"),
            "depends_on": _declared.get(s.get("name"), []),
            "status": s.get("status"),
            "cascade_skipped": bool(s.get("dependency_skipped")),
            "category": (s.get("failure_classification") or {}).get("category"),
        }
        for s in execution_report["steps"] if s.get("name") in _declared
    ]
    execution_report["finished_at"] = dt.datetime.now(dt.timezone.utc).isoformat()

    # N2：失败治理状态机。按场景内步骤的 api_id 更新失败轨迹并持久化。
    # 通过步 -> pass；失败步 -> 按 failure_classification.category 归一化。
    if tracker is not None:
        for _s in execution_report["steps"]:
            _api_id = _s.get("api_id")
            if not _api_id:
                continue
            if _s.get("status") in ("passed", "SELF_HEALED"):
                tracker.update(_api_id, "pass")
            elif _s.get("status") in ("failed", "failed_inference_assertion"):
                _cat = (_s.get("failure_classification") or {}).get("category")
                tracker.update(_api_id, _cat)
        if state_path and not dry_run:
            tracker.save()

    # 失败根因诊断（diagnose.py）消费：持久化逐 step 失败明细（含脱敏请求上下文），
    # 否则聚合报告只有场景级计数，无法定位具体失败 step。
    # 除断言失败外，也纳入 error/blocked（环境异常、依赖阻断）——这些同样需要根因诊断。
    _DIAG_STATUSES = ("failed", "failed_inference_assertion", "error", "blocked")
    execution_report["failure_summaries"] = [
        {
            "scenario_id": scenario_id,
            "step_name": s.get("name"),
            "api_id": s.get("api_id") or s.get("_api_id"),
            "method": s.get("method"),
            "path": s.get("path"),
            "status": s.get("status"),
            "request_headers": s.get("request_headers") or {},
            "request_query": s.get("request_query") or {},
            "request_body": s.get("request_body"),
            "http_response": s.get("http_response") or {},
            "failure_classification": s.get("failure_classification") or {},
            "message": s.get("message", ""),
        }
        for s in execution_report["steps"]
        if s.get("status") in _DIAG_STATUSES
    ]

    _save_json(execution_report, os.path.join(output_dir, f"{scenario_id}_report.json"))
    _print_summary(execution_report)

    return execution_report


def _save_json(data: dict, path: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ── L2：内容指纹（只读，供快照 / 趋势判断配置漂移）──────────────────────
def _sha256_file(path: str | None) -> str | None:
    """文件内容 sha256 前 16 位；不存在或读取失败返回 None（降级不报错）。"""
    if not path or not os.path.isfile(path):
        return None
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()[:16]
    except OSError:
        return None


def _sha256_tree(root: str | None, suffixes: tuple[str, ...] = (".yaml", ".yml")) -> str | None:
    """目录内场景文件的稳定指纹（相对路径 + 内容）；无文件返回 None。"""
    if not root:
        return None
    try:
        files: list[str] = []
        if os.path.isfile(root):
            files = [root]
        elif os.path.isdir(root):
            for dirpath, _, names in os.walk(root):
                for name in sorted(names):
                    if name.endswith(suffixes):
                        files.append(os.path.join(dirpath, name))
        if not files:
            return None
        base = root if os.path.isdir(root) else os.path.dirname(root)
        h = hashlib.sha256()
        for path in sorted(files):
            rel = os.path.relpath(path, base)
            h.update(rel.encode("utf-8"))
            h.update(b"\0")
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            h.update(b"\0")
        return h.hexdigest()[:16]
    except OSError:
        return None


def _fingerprint_known_issues(tracker) -> str | None:
    """已发布已知问题集合的指纹（id + 状态 + 更新时间），用于判断配置漂移。"""
    try:
        items = tracker.list_known_issues(include_draft=True)
        payload = "\n".join(sorted(
            f"{i.get('id')}|{i.get('status')}|{i.get('published_at') or i.get('created_at') or ''}"
            for i in items))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    except Exception:  # 降级：无指纹
        return None


def _skill_version() -> str | None:
    """读取本 Skill 的版本号（SKILL.md frontmatter），失败返回 None。"""
    try:
        p = Path(__file__).resolve().parents[1] / "SKILL.md"
        if not p.is_file():
            return None
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines()[:80]:
            m = re.match(r"^version:\s*[\"']?([^\"'\s]+)", line.strip())
            if m:
                return m.group(1)
    except OSError:
        pass
    return None


def _git_head() -> str | None:
    """当前仓库 HEAD SHA（用于区分跨提交的结果对比）；不可用时返回 None。"""
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True,
                           text=True, timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()[:12]
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _print_summary(report: dict) -> None:
    summary = report["summary"]
    log.info("=" * 60)
    log.info("  Scenario: %s  [%s]", report['scenario_id'], report['priority'])
    log.info("  Role:     %s", report['role'])
    log.info("  Status:   %s", report['final_status'].upper())
    log.info("  Steps:    %s/%s passed%s", summary['passed'], summary['total'],
             f"  ({summary['skipped_plan']} plan-only)" if summary['skipped_plan'] else "")
    log.info("  Time:     %s ms", summary['total_ms'])
    if summary.get("self_heal_attempted"):
        log.info("  SelfHeal: 尝试 %s step(s)，成功 %s step(s)%s",
                 summary["self_heal_attempted"], summary.get("self_healed", 0),
                 "" if not summary.get("self_heal_detail") else
                 " -> " + ", ".join(
                     f"{d['name']}({'healed' if d.get('healed') else 'failed'}"
                     f", attempt {d['attempt']})"
                     for d in summary["self_heal_detail"]))
        # N3 observe 不造假绿灯：自愈成功仅代表"重试后通过"，不代表场景断言正确
        log.info("  [NOTE] 自愈成功≠场景正确，未回写断言（observe 不造假绿灯）")
    if report["safety_warnings"]:
        for w in report["safety_warnings"]:
            log.warning("  [WARN] %s", w)
    log.info("=" * 60)
    for step in report["steps"]:
        status_icon = {"passed": "[PASS]", "SELF_HEALED": "[SELF-HEALED]", "failed": "[FAIL]",
                       "failed_inference_assertion": "[WARN]",
                       "skipped": "[SKIP]", "blocked": "[BLOCK]", "error": "[ERR]",
                       "SKIPPED_PLAN_ONLY": "[SKIP]", "SKIPPED_ABORTED": "[SKIP]"}.get(step.get("status"), "[?]")
        step_name = step.get("name", "?")
        ek = step.get("evidence_kind", "fact")
        ek_icon = {"fact": "[fact]", "inference": "[inf]", "plan": "[plan]"}.get(ek, "")
        sh_mark = (" [self-healed]" if step.get("self_healed")
                   else (" [self-heal-failed]" if step.get("self_heal_attempted") else ""))
        log.info("  %s %s %s%s", status_icon, ek_icon, step_name, sh_mark)


def load_yaml(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def collect_scenarios(path: str) -> list[str]:
    if os.path.isfile(path):
        return [path]
    result: list[str] = []
    for root, _, files in os.walk(path):
        for fn in files:
            # 下划线前缀是索引/片段（如 functional/_story_index.yaml），不是可执行场景
            if fn.startswith("_") or not fn.endswith((".yaml", ".yml")):
                continue
            result.append(os.path.join(root, fn))
    return sorted(result)


def _load_inspection_ids(path: str) -> set[str]:
    """K5：读取巡检清单中的场景 id 集合（文件不可读时抛 OSError/ValueError）。"""
    with open(path, encoding="utf-8") as f:
        payload = json.load(f)
    return {str(e.get("scenario_id")) for e in (payload.get("entries") or [])
            if isinstance(e, dict) and e.get("scenario_id")}


def main() -> int:
    parser = argparse.ArgumentParser(description="api-scenario-runner engine 模式")
    parser.add_argument("scenario_path", help="单个 scenario yaml 或目录")
    parser.add_argument("--base-url", required=True, help="被测服务 base URL")
    parser.add_argument("--allow-unsafe-env", action="store_true",
                        help="P1-11：显式允许 base_url 命中生产环境标识时仍执行（默认拒绝）")
    parser.add_argument("--output", required=True, help="报告输出目录")
    parser.add_argument("--db-type", choices=["mysql", "postgres", "pg"], help="DB 类型 (可选)")
    parser.add_argument("--db-host", default="localhost")
    parser.add_argument("--db-port", type=int)
    parser.add_argument("--db-user", default="root")
    parser.add_argument("--db-password", default="")
    parser.add_argument("--db-name", default="test")
    parser.add_argument("--db-config", help="DB config JSON 文件 (优先级最高)")
    parser.add_argument("--role", default="default", help="角色名 (多角色时多次调用)")
    parser.add_argument("--registry", help="detector api_registry.json 路径（用于计算覆盖率基准）")
    # N29 逃生口：默认严格（weak 仅 status_code 不算 verified）；显式开启则恢复历史口径
    parser.add_argument("--allow-weak-assertions", action="store_true",
                        help="降级逃生口：仅 status_code 的弱断言按 verified 记账（默认严格，不建议长期开启）")
    # R2（验收口径 2）：DB 断言默认要求锚定本次链路，显式逃生口才恢复弱证据口径
    parser.add_argument("--allow-unanchored-db-asserts", action="store_true",
                        help="降级逃生口：允许无 anchor/时间窗的 DB 断言按弱证据执行（默认 fail closed）")
    # R1：cleanup 失败默认影响结论，显式逃生口才恢复「只记日志」旧口径
    parser.add_argument("--allow-cleanup-failure", action="store_true",
                        help="降级逃生口：cleanup/teardown 清洗失败只记 advisory，不影响结论（默认阻断）")
    # K1：环境受阻归因档（默认开启）。502/503/504 与网关/代理错误页归 environment_unavailable，
    # 不计入缺陷率；--no-env-blocked-heuristic 恢复旧口径（一律 real_bug）。
    parser.add_argument("--no-env-blocked-heuristic", action="store_true",
                        help="K1 关闭开关：不按环境受阻归因 502/503/504 与网关页（恢复旧 real_bug 口径）")
    # K2：缺陷确认 → 回归用例反哺（默认关闭，需人工确认清单，避免把猜测固化成用例）
    parser.add_argument("--bug-regression", action="store_true",
                        help="K2 启用：从已确认 real_bug 生成 bug_derived 回归用例（默认关闭）")
    parser.add_argument("--confirmed-bugs",
                        help="K2 人工确认清单 JSON；未提供时只输出候选清单，不生成用例")
    # K5：巡检清单（默认不传则行为不变）。定时由外部 CI/cron 触发，runner 只按清单收窄执行集合。
    parser.add_argument("--inspection-manifest",
                        help="K5 巡检清单 JSON（inspection_manifest.json）；提供时只执行清单内场景")
    # K6：JSONPath 末级字段深搜兜底（默认只留痕不注入；显式开启才参与渲染）
    parser.add_argument("--allow-extract-deep-search", action="store_true",
                        help="K6 开启：提取未命中时按末级字段深搜兜底注入（默认只记录候选，不注入）")
    # N28：增量覆盖率 —— 指定上一轮 coverage_report.json，计算相对基线的接口增量口径
    parser.add_argument("--coverage-baseline",
                        help="N28 增量覆盖率基线：上一轮 coverage_report.json 路径")
    parser.add_argument("--state-path", help="失败治理状态机持久化路径（N2，提供则启用隔离）")
    # N2 隔离执行闭环：main = 主回归跳过隔离簇；quarantine = 只跑隔离簇（用于验证恢复）
    parser.add_argument("--suite", choices=["all", "main", "quarantine"], default="all",
                        help="执行范围：all=全部（默认，向后兼容）；main=主回归（跳过隔离簇）；"
                             "quarantine=仅隔离簇（单独跑，连续通过后自动 recovered）")
    # N18/N17: 预测风险分。--predict 显式提供 state/history 路径才启用（可插拔）。
    parser.add_argument("--predict-state", help="预测分析：失败轨迹 state_path（N18，提供则启用风险分）")
    parser.add_argument("--predict-history", help="预测分析：历史运行 jsonl 路径（N18）")
    # N14/N21: 用例演进闭环。--evolution 显式启用（默认关闭，不干预主干）。
    parser.add_argument("--evolution", action="store_true",
                        help="启用用例演进闭环（N14，默认关闭）；需 --evolution-state 提供输出")
    parser.add_argument("--evolution-state", help="演进候选输出路径（evolution.yaml）")
    parser.add_argument("--evolution-rounds", type=int, default=3,
                        help="演进轮次上限（N21 停轮条件3，默认 3）")
    parser.add_argument("--evolution-cost-budget", type=float, default=100.0,
                        help="演进成本预算（N21 停轮条件4，默认 100）")
    parser.add_argument("--dry-run", action="store_true",
                        help="N6 逃生口：只预览不写文件（演进候选/状态机）")
    # flow 模式：默认拒绝执行 needs_input 步骤；仅显式放行时才发送（结果不计通过）
    parser.add_argument("--allow-incomplete", action="store_true",
                        help="flow 模式：放行 needs_input 门禁进入依赖校验（默认关闭；"
                             "变量仍无值时依旧不发请求并标 blocked，不计通过率）")
    # N23：分类元数据精细筛选（select_cases 按组合筛选，同库切 smoke/regression/变更集）
    parser.add_argument("--select-env", default=None, help="N23 按 env 筛选（如 prod/staging）")
    parser.add_argument("--select-suite", default=None, help="N23 按 suite 筛选（如 smoke/regression）")
    parser.add_argument("--select-priority", default=None, help="N23 按 priority 筛选（P0/P1/P2）")
    parser.add_argument("--select-scenario-type", default=None, help="N23 按 scenario_type 筛选（main/negative/regression）")
    parser.add_argument("--select-tags", default=None, help="N23 按 tags 筛选（逗号分隔，OR 语义）")
    # N24：报告时间戳留档（指定 basename 后按 {basename}-{ts} 落盘，历史不被冲掉）
    parser.add_argument("--report-basename", default=None,
                        help="N24 时间戳留档 basename：输出 {basename}-{ts}.json，历史报告不被覆盖")
    # N20：先桩后真 —— 实连前做用例结构自检，未通过则跳过实连（接入规范见 README）
    parser.add_argument("--hermetic-check", action="store_true",
                        help="N20 先桩后真：实连前做用例结构自检，未通过则跳过该场景")
    # N3 收口：观察项（passed_with_skips）在独立 runner 也默认阻断，避免绕过编排层
    # 门禁时 CI 假绿（验收口径 1/4）。--allow-observations 为显式降级口。
    parser.add_argument("--strict-observations", dest="strict_observations",
                        action="store_true", default=True,
                        help="存在观察项场景（passed_with_skips）时返回 1（默认开启）")
    parser.add_argument("--allow-observations", dest="strict_observations",
                        action="store_false",
                        help="N3 降级口：观察项场景只记 advisory，不影响退出码（默认严格）")
    parser.add_argument("--hermetic-stubs",
                        help="N20 桩响应 JSON（{step_name: {code, body}}），提供时额外比对断言值")
    # N22：LLM 两层成本账（明细由上游 LLM 调用方落盘，聚合由脚本计算）
    parser.add_argument("--llm-usage",
                        help="N22 LLM 调用明细 JSON（[{call_id,purpose,input_tokens,output_tokens,latency_ms}]）")
    parser.add_argument("--llm-price-input", type=float, default=0.0,
                        help="N22 输入 token 单价（每 1K，默认 0 不虚增成本）")
    parser.add_argument("--llm-price-output", type=float, default=0.0,
                        help="N22 输出 token 单价（每 1K，默认 0）")
    # 微信 C：修复后只重跑失败子集（默认关，按需操作）
    parser.add_argument("--rerun-failed", default=None,
                        help="微信 C：只重跑上一轮 execution_report.json 中失败的场景（降本）")
    # 默认开启 + 失败无感（方案原则 2）：以下能力默认开启，仅提供关闭开关。
    parser.add_argument("--no-diagnose", action="store_true",
                        help="P1 关闭：执行后不自动生成失败根因诊断报告（默认开启）")
    parser.add_argument("--no-pass-gate", action="store_true",
                        help="微信 D 关闭：不生成 pass_gate.json 脚本缺陷门禁报告（默认生成）")
    parser.add_argument("--strict-pass-gate", action="store_true",
                        help="微信 D：脚本缺陷>0 时以非 0 退出码阻断（默认仅报告不阻断）")
    parser.add_argument("--no-snapshot", action="store_true",
                        help="pro I 关闭：不保存测试记忆版本快照（默认每次自动存）")
    # T1：全局请求节流（默认 0/0 关闭，开启会拉长总耗时）
    parser.add_argument("--min-interval-ms", type=int, default=0,
                        help="T1：发起请求前的最小间隔毫秒（默认 0 关闭）")
    parser.add_argument("--jitter-ms", type=int, default=0,
                        help="T1：在最小间隔上叠加的随机抖动上限毫秒（默认 0）")
    # T2：同一 output 目录防重叠执行（默认关闭，开启会改变退出码语义）
    parser.add_argument("--lock-output", action="store_true",
                        help="T2：对 output 目录加锁，已有活跃运行实例时直接失败")
    parser.add_argument("--lock-ttl-seconds", type=float, default=86400,
                        help="T2：output 锁超时回收阈值（秒，默认 24h）")
    parser.add_argument("--force-lock", action="store_true",
                        help="T2：强制回收已存在的 output 锁（逃生口）")
    # Z4：执行前静态自检（默认开启只告警，--strict-preflight 才阻断）
    parser.add_argument("--no-preflight-lint", dest="preflight_lint", action="store_false",
                        default=True, help="Z4 关闭：执行前静态自检（重名/ctx 引用/anchor/明文凭证）")
    parser.add_argument("--strict-preflight", action="store_true",
                        help="Z4：自检发现阻断级问题（引用断链/明文凭证）时以 3 退出")
    # D3：值来源留痕（默认不输出，避免改变既有报告字节）
    parser.add_argument("--data-provenance", action="store_true",
                        help="D3：在 step 报告中输出 data_provenance（猜测值不参与通过证据）")
    args = parser.parse_args()

    # P1-11：高危环境硬门禁 —— base_url 命中生产环境标识时默认拒绝执行。
    # 必须显式 --allow-unsafe-env 才放行，避免误把真实请求打到生产。
    _env_warnings = _env_safety_check(args.base_url)
    if _env_warnings and not args.allow_unsafe_env:
        for w in _env_warnings:
            log.error("  环境安全门禁: %s", w)
        log.error("  拒绝执行：命中疑似生产环境（如确需执行请显式 --allow-unsafe-env）")
        return 3
    if _env_warnings:
        for w in _env_warnings:
            log.warning("  --allow-unsafe-env 放行环境告警: %s", w)

    # T1：全局请求节流（默认 0/0 关闭 → 完全不改变既有行为）
    _throttle = configure_throttle(args.min_interval_ms, args.jitter_ms)
    if _throttle.enabled:
        log.info("T1 请求节流：min_interval=%sms jitter=%sms（等待不计入 step duration）",
                 args.min_interval_ms, args.jitter_ms)

    db_config: dict | None = None
    if args.db_config:
        with open(args.db_config, encoding="utf-8") as f:
            db_config = json.load(f)
    elif args.db_type:
        db_config = {
            "type": args.db_type,
            "host": args.db_host,
            "port": args.db_port or (3306 if args.db_type == "mysql" else 5432),
            "user": args.db_user,
            "password": args.db_password,
            "name": args.db_name,
        }

    scenario_files = collect_scenarios(args.scenario_path)
    if not scenario_files:
        log.error("未找到 yaml 文件: %s", args.scenario_path)
        return 2

    # K5：巡检清单收窄执行集合。显式提供但不可读 → 视为输入结构问题（rc=3），
    # 不得静默退化为全量执行，避免 CI 里"以为在巡检、其实跑了全量"。
    inspection_ids: set[str] | None = None
    if args.inspection_manifest:
        try:
            inspection_ids = _load_inspection_ids(args.inspection_manifest)
        except (OSError, ValueError) as exc:
            log.error("读取巡检清单失败 %s: %s", args.inspection_manifest, exc)
            return 3
        log.info("K5 巡检清单：%d 个场景（%s）", len(inspection_ids), args.inspection_manifest)

    # 微信 C：只重跑失败子集。读取上一轮 execution_report 的失败场景 id，
    # 仅保留 scenario_id 命中的 yaml；未提供该参数时行为完全不变。
    rerun_prev_report: dict | None = None
    if args.rerun_failed:
        failed_ids: set[str] = set()
        try:
            with open(args.rerun_failed, encoding="utf-8") as f:
                prev = json.load(f)
            rerun_prev_report = prev
            for sc in prev.get("scenarios") or []:
                if sc.get("status") in ("failed", "defect_found", "error"):
                    sid = sc.get("scenario_id")
                    if sid:
                        failed_ids.add(sid)
        except (OSError, ValueError) as exc:
            log.warning("读取 --rerun-failed 报告失败 %s: %s（回退全量执行）", args.rerun_failed, exc)
            failed_ids = set()
        if failed_ids:
            kept = []
            for sf in scenario_files:
                try:
                    sid = load_yaml(sf).get("scenario_id")
                except Exception:
                    kept.append(sf)
                    continue
                if sid in failed_ids:
                    kept.append(sf)
            log.info("微信 C 失败子集重跑：%d/%d 个场景命中失败集", len(kept), len(scenario_files))
            scenario_files = kept
        else:
            log.info("微信 C 失败子集重跑：上一轮无失败场景或报告不可读，按全量执行")

    scenario_schema: dict | None = None
    if validate_scenario_schema and os.path.isfile(SCENARIO_SCHEMA_PATH):
        with open(SCENARIO_SCHEMA_PATH, encoding="utf-8") as f:
            scenario_schema = json.load(f)
    else:
        log.warning("scenario schema 不可用 → 跳过 schema 硬校验 (%s)", SCENARIO_SCHEMA_PATH)

    os.makedirs(args.output, exist_ok=True)

    # T2：同一 output 目录防重叠执行（默认关闭）。已被活跃实例占用时直接失败，
    # 避免两个实例交叉覆盖 execution_report / scenario_*_report 使自洽校验失去意义。
    output_lock: OutputLock | None = None
    if args.lock_output:
        try:
            output_lock = OutputLock(args.output, ttl_seconds=args.lock_ttl_seconds)
            output_lock.acquire(force=args.force_lock)
            log.info("T2 output 锁已获取: %s", output_lock.path)
        except OutputLockError as exc:
            log.error("  output 目录已被占用，拒绝并发执行：%s", exc)
            return 4

    audit_path = os.path.join(args.output, "execution_audit.json")
    audit = {
        "audit_started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "scenario_files": scenario_files,
        "warnings": _env_safety_check(args.base_url),
        "evidence_distribution_total": {},
        "schema_validation": [],
    }
    if inspection_ids is not None:
        audit["inspection_manifest"] = {
            "path": args.inspection_manifest,
            "scenarios": len(inspection_ids),
        }

    all_reports: list[dict] = []
    final_exit_code = 0
    schema_failed = False

    # N20：先桩后真 —— 桩响应与结构自检记录
    hermetic_stubs: dict = {}
    if args.hermetic_stubs:
        try:
            with open(args.hermetic_stubs, encoding="utf-8") as f:
                hermetic_stubs = json.load(f)
        except (OSError, ValueError) as exc:
            log.warning("读取 hermetic 桩响应失败 %s: %s", args.hermetic_stubs, exc)
    hermetic_results: list[dict] = []
    hermetic_failed = False

    # Z4：执行前静态自检结果（只读 lint，默认只告警）
    preflight_results: list[dict] = []
    preflight_failed = False

    # N2：失败治理状态机。--state-path 显式提供才启用隔离（可插拔，默认不干预主干）。
    tracker = FailureTracker(state_path=args.state_path)

    # N22：LLM 两层成本账。明细由上游调用方落盘，这里只做客观聚合与入报告。
    ledger = LLMCostLedger(price_per_1k_input=args.llm_price_input,
                           price_per_1k_output=args.llm_price_output)
    if args.llm_usage and os.path.isfile(args.llm_usage):
        try:
            with open(args.llm_usage, encoding="utf-8") as f:
                raw_usage = json.load(f)
            calls = raw_usage.get("calls", []) if isinstance(raw_usage, dict) else raw_usage
            for _i, _c in enumerate(calls or []):
                if not isinstance(_c, dict):
                    continue
                ledger.record(
                    call_id=_c.get("call_id") or f"call-{_i}",
                    purpose=_c.get("purpose", "unknown"),
                    input_tokens=int(_c.get("input_tokens", 0) or 0),
                    output_tokens=int(_c.get("output_tokens", 0) or 0),
                    latency_ms=float(_c.get("latency_ms", 0) or 0),
                    model=_c.get("model", ""),
                    provider=_c.get("provider", ""),
                )
        except (OSError, ValueError, TypeError) as exc:
            log.warning("读取 LLM 成本明细失败 %s: %s", args.llm_usage, exc)
    llm_usage_snapshot = ledger.snapshot() if ledger.details() else {}

    # N18/N17：预测风险分。--predict-state 提供才启用（可插拔）。
    predictor = Predictor(state_path=args.predict_state or args.state_path,
                          history_path=args.predict_history) \
        if (args.predict_state or args.predict_history) else Predictor()

    # N14/N21：用例演进闭环。--evolution 显式启用（默认关闭）。
    evolution = EvolutionEngine(enabled=args.evolution,
                                state_path=args.evolution_state,
                                max_rounds=args.evolution_rounds,
                                cost_budget=args.evolution_cost_budget,
                                dry_run=args.dry_run)

    for sf in scenario_files:
        try:
            scenario = load_yaml(sf)
        except Exception as exc:
            log.error("加载 scenario 失败 %s: %s", sf, exc)
            final_exit_code = 3
            continue

        # K5：巡检清单之外（或已停用）的场景不执行
        if inspection_ids is not None and str(scenario.get("scenario_id")) not in inspection_ids:
            audit.setdefault("inspection_skipped", []).append(
                scenario.get("scenario_id") or sf)
            continue

        # N23：分类元数据精细筛选（select_cases 按组合筛选，同库切 smoke/regression/变更集）
        sel_tags = [t.strip() for t in args.select_tags.split(",") if t.strip()] if args.select_tags else None
        sel_result = select_cases([scenario], env=args.select_env, suite=args.select_suite,
                                  priority=args.select_priority,
                                  scenario_type=args.select_scenario_type, tags=sel_tags)
        if not sel_result["selected"]:
            audit.setdefault("filtered_out_cases", []).append(sf)
            log.info("  N23 筛选未命中 %s (env=%s suite=%s priority=%s type=%s tags=%s)",
                     sf, args.select_env, args.select_suite, args.select_priority,
                     args.select_scenario_type, sel_tags)
            continue

        # N2 隔离执行闭环：主回归跳过隔离簇；隔离簇单独跑（--suite quarantine）
        # 以验证恢复，避免 flaky 用例反复红灯淹没主回归信号。
        if args.suite != "all":
            _quarantined = _scenario_is_quarantined(tracker, scenario)
            if args.suite == "main" and _quarantined:
                audit.setdefault("quarantined_skipped", []).append(sf)
                log.info("  N2 隔离簇跳过（main 回归）%s", sf)
                continue
            if args.suite == "quarantine" and not _quarantined:
                audit.setdefault("quarantine_not_selected", []).append(sf)
                continue

        # handoff 契约硬校验：schema 不通过的场景不执行
        if scenario_schema is not None:
            errors = validate_scenario_schema(scenario, scenario_schema)
            if errors:
                schema_failed = True
                audit["schema_validation"].append({"file": sf, "errors": errors})
                log.error("Schema 校验失败 %s:", sf)
                for err in errors[:10]:
                    log.error("  - %s", err)
                continue

        role_name = scenario.get("roles", [{}])[0].get("name", args.role) if scenario.get("roles") else args.role

        # Z4：执行前静态自检 —— 把重名/ctx 断链/缺 anchor/明文凭证提前暴露。
        # 只读检查，不替代运行期 needs_input / dependency_unresolved 门控。
        if args.preflight_lint:
            _lint = lint_scenario(scenario,
                                  require_anchor=not args.allow_unanchored_db_asserts)
            preflight_results.append({"file": sf, **_lint})
            for _f in _lint["findings"]:
                _emit = log.error if _f["severity"] == "error" else log.warning
                _emit("  Z4 lint [%s] %s: %s", _f["code"], _f["step"] or "-", _f["detail"])
            if _lint["counts"].get("error"):
                preflight_failed = True

        # N20：先桩后真 —— 结构自检未通过的场景不实连，避免"用例结构错"被误判为业务缺陷
        if args.hermetic_check:
            hm = hermetic_validate(scenario, stub_responses=hermetic_stubs)
            hermetic_results.append({
                "file": sf,
                "scenario_id": scenario.get("scenario_id", ""),
                **hm.to_dict(),
            })
            if not hm.passed:
                hermetic_failed = True
                log.error("N20 hermetic 结构自检失败 %s: %s", sf, "; ".join(hm.details[:5]))
                continue

        report = run_scenario(scenario, args.base_url, args.output,
                              db_config=db_config, role_name=role_name,
                              state_path=args.state_path, tracker=tracker,
                              dry_run=args.dry_run,
                              allow_incomplete=args.allow_incomplete,
                              allow_weak_assertions=args.allow_weak_assertions,
                              env_blocked_heuristic=not args.no_env_blocked_heuristic,
                              allow_extract_deep_search=args.allow_extract_deep_search,
                              data_provenance=args.data_provenance,
                              require_db_anchor=not args.allow_unanchored_db_asserts,
                              allow_cleanup_failure=args.allow_cleanup_failure)
        all_reports.append(report)

        for ek, cnt in report.get("evidence_distribution", {}).items():
            audit["evidence_distribution_total"][ek] = audit["evidence_distribution_total"].get(ek, 0) + cnt

        # P0-2.1 修复: defect_found 和 not_verified 均视为非通过状态，需要设置失败退出码。
        # defect_found = 负向场景发现被测服务真实缺陷（real_bug）；
        # not_verified = 真实执行但零有效断言，无法证明接口正确。
        # passed_with_skips 是降级观察结论，默认不阻断；--strict-observations 下同样阻断。
        _status = report.get("final_status")
        if _status not in ("passed", "passed_with_skips"):
            final_exit_code = 1
        elif _status == "passed_with_skips" and args.strict_observations:
            final_exit_code = 1
            audit.setdefault("observation_blocked", []).append(
                report.get("scenario_id", "unknown"))

    audit["audit_finished_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    audit["scenarios_executed"] = len(all_reports)
    audit["schema_failed"] = schema_failed
    audit.setdefault("filtered_out_cases", [])
    audit["select_filter"] = {
        "env": args.select_env, "suite": args.select_suite,
        "priority": args.select_priority, "scenario_type": args.select_scenario_type,
        "tags": [t.strip() for t in args.select_tags.split(",") if t.strip()] if args.select_tags else None,
    }
    audit["strict_observations"] = bool(args.strict_observations)
    # N2 隔离执行闭环：记录本次执行范围与被跳过的隔离场景，便于复核
    audit["run_scope"] = {
        "suite": args.suite,
        "quarantined_skipped": audit.get("quarantined_skipped", []),
        "quarantine_not_selected": audit.get("quarantine_not_selected", []),
    }
    if schema_failed:
        final_exit_code = 3
    # N20：结构自检失败与 schema 失败同属"用例结构问题"，退出码 3
    if hermetic_failed:
        final_exit_code = 3
    audit["hermetic"] = {
        "enabled": bool(args.hermetic_check),
        "passed": not hermetic_failed,
        "results": hermetic_results,
    }
    # Z4：静态自检结果落独立审计文件；默认只告警，--strict-preflight 才回 3
    if args.preflight_lint:
        _pf = aggregate(preflight_results)
        audit["preflight_lint"] = {
            "enabled": True,
            "strict": bool(args.strict_preflight),
            "anchor_required": not args.allow_unanchored_db_asserts,
            "counts": _pf["counts"],
        }
        try:
            _save_json({
                "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "strict": bool(args.strict_preflight),
                "counts": _pf["counts"],
                "findings": _pf["findings"],
                "scenarios": preflight_results,
            }, os.path.join(args.output, "preflight_lint.json"))
        except OSError as exc:
            log.warning("preflight_lint.json 写入失败（不阻断）: %s", exc)
        log.info("Z4 静态自检：error=%d warning=%d（详见 preflight_lint.json）",
                 _pf["counts"].get("error", 0), _pf["counts"].get("warning", 0))
    if preflight_failed and args.strict_preflight:
        log.error("Z4 strict-preflight: 静态自检存在阻断级问题，退出码 3")
        final_exit_code = 3
    if _throttle.enabled:
        audit["throttle"] = {"min_interval_ms": args.min_interval_ms,
                             "jitter_ms": args.jitter_ms,
                             "note": "等待不计入 step retry.total_ms，单独记 throttle_wait_ms"}
    audit["final_exit_code"] = final_exit_code
    # N27：审计报告同样给出结论可信度三问（是否真实执行 / 验证了什么 / 可否复核）
    audit["confidence"] = summarize_confidence(all_reports)
    _save_json(audit, audit_path)

    # P0-6: 生成 execution_report.json（聚合所有场景报告）
    total_steps = sum(len(r.get("steps", [])) for r in all_reports)
    passed_steps = sum(1 for r in all_reports for s in r.get("steps", [])
                       if s.get("status") in ("passed", "SELF_HEALED"))
    # P0：error（环境异常）/ blocked（依赖阻断）不是被测服务缺陷，不计入失败，也不计入成功率分母
    error_steps = sum(1 for r in all_reports for s in r.get("steps", [])
                      if s.get("status") == "error")
    blocked_steps = sum(1 for r in all_reports for s in r.get("steps", [])
                        if s.get("status") == "blocked")
    failed_steps = sum(1 for r in all_reports for s in r.get("steps", [])
                       if s.get("status") in ("failed", "failed_inference_assertion"))
    # 成功率分母 = 真实执行且有结论的 step（passed/failed/SELF_HEALED），排除 error/blocked/not_run/skipped
    evaluated_steps = passed_steps + failed_steps
    # P3 口径收口：passed_scenarios 只统计真正 passed 的场景；passed_with_skips
    # 是「有观察项但未发现缺陷」的降级结论，单独记 passed_with_skips_scenarios，
    # 不再混入通过率分子（此前真 passed 与降级观察场景被合并报成同一个数）。
    passed_scenarios = sum(1 for r in all_reports if r.get("final_status") == "passed")
    passed_with_skips_scenarios = sum(
        1 for r in all_reports if r.get("final_status") == "passed_with_skips")
    defect_scenarios = sum(1 for r in all_reports if r.get("final_status") == "defect_found")
    failed_scenarios = sum(1 for r in all_reports
                           if r.get("final_status") not in
                           ("passed", "passed_with_skips", "defect_found", "not_verified"))
    # N16：执行成功但零有效断言 → 回执 not_verified（既非通过也非失败）
    not_verified_scenarios = sum(1 for r in all_reports
                                 if r.get("final_status") == "not_verified")
    # N1：观察项场景与最终降级状态对齐（此前按 summary.observations 估算，
    # 会出现 observed_scenarios 与 passed_with_skips 场景数不一致）。
    observed_scenarios = passed_with_skips_scenarios
    # R1：清洗失败（阻断级）场景单独统计，避免被编排层「仅质量告警」降级吞掉
    cleanup_failed_scenarios = sum(
        1 for r in all_reports
        if (r.get("summary") or {}).get("cleanup_blocking"))
    # N1：缺陷 step 与观察 step 计数（推断型步骤失败只算观察，与场景 summary 分桶一致）
    def _is_defect_step(s: dict) -> bool:
        if s.get("status") not in ("failed", "failed_inference_assertion"):
            return False
        if s.get("evidence_kind") == "inference":
            return False
        return (s.get("failure_classification") or {}).get("category") in DEFECT_CATEGORIES

    defect_steps = sum(1 for r in all_reports for s in r.get("steps", [])
                       if _is_defect_step(s))
    observation_steps = sum(1 for r in all_reports for s in r.get("steps", [])
                            if s.get("status") in ("failed", "failed_inference_assertion")
                            and not _is_defect_step(s))

    # 默认开启 + 失败无感（方案原则 2）：predict / evolution 任何异常降级为空报告，
    # 绝不因辅助能力失败影响主报告与退出码。
    try:
        predict_report = predictor.compute()
    except Exception as exc:
        log.warning("predict_report 计算失败（降级为空）: %s", exc)
        predict_report = {}
    try:
        evolution_report = evolution.run(
            all_reports,
            initial_cost=float(llm_usage_snapshot.get("estimated_cost", 0.0))) \
            if args.evolution else {
                "enabled": False, "stopped_reason": "not_enabled",
                "rounds": 0, "candidates": [], "accepted": [], "rejected": []}
    except Exception as exc:
        log.warning("evolution.run 失败（降级为空）: %s", exc)
        evolution_report = {"enabled": bool(args.evolution), "error": str(exc),
                            "rounds": 0, "candidates": [], "accepted": [], "rejected": []}

    # L2：本轮配置内容指纹（场景集 / registry / 已知问题 / 业务知识），
    # 供快照与趋势报告判断"通过率变化是否由配置变更导致"。
    _bk_path = None
    if args.registry:
        _candidate = os.path.join(os.path.dirname(os.path.abspath(args.registry)),
                                  "business_knowledge.json")
        if os.path.isfile(_candidate):
            _bk_path = _candidate
    config_fingerprint = {
        "scenarios": _sha256_tree(args.scenario_path),
        "registry": _sha256_file(args.registry),
        "known_issues": _fingerprint_known_issues(tracker),
        "business_knowledge": _sha256_file(_bk_path),
        # P1-13：环境/版本纳入指纹，避免跨环境或跨版本对比被误读为质量波动
        "base_url": args.base_url,
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "tool_version": _skill_version(),
        "git_head": _git_head(),
    }
    # A4：运行时控制层规则的消费入口（只读加载；无文件/损坏时静默跳过）
    business_knowledge: dict | None = None
    if _bk_path:
        try:
            with open(_bk_path, encoding="utf-8") as f:
                _bk_raw = json.load(f)
            business_knowledge = _bk_raw if isinstance(_bk_raw, dict) else None
        except (OSError, ValueError) as exc:
            log.warning("business_knowledge 读取失败（运行时规则跳过）: %s", exc)

    execution_report = {
        # P1-13：稳定 run_id 用于趋势聚合去重（固定名 + 时间戳副本是同一轮）
        "run_id": uuid.uuid4().hex,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "base_url": args.base_url,
        "config_fingerprint": config_fingerprint,
        "total_scenarios": len(all_reports),
        "passed_scenarios": passed_scenarios,
        "passed_with_skips_scenarios": passed_with_skips_scenarios,
        "defect_scenarios": defect_scenarios,
        "failed_scenarios": failed_scenarios,
        "not_verified_scenarios": not_verified_scenarios,
        "observed_scenarios": observed_scenarios,
        "data_evidence_unavailable_scenarios": sum(
            1 for r in all_reports
            if (r.get("summary") or {}).get("data_evidence_unavailable")),
        "cleanup_failed_scenarios": cleanup_failed_scenarios,
        "scenario_pass_rate": round(passed_scenarios / max(len(all_reports), 1), 4),
        "total_steps": total_steps,
        "passed_steps": passed_steps,
        "failed_steps": failed_steps,
        "defect_steps": defect_steps,
        "observation_steps": observation_steps,
        "error_steps": error_steps,
        "blocked_steps": blocked_steps,
        # P0：成功率按"有结论的 step"口径，避免 error/blocked/skipped 压低通过率
        "step_pass_rate": round(passed_steps / max(evaluated_steps, 1), 4),
        # N2：失败治理状态机趋势（列出 flaky_watch / quarantined 簇）
        "failure_trend": tracker.get_trend(),
        # N2 隔离执行闭环：本次执行范围（all/main/quarantine）与跳过明细
        "run_scope": {
            "suite": args.suite,
            "quarantined_skipped": audit.get("quarantined_skipped", []),
            "quarantine_not_selected": audit.get("quarantine_not_selected", []),
        },
        # N17/N18：预测风险分（默认开启，失败无感）
        "predict_report": predict_report,
        # N14/N21：用例演进闭环报告（默认开启，失败无感）
        "evolution_report": evolution_report,
        # N22：LLM 两层账（usage 聚合 / detail 明细），无明细时保持空不虚标
        "llm_usage": llm_usage_snapshot,
        "llm_detail": ledger.details(),
        # N19：能力矩阵对账（used 标 + 证据 / 未触发标 available_not_used）
        "capability_matrix": reconcile_capabilities(
            {"scenarios": all_reports, "failure_trend": tracker.get_trend(),
             # N5/N12：published 已知问题；N20：本次是否启用先桩后真；N22：成本账是否启用
             "known_issues": tracker.list_known_issues(include_draft=False),
             "hermetic": bool(args.hermetic_check),
             "llm_usage": llm_usage_snapshot,
             "llm_detail": ledger.details()},
            args=vars(args), registry=None),
        # N27：结论可信度三问（聚合口径）
        "confidence": summarize_confidence(all_reports),
        # N5/N12：已发布已知问题登记（draft 不外泄，仅 published 命中）
        "known_issues": tracker.list_known_issues(include_draft=False),
        # 失败根因诊断（diagnose.py）消费：逐 step 失败明细（含脱敏请求上下文）
        "failure_summaries": [
            f for r in all_reports for f in (r.get("failure_summaries") or [])
        ],
        "scenarios": [
            {
                "scenario_id": r.get("scenario_id"),
                "status": r.get("final_status"),
                "duration_ms": r.get("duration_ms"),
                "steps_passed": sum(1 for s in r.get("steps", [])
                                    if s.get("status") in ("passed", "SELF_HEALED")),
                "steps_failed": sum(1 for s in r.get("steps", [])
                                    if s.get("status") in ("failed", "failed_inference_assertion")),
                "steps_total": len(r.get("steps", [])),
                # P2-1: 回填逐场景 summary 明细，此前缺失导致聚合报告无法按场景评估
                "summary": r.get("summary") or {},
            }
            for r in all_reports
        ],
    }
    # A4：运行时控制层规则消费（仅提醒，不自动断言；无命中条目时不输出该键）
    _runtime_rules = collect_runtime_knowledge(business_knowledge, all_reports)
    if _runtime_rules:
        execution_report["business_knowledge_runtime"] = _runtime_rules
    # M2：flow 模式未解析入参留证（仅当存在被阻断步骤时输出，默认路径产物不变）
    _unresolved_links = collect_unresolved_links(all_reports)
    if _unresolved_links:
        execution_report["unresolved_links"] = _unresolved_links
    # K4：一次性变更探针单独记账（仅在存在探针时输出，默认路径产物不变）。
    _ephemeral_reports = [r for r in all_reports if r.get("ephemeral")]
    if _ephemeral_reports:
        execution_report["ephemeral_probes"] = {
            "enabled": True,
            "total": len(_ephemeral_reports),
            "caught_scenarios": [r.get("scenario_id") for r in _ephemeral_reports
                                 if r.get("final_status") == "defect_found"],
            "discarded_scenarios": [r.get("scenario_id") for r in _ephemeral_reports
                                    if r.get("final_status") != "defect_found"],
            "note": "探针用完即弃：不计入覆盖率分子/分母；命中缺陷可经 K2 人工确认后沉淀",
        }
    # N20：仅在启用 hermetic 预检时输出（未启用不虚标能力）
    if args.hermetic_check:
        execution_report["hermetic"] = {
            "enabled": True,
            "passed": not hermetic_failed,
            "checked_scenarios": len(hermetic_results),
            "failed_scenarios": sum(1 for r in hermetic_results if not r.get("passed")),
            "results": hermetic_results,
        }
    # 微信 C：失败子集重跑时，上一轮通过场景未执行，需合并其结论，避免通过率被误算为 0。
    # L1：结转场景必须打 stale 标记并记录来源，current 与 carried 分开计数，
    # 不得把历史结论当成本轮证据（对应 LoopForge 旧分支 stale 排除）。
    # 仅当 --rerun-failed 生效且上一轮报告可读时合并；默认（不传参）行为完全不变。
    if args.rerun_failed and rerun_prev_report is not None:
        try:
            prev_scenarios = rerun_prev_report.get("scenarios") or []
            rerun_ids = {sc.get("scenario_id") for sc in prev_scenarios
                         if sc.get("status") in ("failed", "defect_found", "error")}
            carried: list[dict] = []
            for sc in prev_scenarios:
                if sc.get("scenario_id") in rerun_ids:
                    continue
                item = dict(sc)
                item["stale"] = True
                item["carried_from"] = {
                    "report": os.path.basename(args.rerun_failed),
                    "generated_at": rerun_prev_report.get("generated_at"),
                }
                carried.append(item)
            current: list[dict] = []
            for sc in (execution_report.get("scenarios") or []):
                item = dict(sc)
                item["stale"] = False
                current.append(item)
            merged = carried + current
            execution_report["scenarios"] = merged
            execution_report["total_scenarios"] = len(merged)
            execution_report["passed_scenarios"] = sum(
                1 for sc in merged if sc.get("status") == "passed")
            execution_report["scenario_pass_rate"] = round(
                execution_report["passed_scenarios"] / max(len(merged), 1), 4)
            carried_passed = sum(1 for sc in carried if sc.get("status") == "passed")
            current_passed = sum(1 for sc in current if sc.get("status") == "passed")
            execution_report["stale_scenario_count"] = len(carried)
            execution_report["rerun_merged"] = {
                "rerun_scenarios": len(current),
                "carried_scenarios": len(carried),
                "merged_total": len(merged),
                "current_pass_rate": round(current_passed / max(len(current), 1), 4),
                "carried_pass_rate": round(carried_passed / max(len(carried), 1), 4),
                "note": "carried 场景来自上一轮报告（stale=true），未在本轮执行，不可当作本轮证据",
            }
        except Exception as exc:  # 非阻断：合并失败仅告警，保留本轮结果
            log.warning("rerun-failed 合并上一轮通过场景失败（不阻断）: %s", exc)

    _save_json(execution_report, os.path.join(args.output, "execution_report.json"))

    # 微信 D：脚本缺陷门禁 pass_gate.json（默认生成报告，阻断默认关）。
    # 口径：script_defect（test_fragile/auth_missing/param_invalid）必须清零才过门禁；
    # real_bug 保持 FAIL 单独报告，不计入脚本门禁分母（真缺陷就该 FAIL，不设 100% 门禁）。
    pass_gate_blocked = False
    if not args.no_pass_gate:
        try:
            script_defect_cats = {"test_fragile", "auth_missing", "param_invalid"}
            script_defects: list[dict] = []
            real_bugs: list[dict] = []
            for r in all_reports:
                for s in r.get("steps", []):
                    if s.get("status") not in ("failed", "failed_inference_assertion"):
                        continue
                    cat = (s.get("failure_classification") or {}).get("category")
                    item = {
                        "scenario_id": r.get("scenario_id"),
                        "step_name": s.get("name"),
                        "api_id": s.get("api_id") or s.get("_api_id"),
                        "category": cat,
                        "message": s.get("message", ""),
                    }
                    if cat in script_defect_cats:
                        script_defects.append(item)
                    elif cat in DEFECT_CATEGORIES:
                        real_bugs.append(item)
            pass_gate = {
                "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "script_defect_count": len(script_defects),
                "real_bug_count": len(real_bugs),
                "script_defects": script_defects,
                "real_bugs": real_bugs,
                "passed": len(script_defects) == 0,
                "scope": "仅脚本缺陷（test_fragile/auth_missing/param_invalid）计入门禁；"
                         "real_bug 单独报告不计入分母",
            }
            _save_json(pass_gate, os.path.join(args.output, "pass_gate.json"))
            if not pass_gate["passed"]:
                log.warning("pass_gate: %d 个脚本缺陷（不阻断，需人工修复用例）", len(script_defects))
                # 阻断默认关：仅 --strict-pass-gate 显式开启才影响退出码
                if args.strict_pass_gate:
                    pass_gate_blocked = True
        except Exception as exc:  # 非阻断：门禁报告失败不影响主报告
            log.warning("pass_gate 生成失败（不阻断）: %s", exc)

    # P0-2.5：候选业务知识（full-flow §2.5）。对 real_bug / env_drift 失败标注候选条目，
    # 供人工审阅后经 business_knowledge.py add 写入；不自动写入，避免误判污染知识库。
    try:
        candidate_bk: list[dict] = []
        for r in all_reports:
            for s in r.get("steps", []):
                if s.get("status") not in ("failed", "failed_inference_assertion"):
                    continue
                cat = (s.get("failure_classification") or {}).get("category")
                if cat not in ("real_bug", "env_drift"):
                    continue
                candidate_bk.append({
                    "api_id": s.get("api_id") or s.get("_api_id"),
                    "kind": "known_defect" if cat == "real_bug" else "business_note",
                    "claim": s.get("message", ""),
                    "evidence_kind": "fact",
                    "source": "machine_candidate",
                    "confidence": (s.get("failure_classification") or {}).get("confidence"),
                    "scenario_id": r.get("scenario_id"),
                    "step_name": s.get("name"),
                    "note": "机器候选，需人工确认后经 business_knowledge.py add 写入",
                })
        execution_report["candidate_business_knowledge"] = candidate_bk
        _save_json(execution_report, os.path.join(args.output, "execution_report.json"))
    except Exception as exc:  # 非阻断
        log.warning("candidate_business_knowledge 生成失败（不阻断）: %s", exc)

    # P0-6: 生成 coverage_report.json（接口覆盖率）
    # 覆盖率基准（P0）：分母必须来自 detector 产物 api_registry.json 的 interfaces 总数，
    # 禁止用已覆盖集合长度兜底（否则无 registry 时覆盖率恒为 100%，无法反映真实覆盖）。
    # 命名空间归一化（P1-2）：registry 接口 id 形如 "METHOD /path@Controller:line"，step 的
    # _api_id 可能带后缀也可能不带，且 path 可能含真实路径段（/orders/123）而 registry 用
    # 模板占位符（/orders/{id}）。统一流程：先剥 @ 后缀取 "METHOD /path"，再把路径段中的
    # 数字/占位符折叠为 {param}，使 "METHOD /orders/123" 与 "METHOD /orders/{id}" 命中同一前缀，
    # 保证 covered ⊆ registry、覆盖率 ≤ 100%，避免同一逻辑接口被拆成多个前缀导致 >100%。
    # 归一化实现已上移为模块级 _fold_path_template（N5/N12 已知问题匹配复用）。
    registry_prefixes: set[str] = set()
    total_in_registry = 0
    if args.registry and os.path.isfile(args.registry):
        try:
            with open(args.registry, encoding="utf-8") as f:
                reg = json.load(f)
            intfs = reg.get("interfaces") or []
            total_in_registry = len(intfs)
            for i in intfs:
                raw = i.get("id", "")
                registry_prefixes.add(_fold_path_template(raw))
        except (OSError, ValueError) as exc:
            log.warning("读取 registry 失败 %s: %s", args.registry, exc)

    covered_apis: set[str] = set()
    # 微信 A：生成覆盖率与执行通过率分开记账。generated = 有 step 引用（原口径）；
    # passed = 该接口所有 step 均通过（无失败 step）。二者分母同为 registry 总数。
    passed_apis: set[str] = set()
    # N29：仅弱断言（status_code）/无断言的步虽然执行成功，但不算"验证通过"，
    # 单独记为 unverified，避免 passed_coverage 把弱断言渲染成已验证覆盖。
    unverified_apis: set[str] = set()
    failed_apis: set[str] = set()
    excluded_quarantined: list[str] = []
    for r in all_reports:
        for s in r.get("steps", []):
            # K4：一次性 diff 探针不计入覆盖率（单独记账，用完即弃）
            if s.get("ephemeral"):
                continue
            api_id = s.get("api_id") or s.get("_api_id") or ""
            if not api_id:
                continue
            # 归一化到 registry 命名空间：剥 @ 后缀并折叠路径模板
            prefix = _fold_path_template(api_id)
            # N2：隔离态接口退出覆盖率基准（分子不含，分母仍为 registry 总数）
            # 状态机可能以原始 id 或折叠前缀为键，统一用 _api_is_quarantined 判定。
            if _api_is_quarantined(tracker, api_id):
                if prefix not in excluded_quarantined:
                    excluded_quarantined.append(prefix)
                continue
            if registry_prefixes:
                # 有 registry 基准：仅当归一化前缀命中 registry 前缀才算覆盖。
                # B2：支持 registry 多段占位符 {param+} 通配匹配（保守，仅多段模板启用）。
                # 成败记账必须落到匹配到的 registry 前缀（而非 step 原始前缀），
                # 否则多段通配命中时 passed/failed 会被后续 &= covered 静默丢弃。
                target = None
                if prefix in registry_prefixes:
                    covered_apis.add(prefix)
                    target = prefix
                else:
                    for rp in sorted(registry_prefixes):
                        if _path_matches(prefix, rp):
                            covered_apis.add(rp)
                            target = rp
                            break
            else:
                # 无 registry 基准：按前缀去重计入，避免同接口多行/多 step 重复计数
                covered_apis.add(prefix)
                target = prefix
            if target is None:
                # 未命中 registry 的 step 不参与通过覆盖/失败覆盖记账
                continue
            # 执行成败记账：仅 passed/SELF_HEALED 计入通过；
            # failed/failed_inference_assertion 计入失败；
            # 其他状态（skipped/error/blocked/not_run/not_verified）不计入通过，
            # 避免把"未执行/未验证"误算为"已通过"导致 passed coverage 虚高。
            _st = s.get("status")
            _vs = s.get("verification_status") or "verified"
            if _st in ("passed", "SELF_HEALED"):
                if _vs == "verified":
                    passed_apis.add(target)
                else:
                    # 弱断言/零有效断言：执行成功但未验证，不进 passed_coverage
                    unverified_apis.add(target)
            elif _st in ("failed", "failed_inference_assertion"):
                failed_apis.add(target)
            # else: skipped/error/blocked/not_run → 不计入 passed 也不计入 failed，
            # 保持"三态记账"语义
    # passed 必须 ⊆ covered（隔离/未命中 registry 的接口不计入通过覆盖）
    passed_apis &= covered_apis
    failed_apis &= covered_apis
    unverified_apis &= covered_apis
    passed_apis -= failed_apis
    unverified_apis -= failed_apis
    unverified_apis -= passed_apis
    # 隔离清单只保留 registry 命名空间内的接口：否则历史/外部前缀混入会让
    # excluded 数量大于 registry，分区计数对不上。
    if registry_prefixes:
        excluded_quarantined = [p for p in excluded_quarantined if p in registry_prefixes]

    # N28：增量覆盖率（相对基线 diff）。分母 = registry 中基线未覆盖的接口数，
    # 分子 = 本轮新增覆盖接口数，呼应"变更回归优先"，不改全量覆盖率口径。
    incremental = {
        "baseline_provided": False,
        "newly_covered_apis": [],
        "newly_covered_count": 0,
        "lost_apis": [],
        "lost_count": 0,
        "incremental_coverage_rate": None,
        "scope": "相对基线未覆盖接口集的新增覆盖率（分母 = registry 中基线未覆盖接口数）",
    }
    if args.coverage_baseline:
        try:
            with open(args.coverage_baseline, encoding="utf-8") as f:
                baseline = json.load(f)
            baseline_covered = {_fold_path_template(x)
                                for x in (baseline.get("covered_api_ids") or [])}
            newly = covered_apis - baseline_covered
            lost = baseline_covered - covered_apis
            if registry_prefixes:
                scope = registry_prefixes - baseline_covered
                rate = round(len(newly & registry_prefixes) / max(len(scope), 1), 4)
            else:
                scope = set()
                rate = None
            incremental = {
                "baseline_provided": True,
                "baseline_path": args.coverage_baseline,
                "baseline_covered_apis": len(baseline_covered),
                "newly_covered_apis": sorted(newly),
                "newly_covered_count": len(newly),
                "lost_apis": sorted(lost),
                "lost_count": len(lost),
                "incremental_scope_size": len(scope),
                "incremental_coverage_rate": rate,
                "scope": "相对基线未覆盖接口集的新增覆盖率（分母 = registry 中基线未覆盖接口数）",
            }
        except (OSError, ValueError) as exc:
            log.warning("读取覆盖率基线失败 %s: %s", args.coverage_baseline, exc)
            incremental["error"] = str(exc)

    # B1 + 微信 A：未通过覆盖端点清单（registry − passed），区分「未生成」与「生成但失败」。
    # 若仅按 registry − covered（生成口径）计算，会把「已生成但执行全失败」误记为已覆盖，
    # 掩盖失败；因此未覆盖按 passed 口径计算：未生成 ∪ 生成但失败，二者互斥且构成全集。
    if registry_prefixes:
        not_generated_set = registry_prefixes - covered_apis
        generated_but_failed_set = failed_apis  # failed_apis ⊆ covered，且与 passed 互斥
        uncovered_set = not_generated_set | generated_but_failed_set
    else:
        not_generated_set = set()
        generated_but_failed_set = set()
        uncovered_set = set()
    uncovered_api_ids = sorted(uncovered_set)
    generated_but_failed = sorted(generated_but_failed_set)
    not_generated = sorted(not_generated_set)

    coverage_report = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "total_apis_in_registry": total_in_registry,
        "covered_apis": len(covered_apis),
        "coverage_rate": round(len(covered_apis) / max(total_in_registry, 1), 4),
        "covered_api_ids": sorted(covered_apis),
        # 微信 A：生成覆盖率（有场景生成）与执行通过覆盖率分开记账
        "generated_coverage": {
            "covered_apis": len(covered_apis),
            "coverage_rate": round(len(covered_apis) / max(total_in_registry, 1), 4),
            "covered_api_ids": sorted(covered_apis),
            "definition": "有 step 引用且归一化前缀命中 registry 即计入（不要求断言通过）",
        },
        "passed_coverage": {
            "passed_apis": len(passed_apis),
            "coverage_rate": round(len(passed_apis) / max(total_in_registry, 1), 4),
            "covered_api_ids": sorted(passed_apis),
            "definition": "该接口所有通过 step 均为 verified 断言（弱断言/零有效断言不计入）",
        },
        # N29：执行成功但只有弱断言（status_code）或无断言的接口，单独记账
        "unverified_coverage": {
            "unverified_apis": len(unverified_apis),
            "coverage_rate": round(len(unverified_apis) / max(total_in_registry, 1), 4),
            "covered_api_ids": sorted(unverified_apis),
            "definition": "step 执行成功但 verification_status 为 weak/not_verified，"
                          "不计入 passed_coverage",
        },
        # 失败接口显式清单（covered 且存在失败 step），供审计复核三态分区
        "failed_apis": len(failed_apis),
        "failed_api_ids": sorted(failed_apis),
        # B1：显式未覆盖端点清单（registry − passed，即未生成 + 生成但失败）
        "uncovered_api_ids": uncovered_api_ids,
        "uncovered_count": len(uncovered_api_ids),
        # 微信 A：未覆盖原因（两者互斥，合起来等于 uncovered_api_ids）
        "uncovered_reason": {
            "not_generated": not_generated,
            "generated_but_failed": generated_but_failed,
            "not_generated_count": len(not_generated),
            "generated_but_failed_count": len(generated_but_failed),
        },
        # N2：被隔离退出覆盖率基准的接口（flaky/环境反复失败）
        "excluded_quarantined": sorted(excluded_quarantined),
        # N28：统计口径显式化（分子分母、成功条件作用范围），防分母隐式变化
        "normalization": {
            "covered_definition": "step 携带 api_id 且归一化前缀命中 registry 即计入覆盖"
                                  "（不要求断言通过）",
            "id_normalization": "剥离 @Controller:line 后缀，路径段数字/占位符折叠为 {param}",
            "denominator": "api_registry.json 的 interfaces 总数；无 registry 时为 0，覆盖率计 0",
            "quarantined": "N2 隔离接口从分子剔除，分母不变",
            "window": "单次运行，不跨运行累积",
            "generated_vs_passed": "generated_coverage 只要求生成，passed_coverage 要求执行通过"
                                   "且 step 断言强度为 verified（N29：仅 status_code 的 weak 与零断言"
                                   "的 not_verified 记入 unverified_coverage，不计入 passed_coverage）",
            "uncovered": "uncovered_api_ids = registry − passed（= 未生成 ∪ 生成但失败）；"
                         "uncovered_reason 中 not_generated 与 generated_but_failed 互斥且构成全集",
            "partition": "covered + not_generated == total 且二者互斥；excluded_quarantined ⊆ not_generated；"
                         "uncovered_api_ids 是 registry − passed，与 covered 存在重叠（重叠部分即 failed_apis），"
                         "不能与 covered、excluded 直接相加",
            "status_sets": "failed_api_ids / passed_coverage.covered_api_ids / "
                           "unverified_coverage.covered_api_ids 三者互斥且构成 covered_api_ids",
        },
        "incremental": incremental,
    }
    _save_json(coverage_report, os.path.join(args.output, "coverage_report.json"))

    # N24：报告时间戳留档 —— 指定 --report-basename 后按 {basename}-{ts}.json 落盘，
    # 历史报告不被新 run 冲掉；默认仍写固定名（向后兼容）。
    if args.report_basename:
        ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        archive_path = os.path.join(args.output, f"{args.report_basename}-{ts}.json")
        _save_json(execution_report, archive_path)
        log.info("N24 时间戳留档: %s", archive_path)

    log.info("Audit 报告: %s", audit_path)
    log.info("执行报告: %s", os.path.join(args.output, "execution_report.json"))
    log.info("覆盖报告: %s", os.path.join(args.output, "coverage_report.json"))

    # P1：失败根因诊断（默认开启，失败无感）。只读 execution_report，不重新执行、不发请求；
    # 任何异常仅告警，不影响退出码与主报告。--no-diagnose 关闭。
    if not args.no_diagnose:
        try:
            import subprocess
            diag_out = os.path.join(args.output, "diagnose")
            diag_cmd = [sys.executable,
                        os.path.join(os.path.dirname(os.path.abspath(__file__)), "diagnose.py"),
                        "--execution-report", os.path.join(args.output, "execution_report.json"),
                        "--output", diag_out]
            if args.registry and os.path.isfile(args.registry):
                diag_cmd += ["--registry", args.registry]
            subprocess.run(diag_cmd, check=False, timeout=120)
        except Exception as exc:  # 非阻断
            log.warning("diagnose 生成失败（不阻断）: %s", exc)

    # K2：缺陷确认 → 回归用例反哺（默认关闭）。仅当 --bug-regression 显式开启时执行；
    # 未提供 --confirmed-bugs 时只输出候选清单，不生成用例。任何异常不阻断主流程。
    if args.bug_regression:
        try:
            import subprocess
            bug_out = os.path.join(args.output, "bug_regression")
            bug_cmd = [sys.executable,
                       os.path.join(os.path.dirname(os.path.abspath(__file__)), "bug_regression.py"),
                       "--execution-report", os.path.join(args.output, "execution_report.json"),
                       "--report-dir", args.output,
                       "--output", bug_out]
            if args.scenario_path:
                bug_cmd += ["--scenario-dir", args.scenario_path]
            if args.confirmed_bugs:
                bug_cmd += ["--confirmed-bugs", args.confirmed_bugs]
            subprocess.run(bug_cmd, check=False, timeout=120)
        except Exception as exc:  # 非阻断
            log.warning("bug_regression 生成失败（不阻断）: %s", exc)

    # pro I：测试记忆版本快照（默认开启，失败无感）。记录本轮配置指纹 + 结果摘要，
    # 便于回溯与对比上次成功运行。--no-snapshot 关闭。
    if not args.no_snapshot:
        try:
            snap_dir = os.path.join(args.output, "snapshots")
            os.makedirs(snap_dir, exist_ok=True)
            ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            snapshot = {
                "snapshot_version": ts,
                "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "config": {
                    "base_url": args.base_url,
                    "scenario_path": args.scenario_path,
                    "registry": args.registry,
                    "suite": args.suite,
                    "role": args.role,
                },
                # L2：内容指纹，用于判断两次运行的配置是否真的变化
                "fingerprints": config_fingerprint,
                "result": {
                    "total_scenarios": execution_report.get("total_scenarios"),
                    "passed_scenarios": execution_report.get("passed_scenarios"),
                    "scenario_pass_rate": execution_report.get("scenario_pass_rate"),
                    "final_exit_code": final_exit_code,
                },
            }
            _save_json(snapshot, os.path.join(snap_dir, f"snapshot_{ts}.json"))
        except Exception as exc:  # 非阻断
            log.warning("测试记忆快照生成失败（不阻断）: %s", exc)

    # 微信 D：--strict-pass-gate 且存在脚本缺陷时阻断（默认不阻断）
    if pass_gate_blocked and final_exit_code == 0:
        log.error("strict-pass-gate: 存在脚本缺陷，按门禁阻断（退出码 1）")
        final_exit_code = 1
    # T2：释放 output 锁（异常退出时由 TTL 回收）
    if output_lock is not None:
        output_lock.release()
    return final_exit_code


if __name__ == "__main__":
    # P2：未捕获异常落 traceback 并以非 0 退出，避免 CI 只看到一行 rc
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("runner 被用户中断", file=sys.stderr)
        raise SystemExit(130)
    except SystemExit:
        raise
    except Exception:
        import traceback
        traceback.print_exc()
        raise SystemExit(1)
