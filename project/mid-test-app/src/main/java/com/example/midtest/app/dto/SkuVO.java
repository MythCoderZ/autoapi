package com.example.midtest.app.dto;

import com.example.midtest.app.entity.enums.SkuChannel;
import lombok.AllArgsConstructor;
import lombok.Builder;
import lombok.Data;
import lombok.NoArgsConstructor;

import java.math.BigDecimal;
import java.time.LocalDateTime;

@Data
@Builder
@NoArgsConstructor
@AllArgsConstructor
public class SkuVO {

    private Long id;
    private String skuCode;
    private String name;
    private Long categoryId;
    private String spec;
    /** 返回枚举常量名，供断言核对；同时暴露 channelCode 供编码对照。 */
    private String channel;
    private Integer channelCode;
    private BigDecimal price;
    private Integer stock;
    private LocalDateTime validFrom;
    private LocalDateTime validTo;
    private LocalDateTime createdAt;
}
