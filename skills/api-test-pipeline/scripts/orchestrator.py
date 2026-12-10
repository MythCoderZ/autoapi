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
import datetime as dt
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
log = logging.getLogger("pipeline")


SCRIPT_DIR = Path(__file__).resolve().parent
API_ROOT = SCRIPT_DIR.parent.parent

# 环境就绪检查（项目开始前）：bootstrap 位于 api-test-pipeline/（编排层），
# orchestrator 作为唯一入口做全量探测：核心 + 执行器 + 数据库 + 可选增强。
# 缺失依赖默认自动安装；自动安装失败则退出（不进入流水线）。
PIPELINE_ROOT = SCRIPT_DIR.parent  # api-test-pipeline
try:
    sys.path.insert(0, str(PIPELINE_ROOT))
    from bootstrap import ensure_deps
    if not ensure_deps(require_http=True, require_db=True,
                       optional=["tree_sitter", "tree_sitter_java"]):
        log.error("环境就绪检查未通过（自动安装失败），请手动安装缺失依赖后重试")
        sys.exit(3)
except ImportError:
    log.error("bootstrap 缺失，无法校验依赖；请确认 api-test-pipeline 包含 bootstrap.py")
    sys.exit(3)

# 与 detector/analyzer 共用的统计规则（Wilson 下界）
try:
    sys.path.insert(0, str(API_ROOT / "api-interface-detector" / "scripts"))
    from flow_rules import wilson_lower_bound  # noqa: E402
except ImportError:
    def wilson_lower_bound(successes: int, attempts: int, z: float = 1.96) -> float:
        import math
        if attempts <= 0:
            return 0.0
        p = max(0.0, min(1.0, successes / attempts))
        denom = 1 + z * z / attempts
        centre = p + z * z / (2 * attempts)
        margin = z * math.sqrt(p * (1 - p) / attempts + z * z / (4 * attempts * attempts))
        return max(0.0, (centre - margin) / denom)


def _run(cmd: list[str], cwd: str | None = None) -> tuple[int, str]:
    log.info("  $ %s", " ".join(cmd))
    try:
        result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=600)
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


def _git_ensure_branch(repo_path: str, branch: str) -> bool:
    try:
        r = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=repo_path,
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            log.error("  not a git repo: %s", repo_path)
            return False
        _run(["git", "fetch", "--all"], cwd=repo_path)
        local_check = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", "refs/heads/" + branch],
            cwd=repo_path, capture_output=True, timeout=10,
        )
        if local_check.returncode == 0:
            rc, _ = _run(["git", "checkout", branch], cwd=repo_path)
        else:
            rc, _ = _run(["git", "checkout", "-b", branch, "origin/" + branch], cwd=repo_path)
        if rc != 0:
            return False
        _run(["git", "pull"], cwd=repo_path)
        cur = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_path,
                             capture_output=True, text=True, timeout=10).stdout.strip()
        log.info("  current branch: %s", cur)
        return True
    except Exception as e:
        log.error("  git failed: %s", e)
        return False


def _git_diff_range(repo_path: str, branch: str) -> str | None:
    for main_branch in ("main", "master"):
        r = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", "refs/heads/" + main_branch],
            cwd=repo_path, capture_output=True, timeout=10,
        )
        if r.returncode == 0:
            return main_branch + "..." + branch
    return None


def step_detector(repo_path: str, focus: str | None, out_dir: Path,
                  frontend: str | None = None,
                  no_business_knowledge: bool = False) -> bool:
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
    # 上一次运行产生的 feedback.json 若存在，直接回灌剪枝/晋升
    fb = out_dir / "feedback" / "feedback.json"
    if fb.is_file():
        cmd += ["--feedback", str(fb)]
        log.info("  detector feedback: %s", fb)
    rc, _ = _run(cmd)
    return rc == 0


