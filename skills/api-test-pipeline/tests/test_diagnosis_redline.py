"""K3 诊断红线回归测试（借鉴 AI 接口测试平台第 5 篇）。

覆盖：
  - 每条假设强制 `status=待验证`，修复方向前缀为「待验证方向：」
  - 报告项包含 已观测事实 / 待验证推演 / 缺失信息 三栏
  - self_check 能识别无证据断言词
  - Markdown 渲染包含待验证与缺失信息
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

RUNNER_SCRIPTS = Path(__file__).resolve().parents[3] / "skills" / "api-scenario-runner" / "scripts"
if str(RUNNER_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(RUNNER_SCRIPTS))


def _load(name: str):
    path = RUNNER_SCRIPTS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"diag_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"diag_{name}"] = mod
    spec.loader.exec_module(mod)
    return mod


diagnose_mod = _load("diagnose")


def _report(status=500, body='{"error":"boom","exception":"java.lang.NullPointerException"}'):
    return {
        "base_url": "http://127.0.0.1:8080",
        "config_fingerprint": {},
        "failure_summaries": [
            {
                "scenario_id": "scenario_order_pay",
                "step_name": "pay_1",
                "api_id": "POST /api/orders/{id}/pay@OrderController:88",
                "method": "POST",
                "path": "/api/orders/1/pay",
                "status": "failed",
                "duration_ms": 120,
                "request_headers": {"Content-Type": "application/json"},
                "request_query": {},
                "request_body": {"amount": 100},
                "http_response": {"status_code": status, "body_truncated": body},
                "failure_classification": {
                    "category": "real_bug",
                    "evidence": [f"status={status}"],
                    "confidence": 0.85,
                },
            }
        ],
    }


class TestDiagnosisRedline:
    def test_hypotheses_are_pending(self):
        result = diagnose_mod.diagnose(_report(), None, None)
        assert result["real_bug_count"] == 1
        item = result["items"][0]
        assert item["hypotheses"]
        for h in item["hypotheses"]:
            assert h["status"] == "待验证"
            assert h["fix_direction"].startswith("待验证方向：")

    def test_three_columns_present(self):
        item = diagnose_mod.diagnose(_report(), None, None)["items"][0]
        assert any(f.startswith("HTTP 500") for f in item["facts"])
        assert item["inferences"] and all(i["status"] == "待验证" for i in item["inferences"])
        assert item["missing_info"]
        assert "缺复现率" in " ".join(item["missing_info"])
        # 报告未记录 git_head → 必须显式列为缺失
        assert any("版本" in m or "commit" in m for m in item["missing_info"])

    def test_self_check_flags_assertive_terms(self):
        sc = diagnose_mod._self_check(["根因已确认是缓存未刷新", "就是空指针"])
        assert sc["adjusted"] >= 2
        assert "已确认" in sc["assertive_terms_found"]

    def test_markdown_marks_pending_and_missing(self):
        result = diagnose_mod.diagnose(_report(), None, None)
        md = diagnose_mod._render_markdown(result)
        assert "待验证" in md
        assert "缺失信息" in md
        assert "已观测事实" in md
