# Pairwise 成对组合测试 — 单接口多参数覆盖规则

> 当一个接口有 ≥2 个可枚举值参数时，用 Pairwise 算法生成最小覆盖集，保证每个参数对的所有值组合至少出现一次。
> 比全组合指数级缩减：4 个参数各 3 值 → 全组合 81 条 → Pairwise ≈ 9 条。

## 什么时候触发

对 `enriched_registry.json` 中每个接口，检查 request.body / path_params / query_params：
- 有 ≥2 个字段具有可枚举值 → 触发 Pairwise
- 可枚举值来源：
  1. `enum_values`（detector 从 Java enum 提取）
  2. `java_enum`（同上）
  3. `constraints.size` / `constraints.min-max`（数值区间 → 生成 min, mid, max 三个代表值）
  4. `type=boolean` → [true, false]
- 只有 1 个可枚举参数 → 直接跑枚举全部值（不降级为 Pairwise）

## 生成流程

```
对接口 POST /api/order/submit，参数：
  productType: ["book", "electronics", "clothing"]   (3值)
  paymentMethod: ["credit", "alipay", "cod"]          (3值)
  shippingSpeed: ["standard", "express"]              (2值)
  insurance: [true, false]                            (2值)

Step 1: 调用 scripts/pairwise.py --interface-json interface.json
Step 2: 输出 combinations 数组，每个组合 → 一条独立 scenario yaml step
Step 3: 每条 step 标记 strategy: pairwise + pairwise_group_id
Step 4: 对"不可能组合"添加约束（如 IF payment="cod" THEN productType <> "electronics"）
Step 5: 全组合 fallback：当 Pairwise 产出 ≤ 全组合 80% 时，额外跑全组合作为补充
```

## scenario yaml 输出格式

```yaml
# scenarios/pairwise/order_submit_pairwise.yaml
name: "order/submit_pairwise_组合覆盖"
interface: "POST /api/order/submit"
pairwise:
  parameters_covered: ["productType", "paymentMethod", "shippingSpeed", "insurance"]
  full_combinations: 36
  pairwise_combinations: 9
  reduction_ratio: 0.75
steps:
  - name: "pairwise_1"
    pairwise_group_id: "pw_order_submit_1"
    method: POST
    path: /api/order/submit
    request:
      contentType: application/json
      body:
        productType: "book"
        paymentMethod: "credit"
        shippingSpeed: "express"
        insurance: true
    assertions:
      status_code: 200
      jsonpath:
        - path: "$.data.orderId"
          operator: exists
    evidence_kind: plan
```

## 约束语法（PICT 风格，pairwise.py 原生支持）

```
IF [productType] = "electronics" THEN [paymentMethod] <> "cod";
IF [paymentMethod] = "cod" THEN [shippingSpeed] <> "express";
IF [insurance] = false THEN [productType] IN {"book", "clothing"};
```

## 边界条件

| 情况 | 处理 |
|------|------|
| 参数中有字段无枚举值（如自由文本 name） | 排除出 Pairwise，用 representative 默认值 |
| 某些组合被业务逻辑禁止 | 添加约束表达式 |
| 参数 >6 个 | 仍跑 Pairwise（贪心算法保证 pairwise 覆盖）|
| 接口只有 1 个可枚举参数 | 枚举全值，不降级 |
| Pairwise 产出 ≥ 全组合 80% | 直接跑全组合 |

## 调用方式

LLM 在 modeler Step 1（单接口覆盖）中：
1. 遍历 enriched_registry 的 interfaces
2. 对每个接口调用 `scripts/pairwise.py --interface-json <接口JSON>`
3. 根据 pairwise.py 返回的 combinations 生成 scenario yaml
4. 把 pairwise 结果写入 modeling_notes.md 的"组合覆盖"章节
