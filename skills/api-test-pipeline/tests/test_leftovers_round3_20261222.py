"""第三轮遗留收口回归：runner 观察项退出码 / 业务状态机反例 / 严格 functional 绑定。

对应审查文档第 15 章「仍未随本轮覆盖」与第 13 章残留项：
  - M5+：runner 单独运行时 `passed_with_skips` 默认 rc 0 → `--strict-observations` 收口，
    编排层在未 `--allow-observations` 时自动透传，保证「报告 rc 与门禁口径一致」
  - N11（业务状态机）：声明式 `business_state_rules` → 负向 step，含前置状态与期望拒绝
  - Layer3 推断绑定：`--strict-functional-binding` 下拒绝并转澄清
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
for _p in (ROOT / "skills" / "api-test-pipeline" / "scripts",
           ROOT / "skills" / "api-scenario-modeler" / "scripts",
           ROOT / "skills" / "api-scenario-runner" / "scripts",
           ROOT / "skills" / "api-negative-scenario-modeler" / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _intf(api_id: str, method: str, path: str, table: str = "",
          ops: tuple[str, ...] = (), annotations: tuple[str, ...] = (),
          body_fields: list[dict] | None = None) -> dict:
    return {
        "id": api_id, "controller": "DemoController", "method": method,
        "path": path, "full_path": path, "auth_required": True,
        "annotation_sources": list(annotations),
        "db": {"tables_touched": [
            {"table": table, "operation": op, "via": "controller_service_trace"}
            for op in ops]},
        "request": {"body_type": "DemoDTO" if body_fields else "",
                    "body_fields": body_fields or [], "path_params": [],
                    "query_params": [], "fields": []},
        "response": {"status_codes": [200], "body_fields": []},
    }


# ── runner 观察项退出码 ─────────────────────────────────────────────

class TestRunnerStrictObservations:
    def _run_stage(self, monkeypatch, tmp_path: Path, strict: bool) -> list[list[str]]:
        import orchestrator

        sc_dir = tmp_path / "scenarios"
        sc_dir.mkdir()
        (sc_dir / "s.yaml").write_text(
            "scenario_id: scenario_demo\ndescription: d\npriority: P1\nsteps: []\n",
            encoding="utf-8")
        captured: list[list[str]] = []

        def fake_run(cmd, cwd=None):
            captured.append(list(cmd))
            return 0, ""

        monkeypatch.setattr(orchestrator, "_run", fake_run)
        ok, _out = orchestrator.step_engine_runner(
            [sc_dir], "http://localhost:8080", None, tmp_path / "engine",
            strict_observations=strict)
        assert ok is True
        return captured

    def test_flag_passed_when_strict(self, monkeypatch, tmp_path: Path):
        cmds = self._run_stage(monkeypatch, tmp_path, strict=True)
        assert any("--strict-observations" in cmd for cmd in cmds)

    def test_downgrade_flag_passed_when_allowed(self, monkeypatch, tmp_path: Path):
        """第 17 章收口：runner 侧默认已严格，降级必须显式下发 --allow-observations。"""
        cmds = self._run_stage(monkeypatch, tmp_path, strict=False)
        assert not any("--strict-observations" in cmd for cmd in cmds)
        assert any("--allow-observations" in cmd for cmd in cmds)

    def test_observed_scenario_blocks_by_default(self, tmp_path, monkeypatch):
        """独立 runner 不再出现「报告 passed_with_skips、rc=0」的假绿。"""
        import json
        import sys

        import engine_runner
        import yaml

        sc_dir = tmp_path / "scenarios"
        sc_dir.mkdir()
        (sc_dir / "obs.yaml").write_text(yaml.safe_dump({
            "scenario_id": "scenario_observed_demo", "description": "观察项退出码用例",
            "priority": "P1", "variables": [],
            "steps": [{"name": "ping", "method": "GET", "path": "/ping",
                       "_api_id": "GET /ping", "evidence_kind": "fact",
                       "assertions": {"status_code": 200}}],
        }, allow_unicode=True), encoding="utf-8")

        def fake_run_scenario(scenario, *a, **k):
            return {
                "scenario_id": "scenario_observed_demo",
                "final_status": "passed_with_skips",
                "summary": {"observations": 1, "defects": 0},
                "steps": [], "evidence_distribution": {},
            }

        monkeypatch.setattr(engine_runner, "run_scenario", fake_run_scenario)
        out = tmp_path / "out"
        monkeypatch.setattr(sys, "argv", [
            "engine_runner.py", str(sc_dir), "--base-url", "http://127.0.0.1:1",
            "--output", str(out), "--no-preflight-lint",
        ])
        assert engine_runner.main() == 1
        audit = json.loads((out / "execution_audit.json").read_text(encoding="utf-8"))
        assert audit["strict_observations"] is True
        assert "scenario_observed_demo" in audit["observation_blocked"]

        # 显式降级口恢复 rc=0，避免把环境类观察项永久锁死
        out2 = tmp_path / "out2"
        monkeypatch.setattr(sys, "argv", [
            "engine_runner.py", str(sc_dir), "--base-url", "http://127.0.0.1:1",
            "--output", str(out2), "--no-preflight-lint", "--allow-observations",
        ])
        assert engine_runner.main() == 0
        audit2 = json.loads((out2 / "execution_audit.json").read_text(encoding="utf-8"))
        assert audit2["strict_observations"] is False
        assert "observation_blocked" not in audit2

    def test_runner_default_is_strict(self):
        import engine_runner

        parser = engine_runner.build_arg_parser() if hasattr(engine_runner, "build_arg_parser") else None
        if parser is None:
            # main() 内联构造 parser：用 __code__ 源码常量守护默认值，避免依赖 CLI 副作用
            import inspect
            src = inspect.getsource(engine_runner)
            assert '"--strict-observations"' in src
            assert 'dest="strict_observations",' in src
            assert 'action="store_true", default=True' in src
            assert '"--allow-observations"' in src
            return
        args = parser.parse_args(["--base-url", "http://x", "--output", "out"])
        assert args.strict_observations is True
        assert parser.parse_args(["--base-url", "http://x", "--output", "out",
                                  "--allow-observations"]).strict_observations is False

    def test_orchestrator_wires_from_allow_observations(self):
        import inspect

        import orchestrator

        src = inspect.getsource(orchestrator)
        assert "strict_observations=not args.allow_observations" in src


# ── 业务状态机反例（声明式）─────────────────────────────────────────

class TestBusinessStateRules:
    def _registry(self) -> dict:
        return {"interfaces": [_intf(
            "PUT /api/orders/{id}/cancel", "PUT", "/api/orders/{id}/cancel",
            "orders", ("UPDATE",), ("@PutMapping",),
            body_fields=[{"name": "reason", "json_name": "reason", "type": "string",
                          "required": False}])]}

    def _write_rules(self, tmp_path: Path, rules: list[dict]) -> Path:
        p = tmp_path / "business_state_rules.yaml"
        p.write_text(yaml.dump({"rules": rules}, allow_unicode=True), encoding="utf-8")
        return p

    def test_load_rules(self, tmp_path: Path):
        import neg_modeler

        path = self._write_rules(tmp_path, [{"id": "BS001", "api": "PUT /api/orders/*",
                                             "description": "已支付不可取消"}])
        rules = neg_modeler.load_business_state_rules(str(path))
        assert rules[0]["id"] == "BS001"

    def test_load_rules_missing_file_fails_closed(self, tmp_path: Path):
        import neg_modeler

        with pytest.raises(ValueError):
            neg_modeler.load_business_state_rules(str(tmp_path / "nope.yaml"))

    def test_load_rules_invalid_shape_fails_closed(self, tmp_path: Path):
        import neg_modeler

        bad = tmp_path / "bad.yaml"
        bad.write_text(yaml.dump({"rules": [{"description": "缺 api"}]}), encoding="utf-8")
        with pytest.raises(ValueError):
            neg_modeler.load_business_state_rules(str(bad))

    def test_generates_business_state_negative_step(self, tmp_path: Path):
        import neg_modeler

        rules = [{
            "id": "BS001", "api": "PUT /api/orders/{id}/cancel",
            "description": "已支付订单不可取消",
            "precondition": "order.status=PAID",
            "expected_status": 409,
            "body": {"reason": "user cancel"},
            "risk_level": "P0",
        }]
        negative, _regression = neg_modeler.build_negative_scenarios(
            self._registry(), {"edges": []}, None, rules)
        assert len(negative) == 1
        steps = negative[0]["steps"]
        biz = [s for s in steps if "BIZ_STATE" in s.get("tags", [])]
        assert len(biz) == 1
        step = biz[0]
        assert step["assertions"]["status_code"] == 409
        assert step["request"]["body"] == {"reason": "user cancel"}
        assert "前置状态：order.status=PAID" in step["description"]
        assert step["risk_level"] == "P0"
        assert step["evidence_kind"] == "plan"

    def test_unmatched_rule_reported_in_audit(self, tmp_path: Path):
        import neg_modeler

        rules = [{"id": "BS404", "api": "POST /api/nowhere", "description": "x"}]
        audit = neg_modeler.business_state_audit(rules, self._registry())
        assert audit["total"] == 1
        assert audit["unmatched"][0]["id"] == "BS404"
        assert audit["matched"] == []


# ── 严格 functional 绑定 ───────────────────────────────────────────

class TestStrictFunctionalBinding:
    def _setup(self):
        intfs = [
            _intf("POST /api/orders", "POST", "/api/orders", "orders",
                  ("INSERT",), ("@PostMapping",)),
            _intf("GET /api/shipments", "GET", "/api/shipments", "delivery",
                  ("READ",), ("@GetMapping",)),
        ]
        edges = [{"from": "POST /api/orders", "to": "GET /api/shipments",
                  "type": "param_match"}]
        odg = {"edges": edges,
               "topological_order": ["POST /api/orders", "GET /api/shipments"]}
        registry = {"interfaces": intfs, "auth_flow": {}, "param_flows": []}
        return intfs, odg, registry

    def test_strict_rejects_layer3_binding(self):
        import modeler

        intfs, odg, registry = self._setup()
        story = {"id": "US-L3", "title": "推断绑定", "steps": [
            {"action": "create", "entity": "order"},
            {"action": "cancel", "entity": "delivery"}]}
        scenario, report = modeler._match_story_to_scenario(
            story, intfs, odg, registry, "user_stories.yaml", strict_binding=True)
        assert report["layer3_rejected"] == 1
        assert any("strict-functional-binding" in c for c in report["clarifications"])
        assert "delivery" in report["unmatched_entities"]

    def test_default_accepts_layer3_binding(self):
        import modeler

        intfs, odg, registry = self._setup()
        story = {"id": "US-L3B", "title": "推断绑定", "steps": [
            {"action": "create", "entity": "order"},
            {"action": "cancel", "entity": "delivery"}]}
        scenario, report = modeler._match_story_to_scenario(
            story, intfs, odg, registry, "user_stories.yaml")
        assert report["layer3_rejected"] == 0
        assert scenario is not None


# ── covertable 适配（B3）───────────────────────────────────────────

class TestCovertableAdapter:
    """B3：covertable 3.x 条件字典（fn）+ 版本差异降级 + 约束版覆盖度口径。"""

    def test_compile_condition_to_fn_dict(self):
        import pairwise

        cond = pairwise._compile_covertable_condition(
            "IF [a] = 1 THEN [b] = 'x'", ["a", "b"])
        assert cond["operator"] == "fn"
        assert cond["requires"] == ["a", "b"]
        assert cond["evaluate"]({"a": 1, "b": "x"}) is True
        assert cond["evaluate"]({"a": 1, "b": "y"}) is False

    def test_constraints_actually_applied(self, monkeypatch):
        import types

        import pairwise

        captured: dict = {}

        def fake_make(factors, constraints=None, **_kwargs):
            captured["constraints"] = constraints
            rows = [{"a": a, "b": b} for a in (1, 2) for b in ("x", "y")]
            return [r for r in rows
                    if all(c["evaluate"](r) for c in (constraints or []))]

        monkeypatch.setitem(sys.modules, "covertable",
                            types.SimpleNamespace(make=fake_make))
        combos = pairwise._generate_with_covertable(
            {"a": [1, 2], "b": ["x", "y"]}, ["IF [a] = 1 THEN [b] = 'x'"])
        assert captured["constraints"][0]["operator"] == "fn"
        assert {"a": 1, "b": "y"} not in combos

    def test_constrained_gap_not_marked_degraded(self, monkeypatch):
        import types

        import pairwise

        def fake_make(factors, constraints=None, **_kwargs):
            rows = [{"a": a, "b": b} for a in (1, 2) for b in ("x", "y")]
            return [r for r in rows
                    if all(c["evaluate"](r) for c in (constraints or []))]

        monkeypatch.setitem(sys.modules, "covertable",
                            types.SimpleNamespace(make=fake_make))
        meta = pairwise.generate_pairwise_constrained_meta(
            {"a": [1, 2], "b": ["x", "y"]}, ["IF [a] = 1 THEN [b] = 'x'"])
        assert meta["algorithm"] == "covertable_constrained"
        assert meta["coverage_scope"] == "constrained"
        assert meta["degraded"] is False  # 缺口来自约束禁止的组合，不算覆盖降级

    def test_falls_back_when_entrypoint_missing(self, monkeypatch):
        import types

        import pairwise

        monkeypatch.setitem(sys.modules, "covertable", types.SimpleNamespace())
        assert pairwise._generate_with_covertable({"a": [1], "b": [2]}, None) is None
        fallback = pairwise.generate_pairwise_constrained_meta(
            {"a": [1, 2], "b": [3, 4]})
        assert fallback["algorithm"] == "incremental_greedy"

    def test_modeler_pairwise_flag_uses_covertable_path(self, monkeypatch):
        """--pairwise-use-covertable 必须真正接线（避免能力实现后永久闲置）。"""
        import modeler

        called: dict = {}

        def fake_constrained(params, constraints=None, max_combinations=None,
                             use_covertable=True):
            called["hit"] = True
            return {"combinations": [{"a": 1}], "degraded": False, "note": "",
                    "algorithm": "covertable"}

        monkeypatch.setattr(modeler, "_pairwise_meta_constrained", fake_constrained)
        monkeypatch.setattr(modeler, "load_params_from_registry",
                            lambda intf: {"a": [1, 2], "b": ["x", "y"]})
        intf = {"id": "POST /api/orders", "controller": "OrderController",
                "method": "POST", "full_path": "/api/orders", "request": {}}
        modeler._build_pairwise_steps(intf, {}, use_covertable=True)
        assert called.get("hit") is True
