package com.example.midtest.app.complexity;

import org.springframework.stereotype.Component;

import java.math.BigDecimal;

/** 支付宝策略：继承 AbstractPayment，覆写 calculate 与 fee 钩子。 */
@Component
public class AlipayStrategy extends AbstractPayment {

    @Override
    public String channel() {
        return "ALIPAY";
    }

    @Override
    public BigDecimal calculate(BigDecimal amount) {
        return amount.multiply(new BigDecimal("0.98")); // 98折
    }

    @Override
    protected BigDecimal fee(BigDecimal amount) {
        return new BigDecimal("0.50"); // 固定手续费
    }
}