def step_analyzer(registry_path: Path, git_diff: str | None, repo_path: str | None,
                  out_dir: Path, pipeline_mode: str = "full") -> bool:
    log.info("=== Step 2: api-impact-analyzer ===")
    d = out_dir / "analyzer"
    d.mkdir(parents=True, exist_ok=True)
    mode = "change_driven" if pipeline_mode == "change_driven" else "full"
    cmd = [sys.executable, str(API_ROOT / "api-impact-analyzer" / "scripts" / "analyzer.py"),
           "--registry", str(registry_path), "--output", str(d),
           "--pipeline-mode", mode]
    if git_diff:
        cmd += ["--git-diff", git_diff]
    if repo_path:
        cmd += ["--repo-path", repo_path]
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
                 user_stories: str | None, strategy: str, out_dir: Path) -> bool:
    log.info("=== Step 3: api-scenario-modeler ===")
    d = out_dir / "modeler"
    d.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(API_ROOT / "api-scenario-modeler" / "scripts" / "modeler.py"),
           "--registry", str(registry_path), "--odg", str(odg_path),
           "--strategy", strategy, "--output", str(d)]
    if cc_path and cc_path.is_file():
        cmd += ["--change-context", str(cc_path)]
    if user_stories:
        cmd += ["--user-stories", user_stories]
    rc, _ = _run(cmd)
    return rc == 0


def step_neg_modeler(registry_path: Path, odg_path: Path, cc_path: Path | None, out_dir: Path) -> bool:
    log.info("=== Step 4: api-negative-scenario-modeler ===")
    d = out_dir / "neg_modeler"
    d.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(API_ROOT / "api-negative-scenario-modeler" / "scripts" / "neg_modeler.py"),
           "--registry", str(registry_path), "--odg", str(odg_path), "--output", str(d)]
    if cc_path and cc_path.is_file():
        cmd += ["--change-context", str(cc_path)]
    rc, _ = _run(cmd)
    return rc == 0


def _collect_scenario_dirs(*dirs: Path) -> list[Path]:
    result = []
    for d in dirs:
        sub = d / "scenarios"
        if sub.is_dir():
            result.append(sub)
    return result


def _has_yaml(root: Path) -> bool:
    """目录下是否存在场景 yaml（用于 --from-step 复用产物校验）。"""
    if not root.is_dir():
        return False
    return any(p.is_file() for p in root.rglob("*.yaml")) or \
        any(p.is_file() for p in root.rglob("*.yml"))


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


def _newest_mtime(path: Path) -> float | None:
    """产物最新时间戳：文件取自身 mtime，目录取内含 yaml/json 的最大 mtime。"""
    if path.is_file():
        return path.stat().st_mtime
    if path.is_dir():
        times = [p.stat().st_mtime for pat in ("*.yaml", "*.yml", "*.json")
                 for p in path.rglob(pat) if p.is_file()]
        return max(times, default=None)
    return None


def _check_freshness(stage: str, consumer: Path, producer: Path) -> dict:
    """E1 产物新鲜度：消费方产物不得早于上游产物（防用旧产物跑分析）。"""
    cm = _newest_mtime(consumer)
    pm = _newest_mtime(producer)
    record: dict[str, Any] = {
        "stage": stage,
        "consumer": str(consumer),
        "producer": str(producer),
        "fresh": None,
    }
    if cm is None or pm is None:
        record["reason"] = "产物缺失，跳过新鲜度比对"
        return record
    record["fresh"] = cm + 1e-6 >= pm
    record["consumer_mtime"] = dt.datetime.fromtimestamp(
        cm, dt.timezone.utc).isoformat()
    record["producer_mtime"] = dt.datetime.fromtimestamp(
        pm, dt.timezone.utc).isoformat()
    if not record["fresh"]:
        record["reason"] = "消费方产物早于上游产物（疑似用旧产物跑分析）"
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


