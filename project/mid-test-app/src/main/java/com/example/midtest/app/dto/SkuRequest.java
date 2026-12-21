package com.example.midtest.app.dto;

import com.example.midtest.app.entity.enums.SkuChannel;
import lombok.Data;

import javax.validation.constraints.DecimalMax;
import javax.validation.constraints.DecimalMin;
import javax.validation.constraints.Future;
import javax.validation.constraints.Min;
import javax.validation.constraints.NotBlank;
import javax.validation.constraints.NotNull;
import javax.validation.constraints.Pattern;
import javax.validation.constraints.Size;
import java.math.BigDecimal;
import java.time.LocalDateTime;

/**
 * SKU 请求 DTO：验证点——字段级校验注解（@Pattern/@Size/@DecimalMin/@DecimalMax/@Min/@Future）
 * 应被 detector 提取为造数约束，生成满足约束的值，而不是随意填默认值。
 */
@Data
public class SkuRequest {

    /** 业务唯一键：要求固定前缀 + 字母数字，造数需按 @Pattern 生成。 */
    @NotBlank(message = "SKU编码不能为空")
    @Pattern(regexp = "^SKU-[A-Z0-9]{4,16}$", message = "SKU编码格式必须为 SKU-大写字母数字4-16位")
    private String skuCode;

    @NotBlank(message = "SKU名称不能为空")
    @Size(min = 2, max = 80, message = "SKU名称长度必须在2-80之间")
    private String name;

    @NotNull(message = "分类ID不能为空")
    @Min(value = 1, message = "分类ID必须为正数")
    private Long categoryId;

    @NotBlank(message = "规格不能为空")
    @Size(min = 1, max = 30, message = "规格长度必须在1-30之间")
    private String spec;

    @NotNull(message = "销售渠道不能为空")
    private SkuChannel channel;

    @NotNull(message = "价格不能为空")
    @DecimalMin(value = "0.01", message = "价格不能低于0.01")
    @DecimalMax(value = "99999.99", message = "价格不能高于99999.99")
    private BigDecimal price;

    @NotNull(message = "库存不能为空")
    @Min(value = 0, message = "库存不能小于0")
    private Integer stock;

    /** 验证 @Future：造数必须生成未来时间，否则会被参数校验拦截。 */
    @Future(message = "有效期必须是未来时间")
    private LocalDateTime validTo;
}
