package com.example.midtest.app.dto;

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
public class RefundVO {

    private Long id;
    private String refundNo;
    private Long orderId;
    private Long userId;
    private BigDecimal amount;
    private String status;
    private String reason;
    private LocalDateTime createdAt;
    private LocalDateTime reviewedAt;
}
