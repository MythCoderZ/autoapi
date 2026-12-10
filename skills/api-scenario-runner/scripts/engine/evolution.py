"""用例演进闭环（Agent Loop，N14）+ 四条件停轮（N21）。

从失败轨迹生成候选改进（候选 = 对失败 step 的修正建议），评分去重后
回写 evolution.yaml（待人工确认），后续按候选重跑。与既有"失败仅分类
不进化"形成互补。

停轮四条件（N21，防空转浪费 LLM 成本）——不是跑满 rounds，而是：
  1. 无候选可产：本轮没有 step 需要演进（全部通过或已隔离）
  2. 候选全被拒：本轮生成的候选全部被评分门控拒绝
  3. 达到轮次上限：已跑满 max_rounds
  4. 成本预算超：累计成本（评估成本）超 cost_budget

设计原则（与既有 failure_tracker / predict 一致）：
- 纯标准库，零第三方依赖，保持"源码级、零重型依赖"。
- 可插拔：默认关闭（enabled=False 空操作）；仅显式启用才回写。
- 候选先以 draft 状态写入 evolution.yaml，经人工确认后 published，
  检索默认只命中 published（与既有 N5 知识库两态一致）。
- --dry-run 逃生口：dry_run=True 只预览候选，不写 evolution.yaml。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from typing import Any

# 候选生成来源分类：对齐 step_executor._classify_failure 的底层 category，
# 与 failure_tracker._normalize_category 的归一化一致。
#   real_bug → product_defect（真缺陷，最高优先级）
#   test_fragile/param_invalid/auth_missing/dependency_* → script_bug
#   unknown → unknown（可演进但低优先级）
# 观察类不生成演进候选：environment（env_drift/environment_unavailable）需人工确认环境、
# flaky 由状态机隔离、known_issue 由知识库登记，均非"用例本身缺陷"。
_EVOLVABLE_CATEGORIES = {
    "real_bug", "test_fragile", "param_invalid", "auth_missing",
    "dependency_extract_failed", "dependency_unresolved", "unknown",
}
_OBSERVE_ONLY_CATEGORIES = {"env_drift", "environment_unavailable"}

_DEFAULT_MAX_ROUNDS = 3
_DEFAULT_COST_BUDGET = 100.0  # 评估成本上限（抽象单位；无 LLM 时按 0 计）
_DEFAULT_SCORE_THRESHOLD = 0.5  # 候选采纳评分门槛（0~1）


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _candidate_id(api_id: str, name: str, kind: str) -> str:
    """候选稳定 ID：来源接口 + step 名 + 类别 的短哈希，去重用。"""
    raw = f"{api_id}|{name}|{kind}"
    return "cand_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


class EvolutionEngine:
    """失败 → 候选生成 → 评分去重 → 回写 evolution.yaml 的持续闭环。

    enabled=False 时为空操作（默认不干预确定性主干）。
    dry_run=True 时只预览候选，不写文件。
    """

    def __init__(self, enabled: bool = False, state_path: str | None = None,
                 max_rounds: int = _DEFAULT_MAX_ROUNDS,
                 cost_budget: float = _DEFAULT_COST_BUDGET,
                 score_threshold: float = _DEFAULT_SCORE_THRESHOLD,
                 dry_run: bool = False):
        self.enabled = enabled
        self.state_path = state_path
        self.max_rounds = max(1, max_rounds)
        self.cost_budget = max(0.0, cost_budget)
        self.score_threshold = score_threshold
        self.dry_run = dry_run
        self._existing: dict[str, Any] = {}
        if state_path and os.path.exists(state_path):
            self._load()

    # ── 读写 ──────────────────────────────────────────────────────────────
    def _load(self) -> None:
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                self._existing = json.load(fh)
        except (OSError, ValueError):
            self._existing = {}

    def _save(self, data: dict[str, Any]) -> None:
        if self.dry_run or not self.state_path:
            return
        tmp_path = f"{self.state_path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_path, self.state_path)

    # ── 候选生成（确定性，无 LLM）───────────────────────────────────────
    @staticmethod
    def _generate_candidate(step: dict, category: str) -> dict[str, Any]:
        """为一个失败 step 生成候选修正建议（确定性模板）。

        不包含 LLM：候选是基于失败类别的规则化修正建议，供人工确认后
        回写场景；具体如何改由人工/后续重跑决定。
        """
        name = step.get("name", "")
        api_id = step.get("_api_id") or step.get("api_id") or ""
        # 归一化底层 category → 治理六分类（与 failure_tracker 对齐）
        norm = {
            "real_bug": "product_defect",
            "test_fragile": "script_bug",
            "param_invalid": "script_bug",
            "auth_missing": "script_bug",
            "dependency_extract_failed": "script_bug",
            "dependency_unresolved": "script_bug",
            "unknown": "unknown",
        }.get(category, "unknown")
        suggestion = {
            "product_defect": "疑似被测服务缺陷：复核契约/实现，必要时登记 known_issue，勿改断言掩盖",
            "script_bug": "疑似用例脆弱：核对参数/路径/依赖提取，修正后重跑",
            "unknown": "分类未知：补充运行时证据（日志/响应体）再归类",
        }.get(norm, "待复核")
        return {
            "id": _candidate_id(api_id, name, norm),
            "step": name,
            "api_id": api_id,
            "category": norm,
            "suggestion": suggestion,
            "status": "draft",  # 待人工确认（published 才被检索采用）
            "created_at": _now_iso(),
        }

    def _score_candidate(self, cand: dict[str, Any]) -> float:
        """候选评分（确定性）。product_defect 最高（优先级高），低分拒收。"""
        cat_bonus = {"product_defect": 1.0, "script_bug": 0.6, "unknown": 0.3}
        return cat_bonus.get(cand.get("category"), 0.3)

    # ── 主流程 ──────────────────────────────────────────────────────────
    def run(self, scenarios: list[dict],
            per_scenario_steps: dict[str, list[dict]] | None = None,
            initial_cost: float = 0.0) -> dict[str, Any]:
        """执行演进闭环。

        scenarios: 场景列表（用于汇总统计）。
        per_scenario_steps: {scenario_id: [step,...]} 可选，提供失败 step 明细；
            缺省时从场景 steps 推断。
        initial_cost: N22 已发生成本（LLM 两层账 estimated_cost），计入停轮条件4。
        返回演进报告（含停轮原因、候选列表）。
        """
        if not self.enabled:
            return {"enabled": False, "stopped_reason": "not_enabled",
                    "rounds": 0, "candidates": [], "accepted": [], "rejected": []}

        all_steps: list[dict] = []
        for sc in scenarios:
            steps = (per_scenario_steps or {}).get(sc.get("scenario_id"), sc.get("steps", []))
            all_steps.extend(steps)

        report: dict[str, Any] = {
            "enabled": True,
            "generated_at": _now_iso(),
            "max_rounds": self.max_rounds,
            "cost_budget": self.cost_budget,
            "dry_run": self.dry_run,
            "score_threshold": self.score_threshold,
            "initial_cost": round(max(0.0, float(initial_cost)), 2),
            "rounds": 0,
            "stopped_reason": "",
            "candidates": [],
            "accepted": [],
            "rejected": [],
        }

        # 候选池：本轮可产候选的失败 step（已隔离/观察类不产）
        candidates: list[dict[str, Any]] = []
        total_cost = max(0.0, float(initial_cost))
        rounds = 0
        handled_ids: set[str] = set()

        for round_idx in range(self.max_rounds):
            rounds = round_idx + 1
            # 停轮条件1：无候选可产 —— 收集失败且可演进的 step
            candidate_steps = [
                s for s in all_steps
                if s.get("status") in ("failed", "failed_inference_assertion")
                and (s.get("failure_classification") or {}).get("category")
                in _EVOLVABLE_CATEGORIES
                and not s.get("quarantined")
            ]
            if not candidate_steps:
                report["stopped_reason"] = "no_candidates"
                break

            # 生成本轮候选
            round_cands = []
            had_rejected_this_round = False
            for s in candidate_steps:
                cat = (s.get("failure_classification") or {}).get("category", "unknown")
                cand = self._generate_candidate(s, cat)
                if cand.get("id") in handled_ids:
                    continue  # 本轮已处理过，不重复生成
                # 评分门控：低于门槛拒收（停轮条件2 的候选）
                score = self._score_candidate(cand)
                if score < self.score_threshold:
                    report["rejected"].append({**cand, "score": score,
                                               "reason": "below_score_threshold"})
                    handled_ids.add(cand["id"])
                    had_rejected_this_round = True
                    continue
                cand["score"] = score
                round_cands.append(cand)
                handled_ids.add(cand["id"])

            # 去重（按候选 id）
            existing_ids = {c.get("id") for c in report["candidates"]}
            new_round = [c for c in round_cands if c.get("id") not in existing_ids]
            report["candidates"].extend(new_round)
            report["accepted"].extend(
                {"id": c["id"], "step": c["step"], "category": c["category"],
                 "suggestion": c["suggestion"], "status": "draft"}
                for c in new_round
            )

            # 成本：本轮评估成本（抽象单位，无 LLM 时按候选数计少量）
            round_cost = 0.1 * len(new_round)
            total_cost += round_cost

            if not round_cands and not had_rejected_this_round:
                # 本轮无候选生成、也无拒收：全部失败 step 已处理过（收敛）
                report["stopped_reason"] = "converged"
                break
            # 停轮条件2：候选全被拒（本轮有新候选但全部低于评分门槛）
            if not new_round and had_rejected_this_round:
                report["stopped_reason"] = "candidates_all_rejected"
                break
            # 停轮条件4：成本预算超
            if total_cost >= self.cost_budget:
                report["stopped_reason"] = "cost_budget_exceeded"
                break

        if not report["stopped_reason"]:
            # 停轮条件3：达到轮次上限
            report["stopped_reason"] = "max_rounds_reached"

        report["rounds"] = rounds
        report["total_cost"] = round(total_cost, 2)
        # 回写 evolution.yaml（待人工确认；dry_run 只预览）
        self._save(self._build_evolution_file(report))
        return report

    def _build_evolution_file(self, report: dict[str, Any]) -> dict[str, Any]:
        """构建 evolution.yaml 内容（draft 候选 + 既有 published 保留）。"""
        existing_published = [
            c for c in self._existing.get("candidates", [])
            if c.get("status") == "published"
        ]
        # 合并：既有 published 优先保留；新候选以 draft 追加
        new_drafts = []
        existing_ids = {c.get("id") for c in existing_published}
        for cand in report.get("candidates", []):
            if cand.get("id") not in existing_ids:
                new_drafts.append(cand)
        return {
            "generated_at": report.get("generated_at", _now_iso()),
            "stopped_reason": report.get("stopped_reason", ""),
            "rounds": report.get("rounds", 0),
            "candidates": existing_published + new_drafts,
        }
