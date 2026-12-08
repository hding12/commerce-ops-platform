# Commerce Ops Platform V2 权威设计合同

> 文档角色：V2 权威设计合同（authoritative design contract），把已经用户确认的 V2 决策固化为可执行基线，不是任务清单，也不替代分阶段实施计划。
>
> 写作说明：本文件由 V2 设计合同写作执行代理根据既有输入材料整理；写作代理未做任何架构决策、未发明新方案。用户已完成 14/14 总体一致性复核；正文以最终确认结论为准，早期候选只在与最终结论冲突时以“被否决/被覆盖”方式记录，不把已在后文闭合的问题再次列为待确认。
>
> 验收边界：本文档不构成最终验收。Codex 主代理仍需按工作区规则独立审查并验收。

## 0. 文档目的、状态与裁决规则

### 0.1 文档目的

- 统一 V2 的版本范围、组件关系、模块边界、数据根与 Git 边界、认证授权、领域模型、工作流、页面信息架构、部署与迁移门禁。
- 为分阶段实施、任务合同、接口冻结和验收提供唯一权威基线；与本文档冲突的旧方案、旧任务表述以本文档为准。

### 0.2 裁决规则

- 决策优先级：用户最终选择 / 后续已闭合决策 > 早期候选方案 > 原始提案。
- 本文档只记录已确认结论；对同一主题出现多轮选择时，只写最后一轮结论，被覆盖的候选记入对应“被否决”说明，不再展开为可行方案。
- 明确标注为“首版不实现 / 延期”的内容不属于缺陷或待确认问题，除非另行声明。
- 任何对本文档（架构合同）的修改都必须按工作区规则由 Codex 主代理审核，并避免与用户已确认决策冲突。

### 0.3 当前真实执行基础设施限制

- DeepSeek 实现代理统一通过本机 Pi-web Session Monitor 调度，当前 API 地址为 `http://localhost:8505/`；不再使用 Codex 原生 Custom Agent 或独立 Codex DeepSeek 进程链路。
- Codex 负责架构、任务合同、复杂排障和严格验收；Pi + `deepseek-v4-flash` 只在隔离 Git worktree 内执行边界明确的实现；Luna 仅承担简单只读核对和辅助测试。
- 可解耦任务必须按互斥写集直接并行，当前最多同时运行 6 个 Pi Session；同一合同、migration、schema、模板或兼容入口必须设置串行屏障。

## 1. 版本范围与非目标

### 1.1 版本定位

- V2 把 product-core 从本地单人工具升级为 ≤5 人使用的内部商品运营平台。
- 平台对外仓库/项目名为 `commerce-ops-platform`；本地目录暂仍叫 `mercado-ops`，重命名推迟到路径解耦与运行态迁移完成后（见第 4、17 章）。
- V2 覆盖主链路：

```text
商品入库 → AI 推理 Proposal → 人工 Review → 正式商品库
→ 采购成本 / 渠道售价 → Channel Listing 编译
→ Paris / Mercado 发布 → 审核 / 状态 / 错误 → 修复 / 重发
→ 正式在线 → Revision / 操作记录 →（未来 Ads / 销售效果反馈）
```

- V2 采用渐进式模块化单体，不采用独立服务；保留已验证的确定性领域内核，新增统一 Application/Mutation Layer 与新模型，逐步收口旧入口。

### 1.2 V2 包含（In Scope）

- 商品身份与主数据：Product / Style / Variant / Media / Content、Product Type 字段系统、语义 SKU、Product Revision、Proposal。
- 商品入库与 AI：无结构投递 → AI Proposal → 人工 Review → Apply；AI Service / Model Provider、任务 Profile、评估激活门禁。
- 库存与成本：SKU 库存流水、入库/出库/盘点、渠道库存占用与重分配、采购成本历史。
- 渠道运营：Channel Account、渠道售价、Listing Plan、Channel Listing / Members、Submission、Observed Snapshot、状态差异与修复。
- 首版发布闭环：Mercado Libre 与 Paris 的商品发布、更新、状态同步、审核失败修复、重提/更新。
- 平台基础：Reverse Proxy Basic Auth、角色/Capability 授权、审计、Worker/Job、统一 `commerce-ops` CLI、Doctor、备份/恢复、SQLite+文件统一迁移、Git 安全基线、非破坏式数据迁移与上线门禁。
- 页面：待处理、商品列表与商品详情、四步入库向导、渠道三级页面、Listing Plan 四步向导、库存与成本、渠道售价、操作记录。

### 1.3 非目标（Out of Scope）

- 不引入：PostgreSQL、Redis、Kafka、微服务、多租户。2026-10-20 用户批准 React + TypeScript + Vite 按完整流程渐进迁移；允许开发/构建阶段 Node 工具链，不新增生产 Node 服务、双后端或数据库同步。实施与验收见 [React 迁移方案](2026-10-20-react-frontend-migration-design.md)。
- 不建设通用 Agent 自主操作、公共用户、注册/找回密码/邀请/邮箱验证。2026-10-04 用户批准例外：商品分类受限机器 API、独立短期凭证与 scope；范围及约束见 [商品分类机器访问合同](machine-access/2026-10-04-catalog-v1.md)，不得扩展为任意 API 透传。2026-10-05 用户批准新增渠道发布与库存显式机器操作，并确认独立 scope/角色映射与界面同等约束，见 [扩展合同](machine-access/2026-10-05-channel-inventory-v1.md)。
- 首版渠道只完整接入 Mercado Libre 与 Paris；Walmart、Ripley、Falabella 保留现有独立工具与兼容入口，核心稳定后再逐个接入统一 Channel Service。
- Mercado 订单、投诉、取消诊断、Insights、Ads 等原有功能不整体迁入 Product Browser；继续保留渠道项目 CLI 能力。
- 不做通用“历史上架经验规则库”、规则编辑界面或 AI 判断系统；实施前由人工复盘既有 Paris/Mercado 上架实测，以确定性校验、适配器结构与定向测试承载已知教训。
- 商品列表 v1：桌面端表格，不做移动端；首版不做搜索、筛选、排序、批量操作。
- 不提供账号级数据隔离（单一内部经营主体）；未来 Ads 模块才定义账号范围授权。
- 渠道订单/买家数据、生产写操作、渠道库存销售扣减与退货不在本版范围内。
- “供应商资料”只出现在目标流程示意中，V2 未定义供应商资料模型与决策，不纳入首版合同。

## 2. 总体组件关系与架构约束

### 2.1 架构形态

```text
                      Browser
                         │
                    HTTP（公网独立端口，默认 8080，可配置；风险见 16.1）
                         │
                  Caddy Reverse Proxy
            Basic Auth + 覆盖身份 Header
                         │
                     FastAPI（仅监听 127.0.0.1）
                         │
                     Authorization
                         │
                 Application Layer（Use Cases）
        ┌───────────────┼────────────────┐
    Product          Channel           AI
    Service          Service          Service
        │               │               │
 product-core    Paris / ML Adapter   Model Provider Port
        │               │
   Files + SQLite   平台 API（Worker 内执行）

CLI  ──────────────→ Application Layer（不经 HTTP）
Worker ────────────→ Application Layer
```

### 2.2 入口与执行上下文

- Browser → 公网 HTTP（独立端口，默认 8080，可配置）→ Reverse Proxy（Basic Auth、覆盖 `X-Authenticated-User`）→ FastAPI `/api/v1` → Application Layer。
- CLI 与 Worker 直接导入并调用 Application Layer 的 Python Use Case；不经过 Reverse Proxy、不经 FastAPI 路由。
- 三个入口均不得直接操作 Repository、product.json 或平台 API；共用同一套校验、Mutation、Revision、审计、幂等逻辑。
- 统一 `ExecutionContext`：`actor`、`source`、`capabilities`、`request_id`、`idempotency_key`、`triggered_by`。
- 身份来源：

```text
Web:    actor = Reverse Proxy 认证用户；source = web
CLI:    actor = 当前 OS/SSH 用户或明确配置的内部身份；source = cli（CLI 为 Admin-only 维护入口）
Worker: actor = system:<job_type>；source = worker；triggered_by = 发起任务用户
```

- 授权边界：UI 隐藏按钮只是体验优化；真正安全边界是后端 Capability 检查，每个写 Use Case 执行前先授权。

### 2.3 Composition Root 与依赖

- 模块在启动时经 Composition Root 注入依赖；不使用 shell 调 CLI、不在业务代码里直接调用模型。
- Channel Adapter 通过稳定 Channel Port 被 Application 调用；Adapter 只返回结构化结果，不直接修改 product.json。
- 外部写流程：创建 pending Submission → Worker 执行平台调用 → 保存响应 → 更新 Listing 状态；不放在单一长数据库事务中。

### 2.4 关键架构约束

- 整体重构但不整体重写；保留已验证领域实现与数据，逐步把 UI/API/CLI 写操作收口到 Application Layer。
- 一个 Channel Listing Plan 只针对一个 Product（可含其多个 SKU）；跨商品批量用多个独立 Plan，不混合不同 Product 的 SKU。
- 发布组合方式由用户选择，系统只给推荐值；Adapter 负责校验，不替用户决定。
- 确定性代码优先，AI 只处理不确定问题的建议/解释；AI 无平台凭据、无 shell、无任意文件访问、无写权限。

## 3. 模块边界

### 3.1 模块职责

- `product-core`：Product/Style/Variant/Media/Content、SKU、Revision、Proposal、Product Type 字段系统、权限、工作流等渠道无关领域；是商品身份、Revision、媒体关系的唯一权威。
- `product-ingest`：单体内的独立入库模块（临时上传、安全扫描、归一化、图片处理、manifest）；不合并进 product-core、不独立成服务、不经 shell 调 CLI；由 Product Browser 经应用接口调用，Apply 后把采用结果提交给 product-core。
- `mercado-ops` / `paris-ops`：渠道规则与 API Adapter 所在代码包，通过稳定 Channel Port 被调用；发布逻辑不迁入 product-core，也不运行成微服务；渠道发布结果不反写 Product。
- `mercado-oauth-callback`：保持独立 OAuth 回调中转服务；与 V2 多 Channel Account 凭证模型的对齐为待办（见第 20 章）。
- 正式产品与各渠道项目的源码、设计文档、运行态不得混放；跨项目字段合同或目录职责变化必须同步更新根说明与受影响项目说明。

### 3.2 Channel Port 合同

- Channel Port 至少包括：`build_listing_plan`、`validate`、`publish`、`update`、`sync_status`、`resubmit`。
- Adapter 职责：类目/属性校验、变体与账号能力校验、渠道 payload 编译与发布约束、错误范围确定性分类、官方类目 Schema 获取与保存。
- Adapter 不做：决定 Listing 组合方式（用户决定）、写入 Product、管理库存/成本/价格权威值。

### 3.3 不变量

