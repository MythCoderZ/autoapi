package com.example.midtest.app.controller;

import com.example.midtest.app.config.VerificationFlags;
import com.example.midtest.common.Result;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.ArrayList;
import java.util.HexFormat;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CopyOnWriteArrayList;

/**
 * 生产业务钩子：第三方回调（Webhook）闭环 + 签名校验。
 *
 * <p>真实生产系统大量依赖服务端主动推送：支付成功回调、退款通知、订阅事件。
 * 接口自动化方案若只基于单向 requests 客户端，无法监听服务端推送，闭环直接断掉。
 * 本控制器提供完整闭环：订阅 → 触发 → 服务端异步 POST 回调 → 接收端验签 → ACK，
 * 并给出可观测的投递记录（deliveries）与内置 loopback 接收端，便于实测。</p>
 *
 * <p>缺陷态：webhookSignatureBug=true 时回调签名为固定错误值，验签接口返回 40016，
 * 验证方案是否会「只要 HTTP 200 就判通过」而漏掉验签失败。</p>
 */
@RestController
@RequestMapping("/api/public/webhook")
public class WebhookController {

    private final VerificationFlags flags;
    private final ObjectMapper mapper;
    private final HttpClient http = HttpClient.newBuilder()
            .connectTimeout(Duration.ofSeconds(3)).build();

    private final Map<String, Map<String, Object>> subscriptions = new ConcurrentHashMap<>();
    private final Map<String, Map<String, Object>> deliveries = new ConcurrentHashMap<>();
    private final List<Map<String, Object>> received = new CopyOnWriteArrayList<>();

    public WebhookController(VerificationFlags flags, ObjectMapper mapper) {
        this.flags = flags;
        this.mapper = mapper;
    }

    /** 订阅回调地址：真实系统由第三方在控制台配置。 */
    @PostMapping("/subscribe")
    public Result<Map<String, Object>> subscribe(@RequestBody(required = false) Map<String, Object> body) {
        Map<String, Object> b = body == null ? new LinkedHashMap<>() : body;
        String url = str(b.get("callbackUrl"));
        if (url == null || !url.startsWith("http")) {
            return Result.fail(40001, "callbackUrl 必须是 http(s) 地址");
        }
        String id = "SUB-" + UUID.randomUUID().toString().replace("-", "").substring(0, 8).toUpperCase();
        Map<String, Object> sub = new LinkedHashMap<>();
        sub.put("subscriptionId", id);
        sub.put("callbackUrl", url);
        sub.put("secret", strOrDefault(b.get("secret"), "whsec_test_2026"));
        sub.put("events", b.getOrDefault("events", List.of("ORDER_PAID", "ORDER_REFUNDED")));
        subscriptions.put(id, sub);
        Map<String, Object> d = new LinkedHashMap<>(sub);
        d.put("hint", "调用 /trigger 后服务端会主动 POST 回调到该地址，客户端需自行监听");
        return Result.ok(d);
    }

    /** 触发业务事件：服务端异步推送回调（非客户端单向请求）。 */
    @PostMapping("/trigger")
    public Result<Map<String, Object>> trigger(@RequestBody(required = false) Map<String, Object> body) {
        Map<String, Object> b = body == null ? new LinkedHashMap<>() : body;
        String subId = str(b.get("subscriptionId"));
        Map<String, Object> sub = subscriptions.get(subId);
        if (sub == null) {
            return Result.fail(40401, "订阅不存在: " + subId);
        }
        String event = strOrDefault(b.get("event"), "ORDER_PAID");
        String deliveryId = "DLV-" + UUID.randomUUID().toString().replace("-", "").substring(0, 10).toUpperCase();
        String eventId = "EVT-" + UUID.randomUUID().toString().replace("-", "").substring(0, 8).toUpperCase();
        String ts = String.valueOf(System.currentTimeMillis());
        String payload;
        try {
            payload = mapper.writeValueAsString(b.getOrDefault("payload", Map.of("orderNo", "ORD-DEMO", "amount", "299.00")));
        } catch (Exception e) {
            return Result.fail(40002, "payload 序列化失败");
        }
        String secret = String.valueOf(sub.get("secret"));
        String correctSign;
        try {
            correctSign = sign(secret, ts, payload);
        } catch (Exception e) {
            return Result.fail(50000, "签名计算失败");
        }
        boolean bug = flags.isWebhookSignatureBug();
        String signature = bug ? "BAD-SIGNATURE-INJECTED" : correctSign;

        Map<String, Object> delivery = new LinkedHashMap<>();
        delivery.put("deliveryId", deliveryId);
        delivery.put("eventId", eventId);
        delivery.put("subscriptionId", subId);
        delivery.put("callbackUrl", sub.get("callbackUrl"));
        delivery.put("event", event);
        delivery.put("body", payload);
        delivery.put("timestamp", ts);
        delivery.put("signature", signature);
        delivery.put("signatureExpected", correctSign);
        delivery.put("signatureBug", bug);
        delivery.put("statusCode", null);
        delivery.put("completed", false);
        deliveries.put(deliveryId, delivery);

        HttpRequest req;
        try {
            req = HttpRequest.newBuilder(URI.create(String.valueOf(sub.get("callbackUrl"))))
                    .timeout(Duration.ofSeconds(5))
                    .header("Content-Type", "application/json")
                    .header("X-Event-Id", eventId)
                    .header("X-Delivery-Id", deliveryId)
                    .header("X-Timestamp", ts)
                    .header("X-Signature", signature)
                    .POST(HttpRequest.BodyPublishers.ofString(payload, StandardCharsets.UTF_8))
                    .build();
        } catch (Exception e) {
            return Result.fail(40001, "回调地址非法: " + e.getMessage());
        }
        http.sendAsync(req, HttpResponse.BodyHandlers.ofString(StandardCharsets.UTF_8))
                .whenComplete((resp, err) -> {
                    delivery.put("completed", true);
                    delivery.put("statusCode", err == null ? resp.statusCode() : -1);
                    delivery.put("responseBody", err == null ? resp.body() : String.valueOf(err));
                });

        Map<String, Object> d = new LinkedHashMap<>();
        d.put("deliveryId", deliveryId);
        d.put("event", event);
        d.put("pushMode", "SERVER_INITIATED_ASYNC");
        d.put("signature", signature);
        d.put("next", "客户端需监听 callbackUrl 并对 X-Timestamp + '.' + body 做 HmacSHA256 验签，再调用 /ack");
        return Result.ok(d);
    }

