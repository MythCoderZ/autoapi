"""2026-12-21 审查文档第 12.7 节「新发现问题与遗留」回归测试。

覆盖（N/N 高优先 → M 中优先 → L 低优先）：
  - N1 新鲜度 digest 不得误杀「上游变更 + 下游已重建」的正常重跑
  - N2 DB 断言失败必须计入 real_bug（不再落 unknown 观察项）
  - N3 观察项场景（observed_scenarios>0）门禁默认阻断，--allow-observations 放行
  - M1 detector 把 feedback 落盘为 registry["_feedback"]，快照可离线重放剪枝
  - M2 checkpoint 指纹纳入代码版本（新提交必须让指纹变化）
  - M3 modeler 侧 pairwise 把截断上限交给 meta（degraded 显式标注）
  - M4 清理 SQL 走参数绑定，字面量引号闭合无法改写语句结构
  - M5 非幂等方法收到 5xx 不重试（幂等方法仍按 on_error_only 重试）
  - L1 verify_artifacts 与 orchestrator 的 strict 默认口径一致
  - L2 governance_metrics 字符串置信度按 high/medium/low 映射
  - L3 git range 语法校验（不得以 '-' 开头或含空白）
  - L4 条件表达式改 AST 白名单求值（无 eval）
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
PIPELINE_SCRIPTS = ROOT / "skills" / "api-test-pipeline" / "scripts"
RUNNER_SCRIPTS = ROOT / "skills" / "api-scenario-runner" / "scripts"
MODELER_SCRIPTS = ROOT / "skills" / "api-scenario-modeler" / "scripts"
ANALYZER_SCRIPTS = ROOT / "skills" / "api-impact-analyzer" / "scripts"
DETECTOR_SCRIPTS = ROOT / "skills" / "api-interface-detector" / "scripts"
for _p in (PIPELINE_SCRIPTS, RUNNER_SCRIPTS, MODELER_SCRIPTS,
           ANALYZER_SCRIPTS, DETECTOR_SCRIPTS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _load_module(name: str, path: Path):
    """按文件路径加载独立脚本模块（避免同名模块串味）。"""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


# ── N1 新鲜度 digest ────────────────────────────────────────────────

class TestFreshnessRegenerated:
    """N1：上游内容变化 + 下游本轮已重建 → 必须判 fresh。"""

    def _pair(self, tmp_path: Path):
        producer = tmp_path / "enriched_registry.json"
        consumer = tmp_path / "scenarios"
        consumer.mkdir()
        # 先写上游、后写下游：模拟「下游产物是在上游之后生成的」
        producer.write_text('{"v": 1}', encoding="utf-8")
        (consumer / "a.yaml").write_text("id: a\n", encoding="utf-8")
        return producer, consumer

    def test_regenerated_consumer_is_fresh_when_upstream_changed(self, tmp_path: Path):
        import os

        import orchestrator

        producer, consumer = self._pair(tmp_path)
        first = orchestrator._check_freshness("runner:modeler", consumer, producer)
        assert first["fresh"] is True
        st = producer.stat()

        # 第二轮：上游内容真实变更（代码变更，mtime 被还原），下游本轮已重新生成
        producer.write_text('{"v": 2}', encoding="utf-8")
        os.utime(producer, ns=(st.st_atime_ns, st.st_mtime_ns))
        (consumer / "a.yaml").write_text("id: a2\n", encoding="utf-8")

        second = orchestrator._check_freshness(
            "runner:modeler", consumer, producer, first, consumer_regenerated=True)
        assert second["fresh"] is True
        assert second.get("consumer_regenerated") is True

        # 同一状态下若不声明「已重建」，则必须靠 digest 判 stale
        third = orchestrator._check_freshness("runner:modeler", consumer, producer, first)
        assert third["fresh"] is False
        assert "digest" in third["reason"]

    def test_reused_consumer_still_stale_on_digest_change(self, tmp_path: Path):
        """复用（未重建）消费方时 digest 校验仍然生效。"""
        import os

        import orchestrator

        producer, consumer = self._pair(tmp_path)
        first = orchestrator._check_freshness("runner:modeler", consumer, producer)
        assert first["fresh"] is True
        st = producer.stat()
        # 内容变化但 mtime 被还原：mtime 判不出来，只能靠 digest 拦下
        producer.write_text('{"v": 2}', encoding="utf-8")
        os.utime(producer, ns=(st.st_atime_ns, st.st_mtime_ns))
        second = orchestrator._check_freshness("runner:modeler", consumer, producer, first)
        assert second["fresh"] is False
        assert "digest" in second["reason"]


# ── N2 DB 断言失败分类 ──────────────────────────────────────────────

class TestDbAssertionDefect:
    """N2：HTTP 断言通过但 DB 断言失败 → real_bug（不再吞成观察项）。"""

    def test_db_failed_step_is_real_bug(self):
        from engine import step_executor as se

        step = {"name": "create_order", "method": "POST", "path": "/api/orders",
                "assertions": {"status_code": 200}, "tags": []}
        sr = {
            "http_response": {"status_code": 200},
            "assertions": [{"type": "jsonpath", "operator": "eq", "path": "$.code",
                            "passed": True, "expected": 0, "actual": 0}],
            "db_results": [{"type": "db", "table": "t_order", "operator": "eq",
                            "state": "failed", "expected": 1, "actual": 2}],
        }
        result = se._classify_failure(sr, step, [])
        assert result["category"] == "real_bug"
        assert any("t_order" in e for e in result["evidence"])

    def test_db_unavailable_is_not_defect(self):
        from engine import step_executor as se

        step = {"name": "q", "method": "GET", "path": "/api/x",
                "assertions": {"status_code": 200}, "tags": []}
        sr = {
            "http_response": {"status_code": 200},
            "assertions": [],
            "db_results": [{"type": "db", "table": "t", "state": "unavailable",
                            "details": "DB 未连接"}],
        }
        assert se._classify_failure(sr, step, [])["category"] != "real_bug"


# ── N3 观察项门禁 ──────────────────────────────────────────────────

class TestObservedScenarioGate:
    """N3：只有观察项失败的场景默认阻断，--allow-observations 显式放行。"""

    def _report(self, directory: Path) -> None:
        payload = {
            "run_id": "r",
            "observed_scenarios": 1,
            "scenarios": [{"scenario_id": "s1", "status": "passed_with_skips"}],
        }
        (directory / "execution_report.json").write_text(
            json.dumps(payload), encoding="utf-8")

    def test_observed_scenarios_block_by_default(self, tmp_path: Path):
        import orchestrator

        self._report(tmp_path)
        gate = orchestrator._write_gate_decision(
            tmp_path, "full", {"runner": True}, tmp_path, {})
        assert gate["decision"] == "blocked"
        assert "observed_scenarios:1" in gate["blockers"]

    def test_allow_observations_downgrades_to_advisory(self, tmp_path: Path):
        import orchestrator

        self._report(tmp_path)
        gate = orchestrator._write_gate_decision(
            tmp_path, "full", {"runner": True}, tmp_path, {},
            allow_observations=True)
        assert gate["decision"] == "passed"
        assert "observed_scenarios:1" in gate["advisories"]

    def test_cli_flag_registered(self):
        import orchestrator

        args = orchestrator.build_arg_parser().parse_args(
            ["--pipeline", "full", "--repo-path", "."])
        assert args.allow_observations is False


# ── M1 feedback 进入 registry 快照 ─────────────────────────────────

class TestFeedbackSnapshot:
    """M1：detector 落盘 _feedback，快照重放才能复现剪枝。"""

    def test_snapshot_carries_feedback(self, tmp_path: Path):
        import flow_metrics

        registry = tmp_path / "api_registry.json"
        registry.write_text(json.dumps({
            "interfaces": [],
            "param_flows": [],
            "_feedback": {"edges": [{"from": "a", "to": "b"}]},
        }), encoding="utf-8")
        snapshot = flow_metrics.snapshot_from_registry(registry)
        assert snapshot["feedback"]["edges"] == [{"from": "a", "to": "b"}]

    def test_detector_persists_feedback_into_registry(self):
        src = (DETECTOR_SCRIPTS / "detector.py").read_text(encoding="utf-8")
        assert 'registry["_feedback"] = feedback' in src, \
            "detector 必须把 --feedback 落盘为 registry['_feedback']"


# ── M2 checkpoint 指纹纳入代码版本 ─────────────────────────────────

def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True)


def _args(repo: Path, branch: str | None = None, git_diff: str | None = None):
    return argparse.Namespace(
        repo_path=str(repo), frontend=None, pipeline="full", branch=branch,
        git_diff=git_diff, change_context=None, focus=None, user_stories=None,
        flow_chains=None, runner="engine", codegen_framework=None)


class TestCheckpointFingerprint:
    """M2：同一分支的新提交必须让指纹变化，避免 --from-step 复用旧产物。"""

    def test_new_commit_changes_fingerprint(self, tmp_path: Path):
        import orchestrator

        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init")
        (repo / "a.txt").write_text("1", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "first")
        fp1 = orchestrator.config_fingerprint(_args(repo))

        (repo / "a.txt").write_text("2", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "second")
        fp2 = orchestrator.config_fingerprint(_args(repo))

        assert fp1 != fp2, "新提交必须让 checkpoint 指纹变化"

    def test_non_git_path_keeps_fingerprint_stable(self, tmp_path: Path):
        import orchestrator

        plain = tmp_path / "plain"
        plain.mkdir()
        assert orchestrator.config_fingerprint(_args(plain)) == \
            orchestrator.config_fingerprint(_args(plain))


# ── M3 pairwise 截断显式化 ──────────────────────────────────────────

class TestModelerPairwiseLimit:
    """M3：modeler 侧不再 combos[:20] 静默切片，截断由 meta 标注 degraded。"""

    def test_modeler_passes_max_combinations(self, monkeypatch):
        import modeler

        captured: dict = {}

        def fake_meta(params, **kwargs):
            captured.update(kwargs)
            return {"combinations": [{"a": 1}], "degraded": False, "note": ""}

        monkeypatch.setattr(modeler, "_pairwise_meta", fake_meta)
        monkeypatch.setattr(modeler, "load_params_from_registry",
                            lambda intf: {"a": [1, 2], "b": ["x", "y"]})
        intf = {"id": "POST /api/x", "controller": "XController", "method": "POST",
                "full_path": "/api/x", "request": {}}
        modeler._build_pairwise_steps(intf, {})
        assert captured.get("max_combinations") == 20

    def test_large_space_truncation_is_degraded(self):
        import pairwise

        params = {f"p{i}": list(range(6)) for i in range(4)}
        meta = pairwise.generate_pairwise_meta(params, max_combinations=20)
        assert len(meta["combinations"]) <= 20
        assert meta["degraded"] is True
        assert meta["uncovered_pairs"]


# ── M4 清理 SQL 参数绑定 ────────────────────────────────────────────

class _FakeCursor:
    def __init__(self, sink: list):
        self.sink = sink
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.sink.append((sql, params))


class _FakeConn:
    def __init__(self):
        self.sink: list = []
        self.closed = 0

    def cursor(self):
        return _FakeCursor(self.sink)

    def commit(self):
        return None


class TestCleanupSqlParameterized:
    """M4：清理 SQL 的值只以绑定参数进入，字面量引号闭合无法改写语句。"""

    def test_quote_injection_is_bound_not_inlined(self, tmp_path: Path):
        from engine.db_helper import DbHelper, _parameterize_cleanup_sql
        from engine.variable_pool import VariablesPool

        pool = VariablesPool()
        pool.set("x", "a' OR '1'='1")
        sql, params = _parameterize_cleanup_sql("DELETE FROM t WHERE name='${x}'", pool)
        assert sql == "DELETE FROM t WHERE name='%s'"
        assert params == ("a' OR '1'='1",)

        helper = DbHelper(None)
        helper._conn = _FakeConn()
        record = helper.execute_cleanup("DELETE FROM t WHERE name='${x}'", pool)
        assert record["passed"] is True
        executed_sql, executed_params = helper._conn.sink[0]
        assert "OR '1'='1" not in executed_sql
        assert executed_params == ("a' OR '1'='1",)

    def test_ctx_placeholder_is_bound(self):
        from engine.db_helper import _parameterize_cleanup_sql
        from engine.variable_pool import VariablesPool

        pool = VariablesPool()
        pool.set_context_response("POST /api/orders", {"data": {"id": 42}})
        sql, params = _parameterize_cleanup_sql(
            "DELETE FROM t_order WHERE id = ${ctx:POST /api/orders:data.id}", pool)
        assert sql == "DELETE FROM t_order WHERE id = %s"
        # ctx 引用按字符串解析（与 variable_pool.resolve 口径一致），以绑定参数传入
        assert params == ("42",)

    def test_no_variable_keeps_statement(self):
        from engine.db_helper import _parameterize_cleanup_sql

        sql, params = _parameterize_cleanup_sql("DELETE FROM t WHERE id=1", None)
        assert sql == "DELETE FROM t WHERE id=1"
        assert params == ()


# ── M5 非幂等 5xx 不重试 ───────────────────────────────────────────

class TestNonIdempotentNoRetryOn5xx:
    """M5：POST 收到 5xx 不重试（服务端可能已提交）；GET 仍按配置重试。"""

    def _run(self, monkeypatch, method: str) -> int:
        import requests
        from engine import step_executor as se
        from engine.auth_handler import AuthHandler
        from engine.db_helper import DbHelper
        from engine.variable_pool import VariablesPool

        calls = {"n": 0}

        def fake_request(*args, **kwargs):
            calls["n"] += 1
            resp = requests.Response()
            resp.status_code = 500
            resp._content = b'{"code": 500}'
            resp.headers["Content-Type"] = "application/json"
            return resp

        monkeypatch.setattr(se, "_do_http_request", fake_request)
        pool = VariablesPool()
        step = {
            "name": f"{method.lower()}_step",
            "method": method,
            "path": "/api/orders",
            "request": {"body": {"id": 1}} if method == "POST" else {"query": {"id": 1}},
            "assertions": {"status_code": 200},
            "retry": {"max_attempts": 3, "interval_ms": 0, "on_error_only": True},
        }
        se.execute_step(step, "http://localhost:8080", pool,
                        AuthHandler(pool), DbHelper(None))
        return calls["n"]

    def test_post_5xx_not_retried(self, monkeypatch):
        assert self._run(monkeypatch, "POST") == 1

    def test_get_5xx_still_retried(self, monkeypatch):
        assert self._run(monkeypatch, "GET") == 3


# ── L1 verify_artifacts 默认口径 ───────────────────────────────────

class TestVerifyArtifactsDefault:
    """L1：独立脚本与编排层一致，error 默认阻断（--no-strict 才降级）。"""

    def test_script_strict_default_true(self, tmp_path: Path, monkeypatch):
        import verify_artifacts as va

        captured: dict = {}
        monkeypatch.setattr(va, "run", lambda args: (captured.update(vars(args)) or {}, 0))
        monkeypatch.setattr(sys, "argv",
                            ["verify_artifacts.py", "--output", str(tmp_path)])
        assert va.main() == 0
        assert captured["strict"] is True

    def test_no_strict_opt_out(self, tmp_path: Path, monkeypatch):
        import verify_artifacts as va

        captured: dict = {}
        monkeypatch.setattr(va, "run", lambda args: (captured.update(vars(args)) or {}, 0))
        monkeypatch.setattr(sys, "argv",
                            ["verify_artifacts.py", "--output", str(tmp_path), "--no-strict"])
        assert va.main() == 0
        assert captured["strict"] is False

    def test_orchestrator_function_default_matches_cli(self):
        import inspect

        import orchestrator

        default = inspect.signature(
            orchestrator.step_artifact_audit).parameters["strict_artifacts"].default
        assert default is True
        args = orchestrator.build_arg_parser().parse_args(
            ["--pipeline", "full", "--repo-path", "."])
        assert args.strict_artifacts is True


# ── L2 字符串置信度映射 ────────────────────────────────────────────

class TestGovernanceConfidenceLabels:
    """L2：high/medium/low 必须映射为 0.9/0.6/0.3，否则高置信未验证边漏计。"""

    def test_high_label_counts_as_evidence_missing(self):
        gm = _load_module("governance_metrics",
                          ANALYZER_SCRIPTS / "governance_metrics.py")
        odg = {"edges": [
            {"from": "a", "to": "b", "type": "param_match",
             "confidence": "high", "state": "unverified"},
            {"from": "b", "to": "c", "type": "param_match",
             "confidence": "low", "state": "unverified"},
        ]}
        result = gm.compute(odg, None, None)
        assert result["metrics"]["evidence_missing_blocks"] == 1
        assert result["metrics"]["unverified_claims"] == 2


# ── L3 git range 语法校验 ──────────────────────────────────────────

class TestGitRangeValidation:
    """L3：以 '-' 开头或含空白的 range 必须被拒（git option injection 前置防线）。"""

    def test_breaking_changes_rejects_option_like_range(self):
        mod = _load_module("detect_breaking_changes",
                          ANALYZER_SCRIPTS / "detect_breaking_changes.py")
        with pytest.raises(RuntimeError):
            mod.validate_rev_range("--output=/tmp/x")
        with pytest.raises(RuntimeError):
            mod.validate_rev_range("main... feature")
        with pytest.raises(RuntimeError):
            mod.validate_rev_range("")
        assert mod.validate_rev_range("main...feature") == "main...feature"

    def test_diff_probe_skips_option_like_range(self, monkeypatch):
        mod = _load_module("diff_probe", RUNNER_SCRIPTS / "diff_probe.py")

        def _boom(*args, **kwargs):
            raise AssertionError("非法 range 不得进入 git 调用")

        monkeypatch.setattr(mod.subprocess, "run", _boom)
        assert mod.changed_line_stats("/tmp/repo", "--numstat=/tmp/x") == (0, 0)


# ── L4 条件表达式 AST 白名单 ───────────────────────────────────────

class TestConditionAstWhitelist:
    """L4：条件求值不再走 eval，属性访问/调用/推导式一律拒绝。"""

    def test_supported_expressions(self):
        from engine.extractor import _safe_eval_condition

        assert _safe_eval_condition("code == 0", {"code": 0}) is True
        assert _safe_eval_condition("status in [400, 404]", {"status": 404}) is True
        assert _safe_eval_condition("a and b", {"a": True, "b": False}) is False
        assert _safe_eval_condition("not flag", {"flag": False}) is True
        assert _safe_eval_condition("amount > 100", {"amount": 101}) is True

    def test_attribute_escape_rejected(self):
        from engine.extractor import ConditionEvaluationError, _safe_eval_condition

        with pytest.raises(ConditionEvaluationError):
            _safe_eval_condition("(1).__class__", {})
        with pytest.raises(ConditionEvaluationError):
            _safe_eval_condition("x.__class__.__base__.__subclasses__()", {"x": 1})
        with pytest.raises(ConditionEvaluationError):
            _safe_eval_condition("x in [().__class__]", {"x": 1})

    def test_unknown_name_fails_closed(self):
        from engine.extractor import ConditionEvaluationError, _safe_eval_condition

        with pytest.raises(ConditionEvaluationError):
            _safe_eval_condition("missing == 1", {})
