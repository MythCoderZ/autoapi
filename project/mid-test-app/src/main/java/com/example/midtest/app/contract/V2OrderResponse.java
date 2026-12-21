package com.example.midtest.app.contract;

import lombok.AllArgsConstructor;
import lombok.Data;

import java.math.BigDecimal;

/**
 * v2 订单响应契约：相对 v1 的演进——
 *  - amount 改名为 payAmount（字段删除+新增，breaking change）
 *  - status 从 String 改为 int 编码（类型变更，breaking change）
 *  - 新增 currency 字段（向后兼容的新增）
 *
 * 用于验证方案能否识别 breaking change：当 contractBreakingChange 开关开启时，
 * v2 接口会「意外地」按 v1 契约返回（模拟服务端破坏兼容），方案应能检出字段缺失/类型变化。
 */
@Data
@AllArgsConstructor
public class V2OrderResponse {
    private Long id;
    private BigDecimal payAmount;
    private int statusCode;
    private String currency;
    private String createdAt;
}
