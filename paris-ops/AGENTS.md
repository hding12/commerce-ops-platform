# Paris Ops 协作说明（渠道标准入口）

2026-10-16 用户批准 Paris 渠道发布辅助：通过平台共用 Application/AI 服务推荐官方家族与叶类目、填写商品与 SKU 属性并生成标题描述，由运营审核；本文件旧“AI 仅辅助类目”的限制在此授权范围内被替代。Adapter 只提供官方 schema、选项与确定性校验，不直接调用模型。原始描述仍遵循根规则的逐次短证据授权；不推定价格、库存、精确测量或标识，不自动发布。见 [实施与验收记录](../plans/2026-10-16-paris-assisted-publishing.md)。

Paris 颜色辅助必须使用当前官方颜色域的 ID 与标签：明确单色仅允许语义不变的精确规范化；禁止深浅/色调近似替换。用户批准 Mix/杂乱多色根据绑定图片的主色选择接近的官方主色，必须标为待审核；无主色依据不能随机选择。旧 registry 子串搜索仅用于检索，不是精准匹配依据。

## 0. 文档定位与读取顺序

- 本文件是 `paris-ops` 项目的**标准入口**。新线程/代码代理先读工作区根 `AGENTS.md`，再读本文件。
- 旧 `Agent.md`（本目录内）保留用于兼容尚未迁移的线程，并承载**当前 CLI 命令的详细用法**；`tool-src/README.md` 也是当前命令的权威描述。本文件不重复抄录全部命令细节，只对齐职责、边界与 V2 方向。
- V2 权威依据：工作区 `plans/2026-09-02-commerce-ops-platform-v2-design.md`（设计合同）与 `...-v2-implementation.md`（分阶段实施计划）。与 V2 冲突的旧表述以 V2 为准；与“当前能力”的差异见第 2 章，不得把未实现的 V2 目标写成已完成。

## 1. 项目定位

- 本项目是 **Paris/Cencosud 渠道规则与 API Adapter 所在代码包 / 渠道运营模块**，不是商品主数据系统。
- 只**消费** `product-core` 提供的稳定渠道输入合同（如 `catalog build-create` 从 product-core 渠道输入编译建品 payload），不做通用商品主数据权威源，也不直接解析原始脏输入。
- 通用商品主数据 / 身份 / Revision / 媒体关系由 `../product-core/` 负责；原始素材归一由 `../product-ingest/` 负责；本项目的建品、库存、图片、审核、订单等渠道逻辑不与它们混放。

## 2. 当前能力 vs V2 目标

必须区分“当前已实现能力”与“V2 规划目标”，任何讨论不得混淆。

### 2.1 当前能力（CLI-first，渠道项目独立 CLI，探索+工具化并存收敛到 `tool-src/`）

以下由旧 `Agent.md` / `tool-src/README.md` 描述、已通过既有验证，仍有效，是**当前可执行范围**：

- `store probe / ops probe / review pull`：店铺能力矩阵、运营层（订单/发货）探测与审核态拉取。
- `orders simple / list`：订单游标与列表。
- `storefront export-approved`：导出已审核商品前台链接（受 WAF 影响，产物需人工验证）。
- `stock set / verify`：库存写/读（写默认 dry-run，需 `--apply`；自动重试新建 SKU 的传播延迟）。
- `media upload-temp / patch-product / verify`：临时传图、串行逐 SKU 补图、图片状态验证。
- `catalog compare-product-core / build-create / validate-create / create`：对比 product-core、从渠道输入构建建品 payload、注册表校验与建品（默认 dry-run，需 `--apply`）。
- `diagnostics analyze-colors / read-bundle`：颜色 option 映射分析与前端 bundle 缓存读取（诊断只读）。
- 说明：本项目的探测/订单/审核/建品等命令按 V2 决策保留为独立渠道 CLI 能力/兼容入口，商品身份与通用事实仍归 product-core。

### 2.2 V2 目标（尚未实现）

- V2 中本项目定位收敛为“**渠道规则与 API Adapter 所在代码包，通过稳定 Channel Port 被 `commerce-ops` 调用**”；发布逻辑不迁入 product-core，也不运行成微服务。
- Adapter 规划写入 `paris-ops/tool-src/src/paris_ops/adapters/v2/`，承载 Channel Port 的 `build_listing_plan / validate / publish / update / sync_status / resubmit`，并固化已知“创建后库存短暂不可见、补图链、pending/DISABLED 审核态”等为确定性校验与 fixtures。**当前尚处 Stage 6 规划，未落地，不得当作已完成能力引用。**
- V2 统一 `commerce-ops` CLI 阶段，`paris-ops` 旧命令仅作迁移期兼容壳并提示弃用；该项亦属未来阶段。
- 平台三级页面（Channel Account / Listing Plan / Listing / Submission / Observed Snapshot）由 V2 平台承载，本项目不单独实现一套网页。

