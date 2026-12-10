"""失败治理：簇状态机（N2）。

按接口（METHOD /path）维护跨运行失败轨迹，驱动
active -> flaky_watch -> quarantined -> recovered 状态迁移，
用于将 flaky/环境类反复失败隔离出主回归与覆盖率基准。

设计原则：
- 纯标准库，无第三方依赖，保持"源码级、零重型依赖"。
- 可插拔：state_path 为 None 时该 tracker 为空操作（is_quarantined 恒 False，
  update 不落盘），默认不干预确定性主干；仅当显式提供 --state-path 时启用。
- 持久化为 JSON 文件，原子写（先写 .tmp 再 os.replace），避免并发读脏数据。

失败分类语义（与 step_executor._classify_failure 对齐）：
- product_defect：真实被测服务缺陷（category == real_bug）
- environment：环境异常（environment_unavailable / env_drift）
- script_bug：测试脚本/用例脆弱（test_fragile / param_invalid / auth_missing / dependency_extract_failed）
- flaky：连续失败但非 product_defect（由状态机回填）
- known_issue：已知问题（预留，本次仅字段）
- unknown：未知 / 依赖跳过（unknown / dependency_skipped / dependency_unresolved）
"""
from __future__ import annotations

import datetime as dt
import fnmatch
import hashlib
import json
import os
import threading
from typing import Any

# 计入"产品缺陷"的底层 category（与 engine_runner.DEFECT_CATEGORIES 对齐）
_DEFECT_CATEGORIES = {"real_bug"}
# 计入"环境异常"的底层 category
_ENVIRONMENT_CATEGORIES = {"environment_unavailable", "env_drift"}
# 计入"脚本脆弱"的底层 category
_SCRIPT_CATEGORIES = {
    "test_fragile", "param_invalid", "auth_missing",
    "dependency_extract_failed", "dependency_unresolved",
}
# 其余（unknown / dependency_skipped / None）视为 unknown

# 状态机默认阈值：连续失败 N 次 -> flaky_watch；flaky_watch 下再失败 N 次 -> quarantined；
# 连续通过 N 次 -> recovered / 回落 active
_DEFAULT_THRESHOLDS = {"flaky_watch": 3, "quarantined": 2, "recovered": 2}

_VALID_STATUS = ("active", "flaky_watch", "quarantined", "recovered")


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _normalize_category(category: str | None) -> str:
    """将底层 failure_classification.category 归一化为治理六分类之一。"""
    if category == "known_issue":
        return "known_issue"
    if category == "flaky":
        return "flaky"
    if category in _DEFECT_CATEGORIES:
        return "product_defect"
    if category in _ENVIRONMENT_CATEGORIES:
        return "environment"
    if category in _SCRIPT_CATEGORIES:
        return "script_bug"
    return "unknown"


