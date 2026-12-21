package com.example.midtest.app.controller;

import com.example.midtest.app.config.VerificationFlags;
import com.example.midtest.common.Result;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;

/**
 * 生产业务链路钩子：跨接口数据依赖（变量提取 / 链路编排）。
 *
 * <p>真实生产系统的接口不是孤立的：下单返回的 orderNo 是支付接口的入参，
 * 支付返回的流水号是发货接口的入参。接口自动化方案必须能从上一响应提取字段
 * 注入下一请求（extract / 模板变量），并严格按顺序编排，否则链路覆盖是假的。</p>
 *
 * <p>本控制器是一个自包含的四步工作流：RESERVE → CONFIRM → FULFILL → SETTLE。
 * 每步都校验「前序步骤产出的令牌」，令牌只在响应里出现一次且随机，无法硬编码；
 * 同时在 data 中给出 extract 提示（jsonpath）和 requiredForNext，
 * 使「方案是否真的做了变量传递」变成可断言的事实。</p>
 *
 * <p>缺陷态：workflowLooseBug=true 时放宽前序校验，可直接跳步且不校验令牌，
 * 响应里 dependencyChecked=false —— 方案若不校验该字段就会「假绿」。</p>
 */
@RestController
@RequestMapping("/api/public/workflow")
public class WorkflowController {

    private static final String[] STEPS = {"RESERVE", "CONFIRM", "FULFILL", "SETTLE"};
    private static final String[] ENDPOINTS = {
            "/api/public/workflow/reserve",
            "/api/public/workflow/confirm",
            "/api/public/workflow/fulfill",
            "/api/public/workflow/settle"
    };
    /** 每一步必须携带、且值必须等于前序响应的字段。 */
    private static final String[][] REQUIRED = {
            {},
            {"stepToken", "reservationId"},
            {"stepToken", "orderNo"},
            {"stepToken", "shipmentNo"}
    };

    private final VerificationFlags flags;
    private final Map<String, Session> sessions = new ConcurrentHashMap<>();

    public WorkflowController(VerificationFlags flags) {
        this.flags = flags;
    }

    private static final class Session {
        String id;
        int step;
        String stepToken;
        String reservationId;
        String orderNo;
        String shipmentNo;
        final List<String> history = new ArrayList<>();
    }

    private static String shortId(String prefix) {
        return prefix + UUID.randomUUID().toString().replace("-", "").substring(0, 12).toUpperCase();
    }

    /** 创建会话：链路起点，返回下一步入口。 */
    @PostMapping("/session")
    public Result<Map<String, Object>> createSession() {
        Session s = new Session();
        s.id = shortId("WF-");
        s.step = 0;
        sessions.put(s.id, s);
        Map<String, Object> d = new LinkedHashMap<>();
        d.put("sessionId", s.id);
        d.put("firstStep", STEPS[0]);
        d.put("firstEndpoint", ENDPOINTS[0]);
        d.put("totalSteps", STEPS.length);
        d.put("hint", "后续每步必须携带上一步响应的 data.stepToken 与业务单号");
        return Result.ok(d);
    }

    @PostMapping("/reserve")
    public Result<Map<String, Object>> reserve(@RequestBody(required = false) Map<String, Object> body) {
        return advance(0, body);
    }

    @PostMapping("/confirm")
    public Result<Map<String, Object>> confirm(@RequestBody(required = false) Map<String, Object> body) {
        return advance(1, body);
    }

    @PostMapping("/fulfill")
    public Result<Map<String, Object>> fulfill(@RequestBody(required = false) Map<String, Object> body) {
        return advance(2, body);
    }

    @PostMapping("/settle")
    public Result<Map<String, Object>> settle(@RequestBody(required = false) Map<String, Object> body) {
        return advance(3, body);
    }

    /** 查询会话状态：写后读断言用（history 记录已完成的步骤）。 */
    @GetMapping("/session/{id}")
    public Result<Map<String, Object>> session(@PathVariable String id) {
        Session s = sessions.get(id);
        if (s == null) {
            return Result.fail(40401, "会话不存在: " + id);
        }
        Map<String, Object> d = new LinkedHashMap<>();
        d.put("sessionId", s.id);
        d.put("currentStep", s.step < STEPS.length ? STEPS[s.step] : "COMPLETED");
        d.put("history", new ArrayList<>(s.history));
        d.put("completed", s.step >= STEPS.length);
        return Result.ok(d);
    }

