package com.example.midtest.app.service;

import com.example.midtest.app.entity.enums.OrderStatus;
import com.example.midtest.app.entity.enums.ProductStatus;
import com.example.midtest.app.repository.OrderRepository;
import com.example.midtest.app.repository.ProductRepository;
import com.example.midtest.app.repository.SysUserRepository;
import org.springframework.stereotype.Service;

import java.util.LinkedHashMap;
import java.util.Map;

@Service
public class StatsService {

    private final SysUserRepository sysUserRepository;
    private final ProductRepository productRepository;
    private final OrderRepository orderRepository;

    public StatsService(SysUserRepository sysUserRepository,
                        ProductRepository productRepository,
                        OrderRepository orderRepository) {
        this.sysUserRepository = sysUserRepository;
        this.productRepository = productRepository;
        this.orderRepository = orderRepository;
    }

    public Map<String, Object> stats() {
        Map<String, Object> stats = new LinkedHashMap<>();
        stats.put("userCount", sysUserRepository.count());
        stats.put("productCount", productRepository.count());
        stats.put("orderCount", orderRepository.count());

        Map<String, Long> orderStatus = new LinkedHashMap<>();
        for (OrderStatus status : OrderStatus.values()) {
            orderStatus.put(status.name(), orderRepository.countByStatus(status));
        }
        stats.put("orderStatus", orderStatus);

        Map<String, Long> productStatus = new LinkedHashMap<>();
        for (ProductStatus status : ProductStatus.values()) {
            productStatus.put(status.name(), productRepository.countByStatus(status));
        }
        stats.put("productStatus", productStatus);
        return stats;
    }
}
