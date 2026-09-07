# Commerce Ops Platform V2 分阶段实施计划

> 权威依据：`plans/2026-09-02-commerce-ops-platform-v2-design.md`。
>
> 本计划负责实施顺序、任务边界和验收门禁，不改变权威设计。与 V2 冲突的旧 Pi 计划及旧 Task 12/13/14 执行说明由本计划覆盖，但历史文件保留供审计。
>
> 执行原则：Pi-web 启动的 Pi + `deepseek-v4-flash` 隔离 Session 负责边界明确的实现；Luna 只做简单只读核对和辅助测试；Codex 负责合同、风险、补丁审查、浏览器验证和最终验收。当前 Pi 并发上限为 10；可解耦任务按互斥写集直接并行，同一合同、migration、schema、模板或兼容入口设置串行屏障。
>
> 全局进度：以 `plans/evidence/v2-global-progress.md` 为唯一进度台账。只有 Codex 严格验收并合入主线的子项才计为完成，Pi Session 显示完成不等于项目完成。

## 1. 总体路线

### 1.1 八阶段

| 阶段 | 模块 | 核心结果 | 累计完成参考 |
| --- | --- | --- | --- |
| 0 | Git 与安全基线 | 建立可审计源码基线，不让运行态进入 Git | 8% |
| 1 | 平台内核 | 统一数据根、Application/Mutation/Revision、Files+SQLite | 22% |
| 2 | 商品模型 | Product/Style/Variant/SKU/Product Type 与迁移器 | 36% |
| 3 | 商品入库 | Web 随机投递、远端 AI Proposal/Review/Apply | 50% |
| 4 | 图片管理 | Gallery、Variant 详情图、不可变主图版本 | 62% |
| 5 | 库存与成本 | 总库存、采购成本、渠道分配和缩略图 UI | 72% |
| 6 | 渠道运营 | Channel Account、售价、计划、提交、快照、双渠道适配 | 90% |
| 7 | 上线验收 | 部署、全量迁移、只读切换、故障注入、整版验收 | 100% |

阶段百分比只表示已通过 Codex 阶段门禁的能力，不按代码量估算。任何阶段未通过，不累计为完成。

### 1.2 目标源码形态

新增顶层 `commerce-ops/` 作为模块化单体的组合根，而不是新增独立服务：

```text
commerce-ops/
  pyproject.toml
  src/commerce_ops/
    application/     # Use Case、DTO、ExecutionContext、Capabilities
    infrastructure/  # SQLite、Files、journal、锁、审计、配置
    web/             # FastAPI Composition Root、API、Jinja 页面
    cli/             # 统一 commerce-ops 命令
    worker/          # Job 执行器
    adapters/        # 仅放跨包装配，不复制渠道规则
  tests/

product-core/        # 商品领域权威与可复用确定性内核
product-ingest/      # 入库扫描/媒体处理/manifest 内部模块
mercado-ops/         # Mercado Libre Channel Adapter 与兼容 CLI
paris-ops/           # Paris Channel Adapter 与兼容 CLI
mercado-oauth-callback/ # 独立 HTTPS OAuth 回调服务
```

`commerce-ops` 直接导入各包，不通过 shell 调旧 CLI。旧 `product-core`、`mercado-ops`、`paris-ops` 命令只做迁移期兼容壳，转调相同 Application Handler。现有 `product_core_app` 页面按能力迁移，不进行一次性重写。

### 1.3 固定安全边界

- 所有开发和自动测试显式设置临时 `COMMERCE_OPS_DATA_ROOT` 与 `COMMERCE_OPS_SECRETS_ROOT`。
- 未经用户对具体阶段再次明确授权，不读取、复制、哈希或修改正式 `workspace/state`、secrets、凭证、订单、买家、生产日志和原始媒体。
- 不执行生产 API 写入；渠道写测试只使用 fake server/recorded sanitized fixture。
- AI 不生成或修改价格、库存、成本、发布决定；发布目标中只有类目允许 AI/系统参与建议。
- 新系统始终以 `MAINTENANCE_READ_ONLY` 首次启动；Stage 7 全部门禁通过后才允许 Admin 显式 `commerce-ops system enable-writes`。

