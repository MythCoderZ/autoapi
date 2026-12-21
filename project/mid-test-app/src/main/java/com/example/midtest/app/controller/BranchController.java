package com.example.midtest.app.controller;

import com.example.midtest.common.Result;
import org.springframework.http.MediaType;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.math.BigDecimal;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * 业务场景分支靶场接口（免鉴权）：覆盖接口自动化中最难的「条件分支覆盖」。
 *
 * 每个接口根据入参进入不同业务分支，并在响应中返回命中的 branch 标识，
 * 便于验证方案能否：①识别分支条件 ②为每个分支生成独立场景 ③用断言锁定分支结果。
 *
 * 覆盖分支类型：
 *  - 优惠决策分支：满减/折扣/门槛/不可叠加（金额阈值 + 券类型组合）
 *  - 风控审核分支：自动通过/人工复核/拒绝（金额阈值 + 等级 + 频次）
 *  - 库存分支：充足/不足/锁定
 *  - 会员等级折扣分支：普通/银卡/金卡/铂金
 *  - 状态机分支：合法转换链 + 违规转换（负向）
 *  - 幂等分支：首次/重复（幂等键）
 *
 * 纯内存计算，不写库、不改业务状态，不影响现有基线。
 */
@RestController
@RequestMapping("/api/public/branch")
public class BranchController {

    // 幂等键 -> 首次请求结果快照
    private final ConcurrentHashMap<String, Map<String, Object>> idempotencyStore = new ConcurrentHashMap<>();
    // 订单号 -> 当前状态（内存状态机）
    private final ConcurrentHashMap<String, String> stateMachine = new ConcurrentHashMap<>();
    // 用户 -> 风控请求计数（频次分支）
    private final ConcurrentHashMap<String, AtomicInteger> riskHitCount = new ConcurrentHashMap<>();

    // ==================== 1. 优惠决策分支 ====================

    /**
     * 优惠决策：根据券类型 + 订单金额进入不同计算分支。
     * 券类型：FULL_REDUCTION(满减) / PERCENT(折扣) / CASH(现金券)
     * 分支：门槛未达 / 满减 / 折扣 / 现金 / 不可叠加
     */
    @PostMapping(value = "/pricing", consumes = MediaType.APPLICATION_JSON_VALUE)
    public Result<Map<String, Object>> pricing(@RequestBody Map<String, Object> req) {
        BigDecimal amount = decimal(req.get("amount"));
        String couponType = String.valueOf(req.getOrDefault("couponType", "NONE"));
        BigDecimal threshold = decimal(req.get("threshold"));
        BigDecimal value = decimal(req.get("value"));
        boolean stacked = Boolean.TRUE.equals(req.get("stacked"));

        String branch;
        BigDecimal discount = BigDecimal.ZERO;

        if (stacked) {
            branch = "COUPON_STACK_NOT_ALLOWED";
        } else if ("FULL_REDUCTION".equals(couponType) && amount.compareTo(threshold) < 0) {
            branch = "THRESHOLD_NOT_MET";
        } else if ("FULL_REDUCTION".equals(couponType)) {
            branch = "FULL_REDUCTION_APPLIED";
            discount = value;
        } else if ("PERCENT".equals(couponType)) {
            branch = "PERCENT_APPLIED";
            // 折扣券 value 表示折扣率，如 0.8 = 8折
            discount = amount.multiply(BigDecimal.ONE.subtract(value));
        } else if ("CASH".equals(couponType)) {
            branch = "CASH_APPLIED";
            discount = value;
        } else {
            branch = "NO_COUPON";
        }

        BigDecimal finalAmount = amount.subtract(discount).max(BigDecimal.ZERO);
        Map<String, Object> out = base(branch);
        out.put("amount", amount);
        out.put("discount", discount.setScale(2, java.math.RoundingMode.HALF_UP));
        out.put("finalAmount", finalAmount.setScale(2, java.math.RoundingMode.HALF_UP));
        return Result.ok(out);
    }

    // ==================== 2. 风控审核分支 ====================

