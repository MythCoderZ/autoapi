# Retry 两种语义

runner 的 `steps[].retry` 字段承载两种完全不同的语义，modeler 按接口性质自动选择。

## 语义一：失败重试（on_error_only=true，默认）

**适用场景**：偶发性网络抖动 / 后端 5xx / DB 瞬态锁等待

```yaml
retry:
  max_attempts: 3
  interval_ms: 1000        # 固定间隔
  # interval_ms 也可以用指数退避：
  # backoff: { type: "exponential", base_ms: 500, multiplier: 2 }
  on_error_only: true      # ← 关键：只有 HTTP 5xx 或连接超时才重试
```

**判定逻辑**：
```
attempt 1:
  HTTP status ∈ {500, 502, 503, 504} 或 ConnectionError 或 TimeoutError
  → 是错误 → 等 interval_ms → attempt 2
  200/201/204/4xx → 不是错误 → 直接进断言
attempt N:
  到 max_attempts 还在错 → step.status = failed
```

**安全边界**：
- 对 POST/PUT/PATCH/DELETE 等**非幂等**接口启用 retry 时发出 **WARNING**（可能重复执行产生脏数据）
- 非幂等接口 retry 需在 scenario yaml 中显式声明，modeler 默认不自动加

## 语义二：异步接口轮询（on_error_only=false + poll_until）

**适用场景**：异步任务（如图谱生成、文件处理、邮件发送）→ 立即返回 202/Accepted，后续用 GET 轮询直到完成

```yaml
# Step A: 触发异步任务（不轮询，就一次）
- name: trigger_job
  method: POST
  path: /api/jobs
  assertions:
    status_code: 202

# Step B: 轮询直到完成
- name: poll_job_until_done
  method: GET
  path: /api/jobs/${job_id}
  retry:
    max_attempts: 20         # 最多轮询 20 次
    interval_ms: 3000        # 每 3s 查一次
    on_error_only: false     # ← 关键：即使 200 但 status != READY 也继续
    poll_until:
      assertion:
        jsonpath:
          - path: "$.data.status"
            operator: eq
            expected: "READY"
  assertions:
    status_code: 200
```

**判定逻辑**：
```
每次 poll 后：
  1. HTTP 请求本身是否成功（2xx）
  2. poll_until.assertion 是否满足
     → 满足 → 轮询结束，进入正常断言
     → 不满足 且 attempts < max → 等 interval_ms → 下次 poll
     → 不满足 且 attempts >= max → step.status = failed，记录 final_status
```

## 两种语义的对比

| 维度 | 失败重试 | 异步轮询 |
|------|---------|---------|
| `on_error_only` | `true` | `false` |
| 触发条件 | HTTP 5xx / 网络错误 | **每次**都检查业务断言 |
| poll_until | 不设 | 必须设 |
| 典型场景 | GET /health 偶发超时 | POST /generate → 202 → GET /job/{id} |
| 幂等安全 | 只建议对 GET 用 | 对 GET 轮询天然幂等 |
| max_attempts | 一般 2~5 | 一般 10~30（间隔要长） |
| interval_ms | 1000~3000 | 2000~5000 |

## 实现提示

- runner 内部用 `RetryConfig` dataclass 表示两种模式，`poll_until` 非空时优先走轮询逻辑
- execution_report.json 的 steps[].retry 字段记录实际 attempts / 总耗时 / 最终状态
- modeler 通过 `odg.json` 中的边类型（`async_polling` 标记）自动选择哪种语义