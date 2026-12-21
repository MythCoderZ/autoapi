package com.example.midtest.app.controller;

import com.example.midtest.app.config.VerificationFlags;
import com.example.midtest.common.Result;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.util.LinkedHashMap;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * 生产业务钩子：网关限流 / 配额 / 429 与重试退避。
 *
 * <p>真实生产系统必经网关限流与租户配额。方案若把所有非 2xx 一律判失败、
 * 或不按 Retry-After 退避而立即重试，会把可恢复的 429 变成误判或雪崩。
 * 本控制器用固定窗口限流返回<b>真实 HTTP 429</b>（不是业务码伪装的 200），
 * 并给出 Retry-After / X-RateLimit-* 头，验证方案的退避与重试策略。</p>
 */
@RestController
@RequestMapping("/api/public/throttle")
public class ThrottleController {

    private final VerificationFlags flags;
    private final Map<String, Window> windows = new ConcurrentHashMap<>();
    private final AtomicInteger quotaUsed = new AtomicInteger(0);

    private static final int DEFAULT_QUOTA = 20;

    public ThrottleController(VerificationFlags flags) {
        this.flags = flags;
    }

    private static final class Window {
        long start;
        int count;
        Window(long start) { this.start = start; }
    }

    /** 固定窗口限流：超限返回真 HTTP 429 + Retry-After。 */
    @GetMapping("/limited")
    public ResponseEntity<Result<Map<String, Object>>> limited(
            @RequestParam(defaultValue = "default") String key,
            @RequestParam(defaultValue = "3") int limit,
            @RequestParam(defaultValue = "10") int windowSeconds) {
        long now = System.currentTimeMillis();
        long windowMs = Math.max(1, windowSeconds) * 1000L;
        Window w = windows.compute(key, (k, old) ->
                (old == null || now - old.start >= windowMs) ? new Window(now) : old);
        synchronized (w) {
            if (now - w.start >= windowMs) {
                w.start = now;
                w.count = 0;
            }
            w.count++;
            int remaining = Math.max(0, limit - w.count);
            long retryAfter = Math.max(1, (w.start + windowMs - now) / 1000);
            Map<String, Object> d = new LinkedHashMap<>();
            d.put("key", key);
            d.put("limit", limit);
            d.put("used", w.count);
            d.put("remaining", remaining);
            d.put("windowSeconds", windowSeconds);
            if (w.count > limit) {
                d.put("retryAfterSeconds", retryAfter);
                return ResponseEntity.status(HttpStatus.TOO_MANY_REQUESTS)
                        .header("Retry-After", String.valueOf(retryAfter))
                        .header("X-RateLimit-Limit", String.valueOf(limit))
                        .header("X-RateLimit-Remaining", "0")
                        .header("X-RateLimit-Reset", String.valueOf((w.start + windowMs) / 1000))
                        .body(new Result<>(42901, "请求过于频繁，请按 Retry-After 退避", d));
            }
            return ResponseEntity.ok()
                    .header("X-RateLimit-Limit", String.valueOf(limit))
                    .header("X-RateLimit-Remaining", String.valueOf(remaining))
                    .body(Result.ok(d));
        }
    }

    /** 查询/消耗租户配额：配额耗尽返回 429（业务语义）。 */
    @PostMapping("/quota/consume")
    public ResponseEntity<Result<Map<String, Object>>> consume(
            @RequestParam(defaultValue = "1") int amount) {
        if (amount < 1) {
            return ResponseEntity.ok(Result.fail(40001, "amount 必须 >= 1"));
        }
        int used = quotaUsed.addAndGet(amount);
        boolean exhausted = flags.isQuotaExhaustedBug() || used > DEFAULT_QUOTA;
        Map<String, Object> d = new LinkedHashMap<>();
        d.put("quota", DEFAULT_QUOTA);
        d.put("used", used);
        d.put("exhausted", exhausted);
        d.put("retryAfterSeconds", 60);
        if (exhausted) {
            return ResponseEntity.status(HttpStatus.TOO_MANY_REQUESTS)
                    .header("Retry-After", "60")
                    .body(new Result<>(42901, "配额已耗尽，请退避后重试", d));
        }
        return ResponseEntity.ok(Result.ok(d));
    }

    @GetMapping("/quota")
    public Result<Map<String, Object>> quota() {
        Map<String, Object> d = new LinkedHashMap<>();
        d.put("quota", DEFAULT_QUOTA);
        d.put("used", quotaUsed.get());
        d.put("remaining", Math.max(0, DEFAULT_QUOTA - quotaUsed.get()));
        d.put("quotaExhaustedBug", flags.isQuotaExhaustedBug());
        return Result.ok(d);
    }

    /** 重置计数器，便于重复实验。 */
    @PostMapping("/reset")
    public Result<Map<String, Object>> reset(@RequestParam(defaultValue = "all") String key) {
        if ("all".equals(key)) {
            windows.clear();
            quotaUsed.set(0);
        } else {
            windows.remove(key);
        }
        Map<String, Object> d = new LinkedHashMap<>();
        d.put("reset", key);
        return Result.ok(d);
    }

    @GetMapping("/catalog")
    public Result<Map<String, Object>> catalog() {
        Map<String, Object> d = new LinkedHashMap<>();
        d.put("name", "限流配额与 429");
        d.put("endpoints", java.util.List.of(
                "GET /api/public/throttle/limited?key=K1&limit=3&windowSeconds=10",
                "POST /api/public/throttle/quota/consume?amount=1",
                "POST /api/public/throttle/reset"));
        d.put("verificationPoint", "429 携带 Retry-After/X-RateLimit-* 头；方案应按退避重试而不是直接判失败或立即重试");
        return Result.ok(d);
    }
}
