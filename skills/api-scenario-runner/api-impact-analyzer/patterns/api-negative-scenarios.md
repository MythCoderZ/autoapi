# API 负向场景规则库

> detector 对每个接口评估后，产出匹配的负向场景规则。modeler 自动把这些规则注入 scenario yaml 作为负向 step。

## 五大类覆盖

| 类别 | 规则 | 适用条件 | 典型 scenario |
|------|------|---------|--------------|
| **N1 非法输入** | missing required field → expect 400 + 明确错误体 | interface.request.fields 中 required=true 的字段 | POST /api/user 缺 email → 400 + "email is required" |
| | null/empty field → expect 400 或有合理默认值 | nullable=false 的字段 | POST /api/user 传 null phone → 400 |
| | wrong type → expect 400 或 422 | DTO 字段与 Java 类型不匹配 | POST /api/user age 传 "abc" → 400 |
| | boundary value (min-1 / max+1) → expect 400 | 有 `@Size`/`@Min`/`@Max` 约束的字段 | POST /api/user name 传 101 chars（@Size(max=100)）→ 400 |
| | sql injection payload → expect 400/403/500 but NOT data leak | 所有字符串字段 | GET /api/user/search?name=' OR 1=1-- → 400 or empty result |
| | xss payload → expect 400/escape | 所有返回给前端的字段 | POST /api/user name 传 `<script>alert(1)</script>` → 400 或转义存储 |
| **N2 未授权/权限** | anonymous access → expect 401/403 | auth_required=true 的接口 | GET /api/project/{id} 不带 token → 401 |
| | insufficient role → expect 403 | 有 `hasRole`/`hasAuthority` 约束 | POST /api/admin/config 用普通用户 token → 403 |
| | cross-tenant access → expect 403 | 多租户场景 | GET /api/tenant/{other-id}/user → 403 |
| | expired token → expect 401 | token 有 expiration | GET /api/project with expired JWT → 401 |
| **N3 依赖失败** | 外键不存在 → expect 400/404 | path/body 参数引用其他表的 ID | POST /api/project org_id=99999 → 400 or 404 |
| | 同表空引用（购物车空时 checkout）→ expect 400 | 业务状态前置条件不满足 | POST /api/order/submit 购物车为空 → 400 + "cart is empty" |
| | duplicate create (unique constraint) → expect 409 | Entity 有 `unique=true` 字段 | POST /api/user email 重复 → 409 |
| **N4 重复/并发** | duplicate request (idempotency) → expect 200 but no duplicate insert | 写操作接口 | POST /api/order/submit 连发两次 → 只有一条 order |
| | concurrent update (race condition) → expect optimistic lock | 同一资源并发写 | PUT /api/project/{id} 两请求同时 → 一个成功一个冲突 |
| **N5 服务边界** | path traversal → expect 400/404 | 文件相关或路径参数 | GET /api/file/path?name=../../etc/passwd → 400/404 |
| | rate limit → expect 429 | 高频访问接口 | 1s 内 20+ 次 GET /api/search → 429 |
| | large payload → expect 413 | POST/PUT 接口 | POST /api/user 传 100MB body → 413 |
| | timeout → expect 504 或 graceful fallback | 调用外部服务的接口 | POST /api/external/call 等待 60s+ → 504 or fallback |

## 规则匹配算法

对 detector 识别的每个接口 `interfaces[i]`，应用以下条件匹配：

```
rule_N1_1: interface.request.fields 中存在 required=true → 生成缺字段规则
rule_N1_2: interface.request.fields 中存在 nullable=false → 生成 null 规则
rule_N1_3: interface.request.fields 中存在 type="Integer/Long/Boolean" → 生成 wrong type 规则
rule_N1_4: Entity columns 中存在 @Size/@Min/@Max → 生成 boundary 规则
rule_N1_5: 所有 string type 的 path/body/query param → 生成 sql 注入/xss 规则
rule_N2_1: interface.auth_required == true → 生成 anonymous 规则
rule_N2_2: SecurityConfig 存在 hasRole/hasAuthority → 生成 insufficient role 规则
rule_N2_3: auth.expiration_ms != null → 生成 expired token 规则
rule_N3_1: interface.db.tables_touched 存在 FK 引用 → 生成 FK not found 规则
rule_N3_2: 同表 write→read 依赖（ODG 边 type=db_write_read）→ 生成 "前置状态不满足" 规则
rule_N3_3: Entity 存在 unique=true → 生成 duplicate create 规则
rule_N4_1: interface.db.tables_touched 包含 INSERT/UPDATE → 生成 idempotency 规则
rule_N5_1: path param 包含 file/path/name → 生成 path traversal 规则
```

