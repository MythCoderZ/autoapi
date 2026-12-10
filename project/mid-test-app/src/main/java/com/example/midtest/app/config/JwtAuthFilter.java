package com.example.midtest.app.config;

import com.example.midtest.app.common.LoginUser;
import com.example.midtest.app.entity.SysUser;
import com.example.midtest.app.entity.enums.UserStatus;
import com.example.midtest.app.repository.SysUserRepository;
import com.example.midtest.app.security.JwtService;
import io.jsonwebtoken.Claims;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.security.authentication.UsernamePasswordAuthenticationToken;
import org.springframework.security.core.context.SecurityContextHolder;
import org.springframework.security.web.authentication.WebAuthenticationDetailsSource;
import org.springframework.web.filter.OncePerRequestFilter;

import javax.servlet.FilterChain;
import javax.servlet.ServletException;
import javax.servlet.http.HttpServletRequest;
import javax.servlet.http.HttpServletResponse;
import java.io.IOException;

/**
 * 从 Authorization: Bearer <token> 解析登录态。
 */
public class JwtAuthFilter extends OncePerRequestFilter {

    private static final Logger log = LoggerFactory.getLogger(JwtAuthFilter.class);

    private final JwtService jwtService;
    private final SysUserRepository sysUserRepository;

    public JwtAuthFilter(JwtService jwtService, SysUserRepository sysUserRepository) {
        this.jwtService = jwtService;
        this.sysUserRepository = sysUserRepository;
    }

    @Override
    protected void doFilterInternal(HttpServletRequest request, HttpServletResponse response, FilterChain filterChain)
            throws ServletException, IOException {
        String token = jwtService.resolveToken(request);
        if (token != null && SecurityContextHolder.getContext().getAuthentication() == null) {
            try {
                Claims claims = jwtService.parse(token);
                Long userId = Long.valueOf(claims.getSubject());
                SysUser user = sysUserRepository.findById(userId).orElse(null);
                if (user != null && UserStatus.ACTIVE == user.getStatus()) {
                    LoginUser loginUser = new LoginUser(user.getId(), user.getUsername(), user.getPassword(), user.getRole());
                    UsernamePasswordAuthenticationToken authentication =
                            new UsernamePasswordAuthenticationToken(loginUser, null, loginUser.getAuthorities());
                    authentication.setDetails(new WebAuthenticationDetailsSource().buildDetails(request));
                    SecurityContextHolder.getContext().setAuthentication(authentication);
                }
            } catch (Exception ex) {
                SecurityContextHolder.clearContext();
                log.debug("JWT 解析失败: {}", ex.getMessage());
            }
        }
        filterChain.doFilter(request, response);
    }
}
