package com.example.midtest.common;

import lombok.AllArgsConstructor;
import lombok.Getter;

/**
 * 业务码定义（RuoYi 风格：业务错误统一 HTTP 200）。
 */
@Getter
@AllArgsConstructor
public enum ResultCode {

    SUCCESS(0, "success"),

    PARAM_INVALID(40001, "参数校验失败"),
    BODY_PARSE_ERROR(40002, "请求体类型/JSON 解析错误"),
    USERNAME_EXISTS(40003, "用户名已存在"),
    BAD_CREDENTIALS(40004, "用户名或密码错误"),
    PRODUCT_OFF_SHELF(40005, "商品已下架"),
    STOCK_NOT_ENOUGH(40006, "库存不足"),
    COUPON_UNAVAILABLE(40007, "优惠券不可用"),
    ADDRESS_NOT_OWNED(40008, "地址不属于当前用户"),
    ORDER_STATUS_INVALID(40009, "订单状态不允许该操作"),
    REFUND_EXISTS(40010, "该订单已存在退款申请"),
    REFUND_STATUS_INVALID(40011, "退款状态不允许该操作"),
    SKU_CODE_EXISTS(40012, "SKU编码已存在"),
    SKU_SPEC_EXISTS(40013, "同一分类下规格已存在"),
    OPTIMISTIC_LOCK_CONFLICT(40014, "乐观锁冲突"),
    WORKFLOW_DEPENDENCY_UNMET(40015, "工作流前序依赖未满足"),
    CALLBACK_SIGNATURE_INVALID(40016, "回调签名校验失败"),
    QUOTA_EXHAUSTED(40017, "配额已耗尽"),
    TENANT_ACCESS_DENIED(40018, "跨租户访问被拒绝"),
    NESTED_VALIDATION_FAILED(40019, "嵌套对象/跨字段校验失败"),
    BATCH_PARTIAL_FAILED(40020, "批量操作部分失败"),
    RATE_LIMITED(42901, "请求过于频繁"),

    UNAUTHORIZED(40101, "未认证或 token 无效/过期"),
    FORBIDDEN(40301, "无权限"),
    NOT_FOUND(40401, "资源不存在"),

    FILE_TOO_LARGE(41301, "上传文件超过 5MB"),
    INTERNAL_ERROR(50000, "未知异常");

    private final int code;
    private final String msg;
}
