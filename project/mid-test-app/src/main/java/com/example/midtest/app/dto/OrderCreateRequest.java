package com.example.midtest.app.dto;

import lombok.Data;

import javax.validation.Valid;
import javax.validation.constraints.Max;
import javax.validation.constraints.Min;
import javax.validation.constraints.NotEmpty;
import javax.validation.constraints.NotNull;
import javax.validation.constraints.Positive;
import javax.validation.constraints.Size;
import java.util.List;

@Data
public class OrderCreateRequest {

    @NotNull(message = "地址不能为空")
    @Positive(message = "地址ID必须为正数")
    private Long addressId;

    @Positive(message = "优惠券ID必须为正数")
    private Long couponId;

    @NotEmpty(message = "订单项不能为空")
    @Size(min = 1, max = 20, message = "订单项数量必须在1-20之间")
    @Valid
    private List<OrderItemRequest> items;

    @Data
    public static class OrderItemRequest {

        @NotNull(message = "商品ID不能为空")
        @Positive(message = "商品ID必须为正数")
        private Long productId;

        @NotNull(message = "数量不能为空")
        @Min(value = 1, message = "数量不能小于1")
        @Max(value = 20, message = "数量不能大于20")
        private Integer quantity;
    }
}
