#!/usr/bin/env python3
"""api-test-pipeline orchestrator - entry point for all 3 scenarios.

Pipeline modes:
  change_driven:  git repo + branch -> git diff -> detector -> analyzer ->
                  modeler + neg_modeler -> runner -> reports
  functional:     git repo + user_stories -> detector -> analyzer ->
                  modeler(functional_binding) + neg_modeler -> runner -> reports
  full:           git repo -> detector -> analyzer -> modeler(odg_topology)
                  + neg_modeler -> runner -> reports

Runner modes:
  engine    Python requests smoke test runner (default)
  codegen   Generate Java + TestNG project

Examples:
  python orchestrator.py --pipeline change_driven --repo F:\\git\\api --branch feature/x --runner engine
  python orchestrator.py --pipeline functional --repo F:\\git\\api --user-stories stories.yaml
  python orchestrator.py --pipeline full --repo F:\\git\\api --runner codegen --codegen-output ./gen
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("pipeline")


SCRIPT_DIR = Path(__file__).resolve().parent
API_ROOT = SCRIPT_DIR.parent.parent
# 单个子进程阶段的超时（秒）：建模/执行阶段最重，给足余量但不无限等待
_SUBPROCESS_TIMEOUT_S = 600
# B1：modeler 早已存在的覆盖率缺口模板（此前全仓无渲染方，接线后不再闲置）
COVERAGE_GAP_TEMPLATE = (API_ROOT / "api-scenario-modeler" / "templates"
                         / "coverage_gap.markdown.tpl")

# 环境就绪检查（项目开始前）：bootstrap 位于 api-test-pipeline/（编排层）。
# P1-9：不再在模块导入时做全量探测；改为解析参数后按所选模式/阶段检查依赖，
# 避免 codegen 模式被无关的 HTTP/DB 依赖阻断。
PIPELINE_ROOT = SCRIPT_DIR.parent  # api-test-pipeline
sys.path.insert(0, str(PIPELINE_ROOT))
try:
    from bootstrap import ensure_deps  # noqa: E402
except ImportError:
    ensure_deps = None  # 延迟到 _ensure_environment 报错

# 与 detector/analyzer 共用的统计规则（Wilson 下界）
# T3：单一事实源——实现只在 detector/flow_rules.py，这里不再内联复制一份算法，
# 以免两处公式漂移后统计口径不一致；缺失时显式抛错而不是静默使用另一份实现。
try:
    sys.path.insert(0, str(API_ROOT / "api-interface-detector" / "scripts"))
    from flow_rules import wilson_lower_bound  # noqa: E402
except ImportError as _wilson_exc:  # pragma: no cover - 仅在目录结构被破坏时触发
    log.error("无法导入 flow_rules.wilson_lower_bound（单一事实源）: %s", _wilson_exc)

    def wilson_lower_bound(successes: int, attempts: int, z: float = 1.96) -> float:
        raise RuntimeError(
            "flow_rules 缺失：wilson_lower_bound 仅保留 api-interface-detector/scripts/flow_rules.py 一处实现"
        )


def _run(cmd: list[str], cwd: str | None = None) -> tuple[int, str]:
    log.info("  $ %s", " ".join(cmd))
    try:
        result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                                timeout=_SUBPROCESS_TIMEOUT_S)
        if result.stdout.strip():
            for line in result.stdout.strip().splitlines()[-10:]:
                log.info("    %s", line)
        if result.returncode != 0 and result.stderr.strip():
            for line in result.stderr.strip().splitlines()[-5:]:
                log.warning("    ERR: %s", line)
        return result.returncode, result.stdout + result.stderr
    except subprocess.TimeoutExpired:
        log.error("  timeout")
        return -1, "timeout"
    except FileNotFoundError:
        log.error("  command not found: %s", cmd[0])
        return -2, "not found"


def _ensure_environment(args: argparse.Namespace) -> bool:
    """P1-9：按所选模式/阶段检查依赖，而非固定要求 HTTP+DB。

    - engine 执行器才需要 requests/jsonschema；
    - 只有显式传 --db-config 才需要数据库驱动；
    - codegen 模式只需要核心依赖 + yaml/jinja2。
    """
    if ensure_deps is None:
        log.error("bootstrap 缺失，无法校验依赖；请确认 api-test-pipeline 包含 bootstrap.py")
        return False
    require_http = args.runner == "engine"
    require_db = bool(args.db_config)
    ok = ensure_deps(require_http=require_http, require_db=require_db,
                     optional=["tree_sitter", "tree_sitter_java"],
                     auto_install=not args.no_auto_install)
    if not ok:
        log.error("环境就绪检查未通过（auto_install=%s），请安装缺失依赖后重试",
                  not args.no_auto_install)
    return ok


def _git_verify_branch(repo_path: str, branch: str, allow_checkout: bool) -> bool:
    """P1-7：默认只读校验分支，不做 fetch/checkout/pull。

    CI 应使用调用方已检出的不可变 commit；只有显式 --allow-checkout 才切换分支。
    分支不符时默认失败，避免分析到错误代码。
    """
    try:
        r = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=repo_path,
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            log.error("  not a git repo: %s", repo_path)
            return False
        cur = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_path,
                             capture_output=True, text=True, timeout=10).stdout.strip()
        if cur == branch:
            log.info("  current branch: %s (read-only)", cur)
            return True
        if not allow_checkout:
            log.error("  当前分支 '%s' 与期望分支 '%s' 不一致；"
                      "默认只读分析，不自动 checkout（可用 --allow-checkout 显式切换）",
                      cur, branch)
            return False
        log.warning("  --allow-checkout: 切换分支 %s -> %s", cur, branch)
        local = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", "refs/heads/" + branch],
            cwd=repo_path, capture_output=True, timeout=10,
        )
        if local.returncode == 0:
            rc, _ = _run(["git", "checkout", branch], cwd=repo_path)
        else:
            rc, _ = _run(["git", "checkout", "-b", branch, "origin/" + branch], cwd=repo_path)
        return rc == 0
    except Exception as e:
        log.error("  git failed: %s", e)
        return False


def _git_rev(repo_path: str, ref: str) -> str | None:
    try:
        r = subprocess.run(["git", "rev-parse", ref], cwd=repo_path,
                           capture_output=True, text=True, timeout=15)
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None
    except (OSError, subprocess.SubprocessError):
        return None


def _git_merge_base(repo_path: str, base: str, head: str) -> str | None:
    """M2：求 merge-base sha（三点 range 的真实基准）。"""
    try:
        r = subprocess.run(["git", "merge-base", base, head], cwd=repo_path,
                           capture_output=True, text=True, timeout=15)
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None
    except (OSError, subprocess.SubprocessError):
        return None


def _code_version(repo_path: str | None, git_diff: str | None, branch: str | None) -> str:
    """M2：代码版本指纹（HEAD sha + 变更范围基准 sha）。

    仅取分支名/range 字符串时，同一分支产生新提交后指纹不变，checkpoint 仍会复用
    旧 registry/odg。非 git 仓库或解析失败时返回空串，保持原有行为。
    """
    if not repo_path or not os.path.isdir(repo_path):
        return ""
    head = _git_rev(repo_path, "HEAD") or ""
    base = ""
    ref_range = git_diff or ""
    if "..." in ref_range:
        base = _git_merge_base(repo_path, ref_range.split("...", 1)[0] or "HEAD", "HEAD") or ""
    elif ".." in ref_range:
        base = _git_rev(repo_path, ref_range.split("..", 1)[0] or "HEAD") or ""
    elif branch:
        base = _git_merge_base(repo_path, branch, "HEAD") or ""
    return f"{head}|{base}"


def _git_base_head(repo_path: str, branch: str | None, git_diff: str | None) -> dict:
    """记录 base/head SHA，便于复现与审计。"""
    info: dict[str, Any] = {"base_sha": None, "head_sha": None, "branch": branch,
                            "git_diff": git_diff}
    if git_diff and ("..." in git_diff or ".." in git_diff):
        sep = "..." if "..." in git_diff else ".."
        base, head = git_diff.split(sep, 1)
        info["base_sha"] = _git_rev(repo_path, base or "HEAD")
        info["head_sha"] = _git_rev(repo_path, head or "HEAD")
    else:
        info["head_sha"] = _git_rev(repo_path, branch or "HEAD")
    return info


def _git_diff_range(repo_path: str, branch: str) -> str | None:
    for main_branch in ("main", "master"):
        r = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", "refs/heads/" + main_branch],
            cwd=repo_path, capture_output=True, timeout=10,
        )
        if r.returncode == 0:
            return main_branch + "..." + branch
    return None


def _detector_focus_for(pipeline: str, focus: str | None) -> str | None:
    """change_driven 下 detector 必须全量扫描；--focus 只交给 analyzer 做影响选择。"""
    return None if pipeline == "change_driven" else focus


def step_detector(repo_path: str, focus: str | None, out_dir: Path,
                  frontend: str | None = None,
                  no_business_knowledge: bool = False,
                  no_implicit_constraints: bool = False,
                  no_request_constraints: bool = False) -> bool:
    log.info("=== Step 1: api-interface-detector ===")
    d = out_dir / "detector"
    d.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(API_ROOT / "api-interface-detector" / "scripts" / "detector.py"),
           "--backend", repo_path, "--output", str(d)]
    if focus:
        cmd += ["--focus", focus]
    if frontend:
        # P1-2: 前端交叉验证（axios/fetch 调用链），透传 detector --frontend
        cmd += ["--frontend", frontend]
    # P0：默认自动发现输出目录下 business_knowledge.json（存在即合并，无文件则字节级不变）
    if no_business_knowledge:
        cmd += ["--no-business-knowledge"]
    if no_implicit_constraints:
        cmd += ["--no-implicit-constraints"]
    # D1：请求侧约束驱动取值（默认接线；--no-request-constraints 关闭）
    if not no_request_constraints:
        cmd.append("--request-constraints")
    # 上一次运行产生的 feedback.json 若存在，直接回灌剪枝/晋升
    fb = out_dir / "feedback" / "feedback.json"
    if fb.is_file():
        cmd += ["--feedback", str(fb)]
        log.info("  detector feedback: %s", fb)
    rc, _ = _run(cmd)
    return rc == 0


def step_analyzer(registry_path: Path, git_diff: str | None, repo_path: str | None,
                  out_dir: Path, pipeline_mode: str = "full",
                  git_diff_policy: str = "fail",
                  focus: str | None = None,
                  change_context: str | None = None) -> bool:
    log.info("=== Step 2: api-impact-analyzer ===")
    d = out_dir / "analyzer"
    d.mkdir(parents=True, exist_ok=True)
    mode = "change_driven" if pipeline_mode == "change_driven" else "full"
    cmd = [sys.executable, str(API_ROOT / "api-impact-analyzer" / "scripts" / "analyzer.py"),
           "--registry", str(registry_path), "--output", str(d),
           "--pipeline-mode", mode, "--git-diff-policy", git_diff_policy]
    if change_context:
        # structured 模式：已有的 change_context.json，跳过内部 git diff 解析
        cmd += ["--change-context", change_context]
    if git_diff:
        cmd += ["--git-diff", git_diff]
    if repo_path:
        cmd += ["--repo-path", repo_path]
    if focus:
        # change_driven 下 --focus 只过滤 changed_files，不缩小 registry
        cmd += ["--focus", focus]
    rc, _ = _run(cmd)
    return rc == 0


def step_governance(odg_path: Path, out_dir: Path) -> None:
    """链路证据治理指标（默认报告模式，不阻断）。--strict 需显式开启。"""
    log.info("=== Step 2b: governance_metrics（报告模式，不阻断）===")
    if not odg_path.is_file():
        log.warning("  odg.json 不存在 -> skip governance")
        return
    gov_out = out_dir / "analyzer" / "governance_metrics.json"
    cmd = [sys.executable,
           str(API_ROOT / "api-impact-analyzer" / "scripts" / "governance_metrics.py"),
           "--odg", str(odg_path), "--out", str(gov_out)]
    rc, _ = _run(cmd)
    log.info("  governance_metrics: %s", "OK" if rc == 0 else "WARN (rc=%s, 不阻断)" % rc)


def step_modeler(registry_path: Path, odg_path: Path, cc_path: Path | None,
                 user_stories: str | None, strategy: str, out_dir: Path,
                 flow_chains: str | None = None, flow_publish: str = "draft",
                 samples: str | None = None, flow_data: str | None = None,
                 flow_db: str | None = None, trial_env: str | None = None,
                 implicit_rules: bool = False,
                 flow_target: str | None = None,
                 fk_needs_input: bool = False,
                 diff_report: str | None = None,
                 strict_redlines: bool = True,
                 strict_functional_binding: bool = False,
                 pairwise_use_covertable: bool = False) -> bool:
    log.info("=== Step 3: api-scenario-modeler ===")
    d = out_dir / "modeler"
    d.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(API_ROOT / "api-scenario-modeler" / "scripts" / "modeler.py"),
           "--registry", str(registry_path), "--odg", str(odg_path),
           "--strategy", strategy, "--output", str(d)]
    if cc_path and cc_path.is_file():
        cmd += ["--change-context", str(cc_path)]
    # A3：R9 Breaking Change 感知 —— 把 analyzer 产出的 diff_report 传给 modeler
    if diff_report and Path(diff_report).is_file():
        cmd += ["--diff-report", diff_report]
    if user_stories:
        cmd += ["--user-stories", user_stories]
    # P1-1：把 flow 资产与发布策略接入主流水线，让已确认链真正进入主回归
    if flow_chains:
        cmd += ["--flow-chains", flow_chains]
    cmd += ["--flow-publish", flow_publish]
    if samples:
        cmd += ["--samples", samples]
    if flow_data:
        cmd += ["--flow-data", flow_data]
    if flow_db:
        cmd += ["--flow-db", flow_db]
    # M1：目标接口反推依赖链（默认关闭；仅显式传入时生成 scenarios/flow/）
    if flow_target:
        cmd += ["--flow-target", flow_target]
    if trial_env:
        cmd += ["--trial-env", trial_env]
    # D6/D8：外键无证据可解析时改走 needs_input 门控（默认关闭，开启会阻断相应步骤）
    if fk_needs_input:
        cmd.append("--fk-needs-input")
    # A3：用 registry 隐式约束修正断言（默认开启，--no-implicit-rules 关闭）
    if not implicit_rules:
        cmd.append("--no-implicit-rules")
    # R12：质量红线严格模式（默认关闭，命中一票否决项才让 modeler 返回 3）
    # R12：默认严格；降级口必须显式下发 --no-strict-redlines，否则 modeler 侧默认也是严格
    cmd.append("--strict-redlines" if strict_redlines else "--no-strict-redlines")
    if strict_functional_binding:
        cmd.append("--strict-functional-binding")
    if pairwise_use_covertable:
        cmd.append("--pairwise-use-covertable")
    rc, _ = _run(cmd)
    return rc == 0


def step_neg_modeler(registry_path: Path, odg_path: Path, cc_path: Path | None, out_dir: Path,
                     business_state_rules: str | None = None) -> bool:
    log.info("=== Step 4: api-negative-scenario-modeler ===")
    d = out_dir / "neg_modeler"
    d.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(API_ROOT / "api-negative-scenario-modeler" / "scripts" / "neg_modeler.py"),
           "--registry", str(registry_path), "--odg", str(odg_path), "--output", str(d)]
    if cc_path and cc_path.is_file():
        cmd += ["--change-context", str(cc_path)]
    # 业务状态机反例（可选声明式规则；不传则行为完全不变）
    if business_state_rules:
        cmd += ["--business-state-rules", business_state_rules]
    rc, _ = _run(cmd)
    return rc == 0


def _collect_scenario_dirs(*dirs: Path) -> list[Path]:
    result = []
    for d in dirs:
        sub = d / "scenarios"
        if sub.is_dir():
            result.append(sub)
    return result


def _merge_scenarios_safe(scenario_dirs: list[Path], merged_dir: Path,
                          allow_duplicate_content: bool = False) -> dict:
    """P0-3 修复: 安全合并场景 YAML，检测 basename 冲突并产出对账表。

    规则:
      - basename 唯一 → 直接复制
      - basename 相同，内容 hash 相同 → 去重（仅保留一份），记 dedup
      - basename 相同，内容 hash 不同 → 冲突，记 conflict；fail fast 除非 allow_duplicate_content=True
      - 返回对账: discovered, deduped, conflicts, copied
    """
    import hashlib

    merged_dir.mkdir(parents=True, exist_ok=True)
    # basename -> list of (src_path, content_hash)
    name_registry: dict[str, list[tuple[str, str]]] = {}
    discovered = 0

    for sd in scenario_dirs:
        for root, _, files in os.walk(sd):
            for f in files:
                # 下划线前缀是索引/片段（functional/_story_index.yaml 等），不参与场景合并
                if f.startswith("_") or not f.endswith((".yaml", ".yml")):
                    continue
                discovered += 1
                src = os.path.join(root, f)
                try:
                    with open(src, "rb") as fh:
                        content_hash = hashlib.sha256(fh.read()).hexdigest()
                except OSError:
                    content_hash = "unreadable"
                name_registry.setdefault(f, []).append((src, content_hash))

    copied = 0
    deduped = 0
    conflicts: list[dict] = []

    for basename, entries in name_registry.items():
        if len(entries) == 1:
            src, _h = entries[0]
            shutil.copy2(src, merged_dir / basename)
            copied += 1
            continue
        # 多个同名文件 → 检查内容 hash
        hashes = {h for _s, h in entries}
        if len(hashes) == 1:
            # 全部相同 → 去重，只拷一份
            src, _h = entries[0]
            shutil.copy2(src, merged_dir / basename)
            copied += 1
            deduped += len(entries) - 1
            log.info("  场景去重: %s 有 %d 份相同内容，保留 1 份", basename, len(entries))
        else:
            # 不同内容 → 冲突
            conflict_info = {
                "basename": basename,
                "entries": [{"src": s, "hash": h[:12]} for s, h in entries],
            }
            conflicts.append(conflict_info)
            log.error("  场景同名冲突: %s —— %d 份不同内容", basename, len(entries))
            for ci in conflict_info["entries"]:
                log.error("    -> %s (sha256=%s...)", ci["src"], ci["hash"])

    # 对账表
    audit = {
        "discovered": discovered,
        "copied": copied,
        "deduped": deduped,
        "conflicts": conflicts,
        "conflict_count": len(conflicts),
    }
    if conflicts and not allow_duplicate_content:
        log.error("  场景合并失败: %d 个 basename 冲突 —— 输入 %d 条，冲突 %d，去重 %d，成功 %d",
                  len(conflicts), discovered, len(conflicts), deduped, copied)
        return audit  # caller 检查 conflict_count 决定是否 fail
    log.info("  场景合并对账: 发现 %d，复制 %d，去重 %d，冲突 %d",
             discovered, copied, deduped, len(conflicts))
    return audit


def _has_yaml(root: Path) -> bool:
    """目录下是否存在场景 yaml（用于 --from-step 复用产物校验）。"""
    if not root.is_dir():
        return False
    # `_` 前缀是索引/片段（functional/_story_index.yaml 等），不算可执行场景；
    # 否则「全部 story 未匹配」时只剩索引文件，会绕过「空场景目录必须阻断」。
    return any(p.is_file() and not p.name.startswith("_")
               for pat in ("*.yaml", "*.yml") for p in root.rglob(pat))


# A2：checkpoint 指纹（对齐 workflow.yaml checkpoint_policy.fingerprint_fields）。
# 旧实现只判「产物文件是否存在」，配置变化后仍复用旧产物，等于拿旧配置的产物跑新配置。
CHECKPOINT_FILE = "checkpoint.json"
_FINGERPRINT_FIELDS = [
    "backend_path", "frontend_path", "pipeline_mode", "git_diff_range",
    "change_context_path", "focus_files", "user_stories", "flow_chains",
    "runner_mode", "framework", "strict_redlines",
]


def config_fingerprint(args) -> str:
    """按 checkpoint_policy.fingerprint_fields 计算配置指纹（sha256）。"""
    payload = {
        "backend_path": os.path.abspath(args.repo_path) if args.repo_path else "",
        "frontend_path": args.frontend or "",
        "pipeline_mode": args.pipeline,
        "git_diff_range": args.branch or args.git_diff or "",
        "change_context_path": args.change_context or "",
        "focus_files": args.focus or "",
        "user_stories": args.user_stories or "",
        "flow_chains": args.flow_chains or "",
        "runner_mode": args.runner,
        "framework": args.codegen_framework or "",
        "strict_redlines": bool(getattr(args, "strict_redlines", True)),
        # M2：纳入代码版本（HEAD/merge-base sha），同一分支的新提交也必须让指纹变化
        "code_version": _code_version(args.repo_path,
                                      args.git_diff or args.branch,
                                      args.branch),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def load_checkpoint(out_dir: Path) -> dict:
    path = out_dir / CHECKPOINT_FILE
    if not path.is_file():
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_checkpoint(out_dir: Path, fingerprint: str, stages: dict[str, bool]) -> None:
    """写入/合并 checkpoint：记录配置指纹与各阶段完成情况。

    stages 中值为 None 的键保留历史值，便于分阶段增量写入。
    """
    merged = dict(load_checkpoint(out_dir).get("stages") or {})
    for name, ok in stages.items():
        if ok is not None:
            merged[name] = bool(ok)
    payload = {
        "schema_version": "1.0",
        "fingerprint": fingerprint,
        "fingerprint_fields": _FINGERPRINT_FIELDS,
        "stages": merged,
        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    with open(out_dir / CHECKPOINT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def _load_predict_focus(out_dir: Path) -> list[str]:
    """N18：读取上一轮 engine 报告的 focused_interfaces（高风险接口）。"""
    er = out_dir / "engine" / "execution_report.json"
    if not er.is_file():
        return []
    try:
        with open(er, encoding="utf-8") as f:
            report = json.load(f)
        predict = report.get("predict_report") or {}
        return [x for x in (predict.get("focused_interfaces") or []) if x]
    except (OSError, ValueError):
        return []


def _artifact_paths(path: Path) -> list[Path]:
    """产物文件清单：文件返回自身，目录返回其下所有 yaml/yml/json/md 产物。"""
    if path.is_file():
        return [path]
    if path.is_dir():
        paths: list[Path] = []
        for pat in ("*.yaml", "*.yml", "*.json", "*.md"):
            paths.extend(p for p in path.rglob(pat) if p.is_file())
        return sorted(paths)
    return []


def _newest_mtime_ns(path: Path) -> int | None:
    """产物最新时间戳（纳秒）：文件取自身，目录取内含产物的最大值。"""
    return max((p.stat().st_mtime_ns for p in _artifact_paths(path)), default=None)


def _manifest_digest(path: Path) -> str | None:
    """产物清单指纹：相对路径 + 内容 sha1 的聚合摘要。

    只看 mtime 无法识别「内容变了但时间戳被复制/还原」的情况，这里改用内容指纹。
    """
    paths = _artifact_paths(path)
    if not paths:
        return None
    base = path if path.is_dir() else path.parent
    h = hashlib.sha1()
    for p in paths:
        try:
            rel = str(p.relative_to(base))
            digest = hashlib.sha1(p.read_bytes()).hexdigest()
        except OSError:
            continue
        h.update(f"{rel}|{digest}\n".encode("utf-8"))
    return h.hexdigest()


def _check_freshness(stage: str, consumer: Path, producer: Path,
                     prev_record: dict | None = None,
                     consumer_regenerated: bool = False) -> dict:
    """E1 产物新鲜度：消费方产物不得早于上游产物（防用旧产物跑分析）。

    T4：由「秒级 mtime + 1e-6 硬编码容差」升级为
      1) 纳秒级整数比较，不再需要容差；
      2) 叠加产物清单 digest —— 上一轮记录里同一 stage 的上游 digest 若与当前不同，
         说明上游内容已变化（即便 mtime 被复制/重置），同样判为不新鲜。

    N1：digest 比对只对「复用/跳过消费方」有意义。消费方本轮已重新生成时，
    它消费的就是当前上游产物，即便上游 digest 与上一轮不同也必须判为新（否则
    「上游真实变更 + 下游已重建」的正常二次流水线会被误杀成 stale）。
    """
    c_ns = _newest_mtime_ns(consumer)
    p_ns = _newest_mtime_ns(producer)
    p_digest = _manifest_digest(producer)
    record: dict[str, Any] = {
        "stage": stage,
        "consumer": str(consumer),
        "producer": str(producer),
        "fresh": None,
        "producer_digest": p_digest,
    }
    if c_ns is None or p_ns is None:
        record["reason"] = "产物缺失，跳过新鲜度比对"
        return record
    record["fresh"] = c_ns >= p_ns
    record["consumer_mtime"] = dt.datetime.fromtimestamp(
        c_ns / 1e9, dt.timezone.utc).isoformat()
    record["producer_mtime"] = dt.datetime.fromtimestamp(
        p_ns / 1e9, dt.timezone.utc).isoformat()
    if not record["fresh"]:
        record["reason"] = "消费方产物早于上游产物（疑似用旧产物跑分析）"
        return record
    if consumer_regenerated:
        record["consumer_regenerated"] = True
        record["reason"] = "消费方本轮已重建，digest 比对不适用"
        return record
    prev_digest = (prev_record or {}).get("producer_digest")
    if prev_digest and p_digest and prev_digest != p_digest:
        record["fresh"] = False
        record["reason"] = "上游产物内容已变化（清单 digest 不一致），消费方需重建"
    return record


def _write_freshness(out_dir: Path, records: list[dict]) -> None:
    with open(out_dir / "artifact_freshness.json", "w", encoding="utf-8") as f:
        json.dump({"records": records,
                   "passed": all(r.get("fresh") is not False for r in records)},
                  f, ensure_ascii=False, indent=2)


def _apply_predict_focus(cc_path: Path, focus: list[str], out_dir: Path) -> Path:
    """N18：把高风险接口并入 change_context.api_references（排在前面 → 优先生成）。

    只在 change_driven 模式生效，避免 full/functional 被风险分收窄覆盖面。
    """
    if not focus or not (cc_path and cc_path.is_file()):
        return cc_path
    try:
        with open(cc_path, encoding="utf-8") as f:
            cc = json.load(f) or {}
    except (OSError, ValueError):
        return cc_path
    merged_refs = list(dict.fromkeys(focus + [r for r in (cc.get("api_references") or []) if r]))
    cc["api_references"] = merged_refs
    cc["predict_focus"] = {"applied": True, "count": len(focus)}
    merged_path = out_dir / "analyzer" / "change_context_predict.json"
    with open(merged_path, "w", encoding="utf-8") as f:
        json.dump(cc, f, ensure_ascii=False, indent=2)
    (out_dir / "engine").mkdir(parents=True, exist_ok=True)
    with open(out_dir / "engine" / "predict_focus_applied.json", "w", encoding="utf-8") as f:
        json.dump({"applied": True, "interfaces": merged_refs}, f, ensure_ascii=False, indent=2)
    return merged_path


def _change_scope_is_empty(cc_path: Path | None) -> bool:
    """change_driven 下是否确实没有需要测试的变更接口。

    只有 change_context.api_references 为空（无变更 / 变更未命中接口）才允许
    零场景通过；无法读取或存在接口引用时必须按生成失败处理，避免假绿灯。
    """
    if not cc_path or not Path(cc_path).is_file():
        return False
    try:
        with open(cc_path, encoding="utf-8") as f:
            cc = json.load(f) or {}
    except (OSError, ValueError):
        return False
    return not (cc.get("api_references") or [])


def _engine_failures_are_quality_only(engine_dir: Path) -> bool:
    """rc=1 是否仅由 not_verified（弱断言/零有效断言）导致。

    报告质量不阻断主流程：无 failed/defect 场景时，把 rc=1 降级为质量告警，
    由 gate_decision.quality 记录；真实缺陷/失败仍阻断。
    """
    report = engine_dir / "execution_report.json"
    if not report.is_file():
        return False
    try:
        rep = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if rep.get("failed_scenarios") or rep.get("defect_scenarios"):
        return False
    # R1：清洗失败是运行时结论，不能被「仅质量告警」降级吞掉
    if rep.get("cleanup_failed_scenarios"):
        return False
    statuses = [(r.get("status") or r.get("final_status"))
                for r in rep.get("scenarios") or []]
    return any(s == "not_verified" for s in statuses) or bool(
        rep.get("not_verified_scenarios"))


def step_diff_probe(out_dir: Path, registry_path: Path, change_context_path: Path,
                    repo_path: str | None, diff_range: str | None,
                    max_probes: int) -> Path | None:
    """K4（可选）：针对本次 diff 波及接口生成一次性变异探针（失败不阻断）。"""
    log.info("=== Step 4b: diff_probe (Meta JiT 变更探针) ===")
    d = out_dir / "diff_probe"
    d.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(API_ROOT / "api-scenario-runner" / "scripts" / "diff_probe.py"),
           "--change-context", str(change_context_path),
           "--registry", str(registry_path),
           "--output", str(d),
           "--max-probes", str(max_probes)]
    if repo_path:
        cmd += ["--repo", str(repo_path)]
    if diff_range:
        cmd += ["--diff-range", str(diff_range)]
    rc, _ = _run(cmd)
    if rc != 0:
        log.warning("  K4 diff_probe 生成失败（rc=%s，不阻断）", rc)
        return None
    return d


def step_diff_probe_summary(dp_dir: Path, runner_out: Path | None) -> None:
    """K4：探针执行后统计强捕获与丢弃（只读，失败不阻断）。"""
    plan = dp_dir / "diff_probe_plan.json"
    report = (runner_out or Path()) / "execution_report.json"
    if not plan.is_file() or not report.is_file():
        return
    cmd = [sys.executable, str(API_ROOT / "api-scenario-runner" / "scripts" / "diff_probe.py"),
           "--summarize", "--plan", str(plan),
           "--execution-report", str(report),
           "--output", str(dp_dir)]
    _run(cmd)


def step_engine_runner(scenario_dirs: list[Path], base_url: str, db_config: str | None,
                       out_dir: Path, registry_path: Path | None = None,
                       allow_empty: bool = False,
                       allow_schema_fail: bool = False,
                       allow_weak_assertions: bool = False,
                       bug_regression: bool = False,
                       confirmed_bugs: str | None = None,
                       inspection_manifest: str | None = None,
                       min_interval_ms: int = 0,
                       jitter_ms: int = 0,
                       lock_output: bool = False,
                       strict_observations: bool = False,
                       strict_preflight: bool = False,
                       data_provenance: bool = False,
                       allow_unanchored_db_asserts: bool = False,
                       allow_cleanup_failure: bool = False) -> tuple[bool, Path]:
    log.info("=== Step 5a: engine_runner (Python requests) ===")
    d = out_dir / "engine"
    d.mkdir(parents=True, exist_ok=True)
    # P0-2.3 修复: 空场景目录需区分原因，不可一律视为成功跳过。
    # 仅当调用方确认“变更范围内没有接口”时才允许空集通过；
    # 其余情况（生成失败、全部被过滤、产物丢失）一律阻断。
    if not scenario_dirs:
        if allow_empty:
            log.warning("  no scenario dirs —— 变更范围内无接口，视为无需测试")
            return True, d
        log.error("  no scenario dirs —— 模型生成失败或全部被过滤，阻断流水线")
        return False, d

    merged = d / "all_scenarios"
    if merged.is_dir():
        shutil.rmtree(merged)
    # P0-3 修复: 使用安全合并，检测 basename 冲突，产出对账表
    merge_audit = _merge_scenarios_safe(scenario_dirs, merged)
    (d / "merge_audit.json").write_text(
        json.dumps(merge_audit, ensure_ascii=False, indent=2), encoding="utf-8")
    if merge_audit.get("conflict_count", 0) > 0:
        log.error("  场景合并有 %d 个 basename 冲突 —— 阻断执行（详见 merge_audit.json）",
                  merge_audit["conflict_count"])
        return False, d

    base_cmd = [sys.executable, str(API_ROOT / "api-scenario-runner" / "scripts" / "engine_runner.py"),
                str(merged), "--base-url", base_url]
    if registry_path and registry_path.is_file():
        base_cmd += ["--registry", str(registry_path)]
    if db_config and os.path.isfile(db_config):
        base_cmd += ["--db-config", db_config]
    # P1-3：接线失败治理状态机。不传 --state-path 时 runner 内 tracker 为 None，
    # N1 失败六分类与 N2 状态机（quarantine/detect_surefire/趋势）将不会启用。
    state_path = str(d / "failure_state.json")
    base_cmd += ["--state-path", state_path]

    # 默认开启 + 失败无感（方案原则 2）：接线以下正向能力，均不阻断流水线。
    # N20 先桩后真：结构自检未通过的场景跳过实连，避免用例结构错被误判为业务缺陷。
    # N24 报告时间戳留档：历史报告不被新 run 覆盖。
    # N18 预测风险分：Predictor 对缺失 state/history 容错（os.path.exists + try/except）。
    # N14 用例演进闭环：产出候选报告，engine_runner 内已 try/except 包裹不影响主流程。
    base_cmd += ["--hermetic-check",
                 "--report-basename", "execution_report",
                 "--predict-state", state_path,
                 "--predict-history", str(d / "run_history.jsonl"),
                 "--evolution", "--evolution-state", str(d / "evolution.yaml")]
    # N29 逃生口：显式开启时弱断言（仅 status_code）按 verified 记账，默认严格
    if allow_weak_assertions:
        base_cmd.append("--allow-weak-assertions")
    # K2：缺陷反哺回归用例（默认关闭，需人工确认清单）
    if bug_regression:
        base_cmd.append("--bug-regression")
        if confirmed_bugs:
            base_cmd += ["--confirmed-bugs", confirmed_bugs]
    # K5：巡检清单收窄执行集合（默认不传，行为不变）
    if inspection_manifest:
        base_cmd += ["--inspection-manifest", inspection_manifest]
    # T1：请求节流（默认 0/0 关闭，开启才透传，避免改变既有运行时长与 CI 预算）
    if min_interval_ms and int(min_interval_ms) > 0:
        base_cmd += ["--min-interval-ms", str(int(min_interval_ms))]
    if jitter_ms and int(jitter_ms) > 0:
        base_cmd += ["--jitter-ms", str(int(jitter_ms))]
    # T2：同一 output 目录防重叠执行（默认关闭；开启会改变并发冲突时的退出码语义）
    if lock_output:
        base_cmd.append("--lock-output")
    # Z4：静态自检发现阻断级问题时以 3 退出（默认只告警）
    if strict_preflight:
        base_cmd.append("--strict-preflight")
    # D3：值来源留痕（默认不输出，避免改变既有报告字节）
    if data_provenance:
        base_cmd.append("--data-provenance")
    # R2/R1：验收口径 2「数据锚定本次链路」与「清洗失败影响结论」的逃生口
    if allow_unanchored_db_asserts:
        base_cmd.append("--allow-unanchored-db-asserts")
    if allow_cleanup_failure:
        base_cmd.append("--allow-cleanup-failure")
    # N3 收口：观察项场景在编排层默认阻断（--allow-observations 才放行），
    # runner 侧默认也严格；降级必须显式下发 --allow-observations，否则两端口径再次分叉。
    base_cmd.append("--strict-observations" if strict_observations
                    else "--allow-observations")

    # N2 隔离执行闭环：主回归（main）跳过隔离簇，避免 flaky 反复红灯淹没信号。
    cmd = base_cmd + ["--output", str(d), "--suite", "main"]
    rc, _ = _run(cmd)
    # P0-2.2 修复: rc==3 表示用例结构问题（schema/hermetic），属于"生成器产出非法场景"，
    # 默认阻断流水线；仅当显式传入 --allow-schema-fail 时降级为告警。
    if rc == 3:
        if not allow_schema_fail:
            log.error("  engine_runner 返回 3（用例结构问题: schema/hermetic 检查失败，阻断流水线）")
            return False, d
        log.warning("  engine_runner 返回 3（用例结构问题，已显式 --allow-schema-fail 放行）")
    elif rc != 0:
        if rc == 1 and _engine_failures_are_quality_only(d):
            log.warning("  engine_runner 返回 1：仅 not_verified（弱断言/零有效断言），"
                        "按报告质量告警记录，不阻断流水线（见 execution_report.json）")
        else:
            return False, d

    # 隔离簇单独跑（quarantine）：验证是否恢复，连续通过后状态机自动 recovered。
    # 该轮失败不阻断流水线（隔离簇本就是已知不稳定项），结果写入 d/quarantine 供复核。
    q_dir = d / "quarantine"
    q_cmd = base_cmd + ["--output", str(q_dir), "--suite", "quarantine"]
    rc_q, _ = _run(q_cmd)
    if rc_q != 0:
        log.warning("  隔离簇单独执行返回 %s（不影响主回归结论）", rc_q)
    return True, d


def step_codegen_runner(scenario_dirs: list[Path], framework: str, codegen_output: str,
                        out_dir: Path, layout: str = "layered",
                        per_scenario: bool = False,
                        allow_empty: bool = False) -> tuple[bool, Path]:
    log.info("=== Step 5b: codegen_runner (Java + TestNG) ===")
    d = out_dir / "codegen"
    d.mkdir(parents=True, exist_ok=True)
    # P0-2.3 修复: 空场景需区分原因，与 engine_runner 一致。
    if not scenario_dirs:
        if allow_empty:
            log.warning("  no scenario dirs —— 变更范围内无接口，视为无需测试")
            return True, d
        log.error("  no scenario dirs —— 模型生成失败或全部被过滤，阻断流水线")
        return False, d

    merged = d / "all_scenarios"
    if merged.is_dir():
        shutil.rmtree(merged)
    # P0-3 修复: codegen 同样使用安全合并，冲突不静默覆盖
    merge_audit = _merge_scenarios_safe(scenario_dirs, merged)
    (d / "merge_audit.json").write_text(
        json.dumps(merge_audit, ensure_ascii=False, indent=2), encoding="utf-8")
    if merge_audit.get("conflict_count", 0) > 0:
        log.error("  场景合并有 %d 个 basename 冲突 —— 阻断执行（详见 merge_audit.json）",
                  merge_audit["conflict_count"])
        return False, d

    out = Path(codegen_output) if codegen_output else (d / "generated")
    out.mkdir(parents=True, exist_ok=True)

    any_fail = False
    codegen_runner = str(API_ROOT / "api-scenario-runner" / "scripts" / "codegen_runner.py")

    if per_scenario or layout == "flat":
        # 逃生开关 / flat：每场景独立工程，产物与改造前布局一致
        if per_scenario:
            log.info("  --codegen-per-scenario 开启：每个场景单独建 Maven 工程")
        else:
            log.info("  --codegen-layout flat：每场景独立工程（接口层不生成）")
        for root, _, files in os.walk(merged):
            for f in files:
                if f.startswith("_") or not f.endswith((".yaml", ".yml")):
                    continue
                fp = os.path.join(root, f)
                with open(fp, encoding="utf-8") as fh:
                    sc = yaml.safe_load(fh)
                if not sc:
                    continue
                sid = sc.get("scenario_id", "scenario")
                safe = "".join(c if c.isalnum() else "_" for c in sid)
                gdir = out / safe
                gdir.mkdir(parents=True, exist_ok=True)
                rc, _ = _run([
                    sys.executable, codegen_runner,
                    "--scenario", fp,
                    "--framework", framework,
                    "--output", str(gdir),
                    "--package", "com.example.api",
                    "--group-id", "com.example",
                    "--artifact-id", safe,
                    "--layout", "flat",
                ])
                if rc != 0:
                    any_fail = True
    else:
        # 默认：单工程，共享接口层（layered 布局）
        log.info("  单工程生成（layered 布局，共享接口层）")
        rc, _ = _run([
            sys.executable, codegen_runner,
            "--scenario", str(merged),
            "--framework", framework,
            "--output", str(out),
            "--package", "com.example.api",
            "--group-id", "com.example",
            "--artifact-id", "api-scenario-tests",
            "--layout", "layered",
        ])
        any_fail = (rc != 0)
    log.info("  generated -> %s", out)
    return not any_fail, out


def _import_codegen_surefire(generated_root: Path) -> int:
    """codegen 路径：把已跑过的 Surefire XML 回填成步骤级 report。

    只处理同时存在 `<scenario_dir>/reports/*_plan.json` 与
    `<scenario_dir>/target/surefire-reports/TEST-*.xml` 的目录。
    """
    converter = API_ROOT / "api-scenario-runner" / "scripts" / "surefire_to_report.py"
    imported = 0
    if not generated_root.is_dir() or not converter.is_file():
        return 0
    for plan_dir in generated_root.rglob("reports"):
        if not list(plan_dir.glob("*_plan.json")):
            continue
        surefire = plan_dir.parent / "target" / "surefire-reports"
        if not surefire.is_dir():
            continue
        rc, _ = _run([sys.executable, str(converter),
                      "--plan", str(plan_dir),
                      "--surefire", str(surefire),
                      "--output", str(plan_dir)])
        if rc == 0:
            imported += 1
            log.info("  surefire 回填: %s", plan_dir)
    if imported:
        log.info("  codegen 步骤级报告已生成 %d 个场景目录", imported)
    return imported


def step_artifact_audit(out_dir: Path, repo_path: str, registry_path: Path | None,
                       mode: str, strict_artifacts: bool = True,
                       strict_rule: bool = False) -> tuple[int, int]:
    """产出物内容真实性门禁（默认开启；第零批起 error 默认阻断，可显式降级）。

    校验 schema（结构）与新鲜度（mtime）覆盖不到的内容层：
    静默降级注释、@Test 无断言、源码引用行号失真、报告必备字段缺失、
    报告自洽性，以及规则/断言 → 用例的追溯缺口。
    默认将 error 计入 gate_decision 阻断并返回 3（--no-strict-artifacts 降级为告警）；
    规则追溯缺口仍只在显式 --strict-rule-coverage 时阻断。
    """
    log.info("=== Step 6c: verify_artifacts（产出物内容真实性门禁）===")
    cmd = [sys.executable,
           str(API_ROOT / "api-scenario-runner" / "scripts" / "verify_artifacts.py"),
           "--output", str(out_dir), "--mode", mode]
    if repo_path:
        cmd += ["--repo", repo_path]
    if registry_path and registry_path.is_file():
        cmd += ["--registry", str(registry_path)]
    # 第零批：error 默认阻断（strict_artifacts 默认 True，--no-strict-artifacts 才降级）
    if strict_artifacts:
        cmd.append("--strict")
    if strict_rule:
        cmd.append("--strict-rule-coverage")
    rc, _ = _run(cmd)
    if rc == 2:
        log.warning("  artifacts: 无法执行（rc=2，不阻断）")
        return 0, 0
    errors = warnings = rule_gaps = 0
    try:
        audit = json.loads((out_dir / "artifact_audit.json").read_text(encoding="utf-8"))
        summary = audit.get("summary") or {}
        errors = int(summary.get("errors") or 0)
        warnings = int(summary.get("warnings") or 0)
        cov = audit.get("rule_coverage") or {}
        rule_gaps = (len(cov.get("apis_missing_negative_scenario") or [])
                     + len(cov.get("apis_without_assertion") or []))
    except (OSError, ValueError):
        pass
    if errors:
        log.warning("  artifacts: %d error / %d warning（详见 artifact_audit.json）",
                    errors, warnings)
    else:
        log.info("  artifacts: OK（warnings=%d）", warnings)
    if rule_gaps:
        log.warning("  artifacts: 规则追溯缺口 %d 个接口（无负向场景或无断言）", rule_gaps)
    return errors, rule_gaps


def step_diagnose(runner_out: Path, registry_path: Path | None, out_dir: Path) -> None:
    """失败根因诊断（默认开启，失败无感，不阻断流水线）。"""
    log.info("=== Step 6a: diagnose（失败根因诊断，不阻断）===")
    er = runner_out / "execution_report.json" if runner_out else None
    if not er or not er.is_file():
        log.warning("  execution_report.json 不存在 -> skip diagnose")
        return
    d = out_dir / "diagnose"
    cmd = [sys.executable,
           str(API_ROOT / "api-scenario-runner" / "scripts" / "diagnose.py"),
           "--execution-report", str(er), "--output", str(d)]
    if registry_path and registry_path.is_file():
        cmd += ["--registry", str(registry_path)]
    rc, _ = _run(cmd)
    log.info("  diagnose: %s", "OK" if rc == 0 else "WARN (rc=%s, 不阻断)" % rc)


def step_health_score(runner_out: Path, out_dir: Path) -> None:
    """综合健康评分（默认开启，失败无感，不阻断流水线）。"""
    log.info("=== Step 6b: health_scorer（综合健康评分，不阻断）===")
    er = runner_out / "execution_report.json" if runner_out else None
    if not er or not er.is_file():
        log.warning("  execution_report.json 不存在 -> skip health_scorer")
        return
    cmd = [sys.executable,
           str(API_ROOT / "api-scenario-runner" / "scripts" / "health_scorer.py"),
           "--execution-report", str(er), "--output", str(out_dir / "health")]
    cov = runner_out / "coverage_report.json"
    if cov.is_file():
        cmd += ["--coverage-report", str(cov)]
    gov = out_dir / "analyzer" / "governance_metrics.json"
    if gov.is_file():
        cmd += ["--governance-metrics", str(gov)]
    rc, _ = _run(cmd)
    log.info("  health_scorer: %s", "OK" if rc == 0 else "WARN (rc=%s, 不阻断)" % rc)


def render_coverage_gap_report(template_text: str, context: dict[str, Any]) -> str | None:
    """B1（模板接线）：用 modeler 的 coverage_gap.markdown.tpl 渲染缺口报告。

    只做 `{{key}}` 直接替换；模板缺失代码块或任一占位符无值时返回 None，
    由调用方降级为既有手写报告（失败无感，不产生半成品）。
    """
    m = re.search(r"```markdown\n(.*?)\n```", template_text or "", re.S)
    body = m.group(1) if m else (template_text or "")
    if not body.strip():
        return None
    text = body
    for key, value in (context or {}).items():
        text = text.replace("{{" + key + "}}", str(value))
    return None if "{{" in text else text


def build_coverage_gap_context(registry: dict, coverage: dict) -> dict[str, Any]:
    """把 registry + coverage_report 映射为模板占位符。

    表级 / ODG 边 / CRUD / 反例缺口本流水线未接入对应数据源，一律显式标注
    「未接入」并指向既有产物，不臆造数字。
    """
    interfaces = list((registry or {}).get("interfaces") or [])
    by_id = {i.get("id"): i for i in interfaces}
    total = int(coverage.get("total_apis_in_registry") or len(interfaces) or 0)
    generated = coverage.get("generated_coverage") or {}
    if not isinstance(generated, dict):
        generated = {}
    covered = generated.get("covered_apis", coverage.get("covered_apis", 0)) or 0
    rate = generated.get("coverage_rate", coverage.get("coverage_rate", 0.0))
    uncovered = coverage.get("uncovered_api_ids") or []
    reason = coverage.get("uncovered_reason") or {}
    failed = set(reason.get("generated_but_failed") or [])
    not_gen = set(reason.get("not_generated") or [])

    def _pct(value: object) -> str:
        return f"{value:.2%}" if isinstance(value, (int, float)) else "-"

    rows = []
    for api_id in uncovered:
        intf = by_id.get(api_id) or {}
        why = ("生成但执行失败" if api_id in failed
               else "未生成场景" if api_id in not_gen else "未通过（原因未知）")
        tables = ", ".join(str(t.get("table")) for t in
                           (intf.get("db") or {}).get("tables_touched") or []
                           if isinstance(t, dict) and t.get("table"))
        rows.append(f"| `{api_id}` | {intf.get('controller') or '-'} | "
                    f"{tables or '-'} | {'P1' if api_id in failed else 'P2'} | {why} |")

    all_methods = {str(i.get("method", "")).upper() for i in interfaces if i.get("method")}
    covered_methods = {str((by_id.get(a) or {}).get("method", "")).upper()
                       for a in coverage.get("covered_api_ids") or []}
    covered_methods.discard("")
    project = (registry or {}).get("project") or {}
    tables_total = len((registry or {}).get("tables") or [])
    return {
        "project_name": project.get("name") or project.get("path") or "-",
        "generated_at": coverage.get("generated_at", ""),
        "scenario_count": "-",
        "total_interfaces": total,
        "total_tables": tables_total or "-",
        "covered_interfaces": covered,
        "interface_coverage": _pct(rate),
        "covered_tables": "未接入",
        "table_coverage": "-",
        "covered_methods": len(covered_methods),
        "total_methods": len(all_methods) or "-",
        "method_coverage": (_pct(len(covered_methods) / len(all_methods))
                            if all_methods else "-"),
        "uncovered_interfaces_table": ("\n".join(rows) if rows
                                       else "| （无） | - | - | - | - |"),
        "uncovered_tables_table": "| （未接入） | - | - | - | 见 modeler 的 coverage_gap_report.md |",
        "uncovered_edges_table": "| （未接入） | - | - | 见 analyzer 的 ODG 缺口产物 |",
        "crud_gaps_section": "（本流水线未接入 CRUD 缺口数据源；见 modeler 产物）",
        "exception_gaps_section": "（本流水线未接入反例缺口数据源；见 neg_modeler 产物）",
    }


def step_coverage_gap(registry_path: Path, runner_out: Path, out_dir: Path) -> None:
    """B1：渲染 coverage_gap 报告（未通过覆盖端点清单，区分未生成 / 生成但失败）。

    默认开启、失败无感：只读 coverage_report.json，不改任何既有产物。
    """
    log.info("=== Step 6c: coverage_gap（未覆盖端点清单，不阻断）===")
    cov = runner_out / "coverage_report.json" if runner_out else None
    if not cov or not cov.is_file():
        log.warning("  coverage_report.json 不存在 -> skip coverage_gap")
        return
    try:
        with open(cov, encoding="utf-8") as f:
            coverage = json.load(f)
        total = coverage.get("total_apis_in_registry", 0) or 0
        generated = coverage.get("generated_coverage") or {}
        if not isinstance(generated, dict):
            generated = {}
        gen_covered = generated.get("covered_apis", coverage.get("covered_apis", 0)) or 0
        gen_rate = generated.get("coverage_rate", coverage.get("coverage_rate", 0.0))
        passed = coverage.get("passed_coverage") or {}
        if isinstance(passed, dict):
            passed_covered = passed.get("passed_apis")
            passed_rate = passed.get("coverage_rate")
        else:
            passed_covered = None
            passed_rate = passed
        uncovered = coverage.get("uncovered_api_ids") or []
        reason = coverage.get("uncovered_reason") or {}
        failed = set(reason.get("generated_but_failed") or [])
        not_gen = set(reason.get("not_generated") or [])
        rows = []
        for api_id in uncovered:
            if api_id in failed:
                why, prio = "生成但执行失败", "P1"
            elif api_id in not_gen:
                why, prio = "未生成场景", "P2"
            else:
                why, prio = "未通过（原因未知）", "P2"
            rows.append(f"| `{api_id}` | - | - | {prio} | {why} |")

        def _pct(v: object) -> str:
            return f"{v:.2%}" if isinstance(v, (int, float)) else "-"

        lines = [
            "# 覆盖率缺口报告",
            "",
            f"> 报告时间：{coverage.get('generated_at', '')}",
            f"> API 总数：{total}",
            f"> 已生成覆盖：{gen_covered}（{_pct(gen_rate)}）",
        ]
        if passed_covered is not None:
            lines.append(f"> 已通过覆盖：{passed_covered}（{_pct(passed_rate)}）")
        lines += [
            f"> 未通过覆盖：{len(uncovered)}（未生成 {len(not_gen)} / 生成但失败 {len(failed)}）",
            "",
            "## 未通过覆盖接口清单",
            "",
            "| 接口 | Controller | DB 写操作 | 优先级建议 | 原因 |",
            "|------|-----------|-----------|------------|------|",
        ]
        lines.extend(rows or ["| （无） | - | - | - | - |"])
        gap_dir = out_dir / "coverage_gap"
        gap_dir.mkdir(parents=True, exist_ok=True)
        (gap_dir / "coverage_gap.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        log.info("  coverage_gap: %d 个未覆盖接口 -> %s", len(uncovered), gap_dir / "coverage_gap.md")
        # B1：模板接线——同时用 coverage_gap.markdown.tpl 渲染一份结构化报告；
        # 模板缺失/占位符不全时静默跳过，不影响上面既有的 coverage_gap.md。
        try:
            registry_data: dict = {}
            if registry_path and Path(registry_path).is_file():
                with open(registry_path, encoding="utf-8") as f:
                    registry_data = json.load(f)
            if COVERAGE_GAP_TEMPLATE.is_file():
                rendered = render_coverage_gap_report(
                    COVERAGE_GAP_TEMPLATE.read_text(encoding="utf-8"),
                    build_coverage_gap_context(registry_data, coverage))
                if rendered:
                    (gap_dir / "coverage_gap_report.md").write_text(
                        rendered if rendered.endswith("\n") else rendered + "\n",
                        encoding="utf-8")
                    log.info("  coverage_gap_report（模板渲染）-> %s",
                             gap_dir / "coverage_gap_report.md")
        except Exception as exc:  # 非阻断：模板渲染失败只告警
            log.warning("  coverage_gap 模板渲染失败（不阻断）: %s", exc)
    except Exception as exc:  # 非阻断：任何异常仅告警
        log.warning("  coverage_gap 渲染失败（不阻断）: %s", exc)


def step_aggregate(runner_out: Path, out_dir: Path) -> None:
    """P2：跨运行趋势聚合（默认开启，失败无感，不阻断流水线）。

    扫描 engine 输出目录下历史 execution_report*.json / coverage_report*.json，
    生成 trend_report.json + trend_report.md。只读，不改任何既有产物。
    """
    log.info("=== Step 6d: aggregate（跨运行趋势聚合，不阻断）===")
    if not runner_out or not runner_out.is_dir():
        log.warning("  runner_out 不存在 -> skip aggregate")
        return
    cmd = [sys.executable,
           str(API_ROOT / "api-scenario-runner" / "scripts" / "report_aggregator.py"),
           "--reports-dir", str(runner_out),
           "--output", str(out_dir / "aggregate")]
    rc, _ = _run(cmd)
    log.info("  aggregate: %s", "OK" if rc == 0 else "WARN (rc=%s, 不阻断)" % rc)


def step_review_queue(runner_out: Path | None, out_dir: Path) -> None:
    """L4：统一待人工确认队列（默认开启，失败无感，不阻断）。"""
    log.info("=== Step 6e: review_queue（待人工确认队列，不阻断）===")
    eng = runner_out if runner_out and runner_out.is_dir() else (out_dir / "engine")
    cmd = [sys.executable,
           str(API_ROOT / "api-scenario-runner" / "scripts" / "review_queue.py"),
           "--output", str(out_dir / "review_queue")]
    er = eng / "execution_report.json"
    if er.is_file():
        cmd += ["--execution-report", str(er)]
    st = eng / "failure_state.json"
    if st.is_file():
        cmd += ["--failure-state", str(st)]
    dr = out_dir / "diagnose" / "diagnosis_report.json"
    if dr.is_file():
        cmd += ["--diagnosis-report", str(dr)]
    bk = out_dir / "detector" / "business_knowledge.json"
    if bk.is_file():
        cmd += ["--business-knowledge", str(bk)]
    fp = out_dir / "modeler" / "flow_plan.json"
    if fp.is_file():
        cmd += ["--flow-plan", str(fp)]
    scd = out_dir / "modeler" / "scenarios"
    if scd.is_dir():
        cmd += ["--scenarios-dir", str(scd)]
    if len(cmd) <= 4:
        log.info("  无可用输入 -> skip review_queue")
        return
    rc, _ = _run(cmd)
    log.info("  review_queue: %s", "OK" if rc == 0 else "WARN (rc=%s, 不阻断)" % rc)


def step_html_report(runner_out: Path | None, out_dir: Path) -> None:
    """L6：单文件静态 HTML 报告（默认开启，失败无感）。"""
    log.info("=== Step 6f: html_report（单文件静态报告）===")
    eng = runner_out if runner_out and runner_out.is_dir() else (out_dir / "engine")
    cmd = [sys.executable,
           str(API_ROOT / "api-scenario-runner" / "scripts" / "html_report.py"),
           "--input-dir", str(out_dir), "--runner-dir", str(eng),
           "--output", str(out_dir / "report.html")]
    rc, _ = _run(cmd)
    log.info("  html_report: %s", "OK" if rc == 0 else "WARN (rc=%s, 不阻断)" % rc)


def step_feedback(odg_path: Path, runner_out: Path, out_dir: Path) -> Path | None:
    """Step 6: 从 runner execution_report 统计 ODG 边成功率, 生成 feedback.json。

    流程:
      1. 读 odg.json → 拿到所有 (from, to) 边
      2. 遍历 runner_out 下所有 *_report.json
      3. 对每个 report 的 steps, 匹配 api_id / _api_id, 统计每条边在 scenario 中的出现和成功
      4. 输出 feedback.json: {edges: [{from, to, appearances, passed, failed, success_rate}]}
    """
    log.info("=== Step 6: feedback (Runner→Analyzer 闭环) ===")

    if not odg_path.is_file():
        log.warning("  odg.json 不存在 → 跳过 feedback")
        return None
    if not runner_out or not runner_out.is_dir():
        log.warning("  runner_out 不存在 → 跳过 feedback")
        return None

    with open(odg_path, encoding="utf-8") as f:
        odg = json.load(f)

    edges = odg.get("edges", [])
    edge_map: dict[tuple[str, str, str], dict] = {}
    pair_index: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
    for e in edges:
        key = (e["from"], e["to"], e.get("type", ""))
        if key in edge_map:
            continue
        edge_map[key] = {
            "from": e["from"], "to": e["to"], "type": e.get("type", ""),
            "appearances": 0, "passed": 0, "failed": 0,
        }
        pair_index.setdefault((e["from"], e["to"]), []).append(key)

    report_files = list(runner_out.rglob("*_report.json"))
    if not report_files:
        log.warning("  没有 *_report.json → 跳过 feedback")
        return None

    for rf in report_files:
        try:
            with open(rf, encoding="utf-8") as f:
                report = json.load(f)
        except Exception as exc:  # L5：损坏报告跳过，但留痕而非静默
            log.debug("  feedback 报告读取失败，跳过 %s: %s", rf, exc)
            continue

        steps = report.get("steps", [])
        step_api_ids: list[tuple[str | None, str, bool]] = []
        for s in steps:
            st = s.get("status")
            # P0（Awesome QA Skills）：环境异常(error)/依赖阻断(blocked)/未执行(SKIPPED_*)均不是被测服务缺陷，
            # 不计入 ODG 边成功率分母，避免压低边成功率、误导剪枝。
            if st in ("SKIPPED_PLAN_ONLY", "SKIPPED_ABORTED", "SKIPPED_CONDITION",
                      "SKIPPED_PREP_FAILED", "error", "blocked"):
                continue
            step_api_ids.append((
                # runner 报告写 api_id；旧版报告写 _api_id，两者都兼容
                s.get("api_id") or s.get("_api_id"),
                s.get("name", ""),
                # 阶段3：自愈重试后通过的 step 也计为成功，否则会压低 ODG 边成功率
                st in ("passed", "SELF_HEALED"),
            ))

        for i in range(len(step_api_ids)):
            for j in range(i + 1, len(step_api_ids)):
                a_api, a_name, a_ok = step_api_ids[i]
                b_api, b_name, b_ok = step_api_ids[j]

                if a_api and b_api:
                    ek_list = pair_index.get((a_api, b_api))
                else:
                    ek_list = None
                if not ek_list:
                    continue

                for ek in ek_list:
                    # P0-4：前驱失败（a_ok=False）时该边结果不可判定，既不能记 passed
                    # 也不能记 failed；旧实现仍 appearances += 1，等于把"不可判定"计成
                    # 失败分母，压低 success_rate / Wilson 下界并误剪边。仅在边可判定时
                    # （前驱成功）才计入分母，与上方"异常不计入分母"的口径保持一致。
                    if not a_ok:
                        continue
                    edge_map[ek]["appearances"] += 1
                    if b_ok:
                        edge_map[ek]["passed"] += 1
                    else:
                        edge_map[ek]["failed"] += 1

    feedback_edges = []
    for eid, stat in edge_map.items():
        if stat["appearances"] > 0:
            stat["success_rate"] = round(stat["passed"] / stat["appearances"], 3)
            stat["attempts"] = stat["appearances"]
            stat["successes"] = stat["passed"]
            stat["wilson_lower_bound"] = round(
                wilson_lower_bound(stat["passed"], stat["appearances"]), 3)
            feedback_edges.append(stat)

    feedback_edges.sort(key=lambda x: x["success_rate"])

    fb_dir = out_dir / "feedback"
    fb_dir.mkdir(parents=True, exist_ok=True)
    fb_path = fb_dir / "feedback.json"
    feedback = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "reports_scanned": len(report_files),
        "edges_with_data": len(feedback_edges),
        "edges": feedback_edges,
    }
    with open(fb_path, "w", encoding="utf-8") as f:
        json.dump(feedback, f, ensure_ascii=False, indent=2)

    low = sum(1 for e in feedback_edges if e["success_rate"] < 0.5)
    high = sum(1 for e in feedback_edges if e["success_rate"] >= 0.9)
    log.info("  feedback edges: %d (low_sr<0.5: %d, high_sr>=0.9: %d)", len(feedback_edges), low, high)
    return fb_path


def _write_gate_decision(out_dir: Path, pipeline_mode: str, stages: dict[str, bool],
                         runner_out: Path | None, git_info: dict,
                         strict_artifacts: bool = False,
                         strict_rule: bool = False,
                         allow_observations: bool = False) -> dict:
    """P0-2/P1：输出机器可读的门禁决策，说明通过/阻断及全部触发原因。"""
    blockers: list[str] = []
    for name, ok in stages.items():
        if not ok:
            blockers.append(f"stage_failed:{name}")

    advisories: list[str] = []

    runner_status = None
    if runner_out and runner_out.is_dir():
        er = runner_out / "execution_report.json"
        if er.is_file():
            try:
                with open(er, encoding="utf-8") as f:
                    rep = json.load(f)
                runner_status = rep.get("final_status") or rep.get("final_exit_code")
                # 真实缺陷/失败阻断；not_verified 属报告质量，只记录不阻断
                bad_status = {"defect_found", "failed", "real_bug"}
                for r in rep.get("scenarios") or rep.get("scenario_reports") or []:
                    st = r.get("status") or r.get("final_status")
                    if st in bad_status:
                        blockers.append(f"scenario_status:{st}")
                        break
                    if st == "not_verified":
                        advisories.append("scenario_status:not_verified")
                if rep.get("failed_scenarios"):
                    blockers.append(f"failed_scenarios:{rep['failed_scenarios']}")
                if rep.get("defect_scenarios"):
                    blockers.append(f"defect_scenarios:{rep['defect_scenarios']}")
                if rep.get("not_verified_scenarios"):
                    advisories.append(f"not_verified_scenarios:{rep['not_verified_scenarios']}")
                # Z1 收口：场景声明了 db_asserts 但数据侧取证不可用（典型为未配置 DB 连接），
                # 场景已降级 not_verified；这里必须阻断，避免 DB 断言零执行仍绿灯。
                _db_unavail = int(rep.get("data_evidence_unavailable_scenarios") or 0)
                if _db_unavail:
                    blockers.append(f"data_evidence_unavailable:{_db_unavail}")
                # N3（第零批收口）：观察项失败（unknown 分类）此前既不进 blocker 也返回 0，
                # 使「非 5xx 状态码不匹配 / DB-only 失败 / 缺省期望值」等未决失败藏在绿灯里。
                # 默认阻断，--allow-observations 显式放行（降级为 advisory）。
                _observed = int(rep.get("observed_scenarios") or 0)
                if _observed:
                    if allow_observations:
                        advisories.append(f"observed_scenarios:{_observed}")
                    else:
                        blockers.append(f"observed_scenarios:{_observed}")
            except (OSError, ValueError):
                blockers.append("execution_report_unreadable")

    quality: dict[str, Any] = {}
    audit_path = out_dir / "artifact_audit.json"
    if audit_path.is_file():
        try:
            audit = json.loads(audit_path.read_text(encoding="utf-8"))
            audit_summary = audit.get("summary") or {}
            cov = audit.get("rule_coverage") or {}
            quality = {
                "artifact_audit": str(audit_path),
                "errors": int(audit_summary.get("errors") or 0),
                "warnings": int(audit_summary.get("warnings") or 0),
                "rule_gaps": (len(cov.get("apis_missing_negative_scenario") or [])
                              + len(cov.get("apis_without_assertion") or [])),
                "rule_coverage_rate": cov.get("coverage_rate"),
                "checked_reports": (audit.get("report_consistency") or {}).get("checked_reports"),
                "note": "第零批起产出物 error 默认阻断；--no-strict-artifacts "
                        "降级为只记录，--strict-rule-coverage 才把规则缺口升级为阻断",
            }
            # 第零批（假绿修复）：产出物门禁 error 默认计入阻断，不再只当 advisory
            if quality["errors"]:
                if strict_artifacts:
                    blockers.append(f"artifact_audit_errors:{quality['errors']}")
                else:
                    advisories.append(f"artifact_audit_errors:{quality['errors']}")
            if quality["rule_gaps"]:
                if strict_rule:
                    blockers.append(f"rule_coverage_gaps:{quality['rule_gaps']}")
                else:
                    advisories.append(f"rule_coverage_gaps:{quality['rule_gaps']}")
        except (OSError, ValueError):
            advisories.append("artifact_audit_unreadable")

    decision = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "pipeline_mode": pipeline_mode,
        "decision": "passed" if not blockers else "blocked",
        "blockers": sorted(set(blockers)),
        "advisories": sorted(set(advisories)),
        "quality": quality,
        "stages": stages,
        "runner_final_status": runner_status,
        "git": git_info,
    }
    with open(out_dir / "gate_decision.json", "w", encoding="utf-8") as f:
        json.dump(decision, f, ensure_ascii=False, indent=2)
    if blockers:
        log.error("  gate_decision=blocked: %s", ", ".join(sorted(set(blockers))))
    elif advisories:
        log.warning("  gate_decision=passed（报告质量告警: %s）",
                    ", ".join(sorted(set(advisories))))
    else:
        log.info("  gate_decision=passed")
    return decision


def _write_summary(out_dir: Path, pipeline_mode: str, runner_mode: str,
                   ok_det: bool, ok_ana: bool, ok_mod: bool, ok_neg: bool, ok_run: bool,
                   runner_out: Path | None) -> None:
    summary: dict[str, Any] = {
        "pipeline_mode": pipeline_mode,
        "runner_mode": runner_mode,
        "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "stages": {
            "detector": {"ok": ok_det},
            "analyzer": {"ok": ok_ana},
            "modeler": {"ok": ok_mod},
            "neg_modeler": {"ok": ok_neg},
            "runner": {"ok": ok_run},
        },
        "output_dir": str(out_dir),
    }
    if runner_out and runner_out.is_dir():
        rp = runner_out if runner_mode == "engine" else runner_out
        for name in ("execution_report.json", "coverage_report.json"):
            p = rp / name
            if p.is_file():
                summary["stages"]["runner"][name] = str(p)
    # 报告质量：只记录在最终摘要中，不参与通过/阻断判定
    audit_path = out_dir / "artifact_audit.json"
    if audit_path.is_file():
        try:
            audit = json.loads(audit_path.read_text(encoding="utf-8"))
            audit_summary = audit.get("summary") or {}
            summary["quality"] = {
                "artifact_audit": str(audit_path),
                "errors": int(audit_summary.get("errors") or 0),
                "warnings": int(audit_summary.get("warnings") or 0),
                "rule_coverage_rate": (audit.get("rule_coverage") or {}).get("coverage_rate"),
                "note": "报告质量问题只记录不阻断主流程；详见 artifact_audit.json",
            }
        except (OSError, ValueError):
            pass
    with open(out_dir / "pipeline_summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)


def may_skip_stage(stage: str, checkpoint_fingerprint: str | None,
                   current_fingerprint: str) -> bool:
    """A2：是否允许复用已有产物跳过该阶段。

    - 无历史 checkpoint（首次运行/旧产物）：允许但告警（保持向后兼容）；
    - 指纹一致：允许；
    - 指纹不一致：不允许（invalidate_on_change，强制重新执行上游阶段）。
    """
    if checkpoint_fingerprint is None:
        log.warning("  checkpoint 缺失（首次运行或旧产物）→ %s 复用不做指纹校验", stage)
        return True
    if checkpoint_fingerprint != current_fingerprint:
        log.warning("  checkpoint 指纹变化 → %s 不复用旧产物，重新执行（invalidate_on_change）",
                    stage)
        return False
    return True


# T1：阶段顺序与并行组在此集中声明，便于单测覆盖换算逻辑
STAGES = ["detector", "analyzer", "modeler", "neg-modeler", "runner"]


def resolve_from_step(from_step: str | None) -> dict[str, bool]:
    """L3：把 --from-step 换算成「跳过哪些前置阶段」的标志集。

    未提供时全部为 False（不改变任何默认行为）；从 runner 恢复则前四个阶段全跳过。
    非法阶段名抛 ValueError（argparse 已用 choices 兜住，这里保留防御）。
    """
    idx = -1
    if from_step:
        idx = STAGES.index(from_step)
    return {
        "skip_detector": idx > 0,
        "skip_analyzer": idx > 1,
        "skip_modeler": idx > 2,
        "skip_neg_modeler": idx > 3,
    }


def _safe_call(name: str, fn) -> bool:
    """阶段执行包装：异常转 False 交给后续门禁，绝不吞成假通过。"""
    try:
        return fn()
    except Exception as exc:
        log.error("  %s 执行异常: %s", name, exc)
        return False


def run_parallel(tasks: dict[str, Any]) -> dict[str, bool]:
    """A1：并行执行互不写冲突的阶段（如 modeler ‖ neg_modeler）。

    每个任务独立包装异常；返回 {任务名: 是否成功}，键集合与入参一致。
    """
    if not tasks:
        return {}
    results: dict[str, bool] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futures = {name: pool.submit(_safe_call, name, fn) for name, fn in tasks.items()}
        for name, fut in futures.items():
            results[name] = fut.result()
    return results


@dataclass
class _RunState:
    """阶段执行期跨函数传递的运行状态（替代原先散落在 main() 里的局部变量）。"""

    ok_det: bool = False
    ok_ana: bool = False
    ok_mod: bool = False
    ok_neg: bool = False
    ok_run: bool = False
    runner_out: Path | None = None
    # E1：新鲜度检查记录（收尾时统一落盘）
    freshness_records: list[dict] = field(default_factory=list)
    # A1：产出物门禁统计（收尾时据此计算最终退出码）
    artifact_errors: int = 0
    artifact_rule_gaps: int = 0
    git_info: dict[str, Any] = field(default_factory=dict)
    # 阶段间传递的中间值与派生路径（由上游阶段写入，下游阶段直接复用）
    fingerprint: str = ""
    git_diff: str | None = None
    cc_path: Path | None = None
    scenario_dirs: list[Path] = field(default_factory=list)
    diff_probe_dir: Path | None = None
    # T4：上一轮的 freshness 记录（用上游清单 digest 识别内容变化）
    prev_freshness: dict[str, dict] = field(default_factory=dict)


def build_arg_parser() -> argparse.ArgumentParser:
    """构造命令行参数解析器（选项定义与拆分前逐字一致）。"""
    ap = argparse.ArgumentParser(description="api-test-pipeline orchestrator")
    ap.add_argument("--pipeline", required=True, choices=["change_driven", "functional", "full"])
    ap.add_argument("--repo-path", required=True)
    ap.add_argument("--branch", default=None)
    ap.add_argument("--git-diff", default=None)
    ap.add_argument("--change-context", default=None,
                    help="change_driven structured 模式：已有的 change_context.json 路径"
                         "（schema 同 analyzer 产出，提供则跳过内部 git diff 解析）")
    ap.add_argument("--allow-checkout", action="store_true",
                    help="P1-7：允许切换分支（默认只读，不在 CI 中 checkout/pull）")
    ap.add_argument("--no-auto-install", action="store_true",
                    help="P1-9：缺失依赖不自动 pip install（CI/生产推荐）")
    ap.add_argument("--git-diff-policy", default="fail", choices=["fail", "allow_full"],
                    help="P1-8：变更范围不可用时的策略，默认 fail（fail closed）")
    ap.add_argument("--allow-schema-fail", action="store_true",
                    help="P0-2：用例结构问题（rc=3）仅告警不阻断（默认阻断）")
    ap.add_argument("--allow-weak-assertions", action="store_true",
                    help="N29 逃生口：仅 status_code 的弱断言按 verified 记账"
                         "（默认严格：weak/无断言不计入 passed_coverage，场景降级 not_verified）")
    ap.add_argument("--allow-unanchored-db-asserts", action="store_true",
                    help="R2 逃生口：允许无 anchor/时间窗的 DB 断言按弱证据执行"
                         "（默认 fail closed，验收口径 2 要求锚定本次链路）")
    ap.add_argument("--allow-cleanup-failure", action="store_true",
                    help="R1 逃生口：cleanup/teardown 清洗失败只记 advisory，不影响结论（默认阻断）")
    ap.add_argument("--strict-redlines", dest="strict_redlines", action="store_true", default=True,
                    help="R12：模型质量红线命中一票否决项时阻断（默认开启）")
    ap.add_argument("--no-strict-redlines", dest="strict_redlines", action="store_false",
                    help="R12 降级口：红线否决只记报告、不阻断（默认严格）")
    ap.add_argument("--business-state-rules", default=None,
                    help="业务状态机反例规则 YAML（声明式，如「已支付订单不可取消」；不传则不加此类用例）。"
                         "格式示例见 api-negative-scenario-modeler/patterns/business_state_rules.example.yaml，"
                         "具体规则由使用方按项目维护")
    ap.add_argument("--strict-functional-binding", action="store_true",
                    help="functional 模式：拒绝 Layer3（ODG 邻居推断）绑定，改为澄清项")
    ap.add_argument("--pairwise-use-covertable", action="store_true",
                    help="B3：pairwise 优先用 covertable 覆盖数组（需安装 covertable；未装自动回退）")
    ap.add_argument("--allow-empty", action="store_true",
                    help="P0-2：允许零场景通过（默认仅 change_driven 且无变更接口时允许）")
    ap.add_argument("--flow-chains", default=None, help="P1-1：人工业务链 flow_chains.yaml 路径")
    ap.add_argument("--flow-publish", default="draft", choices=["draft", "auto"],
                    help="P1-1：flow 发布策略（confirmed 链始终发布；auto=draft 也发布）")
    ap.add_argument("--samples", default=None, help="样本目录/HAR（仅证据与样例）")
    ap.add_argument("--flow-data", default=None, help="flow_data.yaml（人工数据）")
    ap.add_argument("--flow-db", default=None, help="flow_db.yaml（只读 schema 配置）")
    ap.add_argument("--flow-target", default=None,
                    help="M1：目标接口（api_id 或 'METHOD /path'），反推依赖链生成 flow 场景"
                         "（默认关闭；不传则产物不变）")
    ap.add_argument("--fk-needs-input", action="store_true",
                    help="D6/D8：外键无证据可解析时改走 needs_input 门控（默认关闭；"
                         "开启后相应步骤不再发送，记 blocked 待人工补数）")
    ap.add_argument("--trial-env", default=None,
                    help="flow 试运行环境 base URL（显式提供才启用试运行纠错）")
    ap.add_argument("--user-stories", default=None)
    ap.add_argument("--runner", default="engine", choices=["engine", "codegen"])
    ap.add_argument("--codegen-framework", default="restassured_testng")
    ap.add_argument("--codegen-output", default=None)
    ap.add_argument("--codegen-layout", default="layered", choices=["layered", "flat"],
                    help="codegen 产物布局：layered=接口层+场景层单工程（默认）；flat=每场景独立工程（旧行为）")
    ap.add_argument("--codegen-per-scenario", action="store_true",
                    help="逃生开关：每个场景单独建 Maven 工程（旧布局），供隔离编译失败场景使用")
    ap.add_argument("--base-url", default="http://localhost:8080")
    ap.add_argument("--db-config", default=None)
    ap.add_argument("--output", default="./pipeline_output")
    ap.add_argument("--focus", default=None,
                    help="定向 glob（逗号分隔）。change_driven 下仅用于收窄变更影响选择，"
                         "registry 仍全量扫描；其他模式透传 detector。")
    ap.add_argument("--frontend", default=None,
                    help="前端项目路径（多个逗号分隔），透传 detector --frontend 做调用链交叉验证")
    ap.add_argument("--skip-detector", action="store_true")
    ap.add_argument("--skip-analyzer", action="store_true")
    # L3：从指定阶段恢复（跳过其之前阶段并复用已有产物；默认不传=全流程）
    ap.add_argument("--from-step", default=None,
                    choices=["detector", "analyzer", "modeler", "neg-modeler", "runner"],
                    help="从指定阶段恢复：跳过其之前阶段并复用已有产物")
    ap.add_argument("--no-predict-focus", action="store_true",
                    help="N18 关闭：不把上一轮 focused_interfaces 并入变更回归范围")
    ap.add_argument("--allow-stale", action="store_true",
                    help="E1 关闭：产物新鲜度违规只告警不中止（默认严格门禁）")
    ap.add_argument("--property-explore", dest="property_explore", action="store_true", default=True,
                    help=argparse.SUPPRESS)  # 已默认开启，保留别名兼容旧调用
    ap.add_argument("--no-property-explore", dest="property_explore", action="store_false", default=True,
                    help="N15 关闭属性探索（默认开启：为场景生成边界值回归变体）")
    ap.add_argument("--property-max-variants", type=int, default=3,
                    help="N15 每个场景最多变体数（默认 3）")
    ap.add_argument("--property-include-writes", action="store_true",
                    help="N15 同时变异写接口 body（默认仅读接口，避免脏数据）")
    # K4（借鉴 AI 接口测试平台第 5 篇）：Meta JiT 变更探针（默认关闭）。
    ap.add_argument("--diff-probe", action="store_true",
                    help="K4 启用：针对本次 diff 波及接口生成一次性变异探针（用完即弃，默认关闭）")
    ap.add_argument("--diff-probe-max", type=int, default=20,
                    help="K4 探针总数上限（默认 20）")
    # 默认开启 + 失败无感（方案原则 2）：以下能力默认开启，仅提供关闭开关。
    ap.add_argument("--no-diagnose", action="store_true",
                    help="P1 关闭：不生成失败根因诊断报告（默认开启）")
    ap.add_argument("--no-health-score", action="store_true",
                    help="pro E 关闭：不生成综合健康评分（默认开启）")
    ap.add_argument("--no-aggregate", action="store_true",
                    help="P2 关闭：不生成跨运行趋势聚合报告（默认开启）")
    ap.add_argument("--no-business-knowledge", action="store_true",
                    help="P0 关闭：detector 不自动发现/合并 business_knowledge.json（默认开启）")
    ap.add_argument("--no-implicit-constraints", action="store_true",
                    help="A3 关闭：detector 不探测软删除/乐观锁/唯一键/配置默认值等隐式约束（默认开启）")
    ap.add_argument("--no-request-constraints", action="store_true",
                    help="D1 关闭：detector 不把 @Size/@Pattern/@Min/@Max 写入请求侧约束（默认开启）")
    ap.add_argument("--min-interval-ms", type=int, default=0,
                    help="T1：runner 相邻请求最小间隔毫秒（默认 0 关闭）")
    ap.add_argument("--jitter-ms", type=int, default=0,
                    help="T1：请求间隔随机抖动上限毫秒（默认 0）")
    ap.add_argument("--lock-output", action="store_true",
                    help="T2：runner 对 output 目录加锁，避免并发实例交叉覆盖报告（默认关闭）")
    ap.add_argument("--strict-preflight", action="store_true",
                    help="Z4：执行前静态自检发现阻断级问题时以 3 退出（默认只告警）")
    ap.add_argument("--data-provenance", action="store_true",
                    help="D3：在 step 报告中输出值来源留痕（猜测值不参与通过证据）")
    ap.add_argument("--no-review-queue", action="store_true",
                    help="L4 关闭：不生成统一待人工确认队列（默认开启）")
    ap.add_argument("--no-artifact-audit", action="store_true",
                    help="A1 关闭：不执行产出物内容真实性门禁（默认开启）")
    # 第零批（假绿修复）：产出物门禁默认阻断，避免「报告质量 error 只告警」放过假绿。
    ap.add_argument("--strict-artifacts", dest="strict_artifacts", action="store_true",
                    default=True,
                    help="A1：产出物门禁发现 error 时阻断（返回 3）。默认开启（第零批）")
    ap.add_argument("--no-strict-artifacts", dest="strict_artifacts", action="store_false",
                    help="A1 降级：产出物门禁只写告警不阻断（恢复旧宽松口径）")
    ap.add_argument("--allow-observations", action="store_true",
                    help="N3 逃生口：仅有观察项（unknown 分类失败）的场景不阻断门禁（默认阻断）")
    ap.add_argument("--strict-rule-coverage", action="store_true",
                    help="A2：规则追溯存在缺口时阻断（返回 3）；默认只告警")
    ap.add_argument("--no-implicit-rules", dest="implicit_rules",
                    action="store_false", default=True,
                    help="A3 生成侧关闭：不按隐式约束修正断言（默认开启）")
    ap.add_argument("--html-report", dest="html_report", action="store_true",
                    default=True, help="L6 生成单文件静态 HTML 报告（默认开启，纯展示层）")
    ap.add_argument("--no-html-report", dest="html_report", action="store_false",
                    help="关闭 HTML 报告生成")
    # K2（借鉴 AI 接口测试平台第 5 篇）：缺陷确认 → 回归用例反哺（默认关闭）。
    ap.add_argument("--bug-regression", action="store_true",
                    help="K2 启用：执行后从已确认 real_bug 生成 bug_derived 回归用例（默认关闭）")
    ap.add_argument("--confirmed-bugs", default=None,
                    help="K2 人工确认清单 JSON；未提供时只输出候选清单，不生成用例")
    # K5（借鉴 AI 接口测试平台第 5 篇）：巡检清单收窄执行集合（默认不传，行为不变）。
    ap.add_argument("--inspection-manifest", default=None,
                    help="K5 巡检清单 JSON；提供时只执行清单内场景（定时由外部 CI/cron 触发）")
    return ap


def _load_prev_freshness(out_dir: Path) -> dict[str, dict]:
    """T4：读取上一轮 freshness 记录 —— 用上游清单 digest 识别「内容变了但 mtime 被保留」。"""
    prev: dict[str, dict] = {}
    path = out_dir / "artifact_freshness.json"
    if not path.is_file():
        return prev
    try:
        with open(path, encoding="utf-8") as f:
            for rec in (json.load(f) or {}).get("records", []) or []:
                prev[str(rec.get("stage", ""))] = rec
    except (OSError, ValueError) as exc:
        log.debug("  上一轮 freshness 记录读取失败，仅按 mtime 比对: %s", exc)
    return prev


def _freshness_gate(args: argparse.Namespace, state: _RunState, stage: str,
                    consumer: Path, producer: Path,
                    regenerated: bool = False) -> bool:
    """E1 新鲜度门禁：登记检查结果，不新鲜时按 --allow-stale 决定放行还是阻断。

    regenerated=True 表示消费方本轮已重新生成，此时不再做 digest 比对（N1）。
    """
    rec = _check_freshness(stage, consumer, producer, state.prev_freshness.get(stage),
                          consumer_regenerated=regenerated)
    state.freshness_records.append(rec)
    if rec.get("fresh") is False:
        if args.allow_stale:
            log.warning("  E1 新鲜度告警（--allow-stale 放行）: %s | %s",
                        rec.get("reason"), consumer)
            return True
        log.error("  E1 新鲜度门禁失败: %s | consumer=%s producer=%s",
                  rec.get("reason"), consumer, producer)
        return False
    return True


def _stage_detect_analyze(args: argparse.Namespace, out_dir: Path, repo_path: str,
                          state: _RunState) -> int | None:
    """Stage 1~2 与准备工作：git 前置校验、detector、analyzer、新鲜度门禁、N18 预测聚焦。

    提前终止返回退出码（2/3/4/5），正常走完返回 None。
    """
    # A2：checkpoint 门禁 —— 配置指纹一致才允许复用上游产物（invalidate_on_change）。
    state.fingerprint = config_fingerprint(args)
    _ckpt_fp = load_checkpoint(out_dir).get("fingerprint")

    def _may_skip(stage: str) -> bool:
        """产物存在时再校验配置指纹：一致/无历史 checkpoint 才允许跳过。"""
        return may_skip_stage(stage, _ckpt_fp, state.fingerprint)

    log.info("+--------------------------------------------------+")
    log.info("|  API Test Pipeline Orchestrator                  |")
    log.info("|  pipeline:  %-37s|", args.pipeline)
    log.info("|  runner:    %-37s|", args.runner)
    log.info("|  repo:      %-37s|", repo_path[:37])
    log.info("+--------------------------------------------------+")

    state.git_diff = args.git_diff

    if args.pipeline == "change_driven":
        if args.branch:
            log.info("--- Git 分支校验（默认只读）: %s ---", args.branch)
            if not _git_verify_branch(repo_path, args.branch, args.allow_checkout):
                log.error("  分支校验失败 -> 终止（避免分析错误代码）")
                return 2
            if not state.git_diff:
                state.git_diff = _git_diff_range(repo_path, args.branch)
                if state.git_diff:
                    log.info("  derived git_diff: %s", state.git_diff)
        elif state.git_diff:
            log.info("  explicit git_diff: %s", state.git_diff)
        elif args.change_context:
            log.info("  structured change_context: %s", args.change_context)
        else:
            log.error("  change_driven requires --branch or --git-diff or --change-context")
            return 2
    state.git_info = _git_base_head(repo_path, args.branch, state.git_diff)
    log.info("  git base/head: %s / %s", state.git_info.get("base_sha"),
             state.git_info.get("head_sha"))

    # Stage 1: detector
    det_dir = out_dir / "detector"
    _has_registry = det_dir.is_dir() and (det_dir / "api_registry.json").is_file()
    if args.skip_detector and _has_registry and _may_skip("detect"):
        log.info("--- Step 1: detector (skip) ---")
        state.ok_det = True
    else:
        if args.skip_detector and _has_registry:
            log.info("--- Step 1: detector (skip 失效，按指纹重新执行) ---")
        # P0-1 修复: change_driven 模式下 detector 始终做全量扫描，git diff 仅传给 analyzer 做影响选择。
        # 原因: registry 是全量 Controller 接口索引，是 analyzer 反向调用图传播的桥梁基础。
        # --focus 在 change_driven 下只作用于 analyzer 的 changed_files 过滤（影响选择），
        # 不再透传 detector 缩小 registry，避免 Service-only 变更的间接影响传播断裂。
        detector_focus = _detector_focus_for(args.pipeline, args.focus)
        if args.pipeline == "change_driven" and args.focus:
            log.info("  change_driven: --focus 仅用于收窄变更影响选择，registry 仍全量扫描")
        state.ok_det = step_detector(repo_path, detector_focus, out_dir, frontend=args.frontend,
                                     no_business_knowledge=args.no_business_knowledge,
                                     no_implicit_constraints=args.no_implicit_constraints,
                                     no_request_constraints=args.no_request_constraints)

    reg_path = out_dir / "detector" / "api_registry.json"
    if not state.ok_det or not reg_path.is_file():
        log.error("  detector failed -> abort")
        return 3
    write_checkpoint(out_dir, state.fingerprint, {"detect": True})

    # Stage 2: analyzer
    ana_dir = out_dir / "analyzer"
    _has_odg = ana_dir.is_dir() and (ana_dir / "odg.json").is_file()
    if args.skip_analyzer and _has_odg and _may_skip("impact"):
        log.info("--- Step 2: analyzer (skip) ---")
        state.ok_ana = True
        if args.pipeline == "change_driven" and args.focus:
            log.warning("  --skip-analyzer：--focus 无法作用于已有 change_context，已忽略")
    else:
        if args.skip_analyzer and _has_odg:
            log.info("--- Step 2: analyzer (skip 失效，按指纹重新执行) ---")
        analyzer_focus = args.focus if args.pipeline == "change_driven" else None
        state.ok_ana = step_analyzer(reg_path, state.git_diff, repo_path, out_dir, args.pipeline,
                                     git_diff_policy=args.git_diff_policy,
                                     focus=analyzer_focus,
                                     change_context=args.change_context)

    odg_path = out_dir / "analyzer" / "odg.json"
    enriched_path = out_dir / "analyzer" / "enriched_registry.json"

    # 证据治理指标：默认报告模式（不传 --strict），失败不阻断流水线。
    step_governance(odg_path, out_dir)
    state.cc_path = out_dir / "analyzer" / "change_context.json"
    if not state.ok_ana or not enriched_path.is_file():
        log.error("  analyzer failed -> abort")
        return 4
    write_checkpoint(out_dir, state.fingerprint, {"impact": True})

    # E1：产物新鲜度门禁 —— 下游消费上游产物前校验，防止用旧产物跑分析。
    # T4：读取上一轮的 freshness 记录，用其中的上游清单 digest 识别「内容变了但 mtime 被保留」
    state.prev_freshness = _load_prev_freshness(out_dir)

    # 仅在复用 analyzer 产物（skip-analyzer）时校验：odg/enriched 不得早于当前 registry
    if args.skip_analyzer and not _freshness_gate(
            args, state, "analyzer", enriched_path, reg_path):
        _write_freshness(out_dir, state.freshness_records)
        return 5

    # N18：风险分驱动回归优先级 —— 上一轮 focused_interfaces 并入 change_context，
    # 让高风险接口在变更回归中优先生成（仅 change_driven 生效，避免收窄全量覆盖）。
    if args.pipeline == "change_driven" and not args.no_predict_focus:
        _focus = _load_predict_focus(out_dir)
        if _focus:
            state.cc_path = _apply_predict_focus(state.cc_path, _focus, out_dir)
            log.info("  N18 predict focus: %d 个高风险接口已并入回归范围", len(_focus))
    return None


def _stage_modeling(args: argparse.Namespace, out_dir: Path, state: _RunState,
                    skip_modeler: bool, skip_neg_modeler: bool) -> int | None:
    """Stage 3~4：正向 modeler ‖ 负向 modeler、属性探索、K4 探针、执行前新鲜度门禁。

    --from-step 复用失败返回 6/7，场景产物早于上游返回 5，正常走完返回 None。
    """
    enriched_path = out_dir / "analyzer" / "enriched_registry.json"
    odg_path = out_dir / "analyzer" / "odg.json"
    ana_dir = out_dir / "analyzer"
    cc_path = state.cc_path

    # Stage 3 + 4: 正向 modeler ‖ 负向 modeler
    # A1：workflow.yaml:288-290 声明 parallel_group: modeling，此处真正并行。
    # 两者只读 enriched/odg/change_context，分别写 modeler/ 与 neg_modeler/，无写冲突。
    if args.pipeline == "functional":
        strategy = "functional_binding"
    elif args.pipeline == "change_driven":
        strategy = "auto"
    else:
        strategy = "odg_topology"

    def _run_modeler() -> bool:
        return step_modeler(
            enriched_path, odg_path, cc_path, args.user_stories, strategy, out_dir,
            flow_chains=args.flow_chains, flow_publish=args.flow_publish,
            samples=args.samples, flow_data=args.flow_data,
            flow_db=args.flow_db, trial_env=args.trial_env,
            implicit_rules=args.implicit_rules,
            flow_target=args.flow_target,
            fk_needs_input=args.fk_needs_input,
            diff_report=str(ana_dir / "diff_report.json")
            if (ana_dir / "diff_report.json").is_file() else None,
            strict_redlines=args.strict_redlines,
            strict_functional_binding=args.strict_functional_binding,
            pairwise_use_covertable=args.pairwise_use_covertable)

    def _run_neg_modeler() -> bool:
        return step_neg_modeler(enriched_path, odg_path, cc_path, out_dir,
                                business_state_rules=args.business_state_rules)

    if skip_modeler and skip_neg_modeler:
        log.info("--- Step 3/4: modeler + negative modeler (skip, from-step) ---")
        state.ok_mod = _has_yaml(out_dir / "modeler" / "scenarios")
        if not state.ok_mod:
            log.error("  from-step 复用失败：modeler 场景产物缺失")
            return 6
        # A11：--from-step runner 必须真正复用到负向/回归场景，不能默认视为成功
        state.ok_neg = _has_yaml(out_dir / "neg_modeler" / "scenarios")
        if not state.ok_neg:
            log.error("  from-step 复用失败：negative-modeler 场景产物缺失")
            return 7
    elif skip_modeler:
        log.info("--- Step 3: modeler (skip, from-step) ---")
        state.ok_mod = _has_yaml(out_dir / "modeler" / "scenarios")
        if not state.ok_mod:
            log.error("  from-step 复用失败：modeler 场景产物缺失")
            return 6
        state.ok_neg = _safe_call("negative modeler", _run_neg_modeler)
    elif skip_neg_modeler:
        state.ok_mod = _safe_call("modeler", _run_modeler)
        log.info("--- Step 4: negative modeler (skip, from-step) ---")
        state.ok_neg = _has_yaml(out_dir / "neg_modeler" / "scenarios")
        if not state.ok_neg:
            log.error("  from-step 复用失败：negative-modeler 场景产物缺失")
            return 7
    else:
        _parallel = run_parallel({"modeler": _run_modeler,
                                  "negative modeler": _run_neg_modeler})
        state.ok_mod = _parallel["modeler"]
        state.ok_neg = _parallel["negative modeler"]
    write_checkpoint(out_dir, state.fingerprint, {"model": state.ok_mod, "negmodel": state.ok_neg})

    # N15（可选）：属性探索 —— 为场景生成边界值回归变体，作为独立步骤默认关闭
    if args.property_explore:
        prop_out = out_dir / "modeler" / "scenarios" / "regression" / "property"
        cmd = [sys.executable,
               str(API_ROOT / "api-scenario-runner" / "scripts" / "property_explore.py"),
               "--scenarios", str(out_dir / "modeler" / "scenarios"),
               "--output", str(prop_out),
               "--max-variants", str(args.property_max_variants)]
        if args.property_include_writes:
            cmd.append("--include-writes")
        rc, _ = _run(cmd)
        log.info("  N15 property explore: %s", "OK" if rc == 0 else "FAIL")

    # K4（可选，默认关闭）：针对本次 diff 波及接口生成一次性变异探针。
    # 生成物写入独立目录，失败不阻断；探针场景随后追加进执行范围。
    if args.diff_probe:
        state.diff_probe_dir = step_diff_probe(out_dir, enriched_path, cc_path, args.repo_path,
                                               state.git_diff, args.diff_probe_max)

    # Stage 5 的输入：收集待执行场景目录（含 K4 探针场景），交给 _stage_execute 消费
    sc_dirs = _collect_scenario_dirs(out_dir / "modeler", out_dir / "neg_modeler")
    if state.diff_probe_dir and any((state.diff_probe_dir / "scenarios").rglob("*.yaml")):
        sc_dirs.append(state.diff_probe_dir / "scenarios")
    state.scenario_dirs = sc_dirs

    # E1：runner 消费场景前校验场景不得早于 analyzer 产物（模型生成失败时会复用旧场景）
    # N1：本轮已重新生成的场景目录不做 digest 比对，否则「上游真实变更 + 下游已重建」
    # 的正常二次运行会被误判 stale 并中止（--from-step/跳过分支仍按 digest 严格校验）。
    _regenerated = {
        "modeler": (not skip_modeler) and state.ok_mod,
        "neg_modeler": (not skip_neg_modeler) and state.ok_neg,
        "diff_probe": bool(state.diff_probe_dir),
    }
    _stale = [sd for sd in sc_dirs
              if not _freshness_gate(args, state, f"runner:{sd.parent.name}", sd,
                                     enriched_path,
                                     regenerated=_regenerated.get(sd.parent.name, False))]
    if _stale and not args.allow_stale:
        log.error("  E1 场景产物早于上游 registry，停止执行（可用 --allow-stale 放行）")
        _write_freshness(out_dir, state.freshness_records)
        return 5
    return None


def _stage_execute(args: argparse.Namespace, out_dir: Path, state: _RunState) -> None:
    """Stage 5：按 --runner 选择 engine/codegen 执行器、回填 Surefire、写 execute checkpoint。"""
    sc_dirs = state.scenario_dirs
    reg_path = out_dir / "detector" / "api_registry.json"

    # P0-2.3: 零场景只有在 change_driven 且变更范围内确实没有接口时才允许；
    # 其余情况（生成失败/全部过滤/产物丢失）必须阻断，避免假绿灯。
    _allow_empty = args.allow_empty or (
        args.pipeline == "change_driven" and _change_scope_is_empty(state.cc_path))
    if args.runner == "engine":
        state.ok_run, state.runner_out = step_engine_runner(
            sc_dirs, args.base_url, args.db_config, out_dir,
            registry_path=reg_path,
            allow_empty=_allow_empty,
            allow_schema_fail=args.allow_schema_fail,
            allow_weak_assertions=args.allow_weak_assertions,
            strict_observations=not args.allow_observations,
            bug_regression=args.bug_regression,
            confirmed_bugs=args.confirmed_bugs,
            inspection_manifest=args.inspection_manifest,
            min_interval_ms=args.min_interval_ms,
            jitter_ms=args.jitter_ms,
            lock_output=args.lock_output,
            strict_preflight=args.strict_preflight,
            data_provenance=args.data_provenance,
            allow_unanchored_db_asserts=args.allow_unanchored_db_asserts,
            allow_cleanup_failure=args.allow_cleanup_failure)
    else:
        cgo = args.codegen_output or str(out_dir / "codegen" / "generated")
        state.ok_run, state.runner_out = step_codegen_runner(
            sc_dirs, args.codegen_framework, cgo, out_dir,
            layout=args.codegen_layout,
            per_scenario=args.codegen_per_scenario,
            allow_empty=_allow_empty)
        # 若用户已在该目录跑过 mvn test，自动把 Surefire XML 回填为步骤级报告
        if state.runner_out:
            _import_codegen_surefire(state.runner_out)

    # K4：探针执行后统计强捕获 / 丢弃（只读，失败不阻断）
    if state.diff_probe_dir and state.runner_out:
        step_diff_probe_summary(state.diff_probe_dir, state.runner_out)

    write_checkpoint(out_dir, state.fingerprint, {"execute": state.ok_run})


def _stage_reports(args: argparse.Namespace, out_dir: Path, state: _RunState) -> None:
    """Stage 6 与报告收尾：feedback、诊断/健康分/覆盖缺口、聚合、评审队列、HTML 与产出物门禁。"""
    odg_path = out_dir / "analyzer" / "odg.json"
    reg_path = out_dir / "detector" / "api_registry.json"

    # Stage 6: feedback
    step_feedback(odg_path, state.runner_out, out_dir)

    # 失败根因诊断 + 综合健康评分 + 未覆盖端点清单（默认开启，失败无感，不阻断流水线）
    if not args.no_diagnose:
        step_diagnose(state.runner_out, reg_path, out_dir)
    if not args.no_health_score:
        step_health_score(state.runner_out, out_dir)
    step_coverage_gap(reg_path, state.runner_out, out_dir)

    # P2：跨运行趋势聚合（默认开启，失败无感）。扫描 engine 输出目录历史报告。
    if not args.no_aggregate:
        step_aggregate(state.runner_out, out_dir)

    # L4：统一待人工确认队列（默认开启，失败无感）
    if not args.no_review_queue:
        step_review_queue(state.runner_out, out_dir)

    # L6：单文件静态 HTML 报告（显式开启，纯展示层）
    if args.html_report:
        step_html_report(state.runner_out, out_dir)

    # A1：产出物内容真实性门禁（默认开启；第零批起 error 默认阻断，--no-strict-artifacts 降级为告警）
    if not args.no_artifact_audit:
        state.artifact_errors, state.artifact_rule_gaps = step_artifact_audit(
            out_dir, args.repo_path, reg_path, args.pipeline,
            args.strict_artifacts, args.strict_rule_coverage)

    # E1：新鲜度检查结果留档（passed/记录对账）
    _write_freshness(out_dir, state.freshness_records)


def _execute_stages(args: argparse.Namespace, out_dir: Path, repo_path: str,
                    state: _RunState, skip_modeler: bool,
                    skip_neg_modeler: bool) -> int | None:
    """Stage 1~6 的顺序编排：具体执行下沉到各阶段函数，这里只做错误码透传。

    正常走完返回 None（由收尾函数落报告与退出码）；需要提前终止时返回对应退出码。
    """
    rc = _stage_detect_analyze(args, out_dir, repo_path, state)
    if rc is not None:
        return rc
    rc = _stage_modeling(args, out_dir, state, skip_modeler, skip_neg_modeler)
    if rc is not None:
        return rc
    _stage_execute(args, out_dir, state)
    _stage_reports(args, out_dir, state)
    return None


def _finalize_run(args: argparse.Namespace, out_dir: Path, state: _RunState) -> int:
    """收尾：写 summary 与门禁决策、打印阶段横幅、按门禁与产物质量算最终退出码。"""
    ok_det, ok_ana = state.ok_det, state.ok_ana
    ok_mod, ok_neg, ok_run = state.ok_mod, state.ok_neg, state.ok_run
    runner_out = state.runner_out
    artifact_errors, artifact_rule_gaps = state.artifact_errors, state.artifact_rule_gaps
    _write_summary(out_dir, args.pipeline, args.runner, ok_det, ok_ana, ok_mod, ok_neg, ok_run, runner_out)
    # P0-2/P1：机器可读门禁决策（说明通过/阻断及全部触发原因）
    gate = _write_gate_decision(
        out_dir, args.pipeline,
        {"detector": ok_det, "analyzer": ok_ana, "modeler": ok_mod,
         "neg_modeler": ok_neg, "runner": ok_run},
        runner_out, state.git_info,
        strict_artifacts=args.strict_artifacts,
        strict_rule=args.strict_rule_coverage,
        allow_observations=args.allow_observations)
    summary_path = out_dir / "pipeline_summary.json"
    if summary_path.is_file():
        try:
            with open(summary_path, encoding="utf-8") as f:
                summary = json.load(f)
            summary["git"] = state.git_info
            summary["gate_decision"] = gate.get("decision")
            with open(summary_path, "w", encoding="utf-8") as f:
                json.dump(summary, f, ensure_ascii=False, indent=2)
        except (OSError, ValueError):
            pass

    log.info("+--------------------------------------------------+")
    log.info("|  Pipeline Finished                                |")
    log.info("+--------------------------------------------------+")
    log.info("|  detector:    %s", "OK" if ok_det else "FAIL")
    log.info("|  analyzer:    %s", "OK" if ok_ana else "FAIL")
    log.info("|  modeler:     %s", "OK" if ok_mod else "FAIL")
    log.info("|  neg_modeler: %s", "OK" if ok_neg else "FAIL")
    log.info("|  runner:      %s", "OK" if ok_run else "FAIL")
    log.info("+--------------------------------------------------+")
    log.info("|  output:      %s", str(out_dir))
    if runner_out:
        log.info("|  runner_out:  %s", str(runner_out))
    log.info("+--------------------------------------------------+")

    if artifact_errors and not args.strict_artifacts:
        log.warning("  产出物门禁：%d 处 error —— 已按 --no-strict-artifacts 降级为告警（见 artifact_audit.json）",
                    artifact_errors)
    if artifact_rule_gaps and not args.strict_rule_coverage:
        log.warning("  规则追溯：%d 个接口缺口 —— 报告质量告警，不阻断（见 artifact_audit.json）",
                    artifact_rule_gaps)
    stage_ok = ok_det and ok_ana and ok_mod and ok_neg and ok_run
    rc = 0 if (stage_ok and gate.get("decision") != "blocked") else 1
    # 第零批（假绿修复）：产出物门禁 error 默认阻断，返回 3 与「阶段失败 1」区分
    if stage_ok and args.strict_artifacts and artifact_errors:
        log.error("  产出物门禁：%d 处 error —— 默认阻断（返回 3，--no-strict-artifacts 可降级为告警）",
                  artifact_errors)
        rc = 3
    if stage_ok and args.strict_rule_coverage and artifact_rule_gaps:
        log.error("  规则追溯：%d 个接口缺口 —— --strict-rule-coverage 阻断（返回 3）",
                  artifact_rule_gaps)
        rc = 3
    return rc


def main(argv: list[str] | None = None) -> int:
    """入口：解析参数 → 环境检查 → --from-step 换算 → 执行阶段 → 收尾。"""
    args = build_arg_parser().parse_args(argv)

    # P1-9：解析参数后再做按阶段环境检查
    if not _ensure_environment(args):
        return 3

    # L3：--from-step 转成前置阶段的跳过标志；未提供时不改变任何默认行为。
    _from = resolve_from_step(args.from_step)
    if args.from_step:
        if _from["skip_detector"]:
            args.skip_detector = True
        if _from["skip_analyzer"]:
            args.skip_analyzer = True
        log.info("--- from-step=%s：跳过前置阶段并复用已有产物 ---", args.from_step)

    repo_path = args.repo_path
    if not os.path.isdir(repo_path):
        log.error("repo_path not found: %s", repo_path)
        return 2

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)

    state = _RunState()
    rc = _execute_stages(args, out_dir, repo_path, state,
                         skip_modeler=_from["skip_modeler"],
                         skip_neg_modeler=_from["skip_neg_modeler"])
    if rc is not None:
        return rc
    return _finalize_run(args, out_dir, state)


if __name__ == "__main__":
    # P2：未捕获异常必须落 traceback（旧实现直接抛出，CI 日志只剩一行 rc），
    # 且以非 0 退出，避免异常被误判为成功。
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log.error("流水线被用户中断")
        sys.exit(130)
    except Exception:
        log.exception("流水线异常终止（未捕获异常）")
        sys.exit(1)