## 2. 执行与验收制度

### 2.1 任务合同

每个实现任务开始前由 Codex 写明：任务编号、目标、依赖、允许写入路径、禁止路径、测试命令、验收标准、回滚方式。共享合同先串行冻结；只有写集互斥的任务才能并行。

执行档位：

- `deepseek_flash_low`：机械迁移、格式化、简单测试、固定模式文档同步。
- `deepseek_flash_medium`：普通领域实现、Repository/API/CLI、定向调试。
- `deepseek_flash_high`：锁/journal/崩溃恢复、迁移器、Submission 状态机等边界明确但复杂的实现。
- Luna：只读清单、事实核对、辅助执行测试；不修改源码，不给最终通过结论。
- Codex：冻结接口、调度、复杂 Debug、越界检查、全量回归、浏览器验收和阶段签字。

### 2.2 测试顺序

每个任务遵循：先新增失败测试并记录失败原因 → 最小实现 → 定向测试 → 包全量测试 → 跨模块合同测试 → Codex 审查。新增命令尚不存在时，计划中的命令标注“实现后”。

通用验收还必须覆盖：

- 路径穿越、符号链接逃逸、错误数据根、敏感路径拒绝。
- 重复请求幂等、并发写、进程中断、磁盘/SQLite 失败、恢复后无半成品。
- API/CLI 错误码稳定，旧兼容命令无静默语义变化。
- Web 写操作的 CSRF、Origin/Host、Capability 校验。
- 所有 Web 能力使用真实浏览器点击、输入、上传、拖拽、刷新后持久化验证；HTML 字符串断言只能作为低层测试。

### 2.3 阶段汇报模板

```text
阶段 N/8｜总体进度 X%｜当前模块：<名称>
全景：<该模块在 Browser/Application/Domain/Adapter/Storage 中的位置>
影响：<用户流程和上下游>
完成：<本轮通过验收的能力>
现状：<可用、只读、部分可用或被门禁阻断>
验证：<定向/全量/浏览器结果与退出码>
风险：<真实风险或“无新增阻断”>
下一步：<下一个任务及前置条件>
```

## 3. Stage 0：Git 与安全基线

### 3.1 目标与全景

在改动业务代码前建立私有 monorepo 的安全边界和可复现源码基线。此阶段只处理版本管理、安全扫描、项目说明和测试基线，不接触业务运行态。

### 3.2 串行合同任务

**S0-01 冻结跟踪规则（Pi + DeepSeek；档位按根 AGENTS.md）**

- 写入：根 `.gitignore`、`.gitattributes`、`scripts/security/git_boundary.py`、`scripts/security/tests/test_git_boundary.py`。
- 规则：排除任意 `workspace/`、state、secrets、`.env*`（仅显式脱敏 example 可白名单）、数据库、媒体、日志、缓存、备份、exports、experiments、agent-runs、`.venv`、`.superpowers`、系统文件和构建产物。
- 扫描器提供“预计跟踪文件”清单、路径规则校验、符号链接目标检查、文件大小/扩展名检查和源码候选敏感模式检查；不得打开被排除文件。
- 测试先构造临时目录中的安全/危险 fixture，证明 fail-closed。

**S0-02 项目说明统一（DeepSeek low）**

- 依赖：S0-01 规则冻结。
- 写入：根 `README.md`（新增）、根 `AGENTS.md`、`product-core/AGENTS.md`、`product-ingest/AGENTS.md`、`mercado-ops/AGENTS.md`、`paris-ops/AGENTS.md`。
- 旧 `Agent.md` 暂保留兼容提示，不删除历史内容；新说明明确 V2 数据根、组合根、包边界、生产写门禁和测试方式。
- 禁止把 secrets/state 示例值写进文档。

