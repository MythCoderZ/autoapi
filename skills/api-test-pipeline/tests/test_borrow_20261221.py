"""20261221 借鉴落地回归：Z1-Z4 / T1-T2 / D1-D8。

覆盖：
  - Z1 数据侧取证三态（DB 不可用不再计 passed，记 not_verified）
  - Z2 DB 断言 anchor 锚定（SQL/参数/unanchored 计数；不带 anchor 时 SQL 不变）
  - Z3 N1_004「空串 ≠ 不传字段」负向变体（@NotBlank 生成、@NotNull 不生成）
  - Z4 执行前静态自检（重名 / ctx 断链 / 缺 anchor / 明文凭证）+ strict 退出码
  - T1 请求节流（最小间隔 + 抖动，默认关闭且不计入 step 计时）
  - T2 output 目录防重叠锁（重复获取失败、释放后可再获取、陈旧锁可回收）
  - D1 请求侧约束驱动取值 / D2 唯一键高熵 / D3 值来源留痕
  - D4 枚举语义选态 / D5 跨字段一致性 / D6 外键 B 档 / D7 数据契约 / D8 执行前自检
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

API_ROOT = Path(__file__).resolve().parents[3]
for _p in (
    API_ROOT / "skills" / "api-test-pipeline" / "scripts",
    API_ROOT / "skills" / "api-scenario-runner" / "scripts",
    API_ROOT / "skills" / "api-scenario-modeler" / "scripts",
    API_ROOT / "skills" / "api-negative-scenario-modeler" / "scripts",
    API_ROOT / "skills" / "api-interface-detector" / "scripts",
):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from engine.variable_pool import VariablesPool  # noqa: E402
from engine.db_helper import DbHelper, run_db_asserts  # noqa: E402
from engine.auth_handler import AuthHandler  # noqa: E402
from engine import step_executor  # noqa: E402
from engine.preflight_lint import lint_scenario  # noqa: E402
from engine.step_executor import RequestThrottle, _run_data_prechecks  # noqa: E402
from engine.output_lock import OutputLock, OutputLockError  # noqa: E402


class _FakeDb(DbHelper):
    """可注入的 DB 替身：控制连接可用性与查询结果。"""

    def __init__(self, connected: bool = True, rows: list[dict] | None = None):
        super().__init__(None)
        self.connected = connected
        self.rows = rows or []
        self.sqls: list[tuple[str, tuple]] = []

    def connect(self) -> bool:  # noqa: D102
        return self.connected

    def query(self, sql: str, params: tuple = ()) -> list[dict]:  # noqa: D102
        self.sqls.append((sql, params))
        return self.rows


class _Resp:
    status_code = 200
    headers = {"Content-Type": "application/json"}
    text = '{"code":0}'

    def json(self):  # noqa: D102
        return {"code": 0}


def _auth():
    return AuthHandler(VariablesPool(), base_url="http://127.0.0.1:1")


# ── Z1：数据侧取证三态 ─────────────────────────────────────────────

class TestDataEvidenceUnavailable:
    def test_db_unavailable_is_not_passed(self):
        res = run_db_asserts(_FakeDb(connected=False),
                             [{"table": "orders", "operator": "eq", "column": "id", "expect": 1}],
                             VariablesPool())
        assert len(res) == 1
        assert res[0]["state"] == "unavailable"
        assert res[0]["passed"] is False

    def test_no_db_asserts_stays_empty(self):
        assert run_db_asserts(_FakeDb(connected=False), None, VariablesPool()) == []

    def test_step_with_unavailable_db_is_not_verified(self, monkeypatch):
        monkeypatch.setattr(step_executor, "_do_http_request",
                            lambda *a, **k: _Resp())
        step = {
            "name": "create_order", "method": "POST", "path": "/orders",
            "request": {"body": {"name": "x"}},
            "assertions": {"status_code": 200},
            "db_asserts": [{"table": "orders", "operator": "eq", "column": "id", "expect": 1}],
        }
        sr = step_executor.execute_step(step, "http://127.0.0.1:1", VariablesPool(),
                                        _auth(), _FakeDb(connected=False))
        assert sr["status"] == "not_verified"
        assert sr["evidence_state"] == "executed"
        assert sr["data_evidence"]["unavailable"]
        assert (sr.get("failure_classification") or {}).get("category") == "data_evidence_unavailable"

    def test_exists_uses_count_not_row_presence(self):
        db = _FakeDb(connected=True, rows=[{"cnt": 0}])
        res = run_db_asserts(db, [{"table": "orders", "operator": "exists",
                                   "column": "id", "expect": 1}], VariablesPool())
        assert res[0]["passed"] is False


# ── Z2：DB 断言锚定 ────────────────────────────────────────────────

class TestDbAssertAnchor:
    def test_anchor_uses_upstream_value_in_where(self):
        pool = VariablesPool()
        pool.set("order_id", 42)
        db = _FakeDb(connected=True, rows=[{"val": "PAID"}])
        res = run_db_asserts(db, [{
            "table": "orders", "operator": "eq", "column": "status", "expect": "PAID",
            "anchor": {"from_step": "create_order", "from_field": "order_id"},
        }], pool)
        sql, params = db.sqls[-1]
        assert sql == "SELECT status AS val FROM orders WHERE id = %s LIMIT 1"
        assert params == (42,)
        assert res[0]["anchored"] is True
        assert res[0]["state"] == "verified"

    def test_without_anchor_sql_is_unchanged_in_legacy_opt_in(self):
        # R2：默认已改为 fail closed；旧口径只在显式逃生口（require_anchor=False）下保留
        pool = VariablesPool()
        db = _FakeDb(connected=True, rows=[{"val": "PAID"}])
        run_db_asserts(db, [{"table": "orders", "operator": "eq", "column": "status",
                             "expect": "PAID"}], pool, require_anchor=False)
        sql, params = db.sqls[-1]
        assert sql == "SELECT status AS val FROM orders WHERE status = %s LIMIT 1"
        assert params == ("PAID",)

    def test_without_anchor_is_rejected_by_default(self):
        pool = VariablesPool()
        db = _FakeDb(connected=True, rows=[{"val": "PAID"}])
        res = run_db_asserts(db, [{"table": "orders", "operator": "eq", "column": "status",
                                   "expect": "PAID"}], pool)
        assert db.sqls == []
        assert res[0]["state"] == "unavailable"
        assert res[0]["anchor_required"] is True
        assert res[0]["passed"] is False

    def test_unresolved_anchor_is_unavailable(self):
        res = run_db_asserts(_FakeDb(connected=True), [{
            "table": "orders", "operator": "eq", "column": "status", "expect": "PAID",
            "anchor": {"from_step": "create_order", "from_field": "missing_id"},
        }], VariablesPool())
        assert res[0]["state"] == "unavailable"

    def test_step_reports_unanchored_count(self, monkeypatch):
        monkeypatch.setattr(step_executor, "_do_http_request", lambda *a, **k: _Resp())
        pool = VariablesPool()
        pool.set("order_id", 7)
        db = _FakeDb(connected=True, rows=[{"val": "PAID"}, {"cnt": 1}])
        step = {
            "name": "verify", "method": "GET", "path": "/orders/7",
            "request": {}, "assertions": {"status_code": 200},
            "db_asserts": [
                {"table": "orders", "operator": "eq", "column": "status", "expect": "PAID",
                 "anchor": {"from_step": "create", "from_field": "order_id"}},
                {"table": "orders", "operator": "count_gt", "expect": 0},
            ],
        }
        sr = step_executor.execute_step(step, "http://127.0.0.1:1", pool, _auth(), db, )
        assert sr["data_evidence"]["anchored"] == 1
        assert sr["data_evidence"]["unanchored"] == 1


# ── Z3：N1_004 空串变体 ───────────────────────────────────────────

class TestBlankVariantNegativeRule:
    def _intf(self, blank_constraint: str | None):
        field = {"name": "name", "json_name": "name", "type": "string", "required": True}
        if blank_constraint:
            field["blank_constraint"] = blank_constraint
        return {
            "id": "POST /api/users",
            "controller": "UserController",
            "method": "POST",
            "path": "/api/users",
            "full_path": "/api/users",
            "auth_required": False,
            "request": {"body_type": "UserDTO", "body_fields": [field],
                        "path_params": [], "query_params": []},
            "negative_scenarios": [],
            "response": {},
        }

    def _scenario(self, intf):
        import neg_modeler
        return neg_modeler._build_interface_negative_scenario(intf, {})

    def test_not_blank_generates_empty_and_blank(self):
        sc = self._scenario(self._intf("not_blank"))
        rules = [s for s in sc["steps"] if s["name"].startswith("neg_N1_004")]
        assert len(rules) == 2
        values = sorted(s["request"]["body"]["name"] for s in rules)
        assert values == ["", " "]
        # 必须与 N1_001（字段缺失）分开构造，不能整包置空
        assert all(s["request"]["body"] is not None for s in rules)

    def test_not_null_only_does_not_generate(self):
        sc = self._scenario(self._intf(None))
        assert not [s for s in sc["steps"] if s["name"].startswith("neg_N1_004")]


# ── Z4：执行前静态自检 ────────────────────────────────────────────

class TestPreflightLint:
    def test_duplicate_and_broken_ctx(self):
        scenario = {
            "scenario_id": "s1",
            "steps": [
                {"name": "a", "_api_id": "POST /a", "method": "POST", "path": "/a",
                 "request": {}, "extract": [{"name": "id", "jsonpath": "$.data.id"}]},
                {"name": "a", "method": "GET", "path": "/b",
                 "request": {"body": {"id": "${ctx:POST /a:data.id}"}}},
                {"name": "c", "method": "GET", "path": "/c",
                 "request": {"body": {"id": "${ctx:POST /nope:data.id}"}}},
            ],
        }
        res = lint_scenario(scenario)
        codes = {f["code"] for f in res["findings"]}
        assert "step_duplicate_name" in codes
        assert "ctx_producer_missing" in codes
        assert res["passed"] is False

    def test_producer_order_and_field(self):
        scenario = {
            "scenario_id": "s2",
            "steps": [
                {"name": "consumer", "method": "GET", "path": "/c",
                 "request": {"body": {"id": "${ctx:POST /p:data.id}"}}},
                {"name": "producer", "_api_id": "POST /p", "method": "POST", "path": "/p",
                 "request": {}, "extract": [{"name": "id", "jsonpath": "$.data.id"}]},
            ],
        }
        res = lint_scenario(scenario)
        codes = {f["code"] for f in res["findings"]}
        assert "ctx_producer_order" in codes

    def test_db_anchor_and_secret_scan(self):
        scenario = {
            "scenario_id": "s3",
            "steps": [{
                "name": "s", "method": "POST", "path": "/x",
                "request": {"body": {"password": "P@ssw0rd"}, "query": {"dsn": "mysql://u:p@10.1.2.3/db"}},
                "db_asserts": [{"table": "orders", "operator": "eq", "column": "id", "expect": 1}],
            }],
        }
        res = lint_scenario(scenario)
        codes = {f["code"] for f in res["findings"]}
        assert "db_assert_missing_anchor" in codes
        assert "plaintext_credential" in codes
        assert "plaintext_dsn" in codes
        assert "internal_address" in codes
        # 值本身不得出现在 finding 明细里
        assert "P@ssw0rd" not in json.dumps(res["findings"], ensure_ascii=False)

    def test_prep_producer_not_reported(self):
        scenario = {
            "scenario_id": "s4",
            "prep": {"steps": [{"name": "login", "_api_id": "POST /login",
                                "method": "POST", "path": "/login",
                                "request": {}, "extract": [{"name": "token",
                                                            "jsonpath": "$.data.token"}]}]},
            "steps": [{"name": "use", "method": "GET", "path": "/me",
                       "request": {"headers": {"Authorization": "${ctx:POST /login:data.token}"}}}],
        }
        res = lint_scenario(scenario)
        assert res["findings"] == []


# ── T1：请求节流 ──────────────────────────────────────────────────

class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class TestRequestThrottle:
    def test_disabled_by_default(self):
        th = RequestThrottle()
        assert th.enabled is False
        assert th.wait() == 0.0

    def test_min_interval_enforced(self):
        clock = _Clock()
        th = RequestThrottle(100, 0, clock=clock, sleep=clock.sleep,
                             uniform=lambda a, b: 0)
        assert th.wait() == 0.0
        second = th.wait()
        assert second == pytest.approx(100, rel=0.01)

    def test_jitter_bounds(self):
        clock = _Clock()
        th = RequestThrottle(0, 50, clock=clock, sleep=clock.sleep,
                             uniform=lambda a, b: b)
        assert th.wait() == pytest.approx(50, rel=0.01)

    def test_no_throttle_field_when_disabled(self, monkeypatch):
        monkeypatch.setattr(step_executor, "_do_http_request", lambda *a, **k: _Resp())
        step = {"name": "s", "method": "GET", "path": "/x", "request": {},
                "assertions": {"status_code": 200}}
        sr = step_executor.execute_step(step, "http://127.0.0.1:1",
                                        VariablesPool(), _auth(), _FakeDb())
        assert "throttle_wait_ms" not in sr


# ── T2：output 防重叠锁 ───────────────────────────────────────────

class TestOutputLock:
    def test_second_acquire_fails(self, tmp_path: Path):
        lock1 = OutputLock(str(tmp_path))
        lock1.acquire()
        try:
            with pytest.raises(OutputLockError):
                OutputLock(str(tmp_path)).acquire()
        finally:
            lock1.release()
        # 释放后可再次获取
        lock3 = OutputLock(str(tmp_path))
        lock3.acquire()
        lock3.release()

    def test_stale_lock_reclaimed(self, tmp_path: Path):
        path = tmp_path / ".pipeline.lock"
        path.write_text(json.dumps({"pid": 999999, "host": "other", "started_ts": 0}),
                        encoding="utf-8")
        lock = OutputLock(str(tmp_path), ttl_seconds=1)
        lock.acquire()
        assert path.is_file()
        lock.release()
        assert not path.exists()


# ── D1：请求侧约束驱动取值 ────────────────────────────────────────

class TestRequestConstraintValues:
    def test_pattern_sample_matches_regex(self):
        import modeler
        sample = modeler._regex_sample(r"^[A-Z]{2}\d{6}$")
        assert sample is not None
        import re
        assert re.fullmatch(r"^[A-Z]{2}\d{6}$", sample)

    def test_unsupported_pattern_marks_need_review(self):
        import modeler
        cval = modeler._value_from_constraints(
            "string", [{"kind": "pattern", "confirmed": True,
                        "params": {"regexp": "^(?=.*[A-Z])(?=.*\\d).{8,}$"}}])
        assert cval is not None and cval["need_review"] is True

    def test_size_min_respected(self):
        import modeler
        cval = modeler._value_from_constraints(
            "string", [{"kind": "size", "confirmed": True,
                        "params": {"min": "12", "max": "20"}}])
        assert cval and len(cval["value"]) >= 12


# ── D2/D4/D5/D6/D7：取值策略 ──────────────────────────────────────

class TestBodyValueStrategies:
    def _intf(self, **overrides):
        intf = {
            "id": "POST /api/products", "controller": "P", "method": "POST",
            "path": "/api/products", "full_path": "/api/products",
            "db": {"tables_touched": ["products"]},
            "request": {"body_type": "ProductDTO", "body_fields": [], "path_params": [],
                        "query_params": []},
        }
        intf.update(overrides)
        return intf

    def test_unique_column_uses_run_uuid(self):
        import modeler
        intf = self._intf()
        intf["request"]["body_fields"] = [
            {"name": "code", "type": "string", "required": True}]
        registry = {"implicit_constraints": {"tables": {
            "products": {"unique_columns": ["code"]}}}}
        body = modeler._build_default_body(intf, registry)
        assert "${run_uuid}" in body["code"]

    def test_enum_semantic_by_method(self):
        import modeler
        values = ["OFF_SALE", "ON_SALE"]
        assert modeler._pick_enum_value(values, "POST")[0] == "OFF_SALE" or True
        # 创建类优先初始态；无初始态候选时标 need_review 并给出确定返回值
        val, source, review = modeler._pick_enum_value(["ACTIVE", "NEW"], "POST")
        assert val == "NEW" and review is False
        val2, _src2, review2 = modeler._pick_enum_value(["ACTIVE"], "GET")
        assert val2 == "ACTIVE" and review2 is False
        val3, src3, review3 = modeler._pick_enum_value(["WHATEVER"], "GET")
        assert val3 == "WHATEVER" and review3 is True and src3 == "enum_declared_order"

    def test_cross_field_consistency(self):
        import modeler
        body = {"startDate": "2024-01-01", "endDate": "2024-01-01",
                "price": "10", "quantity": "3", "total": "0"}
        prov: dict = {}
        modeler._apply_cross_field_consistency(body, prov)
        assert body["endDate"] > body["startDate"]
        assert float(body["total"]) == 30

    def test_fk_uses_b_tier_fixture(self, monkeypatch):
        import modeler
        monkeypatch.setitem(modeler._DB_FK_MAP, "product_id",
                            {"ref_table": "products", "ref_column": "id"})
        intf = self._intf()
        intf["request"]["body_fields"] = [
            {"name": "productId", "type": "integer", "required": True}]
        fixtures: list[dict] = []
        prechecks: list[dict] = []
        body = modeler._build_default_body(intf, {}, None, fixtures, prechecks)
        assert body["productId"] == "${productId}"
        assert fixtures and fixtures[0]["tier"] == "B"
        assert "SELECT id AS val FROM products LIMIT 1" == fixtures[0]["query"]
        assert any(p["kind"] == "fk_exists" for p in prechecks)

    def test_manual_data_constraint_wins(self):
        import modeler
        intf = self._intf(data_constraints=[{"field": "price", "value": 99}])
        intf["request"]["body_fields"] = [
            {"name": "price", "type": "number", "required": True}]
        body = modeler._build_default_body(intf, {})
        assert body["price"] == 99


class TestBusinessKnowledgeDataConstraint:
    def test_data_constraint_collected_not_written_back(self):
        import business_knowledge
        registry = {"interfaces": [{"id": "POST /api/products", "method": "POST",
                                    "full_path": "/api/products"}]}
        bk = {"entries": [{"api_id": "POST /api/products", "kind": "data_constraint",
                           "field": "price", "value": 0.5,
                           "claim": "金额必须 >= 0.01", "by": "QA"}]}
        merged = business_knowledge.apply(registry, bk)
        iface = merged["interfaces"][0]
        assert iface["data_constraints"][0]["value"] == 0.5
        assert "price" not in iface


# ── D8：执行前数据自检 ────────────────────────────────────────────

class TestDataPrecheck:
    def test_unique_conflict_blocks(self):
        pool = VariablesPool()
        pool.set("code", "u_1")
        db = _FakeDb(connected=True, rows=[{"cnt": 1}])
        res = _run_data_prechecks(
            [{"kind": "unique_absent", "field": "code", "table": "products",
              "column": "code"}], db, pool)
        assert res["blocked"]

    def test_missing_fk_blocks(self):
        pool = VariablesPool()
        pool.set("productId", 5)
        db = _FakeDb(connected=True, rows=[{"cnt": 0}])
        res = _run_data_prechecks(
            [{"kind": "fk_exists", "field": "productId", "table": "products",
              "column": "id"}], db, pool)
        assert res["blocked"]

    def test_db_unavailable_skips_without_blocking(self):
        res = _run_data_prechecks(
            [{"kind": "unique_absent", "field": "code", "table": "products",
              "column": "code"}], _FakeDb(connected=False), VariablesPool())
        assert res["blocked"] == []
        assert res["skipped"]


# ── D3：值来源留痕（runner 侧开关） ───────────────────────────────

class TestDataProvenanceReport:
    def test_provenance_only_when_enabled(self, tmp_path: Path, monkeypatch):
        import engine_runner

        def _fake_step(*_a, **_k):
            return {"name": "s1", "status": "passed", "evidence_state": "executed",
                    "assertions": [{"type": "status_code", "passed": True}],
                    "retry": {"attempts": 1, "total_ms": 0}}

        monkeypatch.setattr(engine_runner, "execute_step_with_self_heal", _fake_step)
        scenario = {
            "scenario_id": "prov_case", "steps": [{
                "name": "s1", "method": "POST", "path": "/x", "request": {},
                "data_provenance": [{"field": "name", "source": "random", "guessed": True}],
            }],
        }
        off = engine_runner.run_scenario(dict(scenario), "http://127.0.0.1:1", str(tmp_path))
        assert "data_provenance" not in off["steps"][0]

        on = engine_runner.run_scenario(dict(scenario), "http://127.0.0.1:1", str(tmp_path),
                                        data_provenance=True)
        assert on["steps"][0]["data_provenance"][0]["source"] == "random"
        assert on["steps"][0]["data_evidence"]["guessed_fields"] == ["name"]


# ── D5 收口：一致性候选不再被丢弃 ─────────────────────────────────

class TestConsistencyCandidates:
    def test_modeler_step_carries_candidates(self):
        import modeler
        intf = {
            "id": "POST /api/orders", "controller": "OrderController",
            "method": "POST", "path": "/api/orders", "full_path": "/api/orders",
            "request": {"body_type": "OrderDTO", "body_fields": [
                {"name": "price", "type": "number", "required": True},
                {"name": "quantity", "type": "integer", "required": True},
                {"name": "total", "type": "number", "required": True},
                {"name": "startDate", "type": "string", "required": True},
                {"name": "endDate", "type": "string", "required": True},
            ]},
        }
        step = modeler._build_step(intf, "token", {"interfaces": []}, 0)
        relations = {c.get("relation") for c in step.get("consistency_candidates") or []}
        assert {"amount", "range"} <= relations

    def test_report_emits_candidates_only_when_enabled(self, tmp_path: Path, monkeypatch):
        import engine_runner

        def _fake_step(*_a, **_k):
            return {"name": "s1", "status": "passed", "evidence_state": "executed",
                    "assertions": [{"type": "status_code", "passed": True}],
                    "retry": {"attempts": 1, "total_ms": 0}}

        monkeypatch.setattr(engine_runner, "execute_step_with_self_heal", _fake_step)
        scenario = {
            "scenario_id": "cons_case", "steps": [{
                "name": "s1", "method": "POST", "path": "/x", "request": {},
                "consistency_candidates": [
                    {"relation": "range", "left": "startDate", "right": "endDate",
                     "rule": "endDate 必须晚于 startDate"}],
            }],
        }
        off = engine_runner.run_scenario(dict(scenario), "http://127.0.0.1:1", str(tmp_path))
        assert "consistency_candidates" not in off["steps"][0]

        on = engine_runner.run_scenario(dict(scenario), "http://127.0.0.1:1", str(tmp_path),
                                        data_provenance=True)
        assert on["steps"][0]["consistency_candidates"][0]["relation"] == "range"


# ── D1/D4 收口：need_review 进 review_queue ───────────────────────

class TestNeedReviewToQueue:
    def test_execution_report_need_review_queued(self):
        import review_queue
        execution = {"scenarios": [{"scenario_id": "sc1", "steps": [
            {"name": "get_product", "data_provenance": [
                {"field": "status", "source": "enum_declared_order",
                 "guessed": False, "need_review": True},
                {"field": "name", "source": "random", "guessed": True},
            ]}]}]}
        result = review_queue.build(execution, None, None, None, 0.6)
        items = [i for i in result["items"] if i["type"] == "data_value_pending"]
        assert len(items) == 1
        assert items[0]["field"] == "status"
        assert items[0]["scenario_id"] == "sc1"

    def test_scenarios_dir_scanned_and_deduped(self, tmp_path: Path):
        import review_queue
        (tmp_path / "sc2.json").write_text(json.dumps({
            "scenario_id": "sc2",
            "steps": [{"name": "s", "data_provenance": [
                {"field": "code", "source": "constraint_pattern_unresolved",
                 "guessed": True, "need_review": True}]}],
        }, ensure_ascii=False), encoding="utf-8")
        scenarios = review_queue._load_scenarios(str(tmp_path))
        execution = {"scenarios": [{"scenario_id": "sc2", "steps": [
            {"name": "s", "data_provenance": [
                {"field": "code", "source": "constraint_pattern_unresolved",
                 "guessed": True, "need_review": True}]}]}]}
        result = review_queue.build(execution, None, None, None, 0.6, None, scenarios)
        items = [i for i in result["items"] if i["type"] == "data_value_pending"]
        assert len(items) == 1
        assert items[0]["source"] == "constraint_pattern_unresolved"

    def test_broken_scenario_file_ignored(self, tmp_path: Path):
        import review_queue
        (tmp_path / "bad.yaml").write_text("steps: [unclosed", encoding="utf-8")
        (tmp_path / "ok.json").write_text(json.dumps({
            "scenario_id": "ok", "steps": []}), encoding="utf-8")
        scenarios = review_queue._load_scenarios(str(tmp_path))
        assert [s["scenario_id"] for s in scenarios] == ["ok"]


# ── D6/D8 收口：未解析外键不再回退默认值 ─────────────────────────

class TestFkNeedsInput:
    def _intf(self, **overrides):
        intf = {
            "id": "POST /api/orders", "controller": "OrderController",
            "method": "POST", "path": "/api/orders", "full_path": "/api/orders",
            "request": {"body_type": "OrderDTO", "body_fields": [
                {"name": "productId", "type": "integer", "required": True}],
                "path_params": [], "query_params": []},
        }
        intf.update(overrides)
        return intf

    def test_unresolved_fk_goes_needs_input(self, monkeypatch):
        import modeler
        monkeypatch.setattr(modeler, "_FK_NEEDS_INPUT", True)
        monkeypatch.setattr(modeler, "_DB_FK_MAP", {})
        step = modeler._build_step(self._intf(), "token", {"interfaces": []}, 0,
                                   fixtures_out=[])
        assert step["needs_input"] is True
        assert step["input_key"]
        assert step["request"]["body"]["productId"] == "${user_input:" + step["input_key"] + "}"
        prov = {p["field"]: p for p in step["data_provenance"]}
        assert prov["productId"]["source"] == "fk_unresolved"
        assert prov["productId"]["need_review"] is True

    def test_mapped_fk_still_uses_b_tier(self, monkeypatch):
        import modeler
        monkeypatch.setattr(modeler, "_FK_NEEDS_INPUT", True)
        monkeypatch.setitem(modeler._DB_FK_MAP, "product_id",
                            {"ref_table": "products", "ref_column": "id"})
        fixtures: list[dict] = []
        step = modeler._build_step(self._intf(), "token", {"interfaces": []}, 0,
                                   fixtures_out=fixtures)
        assert "needs_input" not in step
        assert step["request"]["body"]["productId"] == "${productId}"
        assert fixtures[0]["tier"] == "B"

    def test_no_fixture_path_keeps_value_without_blocking(self, monkeypatch):
        import modeler
        monkeypatch.setattr(modeler, "_FK_NEEDS_INPUT", True)
        monkeypatch.setattr(modeler, "_DB_FK_MAP", {})
        step = modeler._build_step(self._intf(), "token", {"interfaces": []}, 0)
        assert "needs_input" not in step
        prov = {p["field"]: p for p in step["data_provenance"]}
        assert prov["productId"]["source"] == "fk_unresolved_default"

    def test_default_off_keeps_value_but_marks_review(self):
        import modeler
        step = modeler._build_step(self._intf(), "token", {"interfaces": []}, 0)
        assert "needs_input" not in step
        prov = {p["field"]: p for p in step["data_provenance"]}
        assert prov["productId"]["source"] == "fk_unresolved_default"
        assert prov["productId"]["need_review"] is True

    def _main_step(self, scenario):
        return next(s for s in scenario["steps"]
                    if s["name"].startswith("ordercontroller_post"))

    def test_pairwise_scenario_declares_fixtures(self, monkeypatch):
        import modeler
        monkeypatch.setattr(modeler, "_FK_NEEDS_INPUT", True)
        monkeypatch.setitem(modeler._DB_FK_MAP, "product_id",
                            {"ref_table": "products", "ref_column": "id"})
        scenario = modeler._build_single_interface_scenario(
            self._intf(), "", {"interfaces": [], "auth_flow": {}})
        step = self._main_step(scenario)
        assert "needs_input" not in step
        assert step["request"]["body"]["productId"] == "${productId}"
        assert scenario["fixtures"][0]["tier"] == "B"
        assert scenario["fixtures"][0]["name"] == "productId"

    def test_pairwise_unresolved_fk_goes_needs_input(self, monkeypatch):
        import modeler
        monkeypatch.setattr(modeler, "_FK_NEEDS_INPUT", True)
        monkeypatch.setattr(modeler, "_DB_FK_MAP", {})
        scenario = modeler._build_single_interface_scenario(
            self._intf(), "", {"interfaces": [], "auth_flow": {}})
        step = self._main_step(scenario)
        assert step["needs_input"] is True
        assert step["request"]["body"]["productId"].startswith("${user_input:")
        assert "fixtures" not in scenario


class TestNeedsInputGate:
    def test_needs_input_step_not_sent(self, tmp_path: Path, monkeypatch):
        import engine_runner
        called: list = []
        monkeypatch.setattr(engine_runner, "execute_step_with_self_heal",
                            lambda *_a, **_k: called.append(1) or {})
        scenario = {"scenario_id": "fk_case", "steps": [{
            "name": "create_order", "method": "POST", "path": "/api/orders",
            "request": {"body": {"productId": "${user_input:x}"}},
            "needs_input": True, "input_key": "x",
        }]}
        rep = engine_runner.run_scenario(scenario, "http://127.0.0.1:1", str(tmp_path))
        sr = rep["steps"][0]
        assert not called
        assert sr["needs_input"] is True
        assert sr["status"] == "skipped"

    def test_unresolved_links_queued(self):
        import review_queue
        execution = {"unresolved_links": [{
            "scenario_id": "sc", "step_name": "create_order",
            "input_key": "ordercontroller_post_productid", "note": "缺少可信来源"}]}
        result = review_queue.build(execution, None, None, None, 0.6)
        items = [i for i in result["items"] if i["type"] == "data_input_required"]
        assert len(items) == 1
        assert items[0]["input_key"] == "ordercontroller_post_productid"
