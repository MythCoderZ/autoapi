package com.example.midtest.app.controller;

import com.example.midtest.common.Result;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.DeleteMapping;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.MatrixVariable;
import org.springframework.web.bind.annotation.PatchMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.PutMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestMethod;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RequestPart;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.bind.annotation.CookieValue;
import org.springframework.web.multipart.MultipartFile;

import javax.servlet.http.HttpServletRequest;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * 请求格式 / HTTP 方法 / 特殊请求方式 验证靶场接口（免鉴权，便于脚本直连）。
 *
 * 目的：为接口自动化方案提供「格式与方法矩阵」验证点，暴露以下能力边界：
 *  - Content-Type：json / form-urlencoded / text / xml / 数组 / multipart（字段名非 file）
 *  - HTTP 方法：GET/POST/PUT/PATCH/DELETE + 任意方法回显
 *  - 特殊请求方式：GET 带 body、DELETE 带 body、Cookie、Header、矩阵变量
 *  - 响应格式：text/plain、application/xml、octet-stream（验证响应解析边界）
 *
 * 所有接口仅回显收到的参数/报文，不写库、不改业务状态，故不影响现有基线。
 */
@RestController
@RequestMapping("/api/public/format")
public class FormatController {

    // ==================== A. Content-Type / 请求体格式 ====================

