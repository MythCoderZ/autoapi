# 反例库 — Bad Case vs Good Case

modeler 生成 scenario yaml 时，以下反例是**红线**，禁止出现。

## 1. 变量引用类

| Bad Case ❌ | Good Case ✅ |
|---|---|
| 在 request.body 中硬编码 `"projectId": 123` 但后续 step 要引用刚创建的 project | 使用 `extract: [{ name: "project_id", jsonpath: "$.data.id" }]` + `"projectId": "${project_id}"` |
| Token 在 step 里手动写死 `"Authorization": "Bearer eyJhbG..."` | 使用 `auth_ref: auto_token` 或从 login 响应 extract 后 `${token}` |
| 同一变量在不同 step 中用不同名字（如 proj_id vs projectId vs pid） | 统一命名规范：`${entity}_{field}` → `${project_id}` |

## 2. 步骤依赖类

| Bad Case ❌ | Good Case ✅ |
|---|---|
| step 2 使用 `${project_id}` 但 step 1 没有 extract 该字段 | step 1 必须有 extract，runner 启动时做变量依赖检查 |
| steps 顺序随意：先 GET /projects/{id} 再 POST /projects | 按 ODG 拓扑排序：先 Create 再 Read/Update/Delete |
| 清理 step（DELETE）排在中间而非最后 | teardown 区域或场景末尾 step |

## 3. 断言类

| Bad Case ❌ | Good Case ✅ |
|---|---|
| 只断言 status_code，不断言 response body | 至少对业务关键字段（id、状态、计数）做 jsonpath 断言 |
| db_asserts 写死具体值（`expect: 3`）而非引用变量 | `db_asserts.expect: "${project_id}"` 或动态计数 |
| 反例场景（验证失败分支）使用 on_failure=abort | 反例场景必须 on_failure=continue，否则第一个反例失败后全停 |
| 对异步接口不加 retry 就立即断言已完成 | 异步接口 → retry.poll_until 或 retry 常规轮询 |

## 4. CRUD 完整性类

| Bad Case ❌ | Good Case ✅ |
|---|---|
| 有 Create 和 Delete 但缺 Update → 生命周期不全 | CRUD 模板必须五步法，缺口在 coverage_gap_report 中报错 |
| Create 之后不验证 Read（GET by id） | Create → Extract id → GET /{id} → 断言存在 |

## 5. 安全类

| Bad Case ❌ | Good Case ✅ |
|---|---|
| 测试 protected 接口但场景没有 login 步骤 | 场景开头必须有 register → login（或 auto_login） |
| 硬编码真实 production 密码 | 使用 variables.strategy=random/faker 生成测试账号 |
| permitAll 接口场景也要强行加 auth_ref | permitAll 接口 auth_ref 可省略 |

## 6. Runner 兼容性类

| Bad Case ❌ | Good Case ✅ |
|---|---|
| path 里有 `{id}` 占位符但 variables 中没定义 `id` | path 必须写 `${extracted_var_name}`，占位符已在 extract 步骤填充 |
| assertions.jsonpath 里有 `$.data.items[0]` 但接口可能返回空列表 | 先断言 `$.data.items exists` 再断言列表内元素 |
| db_asserts 的 table 名用 Entity 名（如 `Project`）而非数据库表名 | db_asserts.table 必须是 detector 产出的 tables[].name（如 `projects`） |