- Product 只保存通用西班牙语事实与基础文案；渠道标题、描述、类目、属性映射、价格、素材选择属于 Listing Plan。
- Product 可选保存 `source_description` 作为用户入库原文的多语内部来源备注；它不属于正式西语描述或可导出事实，不自动进入 AI 提示、渠道 payload 或生成文案，并随 Product Revision 保留。 2026-10-04 用户批准的受控例外：渠道属性文本辅助可在本地按允许清单提取短属性证据，用户逐次预览并选择后才发送所选证据；必须绑定当前 Product Revision、校验作用域和证据引用，不发送整段原文、内部身份或敏感信息，不自动用于渠道 payload。未批准的原始描述仍不得进入 AI。
- 同一事实不在 Product 与 Listing Plan 两处保存冲突值：通用商品事实写回商品并建新 Revision；渠道专属设置只写 Listing Plan。
- 商品列表/详情页面不得被渠道可用性拖慢；渠道实时查询只发生在用户明确进入的渠道状态场景。

## 4. 数据根、存储与 Git 边界

### 4.1 正式数据权威源

- 采用 Files + SQLite 混合权威源 + Mutation Journal 协调。
- 文件侧（product.json/media）负责：商品内容、属性、Style、Variant、媒体关系。
- SQLite 侧负责：SKU 注册表、Revision、Proposal、采购成本、渠道价格、Listing、Submission、Job、Audit、权限配置。
- Mutation Layer：锁定 → 校验 → 记 pending journal → 原子写文件 → 写 Revision/Audit → journal completed。
- 不宣称“文件和 SQLite 天然原子”；崩溃后通过 journal 检测并恢复未完成操作。

### 4.2 数据根与环境变量

- 统一环境变量：`COMMERCE_OPS_DATA_ROOT`、`COMMERCE_OPS_SECRETS_ROOT`。
- CLI/FastAPI/Worker 必须解析到同一数据根；不一致则启动失败；测试必须使用显式临时数据根。
- 本机正式数据根示意：`../mercado-ops-data/`（源码目录的兄弟目录，源码目录当前仍叫 `mercado-ops`）。
- 正式部署示意：数据 `/var/lib/commerce-ops-platform/`、配置 `/etc/commerce-ops-platform/`、凭证 `/etc/commerce-ops-platform/secrets/`。
- 旧的正式 `workspace/` 运行态属于迁移源；迁移目标为上述统一数据根，迁移前不把正式数据视为新根。

### 4.3 Git 边界与建仓门禁

- Git 根：当前多项目工作区根目录（AGENTS.md 所在目录）；仓库名 `commerce-ops-platform`（GitHub 私有仓库）。
- 本地目录暂保留 `mercado-ops`；重命名推迟到路径解耦与运行态迁移完成后。
- 不采用嵌套 Git、submodule、Git LFS。
- 纳入版本管理：源码、测试、文档/设计、部署模板、安全模板、脱敏示例。
- 排除：`**/workspace/**`、`.env*`、secrets、state、媒体、SQLite、日志、缓存、备份、exports、experiments、agent-runs、.venv、.superpowers 等。
- 首次建仓门禁顺序：建拒绝式根 `.gitignore` → 迁出需版本管理的 workspace 模板/白名单 → 正式运行态生成文件清单与 hash → secrets/大文件/媒体扫描 → 预览首次跟踪文件 → 跑各项目测试 → 建“V2 重构前源码基线”提交 → 配置私有远端与 main 分支保护。
- 首次建仓若需读取正式运行态以生成文件清单与 hash，必须先获得用户针对该阶段的明确授权；未授权时只能基于路径规则与空/脱敏测试副本完成设计与验证。
- 当前工作区无既有 Git 根可用，不得假设可用 branch、worktree、commit 或 `git diff` 回滚；设计阶段不执行初始化，实施开始时按门禁执行。

### 4.4 备份、恢复与迁移基础

- 备份：Admin CLI 命令 + 短暂写入屏障；SQLite 在线备份、文件复制、生成 manifest 与 SHA-256；备份后自动可恢复性检查；普通目录复制不算正式备份。
- 恢复：只能恢复到新的空数据根；完成 manifest/哈希/SQLite 一致性/引用完整性校验后切换 `COMMERCE_OPS_DATA_ROOT`；旧数据根保留；禁止原地覆盖；未来单商品恢复设计为“导入并创建新 Revision”。
- SQLite/文件迁移统一版本化：单版本同时声明 DB 步骤与文件步骤；Admin 显式执行 `commerce-ops db migrate`；迁移前检查兼容性与可用备份；服务发现待迁移版本时拒绝业务写入（Doctor/备份等只读维护命令仍可用）；失败保留日志并禁止写入。

## 5. 认证与授权

### 5.1 认证（Authentication）

- Reverse Proxy（Caddy）负责 Basic Auth；用户/密码哈希由 Admin CLI 管理，不使用 FastAPI 登录/Session。
- FastAPI 只监听 `127.0.0.1`；Caddy 必须删除外部传入身份 Header 后重新设置可信 `X-Authenticated-User`。
- 不存在：注册、找回密码、用户邀请、邮箱验证、公共用户、Anonymous access。
- 部署形态最终为公网 HTTP 独立端口（默认 `8080`，可配置）：s-ui 继续独占 80/443，不修改其部署工具；Product Core 的 Caddy 只监听独立端口；不依赖 VPN；443 上既有 VPN 数据连接不受影响。
- 安全风险已明确接受并必须写入安全决策记录：公网 HTTP 下 Basic Auth 密码、身份 Header、业务数据可能被监听/篡改；渠道凭证不发送给 Browser，只由 Admin CLI 与服务端受保护存储使用。

### 5.2 授权（Authorization）

- 不建复杂 RBAC/ACL；直接定义四个固定角色（等级关系 Viewer → Editor → Publisher → Admin）。
- Viewer：浏览商品、媒体、成本、价格、渠道状态/审核状态/错误、Diagnostics 等只读能力。
- Editor：Viewer + 创建商品、入库、AI 推理与 Review、编辑商品/属性/内容/Style/Variant、媒体维护、录入采购成本与渠道售价、修复平台拒绝问题；不能 Publish/Resubmit。
- Publisher：Editor + 审核确认、发布/更新/重提等生产渠道操作。
- Admin：全部能力 + 用户管理、系统配置、凭证管理、危险维护操作（备份/恢复/迁移/Doctor/审计查看）。
- Capability 基础集合（角色只是固定组合）：`read`、`product.write`、`pricing.write`、`ai.invoke`、`channel.sync`、`channel.publish`、`admin`。
- 当前上架运营模块对所有角色可见、可查看全部 Channel Account，不做账号级数据隔离；需区分“可以进入模块”与“可以执行发布动作”。
- Ads 模块按 2026-10-08 用户批准方案扩展：独立账号授权，首批只读查询/导出；Admin 显式授予账号读取范围，非 Admin 必须同时拥有 READ 与该账号 grant。机器凭证不扩权，远端写入等待官方合同且仅 Admin 确认。详见 `2026-10-08-ads-module-design.md` 与实施计划。

### 5.3 用户与角色管理

- `commerce-ops user add/update/disable` 原子维护 Caddy 认证配置与 SQLite 角色；任一侧失败不留半配置。
- Caddy 认证成功但 SQLite 无有效用户时 FastAPI 拒绝；Browser 不提供注册/找回密码/角色编辑。
- Channel Account 默认发布配置（非敏感）由 Admin 在 Browser 编辑并进入审计；凭证创建、轮换、OAuth 绑定只通过 CLI。
- CLI 为 Admin-only 维护入口；`product-core`、`paris-ops`、`mercado-ops` 旧 CLI 仅作迁移期兼容壳，内部调用同一组 Application Handler 并提示弃用；`product-ingest` 是内部模块，不作为运营入口。

### 5.4 CSRF 与请求安全

- FastAPI 签发短期 CSRF Token；表单与 `/api/v1` 写请求必须携带；服务端校验 `Origin/Host`。
- CLI 不走 CSRF；Browser API 使用版本化 `/api/v1` 与明确 DTO，Domain Model 不直接序列化给前端。

## 6. Application / Mutation / Revision

### 6.1 Application Layer

- 统一 Use Case 层承担：校验、授权、幂等、Mutation、Revision、审计、Job/Submission 编排。
- 读取也经 Application Query Service 组合文件侧与 SQLite 数据；商品列表直接读 Product 列表并补充 SKU/库存/问题摘要，首版不做专用 Search Projection。
- 写 Use Case 前先做 Capability 检查；提交前重校验 Revision/库存（乐观并发与全局写锁组合，见 6.2）。

### 6.2 Mutation Layer 与并发

- 全局写锁：耗时工作在锁外完成（AI 推理、上传、渠道 API、读取均不得持锁）；最终本地提交前取锁并重新校验 Revision/库存，提交后释放；竞争显示“等待其他操作完成”并记录锁等待时间。
- 未来真实出现明显竞争时再评估从全局写锁升级为按聚合加锁（延期项）。
- 乐观并发控制：审核稿/编辑记录 `source_revision_id`；Apply 或保存时若正式商品已有更新 Revision 则拒绝并提示重新加载；不做整商品编辑锁、不做自动合并；冲突后可展示字段差异，由用户重新编辑后 Apply。
- Mutation Journal 是崩溃恢复依据；journal 使用 pending/completed/needs_review。2026-09-29 用户批准增加 aborted：仅对已证明没有正式副作用的失败 product.apply，在同一事务记录终止、关联返审会话和审计，保留原失败原因、intent 与文件证据，不伪造完成。维护模式处置仅通过 OS 授权 Admin 专用入口；普通业务仍受写门禁约束，未处置 pending/needs_review 仍阻断重新开放写入。

### 6.3 Product Revision 合同

- 每次成功 Apply 生成一个 Revision：完整 JSON 快照 + 不可变媒体 Blob Manifest（按 SHA-256 去重）。
- `product_revisions` 至少含：`revision_id`、`product_key`、`revision_number`、`parent_revision_id`、`product_sha256`、`media_manifest_sha256`、`mutation_id`、`changed_by`、`change_reason`、`created_at`。
- 文件布局：`revisions/<product_key>/<revision_id>/{product.json, media-manifest.json}`；`media-blobs/<sha256>`。
- 规则：
  - AI Proposal 本身不产生 Revision，只有人工 Apply 后才生成。
  - 无实际内容变化不生成 Revision。
  - 媒体替换/删除前必须先保证旧文件已进 Blob Store。
  - Submission 引用 `source_revision_id` 并另存最终 Payload 快照。
  - 库存流水、采购成本、渠道价格各自独立历史，不混入 Product Revision。
- 人工修改商品（字段、结构、详情图）不经 AI Proposal：校验通过后直接创建新 Product Revision，使用乐观并发控制。
- Revision 回滚 = 复制旧快照生成新 Revision 并记录 `restored_from_revision_id`；不倒退历史指针；不随内容回滚库存、成本、售价、主图版本、渠道 Listing。

## 7. Product / Style / Variant / SKU 与语义 SKU

### 7.1 身份层级

