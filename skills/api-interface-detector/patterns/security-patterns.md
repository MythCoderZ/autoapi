# 安全配置识别模式

识别 Spring Security 配置和 JWT 实现，用于自动填充 `auth_rules`、`jwt_header`、`protected_patterns` 等字段。

## 1. SecurityConfig 类识别

```java
// 匹配 @Configuration + @EnableWebSecurity + extends WebSecurityConfigurerAdapter
@Configuration
@EnableWebSecurity
public class SecurityConfig extends WebSecurityConfigurerAdapter {

    @Override
    protected void configure(HttpSecurity http) throws Exception {
        http
            .csrf().disable()
            .authorizeRequests()
                .antMatchers("/api/auth/**").permitAll()   // ← permitAll
                .antMatchers("/api/admin/**").hasRole("ADMIN") // ← hasRole
                .anyRequest().authenticated()               // ← authenticated
            .and()
            .addFilterBefore(jwtAuthFilter, UsernamePasswordAuthenticationFilter.class);
    }
}
```

**提取规则**：
- `.antMatchers("/path/**").permitAll()` → `auth.rules[]` + `permit_all_patterns[]`
- `.antMatchers("/path/**").hasRole("XXX")` → `auth.rules[]` + reason
- `.antMatchers("/path/**").authenticated()` → 标记需认证
- `.anyRequest().authenticated()` → 兜底规则

新版本 Spring Security 可能使用 `.securityMatcher()` / `.requestMatchers()` API，同样需要识别。

## 2. JWT 自动发现

| 扫描目标 | 提取内容 |
|---|---|
| `JwtAuthFilter` / `TokenFilter` / 含 `extends OncePerRequestFilter` 的自定义 Filter | 从中读取 `Authorization` header 的解析逻辑 |
| `Bearer ` 前缀字符串出现 | `auth.jwt_prefix = "Bearer "` |
| `jwt.secret` / `jwt.secret-key` / `token.secret` 在 application.yml / properties 中 | 记录 secret 来源（**不记录明文值**） |
| `jjwt` / `io.jsonwebtoken` 依赖存在 | 确认使用 JJWT 库 |
| `JwtUtil` / `JwtService` / `TokenProvider` 类 | 追踪生成 Token 的位置 → 反推 login endpoint |

## 3. Auto-login 自动发现流程

```
Step 1: 找 permitAll 的 POST 接口（/api/auth/** 下的）
        → /api/auth/register  /api/auth/login  /api/auth/refresh

Step 2: 对 login endpoint，扫描其 response body 中含 token/jwt/access 的字段
        → auth_flow.token_in_response = "data.token" 或顶层 "token"

Step 3: 验证是否有 @AuthenticationPrincipal 或自定义 token 解析
        → auth_flow.token_header / token_prefix

Step 4: 对 register endpoint，看其 response 是否包含登录信息
        → 若包含 token → register 即登录；否则需先 register 再 login

Step 5: 扫描默认密码（开发常见的 admin/admin123, user/password）
        → 记录在 auth_flow.default_credentials_template（仅占位，不填充真实密码）
```

## 4. 存疑点触发

| 存疑点 | 规则 |
|---|---|
| **SecurityConfig 缺失** | 找不到任何 `@EnableWebSecurity` 类 → 可能无鉴权或配置在外部 |
| **permitAll 过于宽泛** | `antMatchers("/**").permitAll()` → 生产环境危险 |
| **JWT secret 硬编码** | `secret = "hardcoded-string"` 在 Java 代码中出现 |
| **无 CSRF 防护** | `.csrf().disable()` + Session 类型项目（非纯 REST） |
| **Token 无过期** | JwtUtil 中找不到 expiration 相关逻辑 |
| **HTTP-only Cookie 与 Header Token 混用** | 同时存在两种传递方式但 Filter 只解析一种 |