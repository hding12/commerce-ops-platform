# 多项目工作区代理协作规则（Commerce Ops Platform）

## 定位说明

本仓库将收敛为 **commerce-ops-platform** 私有 monorepo（GitHub 私有仓库名 `commerce-ops-platform`）；本地目录名暂仍为 `mercado-ops`，重命名推迟到 Git 基线、路径解耦与正式运行态迁移完成后。

Git 根位于本文件所在目录。Git 初始化仍受 Stage 0 门禁约束，未通过前不得假设可用 branch、worktree、commit 或 `git diff` 回滚。

V2 权威依据：`plans/2026-09-02-commerce-ops-platform-v2-design.md`（权威设计合同）与 `plans/2026-09-02-commerce-ops-platform-v2-implementation.md`（分阶段实施计划）。任何对 V2 架构决策的改动都必须由 Codex 主代理审核并避免与用户已确认决策冲突；本文档只作执行/协作约束，不替代 V2 架构决策。

## 读取顺序

所有新线程和代码代理必须先读取本文件（根 AGENTS.md），再读取目标项目目录下的 `AGENTS.md`；迁移期间如果项目仍只有 `Agent.md`，继续读取该文件。

`AGENTS.md` 是新的标准入口。旧 `Agent.md` 仅用于兼容尚未迁移的线程。

## 工作区/仓库边界与包职责

本目录是多项目工作区并即将成为私有 monorepo。主要项目/包包括：

- `commerce-ops/`：平台组合根（模块化单体）——Application / Infrastructure / Web / CLI / Worker / Adapters。直接导入各包，不经 shell 调旧 CLI。
- `product-core/`：渠道无关商品主数据与 Product Browser（Product/Style/Variant/SKU、Revision、Proposal、Product Type、权限等权威领域）。
- `product-ingest/`：商品入库模块（网页自然语言 + 随机图片 → 远端模型 Proposal → 人工创建/修正 Style/Variant → 内部严格归一结构 → Apply；内部模块，不是运营入口；旧目录解析与 manifest 只作迁移兼容）。
- `mercado-ops/`：Mercado Libre 渠道 Adapter 与兼容 CLI。
- `paris-ops/`：Paris/Cencosud 渠道 Adapter 与兼容 CLI。
- `walmart-ops/`：Walmart Chile 渠道运营工具（保留独立工具，核心稳定后再接入统一 Channel Service）。
- `ripley-ops/`：Ripley/Mirakl 渠道运营工具。
- `falabella-ops/`：Falabella 渠道探索与运营空间。
- `mercado-oauth-callback/`：独立 OAuth 回调中转服务。

分层总体关系：Browser → Caddy（Basic Auth + 覆盖身份 Header）→ FastAPI（仅监听 127.0.0.1）→ Authorization → Application Layer → Product/Channel/AI Service →（product-core Domain / Paris、ML Adapter / Model Provider Port）→ Files + SQLite 存储。CLI 与 Worker 直接经 Application Layer（不经 HTTP）。三个入口共用同一套校验、Mutation、Revision、审计、幂等逻辑，均不得直接操作 Repository、product.json 或平台 API。

不同项目的源码、设计文档和运行态不得混放。跨项目字段合同或目录职责变化必须同步更新根说明和受影响项目说明。

## V2 数据根与运行态

- 统一环境变量：`COMMERCE_OPS_DATA_ROOT`（正式运行态数据根：Files + SQLite）、`COMMERCE_OPS_SECRETS_ROOT`（凭证/API Key）。
- CLI / FastAPI / Worker 启动时必须解析到同一数据根，不一致则启动失败；测试必须使用显式临时数据根。
- 本机正式数据示意：`../mercado-ops-data/`（源码目录的兄弟目录）；服务器示意：数据 `/var/lib/commerce-ops-platform/`、配置 `/etc/commerce-ops-platform/`、凭证 `/etc/commerce-ops-platform/secrets/`。
- 旧的正式 `workspace/` 运行态属于迁移源；迁移完成前不把正式数据视为新数据根。
- 不得把 secrets/state 示例值或真实店铺信息写入文档或交付物。

## 敏感与运行态目录

未经用户明确授权，所有代理禁止读取、复制、修改或输出以下内容：

- 任意 `workspace/secrets/` 及 `COMMERCE_OPS_SECRETS_ROOT`
- 任意 token、credential、`.env`、认证缓存或符号链接目标
- 订单、买家信息和生产日志
- 正式 `workspace/state/` 或正式数据根中的业务数据
- 原始商品图片和媒体文件内容，除非任务明确要求处理指定图片
- 正式 API 写操作。渠道工具的 production 写入必须保留各项目已有的环境 gate 与显式确认参数。

新系统以 `MAINTENANCE_READ_ONLY` 首次启动；只有 Stage 7 全部门禁通过后，才允许 Admin 显式执行 `commerce-ops system enable-writes`。任何阶段、任何代理不得执行生产 API 写操作；渠道写测试只使用 fake server / recorded sanitized fixture。

