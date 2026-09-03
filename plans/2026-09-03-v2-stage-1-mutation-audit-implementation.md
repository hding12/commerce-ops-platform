# Stage 1 Mutation、审计与只读门禁 Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 在 S1-02 SQLite 与 S1-03 Files 基础上完成可恢复的本地写事务、全局写锁、追加式审计和持久维护只读门禁，并通过 Stage 1 故障矩阵。

**Architecture:** 把纯决策合同、跨进程锁、审计/系统状态 schema 分成三个互斥写集并行实现；合入后再串接正常提交、启动恢复和只读门禁。Files 与 SQLite 不宣称跨介质原子，Mutation Journal 是恢复依据；任何无法由持久事实唯一判定的中间态进入 `needs_review`，不得猜测或静默继续。

**Tech Stack:** Python 3.12 标准库、`dataclasses`/`typing.Protocol`、SQLite、`fcntl.flock`、pytest、现有 `RevisionSnapshotRepository`/`MutationJournalRepository`/`RevisionMetadataRepository`。

---

## 1. 固定原则

- DeepSeek 实现只通过 Pi-web `http://localhost:8505/` 启动，每个任务使用独立 Git worktree。
- 最大并发 6；本阶段首轮只开 3 个 Session，因为只有三个写集真正互斥且依赖已满足。
- 不读取或修改任意 `workspace/secrets/`、正式 `workspace/state/`、订单、买家、生产日志和原始商品媒体，不执行生产 API 写入。
- 每个任务先写失败测试，再做最小实现；代理完成只表示待审，Codex 验收、合入后才更新全局进度。
- 时间统一为带时区 UTC；公开异常不得含路径、SQL、输入 `repr` 或秘密值。
- 所有写 Use Case 最终必须经过同一 Mutation 层；Web/CLI/Worker 不直接操作 Repository。

## 2. 依赖图与并行波次

```text
S1-02 SQLite -----------+--------------------+
                       |                    |
S1-03 Files ------+-----+                    |
                  |                          |
Wave 1:     S1-04A contracts   S1-04B lock   S1-05A audit/state storage
                  |              |                 |
                  +-------+------+-----------------+
                          |
Wave 2:            S1-04C normal executor
                   S1-04D recovery (after C contract freezes)
                   S1-05B maintenance gate
                          |
Wave 3:            S1-04E fault matrix
                   S1-05C integration + Stage 1 Barrier
```

Wave 2 中，S1-04C 先冻结执行器公开面；随后 S1-04D 与 S1-05B 可以在互斥写集下并行。S1-04E 与 S1-05C 不并行修改同一集成测试文件。

## 3. Wave 1：首轮并行

### Task S1-04A: Mutation 合同与恢复决策

**Files:**
- Create: `commerce-ops/src/commerce_ops/application/mutation/__init__.py`
- Create: `commerce-ops/src/commerce_ops/application/mutation/contracts.py`
- Create: `commerce-ops/src/commerce_ops/application/mutation/recovery.py`
- Test: `commerce-ops/tests/test_mutation_application_contracts.py`
- Test: `commerce-ops/tests/test_mutation_recovery_decisions.py`

**合同：**

- `MutationRequest` 为不可变 DTO，组合 `ExecutionContext`、`RevisionSnapshot` 与 revision 元数据输入；`mutation_id`、`operation`、`revision_number`、`parent_revision_id`、`change_reason`、`restored_from_revision_id` 在构造时校验。
- `MutationIntent` 是可持久化恢复意图：保存重建 Revision/Audit 所需的 context、身份、序号、父链、内容哈希和原因，但不保存 snapshot bytes、路径或 Repository；由 `MutationRequest` 纯转换产生。
- `MutationResult` 至少返回 `mutation_id`、`revision_id`、终态、是否幂等重放和锁等待秒数；等待值必须有限且非负。
- `RecoveryFacts` 只表达持久事实：journal、mutation intent、staged artifact、权威 snapshot、revision metadata 是否存在及其身份/哈希是否一致。
- `RecoveryAction` 固定为可证明的有限动作，例如 `resume_commit`、`mark_completed`、`mark_needs_review`；不得把路径或 Repository 放入 DTO。
- `decide_recovery(facts)` 为无 IO 纯函数。只有 intent 存在，且 journal→intent→staged→authority/metadata 的 operation、idempotency、mutation、身份、哈希全部一致时才允许继续或完成；缺失 intent/关键证据、冲突、未知组合一律 `mark_needs_review` 并返回稳定 reason code。

