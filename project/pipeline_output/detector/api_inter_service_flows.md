# API 调用流程图

- **项目**: project\mid-test-app
- **DB**: MySQL / `midtest`
- **接口总数**: 74
- **Controller 数**: 9
- **表数**: 16

## 图例

| 节点类型 | 颜色 | 含义 |
|---------|------|------|
| HTTP | 🔵 蓝色 | 接口入口（方法 + 路径） |
| Controller | 🟠 橙色 | Spring MVC Controller |
| Service | 🟢 绿色 | 业务服务层 |
| Mapper | 🩷 粉色 | MyBatis / JPA 数据访问层 |
| DB 表 | 🟣 紫色圆柱 | 数据库表 + 操作类型 |
| 虚线箭头 | — - — | 静态分析推断（可信度低） |
| 粗等号箭头 | ═══ | 从入参 Entity 推断 |
| 灰色虚线 | — - — | 无 DB 操作（静态方法/第三方 API） |

## AddressController

### GET `/api/addresses`
- **Controller**: `AddressController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `address` **[READ]** (AST 追踪)
    - `AddressController.list → AddressService.list → AddressRepository.findByUserIdOrderByIdDesc → address[READ]`

```mermaid
flowchart LR
N42HTTP["GET /api/addresses"]
N43CTRL["AddressController"]
N42HTTP --> N43CTRL
N44SVC["AddressService.list"]
N45MAP["AddressRepository.findByUserIdOrderByIdDesc"]
N43CTRL --> N44SVC
N44SVC --> N45MAP
N46DB[("address [READ]")]
N45MAP --> N46DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N42HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N43CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N44SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N45MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N46DB db
```

### POST `/api/addresses`
- **Controller**: `AddressController`
- **鉴权**: ✅ 需要
- **DB 操作**: 2 个表
  - `address` **[INSERT]** (AST 追踪)
    - `AddressController.create → AddressService.create → AddressRepository.save → address[INSERT]`
  - `address` **[READ]** (AST 追踪)
    - `AddressController.create → AddressService.create → AddressRepository.countByUserId → address[READ]`

```mermaid
flowchart LR
N47HTTP["POST /api/addresses"]
N48CTRL["AddressController"]
N47HTTP --> N48CTRL
N49SVC["AddressService.create"]
N50MAP["AddressRepository.save"]
N48CTRL --> N49SVC
N49SVC --> N50MAP
N51DB[("address [INSERT]")]
N50MAP --> N51DB
N52DB[("address [READ]")]
N50MAP --> N52DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N47HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N48CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N49SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N50MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N51DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N52DB db
```

### PUT `/api/addresses/{id}`
- **Controller**: `AddressController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `address` **[INSERT]** (AST 追踪)
    - `AddressController.update → AddressService.update → AddressRepository.save → address[INSERT]`

```mermaid
flowchart LR
N53HTTP["PUT /api/addresses/{id}"]
N54CTRL["AddressController"]
N53HTTP --> N54CTRL
N55SVC["AddressService.update"]
N56MAP["AddressRepository.save"]
N54CTRL --> N55SVC
N55SVC --> N56MAP
N57DB[("address [INSERT]")]
N56MAP --> N57DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N53HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N54CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N55SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N56MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N57DB db
```

### DELETE `/api/addresses/{id}`
- **Controller**: `AddressController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `address` **[DELETE]** (AST 追踪)
    - `AddressController.delete → AddressService.delete → AddressRepository.delete → address[DELETE]`

```mermaid
flowchart LR
N58HTTP["DELETE /api/addresses/{id}"]
N59CTRL["AddressController"]
N58HTTP --> N59CTRL
N60SVC["AddressService.delete"]
N61MAP["AddressRepository.delete"]
N59CTRL --> N60SVC
N60SVC --> N61MAP
N62DB[("address [DELETE]")]
N61MAP --> N62DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N58HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N59CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N60SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N61MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N62DB db
```

### GET `/api/addresses`
- **Controller**: `AddressController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `address` **[READ]** (AST 追踪)
    - `AddressController.list → AddressService.list → AddressRepository.findByUserIdOrderByIdDesc → address[READ]`

```mermaid
flowchart LR
N63HTTP["GET /api/addresses"]
N64CTRL["AddressController"]
N63HTTP --> N64CTRL
N65SVC["AddressService.list"]
N66MAP["AddressRepository.findByUserIdOrderByIdDesc"]
N64CTRL --> N65SVC
N65SVC --> N66MAP
N67DB[("address [READ]")]
N66MAP --> N67DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N63HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N64CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N65SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N66MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N67DB db
```

### POST `/api/addresses`
- **Controller**: `AddressController`
- **鉴权**: ✅ 需要
- **DB 操作**: 2 个表
  - `address` **[INSERT]** (AST 追踪)
    - `AddressController.create → AddressService.create → AddressRepository.save → address[INSERT]`
  - `address` **[READ]** (AST 追踪)
    - `AddressController.create → AddressService.create → AddressRepository.countByUserId → address[READ]`

```mermaid
flowchart LR
N68HTTP["POST /api/addresses"]
N69CTRL["AddressController"]
N68HTTP --> N69CTRL
N70SVC["AddressService.create"]
N71MAP["AddressRepository.save"]
N69CTRL --> N70SVC
N70SVC --> N71MAP
N72DB[("address [INSERT]")]
N71MAP --> N72DB
N73DB[("address [READ]")]
N71MAP --> N73DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N68HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N69CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N70SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N71MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N72DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N73DB db
```

### PUT `/api/addresses/{id}`
- **Controller**: `AddressController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `address` **[INSERT]** (AST 追踪)
    - `AddressController.update → AddressService.update → AddressRepository.save → address[INSERT]`

```mermaid
flowchart LR
N74HTTP["PUT /api/addresses/{id}"]
N75CTRL["AddressController"]
N74HTTP --> N75CTRL
N76SVC["AddressService.update"]
N77MAP["AddressRepository.save"]
N75CTRL --> N76SVC
N76SVC --> N77MAP
N78DB[("address [INSERT]")]
N77MAP --> N78DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N74HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N75CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N76SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N77MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N78DB db
```

### DELETE `/api/addresses/{id}`
- **Controller**: `AddressController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `address` **[DELETE]** (AST 追踪)
    - `AddressController.delete → AddressService.delete → AddressRepository.delete → address[DELETE]`

```mermaid
flowchart LR
N79HTTP["DELETE /api/addresses/{id}"]
N80CTRL["AddressController"]
N79HTTP --> N80CTRL
N81SVC["AddressService.delete"]
N82MAP["AddressRepository.delete"]
N80CTRL --> N81SVC
N81SVC --> N82MAP
N83DB[("address [DELETE]")]
N82MAP --> N83DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N79HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N80CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N81SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N82MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N83DB db
```

## AdminController

### GET `/api/admin/users`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `sys_user` **[READ]** (AST 追踪)
    - `AdminController.listUsers → UserService.listUsers → SysUserRepository.findByUsernameContainingIgnoreCaseOrNicknameContainingIgnoreCase → sys_user[READ]`