**S0-03 运行版本兼容评估（DeepSeek low，只改报告）**

- 写入：`plans/evidence/v2-stage-0-runtime-baseline.md`。
- 分别记录 product-core 3.12、product-ingest 3.10、Mercado 3.10、Paris 3.11 的现有测试命令和结果；评估统一平台运行时采用 3.12 的代码兼容性，不在本任务升级依赖。

### 3.3 Git 初始化屏障

Codex 按顺序验证：临时 fixture 测试通过 → 预计跟踪清单不含禁止路径/大媒体/凭据候选 → 所有现有项目测试通过 → 用户已授权的源文件范围明确。之后才执行 `git init -b main` 和首次“V2 重构前源码基线”提交。

创建 GitHub 私有仓库、登录 `gh`、添加远端或启用 main 保护属于外部状态操作，必须在执行时获得用户授权并确认账号/仓库目标；本地 Git 初始化不等于远端已创建。

### 3.4 验收与回滚

- 实现后：`python -m unittest discover -s scripts/security/tests -v`。
- 现有各项目全量测试全部通过；只报告 warning，不掩盖 failure。
- `git_boundary.py preview` 输出为可审计清单；危险 fixture 必须非零退出。
- 初始化前回滚为删除本阶段新增源码文件；初始化后源码回退可用 Git，但正式数据从未由 Git 接管。
- Barrier：根 Git 工作树干净、首个基线提交存在、禁止路径均未跟踪；未满足不得进入 Stage 1。

## 4. Stage 1：统一平台内核

### 4.1 目标与冻结合同

先建立所有入口共用的 Application Layer 和 Files+SQLite 写入协议。冻结 `ExecutionContext`、Capability、错误模型、Repository Port、Mutation Journal 状态、Revision 元数据和数据根布局后，才允许并行实现。

**S1-01 平台骨架与合同（DeepSeek high，串行）**

- 写入：`commerce-ops/pyproject.toml`、`commerce-ops/src/commerce_ops/application/contracts/`、`commerce-ops/src/commerce_ops/config.py`、合同测试。
- 冻结 Python 运行版本；默认评估 3.12，只有四包导入与测试通过后采用。
- 定义稳定 DTO，不把 Domain Model 直接序列化到 Web。

冻结后并行泳道：

**S1-02 SQLite Repository（Pi + DeepSeek；档位按根 AGENTS.md）**

- 写入：`commerce-ops/src/commerce_ops/infrastructure/sqlite/` 及对应 tests。
- 负责 schema_version、迁移记录、Revision 元数据、审计索引和事务助手；启用外键、唯一约束和 integrity check。

**S1-03 Files Repository 与数据根（Pi + DeepSeek；档位按根 AGENTS.md）**

- 写入：`commerce-ops/src/commerce_ops/infrastructure/files/`、`.../paths.py` 及对应 tests。
- 统一解析两个环境变量；真实路径必须位于允许根内；原子临时文件+fsync+rename；拒绝符号链接逃逸。

**S1-04 Mutation、锁与 journal**

- S1-04A Mutation 合同与故障决策（Pi high）：纯 Application DTO/Protocol/决策函数，不做 IO。
- S1-04B 全局写锁（Pi medium）：跨进程文件锁、等待时间、异常释放；耗时工作不得持锁。
- S1-04C 正常提交执行器（Pi high）：依赖 A/B/S1-02/S1-03，固定顺序为锁定、重校验、pending journal、stage/promote、Revision/Audit、completed。
- S1-04D 启动恢复（Pi high）：对 pending journal 做确定性恢复；无法证明完成或安全重试时进入 `needs_review`。
- S1-04E 集成与故障矩阵（Pi high）：覆盖幂等、并发、文件/SQLite/journal 各中断点以及旧完整或新完整不变量。

**S1-05 审计与维护只读门禁**