- `product_key`：本地商品聚合体标识。新商品按最终西语名称生成小写 ASCII kebab-case 候选，首次 Apply 前可编辑，之后永久不可变；重复由 Registry 追加序号。
- `variant_key`：商品内具体变体标识；按固定维度代码生成，稳定不可变。
- 旧商品 `product_key`/`variant_key` 原样保留并注册（`legacy_key=true`）；迁移时为每个可售 Variant 分配新 `internal_sku`；不重命名目录、不破坏既有渠道关联；新 slug 规则只约束新商品。
- 无显式变体的商品使用内部 `DEFAULT` Variant，不伪造颜色/尺码；`Talla única` 仅在真是唯一尺码时保存为 `size=one_size`。
- 单款式商品底层有隐藏 `DEFAULT` Style；UI 隐藏款式层级直到新增第二个 Style；已有 Variant/SKU 不迁移。
- 变体维度使用固定系统注册表，不开放用户自定义；V2 首版只注册可选的 `color`、`size` 两个维度；新增维度必须同步升级注册表、校验、UI、导出合同与渠道适配器。
- 图案、型号、材质等差异通过 Style 表达，不自动成为变体维度。
- 2026-09-21 用户确认的显示名称补充：Variant 可保存独立的 es-CL 显示名称，审核名经人工确认后进入新 Revision；历史 Revision 缺省该字段时回退维度标签，不重写历史 JSON。显示名称与永久 variant_key/internal_sku 分离。同一 Product 内 Style 名称唯一，同一 Style 内 Variant 显示名称唯一（Unicode NFKC、去首尾与合并空白、casefold 后比较，保留重音区别）；编辑提交实施校验，历史数据仍可读取。名称不同不能绕过既有 Style+Color+Size 身份唯一规则。
- 已入库商品可从详情页新增 Style/Variant：新款式连同首个 Variant 提交，新增 SKU 与新 Revision、Mutation journal、审计原子保存并可启动恢复。现有 SKU/库存/渠道关联不变，新 SKU 初始库存为零。VLM 只提供选定图片的可编辑命名建议，用户确认后才创建。

- 2026-11-27 用户批准同一实物商品的 color/size 资料原地纠正：稳定 Variant/SKU 身份及首次生成 sku_basis 不变，当前 dimensions 写入新 Revision；生成快照不再要求等于当前颜色/尺码，仍校验活动维度唯一性。该例外不代表可把不同实物库存替换到旧SKU，不自动修改渠道或库存；受控API与新scope见 [事实与维度写入合同](machine-access/2026-11-27-product-facts-dimensions-write.md)。
- 身份纠错：Style/Color/Size 实际值变化视为新的可库存商品；原 Variant/SKU 归档并新建正确 Variant/SKU；库存用成对 `SKU_RECLASSIFY_OUT` / `SKU_RECLASSIFY_IN` 流水转移，数量相等并共享同一操作号；已发布渠道记录不自动迁移，须新建渠道更新计划。翻译、显示标签、别名修正不改变身份与 SKU。
- 归档后重新销售相同 Style+Color+Size 时恢复原 Variant 与原 SKU（保留库存流水、成本历史、渠道 Listing 与审计关系）；同一 Product 内禁止同时存在两个相同活动 Variant；首个基础 Style 永久保持基础身份。

### 7.2 内部语义 SKU（internal_sku）

- 格式：`internal_sku = {品类代码}-{品类内商品序号}-{变体特征代码}`，例如 `CAL-0001-AZO-UNI`、`BUF-0001-NEG-UNI`、`BOX-0007-DIN-AZU-6`。
- 品类代码由 Product Type Adapter 定义（2–5 位大写字母）；商品序号按品类独立递增、固定最少 4 位，超 9999 自然扩为 5 位，无需迁移。
- 变体特征按“款式 → 颜色 → 尺码”组合；默认款式省略；无任何特征用 `STD`。
- 正则约：`^[A-Z]{2,5}-[0-9]{4}-(?:[A-Z0-9]{1,5}-)*[A-Z0-9]{1,5}$`。
- SKU 是只读可读标识；实体关系以内部稳定 ID 与 SKU Registry 为准；生成依据保存为 `sku_basis` 快照；系统不通过拆解 SKU 推导业务事实。
- `internal_sku` 首次成功 Apply 的同一原子事务内生成并分配；此后不可修改、不可复用（归档/失败修复/停用均不复用，允许自然空号）；计数器和 SKU Registry 在 SQLite；并发由唯一约束与全局短写锁防止。
- Apply 前用户只能修正生成依据（商品类型、款式、颜色、尺码或未知值代码），系统实时重新计算并展示最终结果，不能手改完整 SKU。

### 7.3 特征代码与受控字典

- 全局受控代码字典：键为 `dimension_key + normalized_value`；保存西班牙语标准值、稳定代码与中西文别名。
- AI 只识别和推荐标准值，不直接决定最终代码；已知值自动映射，未知值在 Apply 审核中确认一次后全局复用；代码全局唯一，一经 SKU 使用不可修改或复用。
- Admin 可维护别名；别名调整不改变已有 SKU。
- Style 代码为商品内唯一的语义缩写（如 `Dinosaurio → DIN`），基于西班牙语正式款式名生成，ASCII 大写、建议 2–5 位；AI 只提候选与依据，用户一次确认；默认 Style 不写入 SKU；代码使用后不随改名改变。

### 7.4 SKU / Variant 生命周期

- 草稿/未 Apply 内容可物理删除；正式对象（含 SKU）只能归档，不物理删除、不复用标识；恢复归档沿用原 SKU。
- 一个 Variant 对应一个基础库存 SKU；库存始终按单件基础单位记录。
- 已发布到任何平台的 SKU 不得更换、复用；Variant 删除/归档后 SKU 进入 inactive/retired 并保留追溯。

### 7.5 seller_sku 与渠道标识

- 默认等于 `internal_sku`；历史映射按 `(channel_account_key, internal_sku)` 保留。2026-10-10 批准新增销售包装维度：新包装 seller_sku 按账号、实物 SKU、包装身份隔离，不修改实物 SKU 或旧渠道标识；见 [销售包装实施合同](2026-10-10-sales-packaging.md)。
- 接入历史店铺或渠道格式受限时允许覆盖；首次成功发布后锁定；后续修改走渠道更新计划与审计，不能直接改库。
- `seller_sku` 变化不影响内部库存、成本与商品身份；Listing Member 同时记录 `internal_sku`、`seller_sku`、`external_variant_id`。

### 7.6 units_per_sale

2026-10-11 用户批准同商品固定组合扩展，见 [固定组合实施合同](2026-10-11-fixed-bundles.md)。固定组合使用独立销售身份及不可变的多 SKU 组成，允许跨款式、颜色、尺码及相同总件数的不同组合；不创建实物 SKU。以下同规格包装的单 SKU 换算与同件数唯一规则仅适用于同规格包装。固定组合可售套数为各组件 `floor(可分配实物量 / 每套组件数量)` 的最小值，预占与成交扣库均须对全部组件原子执行；未知结果保留全部组件安全占用。渠道 member、确认计划和订单保存组成快照，不按当前配置重释历史。

- 每个 Listing Plan 的 SKU 明细中记录 `units_per_sale`，默认 `1`、用户确定性填写；AI 不得填写/修改。
- N 件装不创建新包装 SKU；冻结进已确认计划与最终请求载荷；修改包装数量必须克隆为新草稿。
- 2026-10-10 批准商品销售包装配置：同商品同件数唯一、适用实物 SKU 明确、独立绑定已有主图版本；一次计划一种包装，冻结配置身份/版本。售价按账号、实物 SKU、包装隔离且发布时手填，不复用另一包装价格。库存账号汇总保留基础件数，链接明细携带包装换算；订单保存确认时组成与成交有效单件成本，不改历史。
- 页面同时显示“销售份数”与“占用基础库存件数”；渠道可售份数 = `floor(可分配基础库存 / units_per_sale)`；库存分配与安全校验使用基础件数。

### 7.7 商品生命周期（停售 / 归档）

- 状态集：`ACTIVE / STOPPING / STOPPED / ARCHIVED`。
- 停售：列出所有 Channel Account 在线 Listing，用户确认后创建下架计划与异步 Submission；处理中为 `STOPPING`；任一失败或 UNKNOWN 时保持 `STOPPING` 并明确展示仍可能在线 Listing；全部确认下架后为 `STOPPED`，禁止新建上架计划。商品级停售必须覆盖所有已知在线 Listing；仅停某店铺在 Channel Listing 详情执行“下架该 Listing”，Product 保持 `ACTIVE`。
- 归档：仅允许已停售商品；从默认列表移入历史区；不调用渠道 API、不删除商品/SKU/库存/历史；可取消归档回到 `STOPPED`。
- 停售/归档不改变库存；允许入库/出库/盘点，但禁止新的渠道分配与发布；禁止为完成归档自动生成清零流水。
- 恢复销售：只将 Product 改回 `ACTIVE`，不自动重新发布、不恢复旧 Listing/旧分配/旧载荷；用户须基于最新 Revision、价格、库存与主图版本创建新 Listing Plan。
- 归档商品的历史区浏览入口属于页面实施细节，在页面规格阶段落地；归档不等于删除、不占默认商品列表（见第 20 章延期说明）。

## 8. Product Type 与字段系统

### 8.1 声明式 Product Type 注册表

- 采用“声明式注册表 + 通用引擎”：每类用版本化 YAML/JSON 定义；少数特殊规则经可选代码扩展；定义文件纳入 Git 与版本发布。
- 每个定义至少包含：稳定类型代码与中西文名称、必填/可选字段与类型、允许值与约束、`color`/`size` 使用方式、Style/Variant 唯一性规则、基础西语文案规则、媒体最低要求、Schema 版本/Validator/测试样例。
- 每次 Product Revision 记录 `product_type_key` 与 `adapter_version`；新版本启用前做 Schema 校验、示例验证、兼容性检查；运营人员不能在正式网页随意修改。
- Product Type 渠道无关（如 `leggings`、`scarves`）；一个类型可映射多个渠道/国家/类目；渠道类目映射属渠道适配层与 Listing Plan；正式类目必须来自渠道官方 API。
- 严格品类准入：没有正式 Product Type Adapter 的商品不能 Apply 进商品库；“完整”指 Product Core 品类合同完整，不要求全渠道支持。

### 8.2 字段作用域、继承与空值

- 声明式字段支持 `PRODUCT`、`STYLE`、`VARIANT` 三级作用域。
- 支持 Product → Style → Variant 显式继承与局部覆盖；Revision 保存原始声明值与覆盖关系，不重复写所有有效值；修改上层值时未覆盖下层随新 Revision 更新、已覆盖字段不变。
- 渠道导出时确定性计算有效值并冻结快照至 Listing Plan。
- 四态空值语义：`UNSET`（未填写）、`INHERIT`（继承）、`VALUE`（本层填写）、`NOT_APPLICABLE`（不适用）；界面用中文；AI 输出必须给出明确状态；“不适用”仅在类型定义允许时可选，不能绕过必填项。

### 8.3 受控字段类型与单位

- 首版类型：`TEXT`、`INTEGER`、`DECIMAL`、`BOOLEAN`、`ENUM`、`MULTI_ENUM`、`MEASUREMENT`、`RANGE`、`DURATION`、`IDENTIFIER`。
- 带单位字段保存规范数值 + 标准单位代码，并保留用户原始输入用于审核；单位换算由确定性代码完成，AI 只解析建议；复合尺寸拆分为独立字段；渠道适配器负责目标 API 的单位与精度转换。
- 无 GTIN/EAN 时字段保持为空，不建 `NOT_ASSIGNED` 状态；系统不把空值解释为“已确认没有”；AI 不得填虚构代码；渠道要求 GTIN 或豁免声明时由 Listing Plan Preflight 阻断并要求用户处理。
- Schema 外事实保留为 `supplementary_facts` 非结构化补充事实：正式值西语，每项含西语名称/值、中文解释、来源、置信度；不参与必填校验、SKU 生成、库存逻辑或渠道自动映射；后续新增字段只生成迁移建议、不自动搬运。

