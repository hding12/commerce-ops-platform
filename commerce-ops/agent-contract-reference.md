# 平台内核与迁移合同参考

从 commerce-ops/AGENTS.md 拆出；按涉及的模块读取相关章节。本文保留原有冻结约束，修改须 Codex 审核并遵循 V2 权威合同。Stage 编号、目录树和已落地清单为历史索引，不表示当前完整目录、部署进度或写入状态；当前状态须核对带日期和提交的证据。涉及迁移时读取 §2.1，涉及路径/文件时读取 §2 和 §3.6–3.7，涉及授权/DTO/恢复时读取 §3 对应部分。

## 2. 初始内核目录与文件边界

```text
commerce-ops/
  pyproject.toml              # 组合根项目；requires-python >=3.12,<3.13；dev 依赖 pytest
  src/commerce_ops/
    __init__.py               # 包根（版本号）
    config.py                 # S1-01：RuntimeMode/RuntimeConfig，仅解析两个数据根环境变量
    application/
      __init__.py
      contracts/              # S1-01/01b：纯合同层（只用 Python 标准库）
        capabilities.py       # Capability/Role 与四角色→能力映射（V2 5.2）
        context.py            # ExecutionContext / Source（V2 2.2）
        errors.py             # 稳定机器错误码与安全公开错误模型
        dto.py                # DTO 公开序列化与时间约定
        files.py              # S1-01b：文件侧 Port（RevisionSnapshot/MediaBlob 等）
        revisions.py          # RevisionMetadata（V2 6.3）
        mutations.py          # MutationStatus / MutationJournalRecord（V2 4.1/6.2）
        repositories.py       # Repository Port（仅 typing.Protocol，无实现）
        _tokens.py            # 内部字段清洗工具（非公共面）
      mutation/               # S1-04：合同、执行器、恢复决策/服务与 UoW Port
      system/                 # S1-05：系统状态合同与维护写门禁
    infrastructure/
      paths.py                # S1-03：DataPaths 真实布局 / 符号链接防护 / 原子写原语
      files/                  # S1-03：文件侧 Port 实现
        revision_repository.py    # RevisionFileRepository（两阶段 stage/promote/discard + get）
        media_blob_repository.py  # MediaBlobFileRepository（内容寻址 blob；无 delete）
      sqlite/                 # S1-02：SQLiteDatabase/迁移/事务与两个 Repository 实现
      locking/                # S1-04B：全局跨进程写锁
      audit/                  # S1-05A：追加式 SQLite Audit Repository
      system/                 # S1-05A：持久 runtime mode Repository
  tests/                      # 合同与各基础设施测试（只使用 tmp_path/monkeypatch）
```

S1-03 文件布局与安全边界（真实 data_root 下；``DataPaths`` 只从已校验 RuntimeConfig 构造）：

- 真实布局固定：``db/commerce-ops.sqlite3``、``revisions/``、``media-blobs/``、
  ``staging/revisions/``；权威 Revision = ``revisions/<product_key>/<revision_id>/
  {product.json, media-manifest.json}``；暂存 = ``staging/revisions/<payload_ref>/
  {artifact.json, product.json, media-manifest.json}``；媒体 Blob = ``media-blobs/<sha256>``。
- ``DataPaths`` 构造与只读属性**零写副作用**，目录由显式 ``initialize()`` 创建（幂等、
  限制性权限、fsync 父目录）；绝不创建或写入 secrets_root。
- 真实路径/符号链接防护：data_root 与 secrets_root 解析 realpath 后相同/嵌套
  fail-closed；受管根与后代不得是符号链接；解析结果保持在真实 data_root 内。
- ``payload_ref`` 为不透明 token，由 (product_key, revision_id) 稳定派生
  （``stage-`` + sha256），不含路径内容；应用层不得当路径解析。
- 原子写：目标同目录 O_EXCL 临时文件 + fsync 文件与父目录 + ``os.replace``，异常清理
  临时文件；promote 为完整临时目录原子 rename，故障后只有旧完整或新完整状态。