def step_engine_runner(scenario_dirs: list[Path], base_url: str, db_config: str | None,
                       out_dir: Path, registry_path: Path | None = None) -> tuple[bool, Path]:
    log.info("=== Step 5a: engine_runner (Python requests) ===")
    d = out_dir / "engine"
    d.mkdir(parents=True, exist_ok=True)
    if not scenario_dirs:
        log.warning("  no scenario dirs -> skip")
        return True, d

    merged = d / "all_scenarios"
    if merged.is_dir():
        shutil.rmtree(merged)
    merged.mkdir(parents=True, exist_ok=True)
    for sd in scenario_dirs:
        for root, _, files in os.walk(sd):
            for f in files:
                if f.endswith((".yaml", ".yml")):
                    src = os.path.join(root, f)
                    dest = merged / f
                    if not dest.exists():
                        shutil.copy2(src, dest)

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

    # N2 隔离执行闭环：主回归（main）跳过隔离簇，避免 flaky 反复红灯淹没信号。
    cmd = base_cmd + ["--output", str(d), "--suite", "main"]
    rc, _ = _run(cmd)
    # rc==3 表示用例结构问题（schema/hermetic），异常场景已跳过，不阻断流水线；
    # 仅非预期退出码（如崩溃）才判本步失败。
    if rc == 3:
        log.warning("  engine_runner 返回 3（用例结构问题，已跳过异常场景，不阻断流水线）")
    elif rc != 0:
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
                        per_scenario: bool = False) -> tuple[bool, Path]:
    log.info("=== Step 5b: codegen_runner (Java + TestNG) ===")
    d = out_dir / "codegen"
    d.mkdir(parents=True, exist_ok=True)
    if not scenario_dirs:
        log.warning("  no scenario dirs -> skip")
        return True, d

    merged = d / "all_scenarios"
    if merged.is_dir():
        shutil.rmtree(merged)
    merged.mkdir(parents=True, exist_ok=True)
    for sd in scenario_dirs:
        for root, _, files in os.walk(sd):
            for f in files:
                if f.endswith((".yaml", ".yml")):
                    src = os.path.join(root, f)
                    shutil.copy2(src, merged / f)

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
                if not f.endswith((".yaml", ".yml")):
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
    if len(cmd) <= 4:
        log.info("  无可用输入 -> skip review_queue")
        return
    rc, _ = _run(cmd)
    log.info("  review_queue: %s", "OK" if rc == 0 else "WARN (rc=%s, 不阻断)" % rc)