```mermaid
flowchart LR
N190HTTP["GET /api/admin/users"]
N191CTRL["AdminController"]
N190HTTP --> N191CTRL
N192SVC["UserService.listUsers"]
N193MAP["SysUserRepository.findByUsernameContainingIgnoreCaseOrNicknameContainingIgnoreCase"]
N191CTRL --> N192SVC
N192SVC --> N193MAP
N194DB[("sys_user [READ]")]
N193MAP --> N194DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N190HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N191CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N192SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N193MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N194DB db
```

### PUT `/api/admin/users/{id}/role`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `sys_user` **[INSERT]** (AST 追踪)
    - `AdminController.updateRole → UserService.updateRole → SysUserRepository.save → sys_user[INSERT]`

```mermaid
flowchart LR
N195HTTP["PUT /api/admin/users/{id}/role"]
N196CTRL["AdminController"]
N195HTTP --> N196CTRL
N197SVC["UserService.updateRole"]
N198MAP["SysUserRepository.save"]
N196CTRL --> N197SVC
N197SVC --> N198MAP
N199DB[("sys_user [INSERT]")]
N198MAP --> N199DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N195HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N196CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N197SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N198MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N199DB db
```

### POST `/api/admin/products`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `product` **[INSERT]** (AST 追踪)
    - `AdminController.createProduct → ProductService.create → ProductRepository.save → product[INSERT]`

```mermaid
flowchart LR
N200HTTP["POST /api/admin/products"]
N201CTRL["AdminController"]
N200HTTP --> N201CTRL
N202SVC["ProductService.create"]
N203MAP["ProductRepository.save"]
N201CTRL --> N202SVC
N202SVC --> N203MAP
N204DB[("product [INSERT]")]
N203MAP --> N204DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N200HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N201CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N202SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N203MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N204DB db
```

### PUT `/api/admin/products/{id}`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `product` **[INSERT]** (AST 追踪)
    - `AdminController.updateProduct → ProductService.update → ProductRepository.save → product[INSERT]`

```mermaid
flowchart LR
N205HTTP["PUT /api/admin/products/{id}"]
N206CTRL["AdminController"]
N205HTTP --> N206CTRL
N207SVC["ProductService.update"]
N208MAP["ProductRepository.save"]
N206CTRL --> N207SVC
N207SVC --> N208MAP
N209DB[("product [INSERT]")]
N208MAP --> N209DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N205HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N206CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N207SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N208MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N209DB db
```

### DELETE `/api/admin/products/{id}`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `product` **[DELETE]** (AST 追踪)
    - `AdminController.deleteProduct → ProductService.delete → ProductRepository.delete → product[DELETE]`

```mermaid
flowchart LR
N210HTTP["DELETE /api/admin/products/{id}"]
N211CTRL["AdminController"]
N210HTTP --> N211CTRL
N212SVC["ProductService.delete"]
N213MAP["ProductRepository.delete"]
N211CTRL --> N212SVC
N212SVC --> N213MAP
N214DB[("product [DELETE]")]
N213MAP --> N214DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N210HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N211CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N212SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N213MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N214DB db
```

### GET `/api/admin/orders`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `orders` **[READ]** (AST 追踪)
    - `AdminController.listOrders → OrderService.listAll → OrderRepository.findByStatus → orders[READ]`

```mermaid
flowchart LR
N215HTTP["GET /api/admin/orders"]
N216CTRL["AdminController"]
N215HTTP --> N216CTRL
N217SVC["OrderService.listAll"]
N218MAP["OrderRepository.findByStatus"]
N216CTRL --> N217SVC
N217SVC --> N218MAP
N219DB[("orders [READ]")]
N218MAP --> N219DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N215HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N216CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N217SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N218MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N219DB db
```

### GET `/api/admin/refunds`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `refunds` **[READ]** (AST 追踪)
    - `AdminController.listRefunds → RefundService.listAll → RefundRepository.findByStatus → refunds[READ]`

```mermaid
flowchart LR
N220HTTP["GET /api/admin/refunds"]
N221CTRL["AdminController"]
N220HTTP --> N221CTRL
N222SVC["RefundService.listAll"]
N223MAP["RefundRepository.findByStatus"]
N221CTRL --> N222SVC
N222SVC --> N223MAP
N224DB[("refunds [READ]")]
N223MAP --> N224DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N220HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N221CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N222SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N223MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N224DB db
```

### POST `/api/admin/refunds/{id}/review`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 2 个表
  - `refunds` **[INSERT]** (AST 追踪)
    - `AdminController.reviewRefund → RefundService.review → RefundRepository.save → refunds[INSERT]`
  - `refunds` **[READ]** (AST 追踪)
    - `AdminController.reviewRefund → RefundService.review → RefundRepository.findById → refunds[READ]`

```mermaid
flowchart LR
N225HTTP["POST /api/admin/refunds/{id}/review"]
N226CTRL["AdminController"]
N225HTTP --> N226CTRL
N227SVC["RefundService.review"]
N228MAP["RefundRepository.save"]
N226CTRL --> N227SVC
N227SVC --> N228MAP
N229DB[("refunds [INSERT]")]
N228MAP --> N229DB
N230DB[("refunds [READ]")]
N228MAP --> N230DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N225HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N226CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N227SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N228MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N229DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N230DB db
```

### GET `/api/admin/stats`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 3 个表
  - `sys_user` **[READ]** (AST 追踪)
    - `AdminController.stats → StatsService.stats → SysUserRepository.count → sys_user[READ]`
  - `product` **[READ]** (AST 追踪)
    - `AdminController.stats → StatsService.stats → ProductRepository.count → product[READ]`
  - `orders` **[READ]** (AST 追踪)
    - `AdminController.stats → StatsService.stats → OrderRepository.count → orders[READ]`

```mermaid
flowchart LR
N231HTTP["GET /api/admin/stats"]
N232CTRL["AdminController"]
N231HTTP --> N232CTRL
N233SVC["StatsService.stats"]
N234MAP["SysUserRepository.count"]
N235MAP["ProductRepository.count"]
N236MAP["OrderRepository.count"]
N232CTRL --> N233SVC
N233SVC --> N234MAP
N234MAP --> N235MAP
N235MAP --> N236MAP
N237DB[("sys_user [READ]")]
N236MAP --> N237DB
N238DB[("product [READ]")]
N236MAP --> N238DB
N239DB[("orders [READ]")]
N236MAP --> N239DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N231HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N232CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N233SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N234MAP map
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N235MAP map
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N236MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N237DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N238DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N239DB db
```

### DELETE `/api/admin/cache`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 无（静态方法 / 第三方 API / 文件上传下载）

```mermaid
flowchart LR
N240HTTP["DELETE /api/admin/cache"]
N241CTRL["AdminController"]
N240HTTP --> N241CTRL
N242STATIC[/静态方法/第三方 API/]
N241CTRL -.-> N242STATIC
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N240HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N241CTRL ctrl
classDef static fill:#fafafa,stroke:#9e9e9e,color:#424242,stroke-width:1px,stroke-dasharray:5 5
class N242STATIC static
```

### GET `/api/admin/users`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `sys_user` **[READ]** (AST 追踪)
    - `AdminController.listUsers → UserService.listUsers → SysUserRepository.findByUsernameContainingIgnoreCaseOrNicknameContainingIgnoreCase → sys_user[READ]`

