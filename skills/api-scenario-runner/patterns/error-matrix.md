# 错误处理矩阵 + Repair Agent 行为

runner 执行时会遇到多种错误，按下列矩阵决定是否触发 Repair Agent 恢复。

## 错误分类

| # | 错误类型 | 触发场景 | Repair Agent 策略 |
|---|----------|----------|------------------|
| **E1** | **HTTP 5xx** (500/502/503/504) | 后端服务短暂不可用 | `retry_with_backoff` × N 次（retry 语义一） |
| **E2** | **HTTP 401/403** | Token 过期 / 丢失 | `re_login_token` → 用 auth_flow 重新登录，重新注入 Token，**重跑整个 step** |
| **E3** | **HTTP 404** | 资源不存在（正常业务异常） | **不触发 Repair Agent**（modeler 的反例场景就是测 404 的） |
| **E4** | **ConnectionError / Timeout** | 网络抖动 / 后端启动中 | `retry_with_backoff` + 指数退避 |
| **E5** | **变量引用断裂** | `${var}` 在变量池中找不到 | `re_extract_var` → 回到依赖 step 重新 extract（前提是依赖 step 存在且可重跑） |
| **E6** | **DB 断言失败** | db_asserts.expect ≠ actual | **不自动修复**（可能业务逻辑 bug 或数据竞争），标记 failed + 人工介入 |
| **E7** | **JSON Schema 校验失败**（启动期） | scenario yaml 本身不合法 | **不执行**，直接报错退出 |
| **E8** | **JSON 解析失败** | response body 非 JSON | 标记 error + 记录原始 body |
| **E9** | **DB 连接失败** | db_asserts 无法建立连接 | 重试 DB 连接 × 3 次 → 仍失败标记 error |

## Repair Agent 触发条件

```python
should_trigger_repair = (
    error_type ∈ {E1, E2, E4, E5}
    AND scenario.on_failure != "continue"  # continue 模式下反例允许失败
    AND step.repair_enabled != False      # step 级显式禁用
    AND total_repair_attempts < GLOBAL_MAX_REPAIR (默认 3)
)
```

## Repair Agent 具体行动

### action: retry_with_backoff
```
1. 计算下次等待时间：base_ms × 2^(attempt)
2. 等待
3. 重新发送完全相同的 HTTP 请求（path/body/headers 全复制）
4. 若成功 → 继续后续断言
5. 若仍失败 → 升级为 abort
```

### action: re_login_token
```
1. 找到 auth_flow.login_endpoint
2. 用 credentials 重新登录
3. 从 response 中按 token_in_response jsonpath 提取新 token
4. 更新变量池中的 token 变量
5. 重新执行**整个失败的 step**（从 path 构造开始）
```

### action: re_extract_var
```
1. 定位 step 的 depends_on，找到产生该变量的 step
2. 重跑依赖 step → 重新 extract 变量
3. 回到原失败 step → 重新构造 path/body → 重试
4. 依赖 step 本身也失败了 → abort
```

### action: skip_and_continue
```
1. 标记当前 step status = skipped（不是 failed）
2. 将 variables 池中本应在此 step extract 的变量填充占位 null
3. 继续下一个 step
4. 下一个 step 若引用了这个 null 变量 → 该 step 也会失败 → 最终 scenario status = failed
```

## Repair Agent 安全边界

| 规则 | 原因 |
|------|------|
| **非幂等接口不自动重跑** | POST/PUT/PATCH/DELETE 重跑可能产生重复数据 |
| **re_login_token 最多执行 1 次** | 避免登录风暴 |
| **re_extract_var 最多回溯 1 层** | 变量依赖链过长可能是建模问题 |
| **总 Repair 次数 ≤ 3** | 避免无限循环 |
| **所有 Repair 动作都记录到 execution_report.repair_applied** | 事后审计可追溯 |

## on_failure 语义

| 场景级 on_failure | step 失败后行为 | Repair Agent |
|------------------|----------------|--------------|
| `abort`（默认） | 场景立即终止，后续 steps 标记 skipped | 触发（但受安全边界约束） |
| `continue` | 继续执行后续所有 steps | **不触发**（反例场景就是要测失败） |

**step 级 on_failure 覆盖**：step 可覆盖场景级设置。反例验证 step 通常设为 `continue`。