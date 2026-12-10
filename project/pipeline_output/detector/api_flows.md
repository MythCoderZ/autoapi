# 服务内业务流程链路图

- **项目**: `project\mid-test-app`
- **DB**: MySQL / `midtest`
- **接口总数**: 74
- **识别到候选流程链路**: 14 条

- **证据分布**: 字段级 5 / 表因果 9

> ⚠️ **准确性说明**: 下列链路由静态分析推断（同域/跨域表的写→读因果、前端 then/条件分支顺序、同实体字段级参数依赖），是“待人工确认的候选流程”，不等同于已确认的业务流程；只读→只读（如 list→export）不会被连成链路。

## 图例

| 颜色 | 含义 |
|------|------|
| 🔴 红色 | 主实体表 INSERT（创建） |
| 🟠 橙色 | 主实体表 UPDATE（更新） |
| 🟣 紫色 | 主实体表 DELETE（删除） |
| 🔵 蓝色 | READ（查询） |
| ⚪ 绿色 | 无 DB 追踪的中间步骤 |
| 虚线箭头 | 跨域写→读 / 字段级参数依赖 / 语义推断（低置信） |

> **串联依据**: 同一主实体表的写事件 → 读/改/删（INSERT/UPDATE/DELETE → READ/UPDATE/DELETE）；无共享表因果时，补充同域字段级参数依赖（前序产出字段 → 后继资源标识入参），不再使用 HTTP 方法排序推断。

## 全局视图

```mermaid
%% 服务内业务流程链路图
%% 按业务域分组，展示跨接口的业务调用顺序
flowchart TD

classDef domain fill:#e3f2fd,stroke:#1565c0,stroke-width:2px
classDef cross   fill:#fff9c4,stroke:#f9a825,stroke-width:2px,stroke-dasharray:5 3
classDef step    fill:#e8f5e9,stroke:#2e7d32,stroke-width:1px
classDef insert  fill:#ffcdd2,stroke:#c62828,stroke-width:2px
classDef update  fill:#fff3e0,stroke:#ef6c00,stroke-width:2px
classDef delete  fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px
classDef read    fill:#e1f5fe,stroke:#0277bd,stroke-width:1px

subgraph SG_AdminController_域["AdminController 域"]
API1["POST /api/admin/products&lt;br/&gt;AdminController"]
class API1 insert
API2["GET /api/admin/stats&lt;br/&gt;AdminController"]
class API2 read
API1 --> API2
API3["PUT /api/admin/products/{id}&lt;br/&gt;AdminController"]
class API3 insert
API4["DELETE /api/admin/products/{id}&lt;br/&gt;AdminController"]
class API4 delete
API3 --> API4
API1 -.->|字段依赖| API4
API5["POST /api/admin/refunds/{id}/review&lt;br/&gt;AdminController"]
class API5 insert
API6["GET /api/admin/refunds&lt;br/&gt;AdminController"]
class API6 read
API5 --> API6
API7["PUT /api/admin/users/{id}/role&lt;br/&gt;AdminController"]
class API7 insert
API7 --> API2
end

subgraph SG_CouponController_域["CouponController 域"]
API8["POST /api/coupons/{id}/claim&lt;br/&gt;CouponController"]
class API8 insert
API9["GET /api/coupons/mine&lt;br/&gt;CouponController"]
class API9 read
API8 --> API9
end

subgraph SG_OrderController_域["OrderController 域"]
API10["POST /api/orders&lt;br/&gt;OrderController"]
class API10 insert
API11["GET /api/orders/mine&lt;br/&gt;OrderController"]
class API11 read
API10 --> API11
API12["GET /api/orders/{id}&lt;br/&gt;OrderController"]
class API12 read
API10 -.->|字段依赖| API12
end

subgraph SG_AdminController_域___["AdminController 域 × OrderController 域"]
API13["GET /api/admin/orders&lt;br/&gt;AdminController"]
class API13 read
API10 -.->|跨表/跨域| API13
end

subgraph SG_AddressController_域["AddressController 域"]
API14["POST /api/addresses&lt;br/&gt;AddressController"]
class API14 insert
API15["GET /api/addresses&lt;br/&gt;AddressController"]
class API15 read
API14 --> API15
API16["DELETE /api/addresses/{id}&lt;br/&gt;AddressController"]
class API16 delete
API14 -.->|字段依赖| API16
end

subgraph SG_RefundController_域["RefundController 域"]
API17["POST /api/refunds&lt;br/&gt;RefundController"]
class API17 insert
API18["GET /api/refunds/mine&lt;br/&gt;RefundController"]
class API18 read
API17 --> API18
API19["GET /api/refunds/{id}&lt;br/&gt;RefundController"]
class API19 read
API17 -.->|字段依赖| API19
end

subgraph SG_UserController_域["UserController 域"]
API20["PUT /api/users/me&lt;br/&gt;UserController"]
class API20 insert
API21["GET /api/users/{id}&lt;br/&gt;UserController"]
class API21 read
API20 -.->|字段依赖| API21
end

```

