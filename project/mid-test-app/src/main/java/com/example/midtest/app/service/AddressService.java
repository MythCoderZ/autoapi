package com.example.midtest.app.service;

import com.example.midtest.app.dto.AddressRequest;
import com.example.midtest.app.dto.AddressVO;
import com.example.midtest.app.entity.Address;
import com.example.midtest.app.repository.AddressRepository;
import com.example.midtest.common.BusinessException;
import com.example.midtest.common.ResultCode;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

import java.util.List;

@Service
public class AddressService {

    private final AddressRepository addressRepository;

    public AddressService(AddressRepository addressRepository) {
        this.addressRepository = addressRepository;
    }

    public List<AddressVO> list(Long userId) {
        return addressRepository.findByUserIdOrderByIdDesc(userId).stream().map(this::toVO).toList();
    }

    @Transactional
    public AddressVO create(Long userId, AddressRequest request) {
        Address address = new Address();
        address.setUserId(userId);
        copy(request, address);
        boolean firstAddress = addressRepository.countByUserId(userId) == 0;
        boolean isDefault = Boolean.TRUE.equals(request.getIsDefault()) || firstAddress;
        if (isDefault) {
            resetDefault(userId);
        }
        address.setIsDefault(isDefault);
        addressRepository.save(address);
        return toVO(address);
    }

    @Transactional
    public AddressVO update(Long userId, Long id, AddressRequest request) {
        Address address = getOwned(userId, id);
        copy(request, address);
        if (Boolean.TRUE.equals(request.getIsDefault())) {
            resetDefault(userId);
            address.setIsDefault(true);
        }
        addressRepository.save(address);
        return toVO(address);
    }

    @Transactional
    public void delete(Long userId, Long id) {
        Address address = getOwned(userId, id);
        addressRepository.delete(address);
    }

    /**
     * 只能操作自己的地址，否则 40008。
     */
    public Address getOwned(Long userId, Long id) {
        Address address = addressRepository.findById(id)
                .orElseThrow(() -> new BusinessException(ResultCode.NOT_FOUND));
        if (!address.getUserId().equals(userId)) {
            throw new BusinessException(ResultCode.ADDRESS_NOT_OWNED);
        }
        return address;
    }

    public AddressVO toVO(Address address) {
        return AddressVO.builder()
                .id(address.getId())
                .userId(address.getUserId())
                .receiver(address.getReceiver())
                .phone(address.getPhone())
                .province(address.getProvince())
                .city(address.getCity())
                .detail(address.getDetail())
                .isDefault(address.getIsDefault())
                .build();
    }

    private void copy(AddressRequest request, Address address) {
        address.setReceiver(request.getReceiver());
        address.setPhone(request.getPhone());
        address.setProvince(request.getProvince());
        address.setCity(request.getCity());
        address.setDetail(request.getDetail());
        if (address.getIsDefault() == null) {
            address.setIsDefault(false);
        }
    }

    private void resetDefault(Long userId) {
        List<Address> addresses = addressRepository.findByUserIdOrderByIdDesc(userId);
        for (Address item : addresses) {
            if (Boolean.TRUE.equals(item.getIsDefault())) {
                item.setIsDefault(false);
                addressRepository.save(item);
            }
        }
    }
}
