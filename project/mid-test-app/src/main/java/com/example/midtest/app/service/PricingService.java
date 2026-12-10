package com.example.midtest.app.service;

import com.example.midtest.app.entity.Coupon;
import com.example.midtest.app.entity.enums.CouponType;
import org.springframework.stereotype.Service;

import java.math.BigDecimal;
import java.math.RoundingMode;

/**
 * 价格计算：FIXED 直接减金额，PERCENT 按 amount 作为折扣率（0.8 = 8 折）。
 */
@Service
public class PricingService {

    public BigDecimal calculateDiscount(Coupon coupon, BigDecimal totalAmount) {
        BigDecimal discount;
        if (coupon.getType() == CouponType.FIXED) {
            discount = coupon.getAmount();
        } else {
            BigDecimal rate = BigDecimal.ONE.subtract(coupon.getAmount());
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