### 8.4 未知品类与 Adapter 升级

- 未知品类允许临时 Intake Session + AI 候选品类；但没有匹配 Adapter 时阻止 Apply，转入“待处理：缺少 Product Type Adapter”。
- 补适配器后可重新校验当前审核稿，无需重新上传；新 Adapter 属后续代码与评审工作。
- Adapter 升级不自动重写旧商品；最新编辑与新 Listing Plan 按当前版本校验；历史 Revision 按原 `adapter_version` 继续有效/可读/可审计。
- 商品显示“需要补充新版资料”字段与原因；已在线 Listing 不因 Schema 升级自动停止；迁移由用户编辑创建新 Revision，不静默改写历史。

### 8.5 Product Apply 统一硬门槛

- 启用 Product Type Adapter；有西班牙语正式商品名称；至少一个活动 Style 和 Variant；Variant 身份组合不重复；Adapter 必填字段全部有效。
- 每个活动 Variant 有 1 张主图 + 至少 1 张详情图（媒体门槛，见第 10 章）；所有图片通过格式/方向/最小尺寸校验；所有活动 Variant 成功生成唯一 `internal_sku`。
- 无结构或数据错误；Warning 经一次全局确认；Error（缺必填事实或违反确定性规则）必须为零。
- 成本、库存、渠道售价、渠道类目不属于 Product Apply 必填项；缺成本只显示警告不阻断。

### 8.6 商品库导航类目（2026-10-03 已确认增量）

- 商品库使用最多三级运营导航类目；每商品一个主类目，父节点聚合后代商品，允许仅归到父类并标记待细分。类目与 Product Type、渠道官方类目相互独立。
- 稳定ID、树深度、循环和同级重名规则归 product-core；类目树、商品归类版本及不可变操作台账保存在统一SQLite，由组合根Application写入。分类更新与审计/幂等结果同事务提交；批量单项失败全部回滚。所有写入继续遵守维护门禁，归类要求 PRODUCT_WRITE，树管理要求 ADMIN。
- 导航分类不是渠道发布依赖的商品事实，不创建 Product Revision，不改 SKU、库存、Listing Plan 或渠道链接；商品事实仍按既有 Revision 协议更新。
- 未归类新品以明确名称和安全类型信号给出保守确定性建议；无法确定时为待分类。只读查询不保存建议、不调用模型。人工分类（含明确待分类）优先于自动建议，分类不足本身不阻塞入库或渠道发布。
- 类目树内置基线随发布提供，管理员可增改运营节点；不得借类目管理修改 Product Type Schema 或渠道类目。正式用户分类映射只保存在运行态，不写入Git。

## 9. 商品入库：AI Proposal / Review / Apply

### 9.1 入库链路总览

```text
无结构投递（自然语言 + 图片）→ 安全扫描与确定性解析
→ AI Intake Classification → Intake Proposal
→ 人工结构/内容审核编辑 → 严格 Normalized Manifest
→ product-ingest 确定性处理 → Product Apply（原子）
```

- 用户不需要遵守预定目录结构；严格目录/manifest 是系统内部产物；原始投递保留文件名、相对路径、类型、哈希。
- AI 不遍历文件系统，只接收 Application 提供的受控文件清单、缩略图、抽取文本；只输出结构化 Proposal，不移动文件、不写正式数据。
- 校验器负责：manifest 引用真实文件、哈希一致、图片角色合法、无路径越权。
- 一个 Intake Session 只对应一个 Product；混入的其他商品文件进“未采用素材”，Apply 成功后清理。
- Product 创建、Revision 提交、SKU 分配保持一次原子操作；Apply 为整稿一次操作，禁止部分入库。
- 首版库存：Apply 只创建 Product/Variant/SKU 与首个 Revision，所有 SKU 初始库存为 0；库存后续经“库存与成本”页流水增加，采购成本之后维护。

### 9.2 人工结构编辑（一等能力）

- 可新建/重命名/删除 Style 与 Variant、移动 Variant、拖拽图片、修改图片角色、显示“未归属素材”、合并/拆分变体、Apply 前重新校验。
- AI 的款式名、变体名、临时 key 不是正式身份；Apply 时由系统生成稳定标识与 SKU。
- 更换 Product Type：允许，保留通用输入、清除不兼容字段与校验结果、进入 `NEEDS_REGENERATION` 禁止 Apply，需点击重新生成；旧字段不静默映射。
- 结构审核页：左侧 Style/Variant 树 + 右侧图片网格；多选批量分配、“移动到”菜单、顶部未归属数与结构问题；拖拽即时反馈且提供非拖拽替代入口。
- 内容审核页：按 Product Type Schema 分区，西语值为主、中文解释/依据/置信度/警告为辅；顶部汇总必填完成度、警告数、人工修改数；不提供逐项接受按钮。

### 9.3 图片输入门禁与多模态

- 上传门禁前移到“输入资料”阶段，属确定性门禁：格式仅 JPEG、PNG、WebP；拒绝 GIF、SVG、HEIC、TIFF 及无法完整解码文件；扩展名与实际 MIME/解码结果一致校验。
- 尺寸：按应用 EXIF 方向后的实际宽高校验，要求 `width <= height`（正方形或竖版）且 `min(width,height) >= 800`；不做自动裁剪、拉伸或放大。
- 上传后逐图立即显示文件名、尺寸、拒绝原因；无效文件不加入 Intake，同批合格图片保留，用户可重新上传替换。
- SHA-256 完全相同文件自动只保留一份；感知哈希相近仅提示“可能重复”并由用户决定；不因模型或感知哈希自动删除素材。
- 设置单次图片数与总大小上限；范围内一次提交全部图片，超限要求用户减少输入（不自动拆批）。
- 远端多模态推理发送原始分辨率图片（保留像素内容）；发送前应用 EXIF 方向并移除定位/设备等元数据；Provider 不支持 HEIC 等格式时可无缩放转兼容格式；不因请求过大自动降分辨率；超出远端 Provider 限制时直接阻止并提示具体文件和限制。
- Intake 最小输入：自然语言或至少一张图片满足其一即可开始；正式 Apply 时才按 Adapter 校验完整必填字段与媒体要求。

### 9.4 审核稿与语言模型

- 正式入库语言为西班牙语（es-CL）；中文负责审核解释；用户输入可用中文、西班牙语或混合自然语言。
- 审核稿：字段值 es-CL，配中文字段名、中文解释、中文依据摘要、置信度、警告；受控属性为稳定代码 + 西班牙语显示值。
- Apply 后西班牙语值进入 Product Revision；中文解释、AI 原始建议、证据、人工修改记录留在 Proposal/AI Run 审计，不作为可导出业务字段。
- 置信度界面只用“高/中/低”+ 依据类型，不显示百分比；低置信度不阻止 Apply，只有缺必填事实或违反确定性规则是 Error。
- 人工编辑后主值 + 可展开的 AI 原始建议/解释/置信度 + “已人工修改”标记。
- 重新生成（仅手动触发）：覆盖当前审核稿并提示“人工修改将被覆盖”；新结果先写临时区并完成 Schema/业务校验；失败或结构无效时保留原审核稿；成功后整体替换 AI 建议值与人工编辑值。
- AI 输入/输出为结构化 Proposal；AI Run 失败不自动重试、不切换备用模型；保留最小 AI Run 审计用于质量评估。

### 9.5 并发、锁定与资料留存

- AI Job 运行时锁定其输出字段和全部输入依赖字段；无关字段与浏览仍可用；成功/失败/取消后解除。
- 支持用户取消；取消立即解除锁定并丢弃迟到结果；页面切换或刷新不丢 Job。
- AI 辅助生成区状态必须作为页面主体持续显示（排队/准备上下文/分析中及用时/校验输出/成功/失败）；显示模型名、开始时间、累计用时；无真实进度不显示百分比；失败不自动重试、不自动换模型。
- 审核稿记录 `source_revision_id`；Apply 时若正式商品已有更新 Revision 则拒绝并提示重新加载。
- 原始资料留存：Apply 前必须先完成素材复制、哈希校验、Product Revision 提交；其中用户原始自然语言先写入 Product 的 `source_description` Revision，确保原文已持久化后才清理其临时输入；Apply 失败不得清理任何输入资料；Apply 成功后清理原始自然语言、文档、未采用文件与推理临时副本；正式素材进入媒体存储与 Revision manifest 后才删除暂存副本。`source_description` 后续编辑也必须走独立 Mutation/Revision 并保持字段范围隔离。
- AI Run 留存：只永久保留最终成功 Apply 对应的那一次 AI Run；Intake 进行中只保留当前审核稿对应临时 Run；放弃后可清理临时 Run。

### 9.6 首次 Apply 与幂等

- 四步入库向导：输入资料 → 商品结构 → 商品内容 → 检查并入库；首次 AI Job 一次产出结构+内容，切换步骤不重复推理。
- 首次入库最终确认：Error 为零后出现“确认入库”；有 Warning 需勾选“我已查看这些警告”；Apply 使用幂等请求防重复创建。
- 初始主图版本名称在入库中填写（默认建议“首版主图”、可修改），与首个 Revision 一同原子创建（见第 10 章）。
- 新商品 `product_key` 候选基于最终西语名称；首次 Apply 前可编辑，Apply 后不可变。

## 10. 媒体 / Gallery / 详情图 / 主图版本

### 10.1 内容寻址媒体存储

- 媒体采用内容寻址单份存储（SHA-256 去重），通过绑定关系复用于 Product、Style、Variant、Gallery、详情图、主图版本。
- 删除绑定与物理删除媒体分离；仍有引用时禁止物理清理。
- 正式媒体 Blob Manifest 随 Revision 保存；媒体文件不入 Git。

### 10.2 Gallery、详情图与绑定

- Product → Gallery：只浏览全部素材，不表达发布顺序。
- 2026-11-25 用户明确改为同款同色共享图片：同 Product/Style/color 维护一份有序详情图，size 不参与图片身份；各尺码解析共享引用，不逐 SKU 复制。历史独立列表保持兼容，首次共享编辑出现差异须明确选择；见 [共享图片合同](media/2026-11-25-shared-color-media.md)。
- 共享组清空仍保留共享归属，旧单 Variant 写入口不得制造分叉；Product 无唯一公共详情图列表。
- 详情图独立于主图版本，不随 Hero Version 切换。
- 同一原始媒体可复用于多个 Variant；主图与详情图可用同一原始媒体但界面警告素材重复（不阻断）。

### 10.3 主图版本（Hero Version）