```mermaid
flowchart LR
N243HTTP["GET /api/admin/users"]
N244CTRL["AdminController"]
N243HTTP --> N244CTRL
N245SVC["UserService.listUsers"]
N246MAP["SysUserRepository.findByUsernameContainingIgnoreCaseOrNicknameContainingIgnoreCase"]
N244CTRL --> N245SVC
N245SVC --> N246MAP
N247DB[("sys_user [READ]")]
N246MAP --> N247DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N243HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N244CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N245SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N246MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N247DB db
```

### PUT `/api/admin/users/{id}/role`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `sys_user` **[INSERT]** (AST 追踪)
    - `AdminController.updateRole → UserService.updateRole → SysUserRepository.save → sys_user[INSERT]`

```mermaid
flowchart LR
N248HTTP["PUT /api/admin/users/{id}/role"]
N249CTRL["AdminController"]
N248HTTP --> N249CTRL
N250SVC["UserService.updateRole"]
N251MAP["SysUserRepository.save"]
N249CTRL --> N250SVC
N250SVC --> N251MAP
N252DB[("sys_user [INSERT]")]
N251MAP --> N252DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N248HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N249CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N250SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N251MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N252DB db
```

### POST `/api/admin/products`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `product` **[INSERT]** (AST 追踪)
    - `AdminController.createProduct → ProductService.create → ProductRepository.save → product[INSERT]`

```mermaid
flowchart LR
N253HTTP["POST /api/admin/products"]
N254CTRL["AdminController"]
N253HTTP --> N254CTRL
N255SVC["ProductService.create"]
N256MAP["ProductRepository.save"]
N254CTRL --> N255SVC
N255SVC --> N256MAP
N257DB[("product [INSERT]")]
N256MAP --> N257DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N253HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N254CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N255SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N256MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N257DB db
```

### PUT `/api/admin/products/{id}`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `product` **[INSERT]** (AST 追踪)
    - `AdminController.updateProduct → ProductService.update → ProductRepository.save → product[INSERT]`

```mermaid
flowchart LR
N258HTTP["PUT /api/admin/products/{id}"]
N259CTRL["AdminController"]
N258HTTP --> N259CTRL
N260SVC["ProductService.update"]
N261MAP["ProductRepository.save"]
N259CTRL --> N260SVC
N260SVC --> N261MAP
N262DB[("product [INSERT]")]
N261MAP --> N262DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N258HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N259CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N260SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N261MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N262DB db
```

### DELETE `/api/admin/products/{id}`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `product` **[DELETE]** (AST 追踪)
    - `AdminController.deleteProduct → ProductService.delete → ProductRepository.delete → product[DELETE]`

```mermaid
flowchart LR
N263HTTP["DELETE /api/admin/products/{id}"]
N264CTRL["AdminController"]
N263HTTP --> N264CTRL
N265SVC["ProductService.delete"]
N266MAP["ProductRepository.delete"]
N264CTRL --> N265SVC
N265SVC --> N266MAP
N267DB[("product [DELETE]")]
N266MAP --> N267DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N263HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N264CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N265SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N266MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N267DB db
```

### GET `/api/admin/orders`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `orders` **[READ]** (AST 追踪)
    - `AdminController.listOrders → OrderService.listAll → OrderRepository.findByStatus → orders[READ]`

```mermaid
flowchart LR
N268HTTP["GET /api/admin/orders"]
N269CTRL["AdminController"]
N268HTTP --> N269CTRL
N270SVC["OrderService.listAll"]
N271MAP["OrderRepository.findByStatus"]
N269CTRL --> N270SVC
N270SVC --> N271MAP
N272DB[("orders [READ]")]
N271MAP --> N272DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N268HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N269CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N270SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N271MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N272DB db
```

### GET `/api/admin/refunds`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `refunds` **[READ]** (AST 追踪)
    - `AdminController.listRefunds → RefundService.listAll → RefundRepository.findByStatus → refunds[READ]`

```mermaid
flowchart LR
N273HTTP["GET /api/admin/refunds"]
N274CTRL["AdminController"]
N273HTTP --> N274CTRL
N275SVC["RefundService.listAll"]
N276MAP["RefundRepository.findByStatus"]
N274CTRL --> N275SVC
N275SVC --> N276MAP
N277DB[("refunds [READ]")]
N276MAP --> N277DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N273HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N274CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N275SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N276MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N277DB db
```

### POST `/api/admin/refunds/{id}/review`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 2 个表
  - `refunds` **[INSERT]** (AST 追踪)
    - `AdminController.reviewRefund → RefundService.review → RefundRepository.save → refunds[INSERT]`
  - `refunds` **[READ]** (AST 追踪)
    - `AdminController.reviewRefund → RefundService.review → RefundRepository.findById → refunds[READ]`

```mermaid
flowchart LR
N278HTTP["POST /api/admin/refunds/{id}/review"]
N279CTRL["AdminController"]
N278HTTP --> N279CTRL
N280SVC["RefundService.review"]
N281MAP["RefundRepository.save"]
N279CTRL --> N280SVC
N280SVC --> N281MAP
N282DB[("refunds [INSERT]")]
N281MAP --> N282DB
N283DB[("refunds [READ]")]
N281MAP --> N283DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N278HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N279CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N280SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N281MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N282DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N283DB db
```

### GET `/api/admin/stats`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 3 个表
  - `sys_user` **[READ]** (AST 追踪)
    - `AdminController.stats → StatsService.stats → SysUserRepository.count → sys_user[READ]`
  - `product` **[READ]** (AST 追踪)
    - `AdminController.stats → StatsService.stats → ProductRepository.count → product[READ]`
  - `orders` **[READ]** (AST 追踪)
    - `AdminController.stats → StatsService.stats → OrderRepository.count → orders[READ]`

```mermaid
flowchart LR
N284HTTP["GET /api/admin/stats"]
N285CTRL["AdminController"]
N284HTTP --> N285CTRL
N286SVC["StatsService.stats"]
N287MAP["SysUserRepository.count"]
N288MAP["ProductRepository.count"]
N289MAP["OrderRepository.count"]
N285CTRL --> N286SVC
N286SVC --> N287MAP
N287MAP --> N288MAP
N288MAP --> N289MAP
N290DB[("sys_user [READ]")]
N289MAP --> N290DB
N291DB[("product [READ]")]
N289MAP --> N291DB
N292DB[("orders [READ]")]
N289MAP --> N292DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N284HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N285CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N286SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N287MAP map
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N288MAP map
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N289MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N290DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N291DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N292DB db
```

### DELETE `/api/admin/cache`
- **Controller**: `AdminController`
- **鉴权**: ✅ 需要
- **DB 操作**: 无（静态方法 / 第三方 API / 文件上传下载）

```mermaid
flowchart LR
N293HTTP["DELETE /api/admin/cache"]
N294CTRL["AdminController"]
N293HTTP --> N294CTRL
N295STATIC[/静态方法/第三方 API/]
N294CTRL -.-> N295STATIC
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N293HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N294CTRL ctrl
classDef static fill:#fafafa,stroke:#9e9e9e,color:#424242,stroke-width:1px,stroke-dasharray:5 5
class N295STATIC static
```

## AuthController

### POST `/api/auth/register`
- **Controller**: `AuthController`
- **鉴权**: ❌ 无需
- **DB 操作**: 2 个表
  - `sys_user` **[INSERT]** (AST 追踪)
    - `AuthController.register → AuthService.register → SysUserRepository.save → sys_user[INSERT]`
  - `sys_user` **[READ]** (AST 追踪)
    - `AuthController.register → AuthService.register → SysUserRepository.existsByUsername → sys_user[READ]`

