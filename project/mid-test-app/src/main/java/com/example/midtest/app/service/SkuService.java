package com.example.midtest.app.service;

import com.example.midtest.app.dto.SkuRequest;
import com.example.midtest.app.dto.SkuVO;
import com.example.midtest.app.entity.Sku;
import com.example.midtest.app.repository.SkuRepository;
import com.example.midtest.common.BusinessException;
import com.example.midtest.common.PageResult;
import com.example.midtest.common.ResultCode;
import org.springframework.data.domain.Page;
import org.springframework.data.domain.PageRequest;
import org.springframework.data.domain.Pageable;
import org.springframework.data.domain.Sort;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

import java.time.LocalDateTime;

@Service
public class SkuService {

    private final SkuRepository skuRepository;

    public SkuService(SkuRepository skuRepository) {
        this.skuRepository = skuRepository;
    }

    /** 新建：唯一键重复时返回 40012（造数唯一键验证点）。 */
    @Transactional
    public SkuVO create(SkuRequest request) {
        if (skuRepository.existsBySkuCode(request.getSkuCode())) {
            throw new BusinessException(ResultCode.SKU_CODE_EXISTS);
        }
        if (skuRepository.existsByCategoryIdAndSpec(request.getCategoryId(), request.getSpec())) {
            throw new BusinessException(ResultCode.SKU_SPEC_EXISTS);
        }
        Sku sku = new Sku();
        apply(sku, request);
        return toVO(skuRepository.save(sku));
    }

    @Transactional
    public SkuVO update(Long id, SkuRequest request) {
        Sku sku = skuRepository.findByIdAndIsDeletedFalse(id)
                .orElseThrow(() -> new BusinessException(ResultCode.NOT_FOUND));
        apply(sku, request);
        return toVO(skuRepository.save(sku));
    }

    /** 软删：删除后详情/列表应查不到（验证软删断言）。 */
    @Transactional
    public void delete(Long id) {
        int affected = skuRepository.softDelete(id);
        if (affected == 0) {
            throw new BusinessException(ResultCode.NOT_FOUND);
        }
    }

    public SkuVO get(Long id) {
        return skuRepository.findByIdAndIsDeletedFalse(id)
                .map(this::toVO)
                .orElseThrow(() -> new BusinessException(ResultCode.NOT_FOUND));
    }

    public PageResult<SkuVO> list(int page, int size) {
        Pageable pageable = PageRequest.of(page - 1, size, Sort.by(Sort.Direction.DESC, "id"));
        Page<Sku> result = skuRepository.findByIsDeletedFalse(pageable);
        return PageResult.of(result.getContent().stream().map(this::toVO).toList(),
                result.getTotalElements(), page, size);
    }

    private void apply(Sku sku, SkuRequest request) {
        sku.setSkuCode(request.getSkuCode());
        sku.setName(request.getName());
        sku.setCategoryId(request.getCategoryId());
        sku.setSpec(request.getSpec());
        sku.setChannel(request.getChannel());
        sku.setPrice(request.getPrice());
        sku.setStock(request.getStock());
        sku.setValidTo(request.getValidTo());
        if (sku.getValidFrom() == null) {
            sku.setValidFrom(LocalDateTime.now().minusDays(1));
        }
    }

    private SkuVO toVO(Sku sku) {
        return SkuVO.builder()
                .id(sku.getId())
                .skuCode(sku.getSkuCode())
                .name(sku.getName())
                .categoryId(sku.getCategoryId())
                .spec(sku.getSpec())
                .channel(sku.getChannel() == null ? null : sku.getChannel().name())
                .channelCode(sku.getChannel() == null ? null : sku.getChannel().getCode())
                .price(sku.getPrice())
                .stock(sku.getStock())
                .validFrom(sku.getValidFrom())
                .validTo(sku.getValidTo())
                .createdAt(sku.getCreatedAt())
                .build();
    }
}
