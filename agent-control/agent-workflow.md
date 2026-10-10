# 隔离代理执行细则

本文件承接根 AGENTS.md；仅在调度、诊断、验收或清理代理任务时读取。分工与安全边界以根规则为准，本文不授予额外权限。这里的 worktree 规则适用于代码/文档开发和测试任务，不限制用户已授权的生产运营任务；运营通过受控 Application/机机入口按既有授权执行，详见 [机机运营共同入口](../plans/machine-access/operations.md)。

### Codex 原生 Luna 子代理（默认）

- 使用 `gpt-6-luna`，推理强度**按任务实际调整**，不再固定 `max`：
  - `low`：机械检索、状态检查、简单测试执行。
  - `medium`：失败归因、跨文件检查和普通调试。
  - `high`：边界明确但复杂的跨模块排障。
  - `max`：仅用于高风险、高歧义且其他档位不足的任务。
- 默认通过 Codex 原生 `spawn_agent` 调度，显式设置 `model="gpt-6-luna"` 与相应推理档位；传递最小充分上下文。负责边界明确的代码实施、只读搜索、事实核对和测试。
- 不承担严格验收，不得替 Codex 给出最终通过结论。
- 开发写任务必须先创建独立 worktree，并声明下述八字段任务合同；通过原生消息工具续接与收取结果，禁止在正式工作树改代码。最终补丁由 Codex 审查、验收并合入。该要求不适用于按用户授权通过受控 Application 执行的运营操作。
- 默认只读任务不得修改源码或正式运行态；测试所需的临时 fixture 和缓存按测试例外处理。

### Pi + DeepSeek（仅用户明确指定时）

以下为保留的兼容执行规则，不是默认链路；未经用户指定，不调用 pi-web 或切换到 DeepSeek。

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
- 开发代理不得把代码补丁或测试写入正式源码、正式商品库或生产运行态；用户授权的运营写操作按根规则及对应业务合同经受控入口执行，不得直接操作 Repository、数据库/文件或平台 API。
- 不得自行改变架构合同、认证或生产 gate。依赖调整遵循根 AGENTS.md 的依赖变更规则，并受任务写集约束。

## 隔离代理任务合同

每个子代理写任务（包括原生 Luna 和用户指定的 pi-web Session）必须声明：

- `task_id`
- `project_dir`
- `objective`
- `mode`
- `allowed_write_paths`
- `forbidden_paths`
- `verification_commands`
- `acceptance_criteria`

任务目标必须具体，写集应覆盖完整交付所需的最小范围。不存在明确验收标准时，不得委派写任务。

隔离 worktree 默认位于 `/private/tmp/mercado-ops-worktrees/<task-id>/`。Session 只接收该 worktree 作为 `cwd`；正式补丁由 Codex 审查后通过本地 Git 合并，并按分层门禁检查集成影响。

## pi-web Session 生命周期（仅显式指定时）

生命周期与纪律：

- **唯一受控入口**：常规 `dispatch`、`status`、`inspect`、`follow-up`、`merge`、`cleanup` 必须统一通过仓库脚本 `scripts/agents/pi-web-task` 执行，并复用已批准的固定脚本前缀，减少逐条底层命令审批。实际权限由运行环境决定，AGENTS.md 不能保证免审批；仍触发审批时说明具体原因，不能绕过权限系统。脚本把仓库根、`main`、pi-web 地址、临时 worktree 根和状态根锁定在代码中，不接受 CLI 或环境变量覆盖；任务合同中的验证命令只作为代理说明展示，脚本不会执行这些字符串。
- **批量优先、完成即处理**：同时就绪的任务批量派发、查询、合并或清理；独立任务完成后即可验收、清理并补位，无需等待同波最慢任务。存在真实依赖时才设置串行屏障。原始 pi-web API 只允许用于受控入口尚未支持的诊断或入口自身故障排查，并须说明原因。
- **隔离副本**：Codex 在派发前先创建**不含敏感/运行态**的隔离副本（不含 secrets、正式 state、日志、媒体、生产数据、`.env`）。pi-web 代理只在该副本中工作。
- **直接创建 Session**：当前 pi-web 已提供 Session Monitor，直接以隔离 worktree 的 `cwd` 创建 Session；不创建、不关联 Project。
- **写路径与禁止路径锁定**：`allowed_write_paths` 与 `forbidden_paths` 必须在 prompt 中显式锁定并传予 Session。
- **验收后关闭/归档**：Codex 审查并验收该 Session 的输出后关闭/归档 Session，再删除对应隔离 worktree 与临时 branch；验收不通过应让原 Session 修正或明确终止，不能表述为最终完成。
- **并行边界**：数量与拆分遵循根 AGENTS.md；10 个 Session 是上限。共享接口、同一文件或未冻结合同必须串行。
- **写约束**：pi-web 代理只能修改合同 `allowed_write_paths` 内的文件；**不能直接写正式源码**，开发测试不得修改 secrets/正式 state/生产运行态，另有用户授权的运营任务遵循根规则；**不能做最终验收**（最终验收仅由 Codex 执行）。
- **不能自行改变架构合同、认证或生产 gate**，除非任务合同明确授权；依赖版本按依赖变更规则处理。
- 任务完成后按根 AGENTS.md 的交付要求提供补丁、可追溯测试证据、越界检查和风险说明；测试范围遵循分层门禁。
