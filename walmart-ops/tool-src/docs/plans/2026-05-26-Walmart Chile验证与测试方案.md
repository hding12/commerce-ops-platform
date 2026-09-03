# 2026-05-26 Walmart Chile验证与测试方案

## 目标

为 `walmart-ops/` 一期开发准备一套**可执行**的验证与测试方案，避免后续只做静态阅读审核。

本方案覆盖：

1. 本地单元测试
2. 合同测试
3. 只读 smoke test
4. 写入型受控验收
5. workspace 状态文件检查
6. 失败证据与回读要求

## 原则

### 1. 先静态契约，再动态调用

每一批开发都先通过：

- schema/contract
- request builder
- state store

再进入真实 API 调用。

### 2. 先只读，再写入

执行顺序固定：

1. auth token
2. doctor
3. taxonomy/spec
4. listing draft
5. feed submit
6. inventory / price
7. orders pull / acknowledge

### 3. 每次写入都要留证

写入类动作必须保存：

- request payload
- response
- readback / status snapshot
- 时间戳

### 4. 不以 HTTP 200 作为成功定义

例如：

- feed submit 成功 != item create 成功
- inventory update 成功 != remote state 已收敛
- acknowledge 成功 != order loop 完整

## 测试分层

## A. 单元测试

目录建议：

```text
walmart-ops/tool-src/tests/
  test_auth.py
  test_paths.py
  test_store_state.py
  test_category_search.py
  test_spec_lookup.py
  test_publish_prepare.py
  test_feed_builder.py
  test_feed_monitor.py
  test_inventory_sync.py
  test_price_sync.py
  test_order_pull.py
  test_order_ack.py
  fixtures/
```

### A1. auth

覆盖：

- token response parse
- expires_at 计算
- header policy
- token cache read/write
- credential file 缺失报错

### A2. runtime

覆盖：

- workspace 路径解析
- store_key 分区
- state file 原子写入
- listing draft / feed state / cursor state 读写

### A3. taxonomy/spec

覆盖：

- category search response parse
- spec response parse
- spec cache hit/miss
- productType / feedType 选择辅助函数

### A4. publish draft / feed

覆盖：

- channel-input -> listing draft
- listing draft -> feed payload
- required field 缺失报错
- projection 文本 preflight

### A5. inventory / price / orders

覆盖：

- request builder
- response parse
- readback comparison helpers

## B. 合同测试

### B1. `product-core` 导出契约

使用真实导出样例，至少验证：

- `channel == "walmart-cl"`
- `product_key`
- `product_type`
- `localized_texts`
- `facts`
- `media_assets`
- `variant_candidates`
- `channel_hints`

### B2. listing draft 契约

至少验证：

- source channel-input path
- projected title
- projected description
- productType
- feed type
- validation warnings

### B3. feed payload 契约

至少验证：

- payload 为合法 Walmart item feed 结构
- item 标识存在
- 文本字段通过 preflight
- media 引用格式正确

## C. 只读 smoke test

这一层必须在任何写入之前跑通。

建议单独标记：

- `@pytest.mark.smoke`
- `@pytest.mark.readonly`

### C1. auth token smoke

命令：

```bash
walmart-ops auth token --store-key <store_key>
```

验收：

- token 能获取
- `workspace/state/<store_key>/walmart-token.json` 存在
- `expires_at` 合法

### C2. doctor smoke

命令：

```bash
walmart-ops doctor --store-key <store_key>
```

验收：

- 输出 JSON
- 能报告：
  - secrets exists
  - token exists
  - token expired
  - api health

### C3. taxonomy/spec smoke

命令：

```bash
walmart-ops category search --store-key <store_key> --query "<keyword>"
walmart-ops spec get --store-key <store_key> --product-type <product_type>
```

验收：

- 查询成功
- spec cache 写入 workspace

## D. 写入型受控验收

这一层只在只读 smoke 全通过后执行。

建议分 3 组：

### D1. item feed

命令：

```bash
walmart-ops publish prepare --store-key <store_key> --input <channel-input.json>
walmart-ops publish submit-feed --store-key <store_key> --product-key <product_key>
walmart-ops publish monitor-feed --store-key <store_key> --product-key <product_key>
```