- S1-05A 审计与系统状态存储基础（Pi medium）：冻结 DTO/Port，新增单一 migration 与 SQLite Repository；该任务独占 migration/schema 写集。
- S1-05B 维护只读门禁（Pi medium）：默认且持久 `MAINTENANCE_READ_ONLY`，所有写 Use Case fail-closed；只读 Doctor/备份能力走显式 allowlist。
- S1-05C Stage 1 集成与 Barrier（Pi high）：接通审计、门禁和 Mutation；执行全故障矩阵、跨项目回归和安全扫描。

S1-04A、S1-04B、S1-05A 在 S1-02/S1-03 通过后可并行；S1-04C/S1-04D/S1-05B 必须在前置项合入后开始；S1-04E/S1-05C 为末轮集成屏障。详细合同见 `plans/2026-09-03-v2-stage-1-mutation-audit-implementation.md`。

### 4.2 验收

- 实现后：`uv run --project commerce-ops pytest -q`；并运行 product-core app/tool 全量回归。
- 跨模块测试：Web/CLI/Worker 对同一 Use Case 产生相同校验、Revision、Audit。
- 故障注入覆盖文件写前后、SQLite commit 前后、journal 完成前中断；恢复后只能是旧完整状态或新完整状态。
- 并发重复 idempotency key 只产生一次业务变更。
- 回滚：停用新组合根并回到旧入口；测试数据根可整体丢弃，不修改旧数据。
- Barrier：内核故障矩阵全绿且只读门禁不可绕过。

## 5. Stage 2：商品模型与迁移器

### 5.1 目标与冻结合同

建立 Product→Style→Variant→SKU、Product Type 字段系统、Revision 快照和生命周期。先冻结 schema、四态字段值、语义 SKU、媒体引用和迁移映射报告格式。

**S2-01 领域模型与 Product Type Registry（DeepSeek high，串行）**

- 写入：`product-core/tool-src/src/core/v2/`、`product-core/tool-src/src/core/product_types/`、对应 tests/fixtures。
- 复用现有 normalize/title/detail/catalog 内核，通过 Adapter 接入；不直接破坏旧模型。

冻结后并行：

**S2-02 SKU Registry（Pi + DeepSeek；档位按根 AGENTS.md）**

- 写入：`commerce-ops/src/commerce_ops/application/product/`、SQLite SKU repository、tests。
- 首次 Apply 原子生成，只读、不复用；并发唯一约束与全局短写锁。

**S2-03 Product Repository Adapter（Pi + DeepSeek；档位按根 AGENTS.md）**

- 写入：`commerce-ops/src/commerce_ops/adapters/product_core/`、`product-core/tool-src/src/runtime/v2_product_store.py`、tests。
- 保持 product.json/media 为商品内容权威，Revision 保存完整 JSON+blob manifest。

**S2-04 非破坏迁移器（DeepSeek high）**

- 写入：`commerce-ops/src/commerce_ops/application/migration/product_v1/`、CLI dry-run 命令、tests。
- 只接受显式源根和新的空目标根；旧 key 原样注册；异常进入报告；重复迁移结果一致。
- 本阶段只在合成/脱敏 fixture 上运行，不读取正式数据。

### 5.2 验收

- 每类 Adapter 的必填、类型、枚举、单位、四态和媒体门槛测试齐全。
- 属性变化生成新 Revision；渠道字段不能写入 Product；正式对象只能归档。
- 迁移器验证源不变 hash、确定性、幂等、路径越权、坏 JSON、缺媒体、进程中断。
- 回滚：V2 schema/目标根可丢弃，旧 store 未修改。
- Barrier：合成旧商品全量往返无未解释差异。

## 6. Stage 3：Web 商品入库与远端 AI

### 6.1 目标与冻结合同

用户在网页输入自然语言并上传随机文件；确定性 ingest 建内部 manifest，远端 AI 只生成可审核 Proposal；用户全局 Apply 后一次原子入库。冻结 Intake Session、AI Run、Proposal、字段证据、置信度、Warning/Error 与 Apply DTO。