## 生产写门禁、测试与 Web 验收

- 所有开发与自动测试显式设置临时 `COMMERCE_OPS_DATA_ROOT` 与 `COMMERCE_OPS_SECRETS_ROOT`。
- 生产写门禁：见上节；服务重启不能绕过 enable-writes。
- 测试入口：平台包 `uv run --project commerce-ops pytest -q`；各项目保留既有测试命令并需全量回归；Stage 0 安全扫描测试 `python -m unittest discover -s scripts/security/tests -v`。实施细节以实施计划为准。
- Web 能力必须经**真实浏览器**点击/输入/上传/拖拽/刷新持久化验证；HTML 字符串断言只能作为低层测试。
- 每阶段先写失败测试再实现；Codex 审查补丁、越界写入、全量测试与真实浏览器交互。

## 代理分工

### Codex 主代理

- 负责理解需求、判断、拆解、优先级、方案和架构设计。
- 负责复杂 Debug、风险判断、任务合同和最终验收。
- 决定是否把代理生成的补丁应用到正式源码；正式应用补丁由 Codex 单独完成并再次测试。
- 不把未经审核的代理输出直接视为完成。
- 管理 pi-web 替代执行链路的隔离副本与验收（见下）。

### Luna 协作代理

- 使用 `gpt-5.6-luna`，推理强度**按任务实际调整**，不再固定 `max`：
  - `low`：机械检索、状态检查、简单测试执行。
  - `medium`：失败归因、跨文件检查和普通调试。
  - `high`：边界明确但复杂的跨模块排障。
  - `max`：仅用于高风险、高歧义且其他档位不足的任务。
- 默认负责 Codex 调度下的只读搜索、事实核对、批量检查和测试执行。
- 不承担严格验收，不得替 Codex 给出最终通过结论。
- 用户明确选择 Luna 平替 Pi 时，可以承担拆解后的普通代码修改；写入范围仍须由 Codex 预先限定，最终补丁仍由 Codex 审查和验收。
- 未被明确授权为代码执行者时，禁止修改源码、商品库、缓存、state 和 secrets。

### Pi + DeepSeek 代码代理（scripts/agents/pi-task 隔离链路，保留）

- 使用全局 Pi Coding Agent，provider 为 `deepseek`，普通代码模型为 `deepseek-v4-flash`。
- 负责明确拆解后的普通代码修改、搜索、测试、格式化、批处理和简单重构。
- 必须通过 `scripts/agents/pi-task <task-contract.json>` 在隔离源码副本中工作。
- 只能修改任务合同 `allowed_write_paths` 中的文件。
- 不得直接在正式源码、正式商品库或生产运行态中写入。
- 不得自行改变架构合同、认证、生产 gate 或依赖版本，除非任务合同明确授权。
- **本链路继续保留，不可删除**；仍是经隔离副本 + 文件指纹门禁的执行通道之一。

### Codex DeepSeek Custom Subagent

- 使用 Codex 原生 custom agent 和 `deepseek-v4-flash`，通过用户级 DeepSeek provider 运行，不经过 Pi。
- 可选档位为 `deepseek_flash_low`、`deepseek_flash_medium`、`deepseek_flash_high`；分别用于机械搜索/格式化/简单测试、普通实现与调试、较复杂但边界明确的实现与排障。
- 用户选择 DeepSeek custom subagent 但未指定档位时，默认使用 `deepseek_flash_medium`；Codex 可建议其他档位，但不得无故提高推理强度。
- 该链路继承父线程 sandbox 和权限，可在当前工作区直接执行任务，不具备 Pi 隔离副本与任务运行器的额外文件门禁。Codex 必须先限定写入范围、禁止路径和验收标准，再生成子代理。
- 不得读取或修改 secrets、生产 state、订单/买家数据和生产日志，不得执行生产 API 写入；不得自行改变架构合同、认证、生产 gate 或依赖版本。
- 不承担架构决策、风险决策或最终验收；所有修改必须由 Codex 复查并运行相关验证。

### 执行代理选择

- Pi、Luna、Codex DeepSeek custom subagent 与 pi-web 是可选执行链路，但都不是最终验收者。
- 用户已经指定其中一条链路时，Codex 按用户选择调度；用户选择 DeepSeek custom subagent 时按指定档位运行，未指定档位则使用 `deepseek_flash_medium`。
- 委派 Luna 时，Codex 必须在委托说明中写明档位选择的理由（low/medium/high/max），不得无故抬高或默认 max。Luna 仍不承担最终验收。
- 用户未指定时，小型只读或局部任务可由 Codex 自行处理。
- 大规模任务开始前，如果用户未选择执行链路，必须询问用户选择 Pi、Luna、Codex DeepSeek custom subagent 或 pi-web，不得自动决定或默认选择。
- 大规模任务包括任一情形：预计修改超过 3 个文件、跨项目或跨层合同变化、批量数据处理、预计执行超过 30 分钟，或需要运行多个项目全量测试。

