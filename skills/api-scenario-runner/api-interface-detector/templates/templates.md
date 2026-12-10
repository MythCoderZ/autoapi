# 输出文件模板

## 1. knowledge_base.markdown.tpl（人类可读知识库）

```markdown
# API 知识库 — {{project_name}}

> 扫描时间：{{generated_at}}  
> 后端路径：{{project_path}}  
> 数据库：{{db_type}} / {{db_name}}  
> 接口总数：{{total_interfaces}}（异步 {{async_count}}）

---

## 一、接口全景（按 Controller 分组）

### {{controller_name}}

| Method | Path | Auth | DB 写 | 异步 | Source |
|--------|------|------|-------|------|--------|
| {{method}} | {{path}} | ✅/❌ | {{tables_touched}} | ✅/❌ | {{location}} |

**鉴权规则**：{{auth_rule_for_this_controller}}

---

## 二、数据库全景

| 表名 | Entity | 关键列 | PK | FK 来源 |
|------|--------|--------|----|---------|
| {{table}} | {{entity}} | {{columns}} | 🆔 {{pk_col}} | {{fk_from}} |

**跨表 FK 链**：{{cross_table_fks}}

**无 FK 但有语义关联**：{{semantic_links}}

---

## 三、异步接口标记

| 接口 | 异步方式 | 依赖轮询接口 |
|------|----------|--------------|
| {{api_id}} | @Async / CompletableFuture / DeferredResult | {{polling_api_id}} |

---

## 四、鉴权规则

### JWT 配置
- Header: `{{jwt_header}}`
- Prefix: `{{jwt_prefix}}`
- Secret 来源：{{secret_source}}
- 过期：{{expiration_ms}}ms

### permitAll 接口清单
{{permit_all_list}}

### 受保护接口统计
{{protected_list}}

---

## 五、跨表依赖 + 参数流转

### 参数流转链
{{param_flows_mermaid}}

---

## 六、存疑点清单 ⚠️

| # | 类别 | 描述 | 影响 | 建议 |
|---|------|------|------|------|
| 1 | 字段标记 @Transient 但出现在 API response | {{doubtful_point_1}} | {{impact_1}} | {{suggestion_1}} |
| 2 | SecurityConfig 缺失 | ... | ... | ... |
```

## 2. auth_flow.template.json（自动登录配置）

```json
{
  "register_endpoint": "POST /api/auth/register",
  "login_endpoint": "POST /api/auth/login",
  "token_in_response": "data.token",
  "token_header": "Authorization",
  "token_prefix": "Bearer ",
  "protected_patterns": [
    "/api/projects/**",
    "/api/graphs/**"
  ],
  "default_credentials_template": {
    "username": "{{random_string}}",
    "email": "{{uuid}}@test.com",
    "password": "{{password_strategy}}"
  }
}
```

## 3. param_flows.template.json（参数流转模板）

```json
[
  {
    "from": { "api": "POST /api/auth/register", "field": "data.id" },
    "to":   { "api": "GET  /api/users/{id}",   "param": "path.id" },
    "transform": "identity"
  },
  {
    "from": { "api": "POST /api/auth/login",    "field": "data.token" },
    "to":   { "api": "*",                       "param": "header.Authorization" },
    "transform": "Bearer {value}"
  }
]
```