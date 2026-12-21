package com.example.midtest.app.service;

import com.example.midtest.app.config.VerificationFlags;
import com.example.midtest.app.entity.Coupon;
import com.example.midtest.app.entity.enums.CouponType;
import org.springframework.stereotype.Service;

import java.math.BigDecimal;
import java.math.RoundingMode;

/**
 * 价格计算：FIXED 直接减金额，PERCENT 按 amount 作为折扣率（0.8 = 8 折）。
 *
 * <p>【可注入缺陷 pricingBug】开启后 PERCENT 券的折扣方向算反：
 * 正常 discount = total × (1 - amount)，缺陷态 discount = total × amount。
 * 8折券(amount=0.8) 正常 discount=total×0.2，缺陷态 discount=total×0.8，实付金额显著偏小。
 * 这是供「断言准确性」验证的确定性业务 bug——用 payAmount 的 eq 断言即可抓到。</p>
 */
@Service
public class PricingService {

    private final VerificationFlags flags;

    public PricingService(VerificationFlags flags) {
        this.flags = flags;
    }

    public BigDecimal calculateDiscount(Coupon coupon, BigDecimal totalAmount) {
        BigDecimal discount;
        if (coupon.getType() == CouponType.FIXED) {
            discount = coupon.getAmount();
        } else {
            BigDecimal rate = flags.isPricingBug()
                    ? coupon.getAmount()                          // 缺陷态：把折扣率当成减免率
                    : BigDecimal.ONE.subtract(coupon.getAmount()); // 正常：1 - 折扣率
            discount = totalAmount.multiply(rate);
        }
        if (discount.compareTo(BigDecimal.ZERO) < 0) {
            discount = BigDecimal.ZERO;
        }
        if (discount.compareTo(totalAmount) > 0) {
            discount = totalAmount;
        }
        return discount.setScale(2, RoundingMode.HALF_UP);
    }

    public BigDecimal calculatePayAmount(BigDecimal totalAmount, BigDecimal discountAmount) {
        BigDecimal payAmount = totalAmount.subtract(discountAmount);
        if (payAmount.compareTo(BigDecimal.ZERO) < 0) {
            payAmount = BigDecimal.ZERO;
        }
        return payAmount.setScale(2, RoundingMode.HALF_UP);
    }
}