```mermaid
flowchart LR
N334HTTP["POST /api/auth/register"]
N335CTRL["AuthController"]
N334HTTP --> N335CTRL
N336SVC["AuthService.register"]
N337MAP["SysUserRepository.save"]
N335CTRL --> N336SVC
N336SVC --> N337MAP
N338DB[("sys_user [INSERT]")]
N337MAP --> N338DB
N339DB[("sys_user [READ]")]
N337MAP --> N339DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N334HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N335CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N336SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N337MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N338DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N339DB db
```

### POST `/api/auth/login`
- **Controller**: `AuthController`
- **鉴权**: ❌ 无需
- **DB 操作**: 1 个表
  - `sys_user` **[READ]** (AST 追踪)
    - `AuthController.login → AuthService.login → SysUserRepository.findByUsername → sys_user[READ]`

```mermaid
flowchart LR
N340HTTP["POST /api/auth/login"]
N341CTRL["AuthController"]
N340HTTP --> N341CTRL
N342SVC["AuthService.login"]
N343MAP["SysUserRepository.findByUsername"]
N341CTRL --> N342SVC
N342SVC --> N343MAP
N344DB[("sys_user [READ]")]
N343MAP --> N344DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N340HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N341CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N342SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N343MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N344DB db
```

### POST `/api/auth/refresh`
- **Controller**: `AuthController`
- **鉴权**: ❌ 无需
- **DB 操作**: 1 个表
  - `sys_user` **[READ]** (AST 追踪)
    - `AuthController.refresh → AuthService.refresh → SysUserRepository.findById → sys_user[READ]`

```mermaid
flowchart LR
N345HTTP["POST /api/auth/refresh"]
N346CTRL["AuthController"]
N345HTTP --> N346CTRL
N347SVC["AuthService.refresh"]
N348MAP["SysUserRepository.findById"]
N346CTRL --> N347SVC
N347SVC --> N348MAP
N349DB[("sys_user [READ]")]
N348MAP --> N349DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N345HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N346CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N347SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N348MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N349DB db
```

### POST `/api/auth/logout`
- **Controller**: `AuthController`
- **鉴权**: ❌ 无需
- **DB 操作**: 无（静态方法 / 第三方 API / 文件上传下载）

```mermaid
flowchart LR
N350HTTP["POST /api/auth/logout"]
N351CTRL["AuthController"]
N350HTTP --> N351CTRL
N352STATIC[/静态方法/第三方 API/]
N351CTRL -.-> N352STATIC
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N350HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N351CTRL ctrl
classDef static fill:#fafafa,stroke:#9e9e9e,color:#424242,stroke-width:1px,stroke-dasharray:5 5
class N352STATIC static
```

### POST `/api/auth/register`
- **Controller**: `AuthController`
- **鉴权**: ❌ 无需
- **DB 操作**: 2 个表
  - `sys_user` **[INSERT]** (AST 追踪)
    - `AuthController.register → AuthService.register → SysUserRepository.save → sys_user[INSERT]`
  - `sys_user` **[READ]** (AST 追踪)
    - `AuthController.register → AuthService.register → SysUserRepository.existsByUsername → sys_user[READ]`

```mermaid
flowchart LR
N353HTTP["POST /api/auth/register"]
N354CTRL["AuthController"]
N353HTTP --> N354CTRL
N355SVC["AuthService.register"]
N356MAP["SysUserRepository.save"]
N354CTRL --> N355SVC
N355SVC --> N356MAP
N357DB[("sys_user [INSERT]")]
N356MAP --> N357DB
N358DB[("sys_user [READ]")]
N356MAP --> N358DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N353HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N354CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N355SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N356MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N357DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N358DB db
```

### POST `/api/auth/login`
- **Controller**: `AuthController`
- **鉴权**: ❌ 无需
- **DB 操作**: 1 个表
  - `sys_user` **[READ]** (AST 追踪)
    - `AuthController.login → AuthService.login → SysUserRepository.findByUsername → sys_user[READ]`

```mermaid
flowchart LR
N359HTTP["POST /api/auth/login"]
N360CTRL["AuthController"]
N359HTTP --> N360CTRL
N361SVC["AuthService.login"]
N362MAP["SysUserRepository.findByUsername"]
N360CTRL --> N361SVC
N361SVC --> N362MAP
N363DB[("sys_user [READ]")]
N362MAP --> N363DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N359HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N360CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N361SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N362MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N363DB db
```

### POST `/api/auth/refresh`
- **Controller**: `AuthController`
- **鉴权**: ❌ 无需
- **DB 操作**: 1 个表
  - `sys_user` **[READ]** (AST 追踪)
    - `AuthController.refresh → AuthService.refresh → SysUserRepository.findById → sys_user[READ]`

```mermaid
flowchart LR
N364HTTP["POST /api/auth/refresh"]
N365CTRL["AuthController"]
N364HTTP --> N365CTRL
N366SVC["AuthService.refresh"]
N367MAP["SysUserRepository.findById"]
N365CTRL --> N366SVC
N366SVC --> N367MAP
N368DB[("sys_user [READ]")]
N367MAP --> N368DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N364HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N365CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N366SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N367MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N368DB db
```

### POST `/api/auth/logout`
- **Controller**: `AuthController`
- **鉴权**: ❌ 无需
- **DB 操作**: 无（静态方法 / 第三方 API / 文件上传下载）

```mermaid
flowchart LR
N369HTTP["POST /api/auth/logout"]
N370CTRL["AuthController"]
N369HTTP --> N370CTRL
N371STATIC[/静态方法/第三方 API/]
N370CTRL -.-> N371STATIC
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N369HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N370CTRL ctrl
classDef static fill:#fafafa,stroke:#9e9e9e,color:#424242,stroke-width:1px,stroke-dasharray:5 5
class N371STATIC static
```

## CouponController

