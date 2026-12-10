# 依赖准备规则 — prep steps + FK/ID 推断 + param_flows 注入

> modeler 在生成 scenario yaml 的 steps 之前，需要先解决"这个接口的依赖链怎么走通"。
> 本文件覆盖 Step 1~3 的核心动作：从 ODG 提取依赖 → 解析 FK/ID 推断链 → param_flows 变量注入 → cleanup 反向链生成。
> 与 `deduction-rules.md` 的 R1/R2/R3/R5 直接对应。

---

## 0. 依赖证据梯度（建模前先分级）

| 等级 | 来源 | 使用方式 |
|------|------|----------|
| L1 | OpenAPI `links` / Arazzo `outputs`（`$response.body#/id`、`$response.header.Location#regex`） | 直接作为 fact 边 |
| L2 | 创建接口 201 响应 `Location` 头 | 直接作为 fact 边，extract 用 `header: Location` + `regex` |
| L3 | `param_flows`（字段名精确对应） | inference 边，可进主链路 |
| L4 | DB FK / `cross_table_deps` / 同表写读 | inference 边，可进主链路但需 DB 断言佐证 |
| L5 | 同表/同 entity/同 domain 的 n-gram + 同义词 | **不得直接进主链路**，先进 probe 队列 |

**L5 边处理**（对齐 runner `patterns/dependency-verification.md`）：
1. 生成 `prep` 探针：只跑生产者最小请求 → 提取字段 → 注入消费者最小请求；
2. 2xx/业务成功 → 升级 `verified`（confidence 0.9）；同一 4xx 连续两次 → `rejected`，不生成场景；
3. 探针结果写入 `clarifications.md`，禁止静默删除。

**Least-commitment**：同一资源既有 GET 读路径又有 POST 创建路径时，前置链优先用读路径；
创建接口只用于验证创建本身。避免"必须 POST /projects 才能测 GET /projects"这类过度约束。

---

## 1. ODG fact: 依赖链拓扑

impact-analyzer 产出的 `odg.json` 中 `depends_on` + `edges` 是依赖准备的事实输入。

```json
// odg.json
{
  "nodes": ["POST /api/user/register", "POST /api/product/create", "POST /api/order/submit"],
  "edges": [
    { "from": "POST /api/order/submit", "to": "POST /api/user/register", "type": "auth" },
    { "from": "POST /api/order/submit", "to": "POST /api/product/create", "type": "fk" }
  ],
  "topological_order": [
    "POST /api/user/register",
    "POST /api/product/create",
    "POST /api/order/submit"
  ]
}
```

**拓扑排序规则**（对应 deduction-rules.md R1）：scenario 主链路的 steps 顺序严格按 `topological_order` 排列。若某步需要跳过（如 cleanup 放在最后），在 step 的 `depends_on` 中显式声明，runner 会做拓扑校验。

**ODG 边类型 → prep 行为映射**：

| ODG edge.type | 含义 | prep 行为 |
|---------------|------|-----------|
| `auth` | 目标接口需要认证，上游是 auth 提供方 | 插入 register/login 前置链（对应 R5） |
| `fk` | 目标接口的 request body 中 FK 字段指向上游接口创建的表 | 自动注入 create 接口 + extract ID（见 §2） |
| `db_write_read` | 上游写表，下游读同表 | 自动插入写接口前置 |
| `param_match` | 上游 response 字段 = 下游 request 参数 | 自动 extract + `${var}` 注入（对应 R3） |
| `auth_required` | 下游需要 auth_ref，上游是 token 获取方 | 自动注入 auth 前置 + auth_ref 注入（对应 R5） |

---

## 2. FK/ID 推断链（递归依赖解析）

目标接口 A 的 request body 中有 FK 字段指向表 B → 必须在 A 之前先执行 B 的 create 接口并 extract 其 ID。

```
Step 1: 分析 POST /api/order/submit 的 request body
        → userId (Long), productId (Long)
Step 2: 查 enriched_registry.json
        → userId FK → users.id, productId FK → products.id
Step 3: 找 create 接口
        → POST /api/user/register 创建 users.id（auth strategy=auto_login）
        → POST /api/product/create 创建 products.id（CRUD create）
Step 4: prep 链 + extract 注入
```

**resolve_dependencies 伪代码**（递归 + visited 防环）：

