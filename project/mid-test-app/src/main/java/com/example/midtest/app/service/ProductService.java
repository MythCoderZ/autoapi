package com.example.midtest.app.service;

import com.example.midtest.app.dto.ProductRequest;
import com.example.midtest.app.dto.ProductVO;
import com.example.midtest.app.entity.Product;
import com.example.midtest.app.entity.enums.ProductStatus;
import com.example.midtest.app.repository.ProductRepository;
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

@Service
public class ProductService {

    private final ProductRepository productRepository;

    public ProductService(ProductRepository productRepository) {
        this.productRepository = productRepository;
    }

    public PageResult<ProductVO> listPublic(String keyword, int page, int size) {
        Pageable pageable = PageRequest.of(page - 1, size, Sort.by(Sort.Direction.DESC, "id"));
        Page<Product> result;
        if (StringUtils.hasText(keyword)) {
            result = productRepository.findByStatusAndNameContainingIgnoreCase(
                    ProductStatus.ON_SALE, keyword, pageable);
        } else {
            result = productRepository.findByStatus(ProductStatus.ON_SALE, pageable);
        }
        return PageResult.of(result.getContent().stream().map(this::toVO).toList(),
                result.getTotalElements(), page, size);
    }

    public ProductVO getPublic(Long id) {
        Product product = getRequired(id);
        if (product.getStatus() != ProductStatus.ON_SALE) {
            throw new BusinessException(ResultCode.PRODUCT_OFF_SHELF);
        }
        return toVO(product);
    }

    public Product getRequired(Long id) {
        return productRepository.findById(id)
                .orElseThrow(() -> new BusinessException(ResultCode.NOT_FOUND));
    }

    public Product getOnSale(Long id) {
        Product product = getRequired(id);
        if (product.getStatus() != ProductStatus.ON_SALE) {
            throw new BusinessException(ResultCode.PRODUCT_OFF_SHELF);
        }
        return product;
    }

    /**
     * 条件扣减库存，库存不足抛 40006（事务回滚）。
     */
    public void deductStock(Long productId, int quantity) {
        int affected = productRepository.deductStock(productId, quantity);
        if (affected == 0) {
            throw new BusinessException(ResultCode.STOCK_NOT_ENOUGH);
        }
    }

    public void restoreStock(Long productId, int quantity) {
        productRepository.restoreStock(productId, quantity);
    }

    /** 库存预热/补货：把库存补充到指定数量（差值），用于跨接口链路的前置准备。 */
    @Transactional
    public ProductVO replenish(Long id, int quantity) {
        if (quantity < 0) {
            throw new BusinessException(ResultCode.PARAM_INVALID, "补货数量不能为负");
        }
        Product product = getRequired(id);
        if (quantity > 0) {
            productRepository.restoreStock(id, quantity);
        }
        return toVO(productRepository.findById(id).orElse(product));
    }

    @Transactional
    public ProductVO create(ProductRequest request) {
        Product product = new Product();
        apply(product, request);
        productRepository.save(product);
        return toVO(product);
    }

    @Transactional
    public ProductVO update(Long id, ProductRequest request) {
        Product product = getRequired(id);
        apply(product, request);
        productRepository.save(product);
        return toVO(product);
    }

    @Transactional
    public void delete(Long id) {
        Product product = getRequired(id);
        productRepository.delete(product);
    }

    public ProductVO toVO(Product product) {
        return ProductVO.builder()
                .id(product.getId())
                .name(product.getName())
                .description(product.getDescription())
                .price(product.getPrice())
                .stock(product.getStock())
                .status(product.getStatus().name())
                .createdAt(product.getCreatedAt())
                .build();
    }

    private void apply(Product product, ProductRequest request) {
        product.setName(request.getName());
        product.setDescription(request.getDescription());
        product.setPrice(request.getPrice());
        product.setStock(request.getStock());
        product.setStatus(request.getStatus());
    }
}