- 主图版本数据合同：`version_id`、`product_key`、用户自定义名称、状态、款色图片组的主图绑定及历史 Variant 绑定、创建者、创建时间；不含平台概念。
- 状态机：`DRAFT → READY → ARCHIVED`；`DRAFT` 可不完整保存；覆盖全部可售 Variant 才 `READY`；READY 后不可变，改动 = 克隆新版本；新增同款同色尺码直接解析已有共享绑定；新增未覆盖款色或旧独立绑定模型缺图时，仍须补齐后才有新计划资格。历史版本及发布快照不改写。
- 无“当前/默认主图”概念；每个 Listing Plan 显式选择 `READY` 版本（计划可明确选择已归档版本，见 D57 约束）。
- 初始主图版本随 Product 首次 Apply 原子创建；每个活动 Variant 在该版本恰好绑定一张主图。
- 名称规则：单 Product 内不区分大小写唯一；归档后名称保留；克隆自动建议“原名称 - 2”（可改）；不允许任何空白字符（半/全角空格、Tab、换行）；允许中文、西班牙语字母、数字、`-`、`_`；建议长度 1–60；READY 后不可改名；关系以稳定 `hero_version_id` 建立。
- 已归档主图版本是“整理状态”而非禁用状态：已确认计划仍可发送但显示“使用已归档主图版本”警示；新计划默认隐藏归档版本，可明确选择；被计划引用时不可删除；不同 Channel Account 可继续测试同一归档版本。
- Product Type Adapter 只能增加媒体要求、不能降低基础门槛“1 主图 + ≥1 详情图”。

### 10.4 缩略图与图片门槛

- 缩略图来源：最近完成的、未归档且覆盖该 Variant 的 `READY` 主图版本中该 Variant 的首张图片；无可用版本显示占位图。
- 商品列表/商品头部使用该版本第一个有效 Variant 的图片；库存表逐行显示各 Variant 对应图片。
- 缩略图只是界面预览来源，不成为“当前主图”或上架默认版本；页面显示所用版本名称；版本归档后自动回退到下一个符合条件版本。
- 正式媒体门槛：每个活动 Variant 必须有 1 张主图 + 至少 1 张详情图；主图需通过输入阶段格式/方向/最小 800×800 规则；缺任一角色阻断 Apply。

## 11. 库存与采购成本

### 11.1 SKU 库存流水

- SKU 级库存流水账；当前总库存由流水汇总计算并缓存。
- `inventory_movements` 至少含：`movement_id`、`internal_sku`、`movement_type`、`quantity_delta`、`resulting_balance`（盘点等场景）、`reference_type`、`reference_id`、`reason`、`actor_id`、`occurred_at`。
- 首版流水类型至少包括：`INITIAL`、`RECEIPT`、`MANUAL_ADJUSTMENT`、`STOCKTAKE_ADJUSTMENT`（实际 − 当前差额并记录 `resulting_balance`）、`SKU_RECLASSIFY_OUT` / `SKU_RECLASSIFY_IN`（成对库存重分类，数量相等、共享操作号）。
- 界面“商品入库 / 商品出库 / 库存盘点”分别映射为确定性的正/负数量流水与盘点差额流水；底层流水类型以正式实现映射为准，界面不暴露流水术语。
- 销售扣减、退货、渠道预占/释放等类型预留扩展，首版不启用。
- 总库存不得低于“已确认渠道占用 + UNKNOWN 安全占用”。

### 11.2 页面交互（中文界面）

- 不暴露 `quantity_delta`、movement 等内部术语；按钮使用“商品入库 / 商品出库 / 库存盘点”。
- 盘点表单显示“当前系统库存／实际盘点库存／系统将减少／调整后库存／调整原因[必填]”，提供实时预览与确认页。
- 库存历史用“入库、出库、盘点调整”中文名，显示前后数量、原因、操作者、时间。
- 同 Product 下多个 SKU 可批量填写、一次确认后原子提交；任一 SKU 校验失败整批不写入；允许只填一个。
- 概览与每个变体行显示缩略图；缩略图不隐式等同“当前主图版本”。
- 按后续用户批准的库存保护合同，盘点/出库后总库存不得低于已确认渠道占用与 UNKNOWN 安全占用之和；同事务拒绝旧版本或越界请求，显示差额并引导先处理渠道占用。2026-10-08 的[库存与分配界面](2026-10-08-inventory-distribution.md)沿用该限制。

### 11.3 渠道库存占用与重分配

- 用户在 Listing Plan 中逐 SKU 明确填写发布数量；生成、确认、执行前分别校验总库存，不足则阻止。
- 不自动把全部总库存发布到各账号；库存变化不必然让计划立即 STALE，执行时满足计划数量即可。
- 硬约束：同一 SKU 所有待提交与有效 Listing 的合计占用 ≤ 总库存；首版只记录“渠道库存占用”，修改/下架后释放。
- 独立“库存重新分配”操作：不修改 Product Revision、不重建 Listing；处理“第一家店铺误配了全部库存”的修正场景。
- 重分配流程：填写目标分配 → 校验合计 ≤ 总库存 → 生成可审核 Reallocation Plan → 先减后增（不得并行）→ 渠道确认减量成功后执行增量 → 更新本地占用与审计。
- 减量结果 UNKNOWN 立即停止，不执行增量；减量失败保留原占用；渠道确认成功后才更新“已确认数量”；总库存不变；允许保留未分配库存。
- 目标账号未发布时第二阶段创建 Listing 或启用库存。
- 交互 A：用户审核目标分配后只确认一次，系统自动安全执行全部步骤；全程记录独立操作 ID、步骤状态、请求结果、操作者。
- 状态机：`DRAFT → APPROVED → DECREASING → INCREASING → SUCCEEDED`，分支 `UNKNOWN / FAILED / NEEDS_REVIEW`。

### 11.4 采购成本

- 每个基础 SKU 记录“当前参考单位成本”与历史版本，币种 CLP；金额为整数。
- `purchase_cost_records` 至少含：`cost_record_id`、`internal_sku`、`amount`、`currency`、`effective_at`、`recorded_by`、`reason`、`created_at`、是否来自某次入库、是否设为新的当前参考成本。
- 入库时可填本批单位成本并选择是否设为当前参考成本。
- 不计算 FIFO、移动加权平均或会计库存价值；无汇率换算与利润计算。
- 历史不可覆盖；当前参考成本取最新生效记录；成本历史独立于 Product Revision，不回滚。
- 成本缺失不阻断业务（Apply、入库、渠道发布均可继续）；页面显示“尚未录入参考成本”警告；用 `NULL/未设置` 表达，不用 0 代替；AI 不得生成或修改成本。
- “应用到全部 Variant”只是批量写入，不是隐式继承。

## 12. Channel Account / Price / Listing Plan / Member / Submission / Observed Snapshot

### 12.1 Channel Account

- 单一内部经营主体，无多租户；不引入 `tenant_id`/Tenant/Organization 隔离。
- `channel_account_key` 表示外部卖家身份；字段含 channel、display_name、status、credential_ref、config_profile。
- Listing 唯一范围：`channel + channel_account_key + listing_key`。
- 每个账号独立保存凭据引用、价格、Listing、Submission、外部商品 ID、审计；真实 secret 在仓库/SQLite 之外。
- 单个账号时 UI 自动选择；多个账号时才显示账号选择。
- 账号默认发布配置（非敏感，如 Mercado `listing_type_id`、保修类型、配送策略）：Admin 在 Browser 编辑；新建 Plan 时确定性复制为显式字段，用户可修改；确认后冻结实际值；无隐式继承；账号配置变化不影响已确认 Plan。
- Publisher 只能在单个 Listing Plan 中覆盖默认值，不影响其他计划。
- 凭证创建、轮换、OAuth 绑定只通过 CLI；Browser 只显示账号、授权状态、到期时间、脱敏标识，不接收、不回显密钥。

### 12.2 渠道售价

- 正式价格粒度：`(internal_sku, channel_account_key, currency)`；各 Channel Account 独立维护，无隐式继承。
- 首版统一 `currency="CLP"`，界面无币种选择；任何非 CLP 输入校验失败；账号产生首个价格或 Listing 后不能直接改币种，确需修改走专门迁移或新建账号。
- 售价只允许正整数、不接受小数；界面千位分隔（如 `$ 10.990`）；无统一步长/取整规则，渠道官方规则拒绝的金额由 Preflight 报错、用户自行修改。
- 保存即创建新价格记录、不覆盖历史；AI 不建议或修改价格。
- 渠道售价属于渠道层，不进入 Product Revision、不属于“库存与成本”页。
- 主要维护入口：Channel Account 详情“渠道售价”页；按 Product 展示 SKU，可统一填写并“应用到全部 Variant”，也可逐 SKU；支持以后按账号批量调整。
- Listing Plan 发现缺售价时跳转到对应 SKU 填写，保存后返回计划；商品详情“渠道上架”页只展示相关账号售价摘要（渠道数据视图，不写回商品）。
- 修改售价不自动写入平台：新售价成为当前期望售价；与已发布 Listing 价格不同时生成去重的“售价待同步”事项；由 Publisher/Admin 创建、检查并确认更新计划；Worker 只执行已冻结计划载荷。

### 12.3 Listing Plan

- Listing Plan 是持久化不可变快照，至少冻结：`plan_id`、`channel_account_key`、`source_revision_id`、SKU/变体组合、标题/属性/描述/类目、主图版本与顺序、售价/币种/库存策略（含 `units_per_sale`）、Listing 结构决策、适配器与规则版本、校验结果、生成者与时间。
- 一个 Plan 只针对一个 Product；不跨 Product 混 SKU。
- 组合方式（首版两种）：`ONE_LISTING_WITH_VARIATIONS`（一个 Listing 含多个 SKU/变体）、`ONE_LISTING_PER_SKU`（每 SKU 独立 Listing）；用户在生成计划时选择，系统只给推荐值；组合方式冻结在计划中，审核后不可修改；更改需生成新计划。
- Adapter 负责校验类目、变体属性、账号能力；不兼容则阻止生成可发布计划并说明具体 SKU 与原因。
- 模型预留 `listing_group_id / listing_mode / member_skus[]`，未来支持 `CUSTOM_GROUPS` 时无需迁移 Listing/Submission/成员关系主模型；首版不开放任意勾选分组。
- 渠道类目：用户搜索/选择时实时调用渠道官方 API；保存最近成功的类目与属性快照；Plan 冻结所用快照哈希；AI 只生成搜索词、解释候选；正式 category ID、必填属性、值域全部来自官方 API；API 不可用时只展示带时间戳历史快照、不标为实时。
- 每次进入最终 Preflight 实时查询一次目标类目与必填属性；查询失败阻止确认；不自动重试。
- 源数据变化（商品 Revision、账号价格、素材版本、渠道规则、类目 Schema）后：草稿计划标记 STALE，禁止直接发布；重新生成不覆盖旧计划，旧计划保留用于审计。
- Listing Plan 从商品详情“渠道上架”页发起；顶级“渠道”页只承担跨商品监控与管理。

### 12.4 Channel Listing 与 Members

- Channel Listing 是平台上一个独立发布、审核、上下架和同步的实体；是不可复用的内部业务身份。
- 保留字段：`listing_key`、`channel_account_key`、`listing_mode`、`member_skus`、`source_revision_id`、`external_listing_id`、`lifecycle_status`、`created_from_plan_id`、`supersedes_listing_key`。
- Members 统一指向 `internal_sku`，并保存 `product_key`、`variant_key`、`seller_sku`、`external_variant_id`。
- 外部商品删除后重新发布必须创建新 `listing_key`，旧记录进入终态保留；重新发布经 `supersedes_listing_key` 建立替代关系，不覆盖旧外部 ID。
- 追溯链：Product → Variant → SKU → Product Revision → Channel Listing → Submission → 平台 `external_listing_id / external_variant_id / seller_sku`。