### GET `/api/coupons`
- **Controller**: `CouponController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `coupon` **[READ]** (AST 追踪)
    - `CouponController.listAvailable → CouponService.listAvailable → CouponRepository.findClaimable → coupon[READ]`

```mermaid
flowchart LR
N412HTTP["GET /api/coupons"]
N413CTRL["CouponController"]
N412HTTP --> N413CTRL
N414SVC["CouponService.listAvailable"]
N415MAP["CouponRepository.findClaimable"]
N413CTRL --> N414SVC
N414SVC --> N415MAP
N416DB[("coupon [READ]")]
N415MAP --> N416DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N412HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N413CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N414SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N415MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N416DB db
```

### POST `/api/coupons/{id}/claim`
- **Controller**: `CouponController`
- **鉴权**: ✅ 需要
- **DB 操作**: 3 个表
  - `user_coupon` **[INSERT]** (AST 追踪)
    - `CouponController.claim → CouponService.claim → UserCouponRepository.save → user_coupon[INSERT]`
  - `user_coupon` **[READ]** (AST 追踪)
    - `CouponController.claim → CouponService.claim → UserCouponRepository.existsByUserIdAndCouponId → user_coupon[READ]`
  - `coupon` **[READ]** (AST 追踪)
    - `CouponController.claim → CouponService.claim → CouponRepository.findById → coupon[READ]`

```mermaid
flowchart LR
N417HTTP["POST /api/coupons/{id}/claim"]
N418CTRL["CouponController"]
N417HTTP --> N418CTRL
N419SVC["CouponService.claim"]
N420MAP["UserCouponRepository.save"]
N421MAP["CouponRepository.findById"]
N418CTRL --> N419SVC
N419SVC --> N420MAP
N420MAP --> N421MAP
N422DB[("user_coupon [INSERT]")]
N421MAP --> N422DB
N423DB[("user_coupon [READ]")]
N421MAP --> N423DB
N424DB[("coupon [READ]")]
N421MAP --> N424DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N417HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N418CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N419SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N420MAP map
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N421MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N422DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N423DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N424DB db
```

### GET `/api/coupons/mine`
- **Controller**: `CouponController`
- **鉴权**: ✅ 需要
- **DB 操作**: 2 个表
  - `user_coupon` **[READ]** (AST 追踪)
    - `CouponController.mine → CouponService.listMine → UserCouponRepository.findByUserIdOrderByIdDesc → user_coupon[READ]`
  - `coupon` **[READ]** (AST 追踪)
    - `CouponController.mine → CouponService.listMine → CouponRepository.findById → coupon[READ]`

```mermaid
flowchart LR
N425HTTP["GET /api/coupons/mine"]
N426CTRL["CouponController"]
N425HTTP --> N426CTRL
N427SVC["CouponService.listMine"]
N428MAP["UserCouponRepository.findByUserIdOrderByIdDesc"]
N429MAP["CouponRepository.findById"]
N426CTRL --> N427SVC
N427SVC --> N428MAP
N428MAP --> N429MAP
N430DB[("user_coupon [READ]")]
N429MAP --> N430DB
N431DB[("coupon [READ]")]
N429MAP --> N431DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N425HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N426CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N427SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N428MAP map
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N429MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N430DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N431DB db
```

### GET `/api/coupons`
- **Controller**: `CouponController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `coupon` **[READ]** (AST 追踪)
    - `CouponController.listAvailable → CouponService.listAvailable → CouponRepository.findClaimable → coupon[READ]`

```mermaid
flowchart LR
N432HTTP["GET /api/coupons"]
N433CTRL["CouponController"]
N432HTTP --> N433CTRL
N434SVC["CouponService.listAvailable"]
N435MAP["CouponRepository.findClaimable"]
N433CTRL --> N434SVC
N434SVC --> N435MAP
N436DB[("coupon [READ]")]
N435MAP --> N436DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N432HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N433CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N434SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N435MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N436DB db
```

### POST `/api/coupons/{id}/claim`
- **Controller**: `CouponController`
- **鉴权**: ✅ 需要
- **DB 操作**: 3 个表
  - `user_coupon` **[INSERT]** (AST 追踪)
    - `CouponController.claim → CouponService.claim → UserCouponRepository.save → user_coupon[INSERT]`
  - `user_coupon` **[READ]** (AST 追踪)
    - `CouponController.claim → CouponService.claim → UserCouponRepository.existsByUserIdAndCouponId → user_coupon[READ]`
  - `coupon` **[READ]** (AST 追踪)
    - `CouponController.claim → CouponService.claim → CouponRepository.findById → coupon[READ]`

```mermaid
flowchart LR
N437HTTP["POST /api/coupons/{id}/claim"]
N438CTRL["CouponController"]
N437HTTP --> N438CTRL
N439SVC["CouponService.claim"]
N440MAP["UserCouponRepository.save"]
N441MAP["CouponRepository.findById"]
N438CTRL --> N439SVC
N439SVC --> N440MAP
N440MAP --> N441MAP
N442DB[("user_coupon [INSERT]")]
N441MAP --> N442DB
N443DB[("user_coupon [READ]")]
N441MAP --> N443DB
N444DB[("coupon [READ]")]
N441MAP --> N444DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N437HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N438CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N439SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N440MAP map
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N441MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N442DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N443DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N444DB db
```

### GET `/api/coupons/mine`
- **Controller**: `CouponController`
- **鉴权**: ✅ 需要
- **DB 操作**: 2 个表
  - `user_coupon` **[READ]** (AST 追踪)
    - `CouponController.mine → CouponService.listMine → UserCouponRepository.findByUserIdOrderByIdDesc → user_coupon[READ]`
  - `coupon` **[READ]** (AST 追踪)
    - `CouponController.mine → CouponService.listMine → CouponRepository.findById → coupon[READ]`

```mermaid
flowchart LR
N445HTTP["GET /api/coupons/mine"]
N446CTRL["CouponController"]
N445HTTP --> N446CTRL
N447SVC["CouponService.listMine"]
N448MAP["UserCouponRepository.findByUserIdOrderByIdDesc"]
N449MAP["CouponRepository.findById"]
N446CTRL --> N447SVC
N447SVC --> N448MAP
N448MAP --> N449MAP
N450DB[("user_coupon [READ]")]
N449MAP --> N450DB
N451DB[("coupon [READ]")]
N449MAP --> N451DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N445HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N446CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N447SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N448MAP map
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N449MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N450DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N451DB db
```

## FileController

### POST `/api/files/upload`
- **Controller**: `FileController`
- **鉴权**: ✅ 需要
- **DB 操作**: 无（静态方法 / 第三方 API / 文件上传下载）

```mermaid
flowchart LR
N464HTTP["POST /api/files/upload"]
N465CTRL["FileController"]
N464HTTP --> N465CTRL
N466STATIC[/静态方法/第三方 API/]
N465CTRL -.-> N466STATIC
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N464HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N465CTRL ctrl
classDef static fill:#fafafa,stroke:#9e9e9e,color:#424242,stroke-width:1px,stroke-dasharray:5 5
class N466STATIC static
```

### GET `/api/files/{filename:.+}`
- **Controller**: `FileController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `files` **[READ]** (URL 推断)
    - `断链 fallback: GET /api/files/{filename:.+} → files[READ]`

```mermaid
flowchart LR
N467HTTP["GET /api/files/{filename:.+}"]
N468CTRL["FileController"]
N467HTTP --> N468CTRL
N469DB[("files [READ]")]
N468CTRL -.->|推断| N469DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N467HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N468CTRL ctrl
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N469DB db
```

### POST `/api/files/upload`
- **Controller**: `FileController`
- **鉴权**: ✅ 需要
- **DB 操作**: 无（静态方法 / 第三方 API / 文件上传下载）

```mermaid
flowchart LR
N470HTTP["POST /api/files/upload"]
N471CTRL["FileController"]
N470HTTP --> N471CTRL
N472STATIC[/静态方法/第三方 API/]
N471CTRL -.-> N472STATIC
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N470HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N471CTRL ctrl
classDef static fill:#fafafa,stroke:#9e9e9e,color:#424242,stroke-width:1px,stroke-dasharray:5 5
class N472STATIC static
```

### GET `/api/files/{filename:.+}`
- **Controller**: `FileController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `files` **[READ]** (URL 推断)
    - `断链 fallback: GET /api/files/{filename:.+} → files[READ]`

```mermaid
flowchart LR
N473HTTP["GET /api/files/{filename:.+}"]
N474CTRL["FileController"]
N473HTTP --> N474CTRL
N475DB[("files [READ]")]
N474CTRL -.->|推断| N475DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N473HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N474CTRL ctrl
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N475DB db
```

## OrderController

