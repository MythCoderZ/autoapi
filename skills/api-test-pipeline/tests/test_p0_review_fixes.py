"""P0 审查项回归测试（skills 工程方案审查与优化建议-20261221 第 3 章）。

覆盖：
  - P0-1：请求成功后写入报告 query/body 必须脱敏（不得被未脱敏值覆盖）
  - P0-2：未解析变量保留占位符，不得兜底为 "1"；{timestamp} 等内置生成器仍可用
  - P0-3：git range 基准用 merge-base；空 base / 非法 revision 显式报错
  - P0-4：前驱失败的 ODG 边不计入成功率分母
  - P0-5：api_flows.md 无「#### 流程」块时 metrics 不崩溃
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
RUNNER_SCRIPTS = ROOT / "skills" / "api-scenario-runner" / "scripts"
PIPELINE_SCRIPTS = ROOT / "skills" / "api-test-pipeline" / "scripts"
ANALYZER_SCRIPTS = ROOT / "skills" / "api-impact-analyzer" / "scripts"
DETECTOR_SCRIPTS = ROOT / "skills" / "api-interface-detector" / "scripts"
for _p in (RUNNER_SCRIPTS, PIPELINE_SCRIPTS, ANALYZER_SCRIPTS, DETECTOR_SCRIPTS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _fake_response(payload: dict, status: int = 200):
    """构造最小 requests.Response（execute_step 只用 status_code/headers/text/json）。"""
    import requests

    resp = requests.Response()
    resp.status_code = status
    resp._content = json.dumps(payload).encode("utf-8")
    resp.headers["Content-Type"] = "application/json"
    return resp


class TestRequestRedaction:
    """P0-1：成功后写回 request_query/request_body 必须走脱敏。"""

    def test_sensitive_fields_absent_from_report(self, monkeypatch):
        from engine import step_executor as se
        from engine.auth_handler import AuthHandler
        from engine.db_helper import DbHelper
        from engine.variable_pool import VariablesPool

        monkeypatch.setattr(se, "_do_http_request",
                            lambda *a, **k: _fake_response({"code": 0}))
        pool = VariablesPool()
        step = {
            "name": "login",
            "method": "POST",
            "path": "/api/login",
            "request": {
                "query": {"access_token": "plain-token-123"},
                "body": {"username": "admin", "password": "P@ssw0rd!"},
            },
            "assertions": {"status_code": 200},
        }
        sr = se.execute_step(step, "http://localhost:8080", pool,
                             AuthHandler(pool), DbHelper(None))

        dumped = json.dumps(sr, ensure_ascii=False)
        assert "P@ssw0rd!" not in dumped, "请求体密码不得以明文落入报告"
        assert "plain-token-123" not in dumped, "query 中的 token 不得以明文落入报告"
        assert "***redacted" in json.dumps(sr["request_body"])
        assert "***redacted" in json.dumps(sr["request_query"])


class TestUnresolvedVariableIsBlocked:
    """P0-2：未声明变量禁止兜底为 "1"，保留占位符交由依赖硬校验阻断。"""

    def test_unresolved_var_kept_as_placeholder(self):
        from engine.variable_pool import VariablesPool

        pool = VariablesPool()
        out = pool.resolve({"q": "${missing_var}"})
        assert out["q"] == "${missing_var}"
        assert pool.collect_unresolved(out) == ["${missing_var}"]

    def test_path_placeholder_not_defaulted(self):
        from engine.variable_pool import VariablesPool

        pool = VariablesPool()
        assert pool.resolve("/api/orders/{orderId}") == "/api/orders/{orderId}"

    def test_declared_var_still_resolved(self):
        from engine.variable_pool import VariablesPool

        pool = VariablesPool()
        pool.set("id", 7)
        assert pool.resolve("/api/orders/${id}") == "/api/orders/7"
        assert pool.resolve("/api/orders/{id}") == "/api/orders/7"

    def test_builtin_timestamp_generator_preserved(self):
        from engine.variable_pool import VariablesPool

        pool = VariablesPool()
        value = pool.resolve("{timestamp}")
        assert value.isdigit() and len(value) == 14


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args],
                            capture_output=True, text=True, check=True)
    return result.stdout.strip()


@pytest.fixture()
def git_repo(tmp_path: Path) -> dict:
    """main 分叉出 feature 的仓库：main 上有 1 个提交，feature 上再 1 个。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "tester")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "a.txt").write_text("1", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "base")
    _git(repo, "branch", "-M", "main")
    base_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-b", "feature")
    (repo / "b.txt").write_text("2", encoding="utf-8")
    _git(repo, "add", "b.txt")
    _git(repo, "commit", "-m", "feature")
    feature_sha = _git(repo, "rev-parse", "HEAD")
    return {"repo": repo, "base": base_sha, "feature": feature_sha}