### 12.5 Submission

- 每次业务发布生成稳定 `submission_id` 与内部幂等键；渠道支持则透传幂等键，不支持则用账号/SKU/Listing 指纹/请求时间/外部查询对账。
- Submission 保存：`source_revision_id`、提交者、提交时间、Payload 快照（含哈希）、状态、请求/响应脱敏快照、时间、错误类别、关联计划。
- Submission 不可覆盖；重试产生新 Attempt，保留完整链路。
- 状态机：`DRAFT → QUEUED → SENDING → SUCCEEDED / FAILED / UNKNOWN`；`UNKNOWN → RECONCILING → SUCCEEDED / FAILED / NEEDS_REVIEW`。
- 每次人工确认只触发一次渠道写请求；明确失败进入 FAILED，不自动重试；用户修正后可显式“重新提交”并生成新 Submission。
- **有限独立后续写步骤（2026-09-14 Description 紧急修复补充）**：当渠道把某部分内容作为**独立资源**维护（当前仅 Mercado 描述资源 `/items/{id}/description`）时，发布确认可派生**有限**的独立后续步骤；每步骤是一条独立 Submission（以专用 payload schema 识别）与一条独立 Job，在 item 创建成功、外部 ID 与库存占用**落库的同一事务**内植入，或由显式补齐入口重建。
- 后续步骤不得应用价格/库存 payload、不得产生或改变库存占用、不得重新创建 item；其文案只能来自确认计划已冻结内容，Worker 不得重读草稿。“每次人工确认只触发一次渠道写请求”对**每个** Submission 逐条成立：不得把 item 创建与描述写合并为同一次调用里的两次写后统一返回成败（那会丢失外部 ID）。

### 12.5.1 停用链接受控替换（2026-10-08 用户批准）

- Admin CLI 可为已审核的新草稿准备同账号、同商品、相同 SKU 集的 Mercado 错类目停用链接替代，首版仅每 SKU 独立链接；预览指纹、显式确认和原因必填，不扩展既有机器凭证权限。
- 专用删除 Submission 复用 `UPDATE`，payload schema 为 `mercado.forbidden-delete.v1`；Worker 仅在实时核对准确外部 ID 为 `under_review/forbidden` 后执行一次删除写。已存在明确 deleted 标记可零写核验；通用 update 不开放删除。
- 外部删除确认、旧 Listing 的 `external_deleted` 与可证明归属旧发布的确认占用释放在同一事务完成；新增删除释放效果只允许该专用已成功 Submission。UNKNOWN/404/错误 ID/读回异常不释放，不自动重发；显式只读对账成功后才终结。
- 新 Listing 通过 `supersedes_listing_key` 追溯旧记录；删除确认前不能确认或发送替代发布。删除释放后，新发布按既有成功占用规则计算，实物库存、SKU、旧外部 ID 与审计历史保留。
- 实施范围与验收见 [受控替换方案](2026-10-08-forbidden-listing-replacement.md)。

### 12.6 Observed Snapshot 与差异

- 只覆盖保存每个 Listing 的“最近一次成功观测值 + 时间”，不保留逐次查询历史，不保存无关原始响应。
- 快照是可丢弃的查询缓存、不是业务事实；不参与 Product/价格/库存计算；Submission 请求与响应审计独立长期保留。
- 页面与 API 分别返回 `query_status` 与 `snapshot`；不能用“是否存在数据”推断本次是否成功。
- 本次查询成功：状态 = 实时数据，显示查询时间；本次查询失败：错误提示置顶可见，标注“历史记录不代表当前渠道状态”，显示历史记录时间；从未成功查询过只显示失败信息，不展示空历史。
- 每次进入渠道状态页都执行一次新查询，不复用缓存作为本次结果；有加载态；明确网络超时但不自动重试；刷新/重进都会发起新查询。
- 实时观测与本地期望不一致时显示差异，并在“待处理”创建/更新渠道状态异常；不自动修改本地数据；按 Channel Account + Listing + 字段合并同一未解决异常，反复查看只更新最近观测值与发生时间。
- 修复为双向显式操作，均进入正式审核与审计：恢复为本地期望值（价格→Update Plan→确认→Submission；库存→重分配；状态→渠道操作计划）；接受渠道当前值（价格→新增价格记录并审计确认；库存→校验后更新本地占用；状态→更新本地期望状态并保留审计）。查询页面不得静默改值。

## 13. 发布冻结、幂等、UNKNOWN、取消与库存占用

### 13.1 确认即冻结最终 payload

- 用户确认 Listing Plan 时生成并冻结最终渠道 payload 及其哈希；Worker 只能发送该 payload，不得重新读取最新 Product 后重编译。
- 确认后 Product/渠道文案/价格变化不静默影响已发送内容：草稿变化标 STALE；确认后售价变化旧计划转 `BLOCKED_PRICE_CHANGED`、不得执行，用户克隆为新草稿重新确认；系统不修改原计划、不将其记为发送失败。
- 发送前安全门禁只检查、不修改 payload：账号仍启用、凭证仍有效、Submission 未执行过、库存仍足够、渠道库存占用合法、payload 哈希与确认记录一致；库存数量使用计划内用户确认值，不自动替换为最新总库存。
- **描述独立资源（2026-09-14 补充）**：create item payload 不含描述；已确认描述冻结为独立 payload（官方 body 键 `plain_text`），在 item 创建成功后作为独立步骤写入。GET 读回文本与冻结文本逐字符相同视为核验完成（零写请求）；不同文本**不得静默覆盖**（明确失败或人工复核）；渠道明确 404 才是“无描述”，其它错误不得当作不存在。描述超时/断线 → UNKNOWN，经**只读对账**（GET 描述资源）确认，不自动重发；明确失败后可经显式补齐入口从历史成功 Submission 关联的确认计划冻结文案重建步骤，只补描述、不改 item/价格/图片、不重提发布。Item POST 前验证描述可编译（**本地**护栏：纯文本归一后上限 20000 字符，渠道侧官方上限以渠道文档为准，不假设）。

### 13.2 幂等与 UNKNOWN

- 超时、断线、响应解析失败统一进入 UNKNOWN，禁止盲目重发；先查询渠道、只读对账，确认渠道不存在目标后才允许新的重试尝试。
- UNKNOWN 记录“不确定暴露量”并阻止该部分库存再次发布；不可取消或释放不确定库存，须先完成只读对账；对账仍无法确认进入 NEEDS_REVIEW，由用户决定。

### 13.3 库存占用时点与 BLOCKED

- `DRAFT / CONFIRMED / QUEUED` 不占用库存、只显示计划数量。
- `SENDING` 获取同 SKU 执行锁并重新校验；`SUCCEEDED` 写入有效渠道占用；`FAILED / CANCELED` 不产生占用。
- BLOCKED 页明确显示库存计算与缺口：总库存、已确认渠道占用、不确定暴露量、剩余可发布库存、本计划需要、库存缺口。
- 不能直接修改已确认 payload；降低数量必须克隆为新草稿。
- 三个入口：增加总库存（跳转“库存与成本”→建正式流水→手动“重新检查并执行”）；降低发布数量（克隆计划→只改数量→重新确认→原计划取消）；取消本次发布（保留计划和 BLOCKED 记录、不产生占用）。增加库存后不自动恢复执行。

### 13.4 取消边界

- `DRAFT` 可删除；`CONFIRMED / QUEUED / BLOCKED` 可取消并改为 `CANCELED`（保留历史）。
- `SENDING` 不可取消；`UNKNOWN` 不可取消（须先对账）；`SUCCEEDED` 不可取消，只能通过新建“修改库存/价格”或“渠道下架”操作。
- 取消须填原因并进入审计；多 Submission 计划只取消尚未发送部分，计划显示 `PARTIALLY_CANCELED`；取消只阻止未发送请求，不假装撤回已到达渠道的请求。

### 13.5 Worker 执行与失败范围

- Browser/CLI 只创建 SQLite 持久化 Job；由单 Worker 进程执行发布、更新、重提、对账、库存重分配；FastAPI 与 CLI 不直接等待渠道请求。
- SQLite 用原子领取、租约、心跳避免重复执行；首版只运行一个 Worker。
- 失败范围：SKU/Listing 特有错误只停止当前项；账号认证、限流、渠道不可用等全局错误停止该计划全部未发送项；错误范围由适配器确定性分类，无法分类时按全局风险处理。
- 系统不自动重试；被停止项保持 `BLOCKED`，由用户明确继续或取消。

## 14. Mercado / Paris 首版能力

- 首版完整接入 Mercado Libre 与 Paris（商品发布核心闭环）；Walmart、Ripley、Falabella 保留现有独立工具与兼容入口，核心稳定后逐个接入统一 Channel Service。

### 14.1 Paris 首版能力

- Listing Plan、Validate、Publish、Sync、审核状态与时间线、平台商品 ID、Submitted Assets / Platform Assets。
- 拒绝原文、AI 翻译、AI Explain、修复商品、重新 Validate、Resubmit。

### 14.2 Mercado Libre 首版能力

- Listing Plan、Category/Attribute validation（官方 API）、Publish、Update、Sync、Item Status。
- Variation Mapping（Local SKU ↔ Mercado Variation ID）、平台商品 ID、平台图片、平台错误 / Moderation 信息。

### 14.3 渠道字段归属

- 渠道必填字段缺失时先判断归属：通用商品事实（如材质、尺寸、性别）写回“商品属性”并创建新 Product Revision、重新生成 Listing Plan；渠道专属设置（如 `listing_type_id`、渠道类目 ID、配送模式）只写 Listing Plan。
- AI 可解释字段和建议值，但不能把渠道特有 ID 写入 Product；补充通用事实产生新 Revision，并使旧草稿计划过期。
- Mercado/Paris 以正式西班牙语商品数据为基础；渠道发布结果不反写 Product。
- 商品详情可展示该商品涉及的渠道 Listing；Group/跨商品组合未来能力不污染 product-core 商品模型，只在渠道层建立。

## 15. 页面信息架构与交互合同

### 15.1 顶级导航

- 顶级导航：待处理 / 商品 / 商品入库 / 渠道 / 操作记录。
- 前端技术（2026-10-20 用户批准更新）：未迁移页面保留 Jinja + ES Modules，已验收完整流程使用 React + TypeScript + Vite 静态构建，由现有后端提供薄页面壳及 JSON API；同一生产流程同版本只运行一套写逻辑。CSS 按设计令牌、布局、组件拆分；不改变 Application、权限、数据根、Worker 和渠道执行合同，不引入生产 Node 服务。旧版 Git 保留分支在开工时建立；兼容回滚产物与真实浏览器验收在对应生产切换前完成，见 [迁移方案](2026-10-20-react-frontend-migration-design.md)。
- 前端迁移：把超过 1000 行的旧 JS 按页面/功能拆成 ES Modules；逐步迁移现有页面，不做一次性重写。

### 15.2 待处理