## 业务域详细流程

### AddressController 域

共 2 条流程链路

#### 流程 1: address 流程

> 置信度: **高**；依据: 同域表 address 的写→读/改/删

| 步骤 | 方法 | 路径 | Controller | DB 操作 | 表 |
|------|------|------|------------|---------|----|
| 1 | `POST` | `/api/addresses` | AddressController | INSERT, READ | `address` |
| 2 | `GET` | `/api/addresses` | AddressController | READ | `address` |

> 📦 **业务操作对**：`api` 的两步关联操作
> **业务序列**：addresses(POST)api → addresses(GET)api
> ⚙️ HTTP [GET×1, POST×1]  DB [INSERT×1, READ×2]
> 🧩 串联依据：接口共享 DB 表 `address`

```mermaid
flowchart LR
Step1["POST /api/addresses"]
class Step1 insert
Step2["GET /api/addresses"]
class Step2 read
Step1 --> Step2

classDef insert fill:#ffcdd2,stroke:#c62828,stroke-width:2px
classDef update fill:#fff3e0,stroke:#ef6c00,stroke-width:2px
classDef delete fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px
classDef read fill:#e1f5fe,stroke:#0277bd,stroke-width:1px
```

> 🧩 推断依据: 接口共享表 `address`

#### 流程 2: api 参数依赖 ♻️ *生命周期对*

> 置信度: **低**；依据: 字段级参数匹配: POST /api/addresses@AddressController:39:id → DELETE /api/addresses/{id}@AddressController:52:id (exact; create→delete; in=param; lifecycle_pair)

| 步骤 | 方法 | 路径 | Controller | DB 操作 | 表 |
|------|------|------|------------|---------|----|
| 1 | `POST` | `/api/addresses` | AddressController | INSERT, READ | `address` |
| 2 | `DELETE` | `/api/addresses/{id}` | AddressController | DELETE | `address` |

> 📦 **业务操作对**：`api` 的两步关联操作
> **业务序列**：addresses(POST)api → (DELETE)api
> ⚙️ HTTP [DELETE×1, POST×1]  DB [DELETE×1, INSERT×1, READ×1]
> 🔗 串联依据：字段级参数依赖（前序接口产出字段 → 后继接口入参）

```mermaid
flowchart LR
Step1["POST /api/addresses"]
class Step1 insert
Step2["DELETE /api/addresses/{id}"]
class Step2 delete
Step1 -.->|字段依赖| Step2

classDef insert fill:#ffcdd2,stroke:#c62828,stroke-width:2px
classDef update fill:#fff3e0,stroke:#ef6c00,stroke-width:2px
classDef delete fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px
classDef read fill:#e1f5fe,stroke:#0277bd,stroke-width:1px
```

> 🔗 **推断依据**: 字段级参数依赖（同实体 producer 产出字段 → consumer 入参），与 analyzer ODG 的 param_match 使用同一套匹配规则
> ♻️ 该边属于「同一记录改/建完再删除」的生命周期对，不是典型业务先后，已降为低置信

### AdminController 域

共 5 条流程链路

#### 流程 1: product 流程

> 置信度: **高**；依据: 同域表 product 的写→读/改/删

