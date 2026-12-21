#!/usr/bin/env python3
"""implicit_constraints — 源码隐式约束探测（只读、零依赖）。

补在现有「注解约束提取」（@NotNull / @Size / @Pattern）之外：那些约束写在
请求 DTO 上，容易被看见；真正决定接口行为的另一些规则藏在**实体注解、DDL、
配置默认值与运行时注解**里，测试生成若不感知它们就会漏断言：

- 软删除：`@TableLogic` / `is_deleted` / `del_flag` → 删除后查询应查不到
- 乐观锁：`@Version` / `version` 列 → 并发更新应冲突
- 唯一约束：`UNIQUE KEY` / `@Column(unique=true)` → 重复创建应被拒绝
- 配置默认值：`@Value("${key:default}")` → 代码兜底值可作为断言基准
- 事务 / 定时 / MQ：`@Transactional` / `@Scheduled` / `@RabbitListener` →
  影响回滚语义与最终一致性，写后读不能立即断言

只做**探测**，不生成用例、不改 confidence；推断结果一律标
`evidence_kind=inference` 并保留 source_file + line，供人工确认。
探测过但未命中的类别显式写入 `not_found`，未探测的写入 `not_probed`，
避免下游把「没探测」误当作「没有该规则」。

用法:
    python implicit_constraints.py --backend <repo> [--json]
"""
from __future__ import annotations

import argparse
import glob as glob_mod
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("implicit_constraints")

SKIP_DIRS = {"target", "build", "node_modules", ".git", "out", "dist", "bin", "obj"}
MAX_DDL_FILES = 40
MAX_FILE_BYTES = 1024 * 1024
CAPS = {"config_defaults": 200, "transactions": 200, "scheduled": 100, "mq_listeners": 100}

SOFT_DELETE_RE = re.compile(
    r"^(?:is_?del(?:eted)?|del(?:ete)?_?flag|deleted_at|delete_time|del_time)$", re.I)
VERSION_RE = re.compile(r"^(?:version|ver|lock_version|revision)$", re.I)
UNIQUE_KEY_RE = re.compile(
    r"unique\s+(?:key|index)?\s*[`\"]?\w*[`\"]?\s*\(([^)]*)\)", re.I)
VALUE_RE = re.compile(r"@Value\s*\(\s*[\"']([^\"']+)[\"']\s*\)")
CONFIG_PROPS_RE = re.compile(r"@ConfigurationProperties\s*\(([^)]*)\)")
SCHEDULED_RE = re.compile(r"@Scheduled\s*\(([^)]*)\)")
TRANSACTIONAL_RE = re.compile(r"@Transactional\b\s*(?:\(([^)]*)\))?")
MQ_RES = {
    "RabbitListener": re.compile(r"@RabbitListener\s*\(([^)]*)\)"),
    "KafkaListener": re.compile(r"@KafkaListener\s*\(([^)]*)\)"),
    "JmsListener": re.compile(r"@JmsListener\s*\(([^)]*)\)"),
    "RocketMQMessageListener": re.compile(r"@RocketMQMessageListener\s*\(([^)]*)\)"),
    "StreamListener": re.compile(r"@StreamListener\s*\(([^)]*)\)"),
    "EventListener": re.compile(r"@EventListener\b"),
}


# ── 通用工具 ────────────────────────────────────────────────────────

def _rel(fp: str, root: str) -> str:
    try:
        return os.path.relpath(fp, root).replace("\\", "/")
    except ValueError:
        return fp.replace("\\", "/")


