package com.example.midtest.app.controller;

import com.example.midtest.app.config.VerificationFlags;
import com.example.midtest.common.Result;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.math.BigDecimal;
import java.math.RoundingMode;
import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * 生产业务钩子：嵌套 DTO 复杂校验、金额精度/时区、多租户数据隔离。
 *
 * <p>验证点：
 * <ul>
 *   <li>「造合规数据」能力的上限：深层嵌套必填、跨字段条件必填、时区格式约束，
 *       方案若只会铺平 CRUD 模板，请求会直接被 40019 挡住。</li>
 *   <li>金额必须用 BigDecimal、时间必须带时区。precisionBug 开启后用 double 累加
 *       并忽略时区偏移，验证方案断言是否足够精细（浮点误差 / 时区漂移）。</li>
 *   <li>SaaS 系统行级数据隔离：tenantIsolationBug 开启后跨租户数据可见，
 *       验证方案能否断言「每条记录的 tenantId 都等于当前租户」。</li>
 * </ul>
 * 全部内存计算、免鉴权、不写库。</p>
 */
@RestController
@RequestMapping("/api/public/validation")
public class ValidationController {

    private final VerificationFlags flags;

    private final List<Map<String, Object>> tenantRows = new ArrayList<>();

    public ValidationController(VerificationFlags flags) {
        this.flags = flags;
        for (int i = 1; i <= 12; i++) {
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("id", i);
            m.put("tenantId", "T" + ((i - 1) % 3 + 1));
            m.put("title", "租户数据-" + i);
            m.put("amount", new BigDecimal("10.05").multiply(BigDecimal.valueOf(i)).setScale(2, RoundingMode.HALF_UP));
            tenantRows.add(m);
        }
    }

    /** 嵌套订单校验：深层必填 + 跨字段条件必填。 */
    @PostMapping("/nested-order")
    public Result<Map<String, Object>> nestedOrder(@RequestBody(required = false) Map<String, Object> body) {
        Map<String, Object> b = body == null ? new LinkedHashMap<>() : body;
        List<Map<String, Object>> violations = new ArrayList<>();

        Map<String, Object> customer = asMap(b.get("customer"));
        if (customer == null || blank(customer.get("name"))) {
            violation(violations, "customer.name", "NOT_NULL", "客户姓名必填");
        }
        Map<String, Object> address = customer == null ? null : asMap(customer.get("address"));
        if (address == null || blank(address.get("province")) || blank(address.get("city"))) {
            violation(violations, "customer.address.province/city", "NESTED_REQUIRED", "嵌套地址省市必填");
        }
        String zip = address == null ? null : str(address.get("zip"));
        if (zip == null || !zip.matches("\\d{6}")) {
            violation(violations, "customer.address.zip", "PATTERN", "邮编必须为 6 位数字");
        }
        String phone = customer == null ? null : str(customer.get("phone"));
        if (phone == null || !phone.matches("1\\d{10}")) {
            violation(violations, "customer.phone", "PATTERN", "手机号必须为 11 位且以 1 开头");
        }

        List<Map<String, Object>> items = asList(b.get("items"));
        if (items == null || items.isEmpty()) {
            violation(violations, "items", "NOT_EMPTY", "明细不能为空");
        } else {
            for (int i = 0; i < items.size(); i++) {
                Map<String, Object> it = items.get(i);
                if (blank(it.get("sku"))) {
                    violation(violations, "items[" + i + "].sku", "NOT_NULL", "SKU 必填");
                }
                int qty = intOf(it.get("quantity"), -1);
                if (qty < 1 || qty > 99) {
                    violation(violations, "items[" + i + "].quantity", "RANGE", "数量 1..99");
                } else if (qty > 5 && blank(b.get("bulkApprovalCode"))) {
                    violation(violations, "bulkApprovalCode", "CONDITIONAL_REQUIRED",
                            "任一明细数量 >5 时，顶层 bulkApprovalCode 必填");
                }
                try {
                    BigDecimal p = new BigDecimal(String.valueOf(it.get("unitPrice")));
                    if (p.signum() < 0) {
                        violation(violations, "items[" + i + "].unitPrice", "MIN", "单价不能为负");
                    }
                } catch (Exception e) {
                    violation(violations, "items[" + i + "].unitPrice", "DECIMAL", "单价必须为十进制数");
                }
            }
        }

        Map<String, Object> payment = asMap(b.get("payment"));
        String method = payment == null ? null : str(payment.get("method"));
        if (!List.of("CARD", "WALLET", "TRANSFER").contains(method)) {
            violation(violations, "payment.method", "ENUM", "支付方式必须为 CARD/WALLET/TRANSFER");
        }
        if ("CARD".equals(method) && (payment == null || blank(payment.get("cardToken")))) {
            violation(violations, "payment.cardToken", "CONDITIONAL_REQUIRED", "CARD 支付时 cardToken 必填");
        }
        String currency = str(b.get("currency"));
        if (!List.of("CNY", "USD").contains(currency)) {
            violation(violations, "currency", "ENUM", "币种必须为 CNY/USD");
        }
        String occurredAt = str(b.get("occurredAt"));
        boolean timeOk = false;
        if (occurredAt != null) {
            try {
                OffsetDateTime.parse(occurredAt);
                timeOk = true;
            } catch (Exception ignored) {
                // 格式错误
            }
        }
        if (!timeOk) {
            violation(violations, "occurredAt", "ISO_OFFSET_DATE_TIME", "时间必须带时区偏移，如 2026-12-21T10:00:00+08:00");
        }

        Map<String, Object> d = new LinkedHashMap<>();
        d.put("valid", violations.isEmpty());
        d.put("violationCount", violations.size());
        d.put("violations", violations);
        if (violations.isEmpty()) {
            d.put("orderNo", "NORD-" + System.nanoTime());
            d.put("calculatedTotal", total(items));
            return Result.ok(d);
        }
        return new Result<>(40019, "嵌套对象/跨字段校验失败", d);
    }

