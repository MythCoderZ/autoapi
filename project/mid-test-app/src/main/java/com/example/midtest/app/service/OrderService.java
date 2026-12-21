package com.example.midtest.app.service;

import com.example.midtest.app.common.LoginUser;
import com.example.midtest.app.config.VerificationFlags;
import com.example.midtest.app.dto.OrderCreateRequest;
import com.example.midtest.app.dto.OrderItemVO;
import com.example.midtest.app.dto.OrderVO;
import com.example.midtest.app.entity.OrderEntity;
import com.example.midtest.app.entity.OrderItem;
import com.example.midtest.app.entity.Product;
import com.example.midtest.app.entity.enums.OrderStatus;
import com.example.midtest.app.repository.OrderItemRepository;
import com.example.midtest.app.repository.OrderRepository;
import com.example.midtest.common.BusinessException;
import com.example.midtest.common.PageResult;
import com.example.midtest.common.ResultCode;
import org.springframework.data.domain.Page;
import org.springframework.data.domain.PageRequest;
import org.springframework.data.domain.Pageable;
import org.springframework.data.domain.Sort;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.util.StringUtils;

import java.math.BigDecimal;
import java.math.RoundingMode;
import java.time.LocalDateTime;
import java.time.format.DateTimeFormatter;
import java.util.ArrayList;
import java.util.List;
import java.util.Optional;
import java.util.concurrent.ThreadLocalRandom;

@Service
public class OrderService {

    private static final DateTimeFormatter ORDER_NO_FORMATTER = DateTimeFormatter.ofPattern("yyyyMMddHHmmssSSS");

    private final OrderRepository orderRepository;
    private final OrderItemRepository orderItemRepository;
    private final AddressService addressService;
    private final ProductService productService;
    private final CouponService couponService;
    private final PricingService pricingService;
    private final NotificationService notificationService;
    private final VerificationFlags flags;

    public OrderService(OrderRepository orderRepository,
                        OrderItemRepository orderItemRepository,
                        AddressService addressService,
                        ProductService productService,
                        CouponService couponService,
                        PricingService pricingService,
                        NotificationService notificationService,
                        VerificationFlags flags) {
        this.orderRepository = orderRepository;
        this.orderItemRepository = orderItemRepository;
        this.addressService = addressService;
        this.productService = productService;
        this.couponService = couponService;
        this.pricingService = pricingService;
        this.notificationService = notificationService;
        this.flags = flags;
    }

    /**
     * 下单：地址归属校验 -> 扣库存 -> 优惠券校验与计价 -> 落库 -> 通知。
     * Idempotency-Key 已存在时直接返回原订单，不重复扣库存。
     */
    @Transactional
    public OrderVO create(LoginUser current, String idempotencyKey, OrderCreateRequest request) {
        String key = StringUtils.hasText(idempotencyKey) ? idempotencyKey.trim() : null;
        if (key != null) {
            Optional<OrderEntity> existing = orderRepository
                    .findByUserIdAndIdempotencyKey(current.getId(), key);
            if (existing.isPresent()) {
                return toVO(existing.get());
            }
        }

        addressService.getOwned(current.getId(), request.getAddressId());

        List<OrderItem> items = new ArrayList<>();
        BigDecimal totalAmount = BigDecimal.ZERO;
        for (OrderCreateRequest.OrderItemRequest itemRequest : request.getItems()) {
            Product product = productService.getOnSale(itemRequest.getProductId());
            productService.deductStock(product.getId(), itemRequest.getQuantity());

            OrderItem item = new OrderItem();
            item.setProductId(product.getId());
            item.setProductName(product.getName());
            item.setUnitPrice(product.getPrice());
            item.setQuantity(itemRequest.getQuantity());
            items.add(item);

            totalAmount = totalAmount.add(
                    product.getPrice().multiply(BigDecimal.valueOf(itemRequest.getQuantity())));
        }
        totalAmount = totalAmount.setScale(2, RoundingMode.HALF_UP);

        BigDecimal discountAmount = BigDecimal.ZERO;
        if (request.getCouponId() != null) {
            CouponService.CouponUsage usage =
                    couponService.checkUsable(current.getId(), request.getCouponId(), totalAmount);
            discountAmount = pricingService.calculateDiscount(usage.getCoupon(), totalAmount);
        }
        BigDecimal payAmount = pricingService.calculatePayAmount(totalAmount, discountAmount);

        OrderEntity order = new OrderEntity();
        order.setOrderNo(generateOrderNo());
        order.setUserId(current.getId());
        order.setAddressId(request.getAddressId());
        order.setCouponId(request.getCouponId());
        order.setTotalAmount(totalAmount);
        order.setDiscountAmount(discountAmount);
        order.setPayAmount(payAmount);
        order.setStatus(OrderStatus.CREATED);
        order.setIdempotencyKey(key);
        orderRepository.save(order);

        for (OrderItem item : items) {
            item.setOrderId(order.getId());
        }
        orderItemRepository.saveAll(items);

        if (request.getCouponId() != null) {
            couponService.markUsed(current.getId(), request.getCouponId());
        }

        notificationService.notifyOrderCreated(order);
        return toVO(order, items);
    }

