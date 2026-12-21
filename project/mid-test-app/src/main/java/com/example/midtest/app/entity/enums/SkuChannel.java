package com.example.midtest.app.entity.enums;

/**
 * SKU 销售渠道枚举：用于验证「枚举常量名 vs 数据库真实编码」不一致的场景。
 *
 * <p>验证点（对应开源借鉴报告 Z9）：{@code @Enumerated(EnumType.STRING)} 时
 * detector 抓到的是大写常量名 ONLINE/PARTNER/RETAIL，造数时填常量名即可；
 * 但真实系统常用数字编码存库（1/2/3），此时若造数填 "ONLINE" 会失败。
 * 本枚举通过 {@link #getCode()} 暴露 DB 编码，供断言/造数对照验证。</p>
 */
public enum SkuChannel {
    ONLINE(1),
    PARTNER(2),
    RETAIL(3);

    private final int code;

    SkuChannel(int code) {
        this.code = code;
    }

    public int getCode() {
        return code;
    }

    public static SkuChannel fromCode(int code) {
        for (SkuChannel c : values()) {
            if (c.code == code) {
                return c;
            }
        }
        throw new IllegalArgumentException("未知渠道编码: " + code);
    }
}
