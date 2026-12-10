"""路径相关 breaking change 规则（纯标准库，零依赖）。

从 detect_breaking_changes.py 拆分而来。只依赖本包 constants，无其他规则模块依赖。
"""

from __future__ import annotations

import re

from .constants import RULE_CATEGORY_PATH, SEVERITY_BREAKING

_PATH_PARAM_RE = re.compile(r"\{([^}:]+)(?::[^}]*)?\}")


def _path_params(path: str) -> list[str]:
    return _PATH_PARAM_RE.findall(path or "")


def _path_segments(path: str) -> list[str]:
    return [s for s in (path or "").split("/") if s]


def _is_constant_segment(seg: str) -> bool:
    return not _PATH_PARAM_RE.fullmatch("{" + seg + "}") and "{" not in seg


def _diff_loose(a: str, b: str) -> str:
    return f"{a or '(empty)'} -> {b or '(empty)'}"


def _rule_path_param_renamed(api_id: str, old_path: str, new_path: str) -> dict | None:
    old_params = _path_params(old_path)
    new_params = _path_params(new_path)
    if old_params == new_params:
        return None
    if len(old_params) != len(new_params):
        return None
    renamed = [(o, n) for o, n in zip(old_params, new_params) if o != n]
    if not renamed:
        return None
    return {
        "rule_id": "path_param_renamed",
        "type": "path_param_renamed",
        "api": api_id,
        "severity": SEVERITY_BREAKING,
        "category": RULE_CATEGORY_PATH,
        "old_value": old_path,
        "new_value": new_path,
        "impact": f"路径参数重命名 {renamed}，调用方 path 占位符不再匹配",
        "evidence": f"path params: {old_params} -> {new_params}",
    }


def _rule_path_segment_constant_changed(api_id: str, old_path: str, new_path: str) -> dict | None:
    old_segs = _path_segments(old_path)
    new_segs = _path_segments(new_path)
    diffs = []
    for i, (os_, ns_) in enumerate(zip(old_segs, new_segs)):
        if os_ != ns_ and _is_constant_segment(os_) and _is_constant_segment(ns_):
            diffs.append((os_, ns_))
    if not diffs:
        return None
    return {
        "rule_id": "path_constant_changed",
        "type": "path_constant_changed",
        "api": api_id,
        "severity": SEVERITY_BREAKING,
        "category": RULE_CATEGORY_PATH,
        "old_value": old_path,
        "new_value": new_path,
        "impact": f"路径常量段变更 {diffs}，调用方路由将 404",
        "evidence": f"constant segments differ: {diffs}",
    }


def _rule_path_params_count_changed(api_id: str, old_path: str, new_path: str) -> dict | None:
    old_n = len(_path_params(old_path))
    new_n = len(_path_params(new_path))
    if old_n == new_n:
        return None
    return {
        "rule_id": "path_params_count_changed",
        "type": "path_params_count_changed",
        "api": api_id,
        "severity": SEVERITY_BREAKING,
        "category": RULE_CATEGORY_PATH,
        "old_value": old_path,
        "new_value": new_path,
        "impact": f"路径参数数量变化 {old_n} -> {new_n}，调用方 URL 构造错误",
        "evidence": f"param count: {old_n} -> {new_n}",
    }
