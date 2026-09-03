# Mercado Ops 优化实施计划

## 目标
围绕当前已经识别出的高 ROI 问题，完成一轮“闭环收敛型优化”，优先修复状态容器、观测窗口、证据编码和跨项目反馈契约四个关键点。

本计划不扩展新业务能力，不新增大功能面，重点是让现有控制回路稳定可复现。

---

## 实施范围

### 本轮纳入
1. `publish prepare` 改为合并式更新 draft
2. `insights` 聚合器改为显式参考日期或最新快照驱动
3. `listing-tests` 证据目录统一为 `<topic>/<stage>/`
4. `sync-back` 改为显式可配置契约，停止依赖隐式相对路径

### 本轮不纳入
- 新增 activate/deactivate 等更多 publish 子命令
- 改造为数据库、消息队列或服务化编排
- 修复所有真实网络环境下的集成测试
- 全面重构 `product-core`

---

## 实施原则
- 先修状态契约，再修命令体验。
- 先修单一来源和可重演性，再扩更多自动化。
- 对现有运行态尽量向后兼容，不一次性破坏历史证据。
- 每个改动都必须同步更新正式文档或 Agent 规则。

---

## 任务 1：`publish prepare` 改为合并式更新

## 问题
`publish prepare` 当前会直接重建 draft，覆盖内环已经产出的：
- `attribute_cache`
- `size_chart`
- `picture_uploads`
- 后续可能还包括更多已确认字段

## 改动目标
让 `publish prepare` 只刷新“来自 channel-input 的字段”，保留“已收敛的中间状态字段”。

## 涉及文件
- `mercado-ops/tool-src/src/mercado_ops/core/publish_prepare.py`
- `mercado-ops/tool-src/src/mercado_ops/runtime/publish_draft_store.py`
- `mercado-ops/tool-src/tests/test_publish_prepare.py`
- `mercado-ops/design/02-接入方案/2026-05-11-publish管线设计.md`

## 实施方式
1. 在 `publish_prepare.py` 中，读取已存在 draft。
2. 定义“覆盖字段”和“保留字段”。
3. 只用新的 channel-input 更新以下字段：
   - `channel_input_path`
   - `prepared_at`
   - `site_id`
   - `product_type`
   - `category_path_hint`
   - `localized_texts`
   - `facts`
   - `media_assets`
   - `variant_candidates`
4. 保留以下字段：
   - `category_id`
   - `listing_type_id`
   - `price_strategy`
   - `shipping_strategy`
   - `attribute_cache`
   - `picture_uploads`
   - `size_chart`
   - `meli_payload_draft`
5. 若旧 draft 不存在，则按当前逻辑新建。

## 验收标准
- 重复运行 `publish prepare` 后，`attribute_cache` 不丢失。
- 重复运行 `publish prepare` 后，`size_chart` 不丢失。
- 重复运行 `publish prepare` 后，已上传图片状态不丢失。
- 对不存在的 draft，仍能正常创建新文件。

---

## 任务 2：`insights` 聚合器改为显式参考日期

## 问题
聚合器使用 `datetime.now()` 倒推观测窗口，导致相同 fixture 在不同日期无法重算出相同结果。

## 改动目标
让洞察聚合以“参考日期”为显式输入，或至少以“最新可用快照”为参考，而不是系统当前时间。

## 涉及文件
- `mercado-ops/tool-src/src/mercado_ops/core/insights_aggregator.py`
- `mercado-ops/tool-src/src/mercado_ops/runtime/snapshots.py`
- `mercado-ops/tool-src/src/mercado_ops/cli/main.py`
- `mercado-ops/tool-src/tests/test_insights_aggregator.py`
- `mercado-ops/tool-src/tests/test_insights_report.py`

## 实施方式
推荐方案：
1. 在聚合器里增加 `as_of_date: str | None` 参数。
2. 若传入 `as_of_date`，则从该日期前一天开始回看。
3. 若未传入，则读取当前店铺已有快照列表，取最新日期作为参考。
4. 只有当无任何快照时，才返回空结构。
5. CLI 后续可选暴露 `--as-of YYYY-MM-DD`，但本轮不是强制要求。

## 验收标准
- 本地 fixture 测试在任意日期运行都应稳定通过。
- 无需依赖当前系统日期即可重演历史周报。
- 当店铺已有快照但不是今天生成时，周报/月报仍能正常产出。

---

## 任务 3：统一 `listing-tests` 证据目录结构

## 问题
当前同时存在两种结构：

```text
listing-tests/<topic>/create-response.json
listing-tests/<topic>/<stage>/...
```

这会让 amend、自动检索、运行态说明和实测记录难以统一。

## 改动目标
统一为正式规范：

```text
listing-tests/<topic>/<stage>/...
```

其中 `create-response.json` 应位于：

```text
listing-tests/<topic>/create/create-response.json
```

## 涉及文件
- `mercado-ops/tool-src/src/mercado_ops/core/publish_create.py`
- `mercado-ops/design/03-系统框架/运行空间约定.md`
- `mercado-ops/workspace/state/jingjing-mlc/README.md`
- 相关实测文档中涉及新写入路径的部分

## 实施方式
1. 抽取统一 evidence 路径函数，例如：
   - `listing_topic_dir(store_key, topic)`
   - `listing_stage_dir(store_key, topic, stage)`
2. `publish create` 写入 create 响应时改到：
   - `listing-tests/<product_key>/create/create-response.json`
3. `publish create --amend` 读取历史 item_id 时，先读新路径：
   - `.../create/create-response.json`
