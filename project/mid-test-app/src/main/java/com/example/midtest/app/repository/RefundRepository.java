package com.example.midtest.app.repository;

import com.example.midtest.app.entity.RefundEntity;
import com.example.midtest.app.entity.enums.RefundStatus;
import org.springframework.data.domain.Page;
import org.springframework.data.domain.Pageable;
import org.springframework.data.jpa.repository.JpaRepository;

import java.util.Collection;
import java.util.List;

public interface RefundRepository extends JpaRepository<RefundEntity, Long> {

    Page<RefundEntity> findByUserId(Long userId, Pageable pageable);

    Page<RefundEntity> findByStatus(RefundStatus status, Pageable pageable);

    List<RefundEntity> findByOrderIdOrderByIdDesc(Long orderId);

    boolean existsByOrderIdAndStatusIn(Long orderId, Collection<RefundStatus> statuses);
}
