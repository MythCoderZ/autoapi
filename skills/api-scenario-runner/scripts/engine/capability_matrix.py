"""能力矩阵对账（N19）。

对声明的"能力点清单"动态打 used 标 + 证据，未触发标「可用·未用于本次」，
防止"文档声称有、实际没用"（报告可信度）。

设计原则：
- 纯标准库，零第三方依赖。
- 能力点是**声明式清单**（静态定义 + 检测函数），不是硬编码布尔。
- 每次报告生成时对账：根据本次执行实际消费的组件（report 字段 / args /
  输入产物）推断哪些能力点被触发（used + evidence），哪些声明了但未触发
  （available_not_used）。证据链可追溯（对应组件/字段）。
"""
from __future__ import annotations

from typing import Any, Callable

# 能力点定义：id -> (名称, 描述, 检测函数)
# 检测函数签名：ctx -> (used: bool, evidence: str)
#   ctx 包含 report（本次 execution_report 或聚合报告）、args（CLI 参数）、
#   registry（接口注册表，可选）。
_Capability = tuple[str, str, Callable[[dict], tuple[bool, str]]]


def _has(report: dict, *keys: str) -> bool:
    """report 中任一 key 存在且非空即视为命中。"""
    for k in keys:
        v = report.get(k)
        if v:
            return True
    return False


def _has_scenario_type(report: dict, scenario_type: str) -> bool:
    for sc in report.get("scenarios", []) or []:
        if sc.get("scenario_type") == scenario_type:
            return True
    steps = report.get("steps", []) or []
    return any(s.get("scenario_type") == scenario_type for s in steps)


def _any_scenario(report: dict, predicate: Callable[[dict], bool]) -> bool:
    """聚合报告里 scenarios 为逐场景完整报告时，任一场景命中即视为 used。"""
    return any(predicate(sc) for sc in (report.get("scenarios") or []))