### POST `/api/orders`
- **Controller**: `OrderController`
- **鉴权**: ✅ 需要
- **DB 操作**: 3 个表
  - `orders` **[INSERT]** (AST 追踪)
    - `OrderController.create → OrderService.create → OrderRepository.save → orders[INSERT]`
  - `order_item` **[INSERT]** (AST 追踪)
    - `OrderController.create → OrderService.create → OrderItemRepository.saveAll → order_item[INSERT]`
  - `orders` **[READ]** (AST 追踪)
    - `OrderController.create → OrderService.create → OrderRepository.findByUserIdAndIdempotencyKey → orders[READ]`

```mermaid
flowchart LR
N536HTTP["POST /api/orders"]
N537CTRL["OrderController"]
N536HTTP --> N537CTRL
N538SVC["OrderService.create"]
N539MAP["OrderRepository.save"]
N540MAP["OrderItemRepository.saveAll"]
N537CTRL --> N538SVC
N538SVC --> N539MAP
N539MAP --> N540MAP
N541DB[("orders [INSERT]")]
N540MAP --> N541DB
N542DB[("order_item [INSERT]")]
N540MAP --> N542DB
N543DB[("orders [READ]")]
N540MAP --> N543DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N536HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N537CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N538SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N539MAP map
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N540MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N541DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N542DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N543DB db
```

### GET `/api/orders/mine`
- **Controller**: `OrderController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `orders` **[READ]** (AST 追踪)
    - `OrderController.mine → OrderService.listMine → OrderRepository.findByUserIdAndStatus → orders[READ]`

```mermaid
flowchart LR
N544HTTP["GET /api/orders/mine"]
N545CTRL["OrderController"]
N544HTTP --> N545CTRL
N546SVC["OrderService.listMine"]
N547MAP["OrderRepository.findByUserIdAndStatus"]
N545CTRL --> N546SVC
N546SVC --> N547MAP
N548DB[("orders [READ]")]
N547MAP --> N548DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N544HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N545CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N546SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N547MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N548DB db
```

### GET `/api/orders/{id}`
- **Controller**: `OrderController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `orders` **[READ]** (AST 追踪)
    - `OrderController.detail → OrderService.getAccessible → OrderRepository.findById → orders[READ]`

```mermaid
flowchart LR
N549HTTP["GET /api/orders/{id}"]
N550CTRL["OrderController"]
N549HTTP --> N550CTRL
N551SVC["OrderService.getAccessible"]
N552MAP["OrderRepository.findById"]
N550CTRL --> N551SVC
N551SVC --> N552MAP
N553DB[("orders [READ]")]
N552MAP --> N553DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N549HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N550CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N551SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N552MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N553DB db
```

### POST `/api/orders/{id}/pay`
- **Controller**: `OrderController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `orders` **[INSERT]** (AST 追踪)
    - `OrderController.pay → OrderService.pay → OrderRepository.save → orders[INSERT]`

```mermaid
flowchart LR
N554HTTP["POST /api/orders/{id}/pay"]
N555CTRL["OrderController"]
N554HTTP --> N555CTRL
N556SVC["OrderService.pay"]
N557MAP["OrderRepository.save"]
N555CTRL --> N556SVC
N556SVC --> N557MAP
N558DB[("orders [INSERT]")]
N557MAP --> N558DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N554HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N555CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N556SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N557MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N558DB db
```

### POST `/api/orders/{id}/cancel`
- **Controller**: `OrderController`
- **鉴权**: ✅ 需要
- **DB 操作**: 2 个表
  - `orders` **[INSERT]** (AST 追踪)
    - `OrderController.cancel → OrderService.cancel → OrderRepository.save → orders[INSERT]`
  - `order_item` **[READ]** (AST 追踪)
    - `OrderController.cancel → OrderService.cancel → OrderItemRepository.findByOrderId → order_item[READ]`

```mermaid
flowchart LR
N559HTTP["POST /api/orders/{id}/cancel"]
N560CTRL["OrderController"]
N559HTTP --> N560CTRL
N561SVC["OrderService.cancel"]
N562MAP["OrderRepository.save"]
N563MAP["OrderItemRepository.findByOrderId"]
N560CTRL --> N561SVC
N561SVC --> N562MAP
N562MAP --> N563MAP
N564DB[("orders [INSERT]")]
N563MAP --> N564DB
N565DB[("order_item [READ]")]
N563MAP --> N565DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N559HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N560CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N561SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N562MAP map
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N563MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N564DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N565DB db
```

### POST `/api/orders`
- **Controller**: `OrderController`
- **鉴权**: ✅ 需要
- **DB 操作**: 3 个表
  - `orders` **[INSERT]** (AST 追踪)
    - `OrderController.create → OrderService.create → OrderRepository.save → orders[INSERT]`
  - `order_item` **[INSERT]** (AST 追踪)
    - `OrderController.create → OrderService.create → OrderItemRepository.saveAll → order_item[INSERT]`
  - `orders` **[READ]** (AST 追踪)
    - `OrderController.create → OrderService.create → OrderRepository.findByUserIdAndIdempotencyKey → orders[READ]`

```mermaid
flowchart LR
N566HTTP["POST /api/orders"]
N567CTRL["OrderController"]
N566HTTP --> N567CTRL
N568SVC["OrderService.create"]
N569MAP["OrderRepository.save"]
N570MAP["OrderItemRepository.saveAll"]
N567CTRL --> N568SVC
N568SVC --> N569MAP
N569MAP --> N570MAP
N571DB[("orders [INSERT]")]
N570MAP --> N571DB
N572DB[("order_item [INSERT]")]
N570MAP --> N572DB
N573DB[("orders [READ]")]
N570MAP --> N573DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N566HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N567CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N568SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N569MAP map
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N570MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N571DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N572DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N573DB db
```

### GET `/api/orders/mine`
- **Controller**: `OrderController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `orders` **[READ]** (AST 追踪)
    - `OrderController.mine → OrderService.listMine → OrderRepository.findByUserIdAndStatus → orders[READ]`

```mermaid
flowchart LR
N574HTTP["GET /api/orders/mine"]
N575CTRL["OrderController"]
N574HTTP --> N575CTRL
N576SVC["OrderService.listMine"]
N577MAP["OrderRepository.findByUserIdAndStatus"]
N575CTRL --> N576SVC
N576SVC --> N577MAP
N578DB[("orders [READ]")]
N577MAP --> N578DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N574HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N575CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N576SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N577MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N578DB db
```

### GET `/api/orders/{id}`
- **Controller**: `OrderController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `orders` **[READ]** (AST 追踪)
    - `OrderController.detail → OrderService.getAccessible → OrderRepository.findById → orders[READ]`

```mermaid
flowchart LR
N579HTTP["GET /api/orders/{id}"]
N580CTRL["OrderController"]
N579HTTP --> N580CTRL
N581SVC["OrderService.getAccessible"]
N582MAP["OrderRepository.findById"]
N580CTRL --> N581SVC
N581SVC --> N582MAP
N583DB[("orders [READ]")]
N582MAP --> N583DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N579HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N580CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N581SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N582MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N583DB db
```

### POST `/api/orders/{id}/pay`
- **Controller**: `OrderController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `orders` **[INSERT]** (AST 追踪)
    - `OrderController.pay → OrderService.pay → OrderRepository.save → orders[INSERT]`

