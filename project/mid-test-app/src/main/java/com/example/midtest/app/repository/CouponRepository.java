package com.example.midtest.app.repository;

import com.example.midtest.app.entity.Coupon;
import com.example.midtest.app.entity.enums.CouponStatus;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Modifying;
import org.springframework.data.jpa.repository.Query;
import org.springframework.data.repository.query.Param;

import java.time.LocalDateTime;
import java.util.List;
import java.util.Optional;

public interface CouponRepository extends JpaRepository<Coupon, Long> {

    Optional<Coupon> findByCode(String code);

    @Query("select c from Coupon c where c.status = :status and c.validFrom <= :now "
            + "and c.validTo >= :now and c.remainingStock > 0 order by c.id asc")
    List<Coupon> findClaimable(@Param("status") CouponStatus status, @Param("now") LocalDateTime now);

    @Modifying(flushAutomatically = true)
    @Query("update Coupon c set c.remainingStock = c.remainingStock - 1 where c.id = :id and c.remainingStock > 0")
    int decrementStock(@Param("id") Long id);
}