def _capabilities() -> list[_Capability]:    return [
        ("scenario_generation", "主链路场景生成",
         "detector+modeler 从源码契约生成正向场景",
         lambda ctx: (bool(ctx.get("scenarios")) or bool((ctx.get("report") or {}).get("scenarios")),
                      "report.scenarios 非空")),
        ("negative_scenario", "负向场景",
         "N 规则注入负向/安全场景（OWASP API Top10 映射）",
         lambda ctx: (_has_scenario_type(ctx.get("report") or {}, "negative") or
                      bool((ctx.get("report") or {}).get("traceability_matrix")),
                      "scenario_type=negative 或 traceability_matrix 存在")),
        ("regression_scenario", "回归场景",
         "变更回归场景（针对 diff/变更接口集）",
         lambda ctx: (_has_scenario_type(ctx.get("report") or {}, "regression"),
                      "scenario_type=regression")),
        ("failure_classification", "失败六分类（N1）",
         "failed 细分为 product_defect/environment/flaky/script_bug/known_issue/unknown",
         lambda ctx: (_has(ctx.get("report") or {}, "failure_trend", "failure_classifications"),
                      "report.failure_trend 或 failure_classifications 非空")),
        ("quarantine", "失败簇状态机（N2）",
         "跨运行失败轨迹驱动 flaky_watch/quarantined，隔离出主回归与覆盖率基准",
         lambda ctx: (_has(ctx.get("report") or {}, "failure_trend"),
                      "report.failure_trend 列出 flaky_watch/quarantined 簇")),
        ("self_heal", "自愈重试（N3）",
         "失败后重试原步骤，成功标 SELF_HEALED 但不回写断言",
         lambda ctx: (_has(ctx.get("report") or {}, "self_heal"),
                      "report.self_heal 存在")),
        ("coverage_report", "接口覆盖率",
         "覆盖率以 api_registry.json interfaces 为分母，口径可追溯",
         lambda ctx: (_has(ctx.get("report") or {}, "coverage", "coverage_rate"),
                      "report.coverage 或 coverage_rate 非空")),
        ("dry_run", "--dry-run 逃生口（N6）",
         "改变测试集的命令先预览不写文件",
         lambda ctx: (bool((ctx.get("args") or {}).get("dry_run")),
                      "args.dry_run=True")),
        ("predict_risk", "预测风险分（N18）",
         "history→[0,1] 风险分 + 置信度门，驱动回归优先级",
         lambda ctx: (bool((ctx.get("report") or {}).get("predict_report", {}).get("enabled")),
                      "report.predict_report.enabled=True")),
        ("evolution", "演进闭环（N14）",
         "失败→候选→draft 待确认→重跑，四条件停轮（N21）",
         lambda ctx: (bool((ctx.get("report") or {}).get("evolution_report", {}).get("enabled")),
                      "report.evolution_report.enabled=True")),
        ("traceability_matrix", "TRACEABILITY 矩阵",
         "N规则 ↔ OWASP API Top10 覆盖矩阵（能力对账输入）",
         lambda ctx: (bool((ctx.get("report") or {}).get("traceability_matrix")),
                      "report.traceability_matrix 存在")),
        ("hermetic_stub", "先桩后真接入（N20）",
         "新接口先 hermetic（MockTransport 桩）跑绿再实连",
         lambda ctx: (bool((ctx.get("report") or {}).get("hermetic")),
                      "report.hermetic 存在")),
        ("llm_cost_accounting", "LLM 成本两层账（N22）",
         "llm_usage 聚合 + llm_detail 明细分离",
         lambda ctx: (_has(ctx.get("report") or {}, "llm_usage", "llm_detail"),
                      "report.llm_usage/llm_detail 存在")),
        ("fixture_tiers", "数据构造三档（N25）",
         "A 构造 / B 真实 / C 可复用 fixture 声明与求值",
         lambda ctx: (_any_scenario(ctx.get("report") or {},
                                    lambda sc: bool((sc.get("fixtures") or {}).get("records"))),
                      "场景 fixtures.records 非空")),
        ("dependency_dag", "步骤 DAG 级联（N26）",
         "step 显式 depends_on，上游未通过则级联跳过并标 dependency_skipped",
         lambda ctx: (_any_scenario(ctx.get("report") or {},
                                    lambda sc: any(d.get("depends_on")
                                                   for d in (sc.get("dependency_graph") or []))),
                      "场景 dependency_graph 中存在 depends_on 声明")),
        ("confidence_3q", "结论可信度三问（N27）",
         "verified_what / actually_executed / reviewable 三字段可追溯",
         lambda ctx: (_any_scenario(ctx.get("report") or {},
                                    lambda sc: bool(sc.get("confidence"))),
                      "场景 confidence 存在")),
        ("incremental_coverage", "增量覆盖率（N28）",
         "相对基线未覆盖接口集的新增覆盖率，支撑变更回归优先",
         lambda ctx: (bool((ctx.get("args") or {}).get("coverage_baseline")),
                      "args.coverage_baseline 已提供")),
        ("known_issue_registry", "已知问题知识库（N5/N12）",
         "draft→published 两态登记，命中 published 的失败归 known_issue",
         lambda ctx: (bool((ctx.get("report") or {}).get("known_issues")),
                      "report.known_issues 非空")),
    ]


# ── L5：验收矩阵静态声明（运行前置 + 是否有自动化保护路径 + 验证方式）──
# needs 是运行该能力所需的前置条件标签；auto_covered=False 的能力进入 not_covered 清单。
_CAPABILITY_META: dict[str, dict[str, Any]] = {
    "scenario_generation": {"needs": [], "auto_covered": True,
                            "verify_with": "report.scenarios 非空"},
    "negative_scenario": {"needs": [], "auto_covered": True,
                          "verify_with": "scenario_type=negative"},
    "regression_scenario": {"needs": ["change_context"], "auto_covered": True,
                            "verify_with": "scenario_type=regression"},
    "failure_classification": {"needs": ["state_path"], "auto_covered": True,
                               "verify_with": "report.failure_trend / failure_classifications"},
    "quarantine": {"needs": ["state_path"], "auto_covered": True,
                   "verify_with": "report.failure_trend"},
    "self_heal": {"needs": [], "auto_covered": True,
                  "verify_with": "scenario.self_heal"},
    "coverage_report": {"needs": ["registry"], "auto_covered": True,
                        "verify_with": "report.coverage_rate"},
    "dry_run": {"needs": [], "auto_covered": True,
                "verify_with": "args.dry_run"},
    "predict_risk": {"needs": ["state_path", "run_history"], "auto_covered": True,
                     "verify_with": "report.predict_report.enabled"},
    "evolution": {"needs": [], "auto_covered": True,
                  "verify_with": "report.evolution_report.enabled"},
    "traceability_matrix": {"needs": [], "auto_covered": True,
                            "verify_with": "report.traceability_matrix"},
    "hermetic_stub": {"needs": ["hermetic_check"], "auto_covered": True,
                      "verify_with": "report.hermetic"},
    "llm_cost_accounting": {"needs": ["llm_usage"], "auto_covered": True,
                            "verify_with": "report.llm_usage / llm_detail"},
    "fixture_tiers": {"needs": ["fixtures"], "auto_covered": True,
                      "verify_with": "scenario.fixtures.records"},
    "dependency_dag": {"needs": [], "auto_covered": True,
                       "verify_with": "scenario.dependency_graph"},
    "confidence_3q": {"needs": [], "auto_covered": True,
                      "verify_with": "scenario.confidence"},
    "incremental_coverage": {"needs": ["coverage_baseline"], "auto_covered": True,
                             "verify_with": "args.coverage_baseline"},
    "known_issue_registry": {"needs": ["state_path"], "auto_covered": True,
                             "verify_with": "report.known_issues"},
}

