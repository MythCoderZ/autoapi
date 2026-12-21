package com.example.midtest.app.controller;

import com.example.midtest.app.config.VerificationFlags;
import com.example.midtest.common.Result;
import org.springframework.http.MediaType;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.time.LocalDateTime;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

/**
 * 时效与异步靶场接口（免鉴权）：验证方案对过期窗口、最终一致性等待、异步回写的判定能力。
 *
 * 目的：现有场景都是瞬时同步，方案没有「等待异步结果」的机制。这里暴露：
 *  - 优惠券精确过期窗口：验证时间敏感断言的稳定性；
 *  - 异步任务：提交后 PENDING，延迟后 COMPLETED，方案需轮询等待；
 *  - 异步回写缺陷：开关开启后任务永远停在 PENDING（模拟消息丢失），
 *    验证方案是否会无限等待或正确超时判失败。
 *
 * 开关 authzBypassBug 复用为「异步回写缺陷」（默认关闭）。
 */
@RestController
@RequestMapping("/api/public/async")
public class AsyncController {

    private final VerificationFlags flags;
    private final ScheduledExecutorService scheduler = Executors.newScheduledThreadPool(2, r -> {
        Thread t = new Thread(r, "async-task");
        t.setDaemon(true);
        return t;
    });

    private final ConcurrentHashMap<String, AsyncTask> tasks = new ConcurrentHashMap<>();

    public AsyncController(VerificationFlags flags) {
        this.flags = flags;
    }

    /** 提交异步任务：延迟 delayMs 后从 PENDING 变为 COMPLETED。 */
    @PostMapping(value = "/task", consumes = MediaType.APPLICATION_JSON_VALUE)
    public Result<Map<String, Object>> submit(@RequestBody Map<String, Object> req) {
        String taskId = String.valueOf(req.getOrDefault("taskId", "T-" + System.nanoTime()));
        int delayMs = req.get("delayMs") == null ? 300 : ((Number) req.get("delayMs")).intValue();
        AsyncTask task = new AsyncTask(taskId, "PENDING", LocalDateTime.now());
        tasks.put(taskId, task);

        scheduler.schedule(() -> {
            // 缺陷态：异步回写失败，任务永远 PENDING
            if (flags.isAuthzBypassBug()) {
                task.branch = "ASYNC_WRITEBACK_LOST";
                return;
            }
            task.status = "COMPLETED";
            task.branch = "ASYNC_COMPLETED";
        }, delayMs, TimeUnit.MILLISECONDS);

        Map<String, Object> out = new LinkedHashMap<>();
        out.put("branch", "TASK_SUBMITTED");
        out.put("taskId", taskId);
        out.put("delayMs", delayMs);
        out.put("status", task.status);
        return Result.ok(out);
    }

    /** 查询任务状态：方案需轮询直到 COMPLETED。 */
    @GetMapping("/task/{taskId}")
    public Result<Map<String, Object>> status(@PathVariable String taskId,
                                              @RequestParam(defaultValue = "false") boolean revealBranch) {
        AsyncTask task = tasks.get(taskId);
        if (task == null) {
            return Result.fail(40401, "任务不存在");
        }
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("branch", task.branch);
        out.put("taskId", taskId);
        out.put("status", task.status);
        if (revealBranch) {
            out.put("detail", task.branch);
        }
        return Result.ok(out);
    }

    /**
     * 过期窗口：coupon 的 validTo 与 now 比较，返回 VALID / EXPIRING_SOON / EXPIRED。
     * 验证方案对时间边界（临界点）的断言是否稳定。
     */
    @GetMapping("/coupon-validity")
    public Result<Map<String, Object>> couponValidity(@RequestParam String validTo) {
        LocalDateTime valid;
        try {
            valid = LocalDateTime.parse(validTo);
        } catch (Exception e) {
            return Result.fail(40001, "validTo 格式应为 ISO: yyyy-MM-ddTHH:mm:ss");
        }
        LocalDateTime now = LocalDateTime.now();
        String branch;
        if (valid.isBefore(now)) {
            branch = "EXPIRED";
        } else if (valid.isBefore(now.plusMinutes(5))) {
            branch = "EXPIRING_SOON";
        } else {
            branch = "VALID";
        }
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("branch", branch);
        out.put("now", now.toString());
        out.put("validTo", valid.toString());
        return Result.ok(out);
    }

    private static final class AsyncTask {
        final String taskId;
        volatile String status;
        volatile String branch;
        final LocalDateTime createdAt;

        AsyncTask(String taskId, String status, LocalDateTime createdAt) {
            this.taskId = taskId;
            this.status = status;
            this.branch = "PENDING";
            this.createdAt = createdAt;
        }
    }
}