**TDD Steps:**

1. 写 DTO 构造、不变性、非法 token、时间/数值边界的失败测试。
2. 写恢复真值表参数化测试，覆盖 staged/authority/metadata 的存在、缺失、匹配和冲突组合。
3. 运行定向测试，确认因符号缺失失败。
4. 实现最小 DTO、枚举和纯决策函数，不导入 SQLite、Files 实现、Web、CLI、Worker。
5. 运行定向测试和 commerce-ops 全量测试。

### Task S1-04B: 全局跨进程写锁

**Files:**
- Create: `commerce-ops/src/commerce_ops/infrastructure/locking/__init__.py`
- Create: `commerce-ops/src/commerce_ops/infrastructure/locking/global_write_lock.py`
- Test: `commerce-ops/tests/test_global_write_lock.py`

**合同：**

- `GlobalWriteLock` 构造时只接收绝对 lock file 路径，避免 CLI/Worker 不同 cwd 获得不同锁；不读取环境变量，不修改 `DataPaths`。
- 使用 `fcntl.flock(LOCK_EX)` 实现跨进程互斥；上下文管理器返回有限、非负的 `wait_seconds`。
- 锁文件使用限制性权限并拒绝符号链接；异常和业务回调失败必须释放锁。
- 同线程/同实例的重入语义必须明确并测试，首版优先 fail-closed 拒绝重入。
- 锁只覆盖最终本地提交；该组件不包含 AI、上传、渠道 API 或任意耗时业务工作。

**TDD Steps:**

1. 写单进程互斥、异常释放、非法路径/符号链接、权限和重入测试。
2. 写真实子进程竞争测试，证明第二个进程等待且首个释放后成功。
3. 运行定向测试，确认失败。
4. 用标准库实现最小锁和安全错误翻译。
5. 重跑定向与全量测试，确保无僵尸进程和残留锁占用。

### Task S1-05A: 审计与系统状态存储基础

**Files:**
- Create: `commerce-ops/src/commerce_ops/application/audit/__init__.py`
- Create: `commerce-ops/src/commerce_ops/application/audit/contracts.py`
- Create: `commerce-ops/src/commerce_ops/application/system/__init__.py`
- Create: `commerce-ops/src/commerce_ops/application/system/contracts.py`
- Modify: `commerce-ops/src/commerce_ops/infrastructure/sqlite/migrations.py`
- Create: `commerce-ops/src/commerce_ops/infrastructure/audit/__init__.py`
- Create: `commerce-ops/src/commerce_ops/infrastructure/audit/sqlite_repository.py`
- Create: `commerce-ops/src/commerce_ops/infrastructure/system/__init__.py`
- Create: `commerce-ops/src/commerce_ops/infrastructure/system/sqlite_repository.py`
- Test: `commerce-ops/tests/test_audit_contracts.py`
- Test: `commerce-ops/tests/test_sqlite_audit_repository.py`
- Test: `commerce-ops/tests/test_sqlite_system_state_repository.py`
- Modify: `commerce-ops/tests/test_sqlite_database.py`

**合同：**