**S3-01 product-ingest 包装化（Pi + DeepSeek；档位按根 AGENTS.md）**

- 写入：`product-ingest/src/product_ingest/`、其 `pyproject.toml`、tests；保留旧脚本兼容入口。
- 复用 raw/media/manifest 逻辑，移除业务层 shell 调用；输入先复制到临时隔离区并做路径、类型、尺寸和最小边 800px 校验。

**S3-02 AI Provider/Profile（Pi + DeepSeek；档位按根 AGENTS.md）**

- 写入：`commerce-ops/src/commerce_ops/application/ai/`、`.../infrastructure/ai/`、tests。
- 支持 LM Studio 与 OpenAI-compatible Remote；不自动重试、不切备用模型、不降级；Schema 不合法保留原稿并明确失败。
- API key 只由 credential_ref 解析，模型无文件、shell、平台凭据或写权限。

**S3-03 Proposal/Review/Apply（DeepSeek high）**

- 写入：`commerce-ops/src/commerce_ops/application/intake/`、Repository、tests。
- 支持用户创建/重命名/删除 Style/Variant、移动素材、人工编辑任意建议字段、更换 Product Type 后强制重生成。
- Apply 使用 source_revision_id、幂等键、Warning 确认；AI Run 与正式西语值按设计分别留存。

**S3-04 Web/API（Pi + DeepSeek；档位按根 AGENTS.md）**

- 写入：`commerce-ops/src/commerce_ops/web/api/intake.py`、`.../web/pages/intake.py`、templates/static、tests。
- 中文界面明确显示“AI 处理中”；字段主值为西班牙语，旁列中文解释、依据、置信度和警告。

### 6.2 验收

- 固定评估集至少覆盖文本、视觉、混乱文件、错误品类、模型超时/慢响应、非法 JSON；耗时与质量分开记录。
- AI 试图输出 price/stock/cost/publish decision 时确定性过滤并记录警告。
- Apply 前缺 Adapter、缺必填事实、媒体不合格均阻断；低置信度本身不阻断。
- 真实浏览器完成上传、生成、人工改字段/变体、全局 Apply、刷新后查看正式商品。
- 回滚：关闭 intake 路由/Worker；Proposal 临时区可清理，已 Apply 的 Revision 不原地删除。
- Barrier：端到端入库在临时数据根重复运行无重复 Product/SKU。

## 7. Stage 4：图片管理（旧 Task 13）

### 7.1 目标与合同

Gallery 只浏览素材；详情图和主图版本分别编辑。每个 Variant 有独立有序详情图；一个命名主图版本覆盖商品全量活动 Variant，每 Variant 恰好一张主图；READY 后不可变。

**S4-01 媒体领域收敛（DeepSeek high，串行）**

- 写入：`product-core/tool-src/src/core/media_control/`、Product V2 adapter、tests。
- 迁移复用现有 content-addressed storage、hero version set、doctor；冻结 Asset/Binding/HeroVersion 状态和错误码。

冻结后并行：

**S4-02 媒体 Application/API（Pi + DeepSeek；档位按根 AGENTS.md）**

- 写入：`commerce-ops/src/commerce_ops/application/media/`、`.../web/api/media.py`、tests。
- 支持详情图拖拽排序、选文件后立即替换、同一媒体复用、“应用到全部 Variant”、Draft 克隆与归档警告。

**S4-03 中文图片管理页（Pi + DeepSeek；档位按根 AGENTS.md）**

- 写入：`commerce-ops/src/commerce_ops/web/pages/media.py`、templates/static、浏览器 fixture。
- 页面严格分块：商品摘要/缩略图、Gallery、详情图、主图版本、诊断；图片本体和顶部手柄均可拖拽。

### 7.2 验收

- Variant 必须有一张主图和至少一张详情图；方向与最小边规则在录入阶段校验。
- 拖拽覆盖短拖、快速松手、跨卡片、刷新持久化、失败回滚；不得依赖透明拖影“到位”。
- READY 修改只能克隆；归档版本可发布但必须警示。
- 真实浏览器连续拖拽与替换验收；API 幂等、并发 revision conflict、路径越权测试通过。
- Barrier：旧 Task 13 能力在新页面完整可用且旧媒体不变量全绿。

