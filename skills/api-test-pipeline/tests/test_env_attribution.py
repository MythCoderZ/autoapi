"""K1 环境受阻归因档回归测试（借鉴 AI 接口测试平台第 4/5 篇）。

覆盖：
  - 502/503/504 → environment_unavailable（不计缺陷）
  - 500 + 网关/代理特征 → environment_unavailable；500 + 业务异常栈 → real_bug
  - 200 + 网关 HTML 页 → environment_unavailable
  - 404 + 白标/未找到处理器 → param_invalid
  - 期望本身声明 5xx 时不降级
  - --no-env-blocked-heuristic 恢复旧口径
  - 前置步骤失败的传染判定优先于环境归因
"""
from __future__ import annotations

import sys
from pathlib import Path

RUNNER_SCRIPTS = Path(__file__).resolve().parents[3] / "skills" / "api-scenario-runner" / "scripts"
if str(RUNNER_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(RUNNER_SCRIPTS))

from engine.step_executor import _classify_failure, _env_blocked_verdict  # noqa: E402


def _sr(status, body="", content_type="application/json", expected=200):
    return {
        "name": "step_1",
        "status": "failed",
        "http_response": {
            "status_code": status,
            "body_truncated": body,
            "content_type": content_type,
        },
        "assertions": [
            {"type": "status_code", "passed": status == expected,
             "actual": status, "expected": expected},
        ],
    }


def _step(expected):
    return {"name": "step_1", "assertions": {"status_code": expected}}


class TestGatewayStatus:
    def test_502_is_environment(self):
        fc = _classify_failure(_sr(502), _step(200), [])
        assert fc["category"] == "environment_unavailable"
        assert fc["confidence"] >= 0.9

    def test_503_is_environment_even_for_negative_case(self):
        fc = _classify_failure(_sr(503, expected=400), _step(400), [])
        assert fc["category"] == "environment_unavailable"

    def test_504_is_environment(self):
        fc = _classify_failure(_sr(504), _step(200), [])
        assert fc["category"] == "environment_unavailable"

    def test_500_with_stack_trace_remains_real_bug(self):
        body = '{"error":"java.lang.NullPointerException\\n\\tat com.example.OrderService.pay"}'
        fc = _classify_failure(_sr(500, body=body), _step(200), [])
        assert fc["category"] == "real_bug"

    def test_500_with_nginx_page_is_environment(self):
        body = "<html><head><title>500 Internal Server Error</title></head><center>nginx</center></html>"
        fc = _classify_failure(_sr(500, body=body, content_type="text/html"), _step(200), [])
        assert fc["category"] == "environment_unavailable"

    def test_gateway_html_on_200_is_environment(self):
        body = "<html><body><h1>502 Bad Gateway</h1><hr>openresty</body></html>"
        fc = _classify_failure(_sr(200, body=body, content_type="text/html"), _step(200), [])
        assert fc["category"] == "environment_unavailable"

    def test_plain_404_stays_unknown(self):
        body = '{"code":404,"message":"resource not found"}'
        fc = _classify_failure(_sr(404, body=body), _step(200), [])
        assert fc["category"] == "unknown"

    def test_whitelabel_404_is_param_invalid(self):
        body = '{"timestamp":"...","status":404,"error":"Not Found","path":"/api/xx",' \
               '"message":"No handler found for GET /api/xx"}'
        fc = _classify_failure(_sr(404, body=body), _step(200), [])
        assert fc["category"] == "param_invalid"


class TestEscapeHatchAndPrecedence:
    def test_expected_5xx_not_downgraded(self):
        assert _env_blocked_verdict({"status_code": 503}, 503, [503]) is None

    def test_escape_hatch_restores_old_verdict(self):
        fc = _classify_failure(_sr(502), _step(200), [], env_blocked_heuristic=False)
        assert fc["category"] == "real_bug"

    def test_prev_step_failure_takes_precedence(self):
        prev = [{"name": "step_0", "status": "failed",
                 "failure_classification": {"category": "test_fragile"}}]
        fc = _classify_failure(_sr(502), _step(200), prev)
        assert fc["category"] == "test_fragile"
