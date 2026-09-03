# Paris BFF PATCH full-context 完整性校验方案与实施计划

日期：2026-07-11

## 目标

在现有 `media patch-product` 安全护栏基础上，再补一层 **full-context 完整性校验**。

当前已完成的安全能力：
- live product 读取失败时 fail-closed
- `variants[]` identity-set 比对
- 默认拦截 partial variants
- `sellerid` 固定取 `jwtPayload.seller_id`（UUID）

下一阶段要解决的问题：

> 即使没有删变体风险，只要 payload 的 `product` / `variant` 上下文不完整，BFF PATCH 仍可能出现 `HTTP 200` 但静默不写入。

因此目标从“防删变体”升级为：

> **默认只允许 safe full-context PATCH。**

---

## 背景事实

### 已知平台行为

1. `PATCH /api/products/{id}` 对 payload 形状高度敏感。
2. 不完整的 `product` context 会显著提高 silent no-op 风险。
3. 单 SKU minimal PATCH 只能作为 case-specific 实验路径，不是通用模板。

### 当前工具现状

`media patch-product` 已经能处理：
- partial variants 风险
- live read failure 风险

但还不能自动处理：
- `product` 级字段缺失
- `variant` 级 `attributes/medias` 缺失
- “变体集合完整，但业务上下文不完整”的 silent no-op 风险

---

## 方案

## 1. 引入第二个危险开关

新增 CLI 参数：

- `--allow-incomplete-product`

语义：
- 默认关闭
- 关闭时，命令只允许 **safe full-context**
- 开启时，允许进入实验态 incomplete payload

说明：
- `--allow-partial-variants` 解决的是“删变体”风险
- `--allow-incomplete-product` 解决的是“上下文不完整”风险
- 两者是不同维度，不能混为一个总开关

---

## 2. 定义 safe full-context 的最小必填集合

### product 必填字段

默认要求 payload 中 `product` 对象至少包含：

- `id`
- `name`
- `sellerSku`
- `familyId`
- `category`
- `attributes`

校验规则：
- 字段缺失算不完整
- `None` / `""` 算不完整
- `attributes` 不是非空 list 时算不完整

### variant 必填字段

默认要求 `variants[]` 中每个变体至少具备：

- `id`
- `sku` 或 `skuSeller`
- `attributes`
- `medias`

校验规则：
- `id` 缺失算不完整
- `sku` 与 `skuSeller` 同时缺失算不完整
- `attributes` 不是 list 算不完整
- `medias` 不是 list 算不完整

说明：
- 这里的目标是“安全 full-context”，不是“绝对业务正确性”
- 不在本轮强制校验价格、状态、publish 结构的业务语义

---

## 3. 输出模型

dry-run 和 apply blocked 都输出同一组机器可读字段：

- `mode`
- `risk_level`
- `live_variants`
- `payload_variants`
- `live_variant_keys`
- `payload_variant_keys`
- `missing_variant_keys`
- `missing_product_fields`
- `missing_variant_fields`
- `allow_partial_variants`
- `allow_incomplete_product`

建议枚举：

### mode

- `safe_full_context`
- `experimental_partial_variants`
- `experimental_incomplete_product`
- `experimental_partial_variants_incomplete_product`

### risk_level

- `safe`
- `experimental`
- `blocked`

---

## 4. 决策规则

### 4.1 默认 safe 路径

满足以下条件才允许默认 apply：

1. live product 可读
2. payload 覆盖全部 live variant identity
3. `product` 必填字段齐全
4. 每个 `variant` 必填字段齐全

则：
- `mode = safe_full_context`
- `risk_level = safe`
- 允许执行 PATCH

### 4.2 partial variants

若 `missing_variant_keys` 非空：

- 未传 `--allow-partial-variants`：
  - `risk_level = blocked`
  - 拒绝执行
- 传了 `--allow-partial-variants`：
  - `risk_level = experimental`
  - 允许执行

### 4.3 incomplete product / variants

若 `missing_product_fields` 或 `missing_variant_fields` 非空：

- 未传 `--allow-incomplete-product`：
  - `risk_level = blocked`
  - 拒绝执行