## 8. Stage 5：总库存、采购成本与渠道分配（旧 Task 12）

### 8.1 目标与合同

建立 SKU 级总库存流水、采购成本历史和 Channel Account 分配/占用；售价不在商品层。冻结 Inventory Ledger、Cost Record、Allocation、Transfer Saga 与余额不变量。

**S5-01 库存/成本领域（DeepSeek high，串行）**

- 写入：`commerce-ops/src/commerce_ops/application/inventory/`、SQLite repository、tests。
- 适配复用 `product-core/tool-src/src/core/inventory/`，SQLite 流水成为新权威；CLP 整数、成本 NULL 语义、不可覆盖历史。

冻结后并行：

**S5-02 渠道分配与错误重分配（DeepSeek high）**

- 写入：`.../application/inventory/allocation.py`、tests。
- 允许第一店铺误占全部库存后，由用户创建重分配：先减后增、共享操作号、可对账、UNKNOWN/NEEDS_REVIEW，不允许凭空增加总量。

**S5-03 API/UI（Pi + DeepSeek；档位按根 AGENTS.md）**

- 写入：`.../web/api/inventory.py`、pages/templates/static、tests。
- 中文“库存与成本”页按 SKU 展示图片缩略图、总量、可分配、各账号分配/占用、成本历史；BLOCKED 时显示剩余库存和修复入口。

### 8.2 验收

- 任意流水后余额重算一致；并发不得超分配；负数、非整数 CLP、跨 SKU 错配被拒绝。
- 故障注入验证成对重分类和渠道重分配无静默半完成。
- 真实浏览器验证缩略图、录入、调整、历史、错误重分配和 BLOCKED 提示。
- 回滚：关闭新写入口；只追加流水不做反向删除，纠错使用补偿流水。
- Barrier：旧 Task 12 在 V2 数据模型上完成，库存不变量全绿。

## 9. Stage 6：渠道运营与 Mercado/Paris 适配

### 9.1 目标与冻结合同

统一多个 Channel Account、账号售价、Listing Plan/Member、Submission/Job 与 Observed Snapshot。先冻结 Channel Port、错误分类、状态机、payload hash、平台 gate 和响应脱敏合同。

**S6-01 Channel Application 合同（DeepSeek high，串行）**

- 写入：`commerce-ops/src/commerce_ops/application/channel/`、DTO/状态机/合同测试。
- Listing Plan 单 Product；用户决定组合；price/stock/publish 决定只来自确定性数据与用户操作；AI 只可建议类目和内容。

冻结后并行：

**S6-02 Mercado Adapter（DeepSeek high）**

- 写入：`mercado-ops/tool-src/src/mercado_ops/adapters/v2/`、tests；复用现有 client/category/title/publish 实现。
- 把历史上架失败人工整理为确定性校验和 fixtures：属性、尺码表、图片上限、warranty、变体图片、发布后实际值等。

**S6-03 Paris Adapter（DeepSeek high）**

- 写入：`paris-ops/tool-src/src/paris_ops/adapters/v2/`、tests；复用 public_api/pim_bff/registry/catalog/media/stock。
- 固化已知创建后库存短暂不可见、补图链和 pending/DISABLED 审核态。

**S6-04 Repository/Worker（DeepSeek high）**

- 写入：`commerce-ops/src/commerce_ops/infrastructure/channel/`、`.../worker/`、tests。
- 创建 pending Submission 后异步调用；每 SKU 串行；不自动重试；网络不确定写入 `UNKNOWN`，必须查询平台对账后再决定。
- 保存脱敏完整响应、白名单 header、request id、时间和 hash；原始响应受 Admin 限制。

**S6-05 渠道页面（Pi + DeepSeek；档位按根 AGENTS.md）**

