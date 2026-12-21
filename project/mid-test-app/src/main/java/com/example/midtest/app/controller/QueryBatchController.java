package com.example.midtest.app.controller;

import com.example.midtest.app.config.VerificationFlags;
import com.example.midtest.common.Result;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.math.BigDecimal;
import java.math.RoundingMode;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.stream.Collectors;

/**
 * 生产业务钩子：分页/排序/过滤/聚合查询 + 批量操作逐项部分失败。
 *
 * <p>验证点：
 * <ul>
 *   <li>列表接口是真实系统里数量最多的一类，query 参数组合、页码边界、排序方向、
 *       聚合结果都是断言对象；游标分页与页码分页语义不同，硬编码 page 会漏。</li>
 *   <li>批量操作返回「逐项结果」，只断言 HTTP 200 / 顶层 code=0 会漏掉部分失败，
 *       直接命中审查报告里的「假绿」缺陷。batchPartialFailBug 开启后顶层仍报成功
 *       但 results 里含失败项，是精确的假绿复刻。</li>
 * </ul>
 * 全部内存计算、不写库、免鉴权，不影响现有基线。</p>
 */
@RestController
@RequestMapping("/api/public/query")
public class QueryBatchController {

    private static final String[] CATEGORIES = {"BOOK", "ELECTRONIC", "FOOD", "CLOTHING"};
    private static final String[] STATUSES = {"ON_SALE", "OFF_SHELF", "LOCKED"};

    private final VerificationFlags flags;
    private final List<Map<String, Object>> dataset = new ArrayList<>();

    public QueryBatchController(VerificationFlags flags) {
        this.flags = flags;
        for (int i = 1; i <= 50; i++) {
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("id", i);
            m.put("name", "商品-" + String.format("%02d", i));
            m.put("category", CATEGORIES[(i - 1) % CATEGORIES.length]);
            m.put("status", STATUSES[(i - 1) % STATUSES.length]);
            m.put("price", new BigDecimal("9.90").add(new BigDecimal("3.25").multiply(BigDecimal.valueOf(i)))
                    .setScale(2, RoundingMode.HALF_UP));
            m.put("stock", i * 2);
            m.put("tenantId", "T" + ((i - 1) % 3 + 1));
            m.put("createdAt", "2026-01-" + String.format("%02d", (i - 1) % 28 + 1) + "T10:00:00+08:00");
            dataset.add(m);
        }
    }

    /** 页码分页 + 排序 + 多条件过滤 + 聚合。 */
    @GetMapping("/items")
    public Result<Map<String, Object>> items(
            @RequestParam(defaultValue = "1") int page,
            @RequestParam(defaultValue = "10") int size,
            @RequestParam(defaultValue = "id") String sort,
            @RequestParam(defaultValue = "asc") String order,
            @RequestParam(required = false) String category,
            @RequestParam(required = false) String status,
            @RequestParam(required = false) String keyword,
            @RequestParam(required = false) BigDecimal minPrice,
            @RequestParam(required = false) BigDecimal maxPrice) {
        if (page < 1 || size < 1 || size > 50) {
            return Result.fail(40001, "page/size 非法（page>=1, 1<=size<=50）");
        }
        List<Map<String, Object>> filtered = dataset.stream()
                .filter(m -> category == null || category.equals(m.get("category")))
                .filter(m -> status == null || status.equals(m.get("status")))
                .filter(m -> keyword == null || m.get("name").toString().contains(keyword))
                .filter(m -> minPrice == null || ((BigDecimal) m.get("price")).compareTo(minPrice) >= 0)
                .filter(m -> maxPrice == null || ((BigDecimal) m.get("price")).compareTo(maxPrice) <= 0)
                .collect(Collectors.toList());

        Comparator<Map<String, Object>> cmp = (a, b) -> {
            Object x = a.containsKey(sort) ? a.get(sort) : a.get("id");
            Object y = b.containsKey(sort) ? b.get(sort) : b.get("id");
            int r;
            if (x instanceof BigDecimal && y instanceof BigDecimal) {
                r = ((BigDecimal) x).compareTo((BigDecimal) y);
            } else if (x instanceof Number && y instanceof Number) {
                r = Double.compare(((Number) x).doubleValue(), ((Number) y).doubleValue());
            } else {
                r = String.valueOf(x).compareTo(String.valueOf(y));
            }
            return "desc".equalsIgnoreCase(order) ? -r : r;
        };
        filtered.sort(cmp);

        int total = filtered.size();
        int totalPages = (total + size - 1) / size;
        int from = Math.min((page - 1) * size, total);
        int to = Math.min(from + size, total);
        List<Map<String, Object>> pageItems = new ArrayList<>(filtered.subList(from, to));

        Map<String, Object> d = new LinkedHashMap<>();
        d.put("items", pageItems);
        d.put("page", page);
        d.put("size", size);
        d.put("sort", sort);
        d.put("order", order);
        d.put("total", total);
        d.put("totalPages", totalPages);
        d.put("hasNext", page < totalPages);
        d.put("hasPrevious", page > 1);
        d.put("returned", pageItems.size());
        d.put("aggregation", aggregate(filtered));
        return Result.ok(d);
    }

