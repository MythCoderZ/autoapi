# 存疑点自动识别规则

detector 扫描时按下列规则标记存疑点，写入 knowledge_base.md 的「六、存疑点清单」和 api_registry.json 的 doubts 字段。

## 识别规则表

| # | 触发条件 | 类别 | 推断影响 | 建议操作 |
|---|----------|------|----------|----------|
| 1 | Entity 字段标 `@Transient` 但出现在 API response（ResponseEntity 泛型直接是该 Entity） | 字段排除 | 序列化时该字段丢失 → 前端读不到 | 人工确认：@Transient 是否应为 @JsonIgnore，或是否需要 DTO 隔离 |
| 2 | Service 方法体无任何 Repository / JdbcTemplate 调用 | 纯计算 / 外部 API | DB 断言可能误判（以为没 DB 操作） | 人工确认是否调用了外部服务 |
| 3 | 找不到任何 `@EnableWebSecurity` 类 | 鉴权缺失 | 所有接口被标记为 auth_required=false | 人工确认是否无鉴权或配置在网关层 |
| 4 | Controller 方法参数类型既非 DTO 也非基本类型（如 `MultipartFile` / `Principal`） | 特殊入参 | body_fields 不完整 | 人工补充 multipart/form-data 结构 |
| 5 | Repository 方法命名不符合规范（既非 findBy 也非 @Query） | 自定义操作 | DB 操作类型推断不准 | 人工阅读源码确认 |
| 6 | 跨表写操作（两个以上表）但 Service 方法无 `@Transactional` | 事务缺失 | 可能存在部分写入 → DB 断言设计需考虑 | 人工确认是否存在隐式事务 |
| 7 | 同一 Controller 方法内出现多种 HTTP 状态码返回路径（如 ResponseEntity.ok / ResponseEntity.badRequest / ResponseEntity.status(403)） | 多分支响应 | response.status_codes 集合需全部枚举 | 确保所有分支都在 assertions 中覆盖 |
| 8 | 接口 path 含通配符或运行时拼接（如 `return "/api/" + dynamicPrefix`） | 动态路径 | 静态扫描无法捕获 | 人工补录或让前端扫描反向定位 |
| 9 | DTO 嵌套 DTO（如 `UserDetail { User user; List<Role> roles; }`）但内层 DTO 也有 @RequestBody 注解 | DTO 嵌套 | body_fields 需递归展开 | 扫描时递归解析 |
| 10 | permitAll 的 `/api/auth/login` 返回体无 token / jwt / access 字段 | 自动登录失败 | auto_login 闭环断掉 | 人工确认 Token 是 Header 返回还是 Cookie 写入 |
| 11 | 两次扫描间接口被移除（Drift 检测） | 破坏性变更 | 现有场景可能 404 | Breaking Change 流程处理 |
| 12 | 同一张表被多个 Service / Repository 操作但命名不一致（如 projectRepository.save vs projectJdbcTemplate.update） | 多路径写 | DB 断言需覆盖所有写入路径 | 人工确认是否有数据竞争 |
| 13 | 使用 `@Query(nativeQuery = true)` + 动态 SQL 拼接 | 原生 SQL | 静态分析可能漏过表引用 | 人工阅读 SQL |
| 14 | 前端扫描有调用但后端无对应 Controller 映射 | 孤儿前端调用 | 可能是网关转发或 path 变量拼接 | 人工确认路由映射 |
| 15 | Entity 使用 Lombok `@Data` 等导致字段 setter/getter 自动生成 | 自动生成 | 不影响（但要知道 getter 是自动的） | 可忽略 |

## 存疑点输出格式（knowledge_base.md 末尾）

```markdown
## 六、存疑点清单 ⚠️

| # | 类别 | 描述 | 影响 | 建议 | 涉及文件 |
|---|------|------|------|------|----------|
| 1 | 字段 @Transient | Graph 模型 nodes / edges 字段标 @Transient 但 ResponseEntity 直接返回 Graph | 序列化时丢失 | 人工确认 DTO 隔离 | Graph.java, GraphController.java |
| 2 | 事务缺失 | GraphService.generateGraph 同时写 graphs + nodes + edges 三张表，但无 @Transactional | 部分写入风险 | 人工确认隐式事务 | GraphService.java |
| 3 | SecurityConfig 缺失 | 全项目未找到 @EnableWebSecurity 类 | 所有接口 auth_required=false | 人工确认网关层 | 全局搜索结果 |
```