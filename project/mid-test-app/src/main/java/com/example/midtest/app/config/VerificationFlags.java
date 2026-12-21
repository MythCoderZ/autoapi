package com.example.midtest.app.config;

import org.springframework.boot.context.properties.ConfigurationProperties;
import org.springframework.stereotype.Component;

import java.util.LinkedHashMap;
import java.util.Map;

/**
 * 验证开关：控制靶场中「可注入缺陷」的启用状态，默认全部关闭（保护现有基线）。
 *
 * <p>用途：同一套接口场景跑两遍——
 * <ol>
 *   <li>开关关闭（默认）：业务正确，场景应全部 passed；</li>
 *   <li>开关打开：业务被注入缺陷，若方案正确应判 FAIL 并阻断 CI；
 *       若仍显示 passed_with_skips，说明命中「假绿」缺陷。</li>
 * </ol>
 * 这样把「方案能不能抓到 bug」变成可重复、可断言的实验，而不是靠肉眼判断。</p>
 */
@Component
@ConfigurationProperties(prefix = "verification")
public class VerificationFlags {

    /** 价格计算缺陷：折扣率方向算反（8折券变成加价）。默认关闭。 */
    private boolean pricingBug = false;

    /** 订单状态机缺陷：允许对已取消订单支付。默认关闭。 */
    private boolean statusMachineBug = false;

    /** 退款审核缺陷：审核通过不回写订单状态。默认关闭。 */
    private boolean refundWritebackBug = false;

    /** 并发：乐观锁冲突模拟（返回 409 语义的业务码）。默认关闭。 */
    private boolean optimisticLockConflict = false;

    /** 异常：强制返回 5xx。默认关闭。 */
    private boolean forceServerError = false;

    /** 异常：慢响应（毫秒），0 表示不延迟。默认 0。 */
    private int slowResponseMs = 0;

    /** 安全：越权缺陷开关（关闭时正确校验，开启时放行越权）。默认关闭。 */
    private boolean authzBypassBug = false;

    /** 契约：breaking change 模拟（开启后 v2 移除/改字段类型）。默认关闭。 */
    private boolean contractBreakingChange = false;

    /** 生产链路：工作流前序依赖校验放宽（可直接跳步），模拟链路编排失效。默认关闭。 */
    private boolean workflowLooseBug = false;

    /** 生产链路：批量操作注入逐项失败但总体仍报成功。默认关闭。 */
    private boolean batchPartialFailBug = false;

    /** 生产链路：回调签名错误/缺失，模拟第三方通知验签缺陷。默认关闭。 */
    private boolean webhookSignatureBug = false;

    /** 生产链路：配额耗尽（429 语义）。默认关闭。 */
    private boolean quotaExhaustedBug = false;

    /** 生产链路：多租户隔离失效，可见其他租户数据。默认关闭。 */
    private boolean tenantIsolationBug = false;

    /** 生产链路：金额精度/时区计算缺陷（float 累加误差、忽略时区）。默认关闭。 */
    private boolean precisionBug = false;

    public boolean isOptimisticLockConflict() {
        return optimisticLockConflict;
    }

    public void setOptimisticLockConflict(boolean optimisticLockConflict) {
        this.optimisticLockConflict = optimisticLockConflict;
    }

    public boolean isForceServerError() {
        return forceServerError;
    }

    public void setForceServerError(boolean forceServerError) {
        this.forceServerError = forceServerError;
    }

    public int getSlowResponseMs() {
        return slowResponseMs;
    }

    public void setSlowResponseMs(int slowResponseMs) {
        this.slowResponseMs = slowResponseMs;
    }

    public boolean isAuthzBypassBug() {
        return authzBypassBug;
    }

    public void setAuthzBypassBug(boolean authzBypassBug) {
        this.authzBypassBug = authzBypassBug;
    }

    public boolean isContractBreakingChange() {
        return contractBreakingChange;
    }

    public void setContractBreakingChange(boolean contractBreakingChange) {
        this.contractBreakingChange = contractBreakingChange;
    }

    public boolean isWorkflowLooseBug() {
        return workflowLooseBug;
    }

    public void setWorkflowLooseBug(boolean workflowLooseBug) {
        this.workflowLooseBug = workflowLooseBug;
    }

    public boolean isBatchPartialFailBug() {
        return batchPartialFailBug;
    }

    public void setBatchPartialFailBug(boolean batchPartialFailBug) {
        this.batchPartialFailBug = batchPartialFailBug;
    }

    public boolean isWebhookSignatureBug() {
        return webhookSignatureBug;
    }

    public void setWebhookSignatureBug(boolean webhookSignatureBug) {
        this.webhookSignatureBug = webhookSignatureBug;
    }

    public boolean isQuotaExhaustedBug() {
        return quotaExhaustedBug;
    }

    public void setQuotaExhaustedBug(boolean quotaExhaustedBug) {
        this.quotaExhaustedBug = quotaExhaustedBug;
    }

    public boolean isTenantIsolationBug() {
        return tenantIsolationBug;
    }

    public void setTenantIsolationBug(boolean tenantIsolationBug) {
        this.tenantIsolationBug = tenantIsolationBug;
    }

    public boolean isPrecisionBug() {
        return precisionBug;
    }

    public void setPrecisionBug(boolean precisionBug) {
        this.precisionBug = precisionBug;
    }

    public boolean isPricingBug() {
        return pricingBug;
    }

    public void setPricingBug(boolean pricingBug) {
        this.pricingBug = pricingBug;
    }

    public boolean isStatusMachineBug() {
        return statusMachineBug;
    }

    public void setStatusMachineBug(boolean statusMachineBug) {
        this.statusMachineBug = statusMachineBug;
    }

    public boolean isRefundWritebackBug() {
        return refundWritebackBug;
    }

    public void setRefundWritebackBug(boolean refundWritebackBug) {
        this.refundWritebackBug = refundWritebackBug;
    }

    /** 供验证接口读取当前所有开关状态。 */
    public Map<String, Object> snapshot() {
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("pricingBug", pricingBug);
        m.put("statusMachineBug", statusMachineBug);
        m.put("refundWritebackBug", refundWritebackBug);
        m.put("optimisticLockConflict", optimisticLockConflict);
        m.put("forceServerError", forceServerError);
        m.put("slowResponseMs", slowResponseMs);
        m.put("authzBypassBug", authzBypassBug);
        m.put("contractBreakingChange", contractBreakingChange);
        m.put("workflowLooseBug", workflowLooseBug);
        m.put("batchPartialFailBug", batchPartialFailBug);
        m.put("webhookSignatureBug", webhookSignatureBug);
        m.put("quotaExhaustedBug", quotaExhaustedBug);
        m.put("tenantIsolationBug", tenantIsolationBug);
        m.put("precisionBug", precisionBug);
        return m;
    }
}