## N6 等价类划分（Equivalence Partitioning）

对接口每个请求字段，根据类型 + 约束自动推导出**系统的等价类**，每个等价类至少覆盖一条负向场景。

### 各类型等价类模板

| 字段类型 | 约束来源 | 有效等价类 | 无效等价类（负向场景源） |
|---------|---------|-----------|------------------------|
| **String** | `@Size(min,max)` | len ∈ [min, max] | len = min-1, len = max+1, len = 0（空串）|
| **String** | `@Pattern(regex)` | 匹配 regex | 不匹配 regex 的字符串 |
| **String** | `@Email` | 符合 email 格式 | `"not-an-email"`, `"a@"`, `"@b.com"`, `"a@b"` |
| **String** | 无约束 | 任意非空串 | `""`（空串）, `"   "`（纯空格）|
| **Integer/Long** | `@Min(a) @Max(b)` | value ∈ [a, b] | value = a-1, value = b+1, value = 0（可选）|
| **Integer/Long** | 只有 `@Min(a)` | value ≥ a | value = a-1, value = -1（如果 a > 0）|
| **Integer/Long** | 只有 `@Max(b)` | value ≤ b | value = b+1, value = Integer.MAX_VALUE+1（溢出）|
| **Integer/Long** | 无约束 | 任意 int | value = Integer.MIN_VALUE-1, value = Long.MAX_VALUE+1（溢出）|
| **Boolean** | — | true, false | `"true"`（字符串而非布尔）|
| **Enum** | `@Valid + enum` | 枚举值之一 | 不存在的枚举值字符串 |
| **Array** | `@Size(min,max)` | len ∈ [min, max] | len = min-1, len = max+1 |
| **Array** | 无约束 | 任意数组 | 空数组 `[]`（如果 @NotNull）|
| **Object** | `@Valid` | 完整合法嵌套 | `{}`（空对象）, null |

### 推导规则（LLM 自动化）

```
对每个 interface.request.fields[j]:
  constraints = detector 已提取的 @Size/@Min/@Max/@Pattern/@Email/@NotNull/@NotBlank
  field_type = detector 已提取的 Java 类型

  等价类[] = []
  if field_type == String:
    if constraints has @Size(min=m, max=n):
      等价类 += [str_len_eq_m_minus_1, str_len_eq_n_plus_1, str_len_eq_0]
    if constraints has @Pattern(regex):
      等价类 += [str_not_match_regex]
    if constraints has @Email:
      等价类 += [str_not_email_format]
  elif field_type in (Integer, Long, Short, Byte):
    if constraints has @Min(a): 等价类 += [int_eq_a_minus_1]
    if constraints has @Max(b): 等价类 += [int_eq_b_plus_1]
    if field_type == Integer: 等价类 += [int_overflow_minus_1]
    if field_type == Long: 等价类 += [long_overflow_minus_1]
  ...

  每个等价类 → 一条 negative scenario yaml step
  expected_status 大多数 = 400 (validation error)
```

### 产出的 scenario yaml 结构

```yaml
# negative-scenarios/equivalence/POST_api_user.yaml
name: "POST /api/user 等价类负向覆盖"
interface: "POST /api/user"
strategy: equivalence-partitioning
steps:
  - name: "eq_email_size_minus1"
    method: POST
    path: /api/user
    request:
      body:
        email: ""               # @NotBlank → 空串等价类
        name: "合法名字"
    assertions:
      status_code: 400
      jsonpath:
        - path: "$.errors[?(@.field=='email')]"
          operator: exists
    equivalence_class: "String_NotBlank_empty"
```

---

## N7 边界值精细化（Boundary Value Analysis）

在 N1 的 boundary value 基础上，进一步采用**两值法**（min, min+1, nom, max-1, max）来生成更密集的边界测试用例，避免遗漏浮点精度、整数溢出等隐蔽 bug。

### 各类型边界点公式