    /** A1. application/json —— 方案原生支持的基线对照 */
    @PostMapping(value = "/body/json", consumes = MediaType.APPLICATION_JSON_VALUE)
    public Result<Map<String, Object>> bodyJson(@RequestBody Map<String, Object> body) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("received", "json");
        out.put("body", body);
        return Result.ok(out);
    }

    /** A2. application/x-www-form-urlencoded —— 方案会把 dict body 误发为 json */
    @PostMapping(value = "/body/form", consumes = MediaType.APPLICATION_FORM_URLENCODED_VALUE)
    public Result<Map<String, Object>> bodyForm(
            @RequestParam String username,
            @RequestParam(required = false) String nickname,
            @RequestParam(required = false, defaultValue = "0") int age) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("received", "form");
        out.put("username", username);
        out.put("nickname", nickname);
        out.put("age", age);
        return Result.ok(out);
    }

    /** A3. text/plain —— 方案无原生字符串 body 语义（需手写 header） */
    @PostMapping(value = "/body/text", consumes = MediaType.TEXT_PLAIN_VALUE)
    public Result<Map<String, Object>> bodyText(@RequestBody String body) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("received", "text");
        out.put("length", body == null ? 0 : body.length());
        out.put("body", body);
        return Result.ok(out);
    }

    /** A4. application/xml —— 方案无 XML 解析；此处手动提取，验证请求/响应双边界 */
    @PostMapping(value = "/body/xml", consumes = {MediaType.APPLICATION_XML_VALUE, "text/xml"})
    public Result<Map<String, Object>> bodyXml(@RequestBody String xml) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("received", "xml");
        out.put("name", xmlTag(xml, "name"));
        out.put("age", xmlTag(xml, "age"));
        out.put("raw", xml);
        return Result.ok(out);
    }

    /** A5. JSON 数组 body —— 方案走 json 通道，可对照验证 */
    @PostMapping(value = "/body/array", consumes = MediaType.APPLICATION_JSON_VALUE)
    public Result<Map<String, Object>> bodyArray(@RequestBody List<Map<String, Object>> items) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("received", "array");
        out.put("size", items == null ? 0 : items.size());
        out.put("first", items == null || items.isEmpty() ? null : items.get(0));
        return Result.ok(out);
    }

    /** A6. multipart —— 字段名故意非 "file"，且多字段多文件，暴露方案 multipart 限制 */
    @PostMapping(value = "/body/multipart", consumes = MediaType.MULTIPART_FORM_DATA_VALUE)
    public Result<Map<String, Object>> bodyMultipart(
            @RequestParam("nickname") String nickname,
            @RequestPart(value = "avatar", required = false) MultipartFile avatar,
            @RequestPart(value = "docs", required = false) List<MultipartFile> docs) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("received", "multipart");
        out.put("nickname", nickname);
        out.put("avatar", avatar == null ? null : avatar.getOriginalFilename());
        List<String> docNames = new ArrayList<>();
        if (docs != null) {
            for (MultipartFile f : docs) {
                docNames.add(f.getOriginalFilename());
            }
        }
        out.put("docs", docNames);
        return Result.ok(out);
    }

    // ==================== B. HTTP 方法矩阵 ====================

    @GetMapping("/method/get")
    public Result<Map<String, Object>> methodGet(@RequestParam(required = false) String q) {
        return methodEcho("GET", q, null);
    }

    /** B2. 无 body 的 POST */
    @PostMapping("/method/post")
    public Result<Map<String, Object>> methodPost(@RequestParam(required = false) String q) {
        return methodEcho("POST", q, null);
    }

    @PutMapping(value = "/method/put", consumes = MediaType.APPLICATION_JSON_VALUE)
    public Result<Map<String, Object>> methodPut(@RequestBody(required = false) Map<String, Object> body,
                                                 @RequestParam(required = false) String q) {
        return methodEcho("PUT", q, body);
    }

    @PatchMapping(value = "/method/patch", consumes = MediaType.APPLICATION_JSON_VALUE)
    public Result<Map<String, Object>> methodPatch(@RequestBody(required = false) Map<String, Object> body,
                                                   @RequestParam(required = false) String q) {
        return methodEcho("PATCH", q, body);
    }

    @DeleteMapping("/method/delete")
    public Result<Map<String, Object>> methodDelete(@RequestParam(required = false) String id) {
        return methodEcho("DELETE", id, null);
    }

    /** B6. 任意方法回显——验证 method-override / 自定义 method 是否真到达服务端 */
    @RequestMapping(value = "/method/echo",
            method = {RequestMethod.GET, RequestMethod.POST, RequestMethod.PUT,
                    RequestMethod.PATCH, RequestMethod.DELETE, RequestMethod.OPTIONS})
    public Result<Map<String, Object>> methodAny(HttpServletRequest request,
                                                  @RequestBody(required = false) String body) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("actualMethod", request.getMethod());
        out.put("bodyReceived", body != null && !body.isEmpty());
        out.put("body", body);
        String override = request.getHeader("X-HTTP-Method-Override");
        out.put("overrideHeader", override);
        return Result.ok(out);
    }

    // ==================== C. 特殊请求方式 ====================

    /** C1. GET 带 body —— 方案 step_executor 对 GET 不发送 body，服务端应收到空 */
    @GetMapping(value = "/special/get-with-body", consumes = MediaType.APPLICATION_JSON_VALUE)
    public Result<Map<String, Object>> getWithBody(@RequestBody(required = false) Map<String, Object> body) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("method", "GET");
        out.put("bodyReceived", body != null && !body.isEmpty());
        out.put("body", body);
        return Result.ok(out);
    }

    /** C2. DELETE 带 body —— 方案对 DELETE 的 body 同样忽略 */
    @DeleteMapping(value = "/special/delete-with-body", consumes = MediaType.APPLICATION_JSON_VALUE)
    public Result<Map<String, Object>> deleteWithBody(@RequestParam(required = false) String id,
                                                      @RequestBody(required = false) Map<String, Object> body) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("method", "DELETE");
        out.put("id", id);
        out.put("bodyReceived", body != null && !body.isEmpty());
        out.put("body", body);
        return Result.ok(out);
    }

    /** C3. Cookie 参数 —— 方案 detector 把 @CookieValue 列入跳过，无原生通道 */
    @GetMapping("/special/cookie")
    public Result<Map<String, Object>> cookie(@CookieValue(name = "sid", required = false) String sid,
                                              @CookieValue(name = "theme", required = false) String theme) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("sid", sid);
        out.put("theme", theme);
        return Result.ok(out);
    }

    /** C4. Header 参数 —— 支持，但 detector 会跳过 @RequestHeader 探测 */
    @GetMapping("/special/header")
    public Result<Map<String, Object>> header(
            @RequestHeader(name = "X-Trace-Id", required = false) String traceId,
            @RequestHeader(name = "X-Device", required = false) String device) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("traceId", traceId);
        out.put("device", device);
        return Result.ok(out);
    }

    /** C5. 矩阵变量 —— 方案完全未识别 @MatrixVariable */
    @GetMapping("/special/matrix/{id}")
    public Result<Map<String, Object>> matrix(@PathVariable Long id,
                                              @MatrixVariable(required = false) Map<String, String> matrix) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("id", id);
        out.put("matrix", matrix);
        return Result.ok(out);
    }

    // ==================== D. 响应格式 ====================

    /** D1. text/plain 响应 —— 方案响应解析仅 response.json()，无法断言文本 */
    @GetMapping(value = "/response/text", produces = MediaType.TEXT_PLAIN_VALUE)
    public String responseText(@RequestParam(required = false, defaultValue = "hello") String msg) {
        return "PLAIN:" + msg;
    }

    /** D2. application/xml 响应 —— 方案无法解析 XML body 断言 */
    @GetMapping(value = "/response/xml", produces = MediaType.APPLICATION_XML_VALUE)
    public String responseXml(@RequestParam(required = false, defaultValue = "Tom") String name) {
        return "<user><name>" + xmlEscape(name) + "</name><active>true</active></user>";
    }

    /** D3. 二进制响应 —— 方案只存 resp.text，不参与断言 */
    @GetMapping(value = "/response/binary", produces = MediaType.APPLICATION_OCTET_STREAM_VALUE)
    public ResponseEntity<byte[]> responseBinary() {
        return ResponseEntity.ok()
                .contentType(MediaType.APPLICATION_OCTET_STREAM)
                .body("BINARY-PAYLOAD".getBytes(StandardCharsets.UTF_8));
    }

    // ==================== helpers ====================

    private Result<Map<String, Object>> methodEcho(String method, String q, Map<String, Object> body) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("actualMethod", method);
        out.put("q", q);
        out.put("body", body);
        return Result.ok(out);
    }

    private static String xmlTag(String xml, String tag) {
        if (xml == null) {
            return null;
        }
        Matcher m = Pattern.compile("<" + Pattern.quote(tag) + "\\>([^<]*)</" + Pattern.quote(tag) + ">")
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
