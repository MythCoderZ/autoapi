package com.example.midtest.app.controller;

import com.example.midtest.app.config.VerificationFlags;
import com.example.midtest.app.contract.V1OrderResponse;
import com.example.midtest.app.contract.V2OrderResponse;
import com.example.midtest.common.Result;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

import java.math.BigDecimal;
import java.util.LinkedHashMap;
import java.util.Map;

/**
 * 契约演进靶场接口（免鉴权）：验证方案对多版本共存、字段增删改、breaking change 的判定能力。
 *
 * 对照审查报告 P0：「三点范围解析错误导致 breaking change 静默归零」「schema 字段对不上」。
 * 这里提供稳定的 v1/v2 契约，并用一个开关模拟「服务端意外破坏兼容」——
 * 验证方案能否通过 schema 断言检出字段缺失/类型变化。
 */
@RestController
@RequestMapping("/api/public/contract")
public class ContractController {

    private final VerificationFlags flags;

    public ContractController(VerificationFlags flags) {
        this.flags = flags;
    }

    /** v1 契约：稳定基线 */
    @GetMapping("/v1/order")
    public Result<V1OrderResponse> orderV1() {
        return Result.ok(new V1OrderResponse(1001L, new BigDecimal("299.00"), "PAID", "2026-12-21T10:00:00"));
    }

    /**
     * v2 契约：正常态返回 v2 结构（payAmount/statusCode/currency）。
     * 开关 contractBreakingChange=true 时，故意返回 v1 字段名（amount/status 字符串），
     * 模拟服务端破坏兼容——方案应能检出 payAmount 缺失、statusCode 类型错误。
     */
    @GetMapping("/v2/order")
    public Result<Map<String, Object>> orderV2() {
        Map<String, Object> out = new LinkedHashMap<>();
        if (flags.isContractBreakingChange()) {
            // 破坏兼容：返回 v1 结构
            out.put("branch", "BREAKING_CHANGE_V1_SHAPE");
            out.put("id", 1001);
            out.put("amount", new BigDecimal("299.00"));
            out.put("status", "PAID");
            return Result.ok(out);
        }
        V2OrderResponse v2 = new V2OrderResponse(1001L, new BigDecimal("299.00"), 2, "CNY", "2026-12-21T10:00:00");
        out.put("branch", "V2_CONTRACT_OK");
        out.put("id", v2.getId());
        out.put("payAmount", v2.getPayAmount());
        out.put("statusCode", v2.getStatusCode());
        out.put("currency", v2.getCurrency());
        out.put("createdAt", v2.getCreatedAt());
        return Result.ok(out);
    }

    /** 契约目录：列出 v1/v2 字段差异，便于验证脚本核对 */
    @GetMapping("/catalog")
    public Result<Map<String, Object>> catalog() {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("v1", "GET /v1/order — {id, amount, status:String, createdAt}");
        out.put("v2", "GET /v2/order — {id, payAmount, statusCode:int, currency, createdAt}");
        out.put("breaking", "v2 相对 v1：amount→payAmount(删+增), status:String→int(类型变), +currency(兼容增)");
        return Result.ok(out);
    }
}