```mermaid
flowchart LR
N584HTTP["POST /api/orders/{id}/pay"]
N585CTRL["OrderController"]
N584HTTP --> N585CTRL
N586SVC["OrderService.pay"]
N587MAP["OrderRepository.save"]
N585CTRL --> N586SVC
N586SVC --> N587MAP
N588DB[("orders [INSERT]")]
N587MAP --> N588DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N584HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N585CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N586SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N587MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N588DB db
```

### POST `/api/orders/{id}/cancel`
- **Controller**: `OrderController`
- **鉴权**: ✅ 需要
- **DB 操作**: 2 个表
  - `orders` **[INSERT]** (AST 追踪)
    - `OrderController.cancel → OrderService.cancel → OrderRepository.save → orders[INSERT]`
  - `order_item` **[READ]** (AST 追踪)
    - `OrderController.cancel → OrderService.cancel → OrderItemRepository.findByOrderId → order_item[READ]`

```mermaid
flowchart LR
N589HTTP["POST /api/orders/{id}/cancel"]
N590CTRL["OrderController"]
N589HTTP --> N590CTRL
N591SVC["OrderService.cancel"]
N592MAP["OrderRepository.save"]
N593MAP["OrderItemRepository.findByOrderId"]
N590CTRL --> N591SVC
N591SVC --> N592MAP
N592MAP --> N593MAP
N594DB[("orders [INSERT]")]
N593MAP --> N594DB
N595DB[("order_item [READ]")]
N593MAP --> N595DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N589HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N590CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N591SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N592MAP map
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N593MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N594DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N595DB db
```

## PublicController

### GET `/api/public/ping`
- **Controller**: `PublicController`
- **鉴权**: ❌ 无需
- **DB 操作**: 1 个表
  - `pings` **[READ]** (URL 推断)
    - `断链 fallback: GET /api/public/ping → pings[READ]`

```mermaid
flowchart LR
N618HTTP["GET /api/public/ping"]
N619CTRL["PublicController"]
N618HTTP --> N619CTRL
N620DB[("pings [READ]")]
N619CTRL -.->|推断| N620DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N618HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N619CTRL ctrl
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N620DB db
```

### GET `/api/public/products`
- **Controller**: `PublicController`
- **鉴权**: ❌ 无需
- **DB 操作**: 1 个表
  - `product` **[READ]** (AST 追踪)
    - `PublicController.listProducts → ProductService.listPublic → ProductRepository.findByStatusAndNameContainingIgnoreCase → product[READ]`

```mermaid
flowchart LR
N621HTTP["GET /api/public/products"]
N622CTRL["PublicController"]
N621HTTP --> N622CTRL
N623SVC["ProductService.listPublic"]
N624MAP["ProductRepository.findByStatusAndNameContainingIgnoreCase"]
N622CTRL --> N623SVC
N623SVC --> N624MAP
N625DB[("product [READ]")]
N624MAP --> N625DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N621HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N622CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N623SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N624MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N625DB db
```

### GET `/api/public/products/{id}`
- **Controller**: `PublicController`
- **鉴权**: ❌ 无需
- **DB 操作**: 1 个表
  - `products` **[READ]** (URL 推断)
    - `断链 fallback: GET /api/public/products/{id} → products[READ]`

```mermaid
flowchart LR
N626HTTP["GET /api/public/products/{id}"]
N627CTRL["PublicController"]
N626HTTP --> N627CTRL
N628DB[("products [READ]")]
N627CTRL -.->|推断| N628DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N626HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N627CTRL ctrl
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N628DB db
```

### GET `/api/public/ping`
- **Controller**: `PublicController`
- **鉴权**: ❌ 无需
- **DB 操作**: 1 个表
  - `pings` **[READ]** (URL 推断)
    - `断链 fallback: GET /api/public/ping → pings[READ]`

```mermaid
flowchart LR
N629HTTP["GET /api/public/ping"]
N630CTRL["PublicController"]
N629HTTP --> N630CTRL
N631DB[("pings [READ]")]
N630CTRL -.->|推断| N631DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N629HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N630CTRL ctrl
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N631DB db
```

### GET `/api/public/products`
- **Controller**: `PublicController`
- **鉴权**: ❌ 无需
- **DB 操作**: 1 个表
  - `product` **[READ]** (AST 追踪)
    - `PublicController.listProducts → ProductService.listPublic → ProductRepository.findByStatusAndNameContainingIgnoreCase → product[READ]`

```mermaid
flowchart LR
N632HTTP["GET /api/public/products"]
N633CTRL["PublicController"]
N632HTTP --> N633CTRL
N634SVC["ProductService.listPublic"]
N635MAP["ProductRepository.findByStatusAndNameContainingIgnoreCase"]
N633CTRL --> N634SVC
N634SVC --> N635MAP
N636DB[("product [READ]")]
N635MAP --> N636DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N632HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N633CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N634SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N635MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N636DB db
```

### GET `/api/public/products/{id}`
- **Controller**: `PublicController`
- **鉴权**: ❌ 无需
- **DB 操作**: 1 个表
  - `products` **[READ]** (URL 推断)
    - `断链 fallback: GET /api/public/products/{id} → products[READ]`

```mermaid
flowchart LR
N637HTTP["GET /api/public/products/{id}"]
N638CTRL["PublicController"]
N637HTTP --> N638CTRL
N639DB[("products [READ]")]
N638CTRL -.->|推断| N639DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N637HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N638CTRL ctrl
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N639DB db
```

## RefundController

### POST `/api/refunds`
- **Controller**: `RefundController`
- **鉴权**: ✅ 需要
- **DB 操作**: 3 个表
  - `refunds` **[INSERT]** (AST 追踪)
    - `RefundController.apply → RefundService.apply → RefundRepository.save → refunds[INSERT]`
  - `refunds` **[READ]** (AST 追踪)
    - `RefundController.apply → RefundService.apply → RefundRepository.existsByOrderIdAndStatusIn → refunds[READ]`
  - `orders` **[READ]** (AST 追踪)
    - `RefundController.apply → RefundService.apply → OrderRepository.findById → orders[READ]`

```mermaid
flowchart LR
N676HTTP["POST /api/refunds"]
N677CTRL["RefundController"]
N676HTTP --> N677CTRL
N678SVC["RefundService.apply"]
N679MAP["RefundRepository.save"]
N680MAP["OrderRepository.findById"]
N677CTRL --> N678SVC
N678SVC --> N679MAP
N679MAP --> N680MAP
N681DB[("refunds [INSERT]")]
N680MAP --> N681DB
N682DB[("refunds [READ]")]
N680MAP --> N682DB
N683DB[("orders [READ]")]
N680MAP --> N683DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N676HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N677CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N678SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N679MAP map
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N680MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N681DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N682DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N683DB db
```

### GET `/api/refunds/mine`
- **Controller**: `RefundController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `refunds` **[READ]** (AST 追踪)
    - `RefundController.mine → RefundService.listMine → RefundRepository.findByUserId → refunds[READ]`

```mermaid
flowchart LR
N684HTTP["GET /api/refunds/mine"]
N685CTRL["RefundController"]
N684HTTP --> N685CTRL
N686SVC["RefundService.listMine"]
N687MAP["RefundRepository.findByUserId"]
N685CTRL --> N686SVC
N686SVC --> N687MAP
N688DB[("refunds [READ]")]
N687MAP --> N688DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N684HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N685CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N686SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N687MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N688DB db
```

### GET `/api/refunds/{id}`
- **Controller**: `RefundController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `refunds` **[READ]** (AST 追踪)
    - `RefundController.detail → RefundService.getAccessible → RefundRepository.findById → refunds[READ]`