| 步骤 | 方法 | 路径 | Controller | DB 操作 | 表 |
|------|------|------|------------|---------|----|
| 1 | `POST` | `/api/admin/products` | AdminController | INSERT | `product` |
| 2 | `GET` | `/api/admin/stats` | AdminController | READ | `orders, product, sys_user` |

> 📦 **业务操作对**：`api` 的两步关联操作
> **业务序列**：products(POST)api → stats(GET)api
> ⚙️ HTTP [GET×1, POST×1]  DB [INSERT×1, READ×3]
> 🧩 串联依据：接口共享 DB 表 `product`

```mermaid
flowchart LR
Step1["POST /api/admin/products"]
class Step1 insert
Step2["GET /api/admin/stats"]
class Step2 read
Step1 --> Step2

classDef insert fill:#ffcdd2,stroke:#c62828,stroke-width:2px
classDef update fill:#fff3e0,stroke:#ef6c00,stroke-width:2px
classDef delete fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px
classDef read fill:#e1f5fe,stroke:#0277bd,stroke-width:1px
```

> 🧩 推断依据: 接口共享表 `product`

#### 流程 2: product 流程

> 置信度: **高**；依据: 同域表 product 的写→读/改/删

| 步骤 | 方法 | 路径 | Controller | DB 操作 | 表 |
|------|------|------|------------|---------|----|
| 1 | `PUT` | `/api/admin/products/{id}` | AdminController | INSERT | `product` |
| 2 | `DELETE` | `/api/admin/products/{id}` | AdminController | DELETE | `product` |

> 📦 **业务操作对**：`api` 的两步关联操作
> **业务序列**：(PUT)api → (DELETE)api
> ⚙️ HTTP [DELETE×1, PUT×1]  DB [DELETE×1, INSERT×1]
> 🧩 串联依据：接口共享 DB 表 `product`

```mermaid
flowchart LR
Step1["PUT /api/admin/products/{id}"]
class Step1 insert
Step2["DELETE /api/admin/products/{id}"]
class Step2 delete
Step1 --> Step2

classDef insert fill:#ffcdd2,stroke:#c62828,stroke-width:2px
classDef update fill:#fff3e0,stroke:#ef6c00,stroke-width:2px
classDef delete fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px
classDef read fill:#e1f5fe,stroke:#0277bd,stroke-width:1px
```

> 🧩 推断依据: 接口共享表 `product`

#### 流程 3: api 参数依赖 ♻️ *生命周期对*

> 置信度: **低**；依据: 字段级参数匹配: POST /api/admin/products@AdminController:72:id → DELETE /api/admin/products/{id}@AdminController:83:id (exact; create→delete; in=param; lifecycle_pair)

| 步骤 | 方法 | 路径 | Controller | DB 操作 | 表 |
|------|------|------|------------|---------|----|
| 1 | `POST` | `/api/admin/products` | AdminController | INSERT | `product` |
| 2 | `DELETE` | `/api/admin/products/{id}` | AdminController | DELETE | `product` |

> 📦 **业务操作对**：`api` 的两步关联操作
> **业务序列**：products(POST)api → (DELETE)api
> ⚙️ HTTP [DELETE×1, POST×1]  DB [DELETE×1, INSERT×1]
> 🔗 串联依据：字段级参数依赖（前序接口产出字段 → 后继接口入参）

```mermaid
flowchart LR
Step1["POST /api/admin/products"]
class Step1 insert
Step2["DELETE /api/admin/products/{id}"]
class Step2 delete
Step1 -.->|字段依赖| Step2

classDef insert fill:#ffcdd2,stroke:#c62828,stroke-width:2px
classDef update fill:#fff3e0,stroke:#ef6c00,stroke-width:2px
classDef delete fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px
classDef read fill:#e1f5fe,stroke:#0277bd,stroke-width:1px
```

> 🔗 **推断依据**: 字段级参数依赖（同实体 producer 产出字段 → consumer 入参），与 analyzer ODG 的 param_match 使用同一套匹配规则
> ♻️ 该边属于「同一记录改/建完再删除」的生命周期对，不是典型业务先后，已降为低置信

#### 流程 4: refunds 流程

> 置信度: **高**；依据: 同域表 refunds 的写→读/改/删