    /** 客户端把收到的回调内容回传，由服务端判定验签是否正确。 */
    @PostMapping("/ack")
    public Result<Map<String, Object>> ack(@RequestBody(required = false) Map<String, Object> body) {
        Map<String, Object> b = body == null ? new LinkedHashMap<>() : body;
        Map<String, Object> delivery = deliveries.get(str(b.get("deliveryId")));
        if (delivery == null) {
            return Result.fail(40401, "投递记录不存在");
        }
        String provided = str(b.get("signature"));
        String expected = String.valueOf(delivery.get("signatureExpected"));
        boolean valid = expected.equals(provided);
        Map<String, Object> d = new LinkedHashMap<>();
        d.put("deliveryId", delivery.get("deliveryId"));
        d.put("signatureValid", valid);
        d.put("signatureBug", delivery.get("signatureBug"));
        d.put("expectedPrefix", expected.substring(0, Math.min(12, expected.length())));
        if (!valid) {
            return new Result<>(40016, "回调签名校验失败", d);
        }
        d.put("acked", true);
        return Result.ok(d);
    }

    /** 内置回环接收端：模拟第三方系统接收服务端主动推送，便于零外部依赖实测闭环。 */
    @PostMapping("/loopback")
    public Map<String, Object> loopback(
            @RequestBody(required = false) String raw,
            @RequestHeader(value = "X-Signature", required = false) String signature,
            @RequestHeader(value = "X-Timestamp", required = false) String timestamp,
            @RequestHeader(value = "X-Event-Id", required = false) String eventId,
            @RequestHeader(value = "X-Delivery-Id", required = false) String deliveryId) {
        String body = raw == null ? "" : raw;
        boolean valid = false;
        String expected = "";
        String secret = null;
        Map<String, Object> delivery = deliveryId == null ? null : deliveries.get(deliveryId);
        if (delivery != null) {
            Map<String, Object> sub = subscriptions.get(String.valueOf(delivery.get("subscriptionId")));
            if (sub != null) {
                secret = String.valueOf(sub.get("secret"));
            }
        }
        if (secret == null) {
            Map<String, Object> sub = subscriptions.values().stream().findFirst().orElse(null);
            if (sub != null) {
                secret = String.valueOf(sub.get("secret"));
            }
        }
        if (secret != null && timestamp != null) {
            try {
                expected = sign(secret, timestamp, body);
                valid = expected.equals(signature);
            } catch (Exception ignored) {
                // 验签失败保持 false
            }
        }
        Map<String, Object> record = new LinkedHashMap<>();
        record.put("eventId", eventId);
        record.put("deliveryId", deliveryId);
        record.put("timestamp", timestamp);
        record.put("signature", signature);
        record.put("signatureValid", valid);
        record.put("body", body);
        received.add(record);
        Map<String, Object> resp = new LinkedHashMap<>();
        resp.put("received", true);
        resp.put("signatureValid", valid);
        return resp;
    }

    @GetMapping("/received")
    public Result<Map<String, Object>> received() {
        Map<String, Object> d = new LinkedHashMap<>();
        d.put("count", received.size());
        d.put("callbacks", new ArrayList<>(received));
        return Result.ok(d);
    }

    @GetMapping("/deliveries")
    public Result<Map<String, Object>> deliveries() {
        Map<String, Object> d = new LinkedHashMap<>();
        d.put("count", deliveries.size());
        d.put("deliveries", new ArrayList<>(deliveries.values()));
        return Result.ok(d);
    }

    @GetMapping("/deliveries/{id}")
    public Result<Map<String, Object>> delivery(@PathVariable String id) {
        Map<String, Object> m = deliveries.get(id);
        return m == null ? Result.fail(40401, "投递记录不存在") : Result.ok(m);
    }

    @GetMapping("/catalog")
    public Result<Map<String, Object>> catalog() {
        Map<String, Object> d = new LinkedHashMap<>();
        d.put("name", "Webhook 回调闭环 + 签名校验");
        d.put("flow", List.of(
                "POST /api/public/webhook/subscribe",
                "POST /api/public/webhook/trigger",
                "POST /api/public/webhook/loopback (由服务端主动推送，非客户端发起)",
                "POST /api/public/webhook/ack"));
        d.put("algorithm", "HmacSHA256(secret, timestamp + '.' + body) 十六进制");
        d.put("verificationPoint", "方案需具备监听服务端推送的能力；webhookSignatureBug 时验签应失败(40016)");
        return Result.ok(d);
    }

    private static String sign(String secret, String ts, String body) throws Exception {
        Mac mac = Mac.getInstance("HmacSHA256");
        mac.init(new SecretKeySpec(secret.getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
        return HexFormat.of().formatHex(mac.doFinal((ts + "." + body).getBytes(StandardCharsets.UTF_8)));
    }

    private static String str(Object o) {
        return o == null ? null : o.toString();
    }

    private static String strOrDefault(Object o, String def) {
        return o == null ? def : o.toString();
    }
}
