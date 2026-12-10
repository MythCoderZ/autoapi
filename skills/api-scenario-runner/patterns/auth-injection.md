# 鉴权注入规则

runner 处理 `steps[].auth_ref` 时有四种策略，按声明 + auth_flow 配置自动选择。

## 四种鉴权策略

### 1. static — 静态 Token

```yaml
steps:
  - name: call_protected_api
    auth_ref: Bearer eyJhbGciOiJIUzI1NiIs...
```

- **触发**：auth_ref 的值以 `Bearer ` / `Basic ` 开头
- **runner 行为**：直接注入到 `Authorization` Header
- **风险**：硬编码 Token 过期后需要手动更新，**不推荐在生产场景使用**

### 2. auto_login — 自动登录流程（最推荐）

```yaml
roles:
  - name: default
    auth:
      strategy: auto_login
      credentials:
        username: "test-user-{uuid}"
        email: "test-{uuid}@qa.local"
        password: "TestPass@123"
```

**执行流程**：
```
Step A: 调 detector 产出的 auth_flow.register_endpoint
        → 用 credentials 创建新账号
Step B: 调 auth_flow.login_endpoint
        → 从 response 的 auth_flow.token_in_response 提取 token
Step C: 后续所有 auth_required 的 step，注入 token 到
        auth_flow.token_header + auth_flow.token_prefix + token_value
```

runner 启动时读取 registry.auth_flow 配置自动识别 register/login endpoint 和 token 提取路径。

### 3. extract_reuse — 复用前面 step 提取的 Token

```yaml
steps:
  - name: login
    method: POST
    path: /api/auth/login
    extract:
      - name: my_token
        jsonpath: "$.data.token"

  - name: call_api
    method: GET
    path: /api/projects
    auth_ref: my_token    # 直接引用 variables 中或 extract 出来的变量名
```

- **触发**：auth_ref 的值是 variables 池中已定义的变量名（或前面 step extract 出来的名字）
- **runner 行为**：用 `${my_token}` 查找变量池 → 找到值 → 按 auth_flow 的 token_header/prefix 注入

### 4. permitAll — 无需鉴权

```yaml
steps:
  - name: public_endpoint
    method: GET
    path: /api/public/health
    # auth_ref 字段完全省略
```

- **触发**：auth_ref 未声明
- **runner 行为**：不注入任何鉴权 Header
- **校验**：runner 启动时会对比 detector registry 中该接口的 `auth_required` 字段——
  若 registry 标记为 `auth_required=true` 但 scenario 未声明 auth_ref → **启动前报错**（避免 401 浪费一次执行）

## Token 过期处理

| 情况 | runner 行为 |
|------|------------|
| auth_flow 中有 expiration_ms | 计算当前时间 vs 过期时间 → 提前 5min 自动 re-login |
| auth_flow 中无 expiration_ms（安全配置缺失） | 每次遇到 401/403 时自动触发 re-login（Repair Agent 行为） |
| re-login 仍然失败 | step 标记 failed，Repair Agent 升级为 abort |

## 多角色场景

当 scenario yaml 中有多个 `roles[]` 时：
1. runner 为每个 role 独立建立变量池（token 变量相互隔离）
2. 每个 role 独立执行场景，产出独立的 execution_report
3. 典型场景：admin 角色 + normal user 角色 → 验证越权行为