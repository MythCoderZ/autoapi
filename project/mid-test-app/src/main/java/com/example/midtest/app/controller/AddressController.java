package com.example.midtest.app.controller;

import com.example.midtest.app.common.LoginUser;
import com.example.midtest.app.dto.AddressRequest;
import com.example.midtest.app.dto.AddressVO;
import com.example.midtest.app.service.AddressService;
import com.example.midtest.common.Result;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.validation.annotation.Validated;
import org.springframework.web.bind.annotation.DeleteMapping;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.PutMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

import javax.validation.Valid;
import javax.validation.constraints.Positive;
import java.util.List;

@RestController
@RequestMapping("/api/addresses")
@Validated
public class AddressController {

    private final AddressService addressService;

    public AddressController(AddressService addressService) {
        this.addressService = addressService;
    }

    @GetMapping
    public Result<List<AddressVO>> list(@AuthenticationPrincipal LoginUser loginUser) {
        return Result.ok(addressService.list(loginUser.getId()));
    }

    @PostMapping
    public Result<AddressVO> create(@AuthenticationPrincipal LoginUser loginUser,
                                    @Valid @RequestBody AddressRequest request) {
        return Result.ok(addressService.create(loginUser.getId(), request));
    }

    @PutMapping("/{id}")
    public Result<AddressVO> update(@AuthenticationPrincipal LoginUser loginUser,
                                    @PathVariable @Positive(message = "地址ID必须为正数") Long id,
                                    @Valid @RequestBody AddressRequest request) {
        return Result.ok(addressService.update(loginUser.getId(), id, request));
    }

    @DeleteMapping("/{id}")
    public Result<Void> delete(@AuthenticationPrincipal LoginUser loginUser,
                               @PathVariable @Positive(message = "地址ID必须为正数") Long id) {
        addressService.delete(loginUser.getId(), id);
        return Result.ok();
    }
}
