package com.example.midtest.app.bootstrap;

import com.example.midtest.app.entity.Address;
import com.example.midtest.app.entity.Coupon;
import com.example.midtest.app.entity.Product;
import com.example.midtest.app.entity.Sku;
import com.example.midtest.app.entity.SysUser;
import com.example.midtest.app.entity.UserCoupon;
import com.example.midtest.app.entity.enums.CouponStatus;
import com.example.midtest.app.entity.enums.CouponType;
import com.example.midtest.app.entity.enums.ProductStatus;
import com.example.midtest.app.entity.enums.Role;
import com.example.midtest.app.entity.enums.SkuChannel;
import com.example.midtest.app.entity.enums.UserCouponStatus;
import com.example.midtest.app.entity.enums.UserStatus;
import com.example.midtest.app.repository.AddressRepository;
import com.example.midtest.app.repository.CouponRepository;
import com.example.midtest.app.repository.ProductRepository;
import com.example.midtest.app.repository.SkuRepository;
import com.example.midtest.app.repository.SysUserRepository;
import com.example.midtest.app.repository.UserCouponRepository;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.CommandLineRunner;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Transactional;

import java.math.BigDecimal;
import java.time.LocalDateTime;

/**
 * 幂等种子数据：已存在用户时直接跳过。
 */
@Component
public class DataInitializer implements CommandLineRunner {

    private static final Logger log = LoggerFactory.getLogger(DataInitializer.class);

    private final SysUserRepository sysUserRepository;
    private final ProductRepository productRepository;
    private final CouponRepository couponRepository;
    private final AddressRepository addressRepository;
    private final UserCouponRepository userCouponRepository;
    private final SkuRepository skuRepository;
    private final PasswordEncoder passwordEncoder;

    public DataInitializer(SysUserRepository sysUserRepository,
                           ProductRepository productRepository,
                           CouponRepository couponRepository,
                           AddressRepository addressRepository,
                           UserCouponRepository userCouponRepository,
                           SkuRepository skuRepository,
                           PasswordEncoder passwordEncoder) {
        this.sysUserRepository = sysUserRepository;
        this.productRepository = productRepository;
        this.couponRepository = couponRepository;
        this.addressRepository = addressRepository;
        this.userCouponRepository = userCouponRepository;
        this.skuRepository = skuRepository;
        this.passwordEncoder = passwordEncoder;
    }

    @Override
    @Transactional
    public void run(String... args) {
        if (sysUserRepository.count() > 0) {
            log.info("种子数据已存在，跳过初始化");
            return;
        }
        LocalDateTime now = LocalDateTime.now();

        SysUser admin = saveUser("admin", "admin123", "管理员", "admin@example.com", "13800000001", Role.ADMIN);
        SysUser alice = saveUser("alice", "Alice@123", "爱丽丝", "alice@example.com", "13800000002", Role.USER);
        SysUser bob = saveUser("bob", "Bob@12345", "鲍勃", "bob@example.com", "13800000003", Role.USER);

        Product keyboard = saveProduct("机械键盘", "87 键机械键盘，青轴", new BigDecimal("299.00"), 50, ProductStatus.ON_SALE);
        Product mouse = saveProduct("无线鼠标", "2.4G 无线鼠标", new BigDecimal("99.00"), 3, ProductStatus.ON_SALE);
        saveProduct("下架显示器", "27 寸 2K 显示器（已下架）", new BigDecimal("1299.00"), 10, ProductStatus.OFF_SHELF);

        Coupon fullCut = saveCoupon("FULL100MINUS10", "满100减10", CouponType.FIXED,
                new BigDecimal("10.00"), new BigDecimal("100.00"), 100, 100,
                now.minusDays(1), now.plusDays(30), CouponStatus.AVAILABLE);
        saveCoupon("PERCENT80", "8折券", CouponType.PERCENT,
                new BigDecimal("0.80"), new BigDecimal("0.00"), 50, 50,
                now.minusDays(1), now.plusDays(30), CouponStatus.AVAILABLE);
        saveCoupon("EXPIRED10", "已过期满减券", CouponType.FIXED,
                new BigDecimal("10.00"), new BigDecimal("100.00"), 10, 10,
                now.minusDays(60), now.minusDays(10), CouponStatus.EXPIRED);

        saveAddress(alice.getId(), "张三", "13800000002", "广东省", "深圳市", "南山区科技园1号", true);
        saveAddress(bob.getId(), "李四", "13800000003", "北京市", "北京市", "海淀区中关村大街2号", true);

        UserCoupon userCoupon = new UserCoupon();
        userCoupon.setUserId(alice.getId());
        userCoupon.setCouponId(fullCut.getId());
        userCoupon.setStatus(UserCouponStatus.UNUSED);
        userCoupon.setClaimedAt(now);
        userCouponRepository.save(userCoupon);

        // SKU 造数验证钩子：唯一键 + 复合唯一(category+spec) + 必填外键 + 枚举编码 + 软删 + 时间窗
        saveSku("SKU-KEYBOARD87", "机械键盘标准版", keyboard.getId(), "87键-青轴",
                SkuChannel.ONLINE, new BigDecimal("279.00"), 30, now.minusDays(1), now.plusDays(60));
        saveSku("SKU-MOUSE24G", "无线鼠标标准版", mouse.getId(), "2.4G-黑色",
                SkuChannel.RETAIL, new BigDecimal("89.00"), 20, now.minusDays(1), now.plusDays(60));

        log.info("种子数据初始化完成: adminId={}, aliceId={}, bobId={}", admin.getId(), alice.getId(), bob.getId());
    }