    /** 游标分页：语义与页码分页不同，验证方案是否误用 page。 */
    @GetMapping("/items/cursor")
    public Result<Map<String, Object>> cursor(
            @RequestParam(required = false) String cursor,
            @RequestParam(defaultValue = "10") int size,
            @RequestParam(required = false) String status) {
        if (size < 1 || size > 50) {
            return Result.fail(40001, "size 非法");
        }
        int start = 0;
        if (cursor != null && !cursor.isEmpty()) {
            if (!cursor.startsWith("IDX-")) {
                return Result.fail(40001, "游标格式非法，应为 IDX-<n>");
            }
            try {
                start = Integer.parseInt(cursor.substring(4));
            } catch (NumberFormatException e) {
                return Result.fail(40001, "游标解析失败");
            }
        }
        final int from = start;
        List<Map<String, Object>> stream = dataset.stream()
                .filter(m -> status == null || status.equals(m.get("status")))
                .collect(Collectors.toList());
        List<Map<String, Object>> slice = new ArrayList<>();
        int idx = 0;
        for (Map<String, Object> m : stream) {
            if (idx >= from) {
                slice.add(m);
                if (slice.size() >= size) break;
            }
            idx++;
        }
        int next = from + slice.size();
        Map<String, Object> d = new LinkedHashMap<>();
        d.put("items", slice);
        d.put("cursor", cursor);
        d.put("nextCursor", next < stream.size() ? "IDX-" + next : null);
        d.put("hasMore", next < stream.size());
        d.put("returned", slice.size());
        return Result.ok(d);
    }

    @GetMapping("/items/{id}")
    public Result<Map<String, Object>> one(@PathVariable int id) {
        return dataset.stream().filter(m -> Integer.valueOf(id).equals(m.get("id")))
                .findFirst().<Result<Map<String, Object>>>map(m -> Result.ok(m))
                .orElse(Result.fail(40401, "商品不存在: " + id));
    }

