#!/usr/bin/env python3
"""verify_artifacts — 产出物内容真实性门禁（零依赖、只读）。

补在两层现有校验之外：
- schema_validator.py  校验 scenario 的**结构**是否合法；
- orchestrator E1     校验产物的**时间戳**是否新鲜；
本脚本回答第三个问题：产物里的**内容**是不是真的。

五项机械校验：
1. placeholder / degradation —— 生成代码与 scenario 中不得出现
   `// unsupported` 静默降级、TODO/TBD/FIXME 占位符；
   且每个 @Test 方法体内必须至少有一条断言（防"调用成功即通过"的假绿）。
2. reference truth —— registry 的 source_file / line 必须真实存在、
   行号不越界、路径不逃逸仓库根；产物中的 `xxx.java:12` 引用同样核验。
3. required fields —— execution_report / coverage_report / 场景报告
   按既有 schema 的必备字段核验，防止报告缺字段被下游静默当默认值。
4. report consistency —— 报告汇总数字必须能被明细复算（total/passed/failed
   与 scenarios/steps 逐条求和一致、覆盖率与 id 列表一致）。
5. rule coverage —— 声明了负向规则却没产出 step、或有 step 却无断言的接口。

退出码：0 = 通过或仅告警；3 = 存在 error（默认阻断，--no-strict 降级为只告警）。

用法:
    python verify_artifacts.py --output pipeline_output --repo project/mid-test-app
    python verify_artifacts.py --output engine --registry api_registry.json \
        --codegen-dir codegen/src --mode change_driven --strict --json
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("verify_artifacts")

# 静默降级：`// unsupported ...` / `// not supported ...` 等注释替代实现
DEGRADE_RE = re.compile(
    r"//\s*(?:unsupported|not\s+supported|not\s+implemented|unimplemented)\b", re.I)
# 通用占位符（英文）
PLACEHOLDER_RE = re.compile(r"\b(?:TODO|TBD|FIXME)\b")
# 中文偷懒标记：`同上` 等只覆盖非代码文本，避免误伤正常描述
LAZY_CN_RE = re.compile(r"(其余省略|此处略|以下略|略去不表|待补充|同上)")
# 源码引用：path.java:12 或 path.java:12-30
REF_RE = re.compile(
    r"([A-Za-z0-9_./\\-]+\.(?:java|py|ts|tsx|xml|sql|yaml|yml)):(\d+)(?:-(\d+))?")
ASSERT_RE = re.compile(r"\bassert\w*\s*\(|\bverify\s*\(")

MAX_SCAN_BYTES = 2 * 1024 * 1024
SCAN_SUFFIXES = (".md", ".json", ".yaml", ".yml")

# 报告必备字段（与 engine_runner / schemas 的构造一致）
AGGREGATE_REQUIRED = ("total_scenarios", "passed_scenarios", "total_steps",
                      "passed_steps", "scenarios")
SCENARIO_REQUIRED = ("scenario_id", "status", "duration_ms", "steps")
COVERAGE_REQUIRED = ("total_apis_in_registry", "covered_api_ids", "coverage_rate")


class Audit:
    """收集 findings，并记录扫描规模。"""

    def __init__(self) -> None:
        self.findings: list[dict] = []
        self.stats: dict[str, int] = {}

    def add(self, check: str, severity: str, message: str,
            file: str = "", line: int = 0, evidence: str = "") -> None:
        item = {"check": check, "severity": severity, "message": message}
        if file:
            item["file"] = file
        if line:
            item["line"] = line
        if evidence:
            item["evidence"] = evidence
        self.findings.append(item)

    def error(self, check: str, message: str, **kw) -> None:
        self.add(check, "error", message, **kw)

    def warn(self, check: str, message: str, **kw) -> None:
        self.add(check, "warning", message, **kw)

    @property
    def errors(self) -> list[dict]:
        return [f for f in self.findings if f["severity"] == "error"]

    @property
    def warnings(self) -> list[dict]:
        return [f for f in self.findings if f["severity"] == "warning"]


# ── 工具函数 ────────────────────────────────────────────────────────

def _rel(path: Path, base: Path) -> str:
    try:
        return str(path.relative_to(base))
    except ValueError:
        return str(path)


def _iter_files(roots: list[Path], suffixes: tuple[str, ...]):
    seen: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for dirpath, _, filenames in os.walk(root):
            for name in filenames:
                if not name.endswith(suffixes):
                    continue
                fp = Path(dirpath) / name
                key = str(fp.resolve())
                if key in seen:
                    continue
                seen.add(key)
                yield fp


def _read_text(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_SCAN_BYTES:
            return None
        # utf-8-sig：兼容 Windows 编辑器写入的 BOM，普通 UTF-8 行为不变
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None


def _line_count(path: Path) -> int:
    try:
        with open(path, "rb") as f:
            return sum(1 for _ in f)
    except OSError:
        return 0


def _find_method_body_start(text: str, start: int) -> int:
    """从 @Test 之后找到方法体 `{`（跳过注解参数里的花括号）。"""
    depth = 0
    i = start + len("@Test")
    while i < len(text):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == "{" and depth == 0:
            return i
        elif ch == ";" and depth == 0:
            return -1
        i += 1
    return -1


def _match_brace(text: str, open_idx: int) -> int:
    """返回与 open_idx 处 `{` 配对的 `}` 位置；跳过字符串/字符/注释。"""
    depth = 0
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i = text.find("\n", i)
            if i == -1:
                return -1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            if end == -1:
                return -1
            i = end + 2
            continue
        if ch == '"':
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == '"':
                    break
                i += 1
            i += 1
            continue
        if ch == "'":
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == "'":
                    break
                i += 1
            i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _method_name(text: str, body_start: int) -> str:
    head = text[max(0, body_start - 400):body_start]
    m = re.search(r"([A-Za-z_]\w*)\s*\([^()]*\)\s*(?:throws[^{]*)?$", head.rstrip())
    return m.group(1) if m else "<unknown>"


# ── 校验 1：占位符与静默降级 ────────────────────────────────────────

def check_placeholders(java_files: list[Path], yaml_files: list[Path],
                       text_files: list[Path], base: Path, audit: Audit) -> None:
    for fp in java_files:
        text = _read_text(fp)
        if text is None:
            continue
        rel = _rel(fp, base)
        for idx, line in enumerate(text.splitlines(), 1):
            if DEGRADE_RE.search(line):
                audit.error("degradation", "生成代码用注释替代了实现（静默降级）",
                            file=rel, line=idx, evidence=line.strip()[:160])
            if PLACEHOLDER_RE.search(line):
                audit.warn("placeholder", "生成代码残留占位符",
                           file=rel, line=idx, evidence=line.strip()[:160])
        # @Test 方法体内必须有断言，否则"调用成功即通过"
        pos = 0
        while True:
            idx = text.find("@Test", pos)
            if idx == -1:
                break
            body_start = _find_method_body_start(text, idx)
            if body_start == -1:
                pos = idx + 5
                continue
            body_end = _match_brace(text, body_start)
            if body_end == -1:
                pos = idx + 5
                continue
            body = text[body_start:body_end]
            if not ASSERT_RE.search(body):
                name = _method_name(text, body_start)
                line_no = text.count("\n", 0, idx) + 1
                audit.error("empty-assertion",
                            f"@Test 方法 {name} 不含任何断言（步骤会无条件通过）",
                            file=rel, line=line_no, evidence=name)
            pos = body_end + 1

    for fp in yaml_files:
        text = _read_text(fp)
        if text is None:
            continue
        rel = _rel(fp, base)
        for idx, line in enumerate(text.splitlines(), 1):
            if PLACEHOLDER_RE.search(line):
                audit.warn("placeholder", "scenario 残留占位符",
                           file=rel, line=idx, evidence=line.strip()[:160])
            if LAZY_CN_RE.search(line) and not line.lstrip().startswith("#"):
                audit.warn("placeholder", "scenario 残留省略标记",
                           file=rel, line=idx, evidence=line.strip()[:160])

    for fp in text_files:
        if fp.suffix.lower() not in (".md",):
            continue
        text = _read_text(fp)
        if text is None:
            continue
        rel = _rel(fp, base)
        for idx, line in enumerate(text.splitlines(), 1):
            if LAZY_CN_RE.search(line):
                audit.warn("placeholder", "报告残留省略标记", file=rel, line=idx,
                           evidence=line.strip()[:160])


# ── 校验 2：源码引用真实性 ──────────────────────────────────────────

def _resolve_ref(raw: str, repo: Path | None) -> Path:
    p = Path(raw)
    if p.is_absolute():
        return p
    return (repo / raw) if repo else p


def _check_one_ref(raw_path: str, line_value, repo: Path | None,
                   where: str, audit: Audit, base: Path) -> None:
    path = _resolve_ref(raw_path, repo)
    if not path.is_file():
        audit.error("reference", "引用的源码文件不存在", file=where,
                    evidence=f"{raw_path}")
        return
    if repo:
        try:
            real = path.resolve()
            root = repo.resolve()
            if os.path.commonpath([str(real), str(root)]) != str(root):
                audit.error("reference", "引用的源码路径逃逸出仓库根", file=where,
                            evidence=f"{raw_path} vs {repo}")
        except (ValueError, OSError):
            audit.warn("reference", "无法判定引用路径是否在仓库内", file=where,
                       evidence=raw_path)
    if line_value is None or line_value == "":
        return
    try:
        line_no = int(str(line_value).split("-")[0])
    except ValueError:
        audit.warn("reference", "行号不是整数", file=where, evidence=str(line_value))
        return
    total = _line_count(path)
    if line_no < 1 or (total and line_no > total):
        audit.error("reference", "引用的行号超出文件实际行数", file=where,
                    evidence=f"{raw_path}:{line_no} (file_lines={total})")


def check_references(registry: dict | None, repo: Path | None,
                     md_json_files: list[Path], base: Path, audit: Audit) -> None:
    refs = 0
    if registry:
        for itf in registry.get("interfaces") or []:
            src = itf.get("source_file") or ""
            api_id = itf.get("id") or itf.get("full_path") or "<unknown>"
            if not src:
                audit.error("reference", "registry 接口缺少 source_file",
                            file="api_registry.json", evidence=str(api_id))
                continue
            refs += 1
            _check_one_ref(src, itf.get("line"), repo, f"api_registry.json:{api_id}", audit, base)
    audit.stats["registry_refs"] = refs

    # 产物文本里的 `xxx.java:12` 引用
    scanned = 0
    for fp in md_json_files:
        text = _read_text(fp)
        if not text:
            continue
        rel = _rel(fp, base)
        for m in REF_RE.finditer(text):
            raw, line_s, _ = m.group(1), m.group(2), m.group(3)
            if raw.startswith(("http://", "https://")):
                continue
            scanned += 1
            _check_one_ref(raw, line_s, repo, rel, audit, base)
    audit.stats["text_refs"] = scanned


# ── 校验 3：报告必备字段 ────────────────────────────────────────────

def _require_keys(doc: dict, keys: tuple[str, ...], where: str,
                  label: str, audit: Audit) -> None:
    for key in keys:
        if key not in doc:
            audit.error("required-field", f"{label} 缺少必备字段 '{key}'", file=where)


def check_reports(reports: list[Path], mode: str, base: Path, audit: Audit) -> None:
    for fp in reports:
        text = _read_text(fp)
        if text is None:
            continue
        try:
            doc = json.loads(text)
        except ValueError:
            audit.error("required-field", "报告不是合法 JSON", file=_rel(fp, base))
            continue
        if not isinstance(doc, dict):
            continue
        rel = _rel(fp, base)
        name = fp.name.lower()

        if name.startswith("coverage_report") or "total_apis_in_registry" in doc:
            _require_keys(doc, COVERAGE_REQUIRED, rel, "coverage_report", audit)
            for sub in ("generated_coverage", "passed_coverage"):
                block = doc.get(sub)
                if isinstance(block, dict) and "coverage_rate" not in block:
                    audit.error("required-field",
                                f"{sub} 缺少 coverage_rate", file=rel)
            if mode == "change_driven" and not (
                    "uncovered_api_ids" in doc or "uncovered_reason" in doc):
                audit.warn("required-field",
                           "change_driven 报告缺 uncovered_api_ids / uncovered_reason",
                           file=rel)
            continue

        if "total_scenarios" in doc:
            _require_keys(doc, AGGREGATE_REQUIRED, rel, "execution_report", audit)
            for sc in doc.get("scenarios") or []:
                if isinstance(sc, dict) and "scenario_id" not in sc:
                    audit.warn("required-field", "执行报告场景条目缺少 scenario_id",
                               file=rel)
            continue

        # 场景执行报告：engine 的 *_report.json（有 status + 完成痕迹）
        if "steps" in doc and "status" in doc and any(
                k in doc for k in ("finished_at", "final_status", "duration_ms")):
            _require_keys(doc, SCENARIO_REQUIRED, rel, "scenario report", audit)
            for step in doc.get("steps") or []:
                if isinstance(step, dict):
                    for key in ("name", "status"):
                        if key not in step:
                            audit.warn("required-field",
                                       f"场景报告 step 缺少 {key}", file=rel)
                            break
            continue

        # codegen 的 plan 报告（未执行，仅有步骤契约，不含 status/duration_ms）
        if name.endswith("_plan.json") and "scenario_source" in doc:
            _require_keys(doc, ("scenario_id", "steps"), rel, "plan report", audit)


# ── 校验 4：报告自洽性（统计值 vs 明细）─────────────────────────────

_PASS_LIKE = {"passed", "passed_with_skips", "self_healed"}
_RATE_TOLERANCE = 0.01


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _check_aggregate(doc: dict, rel: str, audit: Audit) -> None:
    """execution_report.json：汇总数字必须等于明细逐条求和。"""
    scenarios = doc.get("scenarios")
    if not isinstance(scenarios, list):
        return
    declared = _num(doc.get("total_scenarios"))
    if declared is not None and declared != len(scenarios):
        audit.error("consistency",
                    f"total_scenarios={int(declared)} 与明细 {len(scenarios)} 条不一致", file=rel)
    pass_like = sum(1 for s in scenarios
                    if isinstance(s, dict) and s.get("status") in _PASS_LIKE)
    strict_passed = sum(1 for s in scenarios
                        if isinstance(s, dict) and s.get("status") == "passed")
    declared_passed = _num(doc.get("passed_scenarios"))
    if declared_passed is not None and declared_passed != strict_passed:
        audit.error("consistency",
                    f"passed_scenarios={int(declared_passed)} 与 status=passed 明细 "
                    f"{strict_passed} 条不一致（passed_with_skips 不计入 passed_scenarios）",
                    file=rel)
    declared_pws = _num(doc.get("passed_with_skips_scenarios"))
    if declared_pws is not None:
        actual_pws = pass_like - strict_passed
        if declared_pws != actual_pws:
            audit.error("consistency",
                        f"passed_with_skips_scenarios={int(declared_pws)} 与 "
                        f"status=passed_with_skips 明细 {actual_pws} 条不一致", file=rel)
    declared_observed = _num(doc.get("observed_scenarios"))
    if declared_observed is not None:
        actual_pws = pass_like - strict_passed
        if declared_observed != actual_pws:
            audit.error("consistency",
                        f"observed_scenarios={int(declared_observed)} 与 "
                        f"passed_with_skips 明细 {actual_pws} 条不一致", file=rel)
    for sum_key, decl_key in (("steps_total", "total_steps"),
                              ("steps_passed", "passed_steps"),
                              ("steps_failed", "failed_steps")):
        values = [s.get(sum_key) for s in scenarios if isinstance(s, dict)]
        if not values or any(_num(v) is None for v in values):
            continue
        total = sum(values)
        declared_value = _num(doc.get(decl_key))
        if declared_value is not None and declared_value != total:
            audit.error("consistency",
                        f"{decl_key}={int(declared_value)} 与明细求和 {int(total)} 不一致",
                        file=rel)


def _check_scenario_report(doc: dict, rel: str, audit: Audit) -> None:
    """单场景报告：summary 计数与 steps 状态分布必须一致。"""
    steps = doc.get("steps")
    if not isinstance(steps, list):
        return
    summary = doc.get("summary") or {}
    statuses = [s.get("status") for s in steps if isinstance(s, dict)]
    total = _num(summary.get("total"))
    if total is not None and total != len(steps):
        audit.error("consistency",
                    f"summary.total={int(total)} 与 steps {len(steps)} 条不一致", file=rel)
    passed = _num(summary.get("passed"))
    actual_passed = sum(1 for s in statuses if s == "passed")
    if passed is not None and passed != actual_passed:
        audit.error("consistency",
                    f"summary.passed={int(passed)} 与步骤 passed={actual_passed} 不一致", file=rel)
    failed = _num(summary.get("failed"))
    failed_steps = [s for s in steps if isinstance(s, dict)
                    and s.get("status") in ("failed", "failed_inference_assertion")]
    # 推断型步骤（evidence_kind=inference）的失败只作观察告警，不计缺陷
    defect_steps = [s for s in failed_steps
                    if s.get("evidence_kind") != "inference"
                    and (s.get("failure_classification") or {}).get("category") == "real_bug"]
    if failed is not None:
        # 兼容两种口径：summary.failed 既可能记缺陷数（新口径，defaults/defects），
        # 也可能记失败步骤数（旧口径）。两者都自洽即可，但不能凭空对不上。
        if failed not in (len(defect_steps), len(failed_steps)):
            audit.error("consistency",
                        f"summary.failed={int(failed)} 与缺陷步骤 {len(defect_steps)} / "
                        f"失败步骤 {len(failed_steps)} 均不一致", file=rel)
    st = str(doc.get("final_status") or "")
    if st == "passed" and failed_steps:
        audit.error("consistency",
                    f"final_status=passed 但存在 {len(failed_steps)} 个失败步骤", file=rel)
    if st in _PASS_LIKE and defect_steps:
        audit.error("consistency",
                    f"final_status={st} 但存在 {len(defect_steps)} 个真实缺陷步骤", file=rel)
    if st in _PASS_LIKE:
        _unavailable = [s for s in steps if isinstance(s, dict)
                        and (s.get("data_evidence") or {}).get("unavailable")]
        if _unavailable:
            audit.error("consistency",
                        f"final_status={st} 但 {len(_unavailable)} 个步骤的数据侧取证不可用"
                        "（DB 断言未执行，场景必须降级 not_verified）", file=rel)


def _check_coverage(doc: dict, rel: str, audit: Audit) -> None:
    """coverage_report.json：计数、比率与 id 列表必须互相自洽。

    口径：covered = 有 step 引用；not_generated = registry − covered；
    uncovered = not_generated ∪ generated_but_failed = registry − passed。
    因此 uncovered 与 covered 天然重叠（重叠部分即 failed），不能再按
    「covered + uncovered + excluded == total」求和。
    """
    total = _num(doc.get("total_apis_in_registry"))
    ids = doc.get("covered_api_ids")
    covered = _num(doc.get("covered_apis"))
    if isinstance(ids, list) and covered is not None and covered != len(ids):
        audit.error("consistency",
                    f"covered_apis={int(covered)} 与 covered_api_ids {len(ids)} 条不一致", file=rel)
    rate = _num(doc.get("coverage_rate"))
    if total and rate is not None and covered is not None:
        expected = covered / total
        if abs(expected - rate) > _RATE_TOLERANCE:
            audit.error("consistency",
                        f"coverage_rate={rate} 与 {int(covered)}/{int(total)}={expected:.4f} 不一致",
                        file=rel)
    generated = doc.get("generated_coverage") or {}
    passed_cov = doc.get("passed_coverage") or {}
    unver_cov = doc.get("unverified_coverage") or {}
    covered_ids = set(ids or [])
    gen_ids = set(generated.get("covered_api_ids") or []) if isinstance(generated, dict) else set()
    if not gen_ids:
        gen_ids = covered_ids
    pass_ids = set(passed_cov.get("covered_api_ids") or []) if isinstance(passed_cov, dict) else set()
    unver_ids = set(unver_cov.get("covered_api_ids") or []) if isinstance(unver_cov, dict) else set()
    failed_ids = set(doc.get("failed_api_ids") or [])
    if gen_ids and pass_ids - gen_ids:
        audit.error("consistency",
                    f"passed_coverage 含 {len(pass_ids - gen_ids)} 个未被 generated_coverage 覆盖的接口",
                    file=rel, evidence=", ".join(sorted(pass_ids - gen_ids)[:5]))
    if gen_ids and unver_ids - gen_ids:
        audit.error("consistency",
                    f"unverified_coverage 含 {len(unver_ids - gen_ids)} 个未覆盖接口",
                    file=rel, evidence=", ".join(sorted(unver_ids - gen_ids)[:5]))
    if pass_ids & unver_ids:
        audit.error("consistency",
                    f"passed 与 unverified 存在 {len(pass_ids & unver_ids)} 个交集接口",
                    file=rel, evidence=", ".join(sorted(pass_ids & unver_ids)[:5]))
    if failed_ids:
        if failed_ids - gen_ids:
            audit.error("consistency",
                        f"failed_api_ids 含 {len(failed_ids - gen_ids)} 个未覆盖接口", file=rel)
        if failed_ids & pass_ids:
            audit.error("consistency",
                        f"failed 与 passed 存在 {len(failed_ids & pass_ids)} 个交集接口", file=rel)
    reason = doc.get("uncovered_reason") or {}
    uncovered = doc.get("uncovered_api_ids")
    ng = set(reason.get("not_generated") or []) if isinstance(reason, dict) else set()
    gf = set(reason.get("generated_but_failed") or []) if isinstance(reason, dict) else set()
    if reason and isinstance(uncovered, list):
        if ng & gf:
            audit.error("consistency",
                        f"uncovered_reason 的 not_generated 与 generated_but_failed 存在 "
                        f"{len(ng & gf)} 个交集", file=rel)
        if set(uncovered) != (ng | gf):
            audit.error("consistency",
                        f"uncovered_api_ids({len(uncovered)}) 与 uncovered_reason 并集"
                        f"({len(ng | gf)}) 不一致", file=rel)
        if failed_ids and failed_ids != gf:
            audit.error("consistency",
                        f"failed_api_ids({len(failed_ids)}) 与 generated_but_failed"
                        f"({len(gf)}) 不一致", file=rel)
    if total and covered_ids:
        if ng and (covered_ids & ng):
            audit.error("consistency",
                        f"covered_api_ids 与 not_generated 存在 {len(covered_ids & ng)} 个交集",
                        file=rel)
        if ng and len(covered_ids) + len(ng) != total:
            audit.error("consistency",
                        f"covered({len(covered_ids)}) + not_generated({len(ng)}) != total {int(total)}",
                        file=rel)
        excluded = set(doc.get("excluded_quarantined") or [])
        if excluded and ng and (excluded - ng):
            audit.error("consistency",
                        f"excluded_quarantined 含 {len(excluded - ng)} 个不在 not_generated 内的接口",
                        file=rel)
        if excluded and (excluded & covered_ids):
            audit.error("consistency",
                        f"excluded_quarantined 与 covered_api_ids 存在 "
                        f"{len(excluded & covered_ids)} 个交集", file=rel)


def check_report_consistency(reports: list[Path], base: Path, audit: Audit) -> dict:
    """统计口径自洽性：报告里的汇总数字必须能被明细复算出来。"""
    checked = 0
    for fp in reports:
        text = _read_text(fp)
        if text is None:
            continue
        try:
            doc = json.loads(text)
        except ValueError:
            continue
        if not isinstance(doc, dict):
            continue
        rel = _rel(fp, base)
        if "total_scenarios" in doc:
            _check_aggregate(doc, rel, audit)
            checked += 1
        elif "total_apis_in_registry" in doc:
            _check_coverage(doc, rel, audit)
            checked += 1
        elif "scenario_id" in doc and isinstance(doc.get("steps"), list):
            _check_scenario_report(doc, rel, audit)
            checked += 1
    return {"checked_reports": checked}


# ── 校验 5：规则 / 断言 → 用例追溯覆盖率 ────────────────────────────

_YAML_MODULE: Any = None


def _yaml():
    """按需加载 PyYAML（runner 运行时已有依赖；缺失时本项校验跳过）。"""
    global _YAML_MODULE
    if _YAML_MODULE is None:
        try:
            import yaml as _m
            _YAML_MODULE = _m
        except ImportError:
            _YAML_MODULE = False
    return _YAML_MODULE


def _norm_api_id(raw: Any) -> str:
    """统一 api_id：去掉 `@Controller:line` 后缀，路径参数折叠为 {param}。"""
    s = str(raw or "").strip()
    if "@" in s:
        s = s.split("@", 1)[0]
    return re.sub(r"\{[^}]*\}", "{param}", s)


RULE_TAG_RE = re.compile(r"^N\d+_\d+$")


def check_rule_coverage(registry: dict | None, scenario_files: list[Path],
                        base: Path, audit: Audit) -> dict:
    """规则 / 断言 → 用例的追溯覆盖率。

    两个口径都与 api 级覆盖率互补：
    - rule_coverage：registry 声明的每条负向规则，是否真的产出了 step；
      未产出的可能是「规则不适用」被过滤，因此只作为待确认清单，不直接判错。
    - assertion_coverage：生成出来的 step 是否带断言（防"调用成功即通过"）。

    只有两种**无歧义**的缺口进入 findings/严格模式：
    ① 声明了负向规则但该接口一条负向场景都没有；② 接口有 step 但全部无断言。
    """
    yaml = _yaml()
    result: dict[str, Any] = {
        "available": bool(yaml),
        "declared_rules": 0,
        "generated_rules": 0,
        "coverage_rate": None,
        "apis_missing_negative_scenario": [],
        "apis_without_assertion": [],
        "condition_unknown_rules": [],
        "uncovered_rules": [],
        "note": "uncovered_rules 可能包含被 applicable 过滤的规则，需人工确认，不等同于缺陷",
    }
    if not registry:
        result["note"] = "缺少 registry，跳过规则追溯"
        return result
    if not yaml:
        result["note"] = "未安装 PyYAML，跳过规则追溯（不影响其余校验）"
        return result

    declared: dict[str, set[str]] = {}
    for itf in registry.get("interfaces") or []:
        api = _norm_api_id(itf.get("id") or itf.get("full_path"))
        rules = {nr.get("rule") for nr in (itf.get("negative_scenarios") or [])
                 if isinstance(nr, dict) and nr.get("rule")}
        if rules:
            declared[api] = rules

    generated: dict[str, set[str]] = {}
    neg_step_api: set[str] = set()
    step_api: set[str] = set()
    api_has_assertion: dict[str, bool] = {}
    applicability: dict[tuple[str, str], str] = {}

    for fp in scenario_files:
        try:
            doc = yaml.safe_load(_read_text(fp) or "")
        except Exception:  # noqa: BLE001 - 单个场景损坏不应中断整体审计
            continue
        if not isinstance(doc, dict):
            continue
        for step in doc.get("steps") or []:
            if not isinstance(step, dict):
                continue
            api = _norm_api_id(step.get("_api_id") or step.get("api_id"))
            if not api:
                continue
            step_api.add(api)
            tags = [t for t in (step.get("tags") or []) if isinstance(t, str)]
            codes = {t for t in tags if RULE_TAG_RE.match(t)}
            if codes:
                neg_step_api.add(api)
                generated.setdefault(api, set()).update(codes)
                for code in codes:
                    applicability[(api, code)] = str(
                        step.get("applicability") or "unknown")
            has_assertion = bool(step.get("assertions"))
            api_has_assertion[api] = api_has_assertion.get(api, False) or has_assertion

    total_declared = sum(len(v) for v in declared.values())
    total_generated = sum(len(v) for v in generated.values())
    uncovered: list[dict] = []
    condition_unknown: list[dict] = []
    missing_api: list[str] = []
    for api, rules in sorted(declared.items()):
        if api not in neg_step_api:
            missing_api.append(api)
        for code in sorted(rules - generated.get(api, set())):
            uncovered.append({"api_id": api, "rule": code,
                              "reason": "no_step_generated_or_rule_filtered"})
        for code in sorted(rules & generated.get(api, set())):
            if applicability.get((api, code)) == "condition_unknown":
                condition_unknown.append({"api_id": api, "rule": code})

    without_assertion = sorted(a for a in step_api
                               if not api_has_assertion.get(a, False))

    result.update({
        "declared_rules": total_declared,
        "generated_rules": total_generated,
        "coverage_rate": (round(total_generated / total_declared, 4)
                          if total_declared else None),
        "apis_missing_negative_scenario": missing_api[:200],
        "apis_without_assertion": without_assertion[:200],
        "condition_unknown_rules": condition_unknown[:100],
        "uncovered_rules": uncovered[:100],
    })

    if missing_api:
        audit.warn("rule-coverage",
                   f"{len(missing_api)} 个接口声明了负向规则但没有任何负向场景",
                   evidence=", ".join(missing_api[:5]))
    if without_assertion:
        audit.warn("assertion-coverage",
                   f"{len(without_assertion)} 个接口的 step 全部缺少断言",
                   evidence=", ".join(without_assertion[:5]))
    return result


# ── 产物发现 ────────────────────────────────────────────────────────

def _first_existing(candidates: list[Path]) -> Path | None:
    for c in candidates:
        if c and c.is_file():
            return c
    return None


def _discover(root: Path) -> dict:
    def rglob_first(name: str) -> Path | None:
        hits = sorted(root.rglob(name), key=lambda p: len(p.parts))
        return hits[0] if hits else None

    registry = _first_existing([root / "detector" / "api_registry.json"]) or rglob_first(
        "api_registry.json")
    exec_report = _first_existing([root / "engine" / "execution_report.json"]) or rglob_first(
        "execution_report.json")
    coverage = _first_existing([root / "engine" / "coverage_report.json"]) or rglob_first(
        "coverage_report.json")

    scenario_dirs: list[Path] = []
    java_roots: list[Path] = []
    for dirpath, dirnames, _ in os.walk(root):
        p = Path(dirpath)
        if p.name in ("all_scenarios", "scenarios"):
            scenario_dirs.append(p)
            dirnames[:] = []  # 已经命中，不再深入
            continue
        posix = p.as_posix()
        if posix.endswith("src/main/java") or posix.endswith("src/test/java"):
            java_roots.append(p)
            dirnames[:] = []
    return {"registry": registry, "execution_report": exec_report,
            "coverage_report": coverage, "scenario_dirs": scenario_dirs,
            "java_roots": java_roots}


# ── 主流程 ──────────────────────────────────────────────────────────

def run(args: argparse.Namespace) -> tuple[dict, int]:
    root = Path(args.output)
    if not root.is_dir():
        log.error("output 目录不存在: %s", root)
        return {}, 2
    repo = Path(args.repo).resolve() if args.repo else None

    found = _discover(root)
    registry_path = Path(args.registry) if args.registry else found["registry"]
    registry = None
    if registry_path and registry_path.is_file():
        try:
            registry = json.loads(registry_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            log.warning("读取 registry 失败: %s", exc)

    scenario_dirs = [Path(p) for p in args.scenario_dir.split(",")] \
        if args.scenario_dir else found["scenario_dirs"]
    java_roots = [Path(args.codegen_dir)] if args.codegen_dir else found["java_roots"]

    audit = Audit()
    java_files = list(_iter_files(java_roots, (".java",)))
    yaml_files = list(_iter_files(scenario_dirs, (".yaml", ".yml")))
    text_files = list(_iter_files([root], SCAN_SUFFIXES))
    text_files = [p for p in text_files if p.name != "artifact_audit.json"]

    check_placeholders(java_files, yaml_files, text_files, root, audit)
    check_references(registry, repo, text_files, root, audit)

    reports = [p for p in text_files if p.suffix.lower() == ".json"
               and p.name != "artifact_audit.json"]
    check_reports(reports, args.mode, root, audit)
    consistency = check_report_consistency(reports, root, audit)
    rule_cov = check_rule_coverage(registry, yaml_files, root, audit)

    audit.stats.update({
        "java_files": len(java_files),
        "yaml_files": len(yaml_files),
        "text_files": len(text_files),
        "json_reports": len(reports),
        "registry_interfaces": len((registry or {}).get("interfaces") or []),
    })

    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": args.mode,
        "strict": bool(args.strict),
        "repo_root": str(repo) if repo else "",
        "registry": str(registry_path) if registry_path else "",
        "scanned": audit.stats,
        "summary": {
            "errors": len(audit.errors),
            "warnings": len(audit.warnings),
            "by_check": _count_by_check(audit.findings),
        },
        "rule_coverage": rule_cov,
        "report_consistency": consistency,
        "findings": audit.findings,
    }
    out_path = Path(args.audit_output) if args.audit_output else root / "artifact_audit.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    ok = not audit.errors
    head = "OK" if ok else "FAIL"
    rc_txt = ""
    if rule_cov.get("coverage_rate") is not None:
        rc_txt = f" | rules={rule_cov['generated_rules']}/{rule_cov['declared_rules']}"
    print(f"{head}: artifacts {'passed' if ok else 'blocked'} ({args.mode} mode)"
          f" | java={len(java_files)} yaml={len(yaml_files)}"
          f" | refs={audit.stats.get('registry_refs', 0)}"
          f"{rc_txt}"
          f" | errors={len(audit.errors)} warnings={len(audit.warnings)}")
    for item in (audit.errors + audit.warnings)[:20]:
        loc = item.get("file", "")
        if item.get("line"):
            loc += f":{item['line']}"
        print(f"  [{item['severity']}] {item['check']} | {loc} | {item['message']}"
              + (f" | {item.get('evidence', '')}" if item.get("evidence") else ""))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))

    rc = 0
    if args.strict and audit.errors:
        rc = 3
    if args.strict_rule_coverage and (
            rule_cov.get("apis_missing_negative_scenario")
            or rule_cov.get("apis_without_assertion")):
        rc = 3
    return result, rc


def _count_by_check(findings: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for f in findings:
        key = f"{f['check']}:{f['severity']}"
        counts[key] = counts.get(key, 0) + 1
    return counts


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="产出物内容真实性门禁（只读、零依赖）")
    ap.add_argument("--output", required=True, help="流水线产物根目录（用于自动发现与落盘）")
    ap.add_argument("--repo", default=None, help="被测源码仓库根（校验引用路径真实性）")
    ap.add_argument("--registry", default=None, help="api_registry.json（默认自动发现）")
    ap.add_argument("--codegen-dir", default=None, help="生成代码根（默认自动发现 src/*/java）")
    ap.add_argument("--scenario-dir", default=None,
                    help="场景目录，多个用逗号分隔（默认自动发现 all_scenarios / scenarios）")
    ap.add_argument("--mode", default="full",
                    choices=["full", "functional", "change_driven"])
    ap.add_argument("--audit-output", default=None, help="artifact_audit.json 落盘路径")
    ap.add_argument("--strict", dest="strict", action="store_true", default=True,
                    help="L1：存在 error 时返回 3（默认开启，与 orchestrator 口径一致）")
    ap.add_argument("--no-strict", dest="strict", action="store_false",
                    help="降级：只写 artifact_audit.json 告警，不阻断流水线")
    ap.add_argument("--strict-rule-coverage", action="store_true",
                    help="规则/断言追溯存在缺口时返回 3（默认只告警）")
    ap.add_argument("--json", action="store_true", help="stdout 输出完整 JSON")
    args = ap.parse_args()
    _, rc = run(args)
    return rc


if __name__ == "__main__":
    sys.exit(main())
