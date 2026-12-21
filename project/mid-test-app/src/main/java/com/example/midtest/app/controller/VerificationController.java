package com.example.midtest.app.controller;

import com.example.midtest.app.config.VerificationFlags;
import com.example.midtest.common.Result;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.util.Map;

/**
 * 验证开关接口：供自动化方案在「正确态 / 缺陷态」之间切换，验证判定可信度。
 *
 * <p>典型验证流程：
 * <pre>
 *   1) GET  /api/public/verification/flags            → 确认全关
 *   2) 跑场景集                                        → 期望全 passed
 *   3) POST /api/public/verification/flags?bug=pricing&on=true
 *   4) 跑同一场景集                                    → 期望相关用例 FAIL 且 CI 阻断
 *   5) POST .../flags?bug=pricing&on=false            → 复位
 * </pre>
 * 注意：此接口刻意放在 public 下、无鉴权，专为靶场验证设计，不代表生产实践。</p>
 */
@RestController
@RequestMapping("/api/public/verification")
public class VerificationController {

    private final VerificationFlags flags;

    public VerificationController(VerificationFlags flags) {
        this.flags = flags;
    }

    @GetMapping("/flags")
    public Result<Map<String, Object>> flags() {
        return Result.ok(flags.snapshot());
    }

    /**
     * 切换开关。bug 取值：pricing / statusMachine / refundWriteback / all。
     */
    @PostMapping("/flags")
    public Result<Map<String, Object>> setFlag(
            @RequestParam String bug,
            @RequestParam(defaultValue = "true") boolean on) {
        switch (bug) {
            case "pricing":
                flags.setPricingBug(on);
                break;
            case "statusMachine":
                flags.setStatusMachineBug(on);
                break;
            case "refundWriteback":
                flags.setRefundWritebackBug(on);
                break;
            case "optimisticLock":
                flags.setOptimisticLockConflict(on);
                break;
            case "serverError":
                flags.setForceServerError(on);
                break;
            case "authzBypass":
                flags.setAuthzBypassBug(on);
                break;
            case "breakingChange":
                flags.setContractBreakingChange(on);
                break;
            case "workflowLoose":
                flags.setWorkflowLooseBug(on);
                break;
            case "batchPartialFail":
                flags.setBatchPartialFailBug(on);
                break;
            case "webhookSignature":
                flags.setWebhookSignatureBug(on);
                break;
            case "quotaExhausted":
                flags.setQuotaExhaustedBug(on);
                break;
            case "tenantIsolation":
                flags.setTenantIsolationBug(on);
                break;
            case "precision":
                flags.setPrecisionBug(on);
                break;
            case "slow":
                // 用 on 参数承载毫秒数：on=true 设为 800ms，false 复位 0
                flags.setSlowResponseMs(on ? 800 : 0);
                break;
            case "all":
                flags.setPricingBug(on);
                flags.setStatusMachineBug(on);
                flags.setRefundWritebackBug(on);
                flags.setOptimisticLockConflict(on);
                flags.setForceServerError(on);
                flags.setAuthzBypassBug(on);
                flags.setContractBreakingChange(on);
                flags.setWorkflowLooseBug(on);
                flags.setBatchPartialFailBug(on);
                flags.setWebhookSignatureBug(on);
                flags.setQuotaExhaustedBug(on);
                flags.setTenantIsolationBug(on);
                flags.setPrecisionBug(on);
                flags.setSlowResponseMs(on ? 800 : 0);
                break;
            default:
                return Result.fail(40001, "未知缺陷开关: " + bug);
        }
        return Result.ok(flags.snapshot());
    }
}
