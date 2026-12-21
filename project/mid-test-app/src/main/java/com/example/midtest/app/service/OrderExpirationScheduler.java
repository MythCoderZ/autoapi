package com.example.midtest.app.service;

import com.example.midtest.app.entity.OrderEntity;
import com.example.midtest.app.entity.enums.OrderStatus;
import com.example.midtest.app.repository.OrderRepository;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Transactional;

import java.time.LocalDateTime;
import java.util.List;

/**
 * 超时关单定时任务：隐式约束探测钩子。
 *
 * <p>验证点（对应 implicit_constraints.py 的 runtime 注解探测）：
 * <ul>
 *   <li>{@code @Scheduled} + cron 配置 → 探测 scheduled 类；</li>
 *   <li>{@code @Transactional} → 探测事务语义（回滚）；</li>
 *   <li>{@code @Value("${...:default}")} → 探测配置默认值，用于造数/断言基准。</li>
 * </ul>
 * 注意：默认 cron 设为很长的间隔（每天凌晨），避免干扰正常验证流程；
 * 可通过 verification.order-expire-cron 覆盖以触发真实关单链路。</p>
 */
@Component
public class OrderExpirationScheduler {

    private static final Logger log = LoggerFactory.getLogger(OrderExpirationScheduler.class);

    /** 配置默认值探测点：占位符带 default，implicit_constraints 应提取 "30"。 */
    @Value("${verification.order-expire-minutes:30}")
    private int expireMinutes;

    private final OrderRepository orderRepository;

    public OrderExpirationScheduler(OrderRepository orderRepository) {
        this.orderRepository = orderRepository;
    }

    @Scheduled(cron = "${verification.order-expire-cron:0 0 3 * * ?}")
    @Transactional
    public int expireStaleOrders() {
        LocalDateTime cutoff = LocalDateTime.now().minusMinutes(expireMinutes);
        List<OrderEntity> stale = orderRepository.findByStatusAndCreatedAtBefore(
                OrderStatus.CREATED, cutoff);
        for (OrderEntity order : stale) {
            order.setStatus(OrderStatus.CANCELLED);
            orderRepository.save(order);
            log.info("超时关单: orderNo={}, createdAt={}", order.getOrderNo(), order.getCreatedAt());
        }
        return stale.size();
    }
}