    /** 金额精度与时区：正常 BigDecimal + UTC 转换，缺陷态用 double 且忽略时区。 */
    @PostMapping("/precision")
    public Result<Map<String, Object>> precision(@RequestBody(required = false) Map<String, Object> body) {
        Map<String, Object> b = body == null ? new LinkedHashMap<>() : body;
        List<String> amounts = new ArrayList<>();
        Object a = b.get("amounts");
        if (a instanceof List) {
            for (Object x : (List<?>) a) {
                amounts.add(String.valueOf(x));
            }
        }
        if (amounts.isEmpty()) {
            amounts = List.of("0.1", "0.2", "0.3");
        }
        String at = strOrDefault(b.get("occurredAt"), "2026-12-21T10:00:00+08:00");

        Map<String, Object> d = new LinkedHashMap<>();
        d.put("inputs", amounts);
        d.put("occurredAt", at);
        if (flags.isPrecisionBug()) {
            double sum = 0d;
            for (String s : amounts) {
                sum += Double.parseDouble(s);
            }
            d.put("sum", String.valueOf(sum));
            d.put("occurredAtUtc", at);
            d.put("timezoneIgnored", true);
            d.put("calculation", "double");
        } else {
            BigDecimal sum = BigDecimal.ZERO;
            for (String s : amounts) {
                sum = sum.add(new BigDecimal(s));
            }
            d.put("sum", sum.setScale(2, RoundingMode.HALF_UP).toPlainString());
            String utc;
            try {
                utc = OffsetDateTime.parse(at).withOffsetSameInstant(ZoneOffset.UTC).toString();
            } catch (Exception e) {
                utc = "INVALID_TIME";
            }
            d.put("occurredAtUtc", utc);
            d.put("timezoneIgnored", false);
            d.put("calculation", "BigDecimal");
        }
        return Result.ok(d);
    }

    /** 多租户行级隔离：query 与 header 必须一致，返回数据必须属于当前租户。 */
    @GetMapping("/tenant-data")
    public Result<Map<String, Object>> tenantData(
            @RequestParam String tenantId,
            @RequestHeader(value = "X-Tenant-Id", required = false) String headerTenant) {
        if (headerTenant != null && !headerTenant.equals(tenantId)) {
            return Result.fail(40018, "跨租户访问被拒绝：header X-Tenant-Id 与 tenantId 不一致");
        }
        boolean bug = flags.isTenantIsolationBug();
        List<Map<String, Object>> rows = new ArrayList<>();
        for (Map<String, Object> m : tenantRows) {
            if (bug || tenantId.equals(m.get("tenantId"))) {
                rows.add(m);
            }
        }
        Map<String, Object> d = new LinkedHashMap<>();
        d.put("tenantId", tenantId);
        d.put("isolationApplied", !bug);
        d.put("returned", rows.size());
        d.put("rows", rows);
        d.put("foreignRows", rows.stream().filter(m -> !tenantId.equals(m.get("tenantId"))).count());
        return Result.ok(d);
    }

    @GetMapping("/catalog")
    public Result<Map<String, Object>> catalog() {
        Map<String, Object> d = new LinkedHashMap<>();
        d.put("name", "嵌套校验 / 精度时区 / 多租户隔离");
        d.put("endpoints", List.of(
                "POST /api/public/validation/nested-order",
                "POST /api/public/validation/precision",
                "GET /api/public/validation/tenant-data?tenantId=T1"));
        d.put("verificationPoint", "造合规数据需满足深层嵌套与跨字段条件必填；precisionBug 产生浮点误差、"
                + "tenantIsolationBug 产生 foreignRows>0");
        return Result.ok(d);
    }

    private static void violation(List<Map<String, Object>> list, String field, String rule, String msg) {
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("field", field);
        m.put("rule", rule);
        m.put("msg", msg);
        list.add(m);
    }

    private static String total(List<Map<String, Object>> items) {
        BigDecimal sum = BigDecimal.ZERO;
        for (Map<String, Object> it : items) {
            sum = sum.add(new BigDecimal(String.valueOf(it.get("unitPrice")))
                    .multiply(BigDecimal.valueOf(intOf(it.get("quantity"), 0))));
        }
        return sum.setScale(2, RoundingMode.HALF_UP).toPlainString();
    }

    @SuppressWarnings("unchecked")
    private static Map<String, Object> asMap(Object o) {
        return o instanceof Map ? (Map<String, Object>) o : null;
    }

    @SuppressWarnings("unchecked")
    private static List<Map<String, Object>> asList(Object o) {
        return o instanceof List ? (List<Map<String, Object>>) o : null;
    }

    private static boolean blank(Object o) {
        return o == null || o.toString().trim().isEmpty();
    }

    private static String str(Object o) {
        return o == null ? null : o.toString();
    }

    private static String strOrDefault(Object o, String def) {
        return o == null ? def : o.toString();
    }

    private static int intOf(Object o, int def) {
        try {
            return Integer.parseInt(String.valueOf(o));
        } catch (Exception e) {
            return def;
        }
    }
}