- 传了 `--allow-incomplete-product`：
  - `risk_level = experimental`
  - 允许执行

### 4.4 组合风险

如果同时存在 partial variants 和 incomplete product：

- 两个开关都未开：阻断
- 只开一个：仍阻断
- 两个都开：允许进入实验态

---

## 5. 文案原则

所有风险文案统一避免使用“删除 N 个变体”的估算表达。

统一按事实输出：

- `{len(missing_variant_keys)} live variant(s) not covered by payload`
- `product missing required field(s): ...`
- `variant <key> missing required field(s): ...`

这样能避免：
- `DELETE 0`
- `DELETE -1`
- “数量对上了但集合错了”的误导

---

## 6. Dry-run 展示要求

dry-run 不拦截，但必须明确告诉运营当前 payload 属于哪种模式。

至少输出：

- `mode`
- `risk_level`
- `missing_variant_keys`
- `missing_product_fields`
- `missing_variant_fields`
- `blocking_reasons`

如果是 safe：
- 明确显示 `mode = safe_full_context`

如果是实验态：
- 明确显示需要哪个危险开关

---

## 7. Apply 行为要求

apply 时按 fail-closed 处理：

1. live read 失败 → 直接阻断
2. partial variants 且未显式放行 → 阻断
3. incomplete product / variants 且未显式放行 → 阻断

只有全部 blocker 消除后，才真正调用：

- `PimBffClient.patch_product(...)`

---

## 实施计划

## Phase 1：实现校验器

开发任务：

1. 在 `media.py` 中新增 payload 审查 helper：
   - 变体 identity 提取
   - `product` 必填字段检查
   - `variant` 必填字段检查
   - `mode/risk_level` 归类

2. 新增 CLI 参数：
   - `--allow-incomplete-product`

3. dry-run 输出改成结构化摘要，而不是只打印原 payload。

---

## Phase 2：接入 apply 阻断

开发任务：

1. 在 live read 后、真正 PATCH 前接入完整性阻断。
2. 输出明确的 `blocking_reasons`。
3. 组合风险场景要求“双开关齐全”才放行。

---

## Phase 3：测试

至少新增这些测试：

1. parser 能识别 `--allow-incomplete-product`
2. dry-run 缺 `product.attributes` 时：
   - `mode = experimental_incomplete_product`
   - `risk_level = blocked`
3. apply 缺 `product.attributes` 时默认拒绝
4. `--allow-incomplete-product` 后允许放行
5. variant 缺 `medias` / `attributes` 时默认拒绝
6. partial + incomplete 同时存在，必须双开关才放行
7. JSON 输出可直接 `json.loads()`

---

## Phase 4：文档

需要同步更新：

- `tool-src/README.md`
- `2026-07-11-Paris-BFF-PATCH-标准流程.md`

更新口径：

1. 当前工具已具备：
   - partial variants guard
   - live-read fail-closed

2. 下一层 safe 模式定义：
   - full-context 完整性校验

3. `minimal` 和 incomplete payload 都属于实验态

---

## 开发者指令

可直接下发：

> 为 `paris-ops media patch-product` 增加 full-context 完整性校验。  
> 新增 `--allow-incomplete-product`。  
> 默认要求 `product.id/name/sellerSku/familyId/category/attributes` 齐全，且每个 variant 至少包含 `id`、`sku|skuSeller`、`attributes`、`medias`。  
> dry-run 输出 `mode/risk_level/live_variant_keys/payload_variant_keys/missing_variant_keys/missing_product_fields/missing_variant_fields`。  
> apply 时默认 fail-closed；partial variants 需 `--allow-partial-variants`，incomplete product 需 `--allow-incomplete-product`，两类风险同时存在时需双开关。  
> 新增严格测试并保持全量通过。  

---

## 验收标准

只有同时满足以下条件，才算完成：

1. `same-count wrong-set` 仍然拦截
2. live read failure 仍然 fail-closed
3. product 缺 `attributes` / `category` / `familyId` 时默认拒绝
4. variant 缺 `attributes` / `medias` 时默认拒绝
5. JSON 输出完整包含风险字段
6. README 与设计文档同步
7. 全量测试继续全绿