def step_html_report(runner_out: Path | None, out_dir: Path) -> None:
    """L6：单文件静态 HTML 报告（显式开启，失败无感）。"""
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
        except Exception:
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
                    edge_map[ek]["appearances"] += 1
                    if a_ok and b_ok:
                        edge_map[ek]["passed"] += 1
                    elif a_ok and not b_ok:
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
    with open(out_dir / "pipeline_summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)


def main() -> int:
    ap = argparse.ArgumentParser(description="api-test-pipeline orchestrator")
    ap.add_argument("--pipeline", required=True, choices=["change_driven", "functional", "full"])
    ap.add_argument("--repo-path", required=True)
    ap.add_argument("--branch", default=None)
    ap.add_argument("--git-diff", default=None)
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
                    help="定向扫描 glob（逗号分隔），透传 detector --focus")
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
    # 默认开启 + 失败无感（方案原则 2）：以下能力默认开启，仅提供关闭开关。
    ap.add_argument("--no-diagnose", action="store_true",
                    help="P1 关闭：不生成失败根因诊断报告（默认开启）")
    ap.add_argument("--no-health-score", action="store_true",
                    help="pro E 关闭：不生成综合健康评分（默认开启）")
    ap.add_argument("--no-aggregate", action="store_true",
                    help="P2 关闭：不生成跨运行趋势聚合报告（默认开启）")
    ap.add_argument("--no-business-knowledge", action="store_true",
                    help="P0 关闭：detector 不自动发现/合并 business_knowledge.json（默认开启）")
    ap.add_argument("--no-review-queue", action="store_true",
                    help="L4 关闭：不生成统一待人工确认队列（默认开启）")
    ap.add_argument("--html-report", action="store_true",
                    help="L6 生成单文件静态 HTML 报告（默认关，纯展示层）")
    args = ap.parse_args()

    # L3：--from-step 转成前置阶段的跳过标志；未提供时不改变任何默认行为。
    _from_idx = -1
    _STAGES = ["detector", "analyzer", "modeler", "neg-modeler", "runner"]
    if args.from_step:
        _from_idx = _STAGES.index(args.from_step)
        if _from_idx > 0:
            args.skip_detector = True
        if _from_idx > 1:
            args.skip_analyzer = True
        log.info("--- from-step=%s：跳过前置阶段并复用已有产物 ---", args.from_step)
    skip_modeler = _from_idx > 2
    skip_neg_modeler = _from_idx > 3

    repo_path = args.repo_path
    if not os.path.isdir(repo_path):
        log.error("repo_path not found: %s", repo_path)
        return 2

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)

    log.info("+--------------------------------------------------+")
    log.info("|  API Test Pipeline Orchestrator                  |")
    log.info("|  pipeline:  %-37s|", args.pipeline)
    log.info("|  runner:    %-37s|", args.runner)
    log.info("|  repo:      %-37s|", repo_path[:37])
    log.info("+--------------------------------------------------+")

    git_diff = args.git_diff

    if args.pipeline == "change_driven":
        if args.branch:
            log.info("--- Git checkout: %s ---", args.branch)
            if not _git_ensure_branch(repo_path, args.branch):
                log.warning("  branch checkout failed, continue on current")
            if not git_diff:
                git_diff = _git_diff_range(repo_path, args.branch)
                if git_diff:
                    log.info("  derived git_diff: %s", git_diff)
        elif git_diff:
            log.info("  explicit git_diff: %s", git_diff)
        else:
            log.error("  change_driven requires --branch or --git-diff")
            return 2

    # Stage 1: detector
    if args.skip_detector:
        det_dir = out_dir / "detector"
        log.info("--- Step 1: detector (skip) ---")
        ok_det = det_dir.is_dir() and (det_dir / "api_registry.json").is_file()
    else:
        # change_driven 增强: 用户没显式传 --focus 时，从 git diff 自动推导 detector --focus
        _detector_focus = args.focus
        if args.pipeline == "change_driven" and not _detector_focus and git_diff:
            try:
                _r = subprocess.run(
                    ["git", "diff", "--name-only", git_diff],
                    cwd=repo_path, capture_output=True, text=True, timeout=30,
                )
                if _r.returncode == 0:
                    _java_changed = [
                        l.strip() for l in _r.stdout.splitlines()
                        if l.strip().endswith(".java")
                    ]
                    if _java_changed:
                        _detector_focus = ",".join(_java_changed)
                        log.info("  change_driven 自动推导 detector --focus: %d 个变更 .java 文件",
                                 len(_java_changed))
            except Exception as exc:
                log.info("  change_driven 自动 focus 推导失败（降级全量）: %s", exc)
        ok_det = step_detector(repo_path, _detector_focus, out_dir, frontend=args.frontend,
                               no_business_knowledge=args.no_business_knowledge)

    reg_path = out_dir / "detector" / "api_registry.json"
    if not ok_det or not reg_path.is_file():
        log.error("  detector failed -> abort")
        return 3

    # Stage 2: analyzer
    if args.skip_analyzer:
        ana_dir = out_dir / "analyzer"
        log.info("--- Step 2: analyzer (skip) ---")
        ok_ana = ana_dir.is_dir() and (ana_dir / "odg.json").is_file()
    else:
        ok_ana = step_analyzer(reg_path, git_diff, repo_path, out_dir, args.pipeline)

    odg_path = out_dir / "analyzer" / "odg.json"
    enriched_path = out_dir / "analyzer" / "enriched_registry.json"

    # 证据治理指标：默认报告模式（不传 --strict），失败不阻断流水线。
    step_governance(odg_path, out_dir)
    cc_path = out_dir / "analyzer" / "change_context.json"
    if not ok_ana or not enriched_path.is_file():
        log.error("  analyzer failed -> abort")
        return 4

    # E1：产物新鲜度门禁 —— 下游消费上游产物前校验，防止用旧产物跑分析。
    freshness_records: list[dict] = []

    def _freshness_gate(stage: str, consumer: Path, producer: Path) -> bool:
        rec = _check_freshness(stage, consumer, producer)
        freshness_records.append(rec)
        if rec.get("fresh") is False:
            if args.allow_stale:
                log.warning("  E1 新鲜度告警（--allow-stale 放行）: %s | %s",
                            rec.get("reason"), consumer)
                return True
            log.error("  E1 新鲜度门禁失败: %s | consumer=%s producer=%s",
                      rec.get("reason"), consumer, producer)
            return False
        return True

    # 仅在复用 analyzer 产物（skip-analyzer）时校验：odg/enriched 不得早于当前 registry
    if args.skip_analyzer and not _freshness_gate(
            "analyzer", enriched_path, reg_path):
        _write_freshness(out_dir, freshness_records)
        return 5

    # N18：风险分驱动回归优先级 —— 上一轮 focused_interfaces 并入 change_context，
    # 让高风险接口在变更回归中优先生成（仅 change_driven 生效，避免收窄全量覆盖）。
    if args.pipeline == "change_driven" and not args.no_predict_focus:
        _focus = _load_predict_focus(out_dir)
        if _focus:
            cc_path = _apply_predict_focus(cc_path, _focus, out_dir)
            log.info("  N18 predict focus: %d 个高风险接口已并入回归范围", len(_focus))

    # Stage 3: modeler
    if args.pipeline == "functional":
        strategy = "functional_binding"
    elif args.pipeline == "change_driven":
        strategy = "auto"
    else:
        strategy = "odg_topology"
    if skip_modeler:
        log.info("--- Step 3: modeler (skip, from-step) ---")
        ok_mod = _has_yaml(out_dir / "modeler" / "scenarios")
        if not ok_mod:
            log.error("  from-step 复用失败：modeler 场景产物缺失")
            return 6
    else:
        ok_mod = step_modeler(enriched_path, odg_path, cc_path, args.user_stories, strategy, out_dir)

    # Stage 4: negative modeler
    if skip_neg_modeler:
        log.info("--- Step 4: negative modeler (skip, from-step) ---")
        ok_neg = True
    else:
        ok_neg = step_neg_modeler(enriched_path, odg_path, cc_path, out_dir)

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

    # Stage 5: runner
    sc_dirs = _collect_scenario_dirs(out_dir / "modeler", out_dir / "neg_modeler")

    # E1：runner 消费场景前校验场景不得早于 analyzer 产物（模型生成失败时会复用旧场景）
    _stale = [sd for sd in sc_dirs
              if not _freshness_gate(f"runner:{sd.parent.name}", sd, enriched_path)]
    if _stale and not args.allow_stale:
        log.error("  E1 场景产物早于上游 registry，停止执行（可用 --allow-stale 放行）")
        _write_freshness(out_dir, freshness_records)
        return 5

    ok_run = False
    runner_out: Path | None = None
    if args.runner == "engine":
        ok_run, runner_out = step_engine_runner(sc_dirs, args.base_url, args.db_config, out_dir,
                                                registry_path=reg_path)
    else:
        cgo = args.codegen_output or str(out_dir / "codegen" / "generated")
        ok_run, runner_out = step_codegen_runner(sc_dirs, args.codegen_framework, cgo, out_dir,
                                                 layout=args.codegen_layout,
                                                 per_scenario=args.codegen_per_scenario)
        # 若用户已在该目录跑过 mvn test，自动把 Surefire XML 回填为步骤级报告
        if runner_out:
            _import_codegen_surefire(runner_out)

    # Stage 6: feedback
    step_feedback(odg_path, runner_out, out_dir)

    # 失败根因诊断 + 综合健康评分 + 未覆盖端点清单（默认开启，失败无感，不阻断流水线）
    if not args.no_diagnose:
        step_diagnose(runner_out, reg_path, out_dir)
    if not args.no_health_score:
        step_health_score(runner_out, out_dir)
    step_coverage_gap(reg_path, runner_out, out_dir)

    # P2：跨运行趋势聚合（默认开启，失败无感）。扫描 engine 输出目录历史报告。
    if not args.no_aggregate:
        step_aggregate(runner_out, out_dir)

    # L4：统一待人工确认队列（默认开启，失败无感）
    if not args.no_review_queue:
        step_review_queue(runner_out, out_dir)

    # L6：单文件静态 HTML 报告（显式开启，纯展示层）
    if args.html_report:
        step_html_report(runner_out, out_dir)

    # E1：新鲜度检查结果留档（passed/记录对账）
    _write_freshness(out_dir, freshness_records)

    _write_summary(out_dir, args.pipeline, args.runner, ok_det, ok_ana, ok_mod, ok_neg, ok_run, runner_out)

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

    return 0 if (ok_det and ok_ana and ok_mod and ok_neg and ok_run) else 1


if __name__ == "__main__":
    sys.exit(main())
