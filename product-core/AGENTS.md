# Product Core 协作说明（V2 商品侧标准入口）

> 文档角色：`product-core` 的新标准协作说明，作为本目录代理工作的入口。权威架构与实施依据是根工作区 `plans/2026-09-02-commerce-ops-platform-v2-design.md`（V2 权威设计合同）与 `plans/2026-09-02-commerce-ops-platform-v2-implementation.md`（分阶段实施计划）。与本文冲突的表述以 V2 权威设计为准。
>
> 旧 `Agent.md` 保留用于兼容尚未迁移的线程与历史上下文；其仍有效的边界在本文件中保留并在必要时标注为“当前能力/迁移兼容”，不再单独作为权威入口。

## 0. 读取顺序

- 任何代理先读根 `AGENTS.md`，再读本文件；本目录若有指定任务合同，以任务合同为准。
- 涉及 V2 边界判断时，回读根目录 `plans/` 下两份 V2 文档；本文件不重复搬运全文，只做可执行边界摘要。
- 涉及入库/图片链路时，同步读 `product-ingest/AGENTS.md` 及其 `design/` 索引。

## 1. 定位与全景

- 本目录是多项目工作区（`commerce-ops-platform` monorepo 愿景）中的 **渠道无关商品主数据项目**，同时是 V2 Product Browser 商品侧能力的第一落点。
- V2 将 product-core 从本地单人工具升级为 ≤5 人的内部商品运营平台（详见 V2 设计 1.1）；演进形态为“渐进式模块化单体”，不采用独立服务。
- V2 的模块职责（V2 设计 3.1）：product-core 承载 Product / Style / Variant / Media / Content、SKU、Revision、Proposal、Product Type 字段系统、权限、工作流等**渠道无关领域**，是商品身份、Revision、媒体关系的**唯一权威**。
- 在本项目的源码区 `tool-src/` 内，新增领域层通常落到 `tool-src/src/core/`（V2 相关代码对应 `core/v2/`、`core/product_types/`、`core/media_control/`、`core/inventory/` 等，具体以实施计划 S2/S4/S5 写入约定为准）。

## 2. 职责边界（V2 权威）

### 2.1 属于 product-core

- 渠道无关商品主数据：Product / Style / Variant / Media / Content。
- 商品身份体系：`product_key`、`variant_key`、语义 `internal_sku`、`seller_sku` 映射的领域侧基础、`sku_basis`。
- 通用西语商品事实与基础文案；Product Revision（完整 JSON 快照 + 媒体 Blob Manifest）。
- Product Type 声明式字段系统（字段作用域/继承/空值语义、受控字段类型、Adapter 注册表）。
- 媒体 / Gallery / 变体详情图 / 主图版本（Hero Version）领域模型与媒体内容寻址规则。
- 库存与采购成本的确定性领域内核（SKU 流水、成本记录、渠道分配的不变量），SQLite 流水作为 V2 新权威（见实施计划 S5）。
- Proposal：AI 推理产出的可审核建议结构（Proposal ≠ Product）。
- 工作流与生命周期（草稿/正式、停售/归档状态语义）。
- Product Browser 中商品侧的浏览/详情/列表数据组合。


商品库导航分类是独立运营元数据：本包负责稳定类目 ID、树深度/环/重名与保守建议的纯规则；组合根提供 SQLite 持久化和 Application 授权/原子审计。导航分类不写入 Product JSON，不改变 SKU 与渠道类目；分类缺失不阻断 Product Apply。

### 2.2 不属于 product-core

以下能力**不**迁入本目录、本目录不维护其权威值：

- 渠道价格（正式价格粒度在 `(internal_sku, channel_account_key, currency)`，属渠道层，见 V2 12.2）。
- 渠道发布 / Listing Plan / Submission / Observed Snapshot / 渠道库存销售扣减与退货。
- Mercado Libre / Paris / Walmart / Ripley / Falabella 的渠道规则与 API Adapter（归各渠道项目与统一 Channel Port）。
- Mercado OAuth / 回调 / token 处理（归 `mercado-oauth-callback/` 与渠道项目）。
- 订单、买家信息、履约等平台运营数据。

约束：渠道发布结果不反写 Product；渠道标题/描述/类目/属性映射/价格/素材选择属于 Listing Plan，不落 Product 权威（V2 3.3、12.4）。

例外：`Product.source_description` 是用户授权的多语内部来源备注，可随 Product Revision 保存但不属于正式西语 description、渠道导出或 AI 输入；缺省时必须保持旧 snapshot 的兼容语义。 2026-10-04 用户批准的受控例外：渠道属性文本辅助可在本地按允许清单提取短属性证据，用户逐次预览并选择后才发送所选证据；必须绑定当前 Product Revision、校验作用域和证据引用，不发送整段原文、内部身份或敏感信息，不自动用于渠道 payload。未批准的原始描述仍不得进入 AI。

