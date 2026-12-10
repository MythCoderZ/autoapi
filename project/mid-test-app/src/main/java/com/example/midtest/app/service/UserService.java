package com.example.midtest.app.service;

import com.example.midtest.app.common.LoginUser;
import com.example.midtest.app.dto.UpdateProfileRequest;
import com.example.midtest.app.dto.UserVO;
import com.example.midtest.app.entity.SysUser;
import com.example.midtest.app.entity.enums.Role;
import com.example.midtest.app.repository.SysUserRepository;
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
public class UserService {

    private final SysUserRepository sysUserRepository;

    public UserService(SysUserRepository sysUserRepository) {
        this.sysUserRepository = sysUserRepository;
    }

    public UserVO currentUser(Long userId) {
        return toVO(getRequired(userId));
    }

    @Transactional
    public UserVO updateProfile(Long userId, UpdateProfileRequest request) {
        SysUser user = getRequired(userId);
        if (StringUtils.hasText(request.getNickname())) {
            user.setNickname(request.getNickname());
        }
        if (StringUtils.hasText(request.getEmail())) {
            user.setEmail(request.getEmail());
        }
        if (StringUtils.hasText(request.getPhone())) {
            user.setPhone(request.getPhone());
        }
        sysUserRepository.save(user);
        return toVO(user);
    }

    public UserVO getById(Long id, LoginUser current) {
        if (!current.isAdmin() && !current.getId().equals(id)) {
            throw new BusinessException(ResultCode.FORBIDDEN);
        }
        return toVO(getRequired(id));
    }

    public PageResult<UserVO> listUsers(String keyword, int page, int size) {
        Pageable pageable = PageRequest.of(page - 1, size, Sort.by(Sort.Direction.DESC, "id"));
        Page<SysUser> result;
        if (StringUtils.hasText(keyword)) {
            result = sysUserRepository.findByUsernameContainingIgnoreCaseOrNicknameContainingIgnoreCase(
                    keyword, keyword, pageable);
        } else {
            result = sysUserRepository.findAll(pageable);
        }
        return PageResult.of(result.getContent().stream().map(this::toVO).toList(),
                result.getTotalElements(), page, size);
    }

    @Transactional
    public UserVO updateRole(Long id, String role) {
        SysUser user = getRequired(id);
        user.setRole(Role.valueOf(role));
        sysUserRepository.save(user);
        return toVO(user);
    }

    public SysUser getRequired(Long id) {
        return sysUserRepository.findById(id)
                .orElseThrow(() -> new BusinessException(ResultCode.NOT_FOUND));
    }

    public UserVO toVO(SysUser user) {
        return UserVO.builder()
                .id(user.getId())
                .username(user.getUsername())
                .nickname(user.getNickname())
                .email(user.getEmail())
                .phone(user.getPhone())
                .role(user.getRole().name())
                .status(user.getStatus().name())
                .createdAt(user.getCreatedAt())
                .build();
    }
}