- `AuditEvent` 为深度不可变 DTO，至少包含 event id、actor/source/request id、action、对象类型/ID、确定性变更摘要、结果、原因、发生时间及 worker 的 `triggered_by`；worker 的 actor 必须为 `system:<job_type>`。
- 审计 Repository 只允许 append/get/list；SQLite 对 `audit_events` 的 UPDATE/DELETE 用 trigger 拒绝，普通浏览不在本阶段写审计。
- 变更摘要只接收 JSON 安全结构并递归冻结；公开读取/序列化返回独立副本；递归拒绝 token、authorization、cookie、secret、password、credential 等敏感键，不得保存异常 `repr`、路径或 SQL。
- `SystemRuntimeState` 默认 `maintenance_read_only`；系统状态表持久化当前模式、更新时间、操作者和原因，`write_enabled` 必须带非空原因。本任务只提供存储 Port，不实现 Admin 授权或迁移验收门禁。
- migration 2 同时创建 `audit_events`、append-only triggers 和 `system_state`；迁移版本连续、checksum 稳定、失败整体回滚。

**TDD Steps:**

1. 写 Audit/System DTO 与 Protocol 的失败测试。
2. 写 migration 1→2、全新库直达 2、重复 migrate、checksum 漂移和失败回滚测试。
3. 写审计追加/排序/不可更新删除/损坏行 fail-closed 测试。
4. 写系统状态默认只读、持久读取、并发更新和损坏值 fail-closed 测试。
5. 实现 migration 与 SQLite Repository，运行定向和 commerce-ops 全量测试。

## 4. Wave 2：执行与门禁

### Wave 2 前置合同拆分

S1-04C 在严格审查中识别出两个必须先冻结的恢复不变量，因此内部拆成前置合同与
执行器两个串行批次，但在全局进度中仍计为一个 S1-04C 子项：

- **S1-04C0 审计恢复证据桥**：完成态必须同时具备与 intent/journal 确定性一致的
  Audit 事件；metadata 已存在但 Audit 缺失时只能 `resume_commit/audit_pending`，
  不得直接 `mark_completed`。
- **S1-04C1 无副作用 staging plan**：Files Port 在任何文件写入前即可确定
  `StagedRevisionArtifact/payload_ref`；`plan(snapshot)` 零 IO，后续 `stage(snapshot)`
  必须返回完全相同的 artifact。
- **S1-04C2 Mutation Unit-of-Work**：C0/C1 合入后，先并行冻结 C2A Application
  UoW/Intent 读取合同与 C2B migration 3 immutable intent schema；再由 C2C 实现
  SQLite UoW。pending intent+journal 与最终 Revision/Audit/journal transition
  分别放在明确的原子 SQLite 事务内。

可并行关系：C0、C1 与 S1-05B 写集不重叠，可并行；C2A/C2B 依赖 C0/C1 且彼此
写集不重叠，可并行；C2C 依赖 C2A/C2B。正常提交执行器依赖完整 C2 与 S1-05B。
不得为占满 Session 上限而越过该屏障。

### Task S1-04C2A: Mutation UoW Application 合同

**Files:**
- Create: `commerce-ops/src/commerce_ops/application/mutation/storage.py`
- Modify: `commerce-ops/src/commerce_ops/application/mutation/__init__.py`
- Test: `commerce-ops/tests/test_mutation_storage_contracts.py`

- `MutationIntentRepository` 只暴露 `get(mutation_id)`，禁止脱离 UoW 单独创建、
  更新或删除 immutable intent。
- `MutationUnitOfWork.create_pending(intent, journal, artifact)` 原子持久化 intent +
  pending journal；显式接收 `RevisionSnapshotRepository.plan` 的 artifact，并核对
  journal.payload_ref、product/revision 身份与两份内容哈希，避免 SQLite 层复制 Files
  Port 的 payload 派生算法；mutation/operation/idempotency 与 intent 必须一致。
- `MutationUnitOfWork.finalize_success(metadata, audit_event, completed_at)` 原子写
  Revision metadata + completion Audit + journal completed；任何一步失败整体回滚。
