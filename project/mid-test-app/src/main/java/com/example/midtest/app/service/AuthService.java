package com.example.midtest.app.service;

import com.example.midtest.app.dto.AuthResponse;
import com.example.midtest.app.dto.LoginRequest;
import com.example.midtest.app.dto.RegisterRequest;
import com.example.midtest.app.entity.SysUser;
import com.example.midtest.app.entity.enums.Role;
import com.example.midtest.app.entity.enums.UserStatus;
import com.example.midtest.app.repository.SysUserRepository;
import com.example.midtest.app.security.JwtService;
import com.example.midtest.common.BusinessException;
import com.example.midtest.common.ResultCode;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.util.StringUtils;

@Service
public class AuthService {

    private final SysUserRepository sysUserRepository;
    private final PasswordEncoder passwordEncoder;
    private final JwtService jwtService;
    private final NotificationService notificationService;

    public AuthService(SysUserRepository sysUserRepository,
                       PasswordEncoder passwordEncoder,
                       JwtService jwtService,
                       NotificationService notificationService) {
        this.sysUserRepository = sysUserRepository;
        this.passwordEncoder = passwordEncoder;
        this.jwtService = jwtService;
        this.notificationService = notificationService;
    }

    @Transactional
    public AuthResponse register(RegisterRequest request) {
        if (sysUserRepository.existsByUsername(request.getUsername())) {
            throw new BusinessException(ResultCode.USERNAME_EXISTS);
        }
        SysUser user = new SysUser();
        user.setUsername(request.getUsername());
        user.setPassword(passwordEncoder.encode(request.getPassword()));
        user.setNickname(StringUtils.hasText(request.getNickname())
                ? request.getNickname() : request.getUsername());
        user.setEmail(request.getEmail());
        user.setPhone(request.getPhone());
        user.setRole(Role.USER);
        user.setStatus(UserStatus.ACTIVE);
        sysUserRepository.save(user);
        notificationService.notifyUserRegistered(user);
        return buildAuthResponse(user);
    }

    public AuthResponse login(LoginRequest request) {
        SysUser user = sysUserRepository.findByUsername(request.getUsername())
                .orElseThrow(() -> new BusinessException(ResultCode.BAD_CREDENTIALS));
        if (user.getStatus() != UserStatus.ACTIVE
                || !passwordEncoder.matches(request.getPassword(), user.getPassword())) {
            throw new BusinessException(ResultCode.BAD_CREDENTIALS);
        }
        return buildAuthResponse(user);
    }

    public AuthResponse refresh(Long userId) {
        SysUser user = sysUserRepository.findById(userId)
                .orElseThrow(() -> new BusinessException(ResultCode.UNAUTHORIZED));
        if (user.getStatus() != UserStatus.ACTIVE) {
            throw new BusinessException(ResultCode.UNAUTHORIZED);
        }
        return buildAuthResponse(user);
    }

    public AuthResponse buildAuthResponse(SysUser user) {
        String token = jwtService.generateToken(user.getId(), user.getUsername(), user.getRole());
        return AuthResponse.builder()
                .token(token)
                .userId(user.getId())
                .username(user.getUsername())
                .role(user.getRole().name())
                .build();
    }
}