4. 若新路径不存在，再兼容回退旧路径：
   - `.../create-response.json`
5. 暂不要求一次性迁移全部历史文件，但对新写入统一采用新结构。

## 验收标准
- 新运行的 create 证据全部写入 `create/` 子目录。
- amend 能同时兼容旧证据与新证据。
- 文档中的正式规范与新写入路径一致。

---

## 任务 4：把 `sync-back` 改成显式契约

## 问题
当前 `mercado-ops` 直接用相对路径寻找并回写：

```text
../product-core/workspace/state/products/<product_key>/product.json
```

这存在两个问题：
- 打破了“只消费 channel-input”的正式边界。
- 强依赖目录相对位置，不具备明确契约。

## 改动目标
保留“反馈校正”能力，但把它改成明确、可配置、可关闭的契约。

## 涉及文件
- `mercado-ops/tool-src/src/mercado_ops/core/publish_create.py`
- `mercado-ops/tool-src/src/mercado_ops/cli/main.py`
- `mercado-ops/design/02-接入方案/通用商品管理对接与渠道输入消费.md`
- `mercado-ops/Agent.md`
- `mercado-ops/tool-src/README.md`

## 实施方式
推荐方案：
1. 在 `publish-draft` 中增加可选字段，例如：
   - `sync_back_path`
   - 或 `product_store_path`
2. `publish prepare` 若输入文件中已有该字段，则透传到 draft。
3. `sync-back` 只在 draft 提供显式路径时执行。
4. 若无显式路径，则仅记录日志，不再按隐式相对路径扫描。
5. 文档同步改为：
   - `mercado-ops` 默认只消费 channel-input
   - 若需要反馈回写，必须通过显式字段授权

## 验收标准
- 不再依赖 `ws_dir.parent / "product-core" / ...` 这种隐式路径。
- 不提供回写目标时，publish 仍能成功，只是不回写。
- 提供回写目标时，仍能完成当前的 title / color / item_id 回写。

---

## 任务 5：收敛 `publish create` 契约

## 问题
当前存在文档、CLI、测试、实现不一致：
- Agent 说 `warranty` 已废弃
- CLI 仍暴露 `--warranty`
- 单测仍要求 payload 含 `warranty`
- `size_chart` 文档写的是 `{grid_id,row_id}`，实现已经要求 `rows`

## 改动目标
统一“单一来源”，使测试、代码、文档描述同一事实。

## 涉及文件
- `mercado-ops/tool-src/src/mercado_ops/cli/main.py`
- `mercado-ops/tool-src/src/mercado_ops/core/publish_create.py`
- `mercado-ops/tool-src/tests/test_publish_create.py`
- `mercado-ops/Agent.md`
- `mercado-ops/tool-src/README.md`
- `mercado-ops/design/02-接入方案/2026-05-11-publish管线设计.md`

## 实施方式
建议统一到“以当前真实实现和平台限制为准”：
1. 删除或废弃 `--warranty` 参数。
2. 文档与测试改成：
   - warranty 不再进入 payload
   - 保修信息只保留在 description 层
3. `size_chart` 统一定义为：
   - `grid_id`
   - `rows: {size_name: {row_id: ...}}`
4. `listing_pictures` 的断言与当前“代表图 fallback”逻辑对齐，不再强制 10 张。

## 验收标准
- `test_publish_create.py` 与实际 payload 行为一致。
- CLI help、README、Agent 中对 `warranty` 的描述一致。
- `size_chart` 契约在代码、测试、文档里一致。

---

## 推荐实施顺序

### 第一批（已完成 — 2026-05-24）
1. 任务 1：draft 合并式更新
2. 任务 2：insights 参考日期
3. 任务 3：listing-tests 路径统一

### 第二批
4. 任务 4：sync-back 显式契约（待后续）
5. 任务 5：publish 契约收敛（已完成 — 2026-05-24）

原因：
- 第一批直接修闭环稳定性。
- 第二批修边界与单一来源。

---

## 测试与验收建议

### 单元测试
- `test_publish_prepare.py`
  - 增加“重复 prepare 保留 attribute_cache/size_chart/picture_uploads”测试
- `test_insights_aggregator.py`
  - 明确传入参考日期或验证“按最新快照”行为
- `test_publish_create.py`
  - 更新为新契约
  - 增加新旧 evidence 路径兼容测试

### 运行态验收
- 使用 `jingjing-mlc` 的一个现有 `publish-draft` 做重复 `prepare`
  - 验证 draft 状态未丢
- 做一次 `publish create --dry-run`
  - 验证 create 证据路径
- 对已有历史样本重跑 weekly insights
  - 验证报告稳定输出

### 文档验收
- `Agent.md`
- `tool-src/README.md`
- `运行空间约定.md`
- `通用商品管理对接与渠道输入消费.md`

这几处必须在同一轮更新完成。

---

## 本轮完成定义
当且仅当满足以下条件，视为本轮优化完成：

1. `publish prepare` 不再清空 draft 中的已收敛字段。
2. `insights` 周报/月报不再依赖当前系统日期。
3. 新证据统一写入 `listing-tests/<topic>/<stage>/`。
4. `sync-back` 不再依赖隐式跨项目相对路径。
5. `publish` 的 CLI、文档、测试、实现对关键契约描述一致。

---

## 最终说明
本计划的目标不是增加更多功能，而是把已经形成的控制回路真正收敛。

只有先把：
- 状态容器稳定下来，
- 观测窗口稳定下来，
- 证据编码稳定下来，
- 跨项目反馈契约稳定下来，

后续再继续扩命令面、扩自动化，投入产出比才会持续为正。

