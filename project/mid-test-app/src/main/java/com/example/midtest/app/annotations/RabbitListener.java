package com.example.midtest.app.annotations;

import java.lang.annotation.ElementType;
import java.lang.annotation.Retention;
import java.lang.annotation.RetentionPolicy;
import java.lang.annotation.Target;

/**
 * 靶场模拟注解：模拟 Spring AMQP 的 @RabbitListener。
 *
 * <p>目的：让 detector 的 implicit_constraints 探测（正则 @RabbitListener）能命中，
 * 验证「运行时注解探测」能力，而不引入真实 MQ 依赖与连接。
 * 真实项目应使用 org.springframework.amqp.rabbit.annotation.RabbitListener。</p>
 */
@Target({ElementType.METHOD, ElementType.TYPE})
@Retention(RetentionPolicy.RUNTIME)
public @interface RabbitListener {

    String[] queues() default {};

    String condition() default "";
}
