"""流程参数关联回归测试（V1 值指纹关联层 / V2 候选来源留档 / V3 就近优先）。

覆盖：
  - V3：多个上游都声明同一目标参数时，取离当前步骤最近的生产者
  - V1：上游响应值指纹反查 —— 同名命中升级 bound、异名命中仅 need_review
  - V1：噪声值 / 短数字 / 脱敏占位值一律不参与指纹匹配
  - V1：无样本时绑定结果与历史口径一致（不产生 step_response 绑定）
  - V2：need_review 绑定附候选来源 alternatives（纯增量、不改主选与 status）
"""
from __future__ import annotations

import sys
from pathlib import Path

API_ROOT = Path(__file__).resolve().parents[3]
MODELER_SCRIPTS = API_ROOT / "skills" / "api-scenario-modeler" / "scripts"
RUNNER_SCRIPTS = API_ROOT / "skills" / "api-scenario-runner" / "scripts"
for _p in (MODELER_SCRIPTS, RUNNER_SCRIPTS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from flow_chain import normalize_path  # noqa: E402
from flow_inference import (  # noqa: E402
    _fingerprint_ok,
    _flatten_response,
    infer_bindings,
)
import review_queue  # noqa: E402


def _intf(api_id: str, method: str, path: str, *, body=(), query=(),
          path_params=()) -> dict:
    return {
        "id": api_id,
        "method": method,
        "path": path,
        "full_path": path,
        "request": {
            "path_params": list(path_params),
            "query_params": list(query),
            "body_fields": list(body),
            "header_params": [],
        },
        "response": {"body_fields": [{"json_name": "id"}, {"json_name": "orderNo"}]},
    }


def _sample(method: str, tpl_path: str, *, body=None, query=None,
            response=None, concrete_path=None) -> tuple[str, dict]:
    return f"{method} {normalize_path(tpl_path)}", {
        "sample_id": f"{method} {tpl_path}",
        "method": method,
        "path": concrete_path or tpl_path,
        "request": {"body": body or {}, "query": query or {}},
        "response": response,
    }


def _bindings(step_interfaces, registry, samples=None) -> list[dict]:
    return infer_bindings(step_interfaces, registry or {}, samples)["bindings"]


def _summary(step_interfaces, registry, samples=None) -> dict:
    return infer_bindings(step_interfaces, registry or {}, samples)["summary"]

def _find(bindings: list[dict], step_index: int, target_key: str) -> dict:
    for b in bindings:
        if b["step_index"] == step_index and b["target_key"] == target_key:
            return b
    raise AssertionError(f"未找到绑定 {step_index}:{target_key}；实际 {bindings}")


# ── V3：param_flows 就近优先 ────────────────────────────────────────

class TestNearestProducer:
    def test_param_flows_prefers_nearest_producer(self):
        steps = [
            _intf("POST /orders", "POST", "/orders"),
            _intf("POST /orders/draft", "POST", "/orders/draft"),
            _intf("GET /orders/{id}", "GET", "/orders/{id}", path_params=["id"]),
        ]
        registry = {"param_flows": [
            {"from": {"api": "POST /orders", "field": "id"},
             "to": {"api": "GET /orders/{id}", "param": "id"}},
            {"from": {"api": "POST /orders/draft", "field": "id"},
             "to": {"api": "GET /orders/{id}", "param": "id"}},
        ]}
        b = _find(_bindings(steps, registry), 2, "path.id")
        assert b["source_expr"] == "$.step_1.response.id"
        assert b["status"] == "bound"

    def test_single_producer_unchanged(self):
        steps = [
            _intf("POST /orders", "POST", "/orders"),
            _intf("GET /orders/{id}", "GET", "/orders/{id}", path_params=["id"]),
        ]
        registry = {"param_flows": [
            {"from": {"api": "POST /orders", "field": "id"},
             "to": {"api": "GET /orders/{id}", "param": "id"}},
        ]}
        b = _find(_bindings(steps, registry), 1, "path.id")
        assert b["source_expr"] == "$.step_0.response.id"


# ── V1：值指纹关联 ─────────────────────────────────────────────────

class TestValueFingerprint:
    def _chain(self):
        return [
            _intf("POST /orders", "POST", "/orders", body=["orderNo"]),
            _intf("POST /payments", "POST", "/payments", body=["orderNo", "bizNo"]),
        ]

    def test_same_name_value_upgrades_to_bound(self):
        steps = self._chain()
        samples = dict([
            _sample("POST", "/orders", body={"orderNo": "ORD2026001"},
                    response={"code": 0, "data": {"orderNo": "ORD2026001"}}),
            _sample("POST", "/payments", body={"orderNo": "ORD2026001", "bizNo": "X"},
                    response={"code": 0}),
        ])
        b = _find(_bindings(steps, {}, samples), 1, "body.orderNo")
        assert b["status"] == "bound"
        assert b["source_kind"] == "step_response"
        assert b["source_expr"] == "$.step_0.response.data.orderNo"
        assert b["evidence"] == ["sample_response:POST /orders:data.orderNo"]
        assert _summary(steps, {}, samples)["value_fingerprint"] == 1

    def test_diff_name_value_stays_need_review(self):
        steps = self._chain()
        samples = dict([
            _sample("POST", "/orders", body={"orderNo": "ORD2026001"},
                    response={"code": 0, "data": {"orderNo": "ORD2026001"}}),
            _sample("POST", "/payments", body={"orderNo": "other", "bizNo": "ORD2026001"},
                    response={"code": 0}),
        ])
        b = _find(_bindings(steps, {}, samples), 1, "body.bizNo")
        assert b["status"] == "need_review"
        assert b["source_expr"] == "$.step_0.response.data.orderNo"

    def test_noise_and_short_values_not_matched(self):
        steps = [
            _intf("POST /orders", "POST", "/orders"),
            _intf("POST /payments", "POST", "/payments", body=["status", "flag"]),
        ]
        samples = dict([
            _sample("POST", "/orders", body={},
                    response={"data": {"status": 200, "flag": "1"}}),
            _sample("POST", "/payments", body={"status": 200, "flag": "1"},
                    response={"code": 0}),
        ])
        bindings = _bindings(steps, {}, samples)
        status = _find(bindings, 1, "body.status")
        flag = _find(bindings, 1, "body.flag")
        assert status["source_kind"] == "sample"
        assert flag["source_kind"] == "sample"

    def test_redacted_value_not_matched(self):
        masked = "***redacted(len=11,sha256=abcd1234)"
        steps = [
            _intf("POST /orders", "POST", "/orders"),
            _intf("POST /payments", "POST", "/payments", body=["mobile"]),
        ]
        samples = dict([
            _sample("POST", "/orders", body={}, response={"data": {"mobile": masked}}),
            _sample("POST", "/payments", body={"mobile": masked}, response={"code": 0}),
        ])
        b = _find(_bindings(steps, {}, samples), 1, "body.mobile")
        assert b["source_kind"] == "sample"
        assert "已脱敏" in b["reason"]

    def test_path_param_value_matched(self):
        steps = [
            _intf("POST /orders", "POST", "/orders"),
            _intf("GET /orders/{orderNo}", "GET", "/orders/{orderNo}",
                  path_params=["orderNo"]),
        ]
        samples = dict([
            _sample("POST", "/orders", body={},
                    response={"data": {"orderNo": "ORD2026001"}}),
            _sample("GET", "/orders/{orderNo}", concrete_path="/orders/ORD2026001",
                    response={"data": {"orderNo": "ORD2026001"}}),
        ])
        b = _find(_bindings(steps, {}, samples), 1, "path.orderNo")
        assert b["status"] == "bound"
        assert b["source_expr"] == "$.step_0.response.data.orderNo"

    def test_without_samples_keeps_legacy_result(self):
        steps = self._chain()
        bindings = _bindings(steps, {}, None)
        assert all(b["source_kind"] != "step_response" for b in bindings)
        b = _find(bindings, 1, "body.orderNo")
        assert b["status"] == "bound"
        assert b["source_kind"] == "code_infer"
        assert b["source_expr"] == "default"
        assert _summary(steps, {}, None)["value_fingerprint"] == 0


# ── V1：防护门与响应展平 ───────────────────────────────────────────

class TestFingerprintGuards:
    def test_gate(self):
        assert _fingerprint_ok("ORD2026001")
        assert _fingerprint_ok("1234")
        assert not _fingerprint_ok("123")
        assert not _fingerprint_ok("1")
        assert not _fingerprint_ok("200")
        assert not _fingerprint_ok("ok")
        assert not _fingerprint_ok(True)
        assert not _fingerprint_ok(None)
        assert not _fingerprint_ok("***redacted(len=3,sha256=abc)")

    def test_flatten_skips_arrays_and_sensitive_leaves(self):
        rows = _flatten_response({"data": {"id": "ORD1",
                                          "records": [{"id": "X"}],
                                          "access_token": "abc123"}})
        paths = [r[0] for r in rows]
        assert "data.id" in paths
        assert all("records" not in p for p in paths)
        assert all("token" not in p for p in paths)

    def test_flatten_has_upper_bound(self):
        payload = {"data": {f"k{i}": f"value{i}" for i in range(500)}}
        assert len(_flatten_response(payload)) <= 200


# ── V2：待确认绑定附候选来源（alternatives） ────────────────────────

class TestBindingAlternatives:
    def _chain(self, body_fields=("bizNo",)):
        return [
            _intf("POST /orders", "POST", "/orders"),
            _intf("POST /payments", "POST", "/payments"),
            _intf("POST /refunds", "POST", "/refunds", body=list(body_fields)),
        ]

    def _samples(self, biz_value="ORD2026001", order_resp=None):
        return dict([
            _sample("POST", "/orders", body={},
                    response=order_resp if order_resp is not None else
                    {"data": {"orderNo": "ORD2026001", "extNo": "ORD2026001"}}),
            _sample("POST", "/payments", body={}, response={"data": {}}),
            _sample("POST", "/refunds", body={"bizNo": biz_value}, response={"code": 0}),
        ])

    def test_need_review_keeps_other_candidates(self):
        bindings = _bindings(self._chain(), {}, self._samples())
        b = _find(bindings, 2, "body.bizNo")
        assert b["status"] == "need_review"
        # 主选不变：仍是就近+同名优先选出的那一条
        assert b["source_expr"].startswith("$.step_0.response.data.")
        alternatives = b["alternatives"]
        assert alternatives, "异名同值命中时应留档其它候选来源"
        assert "data.orderNo" in {a["field"] for a in alternatives}
        assert b["source_expr"] not in {a["source_expr"] for a in alternatives}
        assert all(a["rule"] == "sample_response" for a in alternatives)
        assert all(a["api_id"] == "POST /orders" for a in alternatives)

    def test_alternatives_capped_at_three(self):
        resp = {"data": {f"f{i}": "ORD2026001" for i in range(5)}}
        bindings = _bindings(self._chain(), {}, self._samples(order_resp=resp))
        b = _find(bindings, 2, "body.bizNo")
        assert b["status"] == "need_review"
        assert len(b["alternatives"]) <= 3

    def test_single_candidate_keeps_binding_shape(self):
        resp = {"data": {"orderNo": "ORD2026001"}}
        bindings = _bindings(self._chain(), {}, self._samples(order_resp=resp))
        b = _find(bindings, 2, "body.bizNo")
        assert b["status"] == "need_review"
        assert "alternatives" not in b, "无备选时不得新增字段（默认产物不变）"

    def test_bound_binding_has_no_alternatives(self):
        steps = self._chain()
        samples = dict([
            _sample("POST", "/orders", body={},
                    response={"data": {"bizNo": "ORD2026001"}}),
            _sample("POST", "/payments", body={}, response={"data": {}}),
            _sample("POST", "/refunds", body={"bizNo": "ORD2026001"}, response={"code": 0}),
        ])
        b = _find(_bindings(steps, {}, samples), 2, "body.bizNo")
        assert b["status"] == "bound"
        assert "alternatives" not in b

    def test_without_samples_no_alternatives(self):
        bindings = _bindings(self._chain(), {}, None)
        assert all("alternatives" not in b for b in bindings)


class TestReviewQueueAlternatives:
    def _flow_plan(self):
        return {"chains": [{
            "chain_id": "c1", "status": "draft", "scenario_id": "flow_c1",
            "steps": [{
                "api_id": "POST /refunds",
                "param_bindings": [{
                    "target_key": "body.bizNo", "target_type": "body",
                    "source_kind": "step_response",
                    "source_expr": "$.step_0.response.data.extNo",
                    "status": "need_review", "reason": "异名同值待确认",
                    "evidence": ["sample_response:POST /orders:data.extNo"],
                    "alternatives": [{
                        "api_id": "POST /orders", "step_index": 0,
                        "field": "data.orderNo",
                        "source_expr": "$.step_0.response.data.orderNo",
                        "rule": "sample_response",
                        "evidence_kind": "sample_response",
                    }],
                }],
            }],
        }]}

    def test_pending_item_lists_alternatives(self):
        result = review_queue.build(None, None, None, None, 0.6, self._flow_plan())
        items = [i for i in result["items"] if i["type"] == "flow_binding_pending"]
        assert len(items) == 1
        assert "备选来源" in items[0]["evidence"]
        assert items[0]["alternatives"][0]["field"] == "data.orderNo"

    def test_pending_item_without_alternatives_keeps_shape(self):
        plan = self._flow_plan()
        plan["chains"][0]["steps"][0]["param_bindings"][0].pop("alternatives")
        result = review_queue.build(None, None, None, None, 0.6, plan)
        item = [i for i in result["items"] if i["type"] == "flow_binding_pending"][0]
        assert "备选来源" not in item["evidence"]
        assert "alternatives" not in item
