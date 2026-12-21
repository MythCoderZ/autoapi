"""K2 缺陷反哺回归用例测试（借鉴 AI 接口测试平台第 5 篇）。

覆盖：
  - 未提供确认清单时只出候选，不生成用例
  - 确认后生成 regression_bug_* 场景，断言取「期望」而非实际观测
  - 脱敏占位字段被剔除并记入 needs_manual_fill
  - 取不到契约期望时拒绝生成（跳过并说明原因）
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import yaml

RUNNER_SCRIPTS = Path(__file__).resolve().parents[3] / "skills" / "api-scenario-runner" / "scripts"


def _load_bug_regression():
    path = RUNNER_SCRIPTS / "bug_regression.py"
    spec = importlib.util.spec_from_file_location("bug_regression_mod", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bug_regression_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


bug_mod = _load_bug_regression()


def _write_inputs(tmp: Path, with_expected=True):
    execution_report = {
        "failure_summaries": [
            {
                "scenario_id": "scenario_order_pay",
                "step_name": "pay_1",
                "api_id": "POST /api/orders/{id}/pay@OrderController:88",
                "method": "POST",
                "path": "/api/orders/1/pay",
                "status": "failed",
                "failure_classification": {
                    "category": "real_bug",
                    "evidence": ["expected 400 got 200"],
                    "confidence": 0.85,
                },
                "http_response": {"status_code": 200},
            },
            {
                "scenario_id": "scenario_order_pay",
                "step_name": "env_1",
                "api_id": "GET /api/health@HealthController:1",
                "method": "GET",
                "path": "/api/health",
                "status": "error",
                "failure_classification": {"category": "environment_unavailable"},
            },
        ]
    }
    (tmp / "execution_report.json").write_text(
        json.dumps(execution_report, ensure_ascii=False), encoding="utf-8")

    steps = [{
        "name": "pay_1",
        "method": "POST",
        "path": "/api/orders/{id}/pay",
        "_api_id": "POST /api/orders/{id}/pay@OrderController:88",
        "request": {"headers": {"Authorization": "***redacted(bearer:12)", "Content-Type": "application/json"},
                    "body": {"amount": 100}},
        "evidence_kind": "fact",
    }]
    if with_expected:
        steps[0]["assertions"] = {"status_code": 400}
    source_scenario = {
        "scenario_id": "scenario_order_pay",
        "priority": "P0",
        "roles": [{"name": "default", "auth": {"strategy": "auto_login"}}],
        "variables": [{"name": "test_username", "value": "test_${rand8}"}],
        "steps": steps,
    }
    sc_dir = tmp / "scenarios"
    sc_dir.mkdir(parents=True, exist_ok=True)
    (sc_dir / "scenario_order_pay.yaml").write_text(
        yaml.safe_dump(source_scenario, allow_unicode=True, sort_keys=False), encoding="utf-8")

    report_dir = tmp / "reports"
    report_dir.mkdir(exist_ok=True)
    (report_dir / "scenario_order_pay_report.json").write_text(json.dumps({
        "scenario_id": "scenario_order_pay",
        "steps": [{
            "name": "pay_1",
            "assertions": [{"type": "status_code", "passed": False,
                            "actual": 200, "expected": 400}],
            "request_query": {},
            "request_body": {"amount": 100},
        }],
    }, ensure_ascii=False), encoding="utf-8")
    return sc_dir, report_dir


class TestBugRegression:
    def test_candidates_only_without_confirmation(self, tmp_path):
        sc_dir, report_dir = _write_inputs(tmp_path)
        rc = bug_mod.main([
            "--execution-report", str(tmp_path / "execution_report.json"),
            "--output", str(tmp_path / "out"),
            "--report-dir", str(report_dir),
            "--scenario-dir", str(sc_dir),
        ])
        assert rc == 0
        payload = json.loads((tmp_path / "out" / "bug_regression_report.json").read_text(encoding="utf-8"))
        assert payload["mode"] == "candidates_only"
        # 环境异常不进入候选（只反哺 real_bug）
        assert len(payload["candidates"]) == 1
        assert payload["generated"] == []
        assert not (tmp_path / "out" / "scenarios").exists()

    def test_confirmed_generates_case_with_expected_not_actual(self, tmp_path):
        sc_dir, report_dir = _write_inputs(tmp_path)
        conf = tmp_path / "confirmed.json"
        conf.write_text(json.dumps({"bugs": [
            {"scenario_id": "scenario_order_pay", "step_name": "pay_1",
             "decision": "confirmed", "ticket": "BUG-101"}]}), encoding="utf-8")
        rc = bug_mod.main([
            "--execution-report", str(tmp_path / "execution_report.json"),
            "--output", str(tmp_path / "out"),
            "--report-dir", str(report_dir),
            "--scenario-dir", str(sc_dir),
            "--confirmed-bugs", str(conf),
        ])
        assert rc == 0
        files = list((tmp_path / "out" / "scenarios" / "regression").glob("regression_bug_*.yaml"))
        assert len(files) == 1
        sc = yaml.safe_load(files[0].read_text(encoding="utf-8"))
        assert sc["scenario_type"] == "regression"
        assert sc["bug_ticket"] == "BUG-101"
        step = sc["steps"][0]
        # 断言取期望 400，绝不取实际观测 200
        assert step["assertions"]["status_code"] == 400
        assert 200 not in [step["assertions"]["status_code"]]
        # 脱敏 Authorization 被剔除并留痕
        assert "Authorization" not in step["request"]["headers"]
        assert "request.headers.Authorization" in step["needs_manual_fill"]
        # 模板路径未解析时退回失败现场的具体路径并留痕
        assert step["path"] == "/api/orders/1/pay"
        assert any(m.startswith("path") for m in step["needs_manual_fill"])
        # 复用源场景鉴权变量
        assert sc["roles"][0]["auth"]["strategy"] == "auto_login"

    def test_confirmed_without_expected_is_skipped(self, tmp_path):
        sc_dir, report_dir = _write_inputs(tmp_path, with_expected=False)
        # 抹掉报告里的 expected，模拟「只有观测值」
        (report_dir / "scenario_order_pay_report.json").write_text(json.dumps({
            "scenario_id": "scenario_order_pay",
            "steps": [{"name": "pay_1", "assertions": [], "request_body": {"amount": 100}}],
        }, ensure_ascii=False), encoding="utf-8")
        conf = tmp_path / "confirmed.json"
        conf.write_text(json.dumps({"bugs": [
            {"scenario_id": "scenario_order_pay", "step_name": "pay_1",
             "decision": "confirmed"}]}), encoding="utf-8")
        rc = bug_mod.main([
            "--execution-report", str(tmp_path / "execution_report.json"),
            "--output", str(tmp_path / "out"),
            "--report-dir", str(report_dir),
            "--scenario-dir", str(sc_dir),
            "--confirmed-bugs", str(conf),
        ])
        assert rc == 0
        payload = json.loads((tmp_path / "out" / "bug_regression_report.json").read_text(encoding="utf-8"))
        assert payload["generated"] == []
        assert payload["skipped_count"] == 1
