# 安全注意事项

runner 在执行自动化场景时，以下安全红线必须遵守。这些规则自动内置，也可被用户配置覆盖（有显式确认）。

## 1. 环境隔离

| 规则 | 说明 |
|------|------|
| **禁止对生产环境直接执行** | runner 启动时检查 `base_url` 是否包含 `prod` / `production` / 真实域名，命中则报错退出 |
| **必须使用测试数据库** | db_asserts 的 DB 连接配置必须是独立的测试库，禁止指向生产库 |
| **测试账号独立** | auto_login 创建的账号用户名必须带 `test-` / `qa-` 前缀，方便 teardown 清理 |

## 2. 禁止的 HTTP 方法 + 路径组合

以下组合会导致 runner 拒绝执行或发出 **FATAL** 警告：

| 方法 | 路径模式 | 原因 |
|------|----------|------|
| DELETE | `/api/users/**` | 大规模删除用户 |
| POST | `/api/admin/**` | 非管理员创建后台资源 |
| PUT | `/api/config/**` | 修改系统配置 |
| 任意 | `/actuator/**` | Spring Boot Actuator 暴露内部信息 |
| 任意 | `/actuator/env` / `/actuator/configprops` | 泄露配置（含 DB 密码、JWT Secret） |
| 任意 | `/_metrics` / `/health` 以外的 Actuator | |

## 3. DB 安全

| 规则 | 说明 |
|------|------|
| **db_asserts 只允许 SELECT** | db_asserts 中的 query 字段只能是 SELECT，禁止 INSERT/UPDATE/DELETE/DROP/TRUNCATE |
| **teardown 的清理 SQL 必须有 WHERE 条件** | 禁止 `DELETE FROM projects`（全表删），必须 `DELETE FROM projects WHERE ...` |
| **DB 凭据加密存储** | runner 配置文件中的 DB 密码必须是环境变量引用或加密后的值 |
| **连接池上限 5** | 测试环境 DB 连接池默认不超过 5，避免拖垮测试库 |

## 4. Token / 凭据安全

| 规则 | 说明 |
|------|------|
| **禁止在 scenario yaml 中硬编码生产 Token** | runner 启动时扫描 yaml 文件中的 `eyJhbG` / `Bearer ` 字样，命中则报错 |
| **Token 仅注入 Header** | 禁止把 Token 放入 URL query string（会被日志/代理记录） |
| **执行完毕后清空变量池中的 Token** | 避免内存泄漏时泄露 |
| **execution_report 中 Token 脱敏** | response body 中的 token 字段自动截断为 `****...****` |

## 5. 文件系统安全（当有文件上传接口时）

| 规则 | 说明 |
|------|------|
| **禁止上传可执行文件** | `.exe` / `.sh` / `.bat` / `.jar` / `.war` 禁止 |
| **禁止上传超大文件** | 默认上限 10MB，可配置但上限 100MB |
| **上传文件必须是测试专用** | runner 内置生成测试图片/PDF/文本的 fixture，禁止引用本地真实文件路径 |

## 6. Repair Agent 安全

| 规则 | 说明 |
|------|------|
| **非幂等接口禁止自动重跑** | POST/PUT/PATCH/DELETE 即使 5xx 也只允许手动重试 |
| **re_login_token 有速率限制** | 同一 credentials 1s 内最多登录 1 次 |
| **所有 Repair 行为写入 execution_report** | 事后可审计 |

## 7. 日志安全

| 规则 | 说明 |
|------|------|
| **敏感字段脱敏** | 日志中 `password` / `secret` / `token` / `apiKey` / `Authorization` 等字段值自动替换为 `***` |
| **DB 密码不出现在日志** | 即使 DB 连接失败，错误信息中也脱敏 |
| **execution_report.json 默认不记录完整 response body** | 超过 10KB 自动截断，可用配置开启完整记录 |