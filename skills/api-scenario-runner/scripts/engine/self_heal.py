"""阶段3: 自愈执行器（engine 对称实现）。

与 codegen 侧的 SelfHealHelper.java 同构。当 step 命中可恢复状态码
（408/409/429/5xx）或断言失败（retry_on_assertion=true）时，按配置执行
幂等自愈动作（refresh_auth / reseed_data / wait_for_upstream）后重试整个
step，避免把「可恢复的瞬态失败」误判为接口缺陷。

约束（沿用工程约定）:
  - 自愈动作必须幂等，可安全重跑。
  - 只重试可恢复状态码（默认 408/409/429/5xx），不重试 400/401/403/404。
  - max_retries 有上限（默认 2），防止死循环放大 CI 时间。
  - 每次尝试的 self_heal_attempted 标记写入 step_report（"尝试过"语义）；
    只有重试后真正通过才置 self_healed（"自愈成功"语义），两者严格分离，
    避免"尝试过自愈"被统计成"自愈成功"（observe 不造假绿灯）。
  - 仅对 evidence_kind=fact 的步骤启用（负向/推断步骤的失败是真实缺陷，
    不参与自愈，避免掩盖 N 系列负向断言的正确性）。
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable

import requests

from .auth_handler import AuthHandler
from .db_helper import DbHelper
from .step_executor import execute_step
from .variable_pool import VariablesPool

log = logging.getLogger("engine.self_heal")

DEFAULT_RETRY_CODES = [408, 409, 429, 500, 502, 503, 504]
DEFAULT_ACTIONS = ["refresh_auth", "wait_for_upstream"]
# wait_for_upstream 默认探测配置：不配置 upstream_url 时回退到 base_url 根路径
DEFAULT_UPSTREAM_TIMEOUT_MS = 5000
DEFAULT_UPSTREAM_INTERVAL_MS = 200
_UPSTREAM_OK_BELOW = 500  # 5xx 视为上游未就绪


def _http_probe(url: str, timeout_s: float = 2.0) -> int | None:
    """对上游做一次真实 HTTP 探测；返回状态码，网络异常返回 None。"""
    try:
        return requests.get(url, timeout=timeout_s).status_code
    except requests.RequestException:
        return None


def _wait_for_upstream(sh: dict, step: dict, base_url: str) -> bool:
    """真实轮询上游：直到返回状态码 < 500 或超时。

    优先使用 self_heal.upstream_url；未配置时探测 base_url 根路径。
    网络异常/5xx 都视为“未就绪”，继续轮询直到超时。
    """
    url = sh.get("upstream_url") or base_url
    timeout_ms = int(sh.get("upstream_timeout_ms", DEFAULT_UPSTREAM_TIMEOUT_MS))
    interval_ms = int(sh.get("upstream_interval_ms", DEFAULT_UPSTREAM_INTERVAL_MS))
    deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
    while True:
        code = _http_probe(url)
        if code is not None and code < _UPSTREAM_OK_BELOW:
            log.info("[SELF_HEAL] wait_for_upstream ready url=%s status=%s", url, code)
            return True
        if time.monotonic() >= deadline:
            log.warning("[SELF_HEAL] wait_for_upstream timeout url=%s last_status=%s timeout_ms=%d",
                        url, code, timeout_ms)
            return False
        time.sleep(max(0.05, interval_ms / 1000.0))


def _expand_prep_steps(scenario: dict, vars_pool: VariablesPool) -> list[dict]:
    """展开 prep 步骤（支持 loop）；无法复用 engine_runner 时按原样返回。"""
    raw = ((scenario.get("prep") or {}).get("steps") or [])
    if not raw:
        return []
    if not any(isinstance(s, dict) and s.get("loop") for s in raw):
        return raw
    try:
        from engine_runner import _expand_steps  # 延迟导入，避免循环依赖
        return _expand_steps(raw, vars_pool)
    except Exception:  # noqa: BLE001 - 展开失败时退回未展开步骤
        return raw


def _reseed_data(scenario: dict | None, base_url: str,
                 execute_fn: Callable, vars_pool: VariablesPool,
                 auth_handler: AuthHandler, db_helper: DbHelper) -> bool:
    """真实重放数据准备：DB 清理 + prep 链路。

    幂等性由 prep/setup 的既有约定保证（清理 SQL 必须带 WHERE）。
    未配置任何可重放内容时返回 False（unsupported），不得假装成功。
    """
    if not scenario:
        log.warning("[SELF_HEAL] reseed_data unsupported: 缺少 scenario 上下文")
        return False

    did_something = False
    setup = scenario.get("setup") or {}
    for sql in setup.get("db_cleanup_before") or []:
        record = db_helper.execute_cleanup(sql, vars_pool)
        if not record.get("passed") and not record.get("skipped"):
            log.warning("[SELF_HEAL] reseed_data 清理失败: %s (%s)",
                        str(sql)[:120], record.get("details"))
            return False
        did_something = True

    prep_steps = _expand_prep_steps(scenario, vars_pool)
    for ps in prep_steps:
        try:
            sr = execute_fn(ps, base_url, vars_pool, auth_handler, db_helper,
                            ps.get("evidence_kind", "fact"), "prep", None)
        except Exception as exc:  # noqa: BLE001
            log.warning("[SELF_HEAL] reseed_data prep 执行异常 %s: %s",
                        ps.get("name"), exc)
            return False
        if sr.get("status") not in ("passed", "SELF_HEALED", "skipped", "SKIPPED_PLAN_ONLY"):
            log.warning("[SELF_HEAL] reseed_data prep 失败 %s: status=%s",
                        ps.get("name"), sr.get("status"))
            return False
        did_something = True

    if not did_something:
        log.warning("[SELF_HEAL] reseed_data unsupported: 场景未配置 "
                    "setup.db_cleanup_before 或 prep.steps")
        return False
    log.info("[SELF_HEAL] reseed_data 完成（cleanup_sql=%d, prep_steps=%d）",
             len(setup.get("db_cleanup_before") or []), len(prep_steps))
    return True


def _run_action(action: str, step: dict, auth_handler: AuthHandler,
                db_helper: DbHelper, vars_pool: VariablesPool, *,
                sh: dict, base_url: str, scenario: dict | None,
                execute_fn: Callable) -> bool:
    """幂等自愈动作分发。返回 False 表示无法恢复，立即中断自愈。"""
    auth_ref = step.get("auth_ref")
    try:
        if action == "refresh_auth":
            token = auth_handler.refresh_token(auth_ref)
            log.info("[SELF_HEAL] refresh_auth auth_ref=%s -> token_len=%d",
                     auth_ref, len(token or ""))
            return True  # 重登本身成功即视为可继续；token 无效会在下次请求暴露
        if action == "reseed_data":
            return _reseed_data(scenario, base_url, execute_fn, vars_pool,
                                auth_handler, db_helper)
        if action == "wait_for_upstream":
            return _wait_for_upstream(sh, step, base_url)
        if action == "sleep":
            time.sleep(0.3)
            return True
        log.warning("[SELF_HEAL] unknown/unsupported action: %s", action)
        return False
    except Exception as exc:  # noqa: BLE001
        log.warning("[SELF_HEAL] action '%s' FAILED: %s", action, exc)
        return False


def _retryable_status(status_code: int | None, retry_codes: list[int]) -> bool:
    return status_code is not None and status_code in (retry_codes or DEFAULT_RETRY_CODES)


def _parse_retry_after(headers: dict | None) -> float | None:
    """解析 429 响应头 Retry-After（秒数或 HTTP 日期）。无法解析返回 None。"""
    if not headers:
        return None
    # 大小写不敏感查找
    raw = None
    for k, v in headers.items():
        if str(k).lower() == "retry-after":
            raw = v
            break
    if raw is None:
        return None
    raw = str(raw).strip()
    if not raw:
        return None
    # 纯数字：秒数
    try:
        secs = float(raw)
        return max(0.0, secs)
    except ValueError:
        pass
    # HTTP 日期
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError):
        return None


def _failure_signature(report: dict) -> tuple:
    """失败签名：分类 + 状态码 + 证据指纹，用于判断重试是否产生新证据。"""
    fc = report.get("failure_classification") or {}
    status_code = (report.get("http_response") or {}).get("status_code")
    evidence = fc.get("evidence") or []
    ev_fp = tuple(str(e)[:80] for e in evidence)
    return (fc.get("category"), status_code, ev_fp)


def execute_step_with_self_heal(step: dict, base_url: str, vars_pool: VariablesPool,
                                auth_handler: AuthHandler, db_helper: DbHelper,
                                evidence_kind: str = "fact", phase: str = "steps",
                                failed_producers: set[str] | None = None,
                                execute_fn: Callable | None = None,
                                scenario: dict | None = None,
                                env_blocked_heuristic: bool = True,
                                allow_extract_deep_search: bool = False,
                                require_db_anchor: bool = True) -> dict:
    """阶段3 入口：包装 execute_step，失败时按 self_heal 配置重试。

    execute_fn 供测试注入（默认 execute_step），便于单测验证自愈逻辑而不发真实请求。
    scenario 用于 reseed_data 重放 setup.db_cleanup_before / prep 链路。
    env_blocked_heuristic 透传 K1 环境受阻归因开关（仅关闭时才显式传参，保持旧调用签名）。
    """
    # scenario 级默认 + step 级覆盖（与 codegen 侧 translate_self_heal 同口径）
    sh = {**((scenario or {}).get("self_heal") or {}), **(step.get("self_heal") or {})}
    execute_fn = execute_fn or execute_step
    _env_kw = {} if env_blocked_heuristic else {"env_blocked_heuristic": False}
    if allow_extract_deep_search:
        _env_kw["allow_extract_deep_search"] = True
    # R2：仅在显式降级（逃生口）时透传，保持注入 execute_fn 的旧签名可用
    if not require_db_anchor:
        _env_kw["require_db_anchor"] = False

    if not sh:
        # 未声明自愈：走原逻辑，零侵入
        return execute_fn(step, base_url, vars_pool, auth_handler, db_helper,
                          evidence_kind, phase, failed_producers, **_env_kw)

    # 负向/推断步骤不参与自愈：其失败是「服务端未按预期拒绝非法输入」，
    # 属真实缺陷，重试会掩盖 N 系列断言的正确性。
    if evidence_kind == "inference":
        return execute_fn(step, base_url, vars_pool, auth_handler, db_helper,
                          evidence_kind, phase, failed_producers, **_env_kw)

    max_retries = max(0, int(sh.get("max_retries", 2)))
    retry_codes = list(sh.get("retry_status_codes") or DEFAULT_RETRY_CODES)
    retry_on_assertion = bool(sh.get("retry_on_assertion", False))
    actions = list(sh.get("on_failure_actions") or DEFAULT_ACTIONS)

    report = execute_fn(step, base_url, vars_pool, auth_handler, db_helper,
                        evidence_kind, phase, failed_producers, **_env_kw)

    attempted = False
    prev_signature = None
    for attempt in range(max_retries):
        status = report.get("status")
        if status in ("passed", "skipped", "SKIPPED_PLAN_ONLY"):
            return report

        status_code = (report.get("http_response") or {}).get("status_code")
        assertion_failed = status in ("failed", "failed_inference_assertion")
        retryable = _retryable_status(status_code, retry_codes) or (
            assertion_failed and retry_on_assertion)

        if not retryable:
            return report

        # 无新证据不耗轮次：本次失败签名与上次完全相同 → 提前停止。
        # 首次进入时 prev_signature 为 None，不触发。
        cur_signature = _failure_signature(report)
        if prev_signature is not None and cur_signature == prev_signature:
            report["self_heal_attempted"] = True
            report["self_heal_attempt"] = attempt
            report["self_heal_stopped_no_new_evidence"] = True
            log.info("[SELF_HEAL] step=%s 重试无新证据（签名相同），提前停止 attempt=%d/%d",
                     step.get("name"), attempt, max_retries)
            return report
        prev_signature = cur_signature

        # 进入重试即视为"尝试过自愈"；是否成功由重跑结果决定，二者分开标记。
        attempted = True
        log.info("[SELF_HEAL] step=%s status=%s http=%s attempt=%d/%d",
                 step.get("name"), status, status_code, attempt + 1, max_retries)

        # 429 智能等待：优先按服务器 Retry-After 建议等待，无该头降级固定 sleep。
        if status_code == 429:
            retry_after = _parse_retry_after((report.get("http_response") or {}).get("headers"))
            if retry_after is not None:
                log.info("[SELF_HEAL] 429 Retry-After=%.1fs，按服务器建议等待", retry_after)
                time.sleep(retry_after)
            else:
                time.sleep(0.3)

        # 执行自愈动作；任一失败立即中断
        for action in actions:
            if not _run_action(action, step, auth_handler, db_helper, vars_pool,
                               sh=sh, base_url=base_url, scenario=scenario,
                               execute_fn=execute_fn):
                report["self_heal_attempted"] = True
                report["self_heal_attempt"] = attempt + 1
                report["self_heal_aborted"] = action
                return report

        # 重试：每次重新执行整个 step（含 HTTP + 断言）
        report = execute_fn(step, base_url, vars_pool, auth_handler, db_helper,
                            evidence_kind, phase, failed_producers, **_env_kw)
        # 自愈成功仅认「首次即通过」；error/blocked（环境/依赖异常）不视为自愈成功，
        # 否则会把环境故障误判为已修复的脆弱点。
        if report.get("status") == "passed":
            report["self_heal_attempted"] = True
            report["self_healed"] = True
            report["self_heal_attempt"] = attempt + 1
            report["evidence_state"] = "executed"
            # 评估文档 3.2④: 自愈后通过以显式 SELF_HEALED 标记，计入成功率
            # 但不与「首次即通过」混淆，便于人工核查真实脆弱点。
            report["status"] = "SELF_HEALED"
            return report

    # 重试耗尽：保留最终 report。只标记"尝试过自愈"，不标记"自愈成功"。
    if attempted:
        report["self_heal_attempted"] = True
        report["self_heal_attempt"] = max_retries
    return report