    /**
     * 风控决策：金额阈值 + 会员等级 + 请求频次 三维度分支。
     * 分支：AUTO_PASS / MANUAL_REVIEW / HIGH_RISK_REJECT / FREQUENCY_LIMIT
     */
    @PostMapping(value = "/risk", consumes = MediaType.APPLICATION_JSON_VALUE)
    public Result<Map<String, Object>> risk(@RequestBody Map<String, Object> req) {
        String userId = String.valueOf(req.getOrDefault("userId", "anonymous"));
        BigDecimal amount = decimal(req.get("amount"));
        String level = String.valueOf(req.getOrDefault("level", "NORMAL"));

        int hits = riskHitCount.computeIfAbsent(userId, k -> new AtomicInteger(0)).incrementAndGet();

        String branch;
        String riskLevel;
        if (hits > 5) {
            branch = "FREQUENCY_LIMIT";
            riskLevel = "HIGH";
        } else if (amount.compareTo(new BigDecimal("10000")) >= 0) {
            branch = "HIGH_RISK_REJECT";
            riskLevel = "HIGH";
        } else if (amount.compareTo(new BigDecimal("5000")) >= 0 || "NORMAL".equals(level)) {
            branch = "MANUAL_REVIEW";
            riskLevel = "MEDIUM";
        } else {
            branch = "AUTO_PASS";
            riskLevel = "LOW";
        }

        Map<String, Object> out = base(branch);
        out.put("userId", userId);
        out.put("amount", amount);
        out.put("level", level);
        out.put("riskLevel", riskLevel);
        out.put("hitCount", hits);
        return Result.ok(out);
    }

    // ==================== 3. 库存分支 ====================

    /**
     * 库存检查：根据可售库存与锁定库存进入不同分支。
     * 分支：STOCK_SUFFICIENT / STOCK_INSUFFICIENT / STOCK_LOCKED
     */
    @GetMapping("/stock/{sku}")
    public Result<Map<String, Object>> stock(@PathVariable String sku,
                                             @RequestParam(defaultValue = "1") int quantity) {
        // 用 sku 名称约定库存：sku 含 "LOCKED" 视为锁定，含 "OUT" 视为0库存，否则固定可售=10
        int available;
        String branch;
        if (sku.contains("LOCKED")) {
            available = 0;
            branch = "STOCK_LOCKED";
        } else if (sku.contains("OUT")) {
            available = 0;
            branch = "STOCK_INSUFFICIENT";
        } else if (quantity > 10) {
            available = 10;
            branch = "STOCK_INSUFFICIENT";
        } else {
            available = 10;
            branch = "STOCK_SUFFICIENT";
        }

        Map<String, Object> out = base(branch);
        out.put("sku", sku);
        out.put("requested", quantity);
        out.put("available", available);
        out.put("canFulfill", "STOCK_SUFFICIENT".equals(branch));
        return Result.ok(out);
    }

    // ==================== 4. 会员等级折扣分支 ====================

    /**
     * 会员折扣：等级枚举分支（switch 型），用于验证枚举分支覆盖。
     * 等级：NORMAL / SILVER / GOLD / PLATINUM
     */
    @GetMapping("/member-discount/{level}")
    public Result<Map<String, Object>> memberDiscount(@PathVariable String level,
                                                      @RequestParam(defaultValue = "100") BigDecimal amount) {
        BigDecimal rate;
        String branch;
        switch (level.toUpperCase()) {
            case "SILVER":
                rate = new BigDecimal("0.95");
                branch = "DISCOUNT_SILVER";
                break;
            case "GOLD":
                rate = new BigDecimal("0.90");
                branch = "DISCOUNT_GOLD";
                break;
            case "PLATINUM":
                rate = new BigDecimal("0.85");
                branch = "DISCOUNT_PLATINUM";
                break;
            case "NORMAL":
            default:
                rate = BigDecimal.ONE;
                branch = "DISCOUNT_NONE";
                break;
        }
        Map<String, Object> out = base(branch);
        out.put("level", level);
        out.put("rate", rate);
        out.put("payable", amount.multiply(rate).setScale(2, java.math.RoundingMode.HALF_UP));
        return Result.ok(out);
    }

    // ==================== 5. 状态机分支 ====================

