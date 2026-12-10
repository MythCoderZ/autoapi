package com.example.midtest.app.service;

import com.example.midtest.app.entity.OrderEntity;
import com.example.midtest.app.entity.SysUser;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Service;

/**
 * 通知服务：被 AuthService、OrderService 复用，便于构建真实调用图。
 */
@Service
public class NotificationService {

    private static final Logger log = LoggerFactory.getLogger(NotificationService.class);

    public void notifyUserRegistered(SysUser user) {
        log.info("发送注册欢迎通知: userId={}, username={}", user.getId(), user.getUsername());
    }

    public void notifyOrderCreated(OrderEntity order) {
        log.info("发送下单通知: orderNo={}, userId={}, payAmount={}",
                order.getOrderNo(), order.getUserId(), order.getPayAmount());
    }

    public void notifyOrderPaid(OrderEntity order) {
        log.info("发送支付成功通知: orderNo={}, userId={}", order.getOrderNo(), order.getUserId());
    }
}
