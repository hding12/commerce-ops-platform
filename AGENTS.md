# 多项目工作区代理协作规则（Commerce Ops Platform）

## 定位说明

本仓库将收敛为 **commerce-ops-platform** 私有 monorepo（GitHub 私有仓库名 `commerce-ops-platform`）；本地目录名暂仍为 `mercado-ops`，重命名推迟到 Git 基线、路径解耦与正式运行态迁移完成后。

Git 根位于本文件所在目录。Stage 0 Git 门禁已经通过；代理任务仍必须使用独立 branch/worktree 或经批准的隔离副本，不能直接在正式工作树实施普通代码修改。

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
- 涉及界面信息架构、交互流程、组件布局或视觉实现时，必须先使用相关人机交互 Skill `ui-ux-pro-max` 和前端设计 Skill `frontend-design` 完成设计审查，再进入代码实施；不得跳过设计 Skill 直接堆叠页面功能。
- Web 能力必须经**真实浏览器**点击/输入/上传/拖拽/刷新持久化验证；HTML 字符串断言只能作为低层测试。
- 每阶段先写失败测试再实现；Codex 审查补丁、越界写入、全量测试与真实浏览器交互。

## 代理分工

### Codex 主代理

- 负责理解需求、判断、拆解、优先级、方案和架构设计。
- 负责复杂 Debug、风险判断、任务合同和最终验收。
- 决定是否把代理生成的补丁应用到正式源码；正式应用补丁由 Codex 单独完成并再次测试。
- 不把未经审核的代理输出直接视为完成。
- 管理 pi-web 执行链路的任务拆分、隔离 worktree、Session 生命周期与验收（见下）。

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

### Pi + DeepSeek 代码代理（pi-web 唯一启动链路）

- 使用全局 Pi Coding Agent，provider 为 `deepseek`，普通代码模型为 `deepseek-v4-flash`。
- Pi-web 当前对 DeepSeek 暴露的推理档位**仅**为 `off`、`low`、`high`、`max`；任务合同和 API 请求不得填写 `medium`、`xhigh` 或其它值。派发前应通过 Session 的 `thinking-levels` API 核对可用值，避免依赖旧版本经验。
  - `off`：无需推理的机械命令、格式化或固定文本操作。
  - `low`：合同已经冻结的普通实现、定向测试和明确修复。
  - `high`：迁移、并发、恢复、路径安全等需要系统推演的复杂实现。
  - `max`：仅用于高风险、高歧义且 `high` 明显不足的任务。
- 同一 Session 可按阶段调整档位：方案与风险边界尚未收敛时使用 `high`，进入确定性实现后可降为 `low`；不得为了形式固定使用高档位。
- 负责明确拆解后的普通代码修改、搜索、测试、格式化、批处理和简单重构。
- 所有 Pi + DeepSeek 子代理必须通过 pi-web 启动；当前服务与 API 基地址固定为 `http://localhost:8505/`（等价回环地址 `http://127.0.0.1:8505/`）。不得绕过 pi-web 直接启动 Pi 代码 Session。
- Codex 工具运行在网络隔离沙箱中时，沙箱内可能无法访问宿主机回环地址。所有 pi-web API 请求必须显式在沙箱外执行；沙箱内出现 `connection refused`、`couldn't connect` 等连接失败，只能先判定为沙箱网络隔离，**不得**据此认定 pi-web 服务已停止，也不得因此自行启动或重启服务。应改为沙箱外请求再次确认服务状态。
- 每个 Session 必须在 Codex 预先创建的独立 Git worktree 或等价隔离副本中工作；不得把正式工作树作为 Session `cwd`。
- 只能修改任务合同 `allowed_write_paths` 中的文件。
- 不得直接在正式源码、正式商品库或生产运行态中写入。
- 不得自行改变架构合同、认证、生产 gate 或依赖版本，除非任务合同明确授权。

### 任务拆分与并行调度

- Codex 在派发前必须把任务尽可能拆成边界明确、写集不重叠、可独立验收的最小子任务；不得把本可解耦的工作捆绑成单一长 Session。
- 依赖已冻结且写集不重叠的子任务应直接并行启动，不需要等待前一个 Session 完成；共享接口、同一文件或未冻结合同之间设置串行屏障。
- Pi + DeepSeek 的最大并行数量为 **6 个 Session**。有足够独立任务时应尽量利用并行容量；不足 6 个时不得为凑数制造重复任务或拆出无验收价值的任务。
- 每个并行 Session 必须有独立任务合同、独立隔离 worktree、独立 `allowed_write_paths`，并由 Codex 分别验收后再按依赖顺序合并。

### 执行代理选择

- 普通代码实施统一使用 pi-web 启动的 Pi + DeepSeek；Luna 仅按上文承担只读检查、事实核对与测试，Codex 负责方案、复杂 Debug 和最终验收。
- 委派 Luna 时，Codex 必须在委托说明中写明档位选择的理由（low/medium/high/max），不得无故抬高或默认 max。Luna 仍不承担最终验收。
- 用户未指定时，小型只读或局部任务可由 Codex 自行处理。
- 大规模任务默认按本文件的 pi-web 链路拆分执行，不再询问其他 DeepSeek 接入方式。大规模任务包括任一情形：预计修改超过 3 个文件、跨项目或跨层合同变化、批量数据处理、预计执行超过 30 分钟，或需要运行多个项目全量测试。