### 2.3 Application / Domain / Adapter / Storage 边界（V2 目标分层）

- **Domain（领域内核）**：本目录是渠道无关确定性领域与商品事实的权威所在；领域不依赖具体 HTTP/CLI/渠道。
- **Adapter（适配层）**：只做跨包装配/渠道映射；Product Type Adapter 只校验并约束品类事实，不决定 Listing 组合、不写渠道。
- **Application（Use Case 层）**：V2 统一 Application Layer 位于顶层组合根 `commerce-ops/src/commerce_ops/application/`，承载校验、授权、幂等、Mutation、Revision、审计、Job/Submission 编排（V2 6.1）；product-core 不重复实现一套 Web 写入口绕过它。
- **Storage（存储）**：V2 采用 Files + SQLite 混合权威源 + Mutation Journal；文件侧（product.json/media）为商品内容、属性、Style/Variant/媒体关系权威；SQLite 侧为 SKU 注册表、Revision、Proposal、成本、渠道价格、Listing、Submission、审计、权限等。product-core 不自行发明与 V2 冲突的持久化协议。
- Web / CLI / Worker 三个入口（含旧兼容壳）共用同一套 Application 校验/Mutation/Revision/审计逻辑，不各自直接操作 Repository、product.json 或平台 API（V2 2.2）。

## 3. 当前能力 vs V2 目标（不要混写）

> 原则：旧 `Agent.md` 与 README 描述的已落地能力属于**当前能力**；V2 文档描述的能力中尚未在本项目完整落地的属于**V2 目标**。本文件与任何交付都不把未实现目标写成“已完成”。

### 3.1 当前能力（本地单人/迁移期，仍有效）

- 通用商品主数据结构定义与 Product Type/字典资产（首批如 `leggings`、`shawl`、`toalla-y-toallon`）。
- 本地草稿链路（intake → infer → review → approve）、标题引擎、详情页文本资产（`detail_content` / `detail_debug`）、Product Patch 受控更新。
- 本地 LLM 运行策略边界（CLI override > 本地 profile > 已加载模型选择 > fail-fast）；本地小模型（如 `qwen3-vl-4b-instruct` 用于图片事实）作为运行时控制层选择，不写死为业务代码默认值。
- canonical `catalog_structure` / `catalog_model`、媒体只读巡检与结构重建、旧 `--products-root` 临时商品根语义等现有 CLI 能力。

### 3.2 V2 目标（权威设计方向，标注“V2”）

- 商品/媒体/Revision 等主数据接入 V2 Files+SQLite 与 Mutation/Revision/审计协议（V2 4.1、6）。
- Product Type Adapter 作为 Apply 硬门槛；语义 `internal_sku` 在首次 Apply 同一原子事务内生成、只读不复用（V2 7.2）。
- 商品入库转为 Web 四步入库向导（输入资料 → 商品结构 → 商品内容 → 检查并入库），人工结构/内容审核为一等能力（V2 9）。
- AI 走统一 AI Service / Model Provider Port（在 `commerce-ops`），产出 Proposal，仅人工 Apply 后生成 Revision；AI Proposal 本身不产生 Revision（V2 18.1、6.3）。
- 图片进入媒体领域收敛（Gallery/详情图/主图版本 READY 不可变等，见实施计划 S4）。
- 统一数据根 `COMMERCE_OPS_DATA_ROOT` / `COMMERCE_OPS_SECRETS_ROOT`（见第 4 节）。

### 3.3 旧 Agent.md 中被 V2 覆盖/替代的表述

- “当前阶段不建设复杂后台、数据库、消息队列或任务调度”已不再作为长期边界：V2 引入 SQLite + 统一 Application Layer + Worker/Job（本目录不作为独立 Web 服务，这些收敛在 `commerce-ops` 组合根）。
- 旧的目录/manifest 作为唯一入库入口的表述，在 product-core 侧不延续：V2 新商品统一走网页自然语言+随机图片投递（见 `product-ingest/AGENTS.md` 与 V2 9）。

## 4. 数据根、运行态与敏感边界

