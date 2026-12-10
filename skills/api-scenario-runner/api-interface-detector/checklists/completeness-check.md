# Step 7 — 完整性自检清单

detector 扫描完成后，按下列清单逐项自检，确保知识库质量过关后才交给 modeler。

> **v5 说明**：ODG 依赖图构建、Drift 增量检测已独立为 `api-impact-analyzer` 的职责，
> 本清单只覆盖 detector 自己产出 api_registry.json + openapi.json 的质量自检。

## 1. 接口覆盖度

- [ ] 所有 `@RestController` / `@Controller` 类均已识别
- [ ] 所有 `@RequestMapping` 方法均已枚举（无遗漏）
- [ ] 每个接口的 HTTP method + path 已拼接正确（去双斜杠）
- [ ] 无 Controller 类下方法缺失的情况
- [ ] 前端扫描（若启用）与后端扫描的差异已记录

## 2. 请求/响应契约

- [ ] 每个接口的 `@RequestBody` DTO 字段已完整展开（含嵌套 DTO）
- [ ] 每个字段的 required 状态已从 Bean Validation 注解推断
- [ ] 每个接口的 `@PathVariable` / `@RequestParam` 已枚举
- [ ] 每个接口的主响应类型（`ResponseEntity<T>` 或直接 `T`）已提取
- [ ] 多个 response body type（如联合类型）已用 `|` 拼接，无遗漏

## 3. DB 操作映射

- [ ] 每个 Service 方法内调用的 Repository 方法均已追踪
- [ ] Repository 方法 → DB 操作（INSERT/READ/UPDATE/DELETE）映射准确
- [ ] 跨表写操作已全部标记（事务边界内 vs 外）
- [ ] Entity 类对应表名已正确（从 `@Table(name=)` 推断，若缺失则从类名+约定推断）
- [ ] `@Transient` 字段已排除（但需加入存疑点）
- [ ] 跨表 FK 关系已从 `@OneToMany/@ManyToOne/@JoinColumn` 推断
- [ ] MyBatis Mapper XML 中的 SQL 操作已映射（若项目使用 MyBatis）

## 4. 鉴权识别

- [ ] SecurityConfig 类已找到（若存在）
- [ ] permitAll / authenticated / hasRole 规则已提取
- [ ] JWT 相关类已识别（JwtAuthFilter / JwtUtil 等）
- [ ] JWT header / prefix 已从 Filter 代码推断
- [ ] login / register endpoint 已自动发现
- [ ] auto_login 流程可形成闭环（注册→登录→拿 token）

## 5. 存疑点上报

- [ ] `@Transient` 字段出现在 API response → 已上报
- [ ] Service 方法无 Repository 调用（可能纯计算或调用外部 API）→ 已上报
- [ ] SecurityConfig 缺失 → 已上报
- [ ] DTO 字段无类型信息 → 已上报
- [ ] 前端扫描有调用但后端无映射 → 已上报

## 6. 产物完整性

- [ ] ✅ `api_registry.json`（机器可读）
- [ ] ✅ `api_knowledge_base.md`（人类可读）
- [ ] ✅ `openapi.json`（OpenAPI 3.0 标准 Spec）

---

**自检不通过时**：在 knowledge_base.md 末尾的存疑点清单中明确标注哪些步骤需要人工介入，然后交给 modeler 时附上风险说明。