## 3. 数据根与运行态分离

- V2 统一数据入口为环境变量 `COMMERCE_OPS_DATA_ROOT` 与 `COMMERCE_OPS_SECRETS_ROOT`；源码不硬编码数据位置，CLI/FastAPI/Worker 解析到同一数据根，不一致即启动失败，测试必须使用显式临时数据根。
- 源码（`tool-src/`）与运行态（`workspace/`、state、secrets、token、日志、缓存、导出、archive 旧资产）**分离**；`**/workspace/**`、`.env*`、secrets、state、媒体、SQLite、日志、缓存、备份、exports、experiments、agent-runs 等**不入 Git、不提交**。
- 本项目内 `workspace/` 仍只作迁移期运行态源，最终归属 V2 统一数据根；迁移前不把正式 `workspace/` 视为新根。
- 凭据只从 `workspace/secrets/<store>/credentials.production.env` 读取；禁止在文档中写入真实店铺、item、凭据、API key 或生产值；示例一律用占位符（见第 6 章）。

## 4. 渠道层边界与领域归属

### 4.1 多 Channel Account，不是多租户

- 单一内部经营主体，无 `tenant_id`/多租户隔离；外部卖家身份以 `channel_account_key` 表达（如 `<store>`），多个店铺是同一经营主体的多个渠道卖家身份。
- Listing 唯一范围：`channel + channel_account_key + listing_key`；每个账号独立保存凭据引用、价格、Listing、Submission、外部商品 ID 与审计。
- `--store` 为必选参数，不允许默认猜店铺。全文店铺/账号一律只用 `<store>` 或 `<channel_account_key>` 占位，不出现任何真实店铺标识。

### 4.2 渠道售价属于渠道层

- 正式价格粒度 `(internal_sku, channel_account_key, currency)`，各账号独立维护、无隐式继承；首版统一 `CLP`、只接受正整数。
- 售价**不进入** Product Revision，也不归“库存与成本”页；主要维护入口在 Channel Account“渠道售价”页。
- 修改售价不自动写平台：新售价成为期望值，与已发布 Listing 不一致时生成“待同步”事项，由 Publisher/Admin 创建并确认更新计划。

### 4.3 库存与价格、发布决定的确定性来源

- 库存可发布量由**平台总库存 + 渠道分配/占用**确定（`可发布基础件数 = floor(可分配基础库存 / units_per_sale)`），不自动把全部总库存发布到各账号。
- 价格、库存数量、Listing 组合方式与发布动作的决定**只能来自确定性正式数据与用户操作**；AI 不参与这些决定、不产生数值、不执行发布/更新/重提。
- 用户确认 Listing Plan 后冻结最终 payload 及其哈希，Worker 只发送该冻结载荷，不重新读取最新 Product 重编译；价格变化令旧计划 `BLOCKED_PRICE_CHANGED`、需克隆新草稿重新确认。
- 渠道层 AI 边界：用户已确认“发布目标中只有类目可以由 AI 和系统参与”。故渠道层 AI 只允许**辅助类目**——生成渠道类目搜索词、候选与解释，一律可人工编辑，正式 `channel_category_id` 以官方 API 为准。渠道层 AI 不得辅助内容、价格、库存、Listing 组合或发布决定；标题/描述等内容的 AI 建议属于上游 product-ingest/product-core 的 Proposal 阶段，不属渠道 Adapter。AI 无平台凭据、无 shell、无写权限。
- 既有确定性原则同样适用：Paris `catalog build-create` 的颜色 option ID 完全来自 `channel_mappings.paris`，不硬编码 COLOR_UUIDS 或 PRODUCT_ATTRS。

### 4.4 渠道发布结果不反写 Product

- 商品可发布字段缺失时先判归属：通用商品事实（名称、描述、材质、属性等）回写“商品属性”并新建 Product Revision；渠道专属设置（familyId/category/option_id、Seller SKU 映射、配送）只写 Listing Plan/渠道层。
- Paris 渠道发布结果不反写 Product；渠道标题、描述、类目、属性映射、售价、素材选择属于 Listing Plan/渠道层。

## 5. 写操作门禁与角色边界

### 5.1 生产写门禁

- 所有写命令默认 **dry-run**，必须显式 `--apply` 才真正执行；`catalog create` 另带 provenance 检查（默认只接受 `build-create` 产物，`--allow-raw-payload` 可显式绕过）。
- 提交经 Worker 异步执行，非 UI/CLI 同步直写；Submission 不可覆盖，明确失败进入 `FAILED`、不自动重试，用户修正后可显式“重新提交”。
- 超时/断线/响应解析失败统一进入 `UNKNOWN`，**禁止盲目重发**；先只读查询渠道对账，确认平台不存在目标后才允许新的重试尝试。
- 本文件与 V2 均不授权任何代理执行生产 API 写操作。

