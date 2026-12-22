"""契约化请求构造回归（2026-12-22 第四轮）。

对应 61 个 real_bug 失败场景的根因：
  - 场景生成器给 query/path 参数填 {} / [] / ""，给 consumes 限定接口发 JSON
  - runner 只按 JSON 发送，不识别 form / multipart / xml / text
  - 分类器只识别 HTTP 400 的参数错误，HTTP 200 包装的 40001/40002/40004/40301 全判 real_bug
  - 非包装响应（String/XML/text/Map）也被套上 $.code JSONPath 断言
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for _p in (
    ROOT / "skills" / "api-test-pipeline" / "scripts",
    ROOT / "skills" / "api-scenario-runner" / "scripts",
    ROOT / "skills" / "api-scenario-modeler" / "scripts",
    ROOT / "skills" / "api-interface-detector" / "scripts",
):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import detector  # noqa: E402
import modeler  # noqa: E402
from engine import step_executor  # noqa: E402

_REGISTRY = {
    "response_format": {
        "detected": True, "wrapper_class": "Result", "code_field": "code",
        "message_field": "msg", "data_field": "data", "success_value": 0,
        "error_codes": [40001, 40401], "permission_error_codes": [40301],
    },
    "interfaces": [],
    "auth_flow": {},
}


def _intf(**override) -> dict:
    base = {
        "id": "POST /api/x@XController:1", "controller": "XController",
        "method": "POST", "path": "/x", "full_path": "/api/x",
        "auth_required": False,
        "request": {
            "body_type": "", "body_is_dto": False, "fields": [], "body_fields": [],
            "path_params": [], "query_params": [], "file_params": [],
        },
        "response": {"primary_type": "Result<Map<String, Object>>"},
        "db": {},
    }
    base.update(override)
    return base


def _step(intf: dict) -> dict:
    return modeler._build_step(intf, "auto_token", _REGISTRY, 0)


# ── 参数默认值：query/path 不得产出 {} / [] / 空串 ────────────────────

@pytest.mark.parametrize("ptype,expected", [
    ("integer", 1), ("int", 1), ("long", 1), ("number", 1),
    ("boolean", False), ("string", "test"), ("object", "test"), ("array", ["test"]),
])
def test_scalar_param_value_non_empty(ptype, expected):
    assert modeler._scalar_param_value(ptype) == expected


@pytest.mark.parametrize("ptype", ["object", "map", "array", "list", "string", ""])
def test_scalar_param_value_never_container_or_blank(ptype):
    v = modeler._scalar_param_value(ptype)
    assert v not in ({}, [], "", None)


def test_query_params_use_scalar_values():
    intf = _intf(request={
        "body_type": "", "body_is_dto": False, "fields": [], "body_fields": [],
        "path_params": [], "file_params": [],
        "query_params": [
            {"name": "value", "type": "integer", "required": True, "source": "query"},
            {"name": "label", "type": "string", "required": True, "source": "query"},
            {"name": "tags", "type": "array", "required": True, "source": "query"},
            {"name": "page", "type": "object", "required": True, "source": "query"},
            {"name": "status", "type": "string", "required": False, "source": "query"},
        ],
    })
    q = _step(intf)["request"]["query"]
    assert q["value"] == 1 and q["label"] == "test"
    assert q["tags"] == ["test"] and q["page"] == "test"
    # 可选参数交给服务端默认值，不塞占位值（避免 status=test 触发 40001）
    assert "status" not in q


# ── consumes：Content-Type 与 body 形态 ──────────────────────────────

def test_consumes_xml_sets_xml_content_type_and_body():
    intf = _intf(method="POST", full_path="/api/public/format/body/xml",
                 request={
                     "body_type": "String", "body_is_dto": False, "fields": [],
                     "body_fields": [], "path_params": [], "query_params": [],
                     "file_params": [], "consumes": ["text/xml", "application/xml"],
                 })
    step = _step(intf)
    assert step["request"]["headers"]["Content-Type"] == "application/xml"
    assert isinstance(step["request"]["body"], str)
    assert step["request"]["body"].startswith("<request>")


def test_consumes_text_sets_plain_body():
    intf = _intf(method="POST", full_path="/api/public/format/body/text",
                 request={
                     "body_type": "String", "body_is_dto": False, "fields": [],
                     "body_fields": [], "path_params": [], "query_params": [],
                     "file_params": [], "consumes": ["text/plain"],
                 })
    step = _step(intf)
    assert step["request"]["headers"]["Content-Type"] == "text/plain"
    assert isinstance(step["request"]["body"], str)


def test_consumes_form_moves_query_to_form_body():
    intf = _intf(method="POST", full_path="/api/public/format/body/form",
                 request={
                     "body_type": "", "body_is_dto": False, "fields": [],
                     "body_fields": [], "path_params": [], "file_params": [],
                     "query_params": [
                         {"name": "username", "type": "string", "required": True, "source": "query"},
                         {"name": "age", "type": "integer", "required": False, "source": "query"},
                     ],
                     "consumes": ["application/x-www-form-urlencoded"],
                 })
    step = _step(intf)
    assert step["request"]["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    assert step["request"]["body"] == {"username": "test"}


def test_consumes_multipart_sets_header_and_keeps_file_body():
    intf = _intf(method="POST", full_path="/api/public/format/body/multipart",
                 request={
                     "body_type": "", "body_is_dto": False, "fields": [],
                     "body_fields": [], "path_params": [],
                     "query_params": [{"name": "nickname", "type": "string",
                                       "required": True, "source": "query"}],
                     "file_params": [{"name": "avatar", "type": "file",
                                      "required": True, "source": "file"}],
                     "consumes": ["multipart/form-data"],
                 })
    step = _step(intf)
    assert step["request"]["headers"]["Content-Type"] == "multipart/form-data"
    assert step["request"]["body"].get("avatar") == "test.txt"


def test_rpc_jsonrpc_builds_protocol_body():
    intf = _intf(method="POST", full_path="/api/public/rpc/jsonrpc")
    step = _step(intf)
    body = step["request"]["body"]
    assert isinstance(body, dict) and body.get("jsonrpc") == "2.0"
    assert body.get("method") == "echo" and "params" in body


def test_rpc_xmlrpc_builds_xml_call():
    intf = _intf(method="POST", full_path="/api/public/rpc/xmlrpc",
                 request={"body_type": "String", "body_is_dto": False,
                          "fields": [], "body_fields": [], "path_params": [],
                          "query_params": [], "file_params": []})
    step = _step(intf)
    assert step["request"]["headers"]["Content-Type"] == "application/xml"
    assert "<methodCall>" in step["request"]["body"]


# ── 非包装响应不得生成 $.code 断言 ────────────────────────────────────

def test_wrapped_response_gets_code_assertion():
    step = _step(_intf())
    jsonpath = (step.get("assertions") or {}).get("jsonpath") or []
    assert any(a.get("path") == "$.code" for a in jsonpath)


@pytest.mark.parametrize("primary", [
    "String", "Map<String, Object>", "org.springframework.http.ResponseEntity<String>",
])
def test_non_wrapped_response_skips_code_assertion(primary):
    intf = _intf(method="GET", response={"primary_type": primary})
    step = _step(intf)
    jsonpath = (step.get("assertions") or {}).get("jsonpath") or []
    assert not any(a.get("path") == "$.code" for a in jsonpath)


# ── detector consumes 解析 ───────────────────────────────────────────

def test_detector_extracts_consumes_from_annotation_text():
    text = '@PostMapping(value = "/body/xml", consumes = {MediaType.APPLICATION_XML_VALUE, "text/xml"})'
    got = detector._extract_consumes_regex(text)
    assert set(got) == {"application/xml", "text/xml"}


def test_detector_extracts_single_consumes_constant():
    text = '@PostMapping(value = "/x", consumes = MediaType.APPLICATION_FORM_URLENCODED_VALUE)'
    assert detector._extract_consumes_regex(text) == ["application/x-www-form-urlencoded"]


# ── runner 按 Content-Type 分派发送方式 ──────────────────────────────

class _FakeResp:
    status_code = 200
    headers = {}
    text = "{}"


def _capture_request(monkeypatch, **kwargs) -> dict:
    captured = {}

    def fake_request(method, url, **kw):
        captured.update(kw)
        captured["method"] = method
        return _FakeResp()

    monkeypatch.setattr(step_executor.requests, "request", fake_request)
    step_executor._do_http_request(method="POST", url="http://x/api", timeout=5, **kwargs)
    return captured


def test_do_http_request_form_uses_data_not_json(monkeypatch):
    cap = _capture_request(
        monkeypatch, headers={"Content-Type": "application/x-www-form-urlencoded"},
        query={}, body={"username": "test", "age": 1})
    assert "json" not in cap
    assert cap["data"] == {"username": "test", "age": 1}


def test_do_http_request_multipart_uses_files_without_content_type(monkeypatch):
    cap = _capture_request(
        monkeypatch, headers={"Content-Type": "multipart/form-data"},
        query={"nickname": "test"}, body={"avatar": "test.txt", "nickname": "test"})
    assert "files" in cap and "avatar" in cap["files"]
    assert all(k.lower() != "content-type" for k in cap["headers"])
    assert cap["files"]["avatar"][0] == "test.txt"


def test_do_http_request_xml_uses_raw_string(monkeypatch):
    cap = _capture_request(
        monkeypatch, headers={"Content-Type": "application/xml"},
        query={}, body="<request><name>x</name></request>")
    assert cap["data"].startswith("<request>") and "json" not in cap


def test_do_http_request_json_still_uses_json(monkeypatch):
    cap = _capture_request(
        monkeypatch, headers={"Content-Type": "application/json"},
        query={}, body={"a": 1})
    assert cap["json"] == {"a": 1}


# ── 分类器：HTTP 200 客户端错误不判 real_bug ──────────────────────────

def _classify(code: int, msg: str) -> dict:
    body = json.dumps({"code": code, "msg": msg, "data": None}, ensure_ascii=False)
    sr = {
        "http_response": {"status_code": 200, "body_truncated": body},
        "assertions": [
            {"type": "status_code", "passed": True, "actual": 200, "expected": 200},
            {"type": "jsonpath", "path": "$.code", "operator": "eq",
             "expected": 0, "actual": code, "passed": False},
        ],
    }
    step = {"tags": [], "evidence_kind": "fact", "assertions": {"status_code": 200}}
    return step_executor._classify_failure(sr, step, [])


@pytest.mark.parametrize("code,msg,category", [
    (40001, "username: 用户名长度必须在4-20之间", "param_invalid"),
    (40001, "validTo 格式应为 ISO: yyyy-MM-ddTHH:mm:ss", "param_invalid"),
    (40002, "请求体类型/JSON 解析错误", "param_invalid"),
    (40301, "需要 ADMIN 角色", "auth_missing"),
    (40004, "用户名或密码错误", "auth_missing"),
    (40101, "未认证或 token 无效", "auth_missing"),
    (40001, "订单状态不合法", "param_invalid"),
    (40001, "缺少 sessionId", "param_invalid"),
    (40001, "游标格式非法，应为 IDX-<n>", "param_invalid"),
    (40001, "callbackUrl 必须是 http(s) 地址", "param_invalid"),
    (40001, "未知缺陷开关: test", "param_invalid"),
])
def test_http200_client_errors_not_real_bug(code, msg, category):
    assert _classify(code, msg)["category"] == category


def test_http200_business_error_still_real_bug():
    # 库存不足/余额不足等真实业务失败不属于请求侧输入校验，必须保持 real_bug
    got = _classify(40003, "库存不足")
    assert got["category"] == "real_bug"


# ── Map body 占位值：合法模板 + 不被语义默认值覆盖 ──────────────────────

def _map_intf(body_fields: list[dict], consumes: list[str] | None = None) -> dict:
    return {
        "id": "POST /api/x@XController:1", "controller": "XController",
        "method": "POST", "path": "/x", "full_path": "/api/x",
        "auth_required": False,
        "request": {
            "body_type": "Map", "body_is_dto": False, "fields": [],
            "body_fields": body_fields, "path_params": [], "query_params": [],
            "file_params": [], "consumes": consumes or [],
        },
        "responses": {"200": {"schema": {}}},
    }


def test_map_body_placeholder_templates():
    assert modeler._map_body_placeholder("channel") == "ALIPAY"
    assert modeler._map_body_placeholder("currency") == "CNY"
    assert modeler._map_body_placeholder("occurredAt") == "2026-12-21T10:00:00+08:00"
    payment = modeler._map_body_placeholder("payment")
    assert isinstance(payment, dict) and payment.get("method") == "WALLET"
    items = modeler._map_body_placeholder("items")
    assert isinstance(items, list) and items and items[0].get("quantity") == 1
    assert items[0].get("name") and items[0].get("sku") and items[0].get("unitPrice") == 1
    customer = modeler._map_body_placeholder("customer")
    assert isinstance(customer.get("address"), dict)
    assert len(customer["address"]["zip"]) == 6
    assert modeler._map_body_placeholder("version") == 1
    assert modeler._map_body_placeholder("callbackUrl").startswith("https://")
    # 模板必须是深拷贝，调用方修改不能污染全局模板
    customer["address"]["city"] = "mutated"
    assert modeler._map_body_placeholder("customer")["address"]["city"] == "深圳市"


def test_build_default_body_map_body_keys_keep_templates():
    fields = [
        {"name": "channel", "type": "string", "source": "map_body_key"},
        {"name": "amount", "type": "string", "source": "map_body_key"},
        {"name": "items", "type": "string", "source": "map_body_key"},
    ]
    body = modeler._build_default_body(_map_intf(fields), {})
    assert body["channel"] == "ALIPAY"
    assert body["amount"] == 1
    assert isinstance(body["items"], list) and body["items"][0]["name"]
    # 非 map_body_key 的普通 string 字段仍走 test${rand4} 语义默认
    body2 = modeler._build_default_body(
        _map_intf([{"name": "title", "type": "string"}]), {})
    assert body2["title"] == "测试标题${rand4}"


def test_neg_map_key_placeholder_and_target_request_headers():
    sys.path.insert(0, str(ROOT / "skills" / "api-negative-scenario-modeler" / "scripts"))
    import neg_modeler  # noqa: E402
    assert neg_modeler._map_key_placeholder("version") == 1
    assert neg_modeler._map_key_placeholder("channel") == "ALIPAY"
    # 无 body 但 consumes=application/json 的 POST：必须补 Content-Type 以免 Spring 415
    req = neg_modeler._build_target_request({
        "method": "POST", "path": "/x", "full_path": "/api/x",
        "request": {"body_fields": [], "query_params": [{"name": "key", "type": "string", "required": True}],
                    "path_params": [], "consumes": ["application/json"]},
    })
    assert req.get("headers", {}).get("Content-Type") == "application/json"
    assert req.get("query", {}).get("key")
    # multipart 上传声明 multipart/form-data
    req2 = neg_modeler._build_target_request({
        "method": "POST", "path": "/upload", "full_path": "/api/upload",
        "request": {"body_fields": [], "query_params": [], "path_params": [],
                    "file_params": ["file", "avatar"], "consumes": ["multipart/form-data"]},
    })
    assert req2["headers"]["Content-Type"] == "multipart/form-data"
    assert req2["body"] == {"file": "test.txt", "avatar": "test.txt"}


def test_injected_exception_rule_uses_valid_evidence_kind():
    sys.path.insert(0, str(ROOT / "skills" / "api-negative-scenario-modeler" / "scripts"))
    import neg_modeler  # noqa: E402
    rules = neg_modeler._inject_exception_neg_rules({
        "method": "POST", "path": "/x", "full_path": "/api/x",
        "request": {
            "body_fields": [{"name": "name", "type": "string", "required": True}],
            "query_params": [], "path_params": [],
        },
        "exception_mappings": [{
            "exception_fqcn": "org.springframework.web.bind.MethodArgumentNotValidException",
            "status_code": 400,
            "advice_method": "handleValidation",
        }],
    })
    assert rules, "expected at least one injected N7 exception rule"
    assert all(r["evidence_kind"] in ("fact", "inference", "plan", "execution") for r in rules)