| 类型 | 约束 | 边界点（负向）| 备注 |
|------|------|-------------|------|
| **int 字段** | `@Min(m) @Max(n)` | m-1, n+1 | 核心边界 |
| **int 字段** | 同上 + `nullable=false` | m-1, n+1, null | null 作为边界 |
| **float/double** | `@DecimalMin(m) @DecimalMax(n)` | m-0.01, n+0.01 | 浮点精度 |
| **String** | `@Size(min=m, max=n)` | len=m-1, len=n+1, len=0 | 空串单独处理 |
| **String @Size(max=n)** | 只有上界 | len=n+1, len=Integer.MAX_VALUE | 超长 OOM 测试 |
| **Array** | `@Size(min=m, max=n)` | len=m-1, len=n+1 | — |
| **BigDecimal** | `@DecimalMin(m)` | m - 0.001 | 精度敏感 |
| **LocalDate** | 无显式约束 | 1970-01-00, 1970-02-30, 9999-12-32 | 非法日期 |

### 自动生成边界值的 helper 函数

```
函数 generate_boundary_values(field):
    values = []
    t = field.type; c = field.constraints

    if t in (Integer, Long, Short, Byte):
        if c.min != null:  values.append(c.min - 1)
        if c.max != null:  values.append(c.max + 1)
        if c.min != null and c.min > 0: values.append(0)      # 零作为"特殊边界"
    elif t in (Float, Double, BigDecimal):
        if c.min != null:  values.append(c.min - 0.001)
        if c.max != null:  values.append(c.max + 0.001)
    elif t == String:
        if c.min != null:  values.append("x" * (c.min - 1))
        if c.max != null:  values.append("x" * (c.max + 1))
        values.append("")
    elif t in (LocalDate, LocalDateTime):
        values.append("1970-01-00")
        values.append("9999-12-32")

    return values   # 每个 value → 一条 negative step
```

---

## N8 类型系统滥用（Type System Abuse）

这些是纯接口自动化最容易遗漏的维度：**JSON 层传入与 Java 字段类型不匹配的值**，验证 Jackson/Gson 反序列化的健壮性。

### 类型不匹配矩阵

| JSON 传入 \ Java 字段类型 | String | Integer | Long | Boolean | Double | Object | Array |
|--------------------------|--------|---------|------|---------|--------|--------|-------|
| `"123"` (字符串数字) | ✅ | ⚠️ 宽松接受 | ⚠️ | ⚠️ "true" | ⚠️ | ❌ | ❌ |
| `123` (数字给 String) | ⚠️ 强制转 | ✅ | ✅ | ❌ | ✅ | ❌ | ❌ |
| `true/false` (布尔给数字) | ❌ | ❌ | ❌ | ✅ | ❌ | ❌ | ❌ |
| `null` | ⚠️ 400/跳过 | ⚠️ 400 | ⚠️ 400 | ⚠️ | ⚠️ | ✅ (nullable) | ⚠️ |
| `[]` (数组给对象) | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | ⚠️ 类型不对 |
| `{}` (对象给基础类型) | ❌ | ❌ | ❌ | ❌ | ❌ | ⚠️ 嵌套不对 | ❌ |
| `Infinity` / `NaN` | — | — | — | — | ⚠️ 反序列化失败 | — | — |

> ✅ = 正常接受 / ❌ = 预期 400 / ⚠️ = 取决于配置（需要验证）

### Jackson 反序列化的隐蔽坑

| 传入 | 情况 | 预期行为 |
|------|------|---------|
| `{"age": "abc"}` | String → Integer 字段 | 400 Bad Request |
| `{"age": 128}` | 溢出 byte 字段 (Byte.MAX=127) | 400 或运行时异常 |
| `{"name": null}` | @NotBlank String 字段 | 400 |
| `{"enumField": "UNKNOWN_VALUE"}` | JSON 值不在 Java enum 中 | 400 或反序列化为 null |
| `{"date": "not-a-date"}` | String → LocalDate 字段 | 400 |
| `{"id": 99999999999999999}` | 超过 JavaScript Number 精度 → 被四舍五入 | 前端自动补全时丢失精度（这个是兼容性问题，不一定能检测到）|

### negative scenario yaml 示例

