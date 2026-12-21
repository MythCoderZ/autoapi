package com.example.midtest.app.controller;

import com.example.midtest.app.config.VerificationFlags;
import com.example.midtest.common.Result;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.util.LinkedHashMap;
import java.util.Map;

/**
 * 异常与容错靶场接口（免鉴权）：验证方案对 5xx/超时/慢响应/部分成功的判定能力。
 *
 * 目的：审查报告 10.2 指出「失败分类把非 real_bug 降级为 passed_with_skips」。
 * 这里把服务异常变成可控输入——验证：
 *  - 5xx 时方案是否正确判失败而非绿灯；
 *  - 慢响应时是否超时、超时后重试是否与幂等冲突；
 *  - 部分成功（HTTP 200 但业务码非 0）是否被正确识别。
 *
 * 所有行为由 VerificationFlags 开关控制，默认全关（正常态）。
 */
@RestController
@RequestMapping("/api/public/fault")
public class FaultController {

    private final VerificationFlags flags;

    public FaultController(VerificationFlags flags) {
        this.flags = flags;
    }

    /**
     * 可注入 5xx 的接口：开关 forceServerError=true 时返回 500。
     * 正常态返回 200 + code=0。
     */
    @GetMapping("/maybe-error")
    public ResponseEntity<Map<String, Object>> maybeError(@RequestParam(defaultValue = "ok") String mode) {
        if (flags.isForceServerError() || "error".equalsIgnoreCase(mode)) {
            Map<String, Object> body = new LinkedHashMap<>();
            body.put("code", 50000);
            body.put("msg", "注入的服务端异常");
            return ResponseEntity.status(HttpStatus.INTERNAL_SERVER_ERROR).body(body);
        }
        Map<String, Object> ok = new LinkedHashMap<>();
        ok.put("code", 0);
        ok.put("msg", "success");
        ok.put("data", "ok");
        return ResponseEntity.ok(ok);
    }

    /**
     * 慢响应：slowResponseMs>0 时睡眠指定毫秒。
     * 用于验证方案超时设置与重试策略。
     */
    @GetMapping("/slow")
    public Result<Map<String, Object>> slow(@RequestParam(defaultValue = "0") int ms) {
        int delay = ms > 0 ? ms : flags.getSlowResponseMs();
        if (delay > 0) {
            try {
                Thread.sleep(delay);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            }
        }
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("branch", delay > 0 ? "SLOW_RESPONSE" : "FAST_RESPONSE");
        out.put("delayMs", delay);
        return Result.ok(out);
    }

    /**
     * 部分成功：HTTP 200 但业务码非 0（code=40006 库存不足）。
     * 验证方案是否只看 HTTP 状态而漏判业务失败。
     */
    @GetMapping("/partial-success")
    public Result<Map<String, Object>> partialSuccess(@RequestParam(defaultValue = "false") boolean businessFail) {
        if (businessFail) {
            return Result.fail(40006, "部分成功：HTTP 200 但业务失败");
        }
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("branch", "FULL_SUCCESS");
        return Result.ok(out);
    }

    /**
     * 不稳定响应：前 N 次失败，之后成功——验证重试策略与 flaky 判定。
     * 用内存计数，每个 key 独立。
     */
    @PostMapping("/flaky/{key}")
    public Result<Map<String, Object>> flaky(@PathVariable String key,
                                             @RequestParam(defaultValue = "2") int failTimes) {
        int n = FLAKY_COUNTS.computeIfAbsent(key, k -> new java.util.concurrent.atomic.AtomicInteger(0))
                .incrementAndGet();
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("key", key);
        out.put("attempt", n);
        if (n <= failTimes) {
            out.put("branch", "FLAKY_FAIL");
            return Result.fail(50000, "第 " + n + " 次尝试失败");
        }
        out.put("branch", "FLAKY_SUCCESS");
        return Result.ok(out);
    }

    private static final Map<String, java.util.concurrent.atomic.AtomicInteger> FLAKY_COUNTS =
            new java.util.concurrent.ConcurrentHashMap<>();
}
