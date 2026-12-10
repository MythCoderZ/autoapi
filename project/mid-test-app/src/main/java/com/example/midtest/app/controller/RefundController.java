package com.example.midtest.app.controller;

import com.example.midtest.app.common.LoginUser;
import com.example.midtest.app.dto.RefundApplyRequest;
import com.example.midtest.app.dto.RefundVO;
import com.example.midtest.app.service.RefundService;
import com.example.midtest.common.PageResult;
import com.example.midtest.common.Result;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.validation.annotation.Validated;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import javax.validation.Valid;
import javax.validation.constraints.Max;
import javax.validation.constraints.Min;
import javax.validation.constraints.Positive;

@RestController
@RequestMapping("/api/refunds")
@Validated
public class RefundController {

    private final RefundService refundService;

    public RefundController(RefundService refundService) {
        this.refundService = refundService;
    }

    @PostMapping
    public Result<RefundVO> apply(@AuthenticationPrincipal LoginUser loginUser,
                                  @Valid @RequestBody RefundApplyRequest request) {
        return Result.ok(refundService.apply(loginUser, request));
    }

    @GetMapping("/mine")
    public Result<PageResult<RefundVO>> mine(
            @AuthenticationPrincipal LoginUser loginUser,
            @RequestParam(defaultValue = "1") @Min(1) @Max(1000) int page,
            @RequestParam(defaultValue = "10") @Min(1) @Max(100) int size) {
        return Result.ok(refundService.listMine(loginUser.getId(), page, size));
    }

    @GetMapping("/{id}")
    public Result<RefundVO> detail(@AuthenticationPrincipal LoginUser loginUser,
                                   @PathVariable @Positive(message = "退款ID必须为正数") Long id) {
        return Result.ok(refundService.getAccessible(loginUser, id));
    }
}
