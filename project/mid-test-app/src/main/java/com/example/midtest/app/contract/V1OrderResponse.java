package com.example.midtest.app.contract;

import lombok.AllArgsConstructor;
import lombok.Data;

import java.math.BigDecimal;

/** v1 订单响应契约：含 amount / status / createdAt 三个字段。 */
@Data
@AllArgsConstructor
public class V1OrderResponse {
    private Long id;
    private BigDecimal amount;
    private String status;
    private String createdAt;
}