    /**
     * 状态机转换：合法链 CREATED->PAID->SHIPPED->RECEIVED，其余为违规（负向分支）。
     * 用于验证负向场景能否覆盖「状态机违规」这一业务风险。
     */
    @PostMapping(value = "/state/{orderNo}/{action}", consumes = MediaType.APPLICATION_JSON_VALUE)
    public Result<Map<String, Object>> stateTransition(@PathVariable String orderNo,
                                                       @PathVariable String action,
                                                       @RequestBody(required = false) Map<String, Object> body) {
        String current = stateMachine.computeIfAbsent(orderNo, k -> "CREATED");
        String next = current;
        String branch;
        boolean legal = false;

        if ("PAY".equals(action) && "CREATED".equals(current)) {
            next = "PAID";
            legal = true;
            branch = "TRANSITION_CREATED_TO_PAID";
        } else if ("SHIP".equals(action) && "PAID".equals(current)) {
            next = "SHIPPED";
            legal = true;
            branch = "TRANSITION_PAID_TO_SHIPPED";
        } else if ("RECEIVE".equals(action) && "SHIPPED".equals(current)) {
            next = "RECEIVED";
            legal = true;
            branch = "TRANSITION_SHIPPED_TO_RECEIVED";
        } else if ("CANCEL".equals(action) && "CREATED".equals(current)) {
            next = "CANCELLED";
            legal = true;
            branch = "TRANSITION_CREATED_TO_CANCELLED";
        } else {
            branch = "ILLEGAL_TRANSITION";
        }

        if (legal) {
            stateMachine.put(orderNo, next);
        }
        Map<String, Object> out = base(branch);
        out.put("orderNo", orderNo);
        out.put("action", action);
        out.put("from", current);
        out.put("to", stateMachine.get(orderNo));
        out.put("legal", legal);
        return Result.ok(out);
    }

    /** 查询状态机当前状态（便于断言链路结果） */
    @GetMapping("/state/{orderNo}")
    public Result<Map<String, Object>> stateOf(@PathVariable String orderNo) {
        Map<String, Object> out = base("STATE_QUERY");
        out.put("orderNo", orderNo);
        out.put("status", stateMachine.getOrDefault(orderNo, "NOT_FOUND"));
        return Result.ok(out);
    }

    // ==================== 6. 幂等分支 ====================

    /**
     * 幂等提交：相同 idempotencyKey 重复请求返回首次结果（幂等分支）。
     * 分支：IDEMPOTENT_FIRST / IDEMPOTENT_REPLAY
     */
    @PostMapping(value = "/idempotent", consumes = MediaType.APPLICATION_JSON_VALUE)
    public Result<Map<String, Object>> idempotent(@RequestBody Map<String, Object> req,
                                                  @RequestParam(defaultValue = "") String key) {
        String idempotencyKey = key.isEmpty() ? String.valueOf(req.get("key")) : key;
        Map<String, Object> cached = idempotencyStore.get(idempotencyKey);
        if (cached != null) {
            Map<String, Object> out = new LinkedHashMap<>(cached);
            out.put("branch", "IDEMPOTENT_REPLAY");
            return Result.ok(out);
        }
        Map<String, Object> out = base("IDEMPOTENT_FIRST");
        out.put("key", idempotencyKey);
        out.put("amount", decimal(req.get("amount")));
        idempotencyStore.put(idempotencyKey, out);
        return Result.ok(out);
    }

    /** 分支目录：列出所有分支接口及其分支条件，便于验证脚本发现 */
    @GetMapping("/catalog")
    public Result<Map<String, Object>> catalog() {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("pricing", "POST /pricing — FULL_REDUCTION/PERCENT/CASH/THRESHOLD_NOT_MET/STACK_NOT_ALLOWED/NO_COUPON");
        out.put("risk", "POST /risk — AUTO_PASS/MANUAL_REVIEW/HIGH_RISK_REJECT/FREQUENCY_LIMIT");
        out.put("stock", "GET /stock/{sku}?quantity=N — SUFFICIENT/INSUFFICIENT/LOCKED");
        out.put("memberDiscount", "GET /member-discount/{level} — NORMAL/SILVER/GOLD/PLATINUM");
        out.put("stateMachine", "POST /state/{orderNo}/{action} — 合法链+ILLEGAL_TRANSITION(负向)");
        out.put("idempotent", "POST /idempotent?key=K — FIRST/REPLAY");
        return Result.ok(out);
    }

    // ==================== helpers ====================

    private Map<String, Object> base(String branch) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("branch", branch);
        return out;
    }

    private static BigDecimal decimal(Object o) {
        if (o == null) {
            return BigDecimal.ZERO;
        }
        if (o instanceof Number) {
            return BigDecimal.valueOf(((Number) o).doubleValue());
        }
        try {
            return new BigDecimal(String.valueOf(o));
        } catch (NumberFormatException e) {
            return BigDecimal.ZERO;
        }
    }
}
