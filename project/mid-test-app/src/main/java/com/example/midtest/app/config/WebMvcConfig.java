package com.example.midtest.app.config;

import org.springframework.context.annotation.Configuration;
import org.springframework.web.servlet.config.annotation.PathMatchConfigurer;
import org.springframework.web.servlet.config.annotation.WebMvcConfigurer;
import org.springframework.web.util.UrlPathHelper;

/**
 * 开启矩阵变量（@MatrixVariable）支持。
 * Spring Boot 2.x 默认 UrlPathHelper.removeSemicolonContent=true 会吞掉分号内容，
 * 这里关闭它以支持 /special/matrix/{id;key=value} 形式的验证接口。
 * 仅影响路径分号解析，不改变原有接口行为。
 */
@Configuration
public class WebMvcConfig implements WebMvcConfigurer {

    @Override
    public void configurePathMatch(PathMatchConfigurer configurer) {
        UrlPathHelper helper = new UrlPathHelper();
        helper.setRemoveSemicolonContent(false);
        configurer.setUrlPathHelper(helper);
    }
}
