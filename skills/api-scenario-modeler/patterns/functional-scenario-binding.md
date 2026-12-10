# Functional Scenario Binding — 功能场景 → API 组合规则

> 对应 modeler v6 的 `modeling_strategy=functional_binding`。
> 替代 `odg_topology` 的"全量拓扑驱动"，改为"业务场景描述驱动 + ODG 辅助校验"。

---

## 1. user_stories 输入格式

### 1.1 文件格式（YAML / JSON）

```yaml
# user_stories.yaml
version: "1.0"
stories:
  - id: US-ORDER-PAY
    title: "用户下单 → 支付 → 收货全流程"
    priority: P0
    actor: customer
    steps:
      - action: browse
        entity: product
        expectation: "看到商品列表"
        required: true
      - action: create
        entity: cart_item
        expectation: "购物车新增商品"
        required: true
      - action: create
        entity: order
        expectation: "订单创建成功，状态=PENDING_PAYMENT"
        required: true
      - action: update
        entity: order_payment
        expectation: "支付成功，订单状态=PAID"
        required: true
      - action: read
        entity: order_delivery
        expectation: "物流信息可查"
        required: false
    notes: "核心交易链路，需配合 auth_ref（register → login）"

  - id: US-COUPON-DEDUCT
    title: "优惠券抵扣下单"
    priority: P1
    actor: customer
    steps:
      - action: read
        entity: coupon
        expectation: "获取可用优惠券列表"
        required: true
      - action: create
        entity: order
        expectation: "下单时 couponId 自动抵扣"
        required: true
    notes: "coupon 是 order 的 param_flow FK"
```

### 1.2 内联列表格式（直接传 JSON array）

```json
[
  { "id": "US-DEMO", "title": "...", "steps": [...], "priority": "P0" }
]
```

---

## 2. action + entity → API 匹配算法（三层）

对每个 user_story 的每个 step，按以下优先级匹配 enriched_registry.interfaces[]：

### Layer 1：method + path 关键词直配（最精确）

| step.action | 映射 HTTP method |
|-------------|-----------------|
| create / submit / pay | POST |
| read / list / browse / query | GET |
| update / pay / cancel | PUT / PATCH |
| delete / remove / cancel | DELETE |
| upload | POST multipart |
| download | GET（binary） |

**entity 匹配**：interface 的 `entity` 字段或 path segment 中包含 entity 名（大小写不敏感）。

```
step: { action: "create", entity: "order" }
→ 匹配 POST /api/v1/orders  (entity=order, method=POST)
→ 匹配 POST /api/v1/order   (entity=order)
```

### Layer 2：annotation + DB 操作匹配（次精确）

当 Layer 1 无结果时，查 interface 的 `annotations[]` + `db_operations[]`：
- `@PostMapping` + `db_ops=["INSERT"]` + entity 名 → 匹配 create
- `@GetMapping` + `db_ops=[]` + entity 名 → 匹配 read
- `@PutMapping` + `db_ops=["UPDATE"]` + entity 名 → 匹配 update

### Layer 3：ODG 依赖链回退（兜底）

Layer 1+2 都无结果时：
1. 查 ODG 中与 entity 同表的邻居接口（`db_write` / `fk_reference` 边）
2. 按 action 意图猜测最近的邻居
3. 匹配失败 → 标记为 `clarifications.md` 待澄清项（Evidence Contract `inference`）

---

## 3. API 子集提取 + ODG 补齐

匹配完所有 steps 的 API 后，不是直接用——需要做两件事：

### 3.1 ODG 依赖链补齐

从 ODG 中提取匹配到的 API 的**前置依赖**：

```
story matched APIs: [A, B, C]
ODG 查找:
  A.dependencies = [D, E]     ← A 需要 D 和 E 先执行
  B.dependencies = [A, F]     ← B 依赖 A（已匹配）和 F
  C.dependencies = [B]        ← C 依赖 B（已匹配）

补齐后 API 序列: [D, E, A, F, B, C]
补齐标记: D, E, F 不是 story 指定的 → 标记为 prep steps
```

**补齐规则**：
- prep steps 不要求在 user_story 里列出（用户不知道内部依赖）
- prep steps 仍需要按 ODG 拓扑排序
- 如果补齐后引入了环 → 整个 story 进入 `clarifications.md`

### 3.2 param_flows 自动推断

对补齐后的每个 step，查 ODG 的 `param_flows` 边：

```
D → A: param_flow "token"   ← D 的 response extract.token → A 的 request auth.header
E → A: param_flow "cartId"  ← E 的 response extract.cartId → A 的 request body.cartId
A → B: param_flow "orderId" ← A 的 response extract.id → B 的 request path.orderId
```

functional 模式和 odg_topology 模式的 param_flows 推断逻辑**完全一致**——只是在"选哪些接口"和"用谁的拓扑"上不同。

---

## 4. 编排规则

### 4.1 步骤顺序

```
functional_binding:
  order = [prep steps (按 ODG 子拓扑)] ++ [story steps (按 user_story.steps 顺序)]
  注：story steps 内部顺序由 user_story 决定，ODG 只做校验不做重排
      如果 story steps 的顺序违反了 ODG 依赖（比如 B 在 A 前面但 A→B）→ 进入 clarifications

odg_topology:
  order = odg.topological_order（全量自动排序，用户不干预）
```