| 步骤 | 方法 | 路径 | Controller | DB 操作 | 表 |
|------|------|------|------------|---------|----|
| 1 | `POST` | `/api/admin/refunds/{id}/review` | AdminController | INSERT, READ | `refunds` |
| 2 | `GET` | `/api/admin/refunds` | AdminController | READ | `refunds` |

> 📦 **业务操作对**：`api` 的两步关联操作
> **业务操作**：退款api + 退款api
> ⚙️ HTTP [GET×1, POST×1]  DB [INSERT×1, READ×2]
> 🧩 串联依据：接口共享 DB 表 `refunds`

```mermaid
flowchart LR
Step1["POST /api/admin/refunds/{id}/review"]
class Step1 insert
Step2["GET /api/admin/refunds"]
class Step2 read
Step1 --> Step2

classDef insert fill:#ffcdd2,stroke:#c62828,stroke-width:2px
classDef update fill:#fff3e0,stroke:#ef6c00,stroke-width:2px
classDef delete fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px
classDef read fill:#e1f5fe,stroke:#0277bd,stroke-width:1px
```

> 🧩 推断依据: 接口共享表 `refunds`

#### 流程 5: sys/user 流程

> 置信度: **中**；依据: 同域表 sys_user 的写→读/改/删

| 步骤 | 方法 | 路径 | Controller | DB 操作 | 表 |
|------|------|------|------------|---------|----|
| 1 | `PUT` | `/api/admin/users/{id}/role` | AdminController | INSERT | `sys_user` |
| 2 | `GET` | `/api/admin/stats` | AdminController | READ | `orders, product, sys_user` |

> 📦 **业务操作对**：`api` 的两步关联操作
> **业务序列**：role(PUT)api → stats(GET)api
> ⚙️ HTTP [GET×1, PUT×1]  DB [INSERT×1, READ×3]
> 🧩 串联依据：接口共享 DB 表 `sys_user`

```mermaid
flowchart LR
Step1["PUT /api/admin/users/{id}/role"]
class Step1 insert
Step2["GET /api/admin/stats"]
class Step2 read
Step1 --> Step2

classDef insert fill:#ffcdd2,stroke:#c62828,stroke-width:2px
classDef update fill:#fff3e0,stroke:#ef6c00,stroke-width:2px
classDef delete fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px
classDef read fill:#e1f5fe,stroke:#0277bd,stroke-width:1px
```

> 🧩 推断依据: 接口共享表 `sys_user`

### AdminController 域 × OrderController 域

共 1 条流程链路

#### 流程 1: OrderController → AdminController (orders) 🔗 *跨域*

> 置信度: **中**；依据: 共享表 orders 的写→读

| 步骤 | 方法 | 路径 | Controller | DB 操作 | 表 |
|------|------|------|------------|---------|----|
| 1 | `POST` | `/api/orders` | OrderController | INSERT, READ | `order_item, orders` |
| 2 | `GET` | `/api/admin/orders` | AdminController | READ | `orders` |

> 🔗 **跨域业务链路**：从 `OrderController 域` 流转到 `AdminController 域`
> **业务序列**：orders(POST)api → orders(GET)api
> ⚙️ HTTP [GET×1, POST×1]  DB [INSERT×2, READ×2]
> 🧩 串联依据：接口共享 DB 表 `orders`

```mermaid
flowchart LR
Step1["POST /api/orders"]
class Step1 insert
Step2["GET /api/admin/orders"]
class Step2 read
Step1 -.->|跨域| Step2

classDef insert fill:#ffcdd2,stroke:#c62828,stroke-width:2px
classDef update fill:#fff3e0,stroke:#ef6c00,stroke-width:2px
classDef delete fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px
classDef read fill:#e1f5fe,stroke:#0277bd,stroke-width:1px
```

> 🧩 推断依据: 接口共享表 `orders`

### CouponController 域

共 1 条流程链路

#### 流程 1: coupon 流程

> 置信度: **中**；依据: 同域表 coupon 的写→读/改/删