- stage 只写非权威暂存区；promote 幂等同内容、冲突拒绝、成功后**保留**暂存（崩溃
  恢复窗口由 get_staged + get 判定）；discard 只删三个已知文件与空目录、幂等、拒绝
  符号链接/未知条目；get 只返回完整且按内容计算哈希自洽的快照，损坏 fail-closed。

历史落地索引（不表示当前部署状态）：原阶段写入约定（以实施计划为准，修改冻结合同前必须由 Codex 审核）：

- S1-04A/B/C/D 已落地：`src/commerce_ops/application/mutation/` 与
  `src/commerce_ops/infrastructure/locking/` 已接入 intent/journal、Revision、Audit、
  正常提交与启动恢复；S1-04E 已补真实基础设施故障矩阵与双进程并发矩阵，未改变冻结
  合同。
- S1-05A/B 已落地：`.../infrastructure/audit/`、`.../infrastructure/system/`、
  migration 2 与 `.../application/system/write_gate.py` 的 MAINTENANCE_READ_ONLY
  持久门禁；S1-05C Stage 1 集成屏障已通过。
- S7-01：`src/commerce_ops/cli/`（统一 `commerce-ops` 命令）。

### 2.1 S2-04C 非破坏迁移 Apply 冻结规则

S2-04C 的实施细化与顺序以
`plans/2026-09-05-v2-s2-04c-migration-apply.md`（仓库根相对路径） 为准。S2-04A 只读源清单与
S2-04B 确定性转换计划已经完成；后续实现必须遵守以下边界：

- **源只读**：只接受调用方显式提供的旧 `products` 根；Apply 前、媒体读取过程中和
  Apply 后都必须复核源快照。不得修改、重命名或清理旧商品、旧媒体或旧运行态。
- **媒体先行但不可见**：媒体字节经 fd 锚定读取并逐项核对路径、大小和 SHA-256 后，
  在创建 pending mutation 前写入 content-addressed Blob；中断最多留下不可见孤立
  Blob，不得产生可读 Product 半状态。
- **Product Apply 原子边界**：Product/首个 Revision/全量 Variant SKU/完成 Audit/
  completed journal 属同一次首次 Apply。SKU 请求必须与 Mutation intent 和 pending
  journal 同事务持久化；Revision metadata、SKU、Audit 和 journal 完成状态必须在
  同一 SQLite 事务提交或整体回滚。
- **恢复不可绕过 SKU**：Revision 文件 promote 后发生进程中断时，既有启动恢复链路
  必须读取持久 Product Apply intent，在恢复事务中补齐 SKU/Revision metadata/Audit/
  completed；普通 Mutation finalize 不得把带 Product Apply intent 的记录完成为无 SKU
  状态。
- **幂等与目标根**：首次执行只接受新的空目标根；重复执行只接受同一受控迁移身份、
  相同源指纹和相同转换计划。相同请求返回 `already_migrated` 且不得增加 Revision、
  SKU、Audit 或计数器；任何漂移、冲突、损坏或未知 pending 状态 fail-closed。
- **整树语义**：单商品 Apply 必须原子；整树迁移是可恢复批处理，不宣称跨全部商品
  单事务。目标在全过程保持 `MAINTENANCE_READ_ONLY`，全部机器门禁与 Stage 7 人工
  验收前不得开放写入。
- **维护门禁边界**：不得把迁移写操作加入 `MAINTENANCE_READ_ONLY_ALLOWLIST`，普通
  Product Apply 在维护只读状态下仍必须拒绝。迁移写入仅允许由不对 Web/Worker/普通
  Application 入口导出的离线迁移服务，在确认目标为新空根并持有受控迁移身份后调用
  专用原子 UoW；它不改变运行模式。启动恢复只能完成已有 pending 迁移，不能借恢复
  链路创建新的迁移或普通业务写入。
- **CLI 边界**：S2-04C 只落地最小 dry-run CLI；正式 Apply CLI、备份/恢复、正式数据
  授权迁移和 `enable-writes` 仍属于 Stage 7，不得提前执行。
