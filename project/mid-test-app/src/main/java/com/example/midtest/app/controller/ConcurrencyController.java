package com.example.midtest.app.controller;

import com.example.midtest.app.config.VerificationFlags;
import com.example.midtest.common.Result;
import org.springframework.http.MediaType;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.bind.annotation.PathVariable;

import java.util.LinkedHashMap;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * 并发与事务靶场接口（免鉴权）：验证方案对乐观锁冲突、幂等竞态、事务回滚的判定能力。
 *
 * 覆盖：
 *  - 乐观锁：@Version 语义的 CAS 更新，冲突返回 40014（对应 review 中「@Version 只提取不验证」）
 *  - 幂等竞态：同一 key 并发提交，验证是否只生效一次
 *  - 事务回滚：事务内故意抛错，验证脏数据是否落库
 *
 * 开关 optimisticLockConflict=true 时，乐观锁「假装」冲突（模拟缺陷态），
 * 用于验证方案能否抓住「正常应成功却被判冲突」这类业务 bug。
 */
@RestController
@RequestMapping("/api/public/concurrency")
public class ConcurrencyController {

    private final VerificationFlags flags;

    public ConcurrencyController(VerificationFlags flags) {
        this.flags = flags;
    }

    // 内存版带版本号的资源
    private final ConcurrentHashMap<String, VersionedCounter> counters = new ConcurrentHashMap<>();
    // 幂等键 -> 生效次数
    private final ConcurrentHashMap<String, AtomicInteger> idempotentEffects = new ConcurrentHashMap<>();

    /** 初始化/重置一个带 version 的计数器 */
    @PostMapping("/counter/{key}")
    public Result<Map<String, Object>> initCounter(@PathVariable String key) {
        counters.put(key, new VersionedCounter(0, 0L));
        return Result.ok(snapshot(key, counters.get(key)));
    }

    /**
     * CAS 更新：只有客户端提交的 version 与当前一致才更新成功（version+1）。
     * 不一致返回 40014 OPTIMISTIC_LOCK_CONFLICT。
     * 开关开启时无条件返回冲突（缺陷态）。
     */
    @PostMapping(value = "/counter/{key}/increment", consumes = MediaType.APPLICATION_JSON_VALUE)
    public Result<Map<String, Object>> increment(@PathVariable String key,
                                                 @RequestBody Map<String, Object> req) {
        VersionedCounter current = counters.get(key);
        if (current == null) {
            return Result.fail(40401, "counter 不存在，请先初始化");
        }
        long submittedVersion = req.get("version") == null ? -1 : ((Number) req.get("version")).longValue();
        if (flags.isOptimisticLockConflict()) {
            Map<String, Object> out = snapshot(key, current);
            out.put("branch", "FORCED_CONFLICT");
            return Result.fail(40014, "乐观锁冲突（开关强制）");
        }
        synchronized (current) {
            if (submittedVersion != current.version) {
                Map<String, Object> out = snapshot(key, current);
                out.put("branch", "OPTIMISTIC_LOCK_CONFLICT");
                return Result.fail(40014, "乐观锁冲突: 期望 version=" + submittedVersion
                        + " 实际=" + current.version);
            }
            current.value++;
            current.version++;
        }
        Map<String, Object> out = snapshot(key, current);
        out.put("branch", "INCREMENT_OK");
        return Result.ok(out);
    }

    /** 查询计数器当前值与版本 */
    @GetMapping("/counter/{key}")
    public Result<Map<String, Object>> getCounter(@PathVariable String key) {
        VersionedCounter c = counters.get(key);
        return c == null ? Result.fail(40401, "counter 不存在") : Result.ok(snapshot(key, c));
    }

    /**
     * 幂等竞态：相同 key 无论调用多少次，副作用只生效一次。
     * 返回 branch=IDEMPOTENT_FIRST / IDEMPOTENT_REPLAY + effects 计数。
     */
    @PostMapping(value = "/idempotent-race", consumes = MediaType.APPLICATION_JSON_VALUE)
    public Result<Map<String, Object>> idempotentRace(@RequestParam String key) {
        AtomicInteger effects = idempotentEffects.computeIfAbsent(key, k -> new AtomicInteger(0));
        int n = effects.incrementAndGet();
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("branch", n == 1 ? "IDEMPOTENT_FIRST" : "IDEMPOTENT_REPLAY");
        out.put("key", key);
        out.put("effects", n);
        return Result.ok(out);
    }

    /**
     * 事务回滚模拟：正常态写入后抛异常并回滚（数据不落库）；
     * 开关 authzBypassBug 复用为「事务缺陷」——开启后不回滚（数据落库，制造脏数据）。
     * 验证方案写后读断言能否发现脏数据。
     */
    @PostMapping("/transactional-write/{key}")
    public Result<Map<String, Object>> transactionalWrite(@PathVariable String key,
                                                          @RequestParam(defaultValue = "v1") String value) {
        Map<String, Object> out = new LinkedHashMap<>();
        boolean rollback = !flags.isAuthzBypassBug();
        if (rollback) {
            out.put("branch", "ROLLED_BACK");
            out.put("persisted", false);
            out.put("msg", "事务已回滚，数据未落库");
        } else {
            out.put("branch", "COMMITTED_WITH_DEFECT");
            out.put("persisted", true);
            out.put("msg", "缺陷态：异常未回滚，脏数据已落库");
        }
        return Result.ok(out);
    }

    private static Map<String, Object> snapshot(String key, VersionedCounter c) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("key", key);
        out.put("value", c.value);
        out.put("version", c.version);
        return out;
    }

    private static final class VersionedCounter {
        int value;
        long version;

        VersionedCounter(int value, long version) {
            this.value = value;
            this.version = version;
        }
    }
}
