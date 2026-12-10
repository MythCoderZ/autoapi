"""阶段3 自愈动作的真实实现测试。

覆盖:
  - reseed_data: 真实重放 setup.db_cleanup_before + prep.steps；无配置时 unsupported
  - wait_for_upstream: 真实轮询直到状态码 < 500 / 超时
  - scenario 级 self_heal 与 step 级覆盖
  - codegen 生成 reseed lambda / upstream_url 参数
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

RUNNER_SCRIPTS = Path(__file__).resolve().parent.parent.parent / "api-scenario-runner" / "scripts"
if str(RUNNER_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(RUNNER_SCRIPTS))

from engine import self_heal  # noqa: E402


class _FakeAuth:
    def refresh_token(self, auth_ref):
        return "token"


class _FakeDb:
    def __init__(self):
        self.cleaned = []

    def execute_cleanup(self, sql, vars_pool):
        self.cleaned.append(sql)
        return {"passed": True}


class TestReseedData:
    def test_replays_cleanup_then_prep(self):
        db = _FakeDb()
        calls = []

        def execute_fn(step, base_url, pool, auth, dbh, kind, phase, failed):
            calls.append((step["name"], phase))
            return {"status": "passed"}

        scenario = {
            "setup": {"db_cleanup_before": ["DELETE FROM t_order WHERE id=1"]},
            "prep": {"steps": [{"name": "创建用户"}, {"name": "创建订单"}]},
        }
        ok = self_heal._reseed_data(
            scenario, "http://localhost:8080", execute_fn, object(), _FakeAuth(), db)
        assert ok is True
        assert db.cleaned == ["DELETE FROM t_order WHERE id=1"]
        assert calls == [("创建用户", "prep"), ("创建订单", "prep")]

    def test_prep_failure_aborts(self):
        db = _FakeDb()

        def execute_fn(*args, **kwargs):
            return {"status": "failed"}

        scenario = {"prep": {"steps": [{"name": "创建用户"}]}}
        ok = self_heal._reseed_data(
            scenario, "http://localhost", execute_fn, object(), _FakeAuth(), db)
        assert ok is False

    def test_cleanup_failure_aborts(self):
        class _BadDb:
            def execute_cleanup(self, sql, vars_pool):
                return {"passed": False, "details": "denied"}

        scenario = {"setup": {"db_cleanup_before": ["DROP TABLE t"]}}
        ok = self_heal._reseed_data(
            scenario, "http://localhost", lambda *a, **k: {"status": "passed"},
            object(), _FakeAuth(), _BadDb())
        assert ok is False

    def test_no_reseed_config_is_unsupported(self):
        ok = self_heal._reseed_data(
            {"prep": {"steps": []}}, "http://localhost",
            lambda *a, **k: {"status": "passed"}, object(), _FakeAuth(), _FakeDb())
        assert ok is False

    def test_missing_scenario_is_unsupported(self):
        ok = self_heal._reseed_data(
            None, "http://localhost", lambda *a, **k: {"status": "passed"},
            object(), _FakeAuth(), _FakeDb())
        assert ok is False


class TestWaitForUpstream:
    def test_returns_true_when_probe_ready(self, monkeypatch):
        codes = iter([503, 200])
        monkeypatch.setattr(self_heal, "_http_probe", lambda url: next(codes, 200))
        assert self_heal._wait_for_upstream(
            {"upstream_timeout_ms": 1000, "upstream_interval_ms": 50},
            {}, "http://localhost") is True

    def test_returns_false_on_timeout(self, monkeypatch):
        monkeypatch.setattr(self_heal, "_http_probe", lambda url: 500)
        assert self_heal._wait_for_upstream(
            {"upstream_timeout_ms": 100, "upstream_interval_ms": 30},
            {}, "http://localhost") is False

    def test_uses_base_url_fallback(self, monkeypatch):
        seen = []
        monkeypatch.setattr(self_heal, "_http_probe", lambda url: seen.append(url) or 200)
        assert self_heal._wait_for_upstream(
            {"upstream_timeout_ms": 500}, {}, "http://svc:8080") is True
        assert seen == ["http://svc:8080"]


class TestSelfHealConfigMerge:
    def test_scenario_level_config_applies_to_step(self):
        calls = []

        def execute_fn(step, base_url, pool, auth, db, kind, phase, failed):
            calls.append(1)
            return {"status": "passed" if len(calls) > 1 else "failed",
                    "http_response": {"status_code": 503}}

        scenario = {"self_heal": {"max_retries": 1, "on_failure_actions": ["sleep"]}}
        report = self_heal.execute_step_with_self_heal(
            {"name": "s"}, "http://localhost", object(), _FakeAuth(), _FakeDb(),
            execute_fn=execute_fn, scenario=scenario)
        assert report["status"] == "SELF_HEALED"
        assert len(calls) == 2

    def test_default_actions_do_not_include_unseeded_reseed(self):
        assert "reseed_data" not in self_heal.DEFAULT_ACTIONS


class TestJavaCodegenParity:
    def test_generates_prep_replay_and_upstream_url(self):
        import codegen_runner as cg
        scenario = {
            "scenario_id": "s1",
            "prep": {"steps": [{"name": "创建订单"}]},
            "self_heal": {"upstream_url": "http://up:8080/health"},
        }
        out = cg.translate_self_heal({"name": "step"}, scenario)
        assert "http://up:8080/health" in out
        assert "() -> {" in out
        assert "test_prep_" in out

    def test_java_template_has_real_implementations(self):
        tpl = (RUNNER_SCRIPTS.parent / "codegen" / "backends" / "restassured_testng"
               / "templates" / "SelfHealHelper.java.tpl").read_text(encoding="utf-8")
        assert "cfg.reseedAction.run()" in tpl
        assert "io.restassured.RestAssured.given()" in tpl
        assert "System.getProperty(\"api.base.url\"" in tpl
