# DTO/Entity 字段约束提取规则

> detector Step 4（表结构+FK链）和 Step 2（接口扫描）中，从 Java 源码精确提取字段约束，
> 写入 api_registry.json 的 `interfaces[].request.fields[]` 和 `tables[].columns[]`。
> 约束的完整度直接影响：Pairwise 组合覆盖的枚举值精度、负向场景（N6/N7/N8）的自动生成、
> schema_validator.py 的校验严格度。

## 提取优先级（按精确度排序）

| 来源 | 精确性 | 提取内容 |
|------|--------|---------|
| **`@Min/@Max/@DecimalMin/@DecimalMax`** | 🟢 高 | min/max 数值边界 |
| **`@Size(min,max)`** | 🟢 高 | String/Array/Collection 的 minLength/maxLength 或 minItems/maxItems |
| **`@NotNull` / `@NotBlank` / `@NotEmpty`** | 🟢 高 | required = true |
| **`@Pattern(regex)`** | 🟢 高 | pattern 正则表达式 |
| **`@Email`** | 🟢 高 | pattern = email 格式正则 |
| **`@Negative / @Positive / @NegativeOrZero / @PositiveOrZero`** | 🟢 高 | min/max 精确推导 |
| **`@EnumName` / Java enum** | 🟢 高 | enum_values 数组 |
| **`@Column(nullable=false, unique=true, length=N, precision=N, scale=N)`** | 🟢 高 | DB 层约束 |
| **`@ColumnDefinition` / `@Check` / `@Constraint`** | 🟡 中 | DB 层 CHECK 约束（需解析 SQL）|
| **类型推导**（Integer → min/max 范围，String → 默认 @Size(max=255)）| 🟡 中 | 类型层面合理默认值 |
| **无任何注解** | 🔴 低 | 标记为 constraints={}，留空 |

## 注解 → JSON 约束的映射表

### Bean Validation 注解

```java
// === 数值类 ===
@Min(0)           → constraints: { minimum: 0 }
@Max(100)         → constraints: { maximum: 100 }
@DecimalMin("0.01") → constraints: { minimum: 0.01 }
@DecimalMax("999.99") → constraints: { maximum: 999.99 }
@Negative         → constraints: { maximum: -1, exclusive_max: true }
@Positive         → constraints: { minimum: 1, exclusive_min: true }
@NegativeOrZero   → constraints: { maximum: 0 }
@PositiveOrZero   → constraints: { minimum: 0 }

// === 字符串类 ===
@Size(min=3, max=50) → constraints: { min_length: 3, max_length: 50 }
@Length(min=5, max=20) → constraints: { min_length: 5, max_length: 20 }   // Hibernate Validator
@Pattern(regex="[a-z]+") → constraints: { pattern: "[a-z]+" }
@Email            → constraints: { pattern: email_regex, is_email: true }
@NotBlank         → constraints: { not_blank: true, required: true }
@NotEmpty         → constraints: { not_empty: true, required: true }

// === 必填类 ===
@NotNull          → constraints: { required: true, nullable: false }
@NotBlank         → constraints: { required: true, nullable: false, min_length: 1 }
@NotEmpty         → constraints: { required: true, min_length: 1 }

// === 枚举 ===
// Java enum + @Valid → constraints: { enum_values: ["A","B","C"], java_enum: true }

// === 日期 ===
@Past             → constraints: { date_range: "past" }
@Future           → constraints: { date_range: "future" }
```

### JPA @Column 注解

```java
@Column(nullable=false)         → nullable: false
@Column(unique=true)           → unique: true
@Column(length=100)            → max_length: 100
@Column(precision=10, scale=2) → constraints: { precision: 10, scale: 2, max_value: 99999999.99 }
@Column(name="user_id")        → db_column: "user_id"
```

### 复合约束（自动展开）

```java
// 场景: @NotNull + @Size(min=3, max=50) 同时存在
// → 自动展开为:
constraints: {
  required: true,
  nullable: false,
  min_length: 3,
  max_length: 50
}

// 场景: @Min(1) + @Max(100) 同时存在
// → 自动推导:
constraints: {
  minimum: 1,
  maximum: 100
}
```

## 类型层面合理默认值（兜底规则）

当字段没有任何约束注解时，根据 Java 类型赋予合理默认值（这些默认值标记 `evidence_kind=inference`）：

| Java 类型 | 默认约束 | 备注 |
|-----------|---------|------|
| `String` | `max_length: 255`（对应 `varchar(255)`）| 常见 JPA 默认 |
| `Integer` / `int` | `minimum: -2147483648, maximum: 2147483647` | Integer 范围 |
| `Long` / `long` | `minimum: -9223372036854775808, maximum: 9223372036854775807` | Long 范围 |
| `Short` / `short` | `minimum: -32768, maximum: 32767` | — |
| `Byte` / `byte` | `minimum: -128, maximum: 127` | — |
| `Float` | — | 无合理默认范围 |
| `Double` | — | 无合理默认范围 |
| `BigDecimal` | — | 取决于 precision/scale |
| `Boolean` / `boolean` | — | enum_values: [true, false] |
| `LocalDate` / `LocalDateTime` | — | 日期范围太广 |
| 自定义 Enum | `enum_values: [枚举常量名列表]` | 通过反射或源码 AST 提取 |
| `List<T>` / `Set<T>` | — | 除非有 @Size |

## 嵌套 DTO 约束展开

```java
// Controller: @RequestBody @Valid UserCreateDTO dto
// UserCreateDTO 内部有: AddressDTO address (嵌套)
// AddressDTO 有 @NotBlank String street, @Min(1) Integer number

// 提取结果:
interfaces[i].request.fields: [
  { name: "email", type: "String", constraints: { required: true, pattern: email_regex, ... } },
  { name: "address.street", type: "String", constraints: { required: true, min_length: 1 }, nested: true },
  { name: "address.number", type: "Integer", constraints: { minimum: 1 }, nested: true }
]
```

> 嵌套字段用 `.` 分隔的扁平路径展开，Pairwise 和负向场景可以精确到嵌套层级。
> 嵌套深度超过 3 层时只展开到第 3 层，更深层标记为 `deep_nested: true`。

## OpenAPI schema 生成映射

api_registry 的 constraints → OpenAPI 3.0 schema 关键字：

| registry.constraints | OpenAPI keyword |
|---------------------|----------------|
| `required: true` | 加入 `required` 数组 |
| `min_length` | `minLength` |
| `max_length` | `maxLength` |
| `pattern` | `pattern` |
| `minimum` | `minimum` |
| `maximum` | `maximum` |
| `exclusive_min` | `exclusiveMinimum: true` (OAS 3.1) 或 `minimum + exclusiveMinimum` (OAS 3.0) |
| `enum_values` | `enum` |
| `precision + scale` | 推导 `maximum` |

## 质量自检清单（detector Step 7）

对每个接口，检查约束提取完整度：

```
□ 所有 required=true 的字段是否都有 @NotNull/@NotBlank/@NotEmpty 或 JPA nullable=false 证据？
□ 所有 String 字段是否都有 min_length 或 max_length（哪怕是推断的 255）？
□ 所有有 @Min/@Max 的字段是否 constraints 中都有 minimum/maximum？
□ 所有 Java enum 字段是否都有 enum_values？
□ 所有 ID 字段（命名含 id/Id/ID）是否标记为 required + 有合理的类型约束？
□ 嵌套 DTO 是否展开到至少 2 层？
□ 推断的默认值是否都标记了 evidence_kind=inference？
□ 是否有"看起来应该有约束但源码中找不到"的存疑点 → doubtful_points.md？
```
