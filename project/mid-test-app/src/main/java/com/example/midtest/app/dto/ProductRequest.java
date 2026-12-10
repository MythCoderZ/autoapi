package com.example.midtest.app.dto;

import com.example.midtest.app.entity.enums.ProductStatus;
import lombok.Data;

import javax.validation.constraints.DecimalMax;
import javax.validation.constraints.DecimalMin;
import javax.validation.constraints.Max;
import javax.validation.constraints.Min;
import javax.validation.constraints.NotBlank;
import javax.validation.constraints.NotNull;
import javax.validation.constraints.Size;
import java.math.BigDecimal;

@Data
public class ProductRequest {

    @NotBlank(message = "商品名称不能为空")
    @Size(min = 2, max = 50, message = "商品名称长度必须在2-50之间")
    private String name;

    @Size(max = 500, message = "商品描述长度不能超过500")
    private String description;

    @NotNull(message = "价格不能为空")
    @DecimalMin(value = "0.01", message = "价格不能低于0.01")
    @DecimalMax(value = "999999.99", message = "价格不能高于999999.99")
    private BigDecimal price;

    @NotNull(message = "库存不能为空")
    @Min(value = 0, message = "库存不能小于0")
    @Max(value = 99999, message = "库存不能大于99999")
    private Integer stock;

    @NotNull(message = "商品状态不能为空")
    private ProductStatus status;
}