| 步骤 | 方法 | 路径 | Controller | DB 操作 | 表 |
|------|------|------|------------|---------|----|
| 1 | `POST` | `/api/coupons/{id}/claim` | CouponController | INSERT, READ | `coupon, user_coupon` |
| 2 | `GET` | `/api/coupons/mine` | CouponController | READ | `coupon, user_coupon` |

> 📦 **业务操作对**：`api` 的两步关联操作
> **业务序列**：claim(POST)api → mine(GET)api
> ⚙️ HTTP [GET×1, POST×1]  DB [INSERT×1, READ×4]
> 🧩 串联依据：接口共享 DB 表 `coupon`

```mermaid
flowchart LR
Step1["POST /api/coupons/{id}/claim"]
class Step1 insert
Step2["GET /api/coupons/mine"]
class Step2 read
Step1 --> Step2

classDef insert fill:#ffcdd2,stroke:#c62828,stroke-width:2px
classDef update fill:#fff3e0,stroke:#ef6c00,stroke-width:2px
classDef delete fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px
classDef read fill:#e1f5fe,stroke:#0277bd,stroke-width:1px
```

> 🧩 推断依据: 接口共享表 `coupon`

### OrderController 域

共 2 条流程链路

#### 流程 1: orders 流程

> 置信度: **高**；依据: 同域表 orders 的写→读/改/删

| 步骤 | 方法 | 路径 | Controller | DB 操作 | 表 |
|------|------|------|------------|---------|----|
| 1 | `POST` | `/api/orders` | OrderController | INSERT, READ | `order_item, orders` |
| 2 | `GET` | `/api/orders/mine` | OrderController | READ | `orders` |

> 📦 **业务操作对**：`api` 的两步关联操作
> **业务序列**：orders(POST)api → mine(GET)api
> ⚙️ HTTP [GET×1, POST×1]  DB [INSERT×2, READ×2]
> 🧩 串联依据：接口共享 DB 表 `orders`

```mermaid
flowchart LR
Step1["POST /api/orders"]
class Step1 insert
Step2["GET /api/orders/mine"]
class Step2 read
Step1 --> Step2

classDef insert fill:#ffcdd2,stroke:#c62828,stroke-width:2px
classDef update fill:#fff3e0,stroke:#ef6c00,stroke-width:2px
classDef delete fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px
classDef read fill:#e1f5fe,stroke:#0277bd,stroke-width:1px
```

> 🧩 推断依据: 接口共享表 `orders`

#### 流程 2: api 参数依赖

> 置信度: **高**；依据: 字段级参数匹配: POST /api/orders@OrderController:37:id → GET /api/orders/{id}@OrderController:53:id (exact; create→read; in=param)

| 步骤 | 方法 | 路径 | Controller | DB 操作 | 表 |
|------|------|------|------------|---------|----|
| 1 | `POST` | `/api/orders` | OrderController | INSERT, READ | `order_item, orders` |
| 2 | `GET` | `/api/orders/{id}` | OrderController | READ | `orders` |

> 📦 **业务操作对**：`api` 的两步关联操作
> **业务序列**：orders(POST)api → (GET)api
> ⚙️ HTTP [GET×1, POST×1]  DB [INSERT×2, READ×2]
> 🔗 串联依据：字段级参数依赖（前序接口产出字段 → 后继接口入参）

```mermaid
flowchart LR
Step1["POST /api/orders"]
class Step1 insert
Step2["GET /api/orders/{id}"]
class Step2 read
Step1 -.->|字段依赖| Step2

classDef insert fill:#ffcdd2,stroke:#c62828,stroke-width:2px
classDef update fill:#fff3e0,stroke:#ef6c00,stroke-width:2px
classDef delete fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px
classDef read fill:#e1f5fe,stroke:#0277bd,stroke-width:1px
```

> 🔗 **推断依据**: 字段级参数依赖（同实体 producer 产出字段 → consumer 入参），与 analyzer ODG 的 param_match 使用同一套匹配规则

### RefundController 域

共 2 条流程链路

#### 流程 1: refunds 流程

> 置信度: **高**；依据: 同域表 refunds 的写→读/改/删

| 步骤 | 方法 | 路径 | Controller | DB 操作 | 表 |
|------|------|------|------------|---------|----|
| 1 | `POST` | `/api/refunds` | RefundController | INSERT, READ | `orders, refunds` |
| 2 | `GET` | `/api/refunds/mine` | RefundController | READ | `refunds` |