- 写入：`.../web/api/channel.py`、pages/templates/static、tests。
- 总览只做轻量账号检查；账号页读本地数据；单 Listing 详情进入时实时查询一次。失败时明确标注“本次查询失败”，展示历史 snapshot 时间而不伪装为实时。

### 9.2 验收

- Viewer 可看不可发布；Editor 可编辑不可 Publish/Resubmit；Publisher/Admin 才能触发生产动作。
- 发布/更新必须环境 gate+显式确认+冻结 payload hash；价格变化使计划 BLOCKED；库存不足显示剩余量。
- fake server 覆盖成功、4xx、5xx、超时、连接断开、响应丢失、重复点击、取消各状态；UNKNOWN 不得自动重发。
- Mercado/Paris 全量测试和跨适配器合同测试通过；不调用真实生产写 API。
- 真实浏览器验证账号总览、售价、计划、确认、Job 运行提示、失败/UNKNOWN、snapshot 失败回退。
- 回滚：停 Worker 和新渠道入口；已冻结计划/Submission 保留审计，不删除。
- Barrier：两渠道同一 Channel Port 合同通过，旧兼容 CLI 无非预期破坏。

## 10. Stage 7：部署、全量迁移与整版验收（旧 Task 14）

### 10.1 目标

在独立副本完成全部正式数据迁移与恢复演练，以只读模式部署和人工验收，所有差异为零后才开放写入。

**S7-01 部署包（Pi + DeepSeek；档位按根 AGENTS.md）**

- 写入：`deploy/commerce-ops/`、`commerce-ops/src/commerce_ops/cli/`、部署 tests/docs。
- systemd 使用专用用户；FastAPI 仅监听 127.0.0.1；Caddy 监听可配置公网 HTTP 独立端口（默认 8080），Basic Auth 后覆盖身份 Header；不修改 s-ui 80/443。
- OAuth callback 保持独立 HTTPS 服务，token 不经 Product Browser。

**S7-02 备份/恢复与统一迁移（DeepSeek high）**

- 写入：`commerce-ops/src/commerce_ops/application/backup/`、`.../migration/`、CLI、tests。
- 备份含写屏障、SQLite online backup、文件 manifest/hash 和自动恢复校验；恢复只到新空根。
- 正式迁移前由 Codex单独请求用户授权读取正式运行态；未授权时只可继续用脱敏副本演练。

**S7-03 安全与故障验收（DeepSeek high 实现测试，Codex执行验收）**

- 写入：`commerce-ops/tests/acceptance/`、安全决策记录、运行手册。
- 覆盖认证 Header 伪造、CSRF、角色越权、路径逃逸、凭证隔离、日志脱敏、崩溃恢复、重复迁移和回滚。

**S7-04 正式只读切换（Codex 调度，用户授权）**

- 源数据全量清单/大小/hash；复制到新空数据根；迁移两次比对确定性；SQLite integrity/外键/唯一约束；媒体引用；规范化业务快照逐项比较。
- 用迁移副本启动 `MAINTENANCE_READ_ONLY` Browser，完成全页面人工验收和真实回滚演练。
- 任何错误、未解释差异、未知状态、损坏媒体都阻止切换。

**S7-05 开放写入（Admin 人工动作）**

- 只有机器报告与人工验收都通过，Admin 才执行 `commerce-ops system enable-writes`。
- 命令再次核验报告 hash、数据库版本、数据根、锁和审计状态；服务重启不得绕过。
- 旧数据根保持只读；新版独立备份与恢复演练完成前不离线归档。

### 10.2 最终验收矩阵

