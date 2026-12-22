#!/usr/bin/env python3
"""Automated OpenAPI/registry breaking change detection (纯 Python 标准库, 零依赖).

对比两个版本的 api_registry.json 或 openapi.json，按 drift-dimensions.md 的规则
自动识别 breaking / major / minor 级别变更，产出与现有 diff_report.schema.json 兼容的报告。

用法:
    python detect_breaking_changes.py --old api_registry_old.json --new api_registry_new.json --output diff_report.json
    python detect_breaking_changes.py --git --repo /path/to/repo --range HEAD~3..HEAD --output diff_report.json

入口模块（CLI + IO + 汇总），规则逻辑按维度拆分至 rules/ 包。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

# 规则逻辑已拆分为独立模块（本文件作为入口/IO/汇总层）
from rules import (  # noqa: E402
    ALL_RULES_META,
    RULE_CATEGORY_PARAM,
    RULE_CATEGORY_PATH,
    RULE_CATEGORY_RESPONSE,
    RULE_CATEGORY_SCHEMA,
    RULE_CATEGORY_SECURITY,
    SEVERITY_BREAKING,
    SEVERITY_INFO,
    SEVERITY_MAJOR,
    SEVERITY_MINOR,
    _compare_auth_rules,
    _compare_openapi_operation,
    _compare_schema_fields,
    _compare_single_interface,
    _compare_table,
    _diff_loose,
    _extract_auth_rules,
    _extract_openapi_schema,
    _index_interfaces,
    _index_tables,
    _is_constant_segment,
    _is_type_narrowing,
    _param_entry_location,
    _param_entry_name,
    _param_entry_required,
    _param_entry_type,
    _path_params,
    _path_segments,
    _rule_composed_schema_narrowed,
    _rule_discriminator_field_removed,
    _rule_header_required_added,
    _rule_param_enum_shrunk,
    _rule_param_location_changed,
    _rule_param_maxlength_decreased,
    _rule_param_range_narrowed,
    _rule_param_required_added,
    _rule_param_style_changed,
    _rule_param_type_changed,
    _rule_path_param_renamed,
    _rule_path_params_count_changed,
    _rule_path_segment_constant_changed,
    _rule_response_field_became_required,
    _rule_schema_enum_shrunk,
    _rule_schema_required_field_added,
    _rule_schema_type_changed,
    _run_enhanced_interface_rules,
    _run_enhanced_openapi_rules,
    _run_global_openapi_security_rules,
    _schema_fields,
)
from rules.openapi_rules import _compare_openapi_schema  # noqa: E402


def run_git(repo: Path, *args: str, timeout: int = 60) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"git command timed out: {exc}") from exc
    except OSError as exc:
        raise RuntimeError(f"git not available: {exc}") from exc
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout.strip()


def load_json(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def get_git_file(repo: Path, rev: str, file_path: str) -> dict | None:
    try:
        content = run_git(repo, "show", f"{rev}:{file_path}")
    except RuntimeError:
        return None
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        return None


_REV_RANGE_FORBIDDEN = re.compile(r"[\s\x00]")


def validate_rev_range(rev_range: str) -> str:
    """L3：revision range 合法性校验（git option injection 前置防线）。

    `git diff --name-only <range> --` 里的 `--` 只能隔离 pathspec，无法阻止
    以 `-` 开头的 range 被当成 git 选项（如 `--output=...`）。这里先做语法校验：
    非空、不含空白/控制字符、不以 `-` 开头。
    """
    raw = (rev_range or "").strip()
    if not raw:
        raise RuntimeError("git range 为空，无法对比旧版契约")
    if raw.startswith("-") or _REV_RANGE_FORBIDDEN.search(raw):
        raise RuntimeError(
            f"git range 非法（不得以 '-' 开头或包含空白）: {rev_range!r}")
    return raw


def get_git_diff_files(repo: Path, rev_range: str) -> set[str]:
    # P0-3：range 非法时不再静默返回空集合（会被当成"无变更"），由调用方显式报错。
    # L3：先过语法校验，避免以 '-' 开头的 range 被 git 当成选项。
    output = run_git(repo, "diff", "--name-only", validate_rev_range(rev_range), "--")
    return {line.strip() for line in output.splitlines() if line.strip()}


def _rev_sha(repo: Path, rev: str) -> str:
    """解析 revision 为 commit sha，无法解析时显式报错而非降级。"""
    try:
        return run_git(repo, "rev-parse", "--verify", f"{rev}^{{commit}}").strip()
    except RuntimeError as exc:
        raise RuntimeError(f"无法解析 git revision '{rev}': {exc}") from exc


def resolve_git_base(repo: Path, rev_range: str) -> str:
    """解析 revision range，返回到旧版契约的基准 revision（commit sha）。

    - 三点 `A...B`：基准取 `git merge-base(A, B)`。若直接用 A（旧实现取
      `split("..")[0]`），三点 range 的基准会错成旧分支自身，diff 口径失真，
      Breaking Change 检测静默漏报。
    - 两点 `A..B`：基准即 A；A 为空（如 `..HEAD`）时显式报错，
      空 base 会让 `git show ":file"` 失败 → old={} → 全部接口被判为新增。
    - 单 revision：基准为该 revision 指向的提交。
    """
    raw = validate_rev_range(rev_range)
    if "..." in raw:
        left, _, right = raw.partition("...")
        left = left.strip() or "HEAD"
        right = right.strip() or "HEAD"
        left_sha = _rev_sha(repo, left)
        _rev_sha(repo, right)
        base = run_git(repo, "merge-base", left_sha, right).strip()
        if not base:
            raise RuntimeError(f"无法计算 {left}...{right} 的 merge-base（无公共祖先）")
        return base
    if ".." in raw:
        left, _, right = raw.partition("..")
        left = left.strip()
        right = right.strip() or "HEAD"
        if not left:
            raise RuntimeError(
                f"git range '{rev_range}' 缺少基准 revision（应写成 `main..HEAD`）")
        _rev_sha(repo, right)
        return _rev_sha(repo, left)
    return _rev_sha(repo, raw)


def detect_from_registry(old: dict, new: dict) -> dict[str, Any]:
    """Detect changes between two api_registry.json versions."""
    changes: list[dict[str, Any]] = []

    old_interfaces = _index_interfaces(old)
    new_interfaces = _index_interfaces(new)
    all_ids = set(old_interfaces.keys()) | set(new_interfaces.keys())

    for iface_id in sorted(all_ids):
        old_iface = old_interfaces.get(iface_id)
        new_iface = new_interfaces.get(iface_id)

        if old_iface and not new_iface:
            changes.append({
                "type": "interface_removed",
                "api": iface_id,
                "severity": SEVERITY_BREAKING,
                "impact": "接口被移除，调用方将收到 404 或路由错误",
                "evidence": "old registry 存在 / new registry 缺失",
            })
            continue

        if not old_iface and new_iface:
            changes.append({
                "type": "interface_added",
                "api": iface_id,
                "severity": SEVERITY_MINOR,
                "impact": "新增接口，向后兼容",
                "evidence": "new registry 新增",
            })
            continue

        changes.extend(_compare_single_interface(old_iface, new_iface))

    old_tables = _index_tables(old)
    new_tables = _index_tables(new)
    all_tables = set(old_tables.keys()) | set(new_tables.keys())
    for tbl_name in sorted(all_tables):
        old_tbl = old_tables.get(tbl_name)
        new_tbl = new_tables.get(tbl_name)
        if old_tbl and not new_tbl:
            changes.append({
                "type": "db_table_removed",
                "api": tbl_name,
                "severity": SEVERITY_BREAKING,
                "impact": f"数据表 {tbl_name} 被移除，所有引用该表的 CRUD 接口将失效",
                "evidence": "tables 对比",
            })
            continue
        if not old_tbl or not new_tbl:
            continue
        changes.extend(_compare_table(tbl_name, old_tbl, new_tbl))

    old_auth = _extract_auth_rules(old)
    new_auth = _extract_auth_rules(new)
    changes.extend(_compare_auth_rules(old_auth, new_auth))

    return _to_schema_compatible_output(changes, old, new)


def detect_from_openapi(old: dict, new: dict) -> dict[str, Any]:
    """Detect changes between two OpenAPI 3.x specs."""
    changes: list[dict[str, Any]] = []

    old_paths = old.get("paths", {})
    new_paths = new.get("paths", {})
    all_paths = set(old_paths.keys()) | set(new_paths.keys())

    for path in sorted(all_paths):
        old_path_item = old_paths.get(path, {})
        new_path_item = new_paths.get(path, {})
        methods = set(old_path_item.keys()) | set(new_path_item.keys())
        for method in sorted(methods):
            old_op = old_path_item.get(method)
            new_op = new_path_item.get(method)
            api_id = f"{method.upper()} {path}"

            if old_op and not new_op:
                changes.append({
                    "type": "interface_removed",
                    "api": api_id,
                    "severity": SEVERITY_BREAKING,
                    "impact": "端点被移除，调用方收到 404",
                    "evidence": "OpenAPI paths 对比",
                })
                continue
            if not old_op and new_op:
                changes.append({
                    "type": "interface_added",
                    "api": api_id,
                    "severity": SEVERITY_MINOR,
                    "impact": "新增端点，向后兼容",
                    "evidence": "OpenAPI paths 对比",
                })
                continue

            changes.extend(_compare_openapi_operation(api_id, old_op, new_op))

    changes.extend(_run_global_openapi_security_rules(old, new))

    return _to_schema_compatible_output(changes, old, new)


def _to_schema_compatible_output(
    changes: list[dict[str, Any]],
    old: dict,
    new: dict,
) -> dict[str, Any]:
    """Convert flat change list to diff_report.schema.json compatible structure.

    Produces the required top-level keys: generated_at, prev_version, summary,
    breaking_changes, added, removed, changed.  Also keeps the script-enriched
    fields (total_changes, major_changes, minor_changes, all_changes) for
    downstream consumers that need finer granularity.
    """
    breaking = [c for c in changes if c["severity"] == SEVERITY_BREAKING]
    major = [c for c in changes if c["severity"] == SEVERITY_MAJOR]
    minor = [c for c in changes if c["severity"] == SEVERITY_MINOR]

    added = [c for c in changes if c.get("type") in ("interface_added",)]
    removed = [c for c in changes if c.get("type") in ("interface_removed", "db_table_removed", "db_column_removed", "request_field_removed", "response_field_removed")]
    changed = [c for c in changes if c not in added and c not in removed and c["severity"] != SEVERITY_BREAKING]

    added_ifaces = sum(1 for c in added if c.get("type") == "interface_added")
    removed_ifaces = sum(1 for c in removed if c.get("type") == "interface_removed")
    changed_ifaces = len({c.get("api", "") for c in changes if c.get("type") not in ("interface_added", "interface_removed")})

    return {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "prev_version": (old.get("project", {}) or {}).get("path", "unknown"),
        "summary": {
            "added_interfaces": added_ifaces,
            "removed_interfaces": removed_ifaces,
            "changed_interfaces": changed_ifaces,
            "breaking_changes": len(breaking),
        },
        "breaking_changes": breaking,
        "added": added,
        "removed": removed,
        "changed": changed,
        "total_changes": len(changes),
        "major_changes": major,
        "minor_changes": minor,
        "all_changes": changes,
    }


def detect_via_git(repo: Path, rev_range: str, output_path: str | None) -> dict[str, Any]:
    files_changed = get_git_diff_files(repo, rev_range)
    registry_candidates = [f for f in files_changed if f.endswith("api_registry.json")]
    openapi_candidates = [f for f in files_changed if f.endswith("openapi.json")]

    # P0-3：用 git merge-base 显式求基准（三点 range 取公共祖先），
    # 空 base / 无法解析的 revision 直接抛错，不再静默把 Breaking Change 归零。
    base_rev = resolve_git_base(repo, rev_range)

    if registry_candidates:
        old_registry = get_git_file(repo, base_rev, registry_candidates[0]) or {}
        new_registry = load_json(str(repo / registry_candidates[0]))
        result = detect_from_registry(old_registry, new_registry)
    elif openapi_candidates:
        old_openapi = get_git_file(repo, base_rev, openapi_candidates[0]) or {}
        new_openapi = load_json(str(repo / openapi_candidates[0]))
        result = detect_from_openapi(old_openapi, new_openapi)
    else:
        result = {
            "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "prev_version": "unknown",
            "summary": {
                "added_interfaces": 0,
                "removed_interfaces": 0,
                "changed_interfaces": 0,
                "breaking_changes": 0,
            },
            "breaking_changes": [],
            "added": [],
            "removed": [],
            "changed": [],
            "note": "git 模式：未发现 registry.json 或 openapi.json 变更，跳过 schema 级检测",
            "git_range": rev_range,
        }

    if output_path:
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)

    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old", help="旧版 api_registry.json 或 openapi.json")
    parser.add_argument("--new", help="新版 api_registry.json 或 openapi.json")
    parser.add_argument("--git", action="store_true", help="使用 git 历史对比模式")
    parser.add_argument("--repo", help="Git 仓库路径（--git 模式下需要）")
    parser.add_argument("--range", help="Git revision range，如 HEAD~3..HEAD")
    parser.add_argument("--output", help="输出 JSON 路径（默认 stdout）")
    args = parser.parse_args()

    if args.git:
        if not args.repo or not args.range:
            parser.error("--git 模式需要 --repo 和 --range")
        try:
            result = detect_via_git(Path(args.repo), args.range, args.output)
        except RuntimeError as exc:
            sys.stderr.write(f"ERROR: {exc}\n")
            return 3
    elif args.old and args.new:
        old = load_json(args.old)
        new = load_json(args.new)
        if "interfaces" in old or "tables" in old:
            result = detect_from_registry(old, new)
        elif "paths" in old:
            result = detect_from_openapi(old, new)
        else:
            parser.error("无法识别输入文件类型（需 api_registry.json 或 openapi.json）")
        if args.output:
            with open(args.output, "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=2)
    else:
        parser.print_help()
        return 2

    if not args.output:
        print(json.dumps(result, ensure_ascii=False, indent=2))

    breaking_count = result.get("summary", {}).get("breaking_changes", len(result.get("breaking_changes", [])))
    if breaking_count > 0:
        sys.stderr.write(f"WARNING: {breaking_count} breaking changes detected\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
