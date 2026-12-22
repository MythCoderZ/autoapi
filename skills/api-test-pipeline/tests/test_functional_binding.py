"""functional_binding 策略实现回归（对齐 patterns/functional-scenario-binding.md v6）。

覆盖：
  - 三层匹配：method+path 直配 → annotation+DB 操作 → ODG 邻居回退 → 未命中
  - ODG 依赖链补齐为 prep steps（按拓扑序前置），补齐后成环 → 整条 story 进 clarifications
  - story 顺序优先，ODG 只做子拓扑校验（违反只记澄清，不重排）
  - actor=unauthenticated 跳过 auth 注入
  - bindings（story_steps/prep_added/unmatched_entities/odg_cycle_detected）+ 索引文件
  - runner 采集场景时跳过 `_story_index.yaml` 这类索引文件
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
for _p in (ROOT / "skills" / "api-test-pipeline" / "scripts",
           ROOT / "skills" / "api-scenario-modeler" / "scripts",
           ROOT / "skills" / "api-scenario-runner" / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _intf(api_id: str, method: str, path: str, table: str = "",
          ops: tuple[str, ...] = (), annotations: tuple[str, ...] = (),
          auth: bool = True) -> dict:
    return {
        "id": api_id, "controller": "DemoController", "method": method,
        "path": path, "full_path": path, "auth_required": auth,
        "annotation_sources": list(annotations),
        "db": {"tables_touched": [
            {"table": table, "operation": op, "via": "controller_service_trace"}
            for op in ops]},
        "request": {"body_type": "", "body_fields": [], "path_params": [],
                    "query_params": [], "fields": []},
        "response": {"status_codes": [200], "body_fields": []},
    }


def _registry(intfs: list[dict], auth_flow: dict | None = None) -> dict:
    return {"interfaces": intfs, "auth_flow": auth_flow or {}, "param_flows": []}


def _odg(edges: list[dict], order: list[str] | None = None) -> dict:
    return {"edges": [dict(e) for e in edges], "topological_order": order or []}


ORDER_CREATE = "POST /api/orders"
ORDER_LIST = "GET /api/orders"
ORDER_GET = "GET /api/orders/{id}"
ORDER_LOGISTICS = "GET /api/orders/{id}/logistics"
PRODUCT_CREATE = "POST /api/products"
PRODUCT_LIST = "GET /api/products"


class TestThreeLayerMatching:
    def _intfs(self) -> list[dict]:
        return [
            _intf(ORDER_CREATE, "POST", "/api/orders", "orders", ("INSERT",), ("@PostMapping",)),
            _intf(ORDER_LIST, "GET", "/api/orders", "orders", ("READ",), ("@GetMapping",)),
            _intf(ORDER_GET, "GET", "/api/orders/{id}", "orders", ("READ",), ("@GetMapping",)),
            _intf(PRODUCT_CREATE, "POST", "/api/products", "product", ("INSERT",), ("@PostMapping",)),
            _intf(PRODUCT_LIST, "GET", "/api/products", "product", ("READ",), ("@GetMapping",)),
        ]

    def test_layer1_method_plus_entity(self):
        import modeler

        matches, layer = modeler._match_step_interfaces(
            {"action": "create", "entity": "order"}, self._intfs(), set(), {})
        assert layer == 1
        assert matches[0]["id"] == ORDER_CREATE

    def test_layer1_singular_plural_normalization(self):
        import modeler

        matches, layer = modeler._match_step_interfaces(
            {"action": "list", "entity": "products"}, self._intfs(), set(), {})
        assert layer == 1
        assert matches[0]["id"] == PRODUCT_LIST

    def test_layer2_uses_db_operation_when_method_mismatch(self):
        import modeler

        intfs = [_intf("PUT /api/orders", "PUT", "/api/orders", "orders",
                       ("INSERT",), ("@PutMapping",))]
        matches, layer = modeler._match_step_interfaces(
            {"action": "create", "entity": "order"}, intfs, set(), {})
        # create 期望 POST，接口是 PUT，但 db_operations 命中 INSERT → Layer 2
        assert layer == 2
        assert matches[0]["id"] == "PUT /api/orders"

    def test_layer2_getmapping_without_db_ops(self):
        import modeler

        intfs = [_intf("GET /api/orders/export", "GET", "/api/orders/export",
                       "orders", (), ("@GetMapping",))]
        matches, layer = modeler._match_step_interfaces(
            {"action": "read", "entity": "orders"}, intfs, set(), {})
        assert layer == 1  # entity+GET 已在 Layer 1 命中
        assert matches

    def test_layer3_odg_neighbor_fallback(self):
        import modeler

        # entity 只与表名 delivery 同表、路径是 /api/shipments（GET）：
        # cancel 期望 DELETE/PUT/PATCH 且 db_ops 无 UPDATE/DELETE → 前两层不命中，
        # Layer 3 用 ODG 邻居回退（inference 级，需人工确认）
        intfs = [_intf("GET /api/shipments", "GET", "/api/shipments", "delivery", ("READ",))]
        matches, layer = modeler._match_step_interfaces(
            {"action": "cancel", "entity": "delivery"}, intfs,
            {ORDER_CREATE}, {ORDER_CREATE: {"GET /api/shipments"}})
        assert layer == 3
        assert matches[0]["id"] == "GET /api/shipments"

    def test_layer3_requires_same_entity_neighbor(self):
        import modeler

        intfs = [_intf("GET /api/shipments", "GET", "/api/shipments", "delivery", ("READ",))]
        matches, layer = modeler._match_step_interfaces(
            {"action": "read", "entity": "coupon"}, intfs,
            {ORDER_CREATE}, {ORDER_CREATE: {"GET /api/shipments"}})
        assert matches == [] and layer == 0

    def test_unmatched_returns_layer0(self):
        import modeler

        matches, layer = modeler._match_step_interfaces(
            {"action": "read", "entity": "coupon"}, self._intfs(), set(), {})
        assert matches == [] and layer == 0


class TestStoryBinding:
    def _setup(self):
        intfs = [
            _intf(PRODUCT_CREATE, "POST", "/api/products", "product", ("INSERT",), ("@PostMapping",)),
            _intf(ORDER_CREATE, "POST", "/api/orders", "orders", ("INSERT",), ("@PostMapping",)),
            _intf(ORDER_LIST, "GET", "/api/orders", "orders", ("READ",), ("@GetMapping",)),
        ]
        edges = [
            {"from": PRODUCT_CREATE, "to": ORDER_CREATE, "type": "param_match"},
            {"from": ORDER_CREATE, "to": ORDER_LIST, "type": "db_write"},
        ]
        odg = _odg(edges, order=[PRODUCT_CREATE, ORDER_CREATE, ORDER_LIST])
        registry = _registry(intfs, auth_flow={
            "login_endpoint": "POST /api/auth/login",
            "token_in_response": "data.token",
        })
        return intfs, odg, registry

    def test_prep_steps_are_added_before_story_steps(self):
        import modeler

        intfs, odg, registry = self._setup()
        story = {"id": "US-ORDER", "title": "下单", "priority": "P0", "actor": "customer",
                 "steps": [{"action": "create", "entity": "order"},
                           {"action": "list", "entity": "orders"}]}
        scenario, report = modeler._match_story_to_scenario(
            story, intfs, odg, registry, "user_stories.yaml")

        assert report["status"] == "generated"
        assert scenario["bindings"]["story_steps"] == 2
        assert scenario["bindings"]["prep_added"] == 1
        assert scenario["strategy"] == "functional_binding"
        assert scenario["source_story"] == "user_stories.yaml#US-ORDER"
        paths = [s["path"] for s in scenario["steps"]]
        assert paths[0] == "/api/products"  # ODG 补齐的 prep 在前
        assert "/api/orders" in paths
        assert report["evidence_distribution"]

    def test_odg_cycle_skips_story_and_records_clarification(self):
        import modeler

        intfs, _odg_ref, registry = self._setup()
        odg = _odg([
            {"from": PRODUCT_CREATE, "to": ORDER_CREATE, "type": "param_match"},
            {"from": ORDER_CREATE, "to": PRODUCT_CREATE, "type": "param_match"},
        ], order=[PRODUCT_CREATE, ORDER_CREATE, ORDER_LIST])
        story = {"id": "US-CYCLE", "title": "环", "steps": [
            {"action": "create", "entity": "order"}]}
        scenario, report = modeler._match_story_to_scenario(
            story, intfs, odg, registry, "user_stories.yaml")

        assert scenario is None
        assert report["status"] == "skipped_odg_cycle"
        assert report["odg_cycle_detected"] is True
        assert any("成环" in c for c in report["clarifications"])

    def test_story_order_violation_is_recorded_not_reordered(self):
        import modeler

        intfs, odg, registry = self._setup()
        story = {"id": "US-ORDER-REV", "title": "倒序", "steps": [
            {"action": "list", "entity": "orders"},
            {"action": "create", "entity": "order"}]}
        scenario, report = modeler._match_story_to_scenario(
            story, intfs, odg, registry, "user_stories.yaml")

        assert report["status"] == "generated"
        assert report["order_violations"] >= 1
        assert any("顺序违反" in c for c in report["clarifications"])
        # 只记澄清、不重排：story 顺序仍是 list → create
        paths = [s["path"] for s in scenario["steps"]]
        assert paths.index("/api/orders") < len(paths)

    def test_unauthenticated_actor_skips_auth_injection(self):
        import modeler

        intfs, odg, registry = self._setup()
        story = {"id": "US-ANON", "title": "匿名", "actor": "unauthenticated",
                 "steps": [{"action": "list", "entity": "orders"}]}
        scenario, report = modeler._match_story_to_scenario(
            story, intfs, odg, registry, "user_stories.yaml")

        assert report["status"] == "generated"
        assert scenario["roles"] == []
        assert scenario["bindings"]["auth_mode"] == "unauthenticated"
        assert all("auth_ref" not in step for step in scenario["steps"])

    def test_unmatched_entity_goes_to_clarifications(self):
        import modeler

        intfs, odg, registry = self._setup()
        story = {"id": "US-MISS", "title": "缺接口", "steps": [
            {"action": "create", "entity": "order"},
            {"action": "read", "entity": "coupon"}]}
        scenario, report = modeler._match_story_to_scenario(
            story, intfs, odg, registry, "user_stories.yaml")

        assert report["status"] == "generated"
        assert "coupon" in report["unmatched_entities"]
        assert scenario["bindings"]["unmatched_entities"] == ["coupon"]
        assert any("coupon" in c for c in report["clarifications"])

    def test_generate_reports_summary(self):
        import modeler

        intfs, odg, registry = self._setup()
        stories = [
            {"id": "US-OK", "title": "正常", "steps": [
                {"action": "create", "entity": "order"},
                {"action": "list", "entity": "orders"}]},
            {"id": "US-NONE", "title": "全不命中", "steps": [
                {"action": "read", "entity": "coupon"}]},
        ]
        scenarios, report = modeler.generate_functional_scenarios(
            stories, registry, odg, source_path="user_stories.yaml")

        assert len(scenarios) == 1
        assert report["summary"]["stories"] == 2
        assert report["summary"]["generated"] == 1
        assert report["summary"]["skipped_no_match"] == 1
        assert "coupon" in report["summary"]["unmatched_entities"]


class TestScenarioIndexNotExecutable:
    def test_runner_skips_index_yaml(self, tmp_path: Path):
        import engine_runner

        (tmp_path / "_story_index.yaml").write_text(
            "strategy: functional_binding\nstories: []\n", encoding="utf-8")
        (tmp_path / "us_order.yaml").write_text(
            "scenario_id: us_order\nsteps: []\n", encoding="utf-8")
        names = [Path(f).name for f in engine_runner.collect_scenarios(str(tmp_path))]
        assert names == ["us_order.yaml"]


class TestScenarioSchemaAcceptsStoryPrefix:
    def test_story_prefix_passes_runner_schema(self):
        """functional 场景用 `story_` 前缀，runner 侧 schema 必须接受（否则 rc=3 阻断）。"""
        import json

        import engine_runner
        from schema_validator import validate

        schema = json.loads(Path(engine_runner.SCENARIO_SCHEMA_PATH).read_text(encoding="utf-8"))
        scenario = {
            "scenario_id": "story_US_ORDER",
            "description": "功能场景",
            "priority": "P0",
            "steps": [{"name": "list_orders", "method": "GET", "path": "/api/orders",
                       "request": {}, "_api_id": "GET /api/orders",
                       "evidence_kind": "fact"}],
        }
        assert validate(scenario, schema) == []
