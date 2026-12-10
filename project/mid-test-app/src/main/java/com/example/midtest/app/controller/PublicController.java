package com.example.midtest.app.controller;

import com.example.midtest.app.dto.ProductVO;
import com.example.midtest.app.service.ProductService;
import com.example.midtest.common.PageResult;
import com.example.midtest.common.Result;
import org.springframework.validation.annotation.Validated;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import javax.validation.constraints.Max;
import javax.validation.constraints.Min;
import javax.validation.constraints.Positive;
import javax.validation.constraints.Size;
import java.util.LinkedHashMap;
import java.util.Map;

@RestController
@RequestMapping("/api/public")
@Validated
public class PublicController {

    private final ProductService productService;

    public PublicController(ProductService productService) {
        this.productService = productService;
    }

    @GetMapping("/ping")
    public Result<String> ping() {
        return Result.ok("pong");
    }

    @GetMapping("/products")
    public Result<PageResult<ProductVO>> listProducts(
            @RequestParam(required = false) @Size(max = 50, message = "关键字长度不能超过50") String keyword,
            @RequestParam(defaultValue = "1") @Min(1) @Max(1000) int page,
            @RequestParam(defaultValue = "10") @Min(1) @Max(100) int size) {
        return Result.ok(productService.listPublic(keyword, page, size));
    }

    @GetMapping("/products/{id}")
    public Result<ProductVO> getProduct(@PathVariable @Positive(message = "商品ID必须为正数") Long id) {
        return Result.ok(productService.getPublic(id));
    }

    /**
     * 回声接口：用于验证报告脱敏（token/phone 等敏感字段不得明文落盘）。
     * 返回值中的 token/phone 均为演示用固定值，不涉及真实用户数据。
     */
    @GetMapping("/echo")
    public Result<Map<String, Object>> echo(
            @RequestParam(defaultValue = "ping") @Size(max = 50) String message) {
        Map<String, Object> payload = new LinkedHashMap<>();
        payload.put("message", message);
        payload.put("token", "demo-token-123456");
        payload.put("phone", "13800000000");
        payload.put("email", "demo@example.com");
        return Result.ok(payload);
    }

    /**
     * 带路径参数的回声接口：用于验证路径参数未解析时阻断（P1-14），
     * 以及成功路径下的参数绑定。
     */
    @GetMapping("/echo/{id}")
    public Result<Map<String, Object>> echoById(
            @PathVariable @Positive(message = "ID必须为正数") Long id,
            @RequestParam(defaultValue = "0") @Min(0) int times) {
        Map<String, Object> payload = new LinkedHashMap<>();
        payload.put("id", id);
        payload.put("times", times);
        return Result.ok(payload);
    }
}