    private SysUser saveUser(String username, String rawPassword, String nickname,
                             String email, String phone, Role role) {
        SysUser user = new SysUser();
        user.setUsername(username);
        user.setPassword(passwordEncoder.encode(rawPassword));
        user.setNickname(nickname);
        user.setEmail(email);
        user.setPhone(phone);
        user.setRole(role);
        user.setStatus(UserStatus.ACTIVE);
        return sysUserRepository.save(user);
    }

    private Product saveProduct(String name, String description, BigDecimal price,
                                int stock, ProductStatus status) {
        Product product = new Product();
        product.setName(name);
        product.setDescription(description);
        product.setPrice(price);
        product.setStock(stock);
        product.setStatus(status);
        return productRepository.save(product);
    }

    private Coupon saveCoupon(String code, String name, CouponType type, BigDecimal amount,
                              BigDecimal threshold, int totalStock, int remainingStock,
                              LocalDateTime validFrom, LocalDateTime validTo, CouponStatus status) {
        Coupon coupon = new Coupon();
        coupon.setCode(code);
        coupon.setName(name);
        coupon.setType(type);
        coupon.setAmount(amount);
        coupon.setThreshold(threshold);
        coupon.setTotalStock(totalStock);
        coupon.setRemainingStock(remainingStock);
        coupon.setValidFrom(validFrom);
        coupon.setValidTo(validTo);
        coupon.setStatus(status);
        return couponRepository.save(coupon);
    }

    private Sku saveSku(String skuCode, String name, Long categoryId, String spec,
                        SkuChannel channel, BigDecimal price, int stock,
                        LocalDateTime validFrom, LocalDateTime validTo) {
        Sku sku = new Sku();
        sku.setSkuCode(skuCode);
        sku.setName(name);
        sku.setCategoryId(categoryId);
        sku.setSpec(spec);
        sku.setChannel(channel);
        sku.setPrice(price);
        sku.setStock(stock);
        sku.setValidFrom(validFrom);
        sku.setValidTo(validTo);
        return skuRepository.save(sku);
    }

    private Address saveAddress(Long userId, String receiver, String phone, String province,
                                String city, String detail, boolean isDefault) {
        Address address = new Address();
        address.setUserId(userId);
        address.setReceiver(receiver);
        address.setPhone(phone);
        address.setProvince(province);
        address.setCity(city);
        address.setDetail(detail);
        address.setIsDefault(isDefault);
        return addressRepository.save(address);
    }
}