- **执行波次**：C1 源复核/媒体读取与 C2 原子 Product Apply 内核写集不重叠，可并行；
  C3 迁移编排与运行证据必须等待 C1/C2；C4 dry-run CLI 与 Stage 2 Barrier 最后串行
  收尾。同一 SQLite migration、Mutation UoW、迁移导出面或 CLI 入口禁止并行修改。
- **测试边界**：只使用 `tmp_path`、合成或脱敏 fixture 和显式临时数据根；覆盖源指纹
  不变、路径/符号链接拒绝、重复迁移、关键中断恢复及零半状态。不执行 fuzz/万级随机，
  不读取正式 `workspace/state`、secrets、媒体、日志或调用渠道 API。

## 3. S1-01/01b 已冻结合同清单（只读，修改须 Codex 审核）

### 3.1 Capability 与角色（V2 5.2）

- Capability 固定 7 个字符串值：`read`、`product.write`、`pricing.write`、`ai.invoke`、`channel.sync`、`channel.publish`、`admin`。
- 角色固定 4 个（等级单调）：`viewer` → `editor` → `publisher` → `admin`。
- 能力映射（`capabilities_for_role`，集合严格单调递增）：
  - viewer = `{read, channel.sync}`（Viewer 可浏览并可只读同步/查看渠道状态，**不可发布**）。
  - editor = viewer ∪ `{product.write, pricing.write, ai.invoke}`。
  - publisher = editor ∪ `{channel.publish}`。
  - admin = publisher ∪ `{admin}`（全部 7 项）。
- 注：`channel.sync` 归属 Viewer 的取舍记录于 `capabilities.py` 模块 docstring（备选：仅 Editor+），Codex 验收时可复核；任何变更不得破坏「Viewer 不可 channel.publish」。

### 3.2 ExecutionContext（V2 2.2）

- 不可变 DTO；字段：`actor`、`source`、`capabilities`、`request_id`、`idempotency_key`、`triggered_by`。
- `source` ∈ `{web, cli, worker}`；`actor` 非空；拒绝控制字符/非法来源；worker 的 `actor` 必须以 `system:` 开头且必须携带 `triggered_by`。
- 未显式提供 capabilities 时 fail-closed 取 viewer 集合。

### 3.3 错误模型

- `ErrorCode` 为稳定字符串枚举：`internal_error`、`invalid_argument`、`unauthorized`、`forbidden`、`not_found`、`conflict`、`invalid_state`、`validation_failed`、`idempotency_conflict`、`configuration_error`。
- 异常公开输出（`to_public()`/`str()`/`repr()`）只含开发者提供的安全 message + 中文无关的结构化 `details`（JSON 安全标量，构造时深拷贝）；**永不自动携带 repr、路径或秘密值**；`__cause__` 不进入公开输出。

### 3.4 Revision / Mutation Journal 元数据

- `RevisionMetadata` 必填字段（V2 6.3）：`revision_id`、`product_key`、`revision_number`、`parent_revision_id`、`product_sha256`、`media_manifest_sha256`、`mutation_id`、`changed_by`、`change_reason`、`created_at`；外加回滚链 `restored_from_revision_id`。sha256 统一小写 64 位十六进制。
- `MutationStatus` 含：`pending`、`completed`、`needs_review`、`aborted`。2026-09-29 用户批准的 `aborted` 仅用于已证明无正式副作用的失败 `product.apply`；从 `needs_review` 受控终止，保留原失败原因、intent、原会话和文件证据，`completed_at` 仍为空。终止、关联返审稿与审计必须原子提交；不能作为成功重播或恢复执行。维护模式仅允许 OS 授权管理员经专用 CLI/Application 入口处置，普通写门禁不放宽。
- `MutationJournalRecord` 不可变：`mutation_id`、`operation`、`status`、`idempotency_key`、`payload_ref`、`created_at`、`updated_at`、`completed_at`、`needs_review_reason`；状态迁移返回新实例。

### 3.5 Repository Port

