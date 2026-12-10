package com.example.midtest.app.controller;

import com.example.midtest.app.common.LoginUser;
import com.example.midtest.app.dto.CouponVO;
import com.example.midtest.app.dto.UserCouponVO;
import com.example.midtest.app.service.CouponService;
import com.example.midtest.common.Result;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.validation.annotation.Validated;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

import javax.validation.constraints.Positive;
import java.util.List;

@RestController
@RequestMapping("/api/coupons")
@Validated
public class CouponController {

    private final CouponService couponService;

    public CouponController(CouponService couponService) {
        this.couponService = couponService;
    }

    @GetMapping
    public Result<List<CouponVO>> listAvailable() {
        return Result.ok(couponService.listAvailable());
    }

    @PostMapping("/{id}/claim")
    public Result<UserCouponVO> claim(@AuthenticationPrincipal LoginUser loginUser,
                                      @PathVariable @Positive(message = "优惠券ID必须为正数") Long id) {
        return Result.ok(couponService.claim(loginUser.getId(), id));
    }

    @GetMapping("/mine")
    public Result<List<UserCouponVO>> mine(@AuthenticationPrincipal LoginUser loginUser) {
        return Result.ok(couponService.listMine(loginUser.getId()));
    }
}