class TestGitRangeBase:
    """P0-3：三点 range 取 merge-base；空 base / 非法 revision 显式报错。"""

    def test_three_dot_range_uses_merge_base(self, git_repo):
        from detect_breaking_changes import resolve_git_base

        assert resolve_git_base(git_repo["repo"], "main...feature") == git_repo["base"]

    def test_two_dot_range_base(self, git_repo):
        from detect_breaking_changes import resolve_git_base

        assert resolve_git_base(git_repo["repo"], "main..feature") == git_repo["base"]

    def test_empty_base_raises(self, git_repo):
        from detect_breaking_changes import resolve_git_base

        with pytest.raises(RuntimeError):
            resolve_git_base(git_repo["repo"], "..HEAD")

    def test_invalid_revision_raises(self, git_repo):
        from detect_breaking_changes import resolve_git_base

        with pytest.raises(RuntimeError):
            resolve_git_base(git_repo["repo"], "no-such-branch..HEAD")


class TestFeedbackEdgeDenominator:
    """P0-4：前驱失败（边不可判定）不得计入分母。"""

    def _odg(self, path: Path) -> Path:
        odg = {"edges": [{"from": "api_a", "to": "api_b", "type": "data"}]}
        path.write_text(json.dumps(odg), encoding="utf-8")
        return path

    def _report(self, runner_out: Path, steps: list[dict]) -> None:
        runner_out.mkdir(parents=True, exist_ok=True)
        (runner_out / "scenario_1_report.json").write_text(
            json.dumps({"steps": steps}), encoding="utf-8")

    def test_failed_predecessor_not_counted(self, tmp_path: Path):
        import orchestrator

        odg = self._odg(tmp_path / "odg.json")
        runner_out = tmp_path / "runner"
        self._report(runner_out, [
            {"api_id": "api_a", "name": "a", "status": "failed"},
            {"api_id": "api_b", "name": "b", "status": "passed"},
        ])
        fb = orchestrator.step_feedback(odg, runner_out, tmp_path / "out")
        assert fb is not None
        data = json.loads(fb.read_text(encoding="utf-8"))
        assert data["edges"] == []
        assert data["edges_with_data"] == 0

    def test_passed_predecessor_counts_success_and_failure(self, tmp_path: Path):
        import orchestrator

        odg = self._odg(tmp_path / "odg.json")
        runner_out = tmp_path / "runner"
        self._report(runner_out, [
            {"api_id": "api_a", "name": "a", "status": "passed"},
            {"api_id": "api_b", "name": "b", "status": "failed"},
        ])
        fb = orchestrator.step_feedback(odg, runner_out, tmp_path / "out")
        data = json.loads(fb.read_text(encoding="utf-8"))
        assert len(data["edges"]) == 1
        edge = data["edges"][0]
        assert edge["appearances"] == 1
        assert edge["failed"] == 1
        assert edge["success_rate"] == 0.0


class TestFlowMetricsWithoutChains:
    """P0-5：无「#### 流程」块的 api_flows.md 不得触发 UnboundLocalError。"""

    def test_metrics_without_chain_block(self, tmp_path: Path):
        import flow_metrics

        md = tmp_path / "api_flows.md"
        md.write_text("# 接口流程\n\n接口总数**: 3\n候选流程链路**: 0\n",
                      encoding="utf-8")
        metrics = flow_metrics.metrics_from_markdown(md)
        assert metrics["chains"] == 0
        assert metrics["by_basis"] == {}
        assert metrics["param_edge_count"] == 0
        assert metrics["frontend_edge_count"] == 0

    def test_metrics_with_chain_block(self, tmp_path: Path):
        import flow_metrics

        md = tmp_path / "api_flows.md"
        md.write_text(
            "# 接口流程\n\n接口总数**: 2\n候选流程链路**: 1\n\n"
            "#### 流程 1: A → B\n> 证据依据: 字段级参数匹配\n"
            "> 置信度: **高**\n\n| 1 | GET /a |\n| 2 | POST /b |\n",
            encoding="utf-8")
        metrics = flow_metrics.metrics_from_markdown(md)
        assert metrics["chain_blocks"] == 1
        assert metrics["by_basis"].get("param") == 1
        assert metrics["param_edge_count"] == 1
