package com.example.midtest.app.service;

import com.example.midtest.app.dto.CouponVO;
import com.example.midtest.app.dto.UserCouponVO;
import com.example.midtest.app.entity.Coupon;
import com.example.midtest.app.entity.UserCoupon;
import com.example.midtest.app.entity.enums.CouponStatus;
import com.example.midtest.app.entity.enums.UserCouponStatus;
import com.example.midtest.app.repository.CouponRepository;
import com.example.midtest.app.repository.UserCouponRepository;
import com.example.midtest.common.BusinessException;
import com.example.midtest.common.ResultCode;
import lombok.Getter;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

import java.math.BigDecimal;
import java.time.LocalDateTime;
import java.util.ArrayList;
import java.util.List;

@Service
public class CouponService {

    private final CouponRepository couponRepository;
    private final UserCouponRepository userCouponRepository;

    public CouponService(CouponRepository couponRepository, UserCouponRepository userCouponRepository) {
        this.couponRepository = couponRepository;
        this.userCouponRepository = userCouponRepository;
    }

    public List<CouponVO> listAvailable() {
        return couponRepository.findClaimable(CouponStatus.AVAILABLE, LocalDateTime.now())
                .stream().map(this::toVO).toList();
    }

    /**
     * 领取优惠券：已领过、已过期、库存不足均返回 40007。
     */
    @Transactional
    public UserCouponVO claim(Long userId, Long couponId) {
        Coupon coupon = couponRepository.findById(couponId)
                .orElseThrow(() -> new BusinessException(ResultCode.NOT_FOUND));
        LocalDateTime now = LocalDateTime.now();
        if (coupon.getStatus() != CouponStatus.AVAILABLE
                || now.isBefore(coupon.getValidFrom())
                || now.isAfter(coupon.getValidTo())) {
            throw new BusinessException(ResultCode.COUPON_UNAVAILABLE, "优惠券不在可领取时间内");
        }
        if (userCouponRepository.existsByUserIdAndCouponId(userId, couponId)) {
            throw new BusinessException(ResultCode.COUPON_UNAVAILABLE, "该优惠券已领取");
        }
        if (couponRepository.decrementStock(couponId) == 0) {
            throw new BusinessException(ResultCode.COUPON_UNAVAILABLE, "优惠券库存不足");
        }
        UserCoupon userCoupon = new UserCoupon();
        userCoupon.setUserId(userId);
        userCoupon.setCouponId(couponId);
        userCoupon.setStatus(UserCouponStatus.UNUSED);
        userCoupon.setClaimedAt(now);
        userCouponRepository.save(userCoupon);
        return toUserCouponVO(userCoupon, coupon);
    }

    public List<UserCouponVO> listMine(Long userId) {
        List<UserCouponVO> result = new ArrayList<>();
        for (UserCoupon userCoupon : userCouponRepository.findByUserIdOrderByIdDesc(userId)) {
            Coupon coupon = couponRepository.findById(userCoupon.getCouponId()).orElse(null);
            if (coupon != null) {
                result.add(toUserCouponVO(userCoupon, coupon));
            }
        }
        return result;
    }

    /**
     * 校验优惠券是否可用于当前订单：归属、未使用、有效期、门槛。
     */
    public CouponUsage checkUsable(Long userId, Long couponId, BigDecimal totalAmount) {
        UserCoupon userCoupon = userCouponRepository.findByUserIdAndCouponId(userId, couponId)
                .orElseThrow(() -> new BusinessException(ResultCode.COUPON_UNAVAILABLE, "优惠券未领取"));
        if (userCoupon.getStatus() != UserCouponStatus.UNUSED) {
            throw new BusinessException(ResultCode.COUPON_UNAVAILABLE, "优惠券已使用");
        }
        Coupon coupon = couponRepository.findById(couponId)
                .orElseThrow(() -> new BusinessException(ResultCode.COUPON_UNAVAILABLE));
        LocalDateTime now = LocalDateTime.now();
        if (coupon.getStatus() != CouponStatus.AVAILABLE
                || now.isBefore(coupon.getValidFrom())
                || now.isAfter(coupon.getValidTo())) {
            throw new BusinessException(ResultCode.COUPON_UNAVAILABLE, "优惠券已失效");
        }
        if (totalAmount.compareTo(coupon.getThreshold()) < 0) {
            throw new BusinessException(ResultCode.COUPON_UNAVAILABLE, "未达到优惠券使用门槛");
        }
        return new CouponUsage(userCoupon, coupon);
    }

    @Transactional
    public void markUsed(Long userId, Long couponId) {
        userCouponRepository.findByUserIdAndCouponId(userId, couponId).ifPresent(userCoupon -> {
            userCoupon.setStatus(UserCouponStatus.USED);
            userCouponRepository.save(userCoupon);
        });
    }

    @Transactional
    public void restore(Long userId, Long couponId) {
        userCouponRepository.findByUserIdAndCouponId(userId, couponId).ifPresent(userCoupon -> {
            userCoupon.setStatus(UserCouponStatus.UNUSED);
            userCouponRepository.save(userCoupon);
        });
    }

    public CouponVO toVO(Coupon coupon) {
        return CouponVO.builder()
                .id(coupon.getId())
                .code(coupon.getCode())
                .name(coupon.getName())
                .type(coupon.getType().name())
                .amount(coupon.getAmount())
                .threshold(coupon.getThreshold())
                .remainingStock(coupon.getRemainingStock())
                .validFrom(coupon.getValidFrom())
                .validTo(coupon.getValidTo())
                .status(coupon.getStatus().name())
                .build();
    }

    private UserCouponVO toUserCouponVO(UserCoupon userCoupon, Coupon coupon) {
        return UserCouponVO.builder()
                .id(userCoupon.getId())
                .couponId(coupon.getId())
                .code(coupon.getCode())
                .name(coupon.getName())
                .type(coupon.getType().name())
                .amount(coupon.getAmount())
                .threshold(coupon.getThreshold())
                .status(userCoupon.getStatus().name())
                .claimedAt(userCoupon.getClaimedAt())
                .validFrom(coupon.getValidFrom())
                .validTo(coupon.getValidTo())
                .build();
    }

    /**
     * 可用优惠券及其用户券记录。
     */
    @Getter
    public static class CouponUsage {
        private final UserCoupon userCoupon;
        private final Coupon coupon;

        public CouponUsage(UserCoupon userCoupon, Coupon coupon) {
            this.userCoupon = userCoupon;
            this.coupon = coupon;
        }
    }
}
