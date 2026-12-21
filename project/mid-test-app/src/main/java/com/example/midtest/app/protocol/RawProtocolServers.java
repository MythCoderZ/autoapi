package com.example.midtest.app.protocol;

import lombok.extern.slf4j.Slf4j;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

import javax.annotation.PostConstruct;
import javax.annotation.PreDestroy;
import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.io.PrintWriter;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * 非 HTTP 协议靶场服务：TCP 行协议 + UDP 数据报。
 *
 * 目的：为接口自动化方案提供「多协议」验证点——方案基于 requests 仅支持 HTTP，
 * 此服务暴露其无法覆盖 TCP/UDP 的能力边界。零新增依赖（JDK 原生），独立端口，
 * 不写库、不改业务状态，不影响现有 HTTP 基线。
 *
 * TCP 行协议（每条命令以 \n 结尾）：
 *   PING            -> PONG
 *   ECHO &lt;text&gt;      -> ECHO &lt;text&gt;
 *   UPPER &lt;text&gt;     -> &lt;大写文本&gt;
 *   JSON &lt;json&gt;      -> {"received":"json","echo":&lt;json&gt;}
 *   QUIT            -> BYE（关闭连接）
 * UDP：收到报文 -> 返回 "ECHO:" + 大写文本
 */
@Slf4j
@Component
public class RawProtocolServers {

    @Value("${app.protocol.tcp-port:19090}")
    private int tcpPort;

    @Value("${app.protocol.udp-port:19091}")
    private int udpPort;

    private ServerSocket tcpServer;
    private DatagramSocket udpServer;
    private volatile boolean running = true;
    private ExecutorService pool;

    @PostConstruct
    public void start() {
        pool = Executors.newCachedThreadPool(r -> {
            Thread t = new Thread(r, "protocol-server");
            t.setDaemon(true);
            return t;
        });
        startTcp();
        startUdp();
    }

    private void startTcp() {
        try {
            tcpServer = new ServerSocket(tcpPort);
            log.info("TCP 靶场服务启动: port={}", tcpPort);
            pool.submit(() -> {
                while (running) {
                    try {
                        Socket client = tcpServer.accept();
                        pool.submit(() -> handleTcp(client));
                    } catch (IOException e) {
                        if (running) {
                            log.warn("TCP accept 异常: {}", e.getMessage());
                        }
                    }
                }
            });
        } catch (IOException e) {
            log.error("TCP 靶场服务启动失败: port={}, err={}", tcpPort, e.getMessage());
        }
    }

    private void handleTcp(Socket client) {
        try (client;
             BufferedReader reader = new BufferedReader(
                     new InputStreamReader(client.getInputStream(), StandardCharsets.UTF_8));
             PrintWriter writer = new PrintWriter(
                     new OutputStreamWriter(client.getOutputStream(), StandardCharsets.UTF_8), true)) {
            String line;
            while ((line = reader.readLine()) != null) {
                String cmd = line.trim();
                String response;
                if (cmd.equals("QUIT")) {
                    writer.println("BYE");
                    break;
                } else if (cmd.equals("PING")) {
                    response = "PONG";
                } else if (cmd.startsWith("ECHO ")) {
                    response = "ECHO " + cmd.substring(5);
                } else if (cmd.startsWith("UPPER ")) {
                    response = cmd.substring(6).toUpperCase();
                } else if (cmd.startsWith("JSON ")) {
                    response = "{\"received\":\"json\",\"echo\":" + cmd.substring(5) + "}";
                } else {
                    response = "ERR unknown command: " + cmd;
                }
                writer.println(response);
            }
        } catch (IOException e) {
            log.debug("TCP 连接关闭: {}", e.getMessage());
        }
    }

    private void startUdp() {
        try {
            udpServer = new DatagramSocket(udpPort);
            log.info("UDP 靶场服务启动: port={}", udpPort);
            pool.submit(() -> {
                byte[] buf = new byte[4096];
                while (running) {
                    try {
                        DatagramPacket in = new DatagramPacket(buf, buf.length);
                        udpServer.receive(in);
                        String text = new String(in.getData(), in.getOffset(), in.getLength(),
                                StandardCharsets.UTF_8).trim();
                        byte[] out = ("ECHO:" + text.toUpperCase()).getBytes(StandardCharsets.UTF_8);
                        DatagramPacket resp = new DatagramPacket(out, out.length,
                                InetAddress.getByName(in.getAddress().getHostAddress()), in.getPort());
                        udpServer.send(resp);
                    } catch (IOException e) {
                        if (running) {
                            log.warn("UDP 处理异常: {}", e.getMessage());
                        }
                    }
                }
            });
        } catch (IOException e) {
            log.error("UDP 靶场服务启动失败: port={}, err={}", udpPort, e.getMessage());
        }
    }

    @PreDestroy
    public void stop() {
        running = false;
        if (tcpServer != null) {
            try {
                tcpServer.close();
            } catch (IOException ignored) {
            }
        }
        if (udpServer != null) {
            udpServer.close();
        }
        if (pool != null) {
            pool.shutdownNow();
        }
        log.info("TCP/UDP 靶场服务已停止");
    }
}
