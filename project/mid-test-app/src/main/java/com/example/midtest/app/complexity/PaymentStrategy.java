package com.example.midtest.app.complexity;

import java.math.BigDecimal;

/**
 * 多态接口：用于验证 detector 能否识别「接口定义 + 多实现」的方法绑定。
 * 应用场景：同一 POST /complexity/pay 根据 channel 路由到不同实现。
 */
public interface PaymentStrategy {

    /** 支付渠道标识 */
    String channel();

    /** 计算实际支付金额 */
    BigDecimal calculate(BigDecimal amount);

    /** 默认方法：风控提示（验证 detector 是否解析 default 方法） */
    default String riskHint(BigDecimal amount) {
        return amount.compareTo(new BigDecimal("1000")) > 0 ? "HIGH_VALUE" : "NORMAL";
    }
}
