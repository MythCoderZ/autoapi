package com.example.midtest.app.complexity;

import org.springframework.stereotype.Component;

import java.math.BigDecimal;

/** 微信策略：继承 AbstractPayment，只覆写 calculate（fee 用父类默认实现）。 */
@Component
public class WechatStrategy extends AbstractPayment {

    @Override
    public String channel() {
        return "WECHAT";
    }

    @Override
    public BigDecimal calculate(BigDecimal amount) {
        return amount.multiply(new BigDecimal("0.97")); // 97折
    }
}
