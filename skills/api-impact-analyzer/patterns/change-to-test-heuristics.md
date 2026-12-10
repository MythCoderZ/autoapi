# 变更信号 → 最低测试维度映射

> 当 `scripts/collect_repository_impact.py` 产出轻量级调用图后，用此表把变更信号映射到**必须覆盖的最小测试集合**。每条规则的证据类型决定下游 modeler 能否自动注入场景。

## 变更信号分类

| # | 变更信号 | 典型文件/符号 | 最低测试维度 | 证据类型 |
|---|---------|-------------|-------------|---------|
| H1 | **Controller/API Client 方法或路径变化** | `@RequestMapping`/`@GetMapping`/`@PostMapping` 的 value/method 参数、router 注册、前端 `axios.get(url)` 中的 URL | 契约兼容性（旧路径是否仍可访问）、auth 行为、request/response schema、status code 映射、错误体格式 | fact（直接 diff）→ inference（契约推断） |
| H2 | **Service/业务规则方法体变更** | 方法内分支、条件、返回值、事务边界、`@Transactional` propagation/isolation 变化 | 变更分支的单元覆盖、跨依赖集成、无效状态转换、幂等性（重复调用是否产生副作用） | fact → inference（调用链追踪） |
| H3 | **Repository 方法/Entity/表结构变更** | 新增/删除/修改字段、`@Column(nullable=false)` 变化、FK 约束变化、migration | schema 兼容（新字段对旧数据的默认值）、forward migration 成功、rollback 成功、旧记录兼容性、DB 约束 violation 处理 | fact → inference（跨表 FK 链） |
| H4 | **SecurityConfig 规则/鉴权类变更** | `SecurityFilterChain` 中的 `requestMatchers`、`authorizeHttpRequests`、JWT secret/expiration 变化 | anonymous 访问、insufficient role、allowed role、cross-tenant access、expired token 行为 | fact（SecurityConfig diff）→ inference |
| H5 | **DTO/VO 字段变化（request 侧）** | `@RequestBody` 的 DTO 新增/删除字段、`@NotNull`/`@Size` 验证注解变化 | 旧客户端缺字段是否还能过、新字段空值是否被正确处理、边界值（size/min/max）、非法类型拒绝 | fact → inference |
| H6 | **DTO/VO 字段变化（response 侧）** | 响应 VO 新增/删除字段、字段类型变化 | 旧消费者解析是否崩、字段 null 处理、客户端 API 版本兼容 | fact → inference |
| H7 | **Async/Queue/Job 相关** | `@Async`/`@Scheduled`/`@KafkaListener` 方法体变化、队列配置 | 重复投递是否幂等、重试耗尽后是否有降级、stale 数据处理、partial failure 恢复 | fact → inference |
| H8 | **External Integration** | 第三方 HTTP client、SDK 调用、timeout/retry/fallback 变化 | 成功路径、timeout 处理、4xx/5xx 处理、malformed 响应、fallback 触发条件 | fact → inference |
| H9 | **Config/Feature Flag** | application.yml/properties 中 key 变化、feature flag 默认值变化 | 缺省 config 是否有合理默认、invalid config 是否 graceful、off→on 切换是否需要数据迁移 | fact → inference |
| H10 | **Shared Utility/公共方法** | 多个 Service 共用的工具类方法签名/实现变化 | 单元测试覆盖 + 每个已知消费者的回归测试 | fact → inference（调用图传递追踪） |
| H11 | **状态机/订单/支付相关** | order state transition、payment amount precision、idempotency key | duplicate/retry 是否正确拒绝、invalid transition 是否抛出、reconciliation、rollback、审计证据完整 | fact → inference |

## 风险升级规则

满足任意一条时，风险等级提升一级：

- 变更涉及共享方法/组件，且调用图显示跨 3+ 个模块
- 变更涉及 auth/money/destructive operation/schema migration
- 变更同时出现在 Controller 层和 SecurityConfig 层
- 变更无对应测试覆盖证据（`related_tests` 为空）
- 变更涉及历史数据兼容（migration 改了 nullable/default）

## 调用图与 ODG 融合

`collect_repository_impact.py` 的 `lightweight_call_graph.edges` 可补充 ODG 的**传递影响维度**：

```
ODG 已有：  Controller A → Service B → Table X     (直接 DB 依赖)
调用图补充： Controller C → Controller A → Service B (传递调用链)
```

融合后 modeler 可以：
- 对变更 Controller 自动识别所有上游调用者
- 识别"改了 A，除了直接测 A，还要测 A 的所有 C 端消费者"
- 区分**契约兼容回归**（C 调 A 老路径）和**功能回归**（C 调 A 新功能）

## 证据强度分级

| 强度 | 标记 | 含义 |
|------|------|------|
| S1 | confirmed_runtime_call | 调用图明确解析到 caller→callee 且两边在同一仓库 |
| S2 | heuristic_edge | regex 匹配到符号引用，但可能是同名类/方法 |
| S3 | text_reference | grep 到字符串，但可能是注释或文档 |
| S4 | inference | 基于模式推断，无直接代码证据 |

下游 modeler 在构建场景时，S1 自动加入测试集，S2 作为"优先建议"，S3/S4 进入待澄清项。
