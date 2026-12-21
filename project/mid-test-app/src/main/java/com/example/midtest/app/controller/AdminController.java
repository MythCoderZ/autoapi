package com.example.midtest.app.controller;

import com.example.midtest.app.dto.OrderVO;
import com.example.midtest.app.dto.ProductRequest;
import com.example.midtest.app.dto.ProductVO;
import com.example.midtest.app.dto.RefundReviewRequest;
import com.example.midtest.app.dto.RefundVO;
import com.example.midtest.app.dto.RoleUpdateRequest;
import com.example.midtest.app.dto.UserVO;
import com.example.midtest.app.service.OrderExpirationScheduler;
import com.example.midtest.app.service.OrderService;
import com.example.midtest.app.service.ProductService;
import com.example.midtest.app.service.RefundService;
import com.example.midtest.app.service.StatsService;
import com.example.midtest.app.service.UserService;
import com.example.midtest.common.PageResult;
import com.example.midtest.common.Result;
import org.springframework.validation.annotation.Validated;
import org.springframework.web.bind.annotation.DeleteMapping;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.PutMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import javax.validation.Valid;
import javax.validation.constraints.Max;
import javax.validation.constraints.Min;
import javax.validation.constraints.Positive;
import javax.validation.constraints.Size;
import java.util.Map;

@RestController
@RequestMapping("/api/admin")
@Validated
public class AdminController {

    private final UserService userService;
    private final ProductService productService;
    private final OrderService orderService;
    private final StatsService statsService;
    private final RefundService refundService;
    private final OrderExpirationScheduler orderExpirationScheduler;

    public AdminController(UserService userService,
                           ProductService productService,
                           OrderService orderService,
                           StatsService statsService,
                           RefundService refundService,
                           OrderExpirationScheduler orderExpirationScheduler) {
        this.userService = userService;
        this.productService = productService;
        this.orderService = orderService;
        this.statsService = statsService;
        this.refundService = refundService;
        this.orderExpirationScheduler = orderExpirationScheduler;
    }

    @GetMapping("/users")
    public Result<PageResult<UserVO>> listUsers(
            @RequestParam(required = false) @Size(max = 50, message = "关键字长度不能超过50") String keyword,
            @RequestParam(defaultValue = "1") @Min(1) @Max(1000) int page,
            @RequestParam(defaultValue = "10") @Min(1) @Max(100) int size) {
        return Result.ok(userService.listUsers(keyword, page, size));
    }

    @PutMapping("/users/{id}/role")
    public Result<UserVO> updateRole(@PathVariable @Positive(message = "用户ID必须为正数") Long id,
                                     @Valid @RequestBody RoleUpdateRequest request) {
        return Result.ok(userService.updateRole(id, request.getRole()));
    }

    @PostMapping("/products")
    public Result<ProductVO> createProduct(@Valid @RequestBody ProductRequest request) {
        return Result.ok(productService.create(request));
    }

    @PutMapping("/products/{id}")
    public Result<ProductVO> updateProduct(@PathVariable @Positive(message = "商品ID必须为正数") Long id,
                                           @Valid @RequestBody ProductRequest request) {
        return Result.ok(productService.update(id, request));
    }

    @DeleteMapping("/products/{id}")
    public Result<Void> deleteProduct(@PathVariable @Positive(message = "商品ID必须为正数") Long id) {
        productService.delete(id);
        return Result.ok();
    }

    /** 库存预热/补货：链路前置准备，返回补货后的商品。 */
    @PostMapping("/products/{id}/replenish")
    public Result<ProductVO> replenishProduct(
            @PathVariable @Positive(message = "商品ID必须为正数") Long id,
            @RequestParam(defaultValue = "10") @Min(0) @Max(99999) int quantity) {
        return Result.ok(productService.replenish(id, quantity));
    }

    @GetMapping("/orders")
    public Result<PageResult<OrderVO>> listOrders(
            @RequestParam(required = false) @Size(max = 20, message = "状态长度不能超过20") String status,
            @RequestParam(defaultValue = "1") @Min(1) @Max(1000) int page,
            @RequestParam(defaultValue = "10") @Min(1) @Max(100) int size) {
        return Result.ok(orderService.listAll(status, page, size));
    }

    @GetMapping("/refunds")
    public Result<PageResult<RefundVO>> listRefunds(
            @RequestParam(required = false) @Size(max = 20, message = "状态长度不能超过20") String status,
            @RequestParam(defaultValue = "1") @Min(1) @Max(1000) int page,
            @RequestParam(defaultValue = "10") @Min(1) @Max(100) int size) {
        return Result.ok(refundService.listAll(status, page, size));
    }

    @PostMapping("/refunds/{id}/review")
    public Result<RefundVO> reviewRefund(@PathVariable @Positive(message = "退款ID必须为正数") Long id,
                                         @Valid @RequestBody RefundReviewRequest request) {
        return Result.ok(refundService.review(id, request));
    }

    @GetMapping("/stats")
    public Result<Map<String, Object>> stats() {
        return Result.ok(statsService.stats());
    }

    @DeleteMapping("/cache")
    public Result<Void> clearCache() {
        return Result.ok();
    }

    /** 手动触发超时关单：返回关闭订单数，便于场景确定性验证定时任务逻辑。 */
    @PostMapping("/orders/expire")
    public Result<Integer> expireStaleOrders() {
        return Result.ok(orderExpirationScheduler.expireStaleOrders());
    }
}
