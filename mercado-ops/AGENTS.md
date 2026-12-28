# Mercado Ops 协作说明（渠道标准入口）

平台批量巡检走 [ML 请求调度与计量](../plans/2026-12-28-api-usage.md)。Adapter 仅解析同店最多 20 个在售刊登的批量读取结果，调度与补查归平台。

## 0. 文档定位与读取顺序

- 本文件是 `mercado-ops` 项目的**标准入口**。新线程/代码代理先读工作区根 `AGENTS.md`，再读本文件。
- 旧 `Agent.md`（本目录内）保留用于兼容尚未迁移的线程，并承载**当前 CLI 命令的详细用法**；`tool-src/README.md` 也是当前命令的权威描述。本文件不重复抄录全部命令细节，只对齐职责、边界与 V2 方向。
- V2 权威依据：工作区 `plans/2026-09-02-commerce-ops-platform-v2-design.md`（设计合同）与 `...-v2-implementation.md`（分阶段实施计划）。与 V2 冲突的旧表述以 V2 为准；与“当前能力”的差异见第 2 章，不得把未实现的 V2 目标写成已完成。

## 1. 项目定位

- 本项目是 **Mercado Libre 渠道规则与 API Adapter 所在代码包 / 渠道运营模块**，不是商品主数据系统。
- 只**消费** `product-core` 提供的稳定渠道输入合同（如 `publish prepare --input` 指向 product-core 导出文件），不做通用商品主数据权威源，也不直接解析原始脏输入（原始目录扫描、图片归一由 `product-ingest` 负责）。
- 通用商品主数据 / 身份 / Revision / 媒体关系由 `../product-core/` 负责；原始素材归一由 `../product-ingest/` 负责；本项目的发布、订单、洞察、Ads 查询等渠道逻辑不与它们混放。

## 2. 当前能力 vs V2 目标

必须区分“当前已实现能力”与“V2 规划目标”，任何讨论不得混淆。

### 2.1 当前能力（CLI-first，渠道项目独立 CLI）

以下已通过既有验证、由旧 `Agent.md` / `tool-src/README.md` 描述，仍有效，是**当前可执行范围**：

- `auth prepare / print-url`：OAuth 授权会话生成与链接打印；回调换发由独立 `mercado-oauth-callback` 承接。
- `publish prepare / category-info / create-size-chart / create / repair-pictures / close / description`：从 product-core 渠道输入生成工作稿、查询品类、建尺码表、创建/更新 listing（含图片上传）、关闭与改描述，支持 `--dry-run`/`--confirm` 与合并式更新。
- `insights`：店铺日报/周报/月报；`orders shipments / claims / claim-timeline / cancel-diagnosis`：待发货与投诉排查。
- `ads snapshot`：Mercado Ads **只读**快照（只 GET，不建不改广告）。
- 说明：Mercado 订单、投诉、取消诊断、Insights、Ads 等按 V2 决策**不整体迁入** Product Browser，继续保留为本项目 CLI 能力（见 2.2）。

### 2.2 V2 目标（尚未实现）

- V2 中本项目定位收敛为“**渠道规则与 API Adapter 所在代码包，通过稳定 Channel Port 被 `commerce-ops` 调用**”；发布逻辑不迁入 product-core，也不运行成微服务。
- Adapter 规划写入 `mercado-ops/tool-src/src/mercado_ops/adapters/v2/`，承载 Channel Port 的 `build_listing_plan / validate / publish / update / sync_status / resubmit` 与官方类目 Schema 获取/保存，并把历史上架失败整理为确定性校验与 fixtures（属性、尺码表、图片上限、warranty、变体图片、发布后实际值等）。**当前尚处 Stage 6 规划，未落地，不得当作已完成能力引用。**
- V2 统一 `commerce-ops` CLI 阶段，`mercado-ops` 旧命令仅作迁移期兼容壳并提示弃用；该项亦属未来阶段。
- 平台三级页面（Channel Account / Listing Plan / Listing / Submission / Observed Snapshot）由 V2 平台承载，本项目不单独实现一套网页。

## 3. 数据根与运行态分离