    public PageResult<OrderVO> listMine(Long userId, String status, int page, int size) {
        Pageable pageable = PageRequest.of(page - 1, size, Sort.by(Sort.Direction.DESC, "id"));
        Page<OrderEntity> result;
        if (StringUtils.hasText(status)) {
            result = orderRepository.findByUserIdAndStatus(userId, parseStatus(status), pageable);
        } else {
            result = orderRepository.findByUserId(userId, pageable);
        }
        return PageResult.of(result.getContent().stream().map(this::toVO).toList(),
                result.getTotalElements(), page, size);
    }

    public PageResult<OrderVO> listAll(String status, int page, int size) {
        Pageable pageable = PageRequest.of(page - 1, size, Sort.by(Sort.Direction.DESC, "id"));
        Page<OrderEntity> result;
        if (StringUtils.hasText(status)) {
            result = orderRepository.findByStatus(parseStatus(status), pageable);
        } else {
            result = orderRepository.findAll(pageable);
        }
        return PageResult.of(result.getContent().stream().map(this::toVO).toList(),
                result.getTotalElements(), page, size);
    }

    public OrderVO getAccessible(LoginUser current, Long orderId) {
        OrderEntity order = orderRepository.findById(orderId)
                .orElseThrow(() -> new BusinessException(ResultCode.NOT_FOUND));
        if (!current.isAdmin() && !order.getUserId().equals(current.getId())) {
            throw new BusinessException(ResultCode.FORBIDDEN);
        }
        return toVO(order);
    }

    @Transactional
    public OrderVO pay(LoginUser current, Long orderId) {
        OrderEntity order = getRequiredOwned(current, orderId);
        // 【可注入缺陷 statusMachineBug】开启后跳过状态校验，允许对已取消/已支付订单支付。
        // 这是供「状态机负向断言」验证的确定性缺陷：正常态应返回 40009。
        if (!flags.isStatusMachineBug() && order.getStatus() != OrderStatus.CREATED) {
            throw new BusinessException(ResultCode.ORDER_STATUS_INVALID);
        }
        order.setStatus(OrderStatus.PAID);
        order.setPaidAt(LocalDateTime.now());
        orderRepository.save(order);
        notificationService.notifyOrderPaid(order);
        return toVO(order);
    }

    @Transactional
    public OrderVO cancel(LoginUser current, Long orderId) {
        OrderEntity order = getRequiredOwned(current, orderId);
        if (order.getStatus() != OrderStatus.CREATED) {
            throw new BusinessException(ResultCode.ORDER_STATUS_INVALID);
        }
        List<OrderItem> items = orderItemRepository.findByOrderId(order.getId());
        for (OrderItem item : items) {
            productService.restoreStock(item.getProductId(), item.getQuantity());
        }
        if (order.getCouponId() != null) {
            couponService.restore(order.getUserId(), order.getCouponId());
        }
        order.setStatus(OrderStatus.CANCELLED);
        orderRepository.save(order);
        return toVO(order);
    }

    private OrderEntity getRequiredOwned(LoginUser current, Long orderId) {
        OrderEntity order = orderRepository.findById(orderId)
                .orElseThrow(() -> new BusinessException(ResultCode.NOT_FOUND));
        if (!current.isAdmin() && !order.getUserId().equals(current.getId())) {
            throw new BusinessException(ResultCode.FORBIDDEN);
        }
        return order;
    }

    private OrderStatus parseStatus(String status) {
        try {
            return OrderStatus.valueOf(status.trim().toUpperCase());
        } catch (IllegalArgumentException ex) {
            throw new BusinessException(ResultCode.PARAM_INVALID, "订单状态不合法");
        }
    }

    private String generateOrderNo() {
        return "ORD" + LocalDateTime.now().format(ORDER_NO_FORMATTER)
                + String.format("%04d", ThreadLocalRandom.current().nextInt(10000));
    }

    public OrderVO toVO(OrderEntity order) {
        return toVO(order, orderItemRepository.findByOrderId(order.getId()));
    }

    private OrderVO toVO(OrderEntity order, List<OrderItem> items) {
        List<OrderItemVO> itemVOs = items.stream()
                .map(item -> OrderItemVO.builder()
                        .productId(item.getProductId())
                        .productName(item.getProductName())
                        .unitPrice(item.getUnitPrice())
                        .quantity(item.getQuantity())
                        .build())
                .toList();
        return OrderVO.builder()
                .id(order.getId())
                .orderNo(order.getOrderNo())
                .userId(order.getUserId())
                .addressId(order.getAddressId())
                .couponId(order.getCouponId())
                .totalAmount(order.getTotalAmount())
                .discountAmount(order.getDiscountAmount())
                .payAmount(order.getPayAmount())
                .status(order.getStatus().name())
                .idempotencyKey(order.getIdempotencyKey())
                .createdAt(order.getCreatedAt())
                .paidAt(order.getPaidAt())
                .items(itemVOs)
                .build();
    }
}

// P0-1 verification: Service-only change — add price validation hint
