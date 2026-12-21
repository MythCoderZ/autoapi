package com.example.midtest.app.complexity;

import java.math.BigDecimal;

/**
 * 抽象基类：承载模板方法模式，验证 detector 对继承链（父类方法 + 子类覆写）的解析能力。
 *
 * 继承链：AbstractPayment -> AlipayStrategy / WechatStrategy
 * 模板方法 pay() 调用子类 calculate()，并附加手续费。
 */
public abstract class AbstractPayment implements PaymentStrategy {

    /** 模板方法（final，不可覆写）：计算含手续费的最终金额 */
    public final BigDecimal pay(BigDecimal amount) {
        BigDecimal base = calculate(amount);
        return base.add(fee(amount)).setScale(2, java.math.RoundingMode.HALF_UP);
    }

    /** 钩子方法：子类可覆写的手续费计算 */
    protected BigDecimal fee(BigDecimal amount) {
        return BigDecimal.ZERO;
    }

    /** 抽象方法：由子类实现 */
    @Override
    public abstract BigDecimal calculate(BigDecimal amount);
}