- V2 统一数据入口为环境变量 `COMMERCE_OPS_DATA_ROOT` 与 `COMMERCE_OPS_SECRETS_ROOT`；源码不硬编码数据位置，CLI/FastAPI/Worker 解析到同一数据根，不一致即启动失败，测试必须使用显式临时数据根。
- 源码（`tool-src/`）与运行态（`workspace/`、state、secrets、token、日志、缓存、导出）**分离**；`**/workspace/**`、`.env*`、secrets、state、媒体、SQLite、日志、缓存、备份、exports、agent-runs 等**不入 Git、不提交**。
- 本项目内 `workspace/` 仍只作迁移期运行态源，最终归属 V2 统一数据根；迁移前不把正式 `workspace/` 视为新根。
- 禁止在文档中写入真实店铺、item、凭据、token 或生产值；示例一律用占位符（见第 6 章）。

## 4. 渠道层边界与领域归属

### 4.1 多 Channel Account，不是多租户

- 单一内部经营主体，无 `tenant_id`/多租户隔离；外部卖家身份以 `channel_account_key` 表达（如 `<store_key>`），多个账号是同一经营主体的多个渠道卖家身份。
- Listing 唯一范围：`channel + channel_account_key + listing_key`；每个账号独立保存凭据引用、价格、Listing、Submission、外部商品 ID 与审计。

### 4.2 渠道售价属于渠道层

- 正式价格粒度 `(internal_sku, channel_account_key, currency)`，各账号独立维护、无隐式继承；首版统一 `CLP`、只接受正整数。
- 售价**不进入** Product Revision，也不归“库存与成本”页；主要维护入口在 Channel Account“渠道售价”页。
- 修改售价不自动写平台：新售价成为期望值，与已发布 Listing 不一致时生成“待同步”事项，由 Publisher/Admin 创建并确认更新计划。

### 4.3 库存与价格、发布决定的确定性来源

- 库存可发布量由**平台总库存 + 渠道分配/占用**确定，即 `可发布基础件数 = floor(可分配基础库存 / units_per_sale)`，不自动把全部总库存发布到各账号。
- 价格、库存数量、Listing 组合方式与发布动作的决定**只能来自确定性正式数据与用户操作**；AI 不参与这些决定、不产生数值、不执行发布/更新/重提。
- 用户确认 Listing Plan 后冻结最终 payload 及其哈希，Worker 只发送该冻结载荷，不重新读取最新 Product 重编译；价格变化令旧计划 `BLOCKED_PRICE_CHANGED`、需克隆新草稿重新确认。
- 渠道层 AI 边界：用户已确认“发布目标中只有类目可以由 AI 和系统参与”。故渠道层 AI 只允许**辅助类目**——生成渠道类目搜索词、候选与解释，一律可人工编辑，正式 `channel_category_id` 以官方 API 为准。渠道层 AI 不得辅助内容、价格、库存、Listing 组合或发布决定；标题/描述等内容的 AI 建议属于上游 product-ingest/product-core 的 Proposal 阶段，不属渠道 Adapter。AI 无平台凭据、无 shell、无写权限。

### 4.4 渠道发布结果不反写 Product

- 商品可发布字段缺失时先判归属：通用商品事实（材质、尺寸、性别等）回写“商品属性”并新建 Product Revision；渠道专属设置（如 `listing_type_id`、渠道类目 ID、配送模式）只写 Listing Plan。
- Mercado 渠道发布结果不反写 Product；渠道专属文案、类目、属性映射、售价、素材选择属于 Listing Plan/渠道层。

## 5. 写操作门禁与角色边界

### 5.1 生产写门禁

- 所有生产渠道写操作保留 **dry-run/preview、环境 gate、显式 `--apply`/`--confirm`/确认参数**。无显式确认不触发平台写请求。
- 提交经 Worker 异步执行，非 UI/CLI 同步直写；Submission 不可覆盖，明确失败进入 `FAILED`、不自动重试，用户修正后可显式“重新提交”。
- 超时/断线/响应解析失败统一进入 `UNKNOWN`，**禁止盲目重发**；先只读查询渠道对账，确认平台不存在目标后才允许新的重试尝试。
- 本文件与 V2 均不授权任何代理执行生产 API 写操作。

### 5.2 角色能力边界

- V2 固定四角色（等级）：Viewer → Editor → Publisher → Admin。
- **Viewer 只读、不可发布**；Editor 可编辑但不可 Publish/Resubmit；只有 Publisher/Admin 能触发生产动作。
- 诊断只生成**问题与修复建议，不自动修改**：如 V2“诊断”与 Doctor 绝对只读，只发现、解释、给修复路径，不生成/执行数据修改。

## 6. 已验证平台陷阱（示例均用占位符）

以下来自既有实测、仍有效，V2 Adapter 将把它们编码为确定性校验与 fixtures；示例中的店铺/item 均为占位符，勿填真实值。