def _read(fp: str) -> str | None:
    try:
        if os.path.getsize(fp) > MAX_FILE_BYTES:
            return None
        with open(fp, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _line_of(text: str, idx: int) -> int:
    return text.count("\n", 0, idx) + 1


def _truncate(raw: str, limit: int = 160) -> str:
    s = " ".join(str(raw or "").split())
    return s[:limit]


def _split_top_level(body: str) -> list[str]:
    """按顶层逗号拆分 CREATE TABLE 列定义（跳过括号内逗号与字符串）。"""
    parts, buf, depth = [], [], 0
    quote = ""
    for ch in body:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    if "".join(buf).strip():
        parts.append("".join(buf))
    return parts


def _create_table_blocks(text: str):
    """逐个返回 (table, 列定义区起始下标, 列定义区文本)，跳过嵌套括号。"""
    for m in re.finditer(
            r"create\s+table\s+(?:if\s+not\s+exists\s+)?[`\"]?(\w+)[`\"]?\s*\(",
            text, re.I):
        start = m.end()
        depth = 1
        i = start
        while i < len(text) and depth:
            if text[i] == "(":
                depth += 1
            elif text[i] == ")":
                depth -= 1
            i += 1
        yield m.group(1), start, text[start:i - 1]


# ── DDL 扫描 ────────────────────────────────────────────────────────

def _iter_sql_files(backend: str) -> list[str]:
    hits: list[str] = []
    for dirpath, dirnames, filenames in os.walk(backend):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if name.lower().endswith(".sql"):
                hits.append(os.path.join(dirpath, name))
                if len(hits) >= MAX_DDL_FILES:
                    return hits
    return hits


def scan_ddl(backend: str, sql_files: list[str] | None = None) -> dict[str, dict]:
    """从 DDL 提取每张表的软删除列 / 乐观锁列 / 唯一键列。"""
    tables: dict[str, dict] = {}
    for fp in (sql_files if sql_files is not None else _iter_sql_files(backend)):
        text = _read(fp)
        if not text:
            continue
        rel = _rel(fp, backend)
        for table, body_start, body in _create_table_blocks(text):
            info = tables.setdefault(table, {
                "soft_delete_column": "", "version_column": "",
                "unique_columns": [], "source_file": rel, "line": _line_of(text, body_start),
            })
            for part in _split_top_level(body):
                raw = part.strip()
                if not raw or raw.startswith("--"):
                    continue
                low = raw.lower()
                m_uk = UNIQUE_KEY_RE.search(raw)
                if low.startswith(("primary key", "key ", "index ", "constraint", "foreign key")):
                    if m_uk:
                        cols = [c.strip().strip("`\"")
                                for c in m_uk.group(1).split(",") if c.strip()]
                        info["unique_columns"].extend(c for c in cols
                                                      if c not in info["unique_columns"])
                    continue
                col = raw.split()[0].strip("`\"")
                if SOFT_DELETE_RE.match(col) and not info["soft_delete_column"]:
                    info["soft_delete_column"] = col
                if VERSION_RE.match(col) and not info["version_column"]:
                    info["version_column"] = col
                if m_uk and col not in info["unique_columns"]:
                    info["unique_columns"].append(col)
                elif re.search(r"\bunique\b", low) and col not in info["unique_columns"]:
                    info["unique_columns"].append(col)
    return tables


# ── Entity 注解扫描 ─────────────────────────────────────────────────

def _table_of(text: str) -> str:
    m = re.search(r"@TableName\s*\(\s*(?:value\s*=\s*)?[\"']([^\"']+)[\"']", text)
    if m:
        return m.group(1)
    m = re.search(r"@Table\s*\(\s*(?:name\s*=\s*)?[\"']([^\"']+)[\"']", text)
    return m.group(1) if m else ""


def _field_after(text: str, idx: int) -> tuple[str, int]:
    """取注解之后最近一个字段声明的名字与行号。"""
    m = re.search(r"(?:private|protected|public)\s+[\w<>?,\s\[\]]+?\s+(\w+)\s*[;=]",
                  text[idx:idx + 500])
    if not m:
        return "", _line_of(text, idx)
    return m.group(1), _line_of(text, idx + m.start())


def scan_entities(java_files: list[str], backend: str) -> dict[str, dict]:
    """@TableLogic / @Version / @Column(unique=true) → 表级隐式约束。"""
    found: dict[str, dict] = {}
    for fp in java_files:
        text = _read(fp)
        if not text or ("@Table" not in text and "@TableName" not in text):
            continue
        table = _table_of(text)
        if not table:
            continue
        rel = _rel(fp, backend)
        info = found.setdefault(table, {
            "soft_delete_column": "", "version_column": "",
            "unique_columns": [], "source_file": rel, "line": 1,
        })
        m = re.search(r"@TableLogic\b", text)
        if m and not info["soft_delete_column"]:
            name, line = _field_after(text, m.end())
            if name:
                info["soft_delete_column"] = name
                info["source_file"] = rel
                info["line"] = line
                info["soft_delete_evidence"] = "@TableLogic"
        m = re.search(r"@Version\b", text)
        if m and not info["version_column"]:
            name, line = _field_after(text, m.end())
            if name:
                info["version_column"] = name
                info["source_file"] = rel
                info["line"] = line
                info["version_evidence"] = "@Version"
        for m in re.finditer(r"@Column\s*\(([^)]*)\)", text):
            attrs = m.group(1)
            if not re.search(r"unique\s*=\s*true", attrs):
                continue
            name, line = _field_after(text, m.end())
            if not name:
                continue
            nm = re.search(r"(?:value|name)\s*=\s*\"([^\"]+)\"", attrs)
            col = nm.group(1) if nm else re.sub(r"(?<!^)([A-Z])", r"_\1", name).lower()
            if col not in info["unique_columns"]:
                info["unique_columns"].append(col)
    return found


# ── 配置默认值 / 运行时注解 ─────────────────────────────────────────

def scan_config_defaults(java_files: list[str], backend: str) -> list[dict]:
    out: list[dict] = []
    for fp in java_files:
        text = _read(fp)
        if not text or "@Value" not in text and "@ConfigurationProperties" not in text:
            continue
        rel = _rel(fp, backend)
        for m in VALUE_RE.finditer(text):
            raw = m.group(1)
            # ${key:default} → 去占位符后按第一个冒号拆「键 / 兜底值」；无默认值时 default 留空
            inner = raw[2:-1] if raw.startswith("${") and raw.endswith("}") else raw
            key, _, default = inner.partition(":")
            name, _ = _field_after(text, m.end())
            out.append({"kind": "Value", "key": key.strip(), "default": default.strip(),
                        "field": name, "source_file": rel,
                        "line": _line_of(text, m.start()), "evidence_kind": "inference"})
            if len(out) >= CAPS["config_defaults"]:
                return out
        for m in CONFIG_PROPS_RE.finditer(text):
            pre = re.search(r"prefix\s*=\s*[\"']([^\"']+)[\"']", m.group(1))
            if pre:
                out.append({"kind": "ConfigurationProperties", "key": pre.group(1),
                            "default": "", "field": "", "source_file": rel,
                            "line": _line_of(text, m.start()),
                            "evidence_kind": "inference"})
                if len(out) >= CAPS["config_defaults"]:
                    return out
    return out


def _method_after(text: str, idx: int) -> str:
    m = re.search(r"(\w+)\s*\([^;{]*\)\s*(?:throws[^{]*)?\{", text[idx:idx + 800])
    return m.group(1) if m else ""


def scan_runtime_annotations(java_files: list[str], backend: str) -> dict[str, list[dict]]:
    tx: list[dict] = []
    scheduled: list[dict] = []
    mq: list[dict] = []
    for fp in java_files:
        text = _read(fp)
        if not text:
            continue
        rel = _rel(fp, backend)
        if "@Transactional" in text and len(tx) < CAPS["transactions"]:
            for m in TRANSACTIONAL_RE.finditer(text):
                tx.append({"method": _method_after(text, m.end()),
                           "attrs": _truncate(m.group(1) or ""), "source_file": rel,
                           "line": _line_of(text, m.start()), "evidence_kind": "inference"})
                if len(tx) >= CAPS["transactions"]:
                    break
        if "@Scheduled" in text and len(scheduled) < CAPS["scheduled"]:
            for m in SCHEDULED_RE.finditer(text):
                attrs = m.group(1)
                cron = re.search(r"cron\s*=\s*[\"']([^\"']+)[\"']", attrs)
                fixed = re.search(r"(fixedDelay|fixedRate)\s*=\s*([\w\s*]+)", attrs)
                scheduled.append({
                    "method": _method_after(text, m.end()),
                    "cron": cron.group(1) if cron else "",
                    "fixed": f"{fixed.group(1)}={fixed.group(2).strip()}" if fixed else "",
                    "source_file": rel, "line": _line_of(text, m.start()),
                    "evidence_kind": "inference"})
                if len(scheduled) >= CAPS["scheduled"]:
                    break
        for kind, pattern in MQ_RES.items():
            if kind not in text or len(mq) >= CAPS["mq_listeners"]:
                continue
            for m in pattern.finditer(text):
                mq.append({"kind": kind, "attrs": _truncate(m.group(1) if m.groups() else ""),
                           "method": _method_after(text, m.end()), "source_file": rel,
                           "line": _line_of(text, m.start()), "evidence_kind": "inference"})
                if len(mq) >= CAPS["mq_listeners"]:
                    break
    return {"transactions": tx, "scheduled": scheduled, "mq_listeners": mq}


# ── 汇总 ────────────────────────────────────────────────────────────

def scan_implicit_constraints(java_files: list[str], backend: str,
                              tables: list[dict] | None = None) -> dict[str, Any]:
    """探测全项目的隐式约束，返回可写入 registry 的只读清单。"""
    sql_files = _iter_sql_files(backend)
    ddl = scan_ddl(backend, sql_files)
    entity = scan_entities(java_files, backend)
    merged: dict[str, dict] = {}
    for source in (ddl, entity):
        for table, info in source.items():
            cur = merged.setdefault(table, {
                "soft_delete_column": "", "version_column": "",
                "unique_columns": [], "source_file": info.get("source_file", ""),
                "line": info.get("line", 0)})
            cur["soft_delete_column"] = cur["soft_delete_column"] or info.get("soft_delete_column", "")
            cur["version_column"] = cur["version_column"] or info.get("version_column", "")
            for col in info.get("unique_columns") or []:
                if col not in cur["unique_columns"]:
                    cur["unique_columns"].append(col)
            for key in ("soft_delete_evidence", "version_evidence"):
                if info.get(key):
                    cur[key] = info[key]

    # 实体/DDL 都没提到、但 registry tables 里已有 unique 列时也纳入（沿用已有事实）
    for t in tables or []:
        name = t.get("name") or ""
        if not name:
            continue
        uniques = [c.get("name") for c in (t.get("columns") or [])
                   if isinstance(c, dict) and c.get("unique") and c.get("name")]
        if not uniques:
            continue
        cur = merged.setdefault(name, {"soft_delete_column": "", "version_column": "",
                                       "unique_columns": [], "source_file": "", "line": 0})
        for col in uniques:
            if col not in cur["unique_columns"]:
                cur["unique_columns"].append(col)
        cur.setdefault("unique_evidence", "entity @Column(unique=true)")

    runtime = scan_runtime_annotations(java_files, backend)
    result: dict[str, Any] = {
        "evidence_kind": "inference",
        "probed": {
            "java_files": len(java_files),
            "ddl_files": len(sql_files),
        },
        "tables": merged,
        "config_defaults": scan_config_defaults(java_files, backend),
        **runtime,
        "summary": {
            "tables": len(merged),
            "tables_with_soft_delete": sum(1 for v in merged.values() if v["soft_delete_column"]),
            "tables_with_version": sum(1 for v in merged.values() if v["version_column"]),
            "tables_with_unique": sum(1 for v in merged.values() if v["unique_columns"]),
            "config_defaults": 0,
            "transactions": len(runtime["transactions"]),
            "scheduled": len(runtime["scheduled"]),
            "mq_listeners": len(runtime["mq_listeners"]),
        },
    }
    result["summary"]["config_defaults"] = len(result["config_defaults"])

    result["not_found"] = [cat for cat, hit in (
        ("soft_delete_column", result["summary"]["tables_with_soft_delete"]),
        ("version_column", result["summary"]["tables_with_version"]),
        ("unique_constraint", result["summary"]["tables_with_unique"]),
        ("config_default", result["summary"]["config_defaults"]),
        ("transactional", result["summary"]["transactions"]),
        ("scheduled", result["summary"]["scheduled"]),
        ("mq_listener", result["summary"]["mq_listeners"]),
    ) if not hit]
    # DDL 未找到 ≠ 没有 DDL：显式区分「未探测」与「探测后未命中」
    result["not_probed"] = [] if result["probed"]["ddl_files"] else ["ddl"]
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="源码隐式约束探测（只读、零依赖）")
    ap.add_argument("--backend", required=True, help="被测项目根目录")
    ap.add_argument("--registry", default=None, help="可选 api_registry.json（补充已有表结构）")
    ap.add_argument("--json", action="store_true", help="stdout 输出完整 JSON")
    args = ap.parse_args()
    if not os.path.isdir(args.backend):
        log.error("backend 不存在: %s", args.backend)
        return 2
    tables: list[dict] = []
    if args.registry and os.path.isfile(args.registry):
        try:
            with open(args.registry, encoding="utf-8-sig") as f:
                tables = (json.load(f) or {}).get("tables") or []
        except (OSError, ValueError) as exc:
            log.warning("读取 registry 失败: %s", exc)
    java_files = [p for p in glob_mod.iglob(
        os.path.join(args.backend, "**", "*.java"), recursive=True)
        if not any(part in SKIP_DIRS for part in Path(p).parts)]
    result = scan_implicit_constraints(java_files, args.backend, tables)
    s = result["summary"]
    print(f"implicit constraints: tables={s['tables']} soft_delete={s['tables_with_soft_delete']}"
          f" version={s['tables_with_version']} unique={s['tables_with_unique']}"
          f" config={s['config_defaults']} tx={s['transactions']}"
          f" scheduled={s['scheduled']} mq={s['mq_listeners']}")
    if result["not_found"]:
        print(f"  not_found: {', '.join(result['not_found'])}")
    if result["not_probed"]:
        print(f"  not_probed: {', '.join(result['not_probed'])}")
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
