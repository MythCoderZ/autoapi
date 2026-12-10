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
}
