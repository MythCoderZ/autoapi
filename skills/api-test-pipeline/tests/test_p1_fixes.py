"""P1 修复回归测试。

覆盖：
  - P1-11 条件表达式 fail-closed
  - P1-10 统一敏感数据脱敏
  - P1-2 候选链完整集（top_k=None 不截断）
  - P1-3 歧义接口解析标记
  - P1-13 趋势聚合按 run_id 去重
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from pathlib import Path

import pytest

API_ROOT = Path(__file__).resolve().parents[3]

RUNNER_SCRIPTS = API_ROOT / "skills" / "api-scenario-runner" / "scripts"
MODELER_SCRIPTS = API_ROOT / "skills" / "api-scenario-modeler" / "scripts"

for _p in (RUNNER_SCRIPTS, MODELER_SCRIPTS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ── P1-11 条件表达式 fail-closed ────────────────────────────────────

class TestConditionFailClosed:
    def test_unsupported_expression_raises(self):
        from engine.extractor import ConditionEvaluationError, _safe_eval_condition
        with pytest.raises(ConditionEvaluationError):
            _safe_eval_condition("__import__('os').system('echo x')", {})

    def test_undefined_variable_raises(self):
        from engine.extractor import ConditionEvaluationError, _safe_eval_condition
        with pytest.raises(ConditionEvaluationError):
            _safe_eval_condition("missing_var == 1", {})

    def test_valid_condition_evaluates(self):
        from engine.extractor import _safe_eval_condition
        assert _safe_eval_condition("a == 1", {"a": 1}) is True
        assert _safe_eval_condition("a != 1", {"a": 1}) is False


# ── P1-10 敏感数据脱敏 ──────────────────────────────────────────────

class TestRedaction:
    def test_payload_masks_sensitive_fields(self):
        from engine.redact import redact_payload
        out = redact_payload({"username": "u1", "password": "secret",
                              "mobile": "13800138000",
                              "profile": {"email": "a@b.com"}})
        assert out["username"] == "u1"
        assert out["password"].startswith("***redacted(")
        assert out["mobile"].startswith("***redacted(")
        assert out["profile"]["email"].startswith("***redacted(")

    def test_headers_masked(self):
        from engine.redact import redact_headers
        out = redact_headers({"Authorization": "Bearer abc", "X-Trace": "t1"})
        assert out["Authorization"].startswith("***redacted(")
        assert out["X-Trace"] == "t1"

    def test_body_text_regex(self):
        from engine.redact import redact_body_text
        text = json.dumps({"token": "abc123", "note": "call 13800138000"})
        out = redact_body_text(text, 500)
        assert "abc123" not in out
        assert "13800138000" not in out


# ── P1-2 候选链完整集 ───────────────────────────────────────────────

class TestCandidateFullSet:
    def _registry(self):
        return {"interfaces": [
            {"id": "POST /api/orders", "method": "POST", "path": "/api/orders"},
            {"id": "GET /api/orders/{id}", "method": "GET", "path": "/api/orders/{id}"},
            {"id": "PUT /api/orders/{id}", "method": "PUT", "path": "/api/orders/{id}"},
            {"id": "DELETE /api/orders/{id}", "method": "DELETE", "path": "/api/orders/{id}"},
            {"id": "POST /api/addresses", "method": "POST", "path": "/api/addresses"},
            {"id": "GET /api/addresses/{id}", "method": "GET", "path": "/api/addresses/{id}"},
            {"id": "PUT /api/addresses/{id}", "method": "PUT", "path": "/api/addresses/{id}"},
            {"id": "DELETE /api/addresses/{id}", "method": "DELETE", "path": "/api/addresses/{id}"},
        ]}

    def test_top_k_none_returns_all(self):
        from flow_chain import build_candidates
        full = build_candidates(self._registry(), top_k=None)
        limited = build_candidates(self._registry(), top_k=1)
        assert len(full) >= len(limited)
        assert len(full) == 2  # orders + addresses 两个实体

    def test_top_k_limits(self):
        from flow_chain import build_candidates
        assert len(build_candidates(self._registry(), top_k=1)) == 1


# ── P1-3 歧义解析标记 ──────────────────────────────────────────────

class TestAmbiguousResolution:
    def test_ambiguous_returns_ambiguous_marker(self):
        from flow_chain import resolve_interface
        interfaces = [
            {"id": "GET /api/items/{id}", "method": "GET", "path": "/api/items/{id}"},
            {"id": "GET /api/items/{key}", "method": "GET", "path": "/api/items/{key}"},
        ]
        _intf, how = resolve_interface("GET /api/items/123", interfaces)
        assert how.endswith("ambiguous")


# ── P1-13 趋势聚合去重 ─────────────────────────────────────────────

class TestTrendDedup:
    def test_same_run_id_counted_once(self):
        agg = _load_module("report_aggregator_test",
                           RUNNER_SCRIPTS / "report_aggregator.py")
        with tempfile.TemporaryDirectory() as td:
            base = {"run_id": "run-1", "generated_at": "2026-01-01T00:00:00Z",
                    "total_scenarios": 1, "passed_scenarios": 1, "failed_steps": 0}
            Path(td, "execution_report.json").write_text(json.dumps(base), encoding="utf-8")
            Path(td, "execution_report-20260101T000000Z.json").write_text(
                json.dumps(base), encoding="utf-8")
            reports = agg._collect_reports(td)
            assert len(reports) == 1
            assert reports[0]["_source_file"] == "execution_report.json"


# ── P1-6 方法级变更选择 ─────────────────────────────────────────────

_IMPACT_MOD = None


def _impact():
    global _IMPACT_MOD
    if _IMPACT_MOD is None:
        _IMPACT_MOD = _load_module(
            "analyzer_p1_test",
            API_ROOT / "skills" / "api-impact-analyzer" / "scripts" / "analyzer.py")
    return _IMPACT_MOD


class TestMethodLevelSelection:
    def test_parse_changed_line_ranges(self):
        diff = ("@@ -10,2 +10,3 @@\n context\n"
                "@@ -20 +22 @@\n"
                "@@ -30,4 +30,0 @@\n")   # 纯删除：新侧 0 行，忽略
        assert _impact().parse_changed_line_ranges(diff) == [(10, 12), (22, 22)]

    def test_hit_single_method(self):
        intfs = [{"id": "GET /api/a@AController:10"},
                 {"id": "POST /api/a@AController:20"}]
        ids, gran, reason = _impact().select_method_level_interfaces(intfs, [(21, 22)])
        assert ids == ["POST /api/a@AController:20"]
        assert gran == "method_level" and reason == ""

    def test_structural_change_falls_back_to_class(self):
        intfs = [{"id": "GET /api/a@AController:10"},
                 {"id": "POST /api/a@AController:20"}]
        ids, gran, reason = _impact().select_method_level_interfaces(intfs, [(1, 2)])
        assert ids == [i["id"] for i in intfs]
        assert gran == "class_level"
        assert reason == "structural_change_outside_methods"

    def test_missing_line_info_falls_back(self):
        intfs = [{"id": "POST /api/a"}]
        ids, gran, reason = _impact().select_method_level_interfaces(intfs, [(10, 10)])
        assert ids == ["POST /api/a"] and gran == "class_level"
        assert reason == "missing_line_info"

    def test_deletion_only_falls_back(self):
        intfs = [{"id": "GET /api/a@AController:10"}]
        assert _impact().parse_changed_line_ranges("@@ -10,3 +10,0 @@\n") == []
        _ids, gran, reason = _impact().select_method_level_interfaces(intfs, [])
        assert gran == "class_level" and reason == "no_effective_line_change"


# ── P1-10 HAR/样本脱敏 ─────────────────────────────────────────────

class TestSampleRedaction:
    def test_har_sample_sanitized(self):
        flow_data = _load_module("flow_data_p1_test",
                                 MODELER_SCRIPTS / "flow_data.py")
        entry = {
            "startedDateTime": "t1",
            "request": {
                "method": "POST",
                "url": "https://demo.local/api/login?token=plain-token",
                "queryString": [{"name": "token", "value": "plain-token"}],
                "postData": {"text": json.dumps({"username": "u1", "password": "p@ss"})},
            },
            "response": {"status": 200,
                         "content": {"text": json.dumps(
                             {"token": "resp-token", "email": "a@b.com", "name": "n1"})}},
        }
        sample = flow_data._sample_from_entry(entry)
        assert sample["request"]["query"]["token"].startswith("***redacted(")
        assert sample["request"]["body"]["password"].startswith("***redacted(")
        assert sample["request"]["body"]["username"] == "u1"
        assert sample["response"]["token"].startswith("***redacted(")
        assert sample["response"]["email"].startswith("***redacted(")
        assert sample["response"]["name"] == "n1"


# ── 阶段 C 流程资产 CLI ─────────────────────────────────────────────

class TestFlowAssets:
    def test_confirm_inserts_and_keeps_comments(self):
        fa = _load_module("flow_assets_p1_test",
                          MODELER_SCRIPTS / "flow_assets.py")
        text = ("chains:\n  # 业务链\n  - id: a  # keep\n    name: A\n"
                "  - id: b\n    confirmed: false\n")
        new, result = fa.confirm_chain_text(text, "a")
        assert result == "updated"
        assert "# keep" in new and "# 业务链" in new
        assert "  - id: a  # keep\n    confirmed: true\n" in new

    def test_confirm_updates_existing_false(self):
        fa = _load_module("flow_assets_p1_test2",
                          MODELER_SCRIPTS / "flow_assets.py")
        text = "chains:\n  - id: b\n    confirmed: false\n"
        new, result = fa.confirm_chain_text(text, "b")
        assert result == "updated" and "confirmed: true" in new
        assert "confirmed: false" not in new

    def test_confirm_unknown_chain(self):
        fa = _load_module("flow_assets_p1_test3",
                          MODELER_SCRIPTS / "flow_assets.py")
        _new, result = fa.confirm_chain_text("chains:\n  - id: a\n", "missing")
        assert result == "not_found"

    def test_build_report_rates(self):
        fa = _load_module("flow_assets_p1_test4",
                          MODELER_SCRIPTS / "flow_assets.py")
        chains = [{"id": "a", "confirmed": True, "steps": [{}, {}]},
                  {"id": "b", "steps": [{}]}]
        plan = [{"chain_id": "a", "status": "published", "scenario_path": "x.yaml"},
                {"chain_id": "b", "status": "draft"},
                {"chain_id": "a", "status": "draft", "variant_of": "a"}]
        report = fa.build_report(chains, plan)
        assert report["total"] == 2
        assert report["published"] == 1
        assert report["confirm_rate"] == 0.5
        assert report["publish_rate"] == 0.5


# ── P1-13 指纹增强 ─────────────────────────────────────────────────

class TestFingerprintFields:
    def test_fp_key_includes_env_fields(self):
        agg = _load_module("report_aggregator_p1_test2",
                           RUNNER_SCRIPTS / "report_aggregator.py")
        fp = {"scenarios": "s", "registry": "r", "known_issues": "k",
              "business_knowledge": "b", "base_url": "http://demo",
              "python_version": "3.11.9", "tool_version": "5.0", "git_head": "abc123"}
        key = dict(agg._fp_key(fp))
        assert key["base_url"] == "http://demo"
        assert key["python_version"] == "3.11.9"
        assert key["tool_version"] == "5.0"
        assert key["git_head"] == "abc123"
