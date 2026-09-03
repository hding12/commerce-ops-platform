# Paris BFF PATCH 修复任务指令

日期：2026-07-11

## 目标

把 `paris-ops media patch-product` 从“可发请求”提升为“默认安全”，重点解决已有 listing PATCH 时的误用风险。

## 背景事实

当前已确认：

1. `media.py` 曾存在运行时硬错误：
   - `_now()` 缺少 `datetime` import
   - `media verify` 把 `_ensure_public_client()` 的返回值当单对象使用
2. BFF PATCH 在生产上对 payload 形状非常敏感：
   - product context 不完整时，可能 `HTTP 200` 但静默不写入
   - `variants[]` 可能按整数组替换，遗漏旧变体会造成删除 / 重编号
3. `sellerid` 的标准来源仍是 public auth 返回的 `jwtPayload.seller_id`（UUID），不是 `sellerSapClient`

## 本次开发范围

### 1. 给 `media patch-product` 加默认安全护栏

要求：
- 默认模式下，禁止发送“明显危险”的 partial-variants payload
- 发送前先读取当前线上商品
- 若 payload 中 `variants` 数量少于线上数量，默认直接拒绝
- 只有显式危险开关（例如 `--allow-partial-variants`）才允许放行

要求输出：
- 线上变体数
- payload 变体数
- 缺失的 `skuSeller` / `sku`
- 是否触发危险模式

### 2. 区分标准模式和实验模式

建议至少区分两类：
- `safe/full-context`：默认模式，要求 product context 完整、variants 全量
- `experimental/minimal`：显式危险模式，允许单 SKU / minimal payload

要求：
- 默认 CLI 帮助和 README 只推荐 safe 模式
- experimental 模式必须有明显警告

### 3. 明确 header 与凭据来源

要求：
- BFF `sellerid` 固定从 `POST /v1/auth/apiKey` 的 `jwtPayload.seller_id` 注入
- 不允许把 `sellerSapClient` 当默认替代值写进实现或文档

### 4. 回显更有用的 dry-run 摘要

dry-run 至少输出：
- product 级关键字段是否齐全
- variants 是否全量
- 目标修改的 SKU 列表
- 是否存在删变体风险

### 5. 测试补齐

至少覆盖：
- `media patch-product` apply 路径不会因 `_now()` / tuple unpack 报错
- payload 变体数少于线上数时默认拒绝
- 开启危险开关后才允许 partial payload
- `sellerid` 来源仍是 `seller_id` UUID
- dry-run / json 输出可机器解析

## 非目标

本次不做：
- 自动推断最优 minimal payload
- 自动修改业务属性值
- 自动触发多轮 PATCH 试错

## 验收标准

必须同时满足：

1. 代码层
   - 相关单测通过
   - 不引入新的全局默认行为回退

2. CLI 层
   - 默认命令不会误把单变体 payload 当安全操作直接发出去
   - JSON 输出能清楚表达风险原因

3. 文档层
   - README 与设计文档统一到同一口径
   - 移除“`PATCH /v2/products/{id}` 是默认补图路径”这类过时结论

4. 运营层
   - 运营只看文档即可判断：
     - 什么时候必须 full-context
     - 什么时候属于危险实验
     - 为什么不能遗漏旧变体
