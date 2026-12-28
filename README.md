# Commerce Ops Platform

平台内 ML 请求统一使用 [API 用量及调度](plans/2026-12-28-api-usage.md)。计量和调度文件共用平台数据根，按同一版本备份与验证。

> 面向开发者的根项目说明（中文）。
>
> 权威依据：
> - `plans/2026-09-02-commerce-ops-platform-v2-design.md`（V2 权威设计合同）
> - `plans/2026-09-02-commerce-ops-platform-v2-implementation.md`（V2 分阶段实施计划）
>
> 代理与协作边界见同目录 `AGENTS.md`（新标准入口）；历史 `Agent.md` 仅用于兼容尚未迁移的旧线程。

## 1. 定位

本仓库将作为 **commerce-ops-platform** 私有 monorepo（GitHub 私有仓库名 `commerce-ops-platform`）。

- **本地目录名暂仍是 `mercado-ops`**：源码目录重命名被推迟到“Git 基线建立 → 数据根路径解耦 → 正式运行态迁移完成”之后。
- 本目录当前是多项目工作区；V2 把 product-core 从本地单人工具升级为 ≤5 人使用的内部商品运营平台，并收敛为一个渐进式**模块化单体**（不采用独立服务、microservice、PostgreSQL/Redis/Kafka）。
- Git 根位于本文件所在目录（AGENTS.md 所在目录）。**Git 初始化仍受 Stage 0 门禁约束**，未通过预计跟踪清单与安全基线验收前不执行 `git init`。

> 本文件是开发者读的项目说明，不是架构合同，也不替代 `AGENTS.md` 的协作规则与 `plans/` 下的权威设计/实施文档。

## 2. 目录与包职责

| 顶层目录 | 职责 | V2 中的角色 |
| --- | --- | --- |
| `commerce-ops/` | 平台组合根（组合根模块化单体）：Application / Infrastructure / Web / CLI / Worker / Adapters 与测试 | 统一入口，直接导入各包，不经 shell 调旧 CLI |
| `product-core/` | 商品主数据与 Product Browser 领域 | Product/Style/Variant/SKU、Product Revision、Proposal、Product Type 字段系统等渠道无关权威领域 |
| `product-ingest/` | 商品入库（网页自然语言 + 随机图片 → 远端模型 Proposal → 人工结构/内容审核 → 内部严格归一结构 → Apply） | 单体内独立入库模块：V2 用户主入口为网页投递 + AI Proposal + 人工修正 Style/Variant，内部再形成严格归一结构后提交 product-core；旧目录解析与 manifest 只作迁移兼容，不是 V2 主入口；不合并进 product-core、不独立成服务 |
| `mercado-ops/` | Mercado Libre 渠道运营 | Mercado Libre Channel Adapter 与迁移期兼容 CLI |
| `paris-ops/` | Paris/Cencosud 渠道运营 | Paris Channel Adapter 与迁移期兼容 CLI |
| `walmart-ops/` `ripley-ops/` `falabella-ops/` | Walmart / Ripley(Mirakl) / Falabella 渠道探索与运营空间 | 保留现有独立工具与兼容入口，核心稳定后逐个接入统一 Channel Service |
| `mercado-oauth-callback/` | 独立 OAuth 回调中转服务 | 保持独立 HTTPS 回调；与 V2 多 Channel Account 凭证模型对齐为延期项 |
| `deploy/` | 部署模板与运行手册 | 服务器/systemd/Caddy 相关（实施阶段新增） |

**模块边界要点**：

- `product-core` 是商品身份、Revision、媒体关系的唯一权威；渠道发布结果不反写 Product。
- `mercado-ops` / `paris-ops` 渠道规则与 API Adapter 所在代码包，通过稳定 **Channel Port** 被 Application 调用，不运行成服务。
- `product-ingest`（商品入库）：V2 主入口是**网页自然语言 + 随机图片投递**，远端模型生成可审核 **Proposal**，人工可在网页创建/修正 Style 与 Variant，内部再形成严格归一结构并 Apply；Apply 后把采用结果提交给 product-core。旧目录结构解析与严格 manifest 只作迁移兼容，不是 V2 主入口。不经 shell 调 CLI。
- 不同项目的源码、设计文档和运行态不得混放。跨项目字段合同或目录职责变化必须同步更新根说明和受影响项目说明。

## 3. 分层总体关系（Browser / Application / Domain / Adapter / Storage）

```text
Browser（Web 页面，中文界面）
   │  HTTP（公网独立端口，默认 8080，可配置）
Caddy Reverse Proxy（Basic Auth + 覆盖身份 Header）
   │
FastAPI（仅监听 127.0.0.1）
   │
Authorization（Capability 检查，真正安全边界）
   │
Application Layer（Use Case / Mutation / Revision / Audit / Job）
   ├─ Product Service  ─→ product-core（Domain 领域权威）
   ├─ Channel Service ─→ Paris / Mercado Adapter（Channel Port）
   └─ AI Service      ─→ Model Provider Port（远端 / LM Studio）

CLI（commerce-ops）  ──→ Application Layer（不经 HTTP）
Worker               ──→ Application Layer（执行发布/对账等 Job）

Storage（统一数据根）
   ├─ Files：product.json / media（内容寻址、SHA-256 去重）
   └─ SQLite：SKU / Revision / Proposal / 成本 / 价格 / Listing / Job / Audit / 权限
```

