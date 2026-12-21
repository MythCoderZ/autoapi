package com.example.midtest.app.entity;

import com.example.midtest.app.entity.enums.SkuChannel;
import lombok.Getter;
import lombok.NoArgsConstructor;
import lombok.Setter;

import javax.persistence.Column;
import javax.persistence.Entity;
import javax.persistence.EnumType;
import javax.persistence.Enumerated;
import javax.persistence.GeneratedValue;
import javax.persistence.GenerationType;
import javax.persistence.Id;
import javax.persistence.PrePersist;
import javax.persistence.Table;
import javax.persistence.UniqueConstraint;
import javax.persistence.Version;
import java.math.BigDecimal;
import java.time.LocalDateTime;

/**
 * SKU 实体：造数验证钩子的集中载体，故意包含多种「隐式约束」供 detector/造数方案验证。
 *
 * <p>验证点清单（对应开源借鉴报告 Z9/Z10）：
 * <ul>
 *   <li>软删字段 {@code isDeleted}（列名 is_deleted）——验证 implicit_constraints 的软删探测与删除后查询断言；</li>
 *   <li>唯一约束 {@code skuCode}（业务唯一键 + 复合唯一约束 category_id+spec）——验证造数唯一键加 run_uuid 后缀；</li>
 *   <li>必填外键 {@code categoryId}（非空，指向商品分类）——验证外键造数与 FK 断言；</li>
 *   <li>枚举 {@code channel} 的 DB 编码（见 SkuChannel）——验证枚举编码推断；</li>
 *   <li>乐观锁 {@code version}——验证 @Version 探测；</li>
 *   <li>时间窗 {@code validFrom/validTo}——验证时间字段造数与 fail closed。</li>
 * </ul>
 * </p>
 */
@Entity
@Table(name = "sku", uniqueConstraints = {
        @UniqueConstraint(name = "uk_sku_category_spec", columnNames = {"category_id", "spec"})
})
@Getter
@Setter
@NoArgsConstructor
public class Sku {

    @Id
    @GeneratedValue(strategy = GenerationType.IDENTITY)
    private Long id;

    /** 业务唯一键：造数必须加唯一后缀，否则并发/跨轮会撞键。 */
    @Column(name = "sku_code", nullable = false, unique = true, length = 40)
    private String skuCode;

    @Column(name = "name", nullable = false, length = 80)
    private String name;

    /** 必填外键：指向商品分类（本靶场用 product.id 充当分类主键以复用现有数据）。 */
    @Column(name = "category_id", nullable = false)
    private Long categoryId;

    /** 复合唯一约束的一部分。 */
    @Column(name = "spec", nullable = false, length = 30)
    private String spec;

    @Enumerated(EnumType.STRING)
    @Column(name = "channel", nullable = false, length = 10)
    private SkuChannel channel;

    @Column(name = "price", nullable = false, precision = 10, scale = 2)
    private BigDecimal price;

    @Column(name = "stock", nullable = false)
    private Integer stock;

    /** 软删标志：删除接口只置 true，列表/详情默认过滤。 */
    @Column(name = "is_deleted", nullable = false)
    private Boolean isDeleted;

    @Version
    @Column(name = "version")
    private Long version;

    @Column(name = "valid_from", nullable = false)
    private LocalDateTime validFrom;

    @Column(name = "valid_to", nullable = false)
    private LocalDateTime validTo;

    @Column(name = "created_at", nullable = false)
    private LocalDateTime createdAt;

    @PrePersist
    public void prePersist() {
        LocalDateTime now = LocalDateTime.now();
        if (createdAt == null) {
            createdAt = now;
        }
        if (isDeleted == null) {
            isDeleted = false;
        }
        if (stock == null) {
            stock = 0;
        }
        if (channel == null) {
            channel = SkuChannel.ONLINE;
        }
        if (validFrom == null) {
            validFrom = now.minusDays(1);
        }
        if (validTo == null) {
            validTo = now.plusDays(30);
        }
    }
}