必须留证：

- listing draft
- feed payload
- submit response
- feed status snapshots
- remote item state

验收：

- 有 feed id
- feed status 可回读
- remote item state 可持久化

### D2. inventory / price

命令：

```bash
walmart-ops inventory update --store-key <store_key> --sku <sku> --quantity <n>
walmart-ops price update --store-key <store_key> --sku <sku> --price <amount>
```

必须留证：

- request payload
- response
- readback / verification

验收：

- request 发送成功
- readback 与目标一致或可解释

### D3. order acknowledge

命令：

```bash
walmart-ops orders pull --store-key <store_key>
walmart-ops orders acknowledge --store-key <store_key> --purchase-order-id <id>
```

必须留证：

- pull response
- acknowledge request
- acknowledge response
- updated cursor state

## E. workspace 验证

每个控制环必须检查对应状态对象是否落盘。

### E1. auth / bootstrap / doctor

至少检查：

- `workspace/secrets/<store_key>/`
- `workspace/state/<store_key>/walmart-token.json`
- `workspace/state/<store_key>/doctor-report.json`（若实现）

### E2. listing / feed

至少检查：

- `workspace/state/<store_key>/listing-drafts/`
- `workspace/state/<store_key>/feeds/`
- `workspace/state/<store_key>/remote-items/`

### E3. inventory / price

至少检查：

- `workspace/state/<store_key>/inventory-sync/`
- `workspace/state/<store_key>/price-sync/`

### E4. orders

至少检查：

- `workspace/state/<store_key>/orders/`
- `workspace/state/<store_key>/cursors/`

## F. 文本预检专项

Walmart description/title/features 必须做独立验证，不直接信任 LLM 输出。

至少检查：

- 非法 Unicode
- 控制字符
- HTML/markup
- 字段长度
- 空文本

建议测试：

- `test_text_preflight_allows_spanish_plain_text`
- `test_text_preflight_blocks_illegal_unicode`
- `test_text_preflight_blocks_html_markup`
- `test_text_preflight_preserves_line_breaks`

## G. 建议测试标记

建议统一 pytest markers：

- `unit`
- `contract`
- `smoke`
- `readonly`
- `write_api`
- `manual`

建议运行方式：

```bash
pytest -m "unit or contract"
pytest -m "smoke and readonly"
pytest -m "write_api"
```

## H. Batch-by-Batch 验收口径

### Batch 1 通过标准

- auth / bootstrap / doctor 单元测试通过
- token smoke 通过
- doctor JSON 输出通过

### Batch 2 通过标准

- `product-core` 导出 `walmart-cl` channel-input
- channel-input 合同测试通过

### Batch 3 通过标准

- taxonomy/spec 只读 smoke 通过
- spec cache 测试通过

### Batch 4 通过标准

- listing draft 合同测试通过
- feed payload builder 测试通过

### Batch 5 通过标准

- feed submit / monitor 写入验收通过
- feed / item 状态文件落盘

### Batch 6 通过标准

- inventory update 写入验收通过
- price update 写入验收通过

### Batch 7 通过标准

- order pull 通过
- acknowledge 通过
- cursor state 更新

## I. 建议样板商品

先固定 2 个样板商品：

1. 单变体、字段简单
2. 有完整 `detail_content` 和图片

先不要拿：

- 多规格复杂变体
- 极重 spec 类目
- 需要复杂尺寸表的商品

## J. 失败分类

所有失败统一归类，不要只报“命令失败”：

- `auth_failure`
- `api_connectivity_failure`
- `taxonomy_resolution_failure`
- `spec_resolution_failure`
- `draft_contract_failure`
- `feed_submit_failure`
- `feed_status_failure`
- `inventory_sync_failure`
- `price_sync_failure`
- `order_ack_failure`
- `text_preflight_failure`

## K. 结论

`walmart-ops` 的验证不能只靠代码阅读或单元测试。

一期必须同时具备：

1. 本地单元测试
2. channel-input / draft / payload 合同测试
3. 只读 smoke test
4. 写入型受控验收
5. workspace 状态文件检查

只有这 5 层一起成立，才算真正跑通第二个渠道。