- **Browser** 负责页面与可视化，不做权限裁决；真正边界是后端 Capability 检查。
- **Application Layer** 是唯一写入口契约：三个入口（Web/CLI/Worker）共用同一套校验、Mutation、Revision、审计、幂等逻辑，不得直接操作 Repository、product.json 或平台 API。
- **Domain** 优先确定性代码；AI 只产出 Proposal / 解释 / 建议，永远不修改价格、库存、成本、发布决定，且拿不到平台凭据、shell 或生产库写权限。
- **Adapter** 通过稳定 Channel Port 被调用，只返回结构化结果，不直接改 product.json，不替用户决定 Listing 组合方式。
- **Storage** 采用 Files + SQLite 混合权威源，经 Mutation Journal 协调，不宣称天然原子，崩溃通过 journal 恢复。

## 4. 源码根与数据根/秘密根分离

- 源码（进入 Git）与运行态数据、秘密严格分离。
- 统一环境变量（唯一数据入口）：
  - `COMMERCE_OPS_DATA_ROOT`：正式运行态数据根（文件 + SQLite）。
  - `COMMERCE_OPS_SECRETS_ROOT`：凭证 / API Key 所在根。
- CLI / FastAPI / Worker 启动时必须解析到**同一**数据根；不一致则启动失败；测试必须使用显式临时数据根。
- 本机正式数据示意：`../mercado-ops-data/`（源码目录的兄弟目录，源码目录当前仍叫 `mercado-ops`）。
- 服务器正式部署示意：数据 `/var/lib/commerce-ops-platform/`、配置 `/etc/commerce-ops-platform/`、凭证 `/etc/commerce-ops-platform/secrets/`。
- 旧的正式 `workspace/` 运行态属于迁移源；迁移目标为上述统一数据根。**迁移完成前不把正式数据视为新数据根。**
- 本文档不写任何 secrets / state 示例值或真实店铺信息；真实路径只在实际受保护环境中配置，绝不入库。

## 5. CLI

- 统一命令：`commerce-ops`，子命令覆盖 product / intake / inventory / channel account / channel listing / channel submission / backup / restore / db / doctor / worker / user / system。
- 迁移期兼容方向：`product-core`、`paris-ops`、`mercado-ops` 旧命令仅作迁移期兼容壳，内部转调同一组 Application Handler，并提示弃用；`product-ingest` 不是运营入口。
- 统一 CLI 是 Admin-only 维护入口；认证（Basic Auth 用户/密码哈希）与角色也由 CLI 管理。
- 尚未实现的新命令，以实施计划中标注的“实现后”为准，不以本说明为准。

## 6. 生产写门禁、测试入口与 Git 门禁

- **生产写门禁**：V2 新系统始终以 `MAINTENANCE_READ_ONLY` 首次启动；只有 Stage 7 全部门禁通过后才允许 Admin 显式执行 `commerce-ops system enable-writes`；服务重启不能绕过。任何阶段、任何代理不得执行生产 API 写操作；渠道写测试只使用 fake server / recorded sanitized fixture。
- **测试入口**：平台包 `uv run --project commerce-ops pytest -q`；各项目保留既有测试命令并需全量回归；Stage 0 安全扫描测试 `python -m unittest discover -s scripts/security/tests -v`。实施细节以实施计划为准。
- **Web 验收**：Web 能力必须经真实浏览器点击/输入/上传/拖拽/刷新持久化验证；HTML 字符串断言只能作为低层测试。
- **Git 初始化**：受 Stage 0 门禁约束。建仓前先冻结根 `.gitignore` 与安全扫描器，跑通临时 fixture 测试、取得“预计跟踪清单”且不含禁止路径/大媒体/凭据候选、各项目测试通过。设计阶段不执行初始化；创建私有远端 / 启用 main 保护属于外部状态操作，须在执行时获用户授权。
- 纳入版本管理：源码、测试、文档/设计、部署模板、安全模板、脱敏示例；排除 workspace、secrets、state、媒体、SQLite、日志、缓存、备份、exports、experiments、agent-runs、.env*、.venv、.superpowers 等。

## 7. 文档与语言

- 方案、架构、运行说明和交付报告统一使用中文；源码标识、命令、路径、平台字段保留原文。
- 正式商品语言为西班牙语（es-CL）；界面与文档为中文。

## 8. 风险与边界提示

- 不要从本仓库内容推断真实店铺、账号、凭证或运行态路径。
- 在 Git 基线与运行态迁移完成前，不得用 Git 做正式运行态或数据迁移的备份/回滚。
- 开发与自动测试始终使用显式临时数据根，避免触碰正式数据。
