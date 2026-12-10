package com.example.midtest.app.controller;

import com.example.midtest.app.common.LoginUser;
import com.example.midtest.app.dto.OrderCreateRequest;
import com.example.midtest.app.dto.OrderVO;
import com.example.midtest.app.service.OrderService;
import com.example.midtest.common.PageResult;
import com.example.midtest.common.Result;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.validation.annotation.Validated;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import javax.validation.Valid;
import javax.validation.constraints.Max;
import javax.validation.constraints.Min;
import javax.validation.constraints.Positive;
import javax.validation.constraints.Size;

@RestController
@RequestMapping("/api/orders")
@Validated
public class OrderController {

    private final OrderService orderService;

    public OrderController(OrderService orderService) {
        this.orderService = orderService;
    }

    @PostMapping
    public Result<OrderVO> create(@AuthenticationPrincipal LoginUser loginUser,
                                  @RequestHeader(value = "Idempotency-Key", required = false) String idempotencyKey,
                                  @Valid @RequestBody OrderCreateRequest request) {
        return Result.ok(orderService.create(loginUser, idempotencyKey, request));
    }

    @GetMapping("/mine")
    public Result<PageResult<OrderVO>> mine(
            @AuthenticationPrincipal LoginUser loginUser,
            @RequestParam(required = false) @Size(max = 20, message = "状态长度不能超过20") String status,
            @RequestParam(defaultValue = "1") @Min(1) @Max(1000) int page,
            @RequestParam(defaultValue = "10") @Min(1) @Max(100) int size) {
        return Result.ok(orderService.listMine(loginUser.getId(), status, page, size));
    }

    @GetMapping("/{id}")
    public Result<OrderVO> detail(@AuthenticationPrincipal LoginUser loginUser,
                                  @PathVariable @Positive(message = "订单ID必须为正数") Long id) {
        return Result.ok(orderService.getAccessible(loginUser, id));
    }

    @PostMapping("/{id}/pay")
    public Result<OrderVO> pay(@AuthenticationPrincipal LoginUser loginUser,
                               @PathVariable @Positive(message = "订单ID必须为正数") Long id) {
        return Result.ok(orderService.pay(loginUser, id));
    }

    @PostMapping("/{id}/cancel")
    public Result<OrderVO> cancel(@AuthenticationPrincipal LoginUser loginUser,
                                  @PathVariable @Positive(message = "订单ID必须为正数") Long id) {
        return Result.ok(orderService.cancel(loginUser, id));
    }
}
