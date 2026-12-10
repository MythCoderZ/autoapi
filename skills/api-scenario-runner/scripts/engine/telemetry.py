"""LLM 成本两层账（N22）。

llm_usage 聚合（本轮花了多少）+ llm_detail 明细（每个调用花在哪/时延），
两账分离互不污染，进成本门禁（N21 停轮条件4 的 cost_budget 消费此账）。

设计原则：
- 纯标准库，零第三方依赖，保持"源码级、零重型依赖"。
- 该 runner 为确定性流水线，默认无 LLM 调用；telemetry 以"记账器"形式
  存在，任何 LLM/外部调用方把调用记入明细，聚合由脚本客观计算，不手填。
- 成本单位抽象：token 数（input/output）+ 估算成本（可配置单价），
  单价缺省 0（无 LLM 环境），避免虚增成本门禁。
- 两账分离：usage 只放聚合字段，detail 只放每次调用，互不污染。
"""
from __future__ import annotations

import datetime as dt
from typing import Any

# 抽象单价（无真实 LLM 时按 0 计，不虚增成本门禁）
_DEFAULT_PRICE_PER_1K_INPUT = 0.0
_DEFAULT_PRICE_PER_1K_OUTPUT = 0.0


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


class LLMCostLedger:
    """两层成本账：usage（聚合）+ detail（明细）。"""

    def __init__(self, price_per_1k_input: float = _DEFAULT_PRICE_PER_1K_INPUT,
                 price_per_1k_output: float = _DEFAULT_PRICE_PER_1K_OUTPUT):
        self.price_per_1k_input = price_per_1k_input
        self.price_per_1k_output = price_per_1k_output
        self._details: list[dict[str, Any]] = []

    def record(self, call_id: str, purpose: str, input_tokens: int,
               output_tokens: int, latency_ms: float,
               model: str = "", provider: str = "") -> dict[str, Any]:
        """记录一次 LLM 调用到明细（不直接改聚合，聚合由 snapshot 客观算）。"""
        cost = (input_tokens / 1000.0 * self.price_per_1k_input
                + output_tokens / 1000.0 * self.price_per_1k_output)
        entry = {
            "call_id": call_id,
            "purpose": purpose,
            "model": model,
            "provider": provider,
            "input_tokens": int(input_tokens),
            "output_tokens": int(output_tokens),
            "latency_ms": round(latency_ms, 1),
            "estimated_cost": round(cost, 6),
            "recorded_at": _now_iso(),
        }
        self._details.append(entry)
        return entry

    def snapshot(self) -> dict[str, Any]:
        """聚合快照（由明细客观计算，不手填）→ llm_usage。"""
        calls = len(self._details)
        total_in = sum(d["input_tokens"] for d in self._details)
        total_out = sum(d["output_tokens"] for d in self._details)
        total_cost = sum(d["estimated_cost"] for d in self._details)
        total_latency = sum(d["latency_ms"] for d in self._details)
        # 按 purpose 分组（哪个环节花了多少）
        by_purpose: dict[str, dict[str, Any]] = {}
        for d in self._details:
            p = d["purpose"]
            bucket = by_purpose.setdefault(
                p, {"calls": 0, "input_tokens": 0, "output_tokens": 0,
                    "estimated_cost": 0.0})
            bucket["calls"] += 1
            bucket["input_tokens"] += d["input_tokens"]
            bucket["output_tokens"] += d["output_tokens"]
            bucket["estimated_cost"] += d["estimated_cost"]
        return {
            "enabled": True,
            "calls": calls,
            "input_tokens": total_in,
            "output_tokens": total_out,
            "estimated_cost": round(total_cost, 6),
            "total_latency_ms": round(total_latency, 1),
            "price_per_1k_input": self.price_per_1k_input,
            "price_per_1k_output": self.price_per_1k_output,
            "by_purpose": by_purpose,
        }

    def details(self) -> list[dict[str, Any]]:
        """明细快照（llm_detail），与 usage 分离互不污染。"""
        return list(self._details)


def build_cost_report(ledger: LLMCostLedger | None) -> dict[str, Any]:
    """构建两层账报告；无 ledger 时返回关闭状态（不干预主干）。"""
    if ledger is None:
        return {"enabled": False, "llm_usage": {}, "llm_detail": []}
    return {
        "enabled": True,
        "llm_usage": ledger.snapshot(),
        "llm_detail": ledger.details(),
    }