## Pi-web / 隔离代理任务合同

每个 pi-web Session 必须声明：

- `task_id`
- `project_dir`
- `objective`
- `mode`
- `allowed_write_paths`
- `forbidden_paths`
- `verification_commands`
- `acceptance_criteria`

任务目标必须具体，修改路径必须最小化。不存在明确验收标准时，不得委派写任务。

隔离 worktree 默认位于 `/private/tmp/mercado-ops-worktrees/<task-id>/`。Session 只接收该 worktree 作为 `cwd`；正式补丁由 Codex 审查后通过本地 Git 合并，并在正式工作树再次执行验证。

## pi-web Session 生命周期

生命周期与纪律：

- **唯一受控入口**：常规 `dispatch`、`status`、`inspect`、`follow-up`、`merge`、`cleanup` 必须统一通过仓库脚本 `scripts/agents/pi-web-task` 执行；允许为该固定脚本建立一次持久批准前缀，以后不得再为每条 `curl`、`git worktree`、`git cherry-pick` 和清理命令分别申请批准。脚本把仓库根、`main`、pi-web 地址、临时 worktree 根和状态根锁定在代码中，不接受 CLI 或环境变量覆盖；任务合同中的验证命令只作为代理说明展示，脚本不会执行这些字符串。
- **批量优先**：同一波最多 6 个解耦任务应使用一次批量命令完成同类生命周期操作，例如一次 `dispatch`、一次完成后的 `status/inspect`、一次验收后的 `merge` 和一次 `cleanup`；不得把可批处理操作拆成逐 Session 请求。原始 pi-web API 只允许用于受控入口尚未支持的诊断或入口自身故障排查，并须说明原因。
- **隔离副本**：Codex 在派发前先创建**不含敏感/运行态**的隔离副本（不含 secrets、正式 state、日志、媒体、生产数据、`.env`）。pi-web 代理只在该副本中工作。
- **直接创建 Session**：当前 pi-web 已提供 Session Monitor，直接以隔离 worktree 的 `cwd` 创建 Session；不创建、不关联 Project。
- **写路径与禁止路径锁定**：`allowed_write_paths` 与 `forbidden_paths` 必须在 prompt 中显式锁定并传予 Session。
- **验收后关闭/归档**：Codex 审查并验收该 Session 的输出后关闭/归档 Session，再删除对应隔离 worktree 与临时 branch；验收不通过应让原 Session 修正或明确终止，不能表述为最终完成。
- **并行边界**：最多并行 6 个 Session；写集不重叠且合同冻结的任务直接并行，共享接口/同一文件设置串行屏障。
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

验收采用风险驱动的确定性策略：以代码逻辑审查、代表性正反例、关键边界值、定向测试和阶段性全量回归为主；不要求为了数量生成万级随机输入，也不默认执行 fuzz。只有出现难以穷举且高风险的解析/安全边界，并由 Codex 判断确有必要时，才单独设计有限的属性测试或模糊测试。

为兼顾开发速度与可用性，采用分层门禁：

- 普通纯领域、只读查询、局部 UI 和无副作用重构：子任务只跑直接相关定向测试；Codex 做一次逻辑/越界审查，不重复执行无关项目全量测试。
- 同一集成阶段的相关全量测试、安全扫描和跨包回归集中到串行屏障执行一次；阶段内没有触及的项目不重复回归。
- 生产写门禁、认证授权、secrets/路径边界、文件上传、迁移恢复、库存一致性、渠道 API 写入和并发幂等仍按高风险合同严格测试，不因加速而降级。
- Web 改动仍必须做真实浏览器主链路验收，但不要求穷举所有视觉组合；优先覆盖用户可完成任务、错误可理解、刷新后状态正确。
- 文档保持能实施和能运维的最小充分说明，不为普通内部实现重复撰写长篇报告。

pi-web 的 Session 完成状态不等于 Codex 最终验收；只有 Codex 完成补丁审查、越界检查和正式环境回归后才能给出通过结论。

## 当前基础设施限制

当前工作区已建立可用的本地 Git 根并通过 Stage 0 门禁。Pi 写任务仍采用独立 branch/worktree；正式应用补丁由 Codex 单独完成并再次测试。远端私有仓库与远程推送仍须用户另行明确授权。

## 文档语言

方案、架构、运行说明和交付报告统一使用中文。源码标识、命令、路径和平台字段保持原文。正式商品数据语言为西班牙语（es-CL）；界面/文档为中文。

任何对 V2 权威设计合同的修改须由 Codex 主代理审核并避免与用户已确认决策冲突；不得擅自改变 V2 数据根、包边界、生产写门禁、架构决策或安全边界。