- 合同层不含 SQLite、文件、锁、时钟或入口依赖。

### Task S1-04C2B: migration 3 immutable intent schema

**Files:**
- Modify: `commerce-ops/src/commerce_ops/infrastructure/sqlite/migrations.py`
- Modify: `commerce-ops/tests/test_sqlite_database.py`

- migration 3 只追加 `mutation_intents` 及拒绝 UPDATE/DELETE 的 immutable triggers，
  不改写版本 1/2 的名称、SQL 或 checksum。
- 表完整保存恢复所需的 MutationIntent 标量与 ExecutionContext（capabilities 使用
  确定性 JSON 文本）；`mutation_id` 外键关联 journal，哈希/来源/revision_number/
  worker triggered_by 等数据库约束 fail-closed。
- 覆盖全新库、2→3 升级、重复 migrate、checksum、非法行、UPDATE/DELETE 拒绝与
  迁移失败回滚。

### Task S1-04C2C: SQLite Mutation UoW

等待 C2A/C2B 验收合入后启动；实现两个 Port 的单一 SQLite 类，复用
`SQLiteDatabase.transaction`，为 create_pending 与 finalize_success 分别提供真正
的单事务原子性，并补注入失败、重复/冲突、损坏行、并发与回滚测试。

### Task S1-04C0: 完成态审计恢复证据桥

**Files:**
- Create: `commerce-ops/src/commerce_ops/application/mutation/audit.py`
- Modify: `commerce-ops/src/commerce_ops/application/mutation/__init__.py`
- Modify: `commerce-ops/src/commerce_ops/application/mutation/recovery.py`
- Test: `commerce-ops/tests/test_mutation_audit_evidence.py`
- Modify: `commerce-ops/tests/test_mutation_recovery_decisions.py`

- `build_completion_audit_event(intent, journal)` 是无 IO 纯函数；事件 ID、时间、身份、
  action、对象和摘要完全由持久 intent+journal 决定，不读取时钟。
- `RecoveryFacts` 增加 Audit 证据；缺失 Audit、Audit 字段冲突、Audit 早于
  authority/metadata 出现都必须走稳定、非敏感的恢复 reason。
- 只有 staged/authority/metadata/Audit 全部存在且一致时才允许
  `mark_completed/durable_complete`。

### Task S1-04C1: 无副作用 staging plan

**Files:**
- Modify: `commerce-ops/src/commerce_ops/application/contracts/files.py`
- Modify: `commerce-ops/src/commerce_ops/infrastructure/files/revision_repository.py`
- Modify: `commerce-ops/tests/test_file_contracts.py`
- Modify: `commerce-ops/tests/test_revision_file_repository.py`

- `RevisionSnapshotRepository.plan(snapshot)` 返回确定性 `StagedRevisionArtifact`，
  不创建目录、不读取/写入文件，也不要求 data root 已初始化。
- `stage(snapshot)` 必须复用同一 plan 规则并返回严格相同 artifact；同一
  product/revision 的 payload_ref 稳定，不把路径内容写入 token。
- 这是对 S1-01B Files Port 的唯一加法式扩展；不得改变既有 stage/promote/get/
  discard 行为和错误码。

### Task S1-04C: Mutation 正常提交执行器

**Files:**
- Create: `commerce-ops/src/commerce_ops/application/mutation/executor.py`
- Test: `commerce-ops/tests/test_mutation_executor.py`

**执行顺序：**

1. 锁外完成调用方准备工作；执行器只接收完整 `MutationRequest`。
2. 获取全局写锁并记录等待时间。
3. 在锁内执行 Capability、维护模式、source revision 与业务 precondition 重校验。
4. 先处理 idempotency key：相同请求返回既有结果；相同 key 不同 mutation/payload 抛 `idempotency_conflict`。
5. 在同一 SQLite 事务内持久化 immutable Mutation Intent 与 pending journal；intent 必须先于任何可恢复文件状态存在，journal 保存不透明 `payload_ref`。
6. stage Revision，并校验 intent 与 staged artifact 的身份/哈希一致。
7. promote 权威 Revision；在 SQLite 事务语义允许范围内追加 Revision metadata 与 Audit。
8. journal 标记 completed；成功后再尽力清理 staging，清理失败不得把已完成事务改成失败。
9. 任一步失败保留足够恢复证据，不伪造 completed。