    /**
     * 批量创建：返回逐项结果。body: {"items":[{name,quantity,price}], "failAt":[1,3]}。
     * 顶层 code=0 表示全成功，40020 表示部分失败；results 永远保留逐项明细。
     */
    @PostMapping("/batch")
    public Result<Map<String, Object>> batch(@RequestBody(required = false) Map<String, Object> body) {
        Map<String, Object> b = body == null ? new LinkedHashMap<>() : body;
        Object itemsObj = b.get("items");
        if (!(itemsObj instanceof List)) {
            return Result.fail(40001, "缺少 items 数组");
        }
        @SuppressWarnings("unchecked")
        List<Map<String, Object>> items = (List<Map<String, Object>>) itemsObj;
        @SuppressWarnings("unchecked")
        List<Integer> failAt = b.get("failAt") instanceof List
                ? (List<Integer>) b.get("failAt") : new ArrayList<>();

        List<Map<String, Object>> results = new ArrayList<>();
        int success = 0;
        for (int i = 0; i < items.size(); i++) {
            Map<String, Object> item = items.get(i);
            Map<String, Object> r = new LinkedHashMap<>();
            r.put("index", i);
            boolean invalid = item.get("name") == null || String.valueOf(item.get("name")).isEmpty()
                    || item.get("quantity") == null
                    || Integer.parseInt(String.valueOf(item.get("quantity"))) < 1
                    || Integer.parseInt(String.valueOf(item.get("quantity"))) > 10;
            boolean injected = failAt.contains(i) || (flags.isBatchPartialFailBug() && i == 1);
            if (invalid || injected) {
                r.put("code", 40019);
                r.put("msg", "该项校验失败");
                r.put("id", null);
            } else {
                r.put("code", 0);
                r.put("msg", "ok");
                r.put("id", "BAT-" + UUID.randomUUID().toString().replace("-", "").substring(0, 10).toUpperCase());
                success++;
            }
            results.add(r);
        }
        int failed = items.size() - success;
        boolean fakeGreen = flags.isBatchPartialFailBug();
        Map<String, Object> d = new LinkedHashMap<>();
        d.put("batchId", "B-" + UUID.randomUUID().toString().replace("-", "").substring(0, 8).toUpperCase());
        d.put("total", items.size());
        d.put("successCount", success);
        d.put("failedCount", failed);
        // 缺陷态：顶层谎报全成功，但 results 里有失败项
        d.put("allSucceeded", fakeGreen || failed == 0);
        d.put("results", results);
        int code = (!fakeGreen && failed > 0) ? 40020 : 0;
        return new Result<>(code, failed > 0 ? "批量操作部分失败" : "success", d);
    }

    @GetMapping("/catalog")
    public Result<Map<String, Object>> catalog() {
        Map<String, Object> d = new LinkedHashMap<>();
        d.put("name", "分页查询与批量部分失败");
        d.put("endpoints", List.of(
                "GET /api/public/query/items?page=1&size=10&sort=price&order=desc&category=FOOD&minPrice=20",
                "GET /api/public/query/items/cursor?cursor=IDX-10&size=5",
                "POST /api/public/query/batch"));
        d.put("verificationPoint", "断言 data.items 长度/data.hasNext/aggregation 与 results 逐项 code；"
                + "batchPartialFailBug 时顶层 code=0 但 results 含 40019");
        return Result.ok(d);
    }

    private Map<String, Object> aggregate(List<Map<String, Object>> rows) {
        Map<String, Object> agg = new LinkedHashMap<>();
        agg.put("count", rows.size());
        BigDecimal sum = BigDecimal.ZERO;
        Map<String, Integer> byCategory = new LinkedHashMap<>();
        Map<String, Integer> byStatus = new LinkedHashMap<>();
        for (Map<String, Object> m : rows) {
            sum = sum.add((BigDecimal) m.get("price"));
            String c = String.valueOf(m.get("category"));
            String st = String.valueOf(m.get("status"));
            byCategory.merge(c, 1, Integer::sum);
            byStatus.merge(st, 1, Integer::sum);
        }
        agg.put("sumPrice", sum.setScale(2, RoundingMode.HALF_UP));
        agg.put("avgPrice", rows.isEmpty() ? BigDecimal.ZERO
                : sum.divide(BigDecimal.valueOf(rows.size()), 2, RoundingMode.HALF_UP));
        agg.put("byCategory", byCategory);
        agg.put("byStatus", byStatus);
        return agg;
    }
}