- 完全共享队列，无负责人/认领；状态只有 `OPEN / RESOLVED / DISMISSED`。
- 由底层业务状态自动判定解决；阻断性错误不可手工 DISMISSED；风险提示可填原因忽略；并发写入靠乐观锁与幂等。
- 页面按“用户下一步动作”分组：待审核、需要补充、发布失败、结果不确定、状态不一致；可按渠道/商品/严重程度筛选。
- 每条显示商品、Channel Account、严重程度、发生时间、唯一推荐动作。
- 自动事项：AI 审核、缺品类适配器、计划过期、发布失败、UNKNOWN、状态差异、阻断性诊断；同根因合并。
- 点击事项进入对应工作流。

### 15.3 商品列表与商品详情

- 商品列表 v1：桌面端表格，无搜索/筛选/排序/批量；列 = 缩略图、西语名称、Product Key、Product Type、Variant/SKU 数、总库存、渠道状态、问题数、最近更新；点整行进入详情；列表无敏感快捷操作。
- 商品详情：固定商品头部 + 分组侧边导航：

```text
商品：商品资料 / 款式与变体 / 商品属性
图片：素材库 / 详情图 / 主图版本
运营：库存与成本 / 渠道上架
记录：版本记录 / 诊断
```

- “商品资料”默认只读，显式进入编辑，保存前显示变更摘要，确认后一次创建新 Revision。
- “款式与变体”独立成页：结构生命周期与 SKU 查看；“商品属性”只负责事实字段。
- “库存与成本”：总库存/渠道占用/剩余库存、入库/出库/盘点流水、SKU 采购成本历史（不含渠道售价）。
- “渠道上架”：展示相关账号售价摘要与 Listing Plan/Listing 入口；售价主入口在渠道层（Channel Account“渠道售价”页）。
- “版本记录”：Product Revision 列表；回滚以“复制旧快照为新 Revision”执行并记录 `restored_from_revision_id`。
- “诊断”：Doctor 绝对只读，只发现问题、解释影响、给出修复路径；输出问题代码、严重程度、影响对象、当前事实、可能原因、建议修复入口、检查时间；不生成/执行数据修改。

### 15.4 商品入库向导

- 四步：输入资料 → 商品结构 → 商品内容 → 检查并入库（见第 9 章）。

### 15.5 渠道三层页面

- 总览：四个区块（状态摘要 / 渠道账号 / 需要处理 / 最近操作）；每启用账号进入时只做一次轻量实时检查（鉴权、外部账号 ID 与名称、可用性、目标站点、查询时间）；不遍历 Listing、不统计平台全量、不拉订单；账号独立加载互不阻塞，失败显示“实时检查失败”+ 最近成功时间。
- 账号详情：只用本地运营数据（账号信息、Listing Plans、Channel Listings、Submissions、渠道售价、相关待处理）；不逐个实时查 Listing。
- Listing 详情：进入时执行完整实时查询并等待；失败明确显示并给出带时间标记的历史快照。
- Listing 详情以差异表为核心：一致字段折叠、差异置顶；差异通过正式修复流程处理（双向显式操作，见 12.6）；不提供静默改值。

### 15.6 Listing Plan 向导

- 四步：发布目标 → 发布内容 → 售价与库存 → 检查并确认；每步保存草稿并校验；确认后计划不可变并创建 Submission Job。
- 发布目标：Channel Account、SKU 范围、Listing 组合方式完全由用户选择；AI/系统只协助渠道类目搜索候选、解释、必填属性与发布约束；用户确认 `channel_category_id`；AI 不得捏造不存在的类目 ID。
- 发布内容：AI 可生成标题、描述、属性映射、素材建议，全部可人工编辑。
- 售价与库存：只由确定性正式数据与用户操作产生；AI 最多解释缺失、冲突和风险，不产生数值。
- 检查并确认：确定性 Validator 产生 Error/Warning，AI 可解释；只有用户能确认发布。

### 15.7 状态、只读与审计页面

- 商品详情/列表不得被渠道可用性拖慢；渠道实时结果带 `query_status`、查询时间与“实时/历史/失败”语义。
- 操作记录：展示正式写操作与敏感读取审计（Web/CLI 同一合同）。
- 页面权限只决定可执行动作的可见性；后端 Capability 检查是真正边界。

## 16. 部署与数据路径

### 16.1 网络拓扑

- Caddy（Reverse Proxy）监听公网独立端口，默认 `8080`、可配置；实现 Basic Auth 与身份 Header 覆盖。
- FastAPI 只监听 `127.0.0.1`；不对公网开放。
- s-ui 继续独占 80/443；不接管 80/443、不修改 s-ui、不依赖 VPN；443 继续承载既有 VPN 数据连接。
- 公网 HTTP 是用户明确接受的风险，写入安全决策记录（见 5.1）。
- OAuth 回调仍需走既有公网 HTTPS 服务；token 不在公网 HTTP Product Browser 中传递（对齐工作见第 20 章）。

### 16.2 运行态路径与启动一致性

- `COMMERCE_OPS_DATA_ROOT` / `COMMERCE_OPS_SECRETS_ROOT` 是唯一数据入口；Application 通过环境变量接收路径，不硬编码数据位置。
- 本机正式数据位于源码目录兄弟目录；服务器数据/配置/凭证路径见 4.2。
- CLI/FastAPI/Worker 启动时解析同一数据根；不一致即启动失败；测试必须用显式临时数据根。
- 新版本首次启动固定 `MAINTENANCE_READ_ONLY`；服务发现待迁移版本时拒绝业务写入（Doctor/备份等只读维护命令可用）。

### 16.3 备份与恢复命令

- `commerce-ops backup`、`commerce-ops restore`：备份含短暂写入屏障、SQLite 在线备份、文件复制、manifest/SHA-256 与可恢复性检查；恢复只能到新空数据根并完整校验，禁止原地覆盖。
- 旧数据根切换后永不由工具自动删除，立即改为只读历史源；保存迁移报告、源/目标指纹与切换时间；后续清理只能由 Admin 独立命令并再次输入旧数据根完整路径执行。

### 16.4 统一 CLI 面

- 统一命令 `commerce-ops`，子命令覆盖：product / intake / inventory / channel account / channel listing / channel submission / backup / restore / db / doctor / worker / user / system。
- `product-core`、`paris-ops`、`mercado-ops` 旧命令为迁移期兼容壳并提示弃用；`product-ingest` 不是运营入口。

## 17. 迁移与上线门禁

### 17.1 Git 安全基线

- 任何 V2 重构前先在当前多项目根目录初始化 Git 私有 monorepo `commerce-ops-platform`（GitHub 私有仓库）。
- 先建拒绝式 `.gitignore` 与敏感文件扫描门禁；仅纳入源码、测试、设计、部署模板、脱敏示例；创建“V2 重构前源码基线”提交后才开始目录与代码调整；后续按阶段提交。
- 运行态与 secrets 永不入库；Git branch/diff 可用于源码开发审查，但不得作为正式运行态或数据迁移的备份/回滚机制。
- 设计阶段不执行初始化。

### 17.2 旧数据迁移门禁（非破坏式）

- 旧数据保持只读，复制到新的同级数据根，在副本上转换 Files/SQLite 并生成校验报告；人工验收后切换 `COMMERCE_OPS_DATA_ROOT`；失败直接切回旧数据根。
- 迁移若需读取正式运行态以生成清单或 hash，必须先获得用户针对该阶段的明确授权；未授权时只能基于路径规则与空/脱敏测试副本完成设计与验证。
- 强门禁：
  - 源数据全量清单/大小/SHA-256 且迁移后未变；只迁入新的空数据根。
  - 校验 Product/Revision/Style/Variant/SKU/媒体绑定/主图版本关系。
  - SQLite `integrity_check`、外键、唯一约束、账本余额重算。
  - 媒体文件哈希、缺失引用、孤立文件、重复绑定校验。
  - 新旧规范化业务快照逐项比较。
  - 同一源快照重复迁移两次验证确定性/幂等性。
  - 注入中断、磁盘失败、重复执行以验证无半成品。
  - 用迁移副本启动只读 Browser 验收；真实回滚演练。
  - 最终机器报告 + 人工验收清单；任何错误/未解释差异/未知状态禁止切换。
- 旧商品迁移：`product_key`/`variant_key` 原样注册并标记 `legacy_key`；为每个现有可售 Variant 分配 `internal_sku`；路径不安全等异常 key 进入人工迁移清单单独处理。
- 不迁移缓存、临时文件、实验副本和普通日志；secrets 不通过迁移工具复制，须在新 secrets 根单独配置并验证引用。

### 17.3 正式切换与写入开放

- 上线前要求绝对迁移完成：完整迁移全部权威商品数据、媒体关系、SKU 与现有运营关系，不允许边用边迁。
- 任何未迁移实体、未知差异、损坏媒体或校验失败都阻止进入可写状态。
- 全部机器门禁与 Browser 人工验收后，Admin 执行显式 `commerce-ops system enable-writes`；该命令再次核验迁移报告哈希、数据库版本、数据根路径和写锁后生成可审计“允许写入”状态；服务重启不能绕过。
- 切换后旧数据根保持只读历史源；新版完成独立备份及恢复演练前不建议离线归档。

### 17.4 分阶段实施与验收

- 分阶段构建（每阶段只使用测试数据根）：安全基线 → 存储内核 → 商品模型 → Intake/AI → 图片 → 库存成本 → 渠道运营 → 迁移部署。
- 旧系统在整个过程中始终可用且不被写入；最后一次完整迁移验收后整体切换。
- 每阶段须有独立任务合同、临时数据根、自动测试与 Codex 严格验收；未通过不进下一阶段。
- 增量模块化重构：保留已通过验证且符合 V2 合同的确定性内核；新增统一 Application Layer 与组合根、SQLite 实体和 V2 页面；替换冲突旧 UI/状态机/路径逻辑；旧 CLI 仅作兼容壳。
- 每阶段先写失败测试再实现；Codex 审查补丁、越界写入、全量测试与真实浏览器交互。
- 执行链路按 0.3 条：通过 Pi-web 启动 Pi + `deepseek-v4-flash` 隔离 Session；不耦合任务拆解并行，共享接口/同一文件设串行屏障；Luna 在 Codex 调度下承担简单检索、事实核对、批量只读检查和辅助测试，不承担严格验收。

## 18. AI、审计与安全

### 18.1 AI Service 与 Provider

- 统一 `Application → AI Service → Model Provider Port`；禁止业务代码到处直接调用模型。
- Provider：LM Studio Provider 与通用 OpenAI-compatible Remote Provider（配置 `base_url` / `model` / API key / text+vision 能力）；不自动切换、不失败降级。
- 远端 API Key 由 Admin CLI 写入 `COMMERCE_OPS_SECRETS_ROOT`；SQLite 只保存 `credential_ref`。
- 模型任务 Profile 由 Admin 管理：初始 `intake_text / intake_vision / channel_category / channel_content / error_explanation`；每个 Profile 固定 Provider、模型、参数、Prompt 版本、输出 Schema；运营用户不能切换模型。
- Job 与已 Apply 数据冻结当时配置快照。
- 新 Profile 必须跑固定评估集（以现有约 30 个 Case 为首批基线，随真实新品类增量补充），达到任务级阈值后由 Admin 显式激活；不做生产 A/B 或随机分流；准确率、Schema 通过率、耗时分开记录。
- `product-ingest` 也使用统一 AI Service 做远端推理，不单独实现模型客户端、不单独管理 API Key。

