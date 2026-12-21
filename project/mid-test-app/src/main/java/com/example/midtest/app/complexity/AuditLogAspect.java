package com.example.midtest.app.complexity;

import org.aspectj.lang.ProceedingJoinPoint;
import org.aspectj.lang.annotation.Around;
import org.aspectj.lang.annotation.Aspect;
import org.aspectj.lang.annotation.Pointcut;
import org.springframework.stereotype.Component;

/**
 * AOP 审计切面：验证 detector 能否识别「注解 + 切面隐式行为」。
 *
 * 应用场景：ComplexityController 上带 @AuditLog 的方法会被本切面环绕，
 * 注入一个 traceId 响应头并记录耗时。这是源码里看不到业务影响的隐式行为——
 * 静态分析若不解析切面，会漏掉这部分约束。
 */
@Aspect
@Component
public class AuditLogAspect {

    @Pointcut("@annotation(com.example.midtest.app.complexity.AuditLog)")
    public void auditPointcut() {
    }

    @Around("auditPointcut()")
    public Object around(ProceedingJoinPoint joinPoint) throws Throwable {
        long start = System.currentTimeMillis();
        Object result = joinPoint.proceed();
        // 隐式行为：切面在返回值上附加审计信息。
        // 兼容两种形态：直接返回 Map，或返回 Result（其 getData() 为 Map）——
        // 后者更贴近真实 Controller，正是静态分析容易漏掉的「包装层下隐式行为」。
        java.util.Map<String, Object> target = null;
        if (result instanceof java.util.Map) {
            @SuppressWarnings("unchecked")
            java.util.Map<String, Object> map = (java.util.Map<String, Object>) result;
            target = map;
        } else if (result instanceof com.example.midtest.common.Result) {
            com.example.midtest.common.Result<?> r = (com.example.midtest.common.Result<?>) result;
            if (r.getData() instanceof java.util.Map) {
                @SuppressWarnings("unchecked")
                java.util.Map<String, Object> map = (java.util.Map<String, Object>) r.getData();
                target = map;
            }
        }
        if (target != null) {
            target.put("_aspectInjected", "AUDITED");
            target.put("_aspectCostMs", System.currentTimeMillis() - start);
        }
        return result;
    }
}
