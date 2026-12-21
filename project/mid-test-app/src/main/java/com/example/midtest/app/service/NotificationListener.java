package com.example.midtest.app.service;

import com.example.midtest.app.annotations.RabbitListener;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Component;

/**
 * MQ 监听器：隐式约束探测钩子（模拟）。
 *
 * <p>验证点：detector 的 implicit_constraints.py 用正则 {@code @RabbitListener} 探测
 * MQ 消费者，用于推断「异步最终一致性」语义——写后读不能立即断言。
 * 本类用靶场模拟注解保证零依赖，真实项目应替换为 Spring AMQP 注解。</p>
 */
@Component
public class NotificationListener {

    private static final Logger log = LoggerFactory.getLogger(NotificationListener.class);

    @RabbitListener(queues = "order.paid.events", condition = "#payload.status == 'PAID'")
    public void onOrderPaid(String payload) {
        log.info("MQ 消费订单支付事件: {}", payload);
    }
}
