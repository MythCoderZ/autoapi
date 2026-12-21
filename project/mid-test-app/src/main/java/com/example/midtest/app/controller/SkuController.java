package com.example.midtest.app.controller;

import com.example.midtest.app.dto.SkuRequest;
import com.example.midtest.app.dto.SkuVO;
import com.example.midtest.app.service.SkuService;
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

/**
 * SKU 接口：造数验证钩子的 HTTP 入口。
 * 归属 authenticated（非 admin），便于普通用户链路调用。
 */
@RestController
@RequestMapping("/api/skus")
@Validated
public class SkuController {

    private final SkuService skuService;

    public SkuController(SkuService skuService) {
        this.skuService = skuService;
    }

    @PostMapping
    public Result<SkuVO> create(@Valid @RequestBody SkuRequest request) {
        return Result.ok(skuService.create(request));
    }

    @PutMapping("/{id}")
    public Result<SkuVO> update(@PathVariable @Positive(message = "SKU ID必须为正数") Long id,
                                @Valid @RequestBody SkuRequest request) {
        return Result.ok(skuService.update(id, request));
    }

    @DeleteMapping("/{id}")
    public Result<Void> delete(@PathVariable @Positive(message = "SKU ID必须为正数") Long id) {
        skuService.delete(id);
        return Result.ok();
    }

    @GetMapping("/{id}")
    public Result<SkuVO> get(@PathVariable @Positive(message = "SKU ID必须为正数") Long id) {
        return Result.ok(skuService.get(id));
    }

    @GetMapping
    public Result<PageResult<SkuVO>> list(
            @RequestParam(defaultValue = "1") @Min(1) @Max(1000) int page,
            @RequestParam(defaultValue = "10") @Min(1) @Max(100) int size) {
        return Result.ok(skuService.list(page, size));
    }
}