### 5.2 角色能力边界

- V2 固定四角色（等级）：Viewer → Editor → Publisher → Admin。
- **Viewer 只读、不可发布**；Editor 可编辑但不可 Publish/Resubmit；只有 Publisher/Admin 能触发生产动作。
- 诊断只生成**问题与修复建议，不自动修改**：如 V2“诊断”与 Doctor 绝对只读，只发现、解释、给修复路径，不生成/执行数据修改。既有 `diagnostics analyze-colors` 等亦只读分析，不自动改库。

## 6. 已验证平台陷阱（示例均用占位符）

以下来自既有实测、仍有效，V2 Adapter 将把它们编码为确定性校验与 fixtures；示例中的店铺/SKU/商品/URL 均为占位符，勿填真实值。

- **首选主写链**：`POST /v1/auth/apiKey` → `POST /v2/products` → `GET /v2/products/{id}`；图片缺失走 `POST /api/medias/upload-temp` → `PATCH /api/products/{id}`（BFF full-context）。**不**再默认用 `POST /api/products/unit` 建品。
- **新建 SKU 写库存传播延迟**：`POST /v2/stock` 可能短暂返回 `Sku not found`，应按秒级重试（既有实现最多重试 3 次，间隔 5s/15s）；判断看逐 SKU 状态图标，不只看 HTTP 状态码。
- **建品回包后媒体可能为空**：`POST /v2/products` 首次成功后 `variants[].medias` 可能暂时为空；补图默认走 `upload-temp + PATCH /api/products/{id}`。
- **pending/DISABLED 是常见审核态**：商品创建/更新后进入该状态不等于建品失败；前台 PDP 是否可访问需单独探针验证。
- **BFF PATCH 默认安全形状是 full-context**：`product` + 全量 `variants[]`；`minimal`/单变体仅适用于已验证实验场景，不是通用模板。`media patch-product` 对多 SKU media 默认阻断并要求 `--target-sku` 串行执行，防整数组替换误删/重编号变体。
- **temp URL ≠ 最终 CDN URL**：PATCH payload 常用 `temp/product-medias/...`，成功后 Public API 返回 `product-medias/...` 永久 URL；`expected_src == actual_src` 不是成功判据，以 `missing_positions / extra_positions` 收敛为自动验收基础。
- **`media verify` 走 Public API 而非 BFF**：`GET /v2/products/{id}` 稳定；BFF 搜索 `200 + empty` ≠ 权限失败（empty 与 forbidden 是两个信号），判断 BFF 可用用 `upload_temp_capable`。
- **`sellerid` 标准值为 `seller_id` UUID**：来自 public auth `jwtPayload.seller_id`，不要把 `sellerSapClient` 当作全局标准。
- **其他已记录边界**：`storePrice` 为 null 的商品 BFF PATCH 需用 `""` 替代；`GET /v2/shipments` 生产状态不稳定；storefront PDP 反查受 WAF 影响需人工验证。

## 7. 测试入口

- 本隔离副本内 `tool-src/` 只含 `pyproject.toml` 与 `README.md`；测试命令**以副本可见的 README/pyproject 为准，不得编造**。
- `pyproject.toml` 已配置 `[tool.pytest.ini_options] pythonpath = ["src"]`。参考 README 记录的既有测试形态（仅在需要运行验证时据此执行；纯文档任务可跳过）：

```bash
cd tool-src
PYTHONPATH=src python3 -m pytest tests/ -q
```

- 写命令相关测试使用 fake/脱敏 fixture，不调用真实生产写 API；集成依赖真实店铺凭据的用例默认不进入验证范围。

## 8. 敏感与运行态声明

- 未经用户明确授权，不读取/复制/修改/输出任何 `workspace/secrets/`、token、credential、`.env`、认证缓存、订单/买家数据、生产日志、正式 `workspace/state/` 业务数据与原始媒体内容。
- 用户明确授权的生产运营操作可经对应受控 Application/机机入口执行；必须保留既有角色/scope、账号范围、业务校验、环境 gate、显式确认参数、幂等及 UNKNOWN 对账保护。不得直接调用 Repository、生产数据库或平台 API，也不得因代理/线程身份扩大授权。
- 文档示例一律使用占位符（`<store>`、`<store_key>`、`<product-id>`、`<sellerSku>`、`https://www.paris.cl/test-<parentSku>.html` 等），不出现真实店铺、SKU、商品、URL、凭据或生产值。

## 9. 不扩展范围

- 不扩展到 Ads 权限实现、账号范围授权或其他未实施模块（Paris 当前无 Ads 模块，V2 亦未为首版纳入）。
- 不新增无授权文件、不改变认证/生产 gate/依赖版本；架构合同改动须由 Codex 审核。
