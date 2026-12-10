package com.example.midtest.app.controller;

import com.example.midtest.app.common.LoginUser;
import com.example.midtest.app.dto.UpdateProfileRequest;
import com.example.midtest.app.dto.UserVO;
import com.example.midtest.app.service.UserService;
import com.example.midtest.common.Result;
import org.springframework.security.core.annotation.AuthenticationPrincipal;
import org.springframework.validation.annotation.Validated;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PutMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

import javax.validation.Valid;
import javax.validation.constraints.Positive;

@RestController
@RequestMapping("/api/users")
@Validated
public class UserController {

    private final UserService userService;

    public UserController(UserService userService) {
        this.userService = userService;
    }

    @GetMapping("/me")
    public Result<UserVO> me(@AuthenticationPrincipal LoginUser loginUser) {
        return Result.ok(userService.currentUser(loginUser.getId()));
    }

    @PutMapping("/me")
    public Result<UserVO> updateMe(@AuthenticationPrincipal LoginUser loginUser,
                                   @Valid @RequestBody UpdateProfileRequest request) {
        return Result.ok(userService.updateProfile(loginUser.getId(), request));
    }

    @GetMapping("/{id}")
    public Result<UserVO> getById(@AuthenticationPrincipal LoginUser loginUser,
                                  @PathVariable @Positive(message = "用户ID必须为正数") Long id) {
        return Result.ok(userService.getById(id, loginUser));
    }
}