```
resolve_dependencies(target_interface, visited=set()):
    if target_interface in visited: return []   # 循环依赖处理（见 §6）
    visited.add(target_interface)

    prep_steps = []
    fk_fields = find_fk_fields(target_interface.request)
    for fk in fk_fields:
        source_interfaces = find_create_interfaces_for_table(fk.referenced_table)
        for source in source_interfaces:
            prep_steps += resolve_dependencies(source, visited)   # 递归上游
            prep_steps.append(source)   # source 自身 + extract

    return prep_steps + [target_interface]
```

### 完整 prep → steps → cleanup 链示例

```yaml
name: "order/submit 主链路场景"
id: "flow_order_submit"
evidence_kind: plan

prep:
  strategy: dependency_chain
  steps:
    - name: "prep_register_user"
      method: POST
      path: /api/user/register
      request:
        body:
          email: "modeler+auto_${timestamp}@test.com"
          password: "AutoPass123!"
      assertions:
        status_code: 201
      extract:
        - name: "userId"
          jsonpath: "$.data.id"
        - name: "authToken"
          jsonpath: "$.data.token"

    - name: "prep_create_product"
      method: POST
      path: /api/product/create
      auth_ref: "authToken"
      request:
        body:
          name: "AutoProduct_${timestamp}"
          price: 99.99
          stock: 100
      assertions:
        status_code: 201
      extract:
        - name: "productId"
          jsonpath: "$.data.id"

steps:
  - name: "main_submit_order"
    method: POST
    path: /api/order/submit
    auth_ref: "authToken"
    request:
      body:
        userId: "${userId}"
        productId: "${productId}"
        quantity: 2
    assertions:
      status_code: 200
    extract:
      - name: "orderId"
        jsonpath: "$.data.id"
    db_asserts:
      - table: orders
        check: exists
        where: "user_id = ${userId}"

cleanup:
  strategy: reverse_dependency
  steps:
    - name: "cleanup_order"
      method: DELETE
      path: /api/order/${orderId}
      auth_ref: "authToken"
    - name: "cleanup_product"
      method: DELETE
      path: /api/product/${productId}
      auth_ref: "authToken"
    - name: "cleanup_user"
      method: DELETE
      path: /api/user/${userId}
      auth_ref: "authToken"
```

**三段式结构说明**：

| 段 | strategy | 生成逻辑 |
|----|----------|----------|
| `prep` | `dependency_chain` | 从目标接口 FK 递归向上解析 create 链，按拓扑排序 |
| `steps` | 主链路 | ODG topological_order 直接映射（R1） |
| `cleanup` | `reverse_dependency` | prep 链的逆序——先删子表记录，再删父表记录 |

---

## 3. param_flows + auth 注入

### param_flows 自动填充变量引用（对应 R3）

`enriched_registry.param_flows` 中有：

```
from.api = POST /api/user/register
from.field = data.id
to.api = GET /api/user/{id}
to.param = path.id
transform = null
```

**自动注入**：
1. 在 `POST /api/user/register` step 中补 `extract: [{ name: "user_id", jsonpath: "$.data.id" }]`
2. 在 `GET /api/user/{id}` step 的 path 中把 `{id}` 替换为 `${user_id}`
3. 若 `transform = "Bearer {value}"`，则 `auth_ref` 自动拼接 `"Bearer ${user_id}"`

### auth 阶梯过渡（对应 R5）

ODG edges 中有 `type=auth` 或接口 `auth_required=true` 且有 auth_flow 时：

1. 在场景 prep steps **最前面**插入 auth 前置链：register → login（或 login-only）
2. register 后 extract `user_id`，login 后 extract `token`
3. 后续所有 `auth_required=true` 的 step 追加 `auth_ref`
4. permitAll 接口**不追加** auth_ref

**auth 推断表**：

| 信号 | ODG / enriched_registry 位置 | prep 行为 |
|------|------------------------------|-----------|
| Token | ODG edge `type=auth_required` + permitAll 规则 | register + login 链 |
| checkout | 隐式（如购物车 → 结算） | 依赖 cart/addItems → checkout 的前置 |
| 状态机 | status=PENDING → status=PAID | order/submit 后 PENDING 状态校验 |
| 跨表写 | products.stock `@Min(0)` + order.productId FK | product/create → order/submit 链 |
| 时间窗口 | campaigns.startTime/endTime + LocalDateTime 类型 | mock 固定时间戳 |

---

## 4. 请求体字段填充规则

detector 产出的 `constraints` 是填充默认值的**事实来源**。所有策略值都标记 `evidence_kind=fact`。

### 4.1 Java 注解 → 自动值

