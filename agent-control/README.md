# 多代理工程控制层使用手册

## 角色

- Codex：需求判断、拆解、架构、复杂 Debug、调度和严格验收。
- Luna-max：默认协助测试与只读检查；用户明确选择时可以平替 Pi 执行普通代码任务，但不能做最终验收。
- Pi + DeepSeek：在受控任务合同下执行普通代码修改，输出待 Codex 审查的补丁。

大规模任务若用户未指定 Pi 或 Luna-max，Codex 必须先询问用户选择。具体判定见根 `AGENTS.md`。

## Pi 前置配置

全局 Pi 版本：`0.84.4`。DeepSeek 凭据由 Pi 官方登录流程写入：

```bash
pi
# 交互界面执行 /login，选择 DeepSeek
```

凭据文件为 `~/.pi/agent/auth.json`，权限应为 `0600`。禁止把 key 写入任务合同、源码、日志或聊天。

## 创建任务合同

参考 `agent-control/templates/task-contract.example.json`。写任务必须声明最小 `allowed_write_paths`、不可削弱的 `forbidden_paths`、至少一条受限验证命令和人工验收标准。

当前验证命令只允许以下形态：

```json
["python3", "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider"]
["ruff", "check", "src", "tests"]
```

不接受 shell 字符串、`python -c`、绝对可执行路径、`npx`、生产环境参数或网络 URL。

## 执行

```bash
scripts/agents/pi-task agent-control/tasks/<task>.json --timeout 600
```

执行行为：

1. 校验合同并拒绝符号链接项目路径。
2. 排除 `workspace/state/secrets`、媒体、缓存、凭据和符号链接，复制源码到 `/private/tmp/mercado-ops-pi-work/<task_id>/`。
3. 组合根与最近项目级 `AGENTS.md`/`Agent.md`，写入隔离副本。
4. 使用临时 HOME、净化环境和 macOS `sandbox-exec` 调用 Pi；Pi 不开放 `bash`。DeepSeek key 只写入临时 HOME 下权限为 `0600` 的 `auth.json`，不进入子进程环境；任务结束、超时或中断时删除临时认证目录并终止整个进程组。
5. 使用独立无网络沙箱运行 pytest/ruff，完成后重新扫描全部变化。
6. 在 `workspace/agent-runs/pi/<task_id>/` 生成权限为 `0600` 的报告、日志和补丁。

## 状态含义

- `ready_for_codex_review`：机器门禁通过，但尚未最终验收。
- `policy_violation`：修改超出 allowlist 或命中禁区。
- `pi_failed`：Pi 调用失败或超时。
- `verification_failed`：验证命令失败或超时。
- `formal_source_or_protected_data_changed`：正式工作区或受保护运行态发生变化。
- `no_changes`：写任务没有产生变更。
- `runner_failed`：控制层自身失败，并已写终态报告。

所有报告的 `final_acceptance` 均为 `false`。只有 Codex 审查补丁、复跑测试和核对不变量后，才能向用户宣布验收通过。

## 当前边界

- Pi 仅适合明确拆解后的普通代码任务，不负责架构决策、复杂 Debug 或生产写入。
- 沙箱目前是 macOS 专用；其他系统必须先实现等价隔离，不能静默降级。
- 任务工作副本位于 `/private/tmp`，系统重启可能清理；持久审计证据保存在工作区报告目录。
- JavaScript/npm 验证尚未开放。需要扩展命令类型时必须先增加沙箱测试和合同测试。