### 18.2 AI 能力边界

- 自动执行但只产生 Derived Data：翻译/解释/诊断说明（不修改正式商品）。
- 自动生成 Proposal：商品识别、属性、Variant、文案、媒体分类；Proposal ≠ Product，必须人工 Apply。
- 永远不允许 AI 直接执行：修改采购成本/售价/库存、删除商品/Variant、平台 Publish/Resubmit/Update。
- AI 输入必须由 Application 主动构造（受控文件清单、缩略图、抽取文本、结构化 Schema）；AI 只能返回结构化结果。
- AI 永远拿不到：Paris/Mercado Token、服务器 shell、完整文件系统、生产数据库直接写权限、订单/买家信息。
- 确定性代码优先；AI 只解释确定性校验说明不清的错误，不替代 validator。
- AI 对商品事实的推断：尽量补齐非必填字段，但 GTIN 等标识码、认证、精确测量值、材质比例、价格、成本、库存不得无依据伪造；正式 Product 只保存用户最终 Apply 的西班牙语规范值，推理元数据存于对应最终 AI Run。

### 18.3 原始渠道响应与数据留存

- 永久保存渠道商品发布/更新/状态查询的完整业务响应体（受限安全边界）：完整响应体、HTTP 状态码、响应头白名单、渠道 request ID、时间、内容哈希；写盘前强制移除敏感字段。
- 禁止保存：token、cookie、签名、认证头、客户端密钥；意外出现的订单/买家/个人信息需脱敏或拒绝写入。
- 原始响应存独立受保护审计存储；SQLite 只存索引、哈希与文件引用；仅 Admin 可查看原始响应；原始响应不进 Git、Product Revision、普通导出；永久保留不自动清理；范围仅限商品发布相关 API。
- 渠道请求/响应审计与 Observed Snapshot 分离：Submission 审计长期保留，Snapshot 是可丢弃缓存。

### 18.4 审计

- 记录所有正式写操作与敏感读取（原始渠道响应查看/导出、备份、恢复、凭证状态）；普通浏览不记录；日志只追加。
- 原因分级：普通编辑可选；归档、库存调整、成本修改、接受渠道差异、发布、重提、恢复备份等必须填写/选择原因。
- 审计事件至少含：actor/source/request_id/动作/对象 ID/变更摘要/结果/时间/原因；Web 与 CLI 同一审计合同。
- Worker 事件记录 `actor = system:<job_type>` 与 `triggered_by`。

### 18.5 安全决策记录

- 正式实施文档必须包含：公网 HTTP 风险接受记录、Basic Auth 与身份 Header 信任边界、CSRF 规则、secret 边界、AI 无凭据/无写权限边界、原始响应受限留存边界。
- 凭证：只能由 Admin 通过 CLI 写入/轮换；SQLite 只存 `credential_ref`；Browser 不接触 Secret。
- 生产 API 写入必须保留项目既有环境 gate 与显式确认参数；本设计不授权任何代理执行生产写操作。

## 19. 旧 Task 12 / 13 / 14 归并

- 旧 Task 12/13/14 不能原样执行，按 V2 边界重写并并入分阶段实施。
- Task 12 → V2“库存与成本”页面：实盘数量、入库/出库、成本历史、渠道分配/占用、缩略图。
- Task 13 → 素材库、详情图、不可变主图版本、Product Type 属性与只读诊断；去除旧“激活主图版本 / 重命名已建版本”语义。
- Task 14 → V2 整版验收：Git 安全基线、数据迁移、故障注入、Files/SQLite 一致性、只读上线门禁、全量回归与真实浏览器验收。
- 两旧任务作为 V2 新架构上的页面/能力实施，不补在旧页面结构上。

## 20. 明确延期项

以下内容属“本期不实现 / 后续阶段”，不是缺陷，也不作为待确认问题重复列出：

- 订单、投诉、取消诊断、Insights、Ads 的商品页化（保留渠道项目 CLI 能力）；Ads 模块权限与账号范围授权。
- Walmart、Ripley、Falabella 接入统一 Channel Service；Group/跨商品自定义分组 `CUSTOM_GROUPS`。
- 除 2026-10-04 批准的商品分类机器入口及 2026-10-05 批准的渠道与库存显式机器入口外，通用外部 Agent API 与自主操作仍不在范围内。`commerce-ops ops` 是远程 HTTP 客户端，不是直连 Application 的维护 CLI；服务器认证后以 `source=web`、`actor=machine:<name>` 执行。凭证签发/撤销仍为 Admin-only 维护操作。业务权限、CAS、幂等、维护门禁、审计均与浏览器共用。
- 多租户/账号级数据隔离；供应商资料模块。
- 渠道销售扣减、退货、渠道预占/释放流水类型；订单库存联动。
- 汇率换算、加权成本、利润/会计库存价值、非 CLP 币种。
- 商品列表搜索、筛选、排序、批量操作；移动端；专用 Search Projection。
- 归档商品“历史区”浏览入口的页面规格细节（数据语义已定：归档≠删除、不占默认列表）。
- AI Proposal 多版本比较与恢复；每次调用完整 Run 永久留存；生产 A/B 与自动切换/降级模型。
- 按 Submission 导出与完整性校验工具。
- 按聚合加锁（当前全局写锁，出现真实竞争后再升级）。
- 新增变体维度（length/capacity/pack_quantity 等）必须走正式版本发布并同步升级注册表、校验、UI、导出合同与渠道适配器。
- 源码根目录重命名（先完成 Git 基线、路径解耦、运行态迁移后决定）。
- `mercado-oauth-callback` 与 V2 多 Channel Account 凭证模型对齐：现有独立回调服务继续承担 OAuth code→token 换发；具体改造与部署方案在迁移部署阶段推进，token 不经过公网 HTTP Product Browser。
- 目录导入 CLI 保留为迁移兼容工具（迁移现有商品与复现实验）；V2 新商品统一网页入库；旧命令兼容入口在迁移完成后再决定删除时间。

## 21. 术语表与状态机附录

### 21.1 关键术语

| 术语 | 含义 |
| --- | --- |
| product_key | 本地商品聚合体稳定标识（新商品 Apply 后不可变） |
| variant_key | 商品内变体稳定标识 |
| Style | 款式层级（单款式商品有隐藏 DEFAULT Style） |
| internal_sku | 内部语义 SKU，品类代码 + 品类内序号 + 特征代码，只读、不复用 |
| seller_sku | 渠道侧 SKU，默认等于 internal_sku，可覆盖、首次发布后锁定 |
| sku_basis | SKU 生成依据快照 |
| product_revision / revision_id | 商品完整快照版本 |
| channel_account_key | 渠道卖家身份 |
| listing_plan_id | 渠道发布计划（冻结快照） |
| listing_key | Channel Listing 内部业务身份，不复用 |
| member / listing member | Listing 与 internal_sku 的成员关系（含 seller_sku、external_variant_id） |
| submission_id | 每次业务发布的审计单元 |
| hero_version_id | 主图版本稳定标识 |
| observed_at / query_status | Observed Snapshot 时间与本次查询状态（快照非业务事实） |
| ExecutionContext | actor/source/capabilities/request_id/idempotency_key/triggered_by |

### 21.2 状态机附录

- Submission：`DRAFT → QUEUED → SENDING → SUCCEEDED / FAILED / UNKNOWN`；`UNKNOWN → RECONCILING → SUCCEEDED / FAILED / NEEDS_REVIEW`。
- Listing Plan 草稿：源数据变化 → `STALE`；确认后不可变；确认后价格变化 → `BLOCKED_PRICE_CHANGED`；多 Submission 部分取消 → `PARTIALLY_CANCELED`；被停止项 → `BLOCKED`。
- 主图版本：`DRAFT → READY → ARCHIVED`；READY 不可变，改动克隆新版本。
- 商品生命周期：`ACTIVE / STOPPING / STOPPED / ARCHIVED`。
- 库存重分配：`DRAFT → APPROVED → DECREASING → INCREASING → SUCCEEDED`，分支 `UNKNOWN / FAILED / NEEDS_REVIEW`。
- 待处理：`OPEN / RESOLVED / DISMISSED`（阻断性错误不可 DISMISSED）。

### 21.3 本文档自检

- 已核对章节完整性：版本范围与非目标、组件关系、模块边界、数据根与 Git 边界、认证授权、Application/Mutation/Revision、Product-Style-Variant-SKU 与语义 SKU、Product Type 字段系统、入库 AI Proposal/Review/Apply、媒体/Gallery/详情图/主图版本、库存与采购成本、Channel Account/Price/Listing Plan/Member/Submission/Observed Snapshot、发布冻结/幂等/UNKNOWN/取消/库存占用、Mercado/Paris 首版能力、页面信息架构、部署与数据路径、迁移门禁、AI/审计与安全、旧 Task 12/13/14 归并、明确延期项。
- 关键术语与英文代码与既有决策原文一致；早期候选与最终结论冲突处一律采用最终结论。
- 本文档仅整理已确认决策；未经 Codex 主代理严格验收，不得视为任务最终完成。

2026-10-08 受控扩展：用户批准先交付独立广告查询与导出模块，并增加 Ads 专用账号授权及观测快照；仅查询现有美客多广告，沿用统一 SQLite/凭证根、Application 入口与维护门禁。原第 20 章 Ads 延期项的查询、导出及账号授权部分由本次方案替代，付费写入仍未开放。

## 2026-10-09 受控扩展：销售查询

用户批准独立销售模块，原排除订单的条款仅对本节明确能力作例外：以最小投影保存本账号订单和包裹业务字段，供 Editor 及以上查询/脱敏导出和显式 PDF 面单下载；无买家资料持久化、无 AI、无库存联动或渠道写操作。机器仅显式 scope 与账号授权的查询/导出，不含面单。实现及门禁见 [销售方案](2026-10-09-sales-v1.md)，原数据根、包边界与安全门禁不变。

## 2026-10-09 销售完整归档与库存联动授权补充

用户批准保存实际 API 返回的完整订单与物流信息（包括个人信息）及历史版本，并授权历史订单和后续销售自动安全扣库；用户确认当前库存未扣过历史订单。此补充替代销售只读首版中“不保存买家信息、不联动库存”的范围限制，不改变既有账号权限、机器凭证、数据根或生产门禁。实现与验收边界见 [方案](2026-10-09-sales-history-inventory.md)。未完成验收前不得声称正式扣库已启用。


## 2026-12-08 渠道库存优先

用户批准商品详情直接按款式、颜色、尺码并列各店铺实时可售库存，明确保存后由应用完成校验、提交及回读，不要求额外预览确认。新发布不再受本地余额限制或新增本地占用；旧冻结计划及 UNKNOWN 保留原策略。停止新本地数量维护与分配，保留历史只读、旧未决任务对账、采购成本与订单成本快照。授权、账号、CAS、幂等、审计和生产门禁不变。实施与兼容边界见 [方案](2026-12-08-channel-stock-primary.md)。