### 4.2 auth 阶梯注入

和 odg_topology 一致（R5 规则），但 functional 模式额外：
- 如果 user_story 的 actor 指定为 `unauthenticated` → 跳过 auth 注入
- 如果 actor 没指定 → 自动从 ODG 的 `auth_required` 推断是否需要 register/login

### 4.3 DB 断言

和 odg_topology 一致（R8 规则），step 执行 db 写操作后自动追加 db_asserts。

### 4.4 Breaking Change 感知

和 odg_topology 一致（R9 规则），读 diff_report.json。

---

## 5. 产出结构

### 5.1 目录

```
scenarios/
├── main/*.yaml              ← odg_topology 策略产出
├── pairwise/*.yaml          ← 共享产出（不区分策略）
├── functional/              ← 🆕 functional_binding 策略专属
│   ├── US-ORDER-PAY.yaml
│   ├── US-COUPON-DEDUCT.yaml
│   └── _story_index.yaml    ← 所有 story 的产出索引 + evidence 分布
└── negative/*.yaml          ← negmodel 产出（两种策略都注入）
```

### 5.2 functional scenario yaml 示例

```yaml
# scenarios/functional/US-ORDER-PAY.yaml
scenario:
  id: US-ORDER-PAY
  title: "用户下单 → 支付 → 收货全流程"
  strategy: functional_binding
  source_story: "user_stories.yaml#US-ORDER-PAY"
  priority: P0
  evidence_kind: plan
  bindings:                    # 🆕 只在 functional 策略产出的字段
    story_steps: 5              # user_story 原始 step 数
    prep_added: 3               # ODG 补齐的 prep steps 数
    unmatched_entities: []      # Layer 3 兜底仍未匹配的 entity（进入 clarifications）
    odg_cycle_detected: false

roles:
  - name: customer
    auth_ref: user_token        # R5 自动注入
    prep:
      - id: register_user       # ODG 补齐：A 依赖 register
        method: POST
        path: /api/v1/auth/register
        extract: { token: "$.data.accessToken" }
      - id: login_user          # ODG 补齐：auth_ref 来源
        method: POST
        path: /api/v1/auth/login
        extract: { user_token: "$.data.accessToken" }
    steps:
      # === user_story 指定的 steps（按 story 顺序） ===
      - id: browse_products     # story step #1: read product
        method: GET
        path: /api/v1/products
        assertions: { "$.code": 200 }

      - id: add_to_cart         # story step #2: create cart_item
        method: POST
        path: /api/v1/cart/items
        body: "{ productId: 123, quantity: 2 }"
        extract: { cartId: "$.data.id" }

      - id: create_order        # story step #3: create order
        method: POST
        path: /api/v1/orders
        headers: { Authorization: "Bearer ${user_token}" }
        body: "{ cartId: '${cartId}' }"
        extract: { orderId: "$.data.id" }
        db_asserts:             # R8 自动追加
          - table: orders
            query: "SELECT id FROM orders WHERE id = '${orderId}'"
            expect: exists

      - id: pay_order           # story step #4: update order_payment
        method: PUT
        path: /api/v1/orders/${orderId}/payment
        headers: { Authorization: "Bearer ${user_token}" }
        body: "{ paymentMethod: 'ALIPAY' }"
        assertions: { "$.data.status": "PAID" }

      # === ODG 补齐的 step（依赖链） ===
      - id: query_delivery      # story step #5: read order_delivery
        method: GET
        path: /api/v1/orders/${orderId}/delivery
        headers: { Authorization: "Bearer ${user_token}" }

    cleanup:
      - id: delete_order
        method: DELETE
        path: /api/v1/orders/${orderId}
        headers: { Authorization: "Bearer ${user_token}" }
```

---

## 6. 策略选择指南

| 场景 | 推荐策略 | 原因 |
|------|---------|------|
| 新项目首次建自动化 | `odg_topology` | 全量 ODG 覆盖，不漏 |
| 存量接口回归冒烟 | `odg_topology` | 拓扑排序已稳定 |
| 某条业务链路重点测 | `functional_binding` | 指定功能场景，只跑相关 API |
| 变更驱动回归 | `odg_topology` + `focus_apis` | 和 change_driven pipeline 配合 |
| 探索性测试（发现新场景） | `functional_binding` | 先写 user_stories ，让 modeler 匹配 |

---

## 7. 和 odg_topology 的边界

| 维度 | odg_topology | functional_binding |
|------|-------------|-------------------|
| API 选择 | ODG 全量拓扑驱动 | user_stories 指定 + ODG 补齐 |
| 步骤顺序 | ODG 自动拓扑排序 | user_story 顺序 + ODG 子拓扑校验 |
| param_flows | 全量 ODG 推断 | 补齐后 ODG 子拓扑推断 |
| auth 阶梯 | ODG auth_required 推断 | 同 + actor 指定可跳过 |
| DB 断言 | 全量写后追加 | 同 |
| Breaking | diff_report 全量感知 | 同 |
| Pairwise | ✅ 产出 | ❌ 只产出 functional/*.yaml |
| 待澄清项 | 全量覆盖缺口 | 未匹配 entity + ODG 环 + 顺序违反 |
