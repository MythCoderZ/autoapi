"""预测分析：history → risk 风险分 + 置信度门（N18，补强 N17 跨运行观测）。

从跨运行失败轨迹（failure_state.json，N2 状态机持久化）或历史运行 jsonl
给每个接口打一个 [0,1] 回归风险分，并附置信度；风险分驱动回归优先级
（focused_interfaces = 高风险接口集），使变更回归优先纳入高风险接口。

设计原则（与既有 failure_tracker 一致）：
- 纯标准库，零第三方依赖，保持"源码级、零重型依赖"。
- 可插拔：state_path/history_path 均为 None 时为空操作（compute 返回空报告），
  默认不干预确定性主干；仅当显式提供路径时启用。
- 置信度门：样本量不足时风险分只作"指示性"，标 gated=true，
  不进入 focused_interfaces（避免小样本噪声驱动回归优先级）。

风险分模型（确定性，无 LLM）：
  base  = status 分（quarantined > flaky_watch > recovered > active）
  + 最近失败压力（consecutive_fail / flaky_watch 阈值，封顶）
  + 历史失败密度（history 中失败占比）
  + 最近失败类别加成（product_defect 最高）
  结果 clamp 到 [0,1]。

置信度：
  n = 总样本（consecutive_pass + consecutive_fail + 状态内 history + 运行级 history）
  confidence = min(1.0, n / saturate_samples)；当 n < min_samples 时再乘 n/min_samples 降档。
  当 confidence < confidence_threshold 时风险分 gated（不进入 focused_interfaces）。

运行级 history（--predict-history）支持三种行形态，任意一种都可被统计：
  1) 接口级行：{"api_id": "...", "passed"/"category"/"status": ...}
  2) 运行级行：{"interfaces": {"api_id": {...}}}
  3) 运行级行：{"results": [{"api_id": "...", ...}]}
"""
from __future__ import annotations

import json
import os
from typing import Any

# 状态基础分：隔离态风险最高
_STATUS_BASE = {
    "quarantined": 0.70,
    "flaky_watch": 0.55,
    "recovered": 0.25,
    "active": 0.15,
}
# 最近失败类别加成（只加不乘，避免类别权重压过状态）
_CATEGORY_BONUS = {
    "product_defect": 0.20,
    "environment": 0.12,
    "script_bug": 0.08,
    "unknown": 0.05,
}
# 失败压力权重（consecutive_fail 相对于 flaky_watch 阈值的贡献上限）
_FAIL_PRESSURE_WEIGHT = 0.25
# 历史失败密度贡献上限
_HISTORY_DENSITY_WEIGHT = 0.15

_DEFAULT_MIN_SAMPLES = 3
# 样本饱和点：达到该样本量置信度才封顶 1.0（与文章 3/10 口径对齐）
_DEFAULT_SATURATE_SAMPLES = 10
_DEFAULT_CONFIDENCE_THRESHOLD = 0.6
_DEFAULT_HIGH_RISK = 0.6


def _now_iso() -> str:
    import datetime as dt
    return dt.datetime.now(dt.timezone.utc).isoformat()