## Pi / 隔离代理任务合同

每个隔离任务（pi-task 或 pi-web Session）必须声明：

- `task_id`
- `project_dir`
- `objective`
- `mode`
- `allowed_write_paths`
- `forbidden_paths`
- `verification_commands`
- `acceptance_criteria`

任务目标必须具体，修改路径必须最小化。不存在明确验收标准时，不得委派写任务。

`scripts/agents/pi-task` 链路的 baseline/worktree 位于 `/private/tmp/mercado-ops-pi-work/<task_id>/`，审计报告位于 `workspace/agent-runs/pi/<task_id>/`。Pi 使用 macOS 文件系统沙箱、临时 HOME 和净化环境，不开放 `bash`。验证命令在独立无网络沙箱中执行，当前只接受受限形态的 `pytest` 和 `ruff`。

## pi-web 替代执行链路（用户已明确批准）

适用于 pi-web 环境的普通代码执行。该链路替代/并行于 scripts/agents/pi-task，二者均按同样合同纪律执行，pi-task 链路不删除。

生命周期与纪律：

- **隔离副本**：Codex 在派发前先创建**不含敏感/运行态**的隔离副本（不含 secrets、正式 state、日志、媒体、生产数据、`.env`）。pi-web 代理只在该副本中工作。
- **Session ↔ Project 一对一登记**：每个 pi-web Session 必须先在副本中登记**一对一**的 Project（一个 Session 只对应一个 Project），不得多 Session 共享同一写集。
- **Project 注册必须串行且读回确认**（已实测约束）：Project 注册 API 必须串行执行，并在创建 Session 前读取项目列表确认已持久化。实测曾发生并发 `POST /projects` 返回成功却丢失两个项目；不得依赖并发注册的返回结果。
- **写路径与禁止路径锁定**：`allowed_write_paths` 与 `forbidden_paths` 必须在 prompt 中显式锁定并传予 Session。
- **验收后关闭/归档**：Codex 审查并验收该 Session 的输出后，关闭/归档对应 Session，再删除对应 Project；验收不通过不得关闭归档为“完成”，应让 Session 修正或终止。
- **并行边界**：**Session 执行**可并行；但多个 pi-web Session 只有在写集**不重叠**且各自任务合同**冻结**时才可并行，共享接口/同一文件设串行屏障；**Project 注册一律串行**，不并行。
- **写约束**：pi-web 代理只能修改合同 `allowed_write_paths` 内的文件；**不能直接写正式源码**，不能修改 secrets/正式 state/生产运行态；**不能做最终验收**（最终验收仅由 Codex 执行）。
- **不能自行改变架构合同、认证、生产 gate 或依赖版本**，除非任务合同明确授权。
- 任务完成后交付：实际修改文件清单与补丁、执行命令与退出码、定向测试与相关全量测试结果、不变量与越界写入检查、已知风险与未完成项、未读取/未修改敏感路径声明。

## 交付与验收

代理交付必须包含：

- 实际修改文件清单和补丁
- 执行命令与退出码
- 定向测试和项目全量测试结果
- 不变量与越界写入检查
- 已知风险、未完成项
- 未读取、未修改敏感路径的声明

严格验收只能由 Codex 执行。Codex 最终验收至少检查：

1. 修改范围没有超出 allowlist。
2. 正式源码和正式运行态在代理阶段没有变化。
3. 定向测试和相关全量测试通过。
4. CLI、API、数据合同和错误码没有非预期变化。
5. Web 改动经过真实浏览器交互验证，不能只检查 HTML 字符串。
6. 写操作具备失败回滚、幂等性和路径越权测试。

`scripts/agents/pi-task` 运行器的 `ready_for_codex_review` 仅表示机器门禁通过，其 `final_acceptance` 固定为 `false`，不得表述为任务最终完成。pi-web **没有** `final_acceptance` 等固定状态字段；pi-web 的完成状态不等于 Codex 最终验收——验收仍须由 Codex 审查后另行给出。

## 当前基础设施限制

当前工作区没有可依赖的 Git 根目录；Git 初始化受 Stage 0 门禁约束。不得假设可以使用 branch、worktree、commit 或 `git diff` 回滚。写任务采用隔离副本和文件指纹检查；正式应用补丁由 Codex 单独完成并再次测试。

## 文档语言

方案、架构、运行说明和交付报告统一使用中文。源码标识、命令、路径和平台字段保持原文。正式商品数据语言为西班牙语（es-CL）；界面/文档为中文。

任何对 V2 权威设计合同的修改须由 Codex 主代理审核并避免与用户已确认决策冲突；不得擅自改变 V2 数据根、包边界、生产写门禁、架构决策或安全边界。
