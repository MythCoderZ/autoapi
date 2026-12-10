"""动态 Oracle Learner — 借鉴 AGORA+, 从历史执行数据自动学习断言规则。

AGORA+ 核心思想: 不要求用户手写 oracle, 而是让系统从多次执行的真实响应中
学习 "正常" 长什么样, 然后自动生成 status_code / jsonpath / header 断言。

本模块提供:
  1. ingest_report() — 从 execution_report.json 增量学习
  2. learn_from_exchange() — 单条 (request, response) 快速学习
  3. suggest_status_assertion() — 基于历史推断合理的状态码范围
  4. suggest_jsonpath_assertions() — 学习高置信 JSONPath 断言
  5. suggest_header_assertions() — 学习关键 header 存在性
  6. OracleKnowledge — 持久化存储, 支持 JSON load/save
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import requests

log = logging.getLogger("engine.oracle")


def _method_key(method: str, path: str) -> str:
    return f"{method.upper()} {path}"


def _canonicalize_path(path: str) -> str:
    return re.sub(r'\d+', '{id}', path)


class StatusLearner:
    """学习 (method, path_template) → 合理状态码分布。"""

    def __init__(self) -> None:
        self._codes: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))

    def observe(self, method: str, path: str, status: int) -> None:
        key = _method_key(method, _canonicalize_path(path))
        self._codes[key][status] += 1

    def suggest(self, method: str, path: str, *, min_samples: int = 3) -> dict[str, Any] | None:
        key = _method_key(method, _canonicalize_path(path))
        dist = self._codes.get(key)
        if not dist or sum(dist.values()) < min_samples:
            return None
        total = sum(dist.values())
        ok_codes = sorted([c for c in dist if 200 <= c < 400])
        ok_ratio = sum(dist[c] for c in ok_codes) / total
        if ok_ratio >= 0.95 and ok_codes:
            if len(ok_codes) == 1:
                return {"type": "status_code", "expected": ok_codes[0],
                        "confidence": round(ok_ratio, 3), "samples": total}
            return {"type": "status_code_in", "expected": ok_codes,
                    "confidence": round(ok_ratio, 3), "samples": total}
        return None

    def to_dict(self) -> dict:
        return {k: dict(v) for k, v in self._codes.items()}

    def load_dict(self, data: dict) -> None:
        for k, v in data.items():
            self._codes[k] = defaultdict(int, {int(c): n for c, n in v.items()})


class JsonPathLearner:
    """学习 (method, path_template) → 常见 JSON 字段存在性。"""

    _IGNORED_KEYS = {"timestamp", "time", "date", "createdAt", "updatedAt",
                     "id", "uuid", "requestId", "traceId"}

    def __init__(self) -> None:
        self._paths: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self._total: dict[str, int] = defaultdict(int)

    def observe(self, method: str, path: str, body: Any) -> None:
        key = _method_key(method, _canonicalize_path(path))
        self._total[key] += 1
        for jp in self._collect_jsonpaths(body, prefix="$"):
            self._paths[key][jp] += 1

    def _collect_jsonpaths(self, node: Any, prefix: str, depth: int = 0) -> list[str]:
        if depth > 4 or node is None:
            return []
        out: list[str] = []
        if isinstance(node, dict):
            for k, v in node.items():
                if k in self._IGNORED_KEYS or k.startswith("_"):
                    continue
                child = f"{prefix}.{k}"
                out.append(child)
                out.extend(self._collect_jsonpaths(v, child, depth + 1))
        elif isinstance(node, list):
            if node:
                sample = node[0]
                out.extend(self._collect_jsonpaths(sample, f"{prefix}[0]", depth + 1))
        return out

    def suggest(self, method: str, path: str, *, min_confidence: float = 0.9,
                min_samples: int = 3) -> list[dict]:
        key = _method_key(method, _canonicalize_path(path))
        total = self._total.get(key, 0)
        if total < min_samples:
            return []
        suggestions: list[dict] = []
        for jp, cnt in self._paths.get(key, {}).items():
            conf = cnt / total
            if conf >= min_confidence:
                suggestions.append({
                    "type": "jsonpath_exists",
                    "path": jp,
                    "confidence": round(conf, 3),
                    "samples": total,
                })
        suggestions.sort(key=lambda s: s["confidence"], reverse=True)
        return suggestions[:5]

    def to_dict(self) -> dict:
        return {"paths": {k: dict(v) for k, v in self._paths.items()},
                "total": dict(self._total)}

    def load_dict(self, data: dict) -> None:
        for k, v in data.get("paths", {}).items():
            self._paths[k] = defaultdict(int, {jk: int(jn) for jk, jn in v.items()})
        for k, v in data.get("total", {}).items():
            self._total[k] = int(v)


class HeaderLearner:
    """学习 (method, path_template) → 常见响应 header。"""

    _KEY_HEADERS = {"content-type", "x-request-id", "cache-control",
                    "x-content-type-options", "x-frame-options"}

    def __init__(self) -> None:
        self._headers: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self._total: dict[str, int] = defaultdict(int)

    def observe(self, method: str, path: str, headers: dict[str, str]) -> None:
        key = _method_key(method, _canonicalize_path(path))
        self._total[key] += 1
        for h in headers:
            hl = h.lower()
            if hl in self._KEY_HEADERS:
                self._headers[key][hl] += 1

    def suggest(self, method: str, path: str, *, min_confidence: float = 0.9,
                min_samples: int = 3) -> list[dict]:
        key = _method_key(method, _canonicalize_path(path))
        total = self._total.get(key, 0)
        if total < min_samples:
            return []
        suggestions: list[dict] = []
        for h, cnt in self._headers.get(key, {}).items():
            conf = cnt / total
            if conf >= min_confidence:
                suggestions.append({
                    "type": "header_exists",
                    "header": h,
                    "confidence": round(conf, 3),
                })
        return suggestions[:3]

    def to_dict(self) -> dict:
        return {"headers": {k: dict(v) for k, v in self._headers.items()},
                "total": dict(self._total)}

    def load_dict(self, data: dict) -> None:
        for k, v in data.get("headers", {}).items():
            self._headers[k] = defaultdict(int, {hk: int(hn) for hk, hn in v.items()})
        for k, v in data.get("total", {}).items():
            self._total[k] = int(v)


class OracleKnowledge:
    """聚合三层 Learner, 提供持久化 + 对外 API。"""

    def __init__(self, storage_path: str | Path | None = None) -> None:
        self.status = StatusLearner()
        self.jsonpath = JsonPathLearner()
        self.header = HeaderLearner()
        self._lock = threading.RLock()
        self._stats = {"learned": 0, "suggestions_made": 0}
        self.storage_path = Path(storage_path) if storage_path else None
        if self.storage_path and self.storage_path.exists():
            self.load(self.storage_path)

    # ── Ingest ────────────────────────────────────────────────────────

    def learn_from_exchange(self, method: str, path: str, status: int,
                            response_body: Any = None,
                            response_headers: dict[str, str] | None = None) -> None:
        with self._lock:
            self.status.observe(method, path, status)
            if response_body is not None:
                self.jsonpath.observe(method, path, response_body)
            if response_headers:
                self.header.observe(method, path, response_headers)
            self._stats["learned"] += 1

    def learn_from_response(self, step_report: dict) -> None:
        http = step_report.get("http_response") or {}
        if not http:
            return
        path = step_report.get("path", "/")
        method = step_report.get("method", "GET")
        status = http.get("status_code", 0)
        self.learn_from_exchange(method, path, status)

    def ingest_report(self, report: dict) -> int:
        count = 0
        for step in report.get("steps", []):
            if "http_response" not in step:
                continue
            self.learn_from_response(step)
            count += 1
        return count

    def ingest_report_file(self, report_path: str | Path) -> int:
        with open(report_path, encoding="utf-8") as f:
            report = json.load(f)
        n = self.ingest_report(report)
        log.info("Oracle ingest %d steps from %s", n, report_path)
        return n

    def ingest_directory(self, dir_path: str | Path) -> int:
        total = 0
        p = Path(dir_path)
        for rf in sorted(p.rglob("*_report.json")):
            try:
                total += self.ingest_report_file(rf)
            except Exception as exc:
                log.warning("skip %s: %s", rf.name, exc)
        log.info("Oracle total learned %d steps from %d files", total,
                 len(list(p.rglob("*_report.json"))))
        return total

    # ── Suggest ───────────────────────────────────────────────────────

    def suggest_status_assertion(self, method: str, path: str,
                                 **kwargs: Any) -> dict | None:
        with self._lock:
            result = self.status.suggest(method, path, **kwargs)
            if result:
                self._stats["suggestions_made"] += 1
            return result

    def suggest_jsonpath_assertions(self, method: str, path: str,
                                     **kwargs: Any) -> list[dict]:
        with self._lock:
            return self.jsonpath.suggest(method, path, **kwargs)

    def suggest_header_assertions(self, method: str, path: str,
                                  **kwargs: Any) -> list[dict]:
        with self._lock:
            return self.header.suggest(method, path, **kwargs)

    def suggest_full_assertions(self, method: str, path: str,
                                **kwargs: Any) -> dict:
        return {
            "status": self.suggest_status_assertion(method, path, **kwargs),
            "jsonpath": self.suggest_jsonpath_assertions(method, path, **kwargs),
            "header": self.suggest_header_assertions(method, path, **kwargs),
            "generated_at": time.time(),
        }

    # ── Persistence ────────────────────────────────────────────────────

    def save(self, path: str | Path | None = None) -> None:
        target = Path(path) if path else self.storage_path
        if not target:
            return
        data = {
            "version": 1,
            "saved_at": time.time(),
            "status": self.status.to_dict(),
            "jsonpath": self.jsonpath.to_dict(),
            "header": self.header.to_dict(),
            "stats": self._stats,
        }
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        log.info("Oracle knowledge saved → %s (%d learned)", target, self._stats["learned"])

    def load(self, path: str | Path) -> None:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        self.status.load_dict(data.get("status", {}))
        self.jsonpath.load_dict(data.get("jsonpath", {}))
        self.header.load_dict(data.get("header", {}))
        self._stats = data.get("stats", {"learned": 0, "suggestions_made": 0})
        log.info("Oracle knowledge loaded ← %s (%d learned)", path, self._stats.get("learned", 0))

    def stats(self) -> dict[str, Any]:
        return {**self._stats, "storage": str(self.storage_path) if self.storage_path else None}