| 维度 | 必须证明 |
| --- | --- |
| Git | 禁止路径零跟踪；源码基线可复现；远端为私有仓库 |
| 数据 | 源 hash 不变；全量实体/关系迁移；零未解释差异 |
| 一致性 | Files/SQLite/journal 在故障与并发下无半状态 |
| 商品 | Product Type、Revision、SKU、生命周期不变量 |
| AI | Schema、证据、人工审核；禁止决定价格/库存/成本/发布 |
| 图片 | Gallery/详情图/主图版本及拖拽替换真实可用 |
| 库存 | 流水守恒、成本历史、渠道分配与错误重分配 |
| 渠道 | 双 Adapter、冻结计划、显式发布、UNKNOWN 对账 |
| 安全 | Basic Auth 信任边界、CSRF、Capability、secret 隔离 |
| 部署 | 公网 HTTP 风险记录；s-ui 80/443 不受影响；OAuth 独立 HTTPS |
| 兼容 | 旧三 CLI 壳与关键既有测试通过 |
| Web | 桌面浏览器完整主路径、错误路径、刷新持久化验收 |
| 回滚 | 数据根切回、恢复到新空根、旧根只读均演练成功 |

Stage 7 Barrier 即 V2 最终验收：任何一项不通过，不执行 `enable-writes`，系统继续只读。

## 11. 关键路径与并行泳道

关键路径：S0 安全基线 → S1 合同/Mutation → S2 商品身份/迁移 → S3 Apply → S4 媒体门槛 → S5 库存 → S6 发布计划/Submission → S7 全量迁移/只读验收/开放写入。

允许并行的典型泳道：

- 合同冻结后，SQLite 与 Files Repository 可并行；Mutation 集成必须等待两者。
- Product Type、SKU Repository、Product Adapter 可在共同 schema 冻结后并行。
- Intake AI Provider 与确定性 ingest 可并行；Proposal Apply 集成后置。
- 媒体 API 与 UI 仅在媒体状态合同冻结后并行，写集必须分为 Python 与 template/static。
- 库存核心与 UI 不并行起步；核心冻结后 API/UI 可与渠道分配测试并行。
- Mercado 与 Paris Adapter 在 Channel Port 冻结后并行；Worker/Submission 集成为共享屏障。
- 部署包、验收测试和迁移器可在接口冻结后并行；正式数据迁移只能串行且需用户授权。

禁止并行：同一合同文件、同一 migration version、同一 schema、同一模板或同一兼容入口的多个写任务。每轮并行结束必须先由 Codex 合并验收，再启动依赖任务。

## 12. 立即下一步

Stage 0 至 Stage 6 已通过 Codex 严格验收，累计 Stage Gate 能力进度为 87.5%（7/8 阶段通过 Barrier）；顶层子项 34/39。Stage 6（渠道运营与 Mercado/Paris 适配）Barrier 已通过，验收证据见 `plans/evidence/v2-global-progress.md` §8：平台全量 `5782 passed / 1 skipped / 2 warnings`、安全测试 `49 passed`，既有 Mercado `250 passed`、Paris `310 passed`、跨 Adapter bridge `33 passed` 证据可复用（唯一 skip 是同进程内已导入 infrastructure/web/cli 的既有导入顺序用例，非渠道缺口）；真实浏览器在临时数据根 + 真实 SQLite/Application/Worker + fake 外部 Adapter 下完成成功确认 Job、刷新持久化、库存不足即时阻断、失败/未知/阻断记录、无 external_listing_id 失败发布的本地信息展示、历史 snapshot 语义、Viewer/Editor/Publisher 权限（fixture 不称“生产动作”）与 Editor CLP 售价持久化，未发生任何生产渠道写入。浏览器验收发现并修复的四类问题（05G 无外部 ID、05H 整数请求体 400、05I 加载提示与 checks_failed 即时反馈、05J 确认成功状态同步，因共享写集按顺序收口共 4 个 Session）均已修复并验收；最终平台全量 `5782 passed / 1 skipped` 无失败。当前进入 Stage 7 上线、迁移与整版验收（S7-01 部署包为首项，`0/5`，未开始）。生产数据全量迁移、Admin `enable-writes` 与生产渠道写仍属 Stage 7、受生产写门禁约束，尚未执行。AI 仍不得直接修改正式商品、成本、价格、库存或发布决定。
