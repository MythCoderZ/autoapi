# 变更信号 → 场景注入规则

> 配合 detector `patterns/change-to-test-heuristics.md` 使用。当 detector 的调用图 + ODG 同时就绪时，按此规则把变更信号自动转换为 scenario step。

## 基本映射

| 变更信号 | Detector 产物 | Modeler 自动注入的 Step | 优先级 |
|---------|-------------|----------------------|--------|
| H1 Controller 方法/路径变化 | diff_report.changed_interfaces | 契约兼容验证 step（旧路径 GET → expect 404/redirect、旧字段 POST → expect 默认值填充） | P0 |
| H2 Service 方法体变更 | call_graph.edges + odg | 调用链上每个涉及的 Controller 都要注入场景，变更分支走正反两条路径 | P0 |
| H3 Repository/Entity 变更 | diff_report.changed_tables | 迁移验证 step（新增字段 insert 默认值、旧记录读、rollback） | P0 |
| H4 SecurityConfig 变更 | call_graph + auth.rules | 四种角色 step：anonymous 访问 → expect 401/403、allowed role → expect 200、cross-tenant → expect 403 | P0 |
| H5 DTO request 字段变化 | diff_report.changed_interfaces | 缺字段 POST → expect 400 + 明确错误体、非法类型 → expect 400 | P1 |
| H6 DTO response 字段变化 | diff_report.changed_interfaces | 旧消费者兼容 step（检查 API response 是否仍包含老字段） | P1 |
| H7 Async/Queue | interfaces[].async=true | poll_until step（异步轮询直到完成）+ duplicate delivery step | P1 |
| H8 External Integration | not in diff | fallback 触发 step + timeout retry step | P2 |
| H9 Config/Feature Flag | not in diff | 配置缺失 graceful step | P2 |
| H10 Shared Utility | call_graph 传递追踪 | 每个消费者 Controller 各注入一条回归 step | P1 |
| H11 状态机/订单 | call_graph + odg | invalid transition step + idempotency duplicate step | P0 |

## 负向场景自动注入

当 detector 产出 api-negative-scenarios 规则时，modeler 自动在每个接口 step 之后追加负向 step（详见 detector `patterns/api-negative-scenarios.md`）。注入规则：

```
对每个 scenario 中的接口 step S：
  对 api_negative_scenarios 中匹配 S.method + S.path 的规则 R：
    在 S 之后（且 S.on_failure != "abort" 时）插入负向 step S_neg：
      S_neg.method = R.method_override
      S_neg.body   = R.body_override
      S_neg.expected_status = R.expected_status
      S_neg.on_failure = "continue"
```

## 证据驱动的优先级

| 调用图证据强度 | 自动注入 | 处理 |
|--------------|---------|------|
| S1 confirmed_runtime_call | ✅ 是 | 直接构建 step，priority = P0/P1 |
| S2 heuristic_edge | ⚠️ 建议 | 构建 step 但标记 `evidence: "heuristic"`，进入待澄清项 |
| S3 text_reference | ❌ 否 | 进入待澄清项，不自动构建 |
| S4 inference | ❌ 否 | 进入待澄清项 |

## 场景编排顺序规则

变更涉及多个接口时，按 ODG 拓扑顺序 + 调用图依赖顺序组合：

```
1. Security/setup 场景（如果变更涉及 auth）
2. 变更接口本身的正向场景
3. 变更接口的负向场景
4. 上游调用者的回归场景（按调用图 depth 升序）
5. DB schema 迁移验证场景
6. cleanup 场景（清理测试数据）
```