# 能从本次场景中定位"保护用例"的能力：返回命中的 scenario_id
_PROTECTING_PREDICATES: dict[str, Callable[[dict], bool]] = {
    "negative_scenario": lambda sc: sc.get("scenario_type") == "negative",
    "regression_scenario": lambda sc: sc.get("scenario_type") == "regression",
    "self_heal": lambda sc: bool(sc.get("self_heal")),
    "fixture_tiers": lambda sc: bool((sc.get("fixtures") or {}).get("records")),
    "dependency_dag": lambda sc: any(d.get("depends_on")
                                     for d in (sc.get("dependency_graph") or [])),
    "confidence_3q": lambda sc: bool(sc.get("confidence")),
}


def _protecting_cases(ctx: dict, cid: str, limit: int = 50) -> list[str]:
    predicate = _PROTECTING_PREDICATES.get(cid)
    if not predicate:
        return []
    ids: list[str] = []
    for sc in (ctx.get("report") or {}).get("scenarios") or []:
        try:
            if predicate(sc):
                sid = sc.get("scenario_id")
                if sid and sid not in ids:
                    ids.append(sid)
        except Exception:  # 单条场景异常不影响对账
            continue
        if len(ids) >= limit:
            break
    return ids


def reconcile(report: dict, args: dict | None = None,
              registry: dict | None = None) -> dict[str, Any]:
    """对账能力点：返回 {capabilities, used_count, available_not_used_count}。

    每个能力点打 used 标（带证据链）或 available_not_used（带说明）。
    证据链指向触发它的 report 字段/args，可追溯。
    L5：额外声明运行前置 needs、是否有自动化保护 auto_covered、保护用例 protecting_cases，
    并输出 not_covered 清单。
    """
    ctx = {"report": report or {}, "args": args or {}, "registry": registry or {}}
    entries: list[dict[str, Any]] = []
    used = not_used = 0
    for cid, name, desc, detect in _capabilities():
        used_flag, evidence = detect(ctx)
        if used_flag:
            used += 1
            status = "used"
        else:
            not_used += 1
            status = "available_not_used"
            evidence = evidence or "本次未触发"
        meta = _CAPABILITY_META.get(cid, {})
        entries.append({
            "id": cid,
            "name": name,
            "description": desc,
            "status": status,   # used / available_not_used
            "evidence": evidence,
            # L5：验收矩阵字段
            "needs": list(meta.get("needs") or []),
            "auto_covered": bool(meta.get("auto_covered", True)),
            "verify_with": meta.get("verify_with", ""),
            "protecting_cases": _protecting_cases(ctx, cid),
        })
    not_covered = [
        {"id": e["id"], "name": e["name"],
         "reason": "无自动化保护路径，需人工验证（见 verify_with）"}
        for e in entries if not e["auto_covered"]
    ]
    return {
        "capabilities": entries,
        "used_count": used,
        "available_not_used_count": not_used,
        # L5：能力级未自动覆盖声明（与 B1 端点级 coverage_gap 互补）
        "not_covered": not_covered,
        "not_covered_count": len(not_covered),
        "auto_covered_count": sum(1 for e in entries if e["auto_covered"]),
        # 防"文档声称有、实际没用"：未触发能力点单独列出供人工/门控审查
        "unused_capabilities": [e["id"] for e in entries if e["status"] == "available_not_used"],
    }