- **warranty 字段废弃**：Meli 已废弃 `warranty`；对它做 `PUT /items/{id}` 会返回 `item.warranty.not_updatable`。保修信息只能写进 description 文本。CLI `--warranty` 保留参数只为兼容旧脚本，**不进入最终 payload**。
- **图片上限**：`max_pictures_per_item`=12（listing 级）、`max_pictures_per_item_var`=10（变体级）；代码已自动 cap 变体图片到 10。
- **变体图片分配**：带 `variant_key` 的图片只进变体级 `picture_ids`；全部带 key 时 listing 级自动 fallback 每变体组选一张代表图，故 listing 级 `pictures` 数量=唯一变体组数，不等于总图片数。
- **size_chart 规范格式**：`{"grid_id":"<GRID>","rows":{"M":{"row_id":"<GRID>:1"}}}`；旧 `{grid_id,row_id}` 运行时自动转换（默认尺寸 "M"），`row_id` 不再是顶层字段。
- **品类性别映射陷阱**：例如 `MLC<category>`（Calzón Niña 类）要求 `GENDER="Niñas"`，不要设 `target_gender=female`（会映射成 "Mujer"）；正确做法是删除对应 fact，让代码走“niña in model”分支。
- **COLOR 可自定义**：Meli COLOR 可传任意字符串，不限于预定义列表；发布时会有 "not in Meli COLOR values" 的 warning，不影响创建。
- **发布后 sync-back**：`publish create` 成功后会从 Meli 读取实际值（COLOR、title、item_id）写回 product-core store；而 `publish description / close` 仅在传 `--product-key` 时回写。
- **`publish prepare` 合并式更新**：重复运行不清空已收敛中间状态——来自渠道输入的字段被覆盖，`category_id / listing_type_id / price_strategy / shipping_strategy / attribute_cache / picture_uploads / size_chart / meli_payload_draft` 被保留。

## 7. 测试入口

- 本隔离副本内 `tool-src/` 只含 `pyproject.toml` 与 `README.md`；测试命令**以副本可见的 README/pyproject 为准，不得编造**。
- 参考 README 中记录的既有测试形态（仅在需要运行验证时据此执行；纯文档任务可跳过）：

```bash
cd tool-src
PYTHONPATH=src python3 -m pytest tests -q \
  --ignore=tests/test_api_client_integration.py \
  --ignore=tests/test_insights_fetcher_integration.py \
  --ignore=tests/test_orders_metrics_integration.py   # 离线全量（排除真实 API 集成模块）
```

- 集成测试依赖真实 Meli token（需 `workspace/secrets/<store>/...`），默认不入验证范围；token 缺失/过期/刷新失败分别处理为 skip/自动刷新/error。
- Ads/API client 等契约测试见 `tool-src/README.md`（`unittest tests.test_api_client_response ...` 等），此处不重复展开；实际是否存在以 README 为准。

## 8. 敏感与运行态声明

- 未经用户明确授权，不读取/复制/修改/输出任何 `workspace/secrets/`、token、credential、`.env`、认证缓存、订单/买家数据、生产日志、正式 `workspace/state/` 业务数据与原始媒体内容。
- 用户明确授权的生产运营操作可经对应受控 Application/机机入口执行；必须保留既有角色/scope、账号范围、业务校验、环境 gate、显式确认参数、幂等及 UNKNOWN 对账保护。不得直接调用 Repository、生产数据库或平台 API，也不得因代理/线程身份扩大授权。
- 文档示例一律使用占位符（`<store_key>`、`<item_id>`、`MLC0000000000`、`<product_key>` 等），不出现真实店铺、item、凭据或生产值。

## 9. 不扩展范围

- 不扩展到 Ads 权限实现或账号范围授权等未实施模块（Ads 仅当前只读 `snapshot` 能力存在；其产品页化、模块权限为 V2 明确延期项）。
- 不新增无授权文件、不改变认证/生产 gate/依赖版本；架构合同改动须审查影响。

2026-10-09 用户批准销售模块只读范围：Editor 及以上可查询订单/物流、脱敏导出和显式下载 PDF 面单；Viewer 不访问订单。订单最小投影保存于统一 SQLite，不含买家资料、不进入 AI；不联动库存或退款/取消。机器仅 sales.read / sales.export，并须 Admin 另授账号范围，旧凭证不扩权，机器不下载面单。同步每 5 分钟、初次 90 天，落库遵循维护门禁。见 [销售合同](../plans/2026-10-09-sales-v1.md)。
