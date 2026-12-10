"""结论可信度三问（N27）。

回答"这条结论能不能支撑发布决策"：
- verified_what：验证了什么（接口 / 步骤 / 断言条数）
- actually_executed：是否真实执行（skipped/blocked/error/plan 不算执行）
- reviewable：结果可否复核（每个执行步骤都有断言与原始响应/异常证据）

指标全部由脚本客观计算，不接受人工/模型兜底（与文章2 方法论一致）。
"""
from __future__ import annotations

_EXECUTED_STATE = "executed"


def _assertion_stats(step: dict) -> tuple[int, int]:
    # 过滤 status_code/schema 的占位断言（未声明断言时默认返回，不构成有效验证）
    assertions = [a for a in (step.get("assertions") or []) if not a.get("placeholder")]
    passed = sum(1 for a in assertions if a.get("passed", False))
    return len(assertions), passed


def build_confidence(scenario_id: str, steps: list[dict],
                     report_file: str = "") -> dict:
    """为单个场景生成三问结论。"""
    executed = [s for s in steps if s.get("evidence_state") == _EXECUTED_STATE]
    not_executed = [s for s in steps if s.get("evidence_state") != _EXECUTED_STATE]

    apis = sorted({s.get("api_id") for s in executed if s.get("api_id")})
    assertions_total = 0
    assertions_passed = 0
    evidence_refs: list[dict] = []
    for step in executed:
        total, passed = _assertion_stats(step)
        assertions_total += total
        assertions_passed += passed
        evidence_refs.append({
            "step": step.get("name"),
            "api_id": step.get("api_id", ""),
            "status": step.get("status"),
            "http_status": (step.get("http_response") or {}).get("status_code"),
            "assertions": total,
            "assertions_passed": passed,
        })

    # 可复核：每个真实执行步骤都有断言，且保留原始响应或异常证据
    reviewable = bool(executed) and all(
        ref["assertions"] > 0 for ref in evidence_refs
    ) and all(
        ("http_response" in step) or ("error" in step) for step in executed
    )

    return {
        "verified_what": {
            "scenario_id": scenario_id,
            "apis": apis,
            "steps": [s.get("name") for s in executed],
            "assertions_total": assertions_total,
            "assertions_passed": assertions_passed,
            "summary": f"验证了 {len(apis)} 个接口、{len(executed)} 个步骤、"
                       f"{assertions_total} 条断言",
        },
        "actually_executed": {
            "executed": bool(executed),
            "executed_steps": len(executed),
            "not_executed_steps": len(not_executed),
            "not_executed_detail": [
                {
                    "step": s.get("name"),
                    "status": s.get("status"),
                    "reason": "skipped/blocked/error/plan 不计入真实执行",
                }
                for s in not_executed[:20]
            ],
        },
        "reviewable": {
            "reviewable": reviewable,
            "report_file": report_file,
            "evidence_refs": evidence_refs,
        },
    }


def summarize_confidence(reports: list[dict]) -> dict:
    """聚合多个场景的三问结论到 execution_report / execution_audit。"""
    apis: set[str] = set()
    executed_steps = 0
    not_executed_steps = 0
    assertions_total = 0
    assertions_passed = 0
    reviewable_scenarios = 0

    for report in reports:
        conf = report.get("confidence") or {}
        verified = conf.get("verified_what") or {}
        executed = conf.get("actually_executed") or {}
        reviewable = conf.get("reviewable") or {}
        apis.update(verified.get("apis") or [])
        executed_steps += int(executed.get("executed_steps") or 0)
        not_executed_steps += int(executed.get("not_executed_steps") or 0)
        assertions_total += int(verified.get("assertions_total") or 0)
        assertions_passed += int(verified.get("assertions_passed") or 0)
        if reviewable.get("reviewable"):
            reviewable_scenarios += 1

    return {
        "verified_what": {
            "scenario_count": len(reports),
            "apis": sorted(apis),
            "api_count": len(apis),
            "executed_steps": executed_steps,
            "assertions_total": assertions_total,
            "assertions_passed": assertions_passed,
            "summary": f"{len(reports)} 个场景验证了 {len(apis)} 个接口、"
                       f"{executed_steps} 个步骤、{assertions_total} 条断言",
        },
        "actually_executed": {
            "executed": executed_steps > 0,
            "executed_steps": executed_steps,
            "not_executed_steps": not_executed_steps,
            "note": "skipped/blocked/error/plan 不计入真实执行",
        },
        "reviewable": {
            "reviewable": bool(reports) and reviewable_scenarios == len(reports),
            "reviewable_scenarios": reviewable_scenarios,
            "total_scenarios": len(reports),
            "note": "reviewable 要求每个执行步骤都有断言与原始响应/异常证据",
        },
    }
