# Multi-Agent Engineering Loop Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 建立 Codex 主控与严格验收、Luna/max 协助测试/只读检查或按用户选择平替实现、Pi/DeepSeek 隔离写代码的可复用工程闭环。

**Architecture:** Pi 全局安装，但每个代码任务在排除运行态和 secrets 的临时源码副本中执行。任务合同控制工作目录、允许修改路径和验收命令；Codex审查报告后才应用正式补丁。

**Tech Stack:** Python 3 标准库、Pi Coding Agent 0.84.4、DeepSeek provider、pytest。

---

### Task 1: 标准代理说明

**Files:**
- Create: `AGENTS.md`
- Modify: `Agent.md`

1. 将根工作区边界、项目清单、三代理职责和安全规则写入 `AGENTS.md`。
2. 在旧 `Agent.md` 增加迁移说明，但保留旧线程兼容内容。
3. 检查根目录和各项目名称与真实目录一致。

### Task 2: Pi 全局配置模板

**Files:**
- Create: `agent-control/config/pi-settings.global.json`

1. 固定 DeepSeek provider/model、默认工具、重试和 telemetry 设置。
2. 安装模板到 `~/.pi/agent/settings.json`，权限为 `0600`。
3. 运行 `pi --version` 和 `pi --list-models deepseek`。

### Task 3: 任务合同与运行器

**Files:**
- Create: `agent-control/templates/task-contract.example.json`
- Create: `agent-control/pi_task_runner.py`
- Create: `agent-control/tests/test_pi_task_runner.py`
- Create: `scripts/agents/pi-task`

1. 先写非法路径、复制排除和 allowlist 检测测试。
2. 实现任务合同校验。
3. 实现隔离副本和文件指纹。
4. 实现 Pi 子进程调用、报告和验证命令执行。
5. 运行运行器单元测试。

### Task 4: 无 API 的安全测试

1. 验证 `workspace`、`secrets`、`.venv` 不会进入副本。
2. 验证 allowlist 内修改通过。
3. 验证 allowlist 外修改被判为 policy violation。
4. 验证测试命令失败时任务失败。

### Task 5: DeepSeek 真实 smoke

1. 用户在本机通过 Pi `/login` 写入 DeepSeek key，不在对话中粘贴。
2. 执行只读任务，确认模型、网络、AGENTS 上下文正常。
3. 执行一个隔离写任务，确认 diff 和报告完整。

### Task 6: Luna 协查与 Codex 验收

1. Luna/max 在 Codex 调度下只读复核报告、路径和测试结果，不给出最终验收结论。
2. Codex 独立运行测试、审查 diff 和正式目录不变量，并独占严格验收职责。
3. 更新 `AGENTS.md` 使用说明和已知限制。
