# 多代理工程闭环设计

## 1. 目标

在当前多项目工作区建立一条可重复使用的代理协作路线：

- Codex 主代理负责需求理解、判断、拆解、方案与架构设计、复杂 Debug 和最终验收。
- `gpt-5.6-luna` + `max` 在 Codex 调度下负责测试、批量只读检查，也可在用户明确选择时平替 Pi 执行普通代码任务。
- Pi Coding Agent + DeepSeek 负责普通代码修改、搜索、测试、格式化、批处理和简单重构。
- 任何代理都不得直接修改生产凭据、正式商品状态或调用生产写接口。

## 2. 当前约束

- 根目录和子项目当前没有可用的 Git 仓库，不能依赖 branch、worktree 或 commit 回滚。
- 多个项目同时包含源码、运行态、商品主数据、图片和 secrets。
- Pi 的 `edit/write` 工具具备真实写能力，单靠提示词不能形成可靠隔离；正式运行器不向 Pi 开放 `bash`。
- Pi 需要访问 DeepSeek API，但业务代码任务默认不允许执行其他网络调用。
- 根目录已有 `Agent.md`，Pi 和其他标准代理优先识别 `AGENTS.md`。

## 3. 方案比较

### 方案 A：Pi 直接在正式源码目录修改

优点是最快。缺点是没有 Git 回滚，路径误判可能污染正式商品库和 secrets。拒绝。

### 方案 B：每次复制整个 8GB 工作区后运行 Pi

隔离充分，但耗时、耗盘，容易复制 token、图片和生产状态。拒绝。

### 方案 C：按任务复制目标源码组件，排除运行态后运行 Pi

只复制任务所需的 `src/tests/docs` 等目录；Pi 在副本写代码；运行器比较前后文件清单、检查 allowlist、执行测试并生成补丁。Codex 审核后才应用正式修改。采用。

## 4. 高层架构

```text
用户
  │
  ▼
Codex 主代理（控制器）
  ├── 需求/风险判断
  ├── 任务合同与 allowlist
  ├── 复杂 Debug / 架构决策
  └── 最终补丁审查和验收
       │
       ├──────────────► Luna/max（测试/只读侧车；可选实现代理）
       │
       ▼
Pi Task Runner
  ├── 校验任务合同
  ├── 复制目标源码到隔离副本
  ├── 调用全局 Pi + DeepSeek
  ├── 检查越界写入
  ├── 执行 verification_commands
  └── 生成 changes.json / patch.diff / report.json
```

## 5. 任务合同

每个 Pi 任务必须包含：

- `schema_version`
- `task_id`
- `project_dir`
- `objective`
- `mode`: `readonly` 或 `write`
- `allowed_write_paths`
- `forbidden_paths`
- `verification_commands`
- `acceptance_criteria`

`project_dir` 必须位于根工作区内，并且不能指向任何 `workspace`、`secrets`、`state`、`logs`、`tmp`、缓存、虚拟环境或依赖目录。

## 6. 权限边界

### Codex

- 可以读取非敏感源码和文档。
- 可以设计任务合同、审查 diff、运行测试和决定是否应用补丁。
- 不得未经确认执行生产 API 写入。

### Luna/max

- 默认执行只读搜索、测试、诊断和报告，不承担严格验收。
- 用户明确选择其平替 Pi 时，可执行限定范围的普通代码修改。
- 无论是否写代码，最终验收均由 Codex 完成。

### Pi/DeepSeek

- 只在隔离副本中修改 allowlist 文件。
- 可运行搜索、格式化和测试命令。
- 禁止访问原始 `workspace`、图片、订单、token、`.env` 和 secrets。
- 禁止更改架构合同、生产 gate、认证或依赖版本，除非任务合同明确授权且由 Codex复核。

## 6.1 执行代理选择控制

- Pi 与 Luna-max 是可替代执行资源，不是最终裁决者。
- 大规模任务且用户未指定时，Codex 必须在实施前询问用户选择。
- 已明确指定代理时不重复询问；小型局部任务可由 Codex 直接完成。

## 7. 密钥与全局配置

- Pi 全局安装在当前 NVM Node 24 环境。
- Pi 全局配置存放于 `~/.pi/agent/`。
- DeepSeek API key 通过 Pi 官方 `auth.json` 存储，权限必须为 `0600`；运行器只在主控内存中读取并注入净化后的 Pi 子进程环境，隔离进程不能读取原凭据文件。
- 仓库、任务合同、日志和命令行不得出现 key。
- 使用独立、低额度 DeepSeek key；Pi 子进程仍与调用用户同权，这是当前方案的剩余风险。

## 8. 失败处理

| 失败 | 处理 |
|---|---|
| 任务合同非法 | 不创建副本，不调用 Pi |
| Pi 返回非零 | 保留日志和副本，任务失败 |
| 修改超出 allowlist | 标记 policy violation，不生成可应用交付 |
| 测试失败 | 保留 diff，不允许应用 |
| 正式目录发生变化 | 立即停止，Codex人工审计 |
| DeepSeek 不可用 | 不回退到其他模型，报告认证或网络错误 |

## 9. 非功能要求

- 正式源码和正式运行态 RPO 为 0：Pi 阶段不得直接修改。
- 任务合同校验应在 1 秒内完成。
- 普通组件副本应在 30 秒内创建。
- 所有运行必须留下任务合同、Pi 输出、文件差异、测试结果和最终状态。
- 同一 `task_id` 不允许覆盖既有运行目录。

## 10. 验收标准

- 全局 Pi 版本固定并可查询。
- DeepSeek provider 可以完成一次只读 smoke。
- 最小写任务只修改隔离副本中的 allowlist 文件。
- 越界写入会被检测并导致任务失败。
- 验证命令失败会阻止交付。
- Luna 可协助测试和只读复核，Codex 独立完成严格验收。
- 根 `AGENTS.md` 能被新线程和 Pi 自动读取。
