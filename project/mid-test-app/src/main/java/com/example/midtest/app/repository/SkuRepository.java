package com.example.midtest.app.repository;

import com.example.midtest.app.entity.Sku;
import org.springframework.data.domain.Page;
import org.springframework.data.domain.Pageable;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Modifying;
import org.springframework.data.jpa.repository.Query;
import org.springframework.data.repository.query.Param;

import java.util.Optional;

public interface SkuRepository extends JpaRepository<Sku, Long> {

    Optional<Sku> findBySkuCode(String skuCode);

    Optional<Sku> findByIdAndIsDeletedFalse(Long id);

    boolean existsBySkuCode(String skuCode);

    boolean existsByCategoryIdAndSpec(Long categoryId, String spec);

    Page<Sku> findByIsDeletedFalse(Pageable pageable);

    /** 软删：仅置标志位，不物理删除。 */
    @Modifying
    @Query("update Sku s set s.isDeleted = true where s.id = :id and s.isDeleted = false")
    int softDelete(@Param("id") Long id);
}
