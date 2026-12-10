# 断言类型支持矩阵

runner 在 engine 模式下严格实现下列断言类型。所有断言支持在 `steps[].assertions` 下混合使用。

## 1. status_code — 顶层断言

```yaml
assertions:
  status_code: 200
```

- **语义**：HTTP 响应状态码精确匹配
- **runner 行为**：`response.status_code == assertions.status_code`
- **多状态码支持**：可用 `in` 操作符（扩展）
  ```yaml
  assertions:
    status_code:
      operator: in
      expected: [200, 201, 204]
  ```

## 2. jsonpath — JSON Body 路径断言

| operator | 语义 | 示例 expected |
|----------|------|---------------|
| `eq`      | 等于 | `"hello"`, `123`, `true` |
| `ne`      | 不等于 | `null` |
| `gt`      | 大于（数值） | `0` |
| `ge`      | 大于等于 | `1` |
| `lt`      | 小于 | `100` |
| `le`      | 小于等于 | `50` |
| `contains` | 字符串包含 / 数组包含元素 | `"error"`, `"admin"` |
| `regex`    | 正则匹配 | `"^[0-9a-f]{32}$"` |
| `exists`   | 路径存在（非 null） | 无需 expected |
| `not_exists` | 路径不存在（为 null/undefined） | 无需 expected |
| `type`     | 类型检查 | `"string"`, `"integer"`, `"array"`, `"object"`, `"boolean"`, `"null"` |
| `len_eq`   | 数组/字符串长度等于 | `10` |
| `len_gt`   | 数组长度大于 | `0` |
| `count_eq` | 数组元素数等于（同 len_eq） | `5` |

```yaml
assertions:
  jsonpath:
    - path: "$.data.id"
      operator: exists
      message: "Create 应返回新 ID"
    - path: "$.data.status"
      operator: eq
      expected: "READY"
    - path: "$.data.items"
      operator: len_gt
      expected: 0
```

## 3. header — HTTP 响应头断言

```yaml
assertions:
  header:
    - name: "Content-Type"
      operator: eq
      expected: "application/json"
    - name: "X-Request-Id"
      operator: exists
```

支持的 operator：`eq`, `ne`, `contains`, `regex`, `exists`, `not_exists`。

## 4. schema — JSON Schema 校验

```yaml
assertions:
  schema:
    type: object
    required: ["code", "data"]
    properties:
      code: { type: "integer", const: 0 }
      data:
        type: object
        properties:
          id:   { type: "integer" }
          name: { type: "string" }
```

Runner 使用 `jsonschema` 库做严格校验。适合对 response body 做完整契约校验。

## 5. db_asserts — 数据库终态断言（独有）

| operator | 语义 | 适用场景 |
|----------|------|----------|
| `count_eq`  | `SELECT COUNT(*) FROM {table} WHERE ... == expected` | 查询条数校验 |
| `count_gt`  | COUNT > expected | |
| `count_lt`  | COUNT < expected | |
| `eq`        | `SELECT {column} FROM {table} WHERE ... == expected` | 字段值精确匹配 |
| `ne`        | != expected | |
| `contains`  | 字段值字符串包含 | |
| `exists`    | 记录存在（主键/条件命中） | Create 后验证 |
| `not_exists` | 记录不存在 | Delete 后验证 |

```yaml
db_asserts:
  - table: projects
    column: id
    operator: exists
    expect: "${project_id}"
  - table: users
    query: "SELECT COUNT(*) FROM users WHERE username LIKE 'test-user-%'"
    operator: count_gt
    expect: 0
```

## 错误处理

- 单个 jsonpath 断言失败 → 该 assertion 的 `passed=false`，继续执行后续断言
- 所有断言跑完后，若存在失败 → step.status=`failed`
- db_asserts 失败与 response 断言失败 **独立计分**，但 step.status 取最差
- runner 产出的 execution_report.json 中每个断言有 `passed/actual/expected/message` 全量记录