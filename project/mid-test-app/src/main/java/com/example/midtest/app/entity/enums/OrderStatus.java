package com.example.midtest.app.entity.enums;

public enum OrderStatus {
    CREATED,
    PAID,
    CANCELLED,
    /** 退款审核通过后回写的状态，用于验证跨接口状态联动断言。 */
    REFUNDED
}