| Java 注解 / 类型 | 自动生成值 | 备注 |
|-----------------|-----------|------|
| `String @NotBlank` | `"test_${timestamp}_${rand4}"` | 非空且唯一 |
| `String @Size(min=5,max=50)` | `"auto_" + random_string(min=5,max=50)` | 符合长度约束 |
| `String @Email` | `"modeler+auto_${ts}@test.com"` | 标准 email 格式 |
| `String @Pattern(regex)` | regex `match` + `"valid_format_example"` 兜底 | 正则匹配 |
| `Integer @Min(1) @Max(1000)` | `random_int(1, 1000)` | 取区间内随机值 |
| `Long` | `random_long(1, 999999)` | |
| `Boolean` | `true` | 或 Pairwise 覆盖 [true, false] |
| `Enum` | `random_enum_value()` | 从 detector 枚举列表取 |
| `LocalDate @Past` | `today - random_days(1,365)` | |
| `LocalDate @Future` | `today + random_days(1,365)` | |
| `List<T> @Size(min=1,max=5)` | `[gen(T)] * random_int(1,5)` | |
| 嵌套 DTO | `gen_nested_dto()` | 最多 3 层递归生成 |
| `@NotNull UUID` | `${uuid}` | 变量池内置策略 |

### 4.2 变量池内置策略

```yaml
email:    "modeler+auto_${timestamp}_${rand4}@test.com"
username: "auto_user_${timestamp}"
name:     "Auto_Product_${timestamp}"
code:     "AUTO_${yyyyMMddHHmmss}_${rand4}"

# timestamp = ISO 8601 格式当前时间
# rand4 = 4 位随机数字
# uuid = 完整 UUID v4
```

### 4.3 敏感字段脱敏策略

| 字段 | 默认策略 | 说明 |
|------|---------|------|
| password | `"AutoPass123!"` | 固定强密码，跨场景复用 |
| phone | `"138" + random 8 digits` → `"13800001234"` | 段内固定 + 末位随机 |
| bankCard | `"6222" + random 12 digits` | 卡号固定前缀 + 末段随机 |
| idCard | 进入 `clarifications.md` 待确认 | 格式复杂，不自动生成 |
| realName | `"Auto测试用户"` | 固定通用名称 |
| email | timestamp 唯一化 email | 自动防止唯一索引冲突 |

---

## 5. cleanup 反向链生成

**规则**：prep 链的逆序——先删依赖最深的，再删被依赖的。

runner 按 `phase: cleanup` 标记识别，**在 main steps 全部执行完毕后**按逆序删除。cleanup step 不做 `assertions.status_code` 强校验（可能已被其他场景删除）。

---

## 6. 循环依赖处理

当 `resolve_dependencies(A)` 遇到 A→B→A 的循环时：

```
POST /api/payment/create
  FK: orderId → POST /api/order/submit
    FK: userId, productId → POST /api/user/register + POST /api/product/create
  ? register / create_product / submit_order / create_payment 线性化
```

**处理策略**（3 步）：
1. 递归停止并标记 `cyclic_dependency: true`
2. 进入 `clarifications.md` 待人工确认
3. scenario yaml 中 `prep: { cyclic_dependency: true }` 标注
4. runner 执行 SCC（强连通分量）检测，循环内接口按任一顺序尝试

---

## 7. prep/cleanup 字段 vs 主链路字段

| 字段 | prep | steps（主链路） | cleanup |
|------|------|----------------|---------|
| `request.body` | FK 字段由 detector 标记 `required=true` 时自动填充 `${...}` | | |
| `extract` | prep step 必须有 extract，主链路 step 可选 | | |
| `auth_ref` | auth 前置链自动追加 | 继承 auth_token | cleanup 继承（需要 auth 才能删） |
| `${timestamp}` | prep 唯一化标识 | | |

---

## 与 deduction-rules.md 的对应

| 本文件章节 | deduction-rules.md | 说明 |
|-----------|-------------------|------|
| §1 ODG 拓扑 | R1 | topological_order 驱动 steps 顺序 |
| §2 FK/ID 推断 | R2 | cross_table_deps → FK 链 prep |
| §3 param_flows + auth | R3, R5 | param_flows 变量注入 + auth 阶梯 |
| §4 请求体填充 | R14 | Evidence Contract 继承 |
| §5 cleanup 反向链 | — | 无对应，本文件独有 |
| §6 循环依赖 | — | 无对应，本文件独有 |
