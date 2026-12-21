package com.example.midtest.app.controller;

import com.example.midtest.app.complexity.AbstractPayment;
import com.example.midtest.app.complexity.AuditLog;
import com.example.midtest.common.Result;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.math.BigDecimal;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * 代码复杂度靶场接口（免鉴权）：压测方案对继承/多态/AOP/泛型重载的静态解析上限。
 *
 * 覆盖：
 *  - 多态路由：同一接口按 channel 分派到不同 PaymentStrategy 实现（继承链 + default 方法）
 *  - AOP 隐式行为：@AuditLog 方法被切面注入 _aspectInjected 字段
 *  - 泛型响应：Wrapper&lt;T&gt; 嵌套结构，验证 jsonpath 深挖与 schema 生成
 *  - 重载方法：同名 process 方法的不同参数类型（验证 detector 是否混淆）
 */
@RestController
@RequestMapping("/api/public/complexity")
public class ComplexityController {

    private final List<AbstractPayment> payments;

    public ComplexityController(List<AbstractPayment> payments) {
        this.payments = payments;
    }

    /** 多态路由：根据 channel 找到对应策略实例，走模板方法（含切面注入）。 */
    @PostMapping(value = "/pay", consumes = "application/json")
    @AuditLog("polymorphic-pay")
    public Result<Map<String, Object>> pay(@RequestBody Map<String, Object> req) {
        String channel = String.valueOf(req.getOrDefault("channel", "ALIPAY"));
        BigDecimal amount = req.get("amount") == null ? BigDecimal.ZERO
                : BigDecimal.valueOf(((Number) req.get("amount")).doubleValue());

        AbstractPayment strategy = payments.stream()
                .filter(p -> p.channel().equalsIgnoreCase(channel))
                .findFirst()
                .orElseThrow(() -> new IllegalArgumentException("未知渠道: " + channel));

        Map<String, Object> out = new LinkedHashMap<>();
        out.put("branch", "PAY_" + strategy.channel());
        out.put("channel", strategy.channel());
        out.put("baseAmount", strategy.calculate(amount));
        out.put("finalAmount", strategy.pay(amount));
        out.put("riskHint", strategy.riskHint(amount));
        return Result.ok(out);
    }

    /** 泛型嵌套响应：Wrapper&lt;T&gt; 结构，验证 jsonpath 深挖。 */
    @GetMapping("/generic")
    public Result<Wrapper<Map<String, Object>>> generic(@RequestParam(defaultValue = "demo") String key) {
        Map<String, Object> data = new LinkedHashMap<>();
        data.put("key", key);
        data.put("value", 42);
        Wrapper<Map<String, Object>> wrapper = new Wrapper<>(data, "GENERIC_OK", 1);
        return Result.ok(wrapper);
    }

    /** 重载方法展示：process(int) / process(String) / process(List) —— 映射到不同 HTTP 路径避免歧义 */
    @GetMapping("/overload/int")
    public Result<Map<String, Object>> overloadInt(@RequestParam int value) {
        return process(value);
    }

    @GetMapping("/overload/string")
    public Result<Map<String, Object>> overloadString(@RequestParam String value) {
        return process(value);
    }

    @GetMapping("/overload/list")
    public Result<Map<String, Object>> overloadList(@RequestParam List<String> value) {
        return process(value);
    }

    // 三个重载方法：验证 detector 是否混淆同名方法
    private Result<Map<String, Object>> process(int value) {
        return resultOf("PROCESS_INT", value);
    }

    private Result<Map<String, Object>> process(String value) {
        return resultOf("PROCESS_STRING", value);
    }

    private Result<Map<String, Object>> process(List<String> value) {
        return resultOf("PROCESS_LIST", value == null ? 0 : value.size());
    }

    private Result<Map<String, Object>> resultOf(String branch, Object value) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("branch", branch);
        out.put("value", value);
        return Result.ok(out);
    }

    /** 泛型包装类 */
    public static class Wrapper<T> {
        private final T data;
        private final String status;
        private final int version;

        public Wrapper(T data, String status, int version) {
            this.data = data;
            this.status = status;
            this.version = version;
        }

        public T getData() {
            return data;
        }

        public String getStatus() {
            return status;
        }

        public int getVersion() {
            return version;
        }
    }
}
