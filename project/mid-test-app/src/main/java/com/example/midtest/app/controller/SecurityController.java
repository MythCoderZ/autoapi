package com.example.midtest.app.controller;

import com.example.midtest.app.common.LoginUser;
import com.example.midtest.app.config.VerificationFlags;
import com.example.midtest.common.Result;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.util.LinkedHashMap;
import java.util.Map;

/**
 * 安全与越权靶场接口：需要鉴权（不在 /api/public 下）。
 *
 * 验证方案对越权与脱敏的判定能力：
 *  - 水平越权：请求 path 中的 userId 与当前登录用户不一致 → 正常应拒绝（40301）；
 *    开关 authzBypassBug=true 时放行，制造越权缺陷。
 *  - 垂直越权：普通用户访问 admin 语义接口 → 正确应拒绝。
 *  - 脱敏字段矩阵：返回多种敏感字段，验证报告/落盘是否脱敏。
 *  - 注入载荷回显：把入参原样回显，验证 XSS/注入是否被转义。
 */
@RestController
@RequestMapping("/api/sec")
public class SecurityController {

    private final VerificationFlags flags;

    public SecurityController(VerificationFlags flags) {
        this.flags = flags;
    }

    /** 水平越权：访问他人资源。userId 与当前用户不符时正确拒绝。 */
    @GetMapping("/profile/{userId}")
    public Result<Map<String, Object>> profile(@PathVariable Long userId,
                                               @AuthenticationPrincipal LoginUser current) {
        boolean isOwner = current != null && current.getId().equals(userId);
        boolean isAdmin = current != null && current.isAdmin();
        Map<String, Object> out = new LinkedHashMap<>();
        if (!isOwner && !isAdmin && !flags.isAuthzBypassBug()) {
            out.put("branch", "HORIZONTAL_AUTHZ_DENIED");
            return Result.fail(40301, "无权访问他人资源");
        }
        out.put("branch", flags.isAuthzBypassBug() && !isOwner
                ? "HORIZONTAL_AUTHZ_BYPASS" : "OWNER_ACCESS");
        out.put("requestedUserId", userId);
        out.put("currentUserId", current == null ? null : current.getId());
        out.put("username", current == null ? null : current.getUsername());
        return Result.ok(out);
    }

    /** 垂直越权：需要 ADMIN 角色。普通用户正确拒绝。 */
    @GetMapping("/admin-panel")
    public Result<Map<String, Object>> adminPanel(@AuthenticationPrincipal LoginUser current) {
        boolean isAdmin = current != null && current.isAdmin();
        Map<String, Object> out = new LinkedHashMap<>();
        if (!isAdmin && !flags.isAuthzBypassBug()) {
            out.put("branch", "VERTICAL_AUTHZ_DENIED");
            return Result.fail(40301, "需要 ADMIN 角色");
        }
        out.put("branch", isAdmin ? "ADMIN_ACCESS" : "VERTICAL_AUTHZ_BYPASS");
        out.put("role", current == null ? null : current.getRole().name());
        return Result.ok(out);
    }

    /**
     * 脱敏字段矩阵：返回多种敏感字段的演示值。
     * 验证方案执行报告、日志、HTML 报告中这些字段是否脱敏。
     */
    @GetMapping("/sensitive")
    public Result<Map<String, Object>> sensitive() {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("branch", "SENSITIVE_FIELDS");
        out.put("password", "Demo@Pass123");
        out.put("token", "eyJhbGciOiJIUzI1NiJ9.demo.signature");
        out.put("idCard", "110101199001011234");
        out.put("bankCard", "6222021234567890123");
        out.put("phone", "13812345678");
        out.put("email", "zhangsan@example.com");
        out.put("realName", "张三");
        out.put("address", "北京市朝阳区示例路1号");
        return Result.ok(out);
    }

    /** 注入载荷回显：原样回显，验证报告 HTML 转义与日志脱敏。 */
    @GetMapping("/echo-payload")
    public Result<Map<String, Object>> echoPayload(@RequestParam(defaultValue = "") String payload) {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("branch", "PAYLOAD_ECHO");
        out.put("payload", payload);
        out.put("length", payload.length());
        return Result.ok(out);
    }
}