    @GetMapping("/catalog")
    public Result<Map<String, Object>> catalog() {
        Map<String, Object> d = new LinkedHashMap<>();
        d.put("name", "跨接口数据依赖链");
        d.put("steps", Arrays.asList(STEPS));
        d.put("endpoints", Arrays.asList(ENDPOINTS));
        List<Map<String, Object>> detail = new ArrayList<>();
        for (int i = 0; i < STEPS.length; i++) {
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("step", STEPS[i]);
            m.put("endpoint", ENDPOINTS[i]);
            m.put("requiredFromPrevious", Arrays.asList(REQUIRED[i]));
            detail.add(m);
        }
        d.put("stepDetail", detail);
        d.put("verificationPoint", "必须提取 $.data.stepToken 并注入下一步；workflowLooseBug 时 dependencyChecked=false");
        return Result.ok(d);
    }

    private Result<Map<String, Object>> advance(int step, Map<String, Object> body) {
        Map<String, Object> b = body == null ? new LinkedHashMap<>() : body;
        Object idObj = b.get("sessionId");
        if (idObj == null) {
            return Result.fail(40001, "缺少 sessionId");
        }
        Session s = sessions.get(idObj.toString());
        if (s == null) {
            return Result.fail(40401, "会话不存在: " + idObj);
        }

        boolean loose = flags.isWorkflowLooseBug();
        if (!loose) {
            if (s.step != step) {
                return Result.fail(40015, "步骤顺序错误：期望 " + (s.step < STEPS.length ? STEPS[s.step] : "已完成")
                        + "，实际调用 " + STEPS[step]);
            }
            for (String field : REQUIRED[step]) {
                Object actual = b.get(field);
                String expected = expectedValue(s, field);
                if (actual == null || expected == null || !expected.equals(actual.toString())) {
                    return Result.fail(40015, "前序依赖未满足：" + field + " 必须来自上一步响应（实际=" + actual + "）");
                }
            }
        }

        Map<String, Object> produced = new LinkedHashMap<>();
        switch (step) {
            case 0:
                s.reservationId = shortId("RSV-");
                produced.put("reservationId", s.reservationId);
                break;
            case 1:
                s.orderNo = shortId("ORD-");
                produced.put("orderNo", s.orderNo);
                produced.put("amount", "299.00");
                break;
            case 2:
                s.shipmentNo = shortId("SHP-");
                produced.put("shipmentNo", s.shipmentNo);
                break;
            default:
                produced.put("settlementNo", shortId("STL-"));
                produced.put("settledAmount", "299.00");
                break;
        }

        String nextToken = step < STEPS.length - 1 ? shortId("TK-") : null;
        s.stepToken = nextToken;
        s.history.add(STEPS[step]);
        s.step = step + 1;

        Map<String, Object> d = new LinkedHashMap<>();
        d.put("sessionId", s.id);
        d.put("step", STEPS[step]);
        d.put("stepIndex", step + 1);
        d.put("totalSteps", STEPS.length);
        d.put("dependencyChecked", !loose);
        d.put("produced", produced);
        Map<String, String> extract = new LinkedHashMap<>();
        for (Map.Entry<String, Object> e : produced.entrySet()) {
            extract.put(e.getKey(), "$.data.produced." + e.getKey());
        }
        if (nextToken != null) {
            d.put("stepToken", nextToken);
            extract.put("stepToken", "$.data.stepToken");
        }
        d.put("extract", extract);
        if (step < STEPS.length - 1) {
            d.put("nextStep", STEPS[step + 1]);
            d.put("nextEndpoint", ENDPOINTS[step + 1]);
            d.put("requiredForNext", Arrays.asList(REQUIRED[step + 1]));
        } else {
            d.put("chainComplete", true);
            d.put("chain", new ArrayList<>(s.history));
        }
        return Result.ok(d);
    }

    private String expectedValue(Session s, String field) {
        switch (field) {
            case "stepToken": return s.stepToken;
            case "reservationId": return s.reservationId;
            case "orderNo": return s.orderNo;
            case "shipmentNo": return s.shipmentNo;
            default: return null;
        }
    }
}