实施顺序：先完成 C0/C1/C2 前置合同，再实现本节执行器；不得在缺少预计算
payload_ref、Audit 恢复证据或原子 intent 持久化时提前编码执行器。

测试用内存 fake/临时 SQLite/临时 Files 注入每一个边界；不得 monkeypatch 掉核心不变量。

### Task S1-04D: pending journal 启动恢复

**Files:**
- Create: `commerce-ops/src/commerce_ops/application/mutation/recovery_service.py`
- Test: `commerce-ops/tests/test_mutation_recovery_service.py`

- 按 `created_at` 顺序扫描 pending；逐条读取 intent、staged、authority 和 metadata，调用 S1-04A 纯决策。
- 恢复必须幂等；重复启动不得创建重复 Revision/Audit。
- 无法证明安全时标 `needs_review`，稳定 reason code 写入 journal；不删除冲突证据。
- 单条损坏不得让后续条目被静默跳过；返回结构化恢复汇总。

### Task S1-05B: 持久维护只读门禁

**Files:**
- Create: `commerce-ops/src/commerce_ops/application/system/write_gate.py`
- Test: `commerce-ops/tests/test_maintenance_write_gate.py`

- 服务首次启动或状态缺失固定只读；重启不能绕过。
- `require_write_allowed(context, operation)` 是所有写 Use Case 的 fail-closed 入口；读取、Doctor 和备份通过显式枚举 allowlist，不接受任意字符串前缀绕过。
- 只有具备 Admin capability 的显式系统操作可请求切换；开放写入前的迁移报告哈希、schema、数据根和锁检查定义为注入的确定性 preconditions，任一失败保持只读并审计失败。
- 本阶段不提供 Web/CLI 命令，只完成 Application 能力。

## 5. Wave 3：故障矩阵与 Barrier

### Task S1-04E: Mutation 集成故障矩阵

**Files:**
- Create: `commerce-ops/tests/test_mutation_fault_matrix.py`
- Create: `commerce-ops/tests/test_mutation_concurrency.py`

必须覆盖：pending 前、stage 后、journal 后、promote 前后、Revision/Audit 前后、completed 前后中断；重复 idempotency key；两个进程竞争；恢复重复执行；staged/authority/metadata 哈希冲突。每个 case 最终只能是旧完整、新完整或明确 `needs_review`，禁止半 Revision 和静默数据丢失。

### Task S1-05C: Stage 1 集成与验收屏障

**Files:**
- Create: `commerce-ops/tests/test_stage1_kernel_barrier.py`
- Modify: `commerce-ops/AGENTS.md`
- Modify: `plans/evidence/v2-global-progress.md`（仅 Codex 验收后）

验证：Web/CLI/Worker 构造的同等 `ExecutionContext` 走同一授权/Mutation/Audit 合同；Viewer 不可写；维护只读不可绕过；所有失败无敏感泄漏。最后运行 commerce-ops、product-core app/tool、安全扫描与 compileall；只有全绿才把 Stage 1 标为通过。

## 6. 每个 Pi 任务的统一交付

- 实际修改文件清单与补丁。
- 执行命令、退出码、定向测试与 commerce-ops 全量测试结果。
- allowlist/forbidden path 检查、正式主线未写入证明、敏感路径未读取声明。
- 已知风险和未完成项；不得把无法运行的测试写成通过。
- Codex 合入后在 `plans/evidence/v2-global-progress.md` 更新子项完成数和 commit 证据。
