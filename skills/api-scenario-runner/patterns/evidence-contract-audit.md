# Evidence Contract Step 0 审计（Runner 侧）

## 审计时机

runner 启动时，在 schema 校验之前执行。

## 审计内容

### 1. evidence_kind 分布统计

对 scenario yaml 中所有 step 统计 evidence_kind 分布：

```json
{
  "evidence_distribution": {
    "fact": 12,
    "inference": 3,
    "plan": 1,
    "missing": 0
  },
  "action": "skip_plan_steps + flag_inference_steps"
}
```

### 2. Plan 类型 step 处理

- evidence_kind=`plan` 的 step → **跳过执行**，execution_report 中标记 `"status": "SKIPPED_PLAN_ONLY"`
- 不进入 step 的 depends_on 依赖链，若后续 step depends_on 一个 plan step → 该后续 step 也标记为 SKIPPED（除非明确声明 depends_on 可以跳过）

### 3. Inference 类型 step 安全降级

- 正常执行，但 Repair Agent 介入条件更严格：
  - **允许修复**：E5（网络超时重试）、E6（临时 5xx）
  - **禁止自动修复**：E1（断言失败——因为 expected 值可能是 inference 推断的）、E2（DB 断言失败）
- execution_report 中 inference step 的 assertion 失败 → `"status": "FAILED_INFERENCE_ASSERTION"` 标注，不自动重写 expected

### 4. 六类输入审计

继承 detector 的 input_audit + modeler 的 clarifications，若存在 unresolved conflict → 写入 execution_audit.json 的 warnings 数组。

### 5. 审计输出

`execution_audit.json` 在执行开始时创建，执行结束时追加执行结果分布：

```json
{
  "evidence_distribution": {
    "fact": { "total": 12, "passed": 10, "failed": 2, "skipped": 0 },
    "inference": { "total": 3, "passed": 1, "failed": 2, "skipped": 0 },
    "plan": { "total": 1, "passed": 0, "failed": 0, "skipped": 1 }
  },
  "warnings": [
    "inference step 'neg_N1_1_POST /api/user' failed — expected_status=400 may be incorrect",
    "clarifications.md CL-02 unresolved: shared method 'X' has ambiguous callers"
  ]
}
```

## 安全红线

1. **永远不把 inference 的 expected 值当作真相**：如果 inference step 断言失败 → runner 报告失败，交给人类确认是否应修正 expected
2. **plan step 永远不执行**：runner 遇到 plan step → 跳过，不猜测 plan 的执行逻辑
3. **execution 永远标记自己的输出**：所有 runner 产生的执行结果 evidence_kind=execution