```yaml
name: "POST /api/order/submit 类型系统滥用"
interface: "POST /api/order/submit"
strategy: type-system-abuse
steps:
  - name: "type_age_string_for_integer"
    method: POST
    path: /api/order/submit
    request:
      body:
        age: "not_a_number"
    assertions:
      status_code: 400
      jsonpath:
        - path: "$.errors"
          operator: exists
    abuse_pattern: "string_to_integer"

  - name: "type_name_null_for_notblank"
    method: POST
    path: /api/order/submit
    request:
      body:
        name: null
    assertions:
      status_code: 400
    abuse_pattern: "null_to_notblank_string"
```

---

## 规则匹配算法（完整版，含 N6/N7/N8）

```
=== N1~N5 原有规则 ===
rule_N1_1: interface.request.fields.required=true         → missing field
rule_N1_2: interface.request.fields.nullable=false        → null field
rule_N1_3: interface.request.fields.type in (Integer, etc) → wrong type
rule_N1_4: Entity 有 @Size/@Min/@Max                       → boundary
rule_N1_5: 所有 string param                                → sql/xss
rule_N2_1: auth_required=true                              → anonymous
rule_N2_2: SecurityConfig has hasRole                      → insufficient role
rule_N2_3: auth.expiration_ms != null                       → expired token
rule_N3_1: db.tables_touched 有 FK 引用                    → FK not found
rule_N3_2: ODG 边 type=db_write_read                       → 前置状态
rule_N3_3: Entity 有 unique=true                           → duplicate create
rule_N4_1: tables_touched 包含 INSERT/UPDATE               → idempotency
rule_N5_1: path param 含 file/path/name                    → path traversal

=== N6 等价类划分（新增）===
rule_N6_1: field.type=String + @Size(min,max)              → 3 条边界等价类
rule_N6_2: field.type=String + @Pattern/@Email             → 1 条不匹配等价类
rule_N6_3: field.type in (Integer,Long,Short,Byte) + @Min/@Max → 边界等价类
rule_N6_4: field.type=Enum                                 → 1 条不存在值等价类
rule_N6_5: field.type=Array + @Size(min,max)               → 2 条长度等价类

=== N7 边界值精细化（新增）===
rule_N7_1: field.type in (Integer,Long) + 有约束             → min-1, max+1, 溢出各 1 条
rule_N7_2: field.type in (Float,Double,BigDecimal)          → min-0.001, max+0.001
rule_N7_3: field.type=String + @Size(max=n) 无 min          → len=0, len=n+1, len=MAX
rule_N7_4: field.type in (LocalDate,LocalDateTime)          → 2 条非法日期

=== N8 类型系统滥用（新增）===
rule_N8_1: field.type=Integer/Long + 存在                 → "string_number", "boolean", "null" 不匹配
rule_N8_2: field.type=String + 存在                        → number, boolean, array, object 不匹配
rule_N8_3: field.type=Enum + 存在                           → 不存在的字符串值
rule_N8_4: field.type=Object + 存在（嵌套 DTO）              → 用原始类型传入
rule_N8_5: 所有字段                                         → null 传入验证 @NotNull
```

---

## 输出格式（补充 api_registry.json）

```json
{
  "interfaces": [
    {
      "id": "POST /api/user",
      "negative_scenarios": [
        {
          "rule": "N1_1",
          "description": "missing required field",
          "param_override": { "email": null },
          "expected_status": 400,
          "evidence": "interfaces[i].request.fields[j].required=true"
        },
        {
          "rule": "N3_3",
          "description": "duplicate email violates unique constraint",
          "param_override": { "email": "already@exists.com" },
          "expected_status": 409,
          "evidence": "users.email unique=true"
        },
        {
          "rule": "N6_1",
          "description": "email length = min-1 violates @Size(min=5,max=50)",
          "param_override": { "email": "a@b" },
          "expected_status": 400,
          "equivalence_class": "String_Size_minus_1",
          "evidence": "users.email @Size(min=5, max=50)"
        },
        {
          "rule": "N7_1",
          "description": "age = min-1 violates @Min(0)",
          "param_override": { "age": -1 },
          "expected_status": 400,
          "boundary": "min-1",
          "evidence": "users.age @Min(0)"
        },
        {
          "rule": "N8_1",
          "description": "age field receives string instead of integer",
          "param_override": { "age": "not_a_number" },
          "expected_status": 400,
          "abuse_pattern": "string_to_integer",
          "evidence": "users.age type=Integer"
        }
      ]
    }
  ]
}
```
