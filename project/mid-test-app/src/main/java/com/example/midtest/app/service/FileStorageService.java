package com.example.midtest.app.service;

import com.example.midtest.common.BusinessException;
import com.example.midtest.common.ResultCode;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.core.io.Resource;
import org.springframework.core.io.UrlResource;
import org.springframework.stereotype.Service;
import org.springframework.util.StringUtils;
import org.springframework.web.multipart.MultipartFile;
import org.springframework.web.multipart.MaxUploadSizeExceededException;

import java.io.IOException;
import java.io.InputStream;
import java.net.MalformedURLException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.nio.file.StandardCopyOption;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.UUID;

@Service
public class FileStorageService {

    private static final long MAX_SIZE = 5L * 1024L * 1024L;
    private static final Set<String> ALLOWED_EXTENSIONS = Set.of("png", "jpg", "jpeg", "pdf", "txt");

    private final Path root;

    public FileStorageService(@Value("${app.upload.dir:./uploads}") String uploadDir) {
        this.root = Paths.get(uploadDir).toAbsolutePath().normalize();
        try {
            Files.createDirectories(root);
        } catch (IOException ex) {
            throw new IllegalStateException("无法创建上传目录: " + root, ex);
        }
    }

    public Map<String, Object> store(MultipartFile file) {
        if (file == null || file.isEmpty()) {
            throw new BusinessException(ResultCode.PARAM_INVALID, "上传文件不能为空");
        }
        if (file.getSize() > MAX_SIZE) {
            throw new MaxUploadSizeExceededException(MAX_SIZE);
        }
        String originalName = StringUtils.cleanPath(file.getOriginalFilename() == null ? "" : file.getOriginalFilename());
        String extension = StringUtils.getFilenameExtension(originalName);
        if (extension == null || !ALLOWED_EXTENSIONS.contains(extension.toLowerCase(Locale.ROOT))) {
            throw new BusinessException(ResultCode.PARAM_INVALID, "仅支持 png/jpg/jpeg/pdf/txt 文件");
        }
        String filename = UUID.randomUUID().toString().replace("-", "") + "." + extension.toLowerCase(Locale.ROOT);
        Path target = root.resolve(filename).normalize();
        if (!target.startsWith(root)) {
            throw new BusinessException(ResultCode.PARAM_INVALID, "非法文件名");
        }
        try (InputStream in = file.getInputStream()) {
            Files.copy(in, target, StandardCopyOption.REPLACE_EXISTING);
        } catch (IOException ex) {
            throw new BusinessException(ResultCode.INTERNAL_ERROR, "文件保存失败");
        }

        Map<String, Object> result = new LinkedHashMap<>();
        result.put("filename", filename);
        result.put("originalFilename", originalName);
        result.put("size", file.getSize());
        result.put("url", "/api/files/" + filename);
        return result;
    }

    public Resource load(String filename) {
        if (!StringUtils.hasText(filename) || filename.contains("..")
                || filename.contains("/") || filename.contains("\\")) {
            throw new BusinessException(ResultCode.PARAM_INVALID, "非法文件名");
        }
        Path target = root.resolve(filename).normalize();
        if (!target.startsWith(root)) {
            throw new BusinessException(ResultCode.PARAM_INVALID, "非法文件名");
        }
        if (!Files.exists(target) || !Files.isReadable(target)) {
            throw new BusinessException(ResultCode.NOT_FOUND);
        }
        try {
            return new UrlResource(target.toUri());
        } catch (MalformedURLException ex) {
            throw new BusinessException(ResultCode.NOT_FOUND);
        }
    }

    public String probeContentType(String filename) {
        try {
            String contentType = Files.probeContentType(root.resolve(filename));
            return contentType == null ? "application/octet-stream" : contentType;
        } catch (IOException ex) {
            return "application/octet-stream";
        }
    }
}