- `MutationJournalRepository`、`RevisionMetadataRepository` 仅 `typing.Protocol` + DTO 签名（见 `repositories.py` docstring 的排序/冲突/错误约定），**无 SQLite/文件 IO/shell/渠道实现**。实现分别由 S1-02（SQLite）与 S1-04（Mutation 执行器）落地。

### 3.6 数据根配置（V2 4.2 / 16.2）

- `RuntimeConfig.from_env()` 只解析 `COMMERCE_OPS_DATA_ROOT` 与 `COMMERCE_OPS_SECRETS_ROOT`；缺失、空值、非绝对路径、两值相同、相互嵌套、含控制字符一律 fail-closed（`configuration_error`）。
- 只做词法解析：**不创建目录、不读取目录内容、不触碰符号链接**；公开错误不含路径值。
- 模式默认 `RuntimeMode.MAINTENANCE_READ_ONLY`（新系统首启只读；`write_enabled` 仅可由 S1-05 的 Admin 持久门禁显式进入，**不由任何环境变量解析**）。

### 3.7 文件侧 Revision / 媒体 Blob Port（S1-01b 冻结合同，S1-03 已实现，V2 6.3 / 10.1）

S1-01b 冻结文件侧 Application Port（``files.py``）；S1-03 已在其下的
``infrastructure/paths.py`` / ``infrastructure/files/`` 落地实现（§2）。S1-04（Mutation /
journal / 崩溃恢复执行器）**只消费 Application Port**：stage/promote/discard/get 与
MediaBlob put/get/contains，不依赖具体文件实现或路径。

- `RevisionSnapshot` 不可变内容 DTO（V2 6.3 完整 JSON 快照 + Blob Manifest）：`product_key`/`revision_id` + `product_json`/`media_manifest_json`（不可变 bytes，构造时做**严格** UTF-8 JSON object 校验；空文档/非 UTF-8/非法 JSON/顶层非 object、非有限常量 `NaN`/`Infinity`/`-Infinity`（含 `1e999` 溢出形态）与**任意层级重复键**一律拒绝）。SHA-256 为**由内容计算**的只读属性（`product_sha256`/`media_manifest_sha256`，小写 64 位十六进制）；构造参数中不存在哈希字段，**不接受调用方提供或覆盖哈希**。
- `StagedRevisionArtifact` 不可变恢复引用：`payload_ref`/`product_key`/`revision_id`/`product_sha256`/`media_manifest_sha256`；sha256 走既有校验规则。`payload_ref` 冻结为**真正不透明 token**（模式 `^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$`）：不含 `/`、`\`、`:`、空白，拒绝绝对路径与目录遍历形态，**应用层不得当路径解析**；示例 `stage-rev-0001`。
- `RevisionSnapshotRepository` 仅 runtime_checkable Protocol：`stage`/`get_staged`/`promote`/`discard_staged`/`get`（实现见 `infrastructure.files.RevisionFileRepository`）。`stage` 只创建**非权威**临时产物；`promote` 由实现保证**原子 + 幂等同内容 + 冲突拒绝**（内容不同抛 `ConflictError`、暂存缺失抛 `NotFoundError`）；`get` 不存在返回 None。
- `MediaBlobRepository` 仅 runtime_checkable Protocol：`put`/`get`/`contains`（实现见 `infrastructure.files.MediaBlobFileRepository`）。Blob 以内容 SHA-256 寻址，`put` 接受 bytes 并返回计算出的哈希，同内容幂等；**本阶段不提供 delete**。
- 崩溃恢复桥接：S1-04 把 `artifact.payload_ref` 原样写入 `MutationJournalRecord.payload_ref`；恢复时经 `get_staged(payload_ref)` 取回 artifact，再按内容哈希与权威侧 `get` 结果决定 promote 或判定已完成（幂等，不重复写正式数据）。
- 四个符号已从 `commerce_ops.application.contracts` 公共面显式导出；语义细节以 `files.py` docstring 为准。快照/引用是 Application↔Infrastructure 内部合同值，不经 Web/CLI 公开序列化（不提供 `to_public`）。
