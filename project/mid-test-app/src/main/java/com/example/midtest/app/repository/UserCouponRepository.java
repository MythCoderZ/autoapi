package com.example.midtest.app.repository;

import com.example.midtest.app.entity.UserCoupon;
import com.example.midtest.app.entity.enums.UserCouponStatus;
import org.springframework.data.jpa.repository.JpaRepository;

import java.util.List;
import java.util.Optional;

public interface UserCouponRepository extends JpaRepository<UserCoupon, Long> {

    List<UserCoupon> findByUserIdOrderByIdDesc(Long userId);

    Optional<UserCoupon> findByIdAndUserId(Long id, Long userId);

    Optional<UserCoupon> findByUserIdAndCouponId(Long userId, Long couponId);

    boolean existsByUserIdAndCouponId(Long userId, Long couponId);

    long countByUserIdAndStatus(Long userId, UserCouponStatus status);
}