class Predictor:
    """从跨运行轨迹计算接口回归风险分与置信度。"""

    def __init__(self, state_path: str | None = None,
                 history_path: str | None = None,
                 min_samples: int = _DEFAULT_MIN_SAMPLES,
                 saturate_samples: int = _DEFAULT_SATURATE_SAMPLES,
                 confidence_threshold: float = _DEFAULT_CONFIDENCE_THRESHOLD,
                 high_risk_threshold: float = _DEFAULT_HIGH_RISK,
                 flaky_watch_threshold: int = 3):
        self.state_path = state_path
        self.history_path = history_path
        self.min_samples = max(1, min_samples)
        self.saturate_samples = max(self.min_samples, saturate_samples)
        self.confidence_threshold = confidence_threshold
        self.high_risk_threshold = high_risk_threshold
        self.flaky_watch_threshold = max(1, flaky_watch_threshold)
        self._state: dict[str, Any] = {}
        self._history: list[dict[str, Any]] = []
        if state_path and os.path.exists(state_path):
            self._load_state()
        if history_path and os.path.exists(history_path):
            self._load_history()

    # ── 加载 ──────────────────────────────────────────────────────────────
    def _load_state(self) -> None:
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self._state = data.get("failure_state", {})
        except (OSError, ValueError):
            self._state = {}

    def _load_history(self) -> None:
        """加载历史运行 jsonl（每行一个运行记录，含接口级统计）。"""
        try:
            with open(self.history_path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        self._history.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            self._history = []

    # ── 评分 ──────────────────────────────────────────────────────────────
    @staticmethod
    def _clamp01(x: float) -> float:
        return max(0.0, min(1.0, x))

    @staticmethod
    def _row_failed(row: Any) -> bool:
        """判断一条历史记录是否代表失败（兼容 category/passed/status 三种写法）。"""
        if not isinstance(row, dict):
            return False
        if row.get("category"):
            return True
        if row.get("passed") is False:
            return True
        return row.get("status") in (
            "failed", "failed_inference_assertion", "error", "defect_found")

    def _history_stats(self, api_id: str) -> tuple[int, int]:
        """从运行级 history 统计该接口的 (样本数, 失败数)。

        支持三种行形态：接口级行 / interfaces 字典 / results 列表。
        """
        total = 0
        fail = 0
        for row in self._history:
            if not isinstance(row, dict):
                continue
            if row.get("api_id"):
                if row["api_id"] != api_id:
                    continue
                total += 1
                fail += 1 if self._row_failed(row) else 0
                continue
            interfaces = row.get("interfaces")
            if isinstance(interfaces, dict) and api_id in interfaces:
                total += 1
                fail += 1 if self._row_failed(interfaces.get(api_id)) else 0
                continue
            results = row.get("results")
            if isinstance(results, list):
                for r in results:
                    if isinstance(r, dict) and r.get("api_id") == api_id:
                        total += 1
                        fail += 1 if self._row_failed(r) else 0
        return total, fail

    def _history_api_ids(self) -> set[str]:
        """运行级 history 中出现过的所有接口 id。"""
        ids: set[str] = set()
        for row in self._history:
            if not isinstance(row, dict):
                continue
            if row.get("api_id"):
                ids.add(row["api_id"])
            interfaces = row.get("interfaces")
            if isinstance(interfaces, dict):
                ids.update(interfaces.keys())
            results = row.get("results")
            if isinstance(results, list):
                ids.update(r.get("api_id") for r in results
                           if isinstance(r, dict) and r.get("api_id"))
        return ids

    def _sample_count(self, api_id: str) -> int:
        rec = self._state.get(api_id) or {}
        passed = int(rec.get("consecutive_pass", 0) or 0)
        fail = int(rec.get("consecutive_fail", 0) or 0)
        state_hist = len(rec.get("history") or [])
        run_total, _ = self._history_stats(api_id)
        return passed + fail + state_hist + run_total

    def risk_score(self, api_id: str) -> tuple[float, float]:
        """返回 (风险分, 置信度)。无任何轨迹/历史数据时 (0.0, 0.0)。"""
        rec = self._state.get(api_id) or {}
        state_history = rec.get("history") or []
        run_total, run_fail = self._history_stats(api_id)
        if not rec and run_total == 0:
            # 无轨迹数据：默认低风险，置信度 0（无证据）
            return 0.0, 0.0

        status = rec.get("status", "active")
        base = _STATUS_BASE.get(status, 0.15)

        fail = int(rec.get("consecutive_fail", 0) or 0)
        passed = int(rec.get("consecutive_pass", 0) or 0)

        # 最近失败压力：连续失败数相对 flaky_watch 阈值，封顶 1.0
        pressure = min(1.0, fail / self.flaky_watch_threshold) * _FAIL_PRESSURE_WEIGHT

        # 历史失败密度：状态内失败轨迹 + 运行级 history 合并计算
        hist_total = len(state_history) + run_total
        hist_fail = sum(1 for h in state_history if h.get("category")) + run_fail
        density = (hist_fail / hist_total) * _HISTORY_DENSITY_WEIGHT if hist_total else 0.0

        # 最近失败类别加成
        last_cat = rec.get("last_category", "")
        bonus = _CATEGORY_BONUS.get(last_cat, 0.0)

        score = self._clamp01(base + pressure + density + bonus)

        # 置信度：样本量先按饱和点归一，样本不足 min_samples 时再降一档
        n = passed + fail + hist_total
        confidence = min(1.0, n / self.saturate_samples) if n >= 1 else 0.0
        if n < self.min_samples:
            confidence *= n / self.min_samples
        return score, self._clamp01(confidence)

    def compute(self) -> dict[str, Any]:
        """计算风险报告。空操作时返回空报告（不干预主干）。"""
        if not self.state_path and not self.history_path:
            return {
                "enabled": False,
                "generated_at": _now_iso(),
                "scored_apis": [],
                "focused_interfaces": [],
                "gated_apis": [],
            }

        scored: list[dict[str, Any]] = []
        focused: list[str] = []
        gated: list[str] = []
        # 状态机轨迹 + 运行级 history 都可能包含接口，合并后统一评分
        api_ids = set(self._state) | self._history_api_ids()
        for api_id in sorted(api_ids):
            rec = self._state.get(api_id) or {}
            score, confidence = self.risk_score(api_id)
            if confidence <= 0.0:
                continue  # 无证据，不评分
            entry = {
                "api_id": api_id,
                "risk_score": round(score, 3),
                "confidence": round(confidence, 3),
                "status": rec.get("status", "active"),
                "consecutive_fail": int(rec.get("consecutive_fail", 0) or 0),
                "consecutive_pass": int(rec.get("consecutive_pass", 0) or 0),
                "last_category": rec.get("last_category", ""),
                "sample": self._sample_count(api_id),
            }
            # 置信度门：不足置信阈值时只作指示性，不进入 focused_interfaces
            if confidence >= self.confidence_threshold:
                if score >= self.high_risk_threshold:
                    focused.append(api_id)
            else:
                gated.append(api_id)
            scored.append(entry)

        scored.sort(key=lambda e: (-e["risk_score"], -e["confidence"]))
        return {
            "enabled": True,
            "generated_at": _now_iso(),
            "min_samples": self.min_samples,
            "saturate_samples": self.saturate_samples,
            "confidence_threshold": self.confidence_threshold,
            "high_risk_threshold": self.high_risk_threshold,
            "scored_apis": scored,
            # 高风险 + 高置信接口，优先纳入变更回归
            "focused_interfaces": sorted(focused),
            # 风险分高但样本不足（置信度门未过），仅指示不驱动
            "gated_apis": sorted(gated),
        }

    def focused_interfaces(self, threshold: float | None = None) -> list[str]:
        """高风险接口集（置信度门已过）。供回归优先级排序。"""
        if threshold is None:
            threshold = self.high_risk_threshold
        report = self.compute()
        return list(report.get("focused_interfaces", []))