class FailureTracker:
    """跨运行失败轨迹状态机（按接口簇）。"""

    def __init__(self, state_path: str | None = None, thresholds: dict[str, int] | None = None):
        self.state_path = state_path
        self.thresholds = {**_DEFAULT_THRESHOLDS, **(thresholds or {})}
        self._lock = threading.Lock()
        self._state: dict[str, dict[str, Any]] = {}
        self._known_issues: dict[str, Any] = {}
        if state_path and os.path.exists(state_path):
            self._load()

    # ── 读写 ──────────────────────────────────────────────────────────────
    def _load(self) -> None:
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self._state = data.get("failure_state", {})
            self._known_issues = data.get("known_issues", {})
        except (OSError, ValueError):
            # 损坏或缺失：从空状态开始，不阻塞执行
            self._state = {}
            self._known_issues = {}

    def save(self) -> None:
        if not self.state_path:
            return
        with self._lock:
            tmp_path = f"{self.state_path}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {"failure_state": self._state, "thresholds": self.thresholds,
                     "known_issues": self._known_issues},
                    fh, ensure_ascii=False, indent=2,
                )
            os.replace(tmp_path, self.state_path)

    # ── 状态查询 ──────────────────────────────────────────────────────────
    def is_quarantined(self, api_id: str) -> bool:
        """该接口簇是否处于隔离态（退出主回归与覆盖率基准）。"""
        if not self.state_path:
            return False
        rec = self._state.get(api_id)
        return bool(rec) and rec.get("status") == "quarantined"

    def is_quarantined_candidates(self, api_ids: list[str]) -> list[str]:
        """返回给定接口集合中被隔离的子集。"""
        return [a for a in api_ids if self.is_quarantined(a)]

    def get_trend(self) -> list[dict[str, Any]]:
        """返回所有隔离簇的摘要（供报告 failure_trend 字段）。"""
        if not self.state_path:
            return []
        return [
            {"api_id": api_id, "status": rec.get("status"),
             "consecutive_fail": rec.get("consecutive_fail", 0),
             "consecutive_pass": rec.get("consecutive_pass", 0),
             "last_category": rec.get("last_category", ""),
             "last_update": rec.get("last_update", "")}
            for api_id, rec in self._state.items()
            if rec.get("status") in ("flaky_watch", "quarantined")
        ]

    # ── 已知问题知识库（N5/N12）：draft → 人工确认 → published ────────────
    def add_known_issue(self, api_id: str, category: str = "", description: str = "",
                        status: str = "draft", issue_id: str | None = None) -> dict[str, Any]:
        """登记已知问题；默认 draft（不参与失败匹配），确认后 publish。"""
        if status not in ("draft", "published"):
            raise ValueError("known issue status 必须是 draft 或 published")
        if not issue_id:
            digest = hashlib.sha1(
                f"{api_id}|{category}|{description}".encode("utf-8")
            ).hexdigest()[:8]
            issue_id = f"KI-{digest}"
        record = {
            "id": issue_id,
            "api_id": api_id,
            "category": _normalize_category(category or None),
            "description": description,
            "status": status,
            "created_at": _now(),
            "published_at": _now() if status == "published" else "",
        }
        with self._lock:
            self._known_issues[issue_id] = record
        return record

    def publish_known_issue(self, issue_id: str) -> bool:
        """人工确认：draft → published（之后失败归类为 known_issue，不计缺陷）。"""
        with self._lock:
            rec = self._known_issues.get(issue_id)
            if not rec:
                return False
            rec["status"] = "published"
            rec["published_at"] = _now()
        return True

    def list_known_issues(self, include_draft: bool = False) -> list[dict[str, Any]]:
        """检索已知问题；默认只返回 published（draft 不外泄）。"""
        with self._lock:
            items = [dict(v) for v in self._known_issues.values()]
        if not include_draft:
            items = [i for i in items if i.get("status") == "published"]
        return sorted(items, key=lambda i: i.get("created_at", ""))

    def _match_known_issue_locked(self, api_id: str,
                                  category: str | None = None) -> dict[str, Any] | None:
        if not api_id:
            return None
        norm = _normalize_category(category) if category else None
        for rec in self._known_issues.values():
            if rec.get("status") != "published":
                continue
            if norm and rec.get("category") and rec["category"] != norm:
                continue
            for field in ("api_id", "pattern"):
                target = rec.get(field) or ""
                if target and (target == api_id or fnmatch.fnmatchcase(api_id, target)):
                    return dict(rec)
        return None

    def match_known_issue(self, api_id: str,
                          category: str | None = None) -> dict[str, Any] | None:
        """匹配已发布已知问题（支持通配符 pattern，如 'GET /api/orders/*'）。"""
        with self._lock:
            return self._match_known_issue_locked(api_id, category)

    def is_known_issue(self, api_id: str, category: str | None = None) -> bool:
        return self.match_known_issue(api_id, category) is not None

    # ── 状态迁移 ──────────────────────────────────────────────────────────
    def update(self, api_id: str, category: str | None) -> dict[str, Any]:
        """更新单个接口簇的失败轨迹并触发状态迁移。

        category 传治理六分类名（product_defect/environment/script_bug/unknown），
        或底层 category；传 "pass" 表示该步通过。
        返回迁移后的簇记录。
        """
        if not self.state_path:
            # 未启用：仅返回空记录，不落盘
            return {}
        with self._lock:
            rec = self._state.setdefault(api_id, {
                "status": "active", "consecutive_fail": 0, "consecutive_pass": 0,
                "last_category": "", "last_update": _now(), "history": [],
            })
            rec["last_update"] = _now()
            if category == "pass":
                # 通过步只推进恢复轨迹，不写 history：history 语义为"失败轨迹"，
                # 记录通过的 pass 会产生大量 category 为空的无信息条目，
                # 既膨胀状态文件又稀释失败信号密度。恢复判定仍由
                # consecutive_pass 驱动（见 _maybe_recover）。
                rec["consecutive_pass"] += 1
                rec["consecutive_fail"] = 0
                self._maybe_recover(rec)
                return rec
            matched = self._match_known_issue_locked(api_id)
            norm = "known_issue" if matched else _normalize_category(category)
            rec["last_known_issue"] = matched.get("id", "") if matched else ""
            rec["consecutive_fail"] += 1
            rec["consecutive_pass"] = 0
            rec["last_category"] = norm
            self._maybe_quarantine(rec)
            if len(rec.get("history", [])) < 50:
                rec.setdefault("history", []).append(
                    {"ts": rec["last_update"], "category": rec["last_category"]})
            return rec

    def _maybe_quarantine(self, rec: dict[str, Any]) -> None:
        fails = rec["consecutive_fail"]
        status = rec["status"]
        if status == "quarantined":
            return  # 已隔离，保持
        if fails >= self.thresholds["flaky_watch"]:
            if status in ("active", "recovered"):
                rec["status"] = "flaky_watch"
            # 已在 flaky_watch：继续累计失败
        if status == "flaky_watch" and fails >= (
                self.thresholds["flaky_watch"] + self.thresholds["quarantined"]):
            rec["status"] = "quarantined"

    def _maybe_recover(self, rec: dict[str, Any]) -> None:
        passes = rec["consecutive_pass"]
        if passes >= self.thresholds["recovered"]:
            if rec["status"] == "quarantined":
                rec["status"] = "recovered"
            elif rec["status"] in ("flaky_watch", "recovered"):
                rec["status"] = "active"
