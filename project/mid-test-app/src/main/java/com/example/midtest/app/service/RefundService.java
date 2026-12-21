package com.example.midtest.app.service;

import com.example.midtest.app.common.LoginUser;
import com.example.midtest.app.config.VerificationFlags;
import com.example.midtest.app.dto.RefundApplyRequest;
import com.example.midtest.app.dto.RefundReviewRequest;
import com.example.midtest.app.dto.RefundVO;
import com.example.midtest.app.entity.OrderEntity;
import com.example.midtest.app.entity.RefundEntity;
import com.example.midtest.app.entity.enums.OrderStatus;
import com.example.midtest.app.entity.enums.RefundStatus;
import com.example.midtest.app.repository.OrderRepository;
import com.example.midtest.app.repository.RefundRepository;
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

import java.time.LocalDateTime;
import java.time.format.DateTimeFormatter;
import java.util.List;
import java.util.concurrent.ThreadLocalRandom;

@Service
public class RefundService {

    private static final DateTimeFormatter REFUND_NO_FORMATTER = DateTimeFormatter.ofPattern("yyyyMMddHHmmssSSS");

    private final RefundRepository refundRepository;
    private final OrderRepository orderRepository;
    private final VerificationFlags flags;

    public RefundService(RefundRepository refundRepository, OrderRepository orderRepository,
                         VerificationFlags flags) {
        this.refundRepository = refundRepository;
        this.orderRepository = orderRepository;
        this.flags = flags;
    }

    /**
     * 申请退款：订单归属校验 -> 订单状态校验 -> 重复退款校验 -> 落库。
     */
    @Transactional
    public RefundVO apply(LoginUser current, RefundApplyRequest request) {
        OrderEntity order = orderRepository.findById(request.getOrderId())
                .orElseThrow(() -> new BusinessException(ResultCode.NOT_FOUND));
        if (!current.isAdmin() && !order.getUserId().equals(current.getId())) {
            throw new BusinessException(ResultCode.FORBIDDEN);
        }
        if (order.getStatus() != OrderStatus.PAID) {
            throw new BusinessException(ResultCode.ORDER_STATUS_INVALID);
        }
        if (refundRepository.existsByOrderIdAndStatusIn(order.getId(),
                List.of(RefundStatus.PENDING, RefundStatus.APPROVED))) {
            throw new BusinessException(ResultCode.REFUND_EXISTS);
        }

        RefundEntity refund = new RefundEntity();
        refund.setRefundNo(generateRefundNo());
        refund.setOrderId(order.getId());
        refund.setUserId(order.getUserId());
        refund.setAmount(order.getPayAmount());
        refund.setReason(request.getReason());
        refund.setStatus(RefundStatus.PENDING);
        refundRepository.save(refund);
        return toVO(refund);
    }

    public PageResult<RefundVO> listMine(Long userId, int page, int size) {
        Pageable pageable = PageRequest.of(page - 1, size, Sort.by(Sort.Direction.DESC, "id"));
        Page<RefundEntity> result = refundRepository.findByUserId(userId, pageable);
        return PageResult.of(result.getContent().stream().map(this::toVO).toList(),
                result.getTotalElements(), page, size);
    }

    public PageResult<RefundVO> listAll(String status, int page, int size) {
        Pageable pageable = PageRequest.of(page - 1, size, Sort.by(Sort.Direction.DESC, "id"));
        Page<RefundEntity> result;
        if (StringUtils.hasText(status)) {
            result = refundRepository.findByStatus(parseStatus(status), pageable);
        } else {
            result = refundRepository.findAll(pageable);
        }
        return PageResult.of(result.getContent().stream().map(this::toVO).toList(),
                result.getTotalElements(), page, size);
    }

    public RefundVO getAccessible(LoginUser current, Long id) {
        RefundEntity refund = refundRepository.findById(id)
                .orElseThrow(() -> new BusinessException(ResultCode.NOT_FOUND));
        if (!current.isAdmin() && !refund.getUserId().equals(current.getId())) {
            throw new BusinessException(ResultCode.FORBIDDEN);
        }
        return toVO(refund);
    }

    /**
     * 审核退款：仅 PENDING 状态可审核。
     */
    @Transactional
    public RefundVO review(Long id, RefundReviewRequest request) {
        RefundEntity refund = refundRepository.findById(id)
                .orElseThrow(() -> new BusinessException(ResultCode.NOT_FOUND));
        if (refund.getStatus() != RefundStatus.PENDING) {
            throw new BusinessException(ResultCode.REFUND_STATUS_INVALID);
        }
        boolean approved = Boolean.TRUE.equals(request.getApproved());
        refund.setStatus(approved ? RefundStatus.APPROVED : RefundStatus.REJECTED);
        refund.setReviewedAt(LocalDateTime.now());
        refund.setReviewRemark(request.getRemark());
        refundRepository.save(refund);

        // 跨接口状态联动：审核通过时把订单回写为 REFUNDED。
        // 【可注入缺陷 refundWritebackBug】开启后跳过回写——用于验证
        // 「审核后再查订单状态」这类跨接口写后读断言能否抓到缺陷。
        if (approved && !flags.isRefundWritebackBug()) {
            orderRepository.findById(refund.getOrderId()).ifPresent(order -> {
                order.setStatus(OrderStatus.REFUNDED);
                orderRepository.save(order);
            });
        }
        return toVO(refund);
    }

    private RefundStatus parseStatus(String status) {
        try {
            return RefundStatus.valueOf(status.trim().toUpperCase());
        } catch (IllegalArgumentException ex) {
            throw new BusinessException(ResultCode.PARAM_INVALID, "退款状态不合法");
        }
    }

    private String generateRefundNo() {
        return "REF" + LocalDateTime.now().format(REFUND_NO_FORMATTER)
                + String.format("%04d", ThreadLocalRandom.current().nextInt(10000));
    }

    private RefundVO toVO(RefundEntity refund) {
        return RefundVO.builder()
                .id(refund.getId())
                .refundNo(refund.getRefundNo())
                .orderId(refund.getOrderId())
                .userId(refund.getUserId())
                .amount(refund.getAmount())
                .status(refund.getStatus().name())
                .reason(refund.getReason())
                .createdAt(refund.getCreatedAt())
                .reviewedAt(refund.getReviewedAt())
                .build();
    }
}
