# Java 注解匹配模式

扫描 Spring Boot 后端源码时，以下注解和关键字是识别不同层次组件的锚点。

## 1. Controller 层 — 接口入口识别

| 注解 / 关键字 | 匹配目标 | 捕获内容 |
|---|---|---|
| `@RestController` | REST 控制器类 | 类路径 → 所有方法 |
| `@Controller` | MVC 控制器类 | 同上（注意非 REST 可能返回视图） |
| `@RequestMapping("...")` | 类级别前缀 | 拼接到方法 path 前 |
| `@GetMapping("...")` | GET 方法 | path → HTTP GET |
| `@PostMapping("...")` | POST 方法 | path → HTTP POST |
| `@PutMapping("...")` | PUT 方法 | path → HTTP PUT |
| `@DeleteMapping("...")` | DELETE 方法 | path → HTTP DELETE |
| `@PatchMapping("...")` | PATCH 方法 | path → HTTP PATCH |

**path 拼接规则**：`class @RequestMapping` + `method @XxxMapping` → 合并后归一化（去双斜杠）。

## 2. 方法参数注解 — 识别输入来源

| 注解 | 来源 | registry 字段 |
|---|---|---|
| `@RequestBody` | HTTP Body JSON | `request.body_type` + `request.body_fields[]` |
| `@PathVariable("id")` | URL 占位符 | `request.path_params[]` |
| `@RequestParam("name")` | Query String / x-www-form-urlencoded | `request.query_params[]` |
| `@RequestHeader("X-Trace")` | HTTP Header | `request.query_params[]`（标注 source=header） |
| `@CookieValue("JSESSIONID")` | Cookie | `request.query_params[]`（标注 source=cookie） |
| `@Valid` + `@Validated` | 触发 Bean Validation | 扫描 DTO 内 `@NotNull @Size @Min` 等作为 required |

**无注解的简单参数**（如 `Long id`）→ 按 Spring 默认规则推断：基本类型 = `@RequestParam`，复杂类型 = `@ModelAttribute`。

## 3. DTO 字段注解 — 识别 Body 结构

| 注解 | 含义 | registry 字段 |
|---|---|---|
| `@NotNull` / `@NotBlank` / `@NotEmpty` | 必填 | `body_fields[].required = true` |
| `@Size(min=N, max=M)` | 长度约束 | `body_fields[].type + meta` |
| `@Min(N)` / `@Max(N)` | 数值约束 | `body_fields[].type + meta` |
| `@Email` | 邮箱格式 | `body_fields[].type = "email"` |
| `@Pattern(regexp=...)` | 正则约束 | `body_fields[].type + meta` |
| `@JsonProperty("name")` | JSON 字段别名 | `body_fields[].name = alias` |
| `@JsonIgnore` | 非序列化字段 | 跳过 |
| `@Setter(AccessLevel.NONE)` | 不可变字段 | 标记 `readonly = true` |

## 4. Response 注解 — 识别输出

| 注解 | 含义 | registry 字段 |
|---|---|---|
| `ResponseEntity<T>` | 泛型包装 | `response.primary_type = T` |
| `@ResponseStatus(HttpStatus.CREATED)` | 固定 HTTP 状态码 | `response.status_codes` 加入 201 |
| `@Produces("application/octet-stream")` | 文件下载 | `response.body_type_fixed = false`，标记 `content_type = binary` |
| `@Async` | 异步方法（Spring Async） | `async = true` |
| `CompletableFuture<T>` | Java 异步返回 | `async = true` |
| `DeferredResult<T>` | Servlet 异步 | `async = true` |

## 5. Service 层 — 业务逻辑

| 注解 | 含义 | 用途 |
|---|---|---|
| `@Service` | 业务服务类 | 追踪 Controller → Service 调用链 |
| `@Component` | 通用组件 | 同上 |
| `@Transactional` | 事务边界 | 标记 DB 写操作的事务范围 |

## 6. Entity 层 — 表结构

| 注解 | 含义 | registry 字段 |
|---|---|---|
| `@Entity` | JPA 实体类 | `tables[].entity` |
| `@Table(name="xxx")` | 指定表名 | `tables[].name` |
| `@Column(name="col", nullable=false)` | 列定义 | `tables[].columns[]` |
| `@Id` + `@GeneratedValue` | 主键自增 | `tables[].columns[].pk=true` |
| `@Transient` | 非持久化字段 | **不** 纳入表结构（存疑点来源） |
| `@OneToMany` / `@ManyToOne` | 外键关系 | `cross_table_deps[]` |
| `@JoinColumn(name="xxx_id")` | FK 列名 | `tables[].columns[].fk_from` |
| `@CreationTimestamp` / `@UpdateTimestamp` | 自动时间戳 | 标记 `auto_managed = true` |

## 7. 异常识别

| 异常类型 | 推断 HTTP 状态码 |
|---|---|
| `ResourceNotFoundException` / `EntityNotFoundException` | 404 |
| `BusinessException(code)` / `ServiceException(code)` | 4xx/5xx（看 code） |
| `MethodArgumentNotValidException`（`@Valid` 触发） | 400 |
| `DuplicateKeyException` / `DataIntegrityViolationException` | 409 或 400 |
| `AccessDeniedException` / 鉴权异常 | 403 |
| `UnauthorizedException` / `AuthenticationException` | 401 |

---

**实现提示**：上述模式表是静态扫描时的"规则库"。实际执行时按 `Controller → Service → Repository → Entity` 顺序递归下钻，不要只停留在 Controller 表面。