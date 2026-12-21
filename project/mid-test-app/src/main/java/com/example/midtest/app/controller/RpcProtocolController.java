package com.example.midtest.app.controller;

import com.example.midtest.common.Result;
import org.springframework.http.MediaType;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

import java.util.LinkedHashMap;
import java.util.Map;

/**
 * RPC 协议靶场接口（免鉴权）：JSON-RPC 2.0 / XML-RPC 风格报文。
 *
 * 目的：验证方案对「RPC 风格报文」的解析能力——方案响应解析仅 response.json()，
 * 且断言基于 jsonpath；JSON-RPC 的嵌套 params/result 结构可检验提取深度，
 * XML-RPC 则暴露 XML 报文无法解析的边界。零新增依赖，手写解析。
 */
@RestController
@RequestMapping("/api/public/rpc")
public class RpcProtocolController {

    /** JSON-RPC 2.0 标准入口 */
    @PostMapping(value = "/jsonrpc", consumes = MediaType.APPLICATION_JSON_VALUE)
    public Map<String, Object> jsonRpc(@RequestBody Map<String, Object> req) {
        Map<String, Object> resp = new LinkedHashMap<>();
        resp.put("jsonrpc", "2.0");
        Object id = req.get("id");
        String method = String.valueOf(req.getOrDefault("method", ""));
        Object params = req.getOrDefault("params", new Object[0]);

        Object result;
        String error = null;
        switch (method) {
            case "echo":
                result = params;
                break;
            case "add":
                result = sum(params);
                break;
            case "greet":
                result = "Hello, " + (params instanceof java.util.List && !((java.util.List<?>) params).isEmpty()
                        ? ((java.util.List<?>) params).get(0) : "World");
                break;
            case "fail":
                error = "DEMO_RPC_ERROR";
                result = null;
                break;
            default:
                error = "METHOD_NOT_FOUND";
                result = null;
        }

        if (error != null) {
            Map<String, Object> err = new LinkedHashMap<>();
            err.put("code", -32601);
            err.put("message", error);
            resp.put("error", err);
        } else {
            resp.put("result", result);
        }
        resp.put("id", id);
        return resp;
    }

    /** XML-RPC 风格：请求为 XML 文本，响应为 XML 文本 */
    @PostMapping(value = "/xmlrpc", consumes = {MediaType.APPLICATION_XML_VALUE, "text/xml"})
    public org.springframework.http.ResponseEntity<String> xmlRpc(@RequestBody String xml) {
        String method = xmlTag(xml, "methodName");
        String param = xmlTag(xml, "string");
        String value;
        if ("echo".equals(method)) {
            value = param == null ? "" : param;
        } else if ("upper".equals(method)) {
            value = param == null ? "" : param.toUpperCase();
        } else {
            value = "UNKNOWN_METHOD:" + method;
        }
        String body = "<?xml version=\"1.0\"?><methodResponse><params><param><value><string>"
                + xmlEscape(value) + "</string></value></param></params></methodResponse>";
        return org.springframework.http.ResponseEntity.ok()
                .contentType(MediaType.APPLICATION_XML)
                .body(body);
    }

    /** 协议目录：列出所有协议端点，便于验证脚本发现 */
    @GetMapping("/catalog")
    public Result<Map<String, Object>> catalog() {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("http", "POST/GET/PUT/PATCH/DELETE /api/public/format/** (JSON/form/text/xml/multipart)");
        out.put("tcp", "TCP 行协议 127.0.0.1:${app.protocol.tcp-port:19090} (PING/ECHO/UPPER/JSON/QUIT)");
        out.put("udp", "UDP 127.0.0.1:${app.protocol.udp-port:19091} (ECHO:uppercase)");
        out.put("jsonrpc", "POST /api/public/rpc/jsonrpc (JSON-RPC 2.0)");
        out.put("xmlrpc", "POST /api/public/rpc/xmlrpc (XML-RPC 风格)");
        return Result.ok(out);
    }

    private static Object sum(Object params) {
        if (!(params instanceof java.util.List)) {
            return 0;
        }
        int total = 0;
        for (Object o : (java.util.List<?>) params) {
            if (o instanceof Number) {
                total += ((Number) o).intValue();
            } else {
                try {
                    total += Integer.parseInt(String.valueOf(o));
                } catch (NumberFormatException ignored) {
                }
            }
        }
        return total;
    }

    private static String xmlTag(String xml, String tag) {
        if (xml == null) {
            return null;
        }
        java.util.regex.Matcher m = java.util.regex.Pattern
                .compile("<" + java.util.regex.Pattern.quote(tag) + ">([^<]*)</"
                        + java.util.regex.Pattern.quote(tag) + ">")
                .matcher(xml);
        return m.find() ? m.group(1) : null;
    }

    private static String xmlEscape(String s) {
        if (s == null) {
            return "";
        }
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;");
    }
}