- V2 统一环境变量 `COMMERCE_OPS_DATA_ROOT`、`COMMERCE_OPS_SECRETS_ROOT` 是所有数据访问的唯一入口；CLI/FastAPI/Worker 必须解析到同一数据根，不一致则启动失败；测试必须使用**显式临时数据根**（V2 4.2、16.2）。
- 源码与运行态分离：源码（`tool-src/` 等）与运行态（workspace/state、媒体、SQLite、日志、备份等）不得混放；运行态与 secrets 永不提交 Git（V2 4.3）。
- 本目录开发与测试默认使用合成数据和临时数据根。用户明确授权的运营任务可在必要范围内经受控 Application/机机接口访问相应正式业务数据；不读取或输出凭证明文，不绕过 Application 直接访问数据库/文件/平台 API，不把敏感数据复制到日志、fixture、文档或交付物。详见根 [敏感与运行态边界](../AGENTS.md) 及 [机机运营共同入口](../plans/machine-access/operations.md)。
- 文档中不得出现真实店铺、凭据、密钥或生产值；示例一律用脱敏占位。

## 5. 写操作 / AI / 确定性边界（V2）

- 确定性代码优先；AI 只处理不确定问题的建议/解释，不替代确定性 Validator。
- AI 只生成 Proposal 与 Derived Data（翻译/解释/诊断说明等，不修改正式商品）。AI **永远不允许直接执行**：修改采购成本/售价/库存、删除商品/Variant、平台 Publish/Resubmit/Update（V2 18.2）。
- AI 输入必须由 Application 主动构造（受控文件清单、缩略图、抽取文本、结构化 Schema），只返回结构化结果；AI 无平台凭据、无 shell、无任意文件访问、无写权限。
- AI 不得伪造 GTIN/EAN 等标识码、认证、精确测量值、材质比例、价格、成本、库存；正式 Product 只保存用户最终 Apply 的西语规范值。
- 用户授权的生产写入仅可经现有角色/scope、业务校验、环境 gate、显式确认、CAS、幂等与审计完成；不因代理身份重新申请授权。V2 正式写入以 `MAINTENANCE_READ_ONLY` 起始，仅 Admin 显式 `commerce-ops system enable-writes` 后开放（V2 17.3、实施计划 1.3）。

## 6. 目录与文档纪律

- `design/` 只放中文方案文档；`tool-src/` 只放本目录源码与测试；运行态不入正式方案/源码目录。
- 若目录结构、跨项目职责或字段合同变化，必须同步更新根 `AGENTS.md`、本文件与受影响项目说明。
- 方案、架构与交付说明统一中文；源码标识/命令/路径/平台字段保留原文。

## 7. 测试入口（依据本副本可见 pyproject/README）

> 本隔离副本只含 `pyproject.toml` 与 `tool-src/README.md`，**不含**完整源码与测试文件，下列命令是副本中已文档化、需在含完整源码与测试的 checkout 中执行的真实入口；不得把它们当作“在本副本已验证”。

- `product-core` 是 uv 工作区项目，根 `pyproject.toml` 声明 workspace members `["tool-src", "app-src"]`（见根 pyproject）。工作区同步与工具侧测试命令以 `tool-src/README.md` 为准，例如（文档化）：
  - `uv sync --all-packages`
  - `uv run --package product-core pytest tool-src/tests`
  - `uv run --package product-core-app pytest app-src/tests`
- 上述命令是 README 文档化的入口；任何断言“测试通过”都必须实际运行并给退出码，且测试使用显式临时数据根（不触正式 state/secrets）。
- 本文件不臆造 README 之外的验证命令；遇 `tool-src/src/` 等本副本不可见路径，不在本副本内断言其存在或可运行。

## 8. 交付与验收提示

固定组合的渠道无关组成与数量校验归本包；发布身份、媒体绑定、占用和订单持久化由平台 Application/Infrastructure 承担。组合不创建实物 SKU，可在同商品内跨款式、颜色、尺码，规则见 [固定组合合同](../plans/2026-10-11-fixed-bundles.md)。

- 代理交付需含：实际修改文件与补丁、执行命令与退出码、定向/全量测试结果、越界写入检查、已知风险与未完成项、敏感路径未读取/未修改声明。
- 本目录文档不构成最终验收；严格验收由根工作区 Codex 主代理执行。

商品 `size_measurements` 是经用户确认的渠道无关尺码/测量事实：属于 Product Revision，空字段不改变旧 canonical JSON；所有 Product 复制、媒体与生命周期操作保留。人体/成衣/平铺不自动换算，新增/修改记录的活动 SKU 归属由统一 Application 同锁复核。见 [合同](../plans/2026-10-13-product-size-measurements.md)。

2026-11-25 用户明确同款同色不同尺码共用图片：详情图与主图版本以款色组单份维护，新增尺码直接引用；禁止用逐 SKU 批量写入模拟共享。保留旧 Revision、READY 版本和发布快照，差异图片须明确选定；权限、CAS、幂等、原子审计与旧机器 scope 不扩权。见 [共享图片合同](../plans/media/2026-11-25-shared-color-media.md)。