```mermaid
flowchart LR
N689HTTP["GET /api/refunds/{id}"]
N690CTRL["RefundController"]
N689HTTP --> N690CTRL
N691SVC["RefundService.getAccessible"]
N692MAP["RefundRepository.findById"]
N690CTRL --> N691SVC
N691SVC --> N692MAP
N693DB[("refunds [READ]")]
N692MAP --> N693DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N689HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N690CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N691SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N692MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N693DB db
```

### POST `/api/refunds`
- **Controller**: `RefundController`
- **鉴权**: ✅ 需要
- **DB 操作**: 3 个表
  - `refunds` **[INSERT]** (AST 追踪)
    - `RefundController.apply → RefundService.apply → RefundRepository.save → refunds[INSERT]`
  - `refunds` **[READ]** (AST 追踪)
    - `RefundController.apply → RefundService.apply → RefundRepository.existsByOrderIdAndStatusIn → refunds[READ]`
  - `orders` **[READ]** (AST 追踪)
    - `RefundController.apply → RefundService.apply → OrderRepository.findById → orders[READ]`

```mermaid
flowchart LR
N694HTTP["POST /api/refunds"]
N695CTRL["RefundController"]
N694HTTP --> N695CTRL
N696SVC["RefundService.apply"]
N697MAP["RefundRepository.save"]
N698MAP["OrderRepository.findById"]
N695CTRL --> N696SVC
N696SVC --> N697MAP
N697MAP --> N698MAP
N699DB[("refunds [INSERT]")]
N698MAP --> N699DB
N700DB[("refunds [READ]")]
N698MAP --> N700DB
N701DB[("orders [READ]")]
N698MAP --> N701DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N694HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N695CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N696SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N697MAP map
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N698MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N699DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N700DB db
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N701DB db
```

### GET `/api/refunds/mine`
- **Controller**: `RefundController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `refunds` **[READ]** (AST 追踪)
    - `RefundController.mine → RefundService.listMine → RefundRepository.findByUserId → refunds[READ]`

```mermaid
flowchart LR
N702HTTP["GET /api/refunds/mine"]
N703CTRL["RefundController"]
N702HTTP --> N703CTRL
N704SVC["RefundService.listMine"]
N705MAP["RefundRepository.findByUserId"]
N703CTRL --> N704SVC
N704SVC --> N705MAP
N706DB[("refunds [READ]")]
N705MAP --> N706DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N702HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N703CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N704SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N705MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N706DB db
```

### GET `/api/refunds/{id}`
- **Controller**: `RefundController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `refunds` **[READ]** (AST 追踪)
    - `RefundController.detail → RefundService.getAccessible → RefundRepository.findById → refunds[READ]`

```mermaid
flowchart LR
N707HTTP["GET /api/refunds/{id}"]
N708CTRL["RefundController"]
N707HTTP --> N708CTRL
N709SVC["RefundService.getAccessible"]
N710MAP["RefundRepository.findById"]
N708CTRL --> N709SVC
N709SVC --> N710MAP
N711DB[("refunds [READ]")]
N710MAP --> N711DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N707HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N708CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N709SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N710MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N711DB db
```

## UserController

### GET `/api/users/me`
- **Controller**: `UserController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `mes` **[READ]** (URL 推断)
    - `断链 fallback: GET /api/users/me → mes[READ]`

```mermaid
flowchart LR
N734HTTP["GET /api/users/me"]
N735CTRL["UserController"]
N734HTTP --> N735CTRL
N736DB[("mes [READ]")]
N735CTRL -.->|推断| N736DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N734HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N735CTRL ctrl
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N736DB db
```

### PUT `/api/users/me`
- **Controller**: `UserController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `sys_user` **[INSERT]** (AST 追踪)
    - `UserController.updateMe → UserService.updateProfile → SysUserRepository.save → sys_user[INSERT]`

```mermaid
flowchart LR
N737HTTP["PUT /api/users/me"]
N738CTRL["UserController"]
N737HTTP --> N738CTRL
N739SVC["UserService.updateProfile"]
N740MAP["SysUserRepository.save"]
N738CTRL --> N739SVC
N739SVC --> N740MAP
N741DB[("sys_user [INSERT]")]
N740MAP --> N741DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N737HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N738CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N739SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N740MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N741DB db
```

### GET `/api/users/{id}`
- **Controller**: `UserController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `users` **[READ]** (URL 推断)
    - `断链 fallback: GET /api/users/{id} → users[READ]`

```mermaid
flowchart LR
N742HTTP["GET /api/users/{id}"]
N743CTRL["UserController"]
N742HTTP --> N743CTRL
N744DB[("users [READ]")]
N743CTRL -.->|推断| N744DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N742HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N743CTRL ctrl
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N744DB db
```

### GET `/api/users/me`
- **Controller**: `UserController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `mes` **[READ]** (URL 推断)
    - `断链 fallback: GET /api/users/me → mes[READ]`

```mermaid
flowchart LR
N745HTTP["GET /api/users/me"]
N746CTRL["UserController"]
N745HTTP --> N746CTRL
N747DB[("mes [READ]")]
N746CTRL -.->|推断| N747DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N745HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N746CTRL ctrl
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N747DB db
```

### PUT `/api/users/me`
- **Controller**: `UserController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `sys_user` **[INSERT]** (AST 追踪)
    - `UserController.updateMe → UserService.updateProfile → SysUserRepository.save → sys_user[INSERT]`

```mermaid
flowchart LR
N748HTTP["PUT /api/users/me"]
N749CTRL["UserController"]
N748HTTP --> N749CTRL
N750SVC["UserService.updateProfile"]
N751MAP["SysUserRepository.save"]
N749CTRL --> N750SVC
N750SVC --> N751MAP
N752DB[("sys_user [INSERT]")]
N751MAP --> N752DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N748HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N749CTRL ctrl
classDef svc fill:#e8f5e9,stroke:#388e3c,color:#1b5e20,stroke-width:1px
class N750SVC svc
classDef map fill:#fce4ec,stroke:#c2185b,color:#880e4f,stroke-width:1px
class N751MAP map
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N752DB db
```

### GET `/api/users/{id}`
- **Controller**: `UserController`
- **鉴权**: ✅ 需要
- **DB 操作**: 1 个表
  - `users` **[READ]** (URL 推断)
    - `断链 fallback: GET /api/users/{id} → users[READ]`

```mermaid
flowchart LR
N753HTTP["GET /api/users/{id}"]
N754CTRL["UserController"]
N753HTTP --> N754CTRL
N755DB[("users [READ]")]
N754CTRL -.->|推断| N755DB
classDef http fill:#e1f5fe,stroke:#0288d1,color:#01579b,stroke-width:2px
class N753HTTP http
classDef ctrl fill:#fff3e0,stroke:#ef6c00,color:#e65100,stroke-width:2px
class N754CTRL ctrl
classDef db fill:#ede7f6,stroke:#5e35b1,color:#311b92,stroke-width:2px
class N755DB db
```