> 📦 **业务操作对**：`api` 的两步关联操作
> **业务操作**：退款api + 退款api
> ⚙️ HTTP [GET×1, POST×1]  DB [INSERT×1, READ×3]
> 🧩 串联依据：接口共享 DB 表 `refunds`

```mermaid
flowchart LR
Step1["POST /api/refunds"]
class Step1 insert
Step2["GET /api/refunds/mine"]
class Step2 read
Step1 --> Step2

classDef insert fill:#ffcdd2,stroke:#c62828,stroke-width:2px
classDef update fill:#fff3e0,stroke:#ef6c00,stroke-width:2px
classDef delete fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px
classDef read fill:#e1f5fe,stroke:#0277bd,stroke-width:1px
```

> 🧩 推断依据: 接口共享表 `refunds`

#### 流程 2: api 参数依赖 ♻️ *生命周期对*

> 置信度: **低**；依据: 字段级参数匹配: POST /api/refunds@RefundController:35:id → GET /api/refunds/{id}@RefundController:49:id (exact; create→read; in=param; lifecycle_pair)

| 步骤 | 方法 | 路径 | Controller | DB 操作 | 表 |
|------|------|------|------------|---------|----|
| 1 | `POST` | `/api/refunds` | RefundController | INSERT, READ | `orders, refunds` |
| 2 | `GET` | `/api/refunds/{id}` | RefundController | READ | `refunds` |

> 📦 **业务操作对**：`api` 的两步关联操作
> **业务操作**：退款api + 退款api
> ⚙️ HTTP [GET×1, POST×1]  DB [INSERT×1, READ×3]
> 🔗 串联依据：字段级参数依赖（前序接口产出字段 → 后继接口入参）

```mermaid
flowchart LR
Step1["POST /api/refunds"]
class Step1 insert
Step2["GET /api/refunds/{id}"]
class Step2 read
Step1 -.->|字段依赖| Step2

classDef insert fill:#ffcdd2,stroke:#c62828,stroke-width:2px
classDef update fill:#fff3e0,stroke:#ef6c00,stroke-width:2px
classDef delete fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px
classDef read fill:#e1f5fe,stroke:#0277bd,stroke-width:1px
```

> 🔗 **推断依据**: 字段级参数依赖（同实体 producer 产出字段 → consumer 入参），与 analyzer ODG 的 param_match 使用同一套匹配规则
> ♻️ 该边属于「同一记录改/建完再删除」的生命周期对，不是典型业务先后，已降为低置信

### UserController 域

共 1 条流程链路

#### 流程 1: api 参数依赖

> 置信度: **高**；依据: 字段级参数匹配: PUT /api/users/me@UserController:36:id → GET /api/users/{id}@UserController:42:id (exact; create→read; in=param)

| 步骤 | 方法 | 路径 | Controller | DB 操作 | 表 |
|------|------|------|------------|---------|----|
| 1 | `PUT` | `/api/users/me` | UserController | INSERT | `sys_user` |
| 2 | `GET` | `/api/users/{id}` | UserController | READ | `users` |

> 📦 **业务操作对**：`api` 的两步关联操作
> **业务序列**：me(PUT)api → (GET)api
> ⚙️ HTTP [GET×1, PUT×1]  DB [INSERT×1, READ×1]
> 🔗 串联依据：字段级参数依赖（前序接口产出字段 → 后继接口入参）

```mermaid
flowchart LR
Step1["PUT /api/users/me"]
class Step1 insert
Step2["GET /api/users/{id}"]
class Step2 read
Step1 -.->|字段依赖| Step2

classDef insert fill:#ffcdd2,stroke:#c62828,stroke-width:2px
classDef update fill:#fff3e0,stroke:#ef6c00,stroke-width:2px
classDef delete fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px
classDef read fill:#e1f5fe,stroke:#0277bd,stroke-width:1px
```

> 🔗 **推断依据**: 字段级参数依赖（同实体 producer 产出字段 → consumer 入参），与 analyzer ODG 的 param_match 使用同一套匹配规则
