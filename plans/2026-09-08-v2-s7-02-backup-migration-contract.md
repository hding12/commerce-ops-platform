# Commerce Ops Platform V2 S7-02 备份/恢复与统一迁移合同

> 日期：2026-09-08
> 上位依据：`2026-09-02-commerce-ops-platform-v2-design.md`（4.4 / 16.2 / 16.3 / 17.2 / 17.3）、
> `2026-09-02-commerce-ops-platform-v2-implementation.md`（S7-02 / S7-04）、
> `2026-09-05-v2-s2-04c-migration-apply.md` 与 S1-04B/S1-05B/S2-04C 冻结源码合同。
> 状态：合同冻结稿（S7-02 首个任务）。本文件只冻结 S7-02 的备份、校验、恢复到新空根与
> 统一迁移编排合同及 S7-04 正式迁移前的机器证据边界，不改变任何既有 V2 架构决策、生产
> 写门禁、`MAINTENANCE_READ_ONLY_ALLOWLIST`、依赖版本或数据根语义。
> 配套：S7-01 统一 CLI/部署合同见 `plans/2026-09-08-v2-s7-01-deployment-runtime-contract.md`（同批）。

## 1. 定位与目标

把 Stage 1-6 已冻结的存储内核（Files + SQLite）、全局写锁、维护只读门禁与 S2-04C
product_v1 迁移/证据链，接成 S7-04「正式只读切换」前可独立交付、可演练、可机器验收的三块能力：

1. **一致备份**：对当前 V2 数据根生成「SQLite 一致快照 + Files 全量 manifest/hash +
   自动校验」的**机器可读备份**；普通目录复制不算正式备份。
2. **校验与恢复到新空根**：备份/恢复的确定性校验（SQLite integrity/外键/schema
   checksum、Files hash/引用），恢复只允许落到**新建空数据根**，路径/符号链接/覆盖
   全防护，失败不留半态；重复 verify 幂等、源备份不变。
3. **统一迁移编排与 S7-04 机器证据**：把既有 product_v1 非破坏迁移（dry-run/apply/
   evidence/guard）包装为统一编排（dry-run → apply → verify → report），冻结
   「两次确定性比对、源快照 hash 不变、零未解释差异、目标始终
   `MAINTENANCE_READ_ONLY`」的机器判定与最终报告 schema/hash。

边界与授权：

- **本任务与 S7-02 全部实现只使用合成/脱敏临时数据根**，不读取正式 `workspace`/
  state/媒体/订单/日志，不接触 secrets/`.env`/token，不执行任何生产 API，不调用
  `enable-writes`。读取正式 `workspace/state` 与执行正式 apply 必须留到 **S7-04**，
  由 Codex 单独请求用户授权后按 17.2/17.3 门禁执行。
- 备份/恢复/迁移都是**内部维护面**：只接受 CLI + `Capability.ADMIN` 上下文、经既有
  Application 门禁与审计，不导出到 Web/Worker/普通 Product Apply 入口；目标数据根
  运行模式在任何情况下都不被本链路改写为 `write_enabled`。

## 2. 现状盘点：既有资产、复用点与缺口（不复制领域逻辑）

### 2.1 直接复用（只消费，不重写）

| 既有资产（源码位置） | 冻结职责 | S7-02 复用方式 |
| --- | --- | --- |
| `GlobalWriteLock`（`infrastructure/locking/global_write_lock.py`） | 只覆盖最终本地提交的短时跨进程互斥；构造绝对路径校验、符号链接/inode 防护、有限 `timeout`、稳定 `wait_timeout` | 作为备份**写屏障**与恢复/迁移目标写入前的互斥原语；构造自 `DataPaths` 布局内的锁文件绝对路径；不复制其 flock/防护逻辑 |
| `MaintenanceWriteGate` + `MAINTENANCE_READ_ONLY_ALLOWLIST`（`application/system/write_gate.py`） | 实时 fail-closed 门禁；`maintenance_read_only` 下仅精确放行 `system.status`/`system.doctor`/`system.backup` | 备份/恢复校验等维护操作以既有 token（`system.backup`、`system.doctor`）过门禁；**不扩展 allowlist**、不注入伪造 gate |
| `SQLiteDatabase`（`infrastructure/sqlite/database.py`） | 连接 factory、`BEGIN IMMEDIATE` 事务、`migrate()`（同事务整批幂等）、`schema_version()`、只读 `integrity_check()`/`foreign_key_check()` | 备份快照的一致性来源与全部 DB 校验入口；schema 校验复用 `schema_migrations` 台账（version/name/checksum）与注册表 checksum 漂移判定语义 |
| `SchemaMigration.checksum` + `run_migrations`（`infrastructure/sqlite/migrations.py`） | 每版本稳定 checksum；注册表校验（未知版本/版本空洞/checksum drift 均 fail-closed） | S7-02「schema checksum」校验 = 只读重放既有注册表判定（对比软件注册表与台账、`schema_version()`），**不新写迁移器** |
| `DataPaths` / `paths.py`（`infrastructure/paths.py`） | 唯一真实布局（`db/`、`revisions/`、`media-blobs/`、`staging/`…）、realpath/符号链接防护、`require_within`、原子写原语、单路径组件校验 | 备份范围枚举、恢复 staging 落位与路径防护全部复用其常量/原语；恢复目标防护复用 `os.path.realpath` 后相同/嵌套 fail-closed 语义 |
| `RevisionSnapshotRepository` / `MediaBlobRepository`（`infrastructure/files/`） | 权威 Revision 两文档完整快照 + 内容哈希自洽；媒体 Blob 内容寻址、`get` 校验内容哈希、损坏 fail-closed | 备份/恢复/迁移 verify 的**引用与哈希校验**直接以只读 Repository 指向待校验树执行（逐 Revision 行 `get` 解码、逐 manifest 条目 Blob `get`），不重写 JSON/哈希/损坏判定 |
| product_v1 迁移（`application/migration/product_v1/`：`source_inventory` / `source_payload` / `conversion` / `apply_service` / `run_evidence` / `contracts`） | 源只读盘点与 fd 锚定安全遍历、逐商品确定性转换、`rescan_source_tree`/`report_source_facts_bytes`/`source_facts_match`、整树 apply、run/item 证据、canonical JSON/hash | 统一迁移编排**原样调用**这些服务与 Port；源侧三哈希、run 身份派生、guard 判定、already_migrated 语义一律复用，不在 S7-02 重写 |
| `MigrationTargetSqliteFilesGuard` / `MigrationTargetBootstrapperImpl`（`infrastructure/migration/product_v1/target_guard.py`） | 新空目标 vs 同一 run 受控续跑的 fail-closed 只读判定；bootstrap 例外；路径/DB 双锚定 | 迁移 apply 目标判定原样复用；恢复「新建空数据根」判定复用其 NEW_EMPTY 语义与只读 SQLite/Files 遍历纪律 |
| `MaintenanceWriteGate` / `SystemStateRepository` / `AuditEventRepository` 与 `SystemStateAuditRepository`（`application/system`、`application/audit`、`infrastructure/system`、`infrastructure/audit`） | 持久模式状态；追加式审计；状态+审计同事务原子写 | 备份前读取源运行模式写入 manifest；备份/恢复每次尝试在**外部 evidence report / stdout** 记录（§5.3 模型）；Application audit 仅在显式注入可用管理审计端口且不破坏源/备份/目标时追加；迁移 apply 沿用既有目标侧 run/item evidence 与 audit 语义 |
| `RunEvidence`（migration run/item intent、状态机 pending→completed/needs_review） | 崩溃续跑与重复运行判定的持久证据 | 统一迁移 report 直接落到该证据链；`migration_report_sha256` 面向 `WriteEnablePreconditions` 语义 |
| `RuntimeConfig` / `RuntimeMode`（`config.py`） | 只解析两个数据根环境变量；默认 `MAINTENANCE_READ_ONLY`；不解析模式环境变量 | 备份/恢复/迁移所有实现只经显式注入的配置与临时数据根；实现不读环境变量 |
| CLI 惯例（`cli/product_v1_migration.py`） | stdout 单行 canonical JSON、稳定退出码（0/2/64/70）、公开错误不回显路径/正文 | S7-02 全部新 CLI 沿用同一机器输出与退出码契约（见 §6） |

### 2.2 缺口（S7-02 必须新增，且不与既有逻辑重叠）

| 缺口 | 新增内容（最小、追加式） | 明确不做什么 |
| --- | --- | --- |
| 没有「系统级一致备份」实现（`system.backup` 仅存在于 allowlist token，无服务） | `application/backup/`：manifest/DTO/稳定 reason 合同 + 备份/恢复/校验三个编排服务；CLI 叶子（§6） | 不复制 flock、事务、Repository 损坏判定、迁移转换等既有领域逻辑 |
| 无「备份目录被机器校验且只认 verified」语义 | 备份产出固定布局（§4.1）：`manifest.json` + `manifest.sha256` + 原样 payload 树 + 自动 verify 报告；未通过自动 verify 不落位为正式备份 | 不把「目录复制」当备份；不引入后台守护/定时器 |
| 无「恢复只到新空数据根」命令与 staging/清理 | `restore` 服务 + 同父目录 sibling staging 与失败清理、**根级单次原子激活**；恢复目标防护（§5） | 不做原地覆盖/增量恢复/单商品恢复（单商品恢复=导入并创建新 Revision 属未来设计，不在本阶段）；不做任何逐文件/逐组件落位 |
| SQLite 在线备份原语缺失 | 在 `application/backup` 内用 sqlite3 backup API 的薄封装（经 `SQLiteDatabase` 只读连接获得源、对 staging 新文件落目标），做一致性快照 | 不改动 `SQLiteDatabase` 冻结公开面；不引入 WAL 切换 |
| 无统一迁移编排与「两次确定性比对」工具 | `application/migration/unified/`：编排服务 + 双目标独立跑 + 规范化业务快照抽取与逐项比较 + 统一报告/hash；CLI（dry-run/apply/verify/report） | 不重写 product_v1 服务；不自行开启写入；不扩展 evidence schema（复用 run/item 证据表） |
| 无 S7-04 机器证据装配 | 迁移 verify 输出固定证据集（§8.3）供 S7-04 Codex 授权后直接执行/回填 | S7-04 前不读取正式源、不执行正式 apply |

## 3. 备份合同（一致快照）

### 3.1 语义与前置

- 备份 = 源数据根在**静止点**的机器可验证副本：SQLite 一致快照 + 权威 Files 全量
  manifest/hash + 自动校验，三者同属一个 `backup_id`。
- 备份范围 = 源数据根下**受管权威内容**：`db/commerce-ops.sqlite3`（含同构侧车文件，
  见 3.3）、`revisions/**`、`media-blobs/**`。**默认排除**：`secrets_root`（布局上独立，
  本链路从不创建/读取/复制）、`staging/**`（非权威暂存，可重建）、日志、`.env`、
  凭证/认证缓存、渠道**生产原始响应**（设计已要求 Submission 只存脱敏快照；备份面在
  枚举时对源根内出现任何非受管未知条目/符号链接/侧车以外的额外文件一律 fail-closed
  ``unknown_source_content``，绝不静默纳入）。
- 前置校验（任何写入前，fail-closed）：CLI Admin 上下文；`require_write_allowed(
  context, "system.backup")`；源 `DataPaths` 已初始化且根防护通过；**静止点扫描**：
  以只读连接扫描冻结非终态集合（`mutation_journal`、`product_apply_intents`、
  `channel_jobs`、`submissions`、`submission_attempts` 等表内非终态行，精确状态值集
  以各阶段冻结 schema 为准，实现波次在 Codex 审核下列出清单）——存在任一非终态行 →
  稳定拒绝 `backup_blocked`（reason `in_flight_work` / `recovery_required`，提示先停止
  Worker 并执行既有启动恢复/doctor），**不尝试**在备份路径里恢复或推进任何行；
  运行模式与更新元数据经 `SystemStateRepository.get()` 只读读取并写入 manifest
  （备份可对 maintenance 或 write_enabled 源执行；两者都必须先过静止点扫描）。

### 3.2 冻结顺序（写屏障内的严格次序）

```text
1. CLI Admin + 门禁 + 静止点扫描（3.1）                 # 零写
2. 进入写屏障：GlobalWriteLock（有限 timeout，如 30s；     # 只覆盖 DB 最终提交与文件树枚举
   wait_timeout 稳定上抛）
3. 锁内复核静止点扫描（并发窗口内的新行 → 拒绝并释放）
4. SQLite 在线备份：源只读连接 → sqlite3 backup API → staging db 文件
   （coherent 快照；成功后校验副本 schema_version 与台账 checksum）
5. 锁内枚举权威文件树（fd 锚定/无符号链接；revisions + media-blobs + db 文件），
   记录 (relpath, size, dev/ino) 清单              # stat 级，短
6. 退出写屏障
7. 锁外逐文件：读前/读后 inode+size 复核（变化 → source_drift），O_NOFOLLOW 读内容，
   计算 sha256；blob 文件名必须等于内容 sha256（沿用既有不变量）
8. 在备份 staging 目录按清单复制 payload（复制后再逐文件对副本复核 hash）
9. 写 manifest.json（canonical JSON；含 backup_id、schema_version、源模式与运行元数据、
   清单与逐文件 sha256、DB 台账校验摘要、排除说明），fsync 文件与父目录后落位
   manifest.sha256（manifest 字节的 sha256）
10. 自动 verify：依据 manifest + staging payload 整体执行 §4.4 统一校验，**在内存**
    生成确定性 verify-report（不落盘中间态；见 3.5）
11. 通过 → 写 verify-report.json（fsync 文件与父目录）→ 原子提升为正式备份目录
    （父目录 fsync）；未通过 → 清理 staging，返回 blocked（reason 携带 verify 摘要），
    不产生正式备份
```

- 审计与证据面（备份）：每次尝试在**外部 evidence report / stdout** 记录一条（action
  token `backup.create`、object_id=backup_id）；Application audit 仅在显式注入可用的
  管理审计端口且写入不破坏源/备份时追加（event_id 唯一，重试必须新 id）；审计可用性
  **不是**备份前置条件（与 §5.3 恢复同一模型）。锁等待期间不轮询状态输出。

### 3.3 SQLite 在线备份细则

- 源连接经 `SQLiteDatabase` 只读打开方式（`mode=ro` URI，不创建文件）；目标为 staging
  内新文件，复制完成后**不做任何源侧写入**。
- 复制后立即校验：`PRAGMA integrity_check` 全 `ok`；`PRAGMA foreign_key_check` 空；
  `schema_version()` 与源一致；台账 `(version, name, checksum)` 与软件注册表一致
  （checksum 漂移/未知版本/空洞 → fail-closed `schema_mismatch`）。journal_mode 与侧车：
  源默认 rollback journal；备份时若存在 `-wal`/`-shm`/热 `-journal` 侧车 → fail-closed
  `db_sidecar_present`（拒绝在侧车未决状态下备份，避免静默漏拷），不执行 checkpoint 或
  恢复动作。

### 3.4 Files manifest/hash

- 枚举与读取安全纪律复用既有模式：全部条目用 lstat/`O_NOFOLLOW`/fd 锚定，绝不跟随符号
  链接；`revisions/<product_key>/<revision_id>/{product.json, media-manifest.json}` 与
  `media-blobs/<sha256>` 名称校验沿用 `paths.py` 组件规则；任何符号链接/未知条目/
  非常规文件 → fail-closed。
- manifest 条目：`relpath`、`size`、`sha256`、条目类型（db/revision-doc/blob）。清单覆盖
  全部受管权威文件；**不记录 staging**、不记录 secrets、不记录日志。
- 文件内容在枚举后不可变（既有合同：Revision 一经 promote 不可改写/删除；Blob 无
  delete、同内容幂等、覆盖冲突拒绝），故锁外 hash 安全；逐文件 inode+size 复核把
  「枚举后被替换」竞态转为 `source_drift` 拒绝。

### 3.5 机器 manifest、自动 verify 与完整性规则（无循环）

- manifest 是备份的机器真值：校验方（备份自动 verify、restore 前校验、独立
  `backup verify`、doctor 复用）**只信任 manifest + manifest.sha256**。
- **manifest 只锚定 payload**：`manifest.files` 仅含 db/revisions/media-blobs 条目；
  `verify-report.json` **不纳入** manifest files——自动 verify 在 manifest 之后才产生该
  报告，无法也不应把它自锚定进 manifest（避免循环）。
- **自动 verify（步骤 10）**：依据 manifest + staging payload 完成 §4.4 统一校验中适用
  于备份副本的全部项目，**在内存生成确定性 verify-report**；通过后（步骤 11）才落盘
  `verify-report.json`。任何一项校验失败 → 该备份不成立，不写 report、清理 staging。
- **verify-report 的完整性 = 可重算等价性证明**：独立 verify / restore 前重验对同一
  备份重新执行同一确定性计算（manifest + payload → §4.4 结果 → canonical 字节），再把
  重算结果与落盘 `verify-report.json` **逐字节比较**；报告缺失、不可解析或与重算结果
  不一致 → `corrupt_backup`（fail-closed）。因此无需（也不可能）把 report 的 hash 放进
  manifest——任何对 report 的篡改都在字节比较时暴露。
- 备份目录仍**拒绝其它额外文件**：manifest/manifest.sha256/payload/verify-report.json
  之外的任何条目 → `corrupt_backup`。
- verify 是**只读且幂等**的：不写备份目录、不改变任何 mtime/内容；对同一备份重复执行
  输出字节一致（canonical JSON），可用作 S7-04/05 的复核命令。
- verify-report schema（§4.4/§8.1）**不得包含每次执行易变的字段**（now/耗时/随机 id 等）；
  如需观测时间只能放在**非哈希运行 envelope**（如外层 envelope 文件/文件名/stdout 头），
  绝不进入确定性报告正文，否则重算等价性（字节一致）即被破坏。

## 4. 备份产物布局与统一校验语义

### 4.1 布局与目录不变量

```text
<backup-dir>/<backup_id>/
  manifest.json          # canonical JSON；字段见 §8.2（含 db 台账摘要与逐文件 sha256）
  manifest.sha256        # manifest.json 字节 sha256（64 位小写 hex）
  db/commerce-ops.sqlite3
  revisions/...          # 与源布局同构的权威 Revision 树
  media-blobs/...        # 内容寻址 Blob 树
  verify-report.json     # 自动 verify 的确定性结果（canonical JSON，含 status=verified；
                         # 不纳入 manifest.files；正确性由与 manifest+payload 的
                         # 可重算等价性证明，见 3.5）
```

- 正式备份目录内**只有**上表文件。完整性边界：manifest/manifest.sha256 与 payload
  （db/revisions/media-blobs）直接受 manifest 锚定；`verify-report.json` 缺失/不可解析/
  与确定性重算字节不一致 → `corrupt_backup`；目录中任何额外未知条目同样 →
  `corrupt_backup`（fail-closed），不提供“尽力恢复”。

### 4.2 备份目录位置约束

- `<backup-dir>` 由调用方显式给绝对路径，必须位于源数据根与 secrets_root 之外；
  校验 realpath 不重叠/不嵌套（复用 `RuntimeConfig` 拒绝逻辑语义）。

### 4.3 backup_id、幂等与冲突

- `<backup_id>`：稳定 token（拒绝空白/控制字符/路径分隔符）；建议
  `<label>-<UTC时间戳>`，label 由调用方显式给（校验同 event_id 规则）。同 backup_id
  已存在且 manifest.sha256 相同 → 幂等 no-op 返回既有备份；已存在但内容不同 →
  `ConflictError`（`backup_exists`），绝不覆盖。

### 4.4 统一校验项（备份 verify / restore 校验 / migration verify 共用，冻结）

1. **SQLite 三查**：`integrity_check` 全 `ok`、`foreign_key_check` 空、schema 台账
   `(version, name, checksum)` 与软件注册表一致（含 `schema_version()` 对齐）——任一
   失败分别以 `integrity_failure` / `foreign_key_violation` / `schema_mismatch` /
   `schema_checksum_drift` fail-closed。
2. **Files hash 全量复核**：逐文件 size + sha256 与 manifest 条目一致；读取用
   `O_NOFOLLOW`、文件名/布局按受管规则校验——不一致即 `manifest_mismatch`。
3. **引用完整性（只读 Repository 语义复用，不重写判定）**：每个 `product_revisions`
   行的权威 Revision 快照可完整解码（product.json + media-manifest.json 内容哈希自洽，
   复用 `RevisionSnapshotRepository` 校验）；media-manifest 内每个 blob 引用在
   `media-blobs/` 存在且内容哈希有效（`missing_blob` / `reference_missing`）；blob
   文件名与内容 sha256 不符 fail-closed。

   迁移 verify 额外执行：媒体孤立文件扫描（`unreferenced_blob`，完整迁移的干净 run 必须
   为零）、唯一约束/账本只读复核（复用既有领域只读语义，见 §6.1 verify）与规范化业务
   快照比对（§6.3）。

## 5. 恢复合同（只到新空数据根）

### 5.1 前置与目标判定

- 恢复源 = 一个通过 verify 的正式备份目录（restore 前**重新执行**完整 verify；任何失败
  都不进入恢复）。
- **激活模型（根级原子切换）**：目标数据根的激活只允许**一次原子
  `rename(staging_root, target_root)`**（§5.2/§5.3）。**禁止逐文件/逐组件落位**——任何
  时刻观察者只见「目标不存在」或「完整激活根」，不存在 db 后、revisions 前之类的中间
  半根。
- 目标路径形态与判定：
  - **不存在** → 允许（staging 完成后单次 rename 创建目标根）。
  - **已存在且为空目录** → 仅当调用方显式传入该路径时允许：先取**短时互斥**（复用
    `GlobalWriteLock` 于目标父目录内的固定锁文件 `<parent>/.restore-lock-<目标 basename>`，
    父目录必须真实且无符号链接；该锁文件 0o600、无业务内容，激活后保留在父目录，与数据
    根锁文件同语义），在锁内复核仍为空（含隐藏文件）后，**安全移除空壳**
    （只用受限 `rmdir` 删除该空目录；复核与移除之间出现任何条目 → 移除失败即中止
    `target_not_empty`），随后执行同一次单次 rename。移除空壳后至 rename 前崩溃只留下
    「目标不存在 + 残留 sibling staging」，由下次运行按 §5.2 清理，**绝不出现部分激活根**。
  - **已存在且非空** → 一律 `target_not_empty` 拒绝，**唯一幂等例外**：目标**完整文件
    集合与每项 size/sha256 与该备份 manifest 精确一致**（无多余、无缺失、无漂移）时，
    只读返回 `already_restored`（exit 0；零写：不创建/不删除/不移动目标内任何文件）；
    任何多余/缺失/漂移 → `activation_conflict`，绝不覆盖、绝不“修复”。
- 符号链接防护：目标自身或任意祖先是符号链接 → `target_symlink` /
  `target_ancestor_symlink`；staging 的父目录必须已存在且为真实目录，其路径组件不得为
  符号链接。
- 重叠防护（realpath 语义）：目标不得等于/嵌套**备份目录本身**或调用方显式传入的
  `--forbidden-root`（可重复；运维用它保护正在运行的数据根与 secrets_root，错误不回显
  路径）；恢复报告目录（§5.3 `--evidence-dir`）同样不得与目标/备份/forbidden-root
  重叠。恢复是**离线维护命令**：叶子 CLI 不读环境变量（§7.1），对“正在运行的数据根”
  的保护由 runbook 先停止服务（S7-01 生命周期）+ 显式 `--forbidden-root` 双重承担。
- 备份目录全程**只读打开**（源备份不变性：restore/verify 绝不写、不删、不移动备份目录
  内任何文件；任何对备份目录的写尝试由校验层以只读打开失败 fail-closed）。

### 5.2 sibling staging 与失败清理

- staging 目录 = 目标**同一父目录**下的 sibling：`<parent>/.restore-staging-<nonce>`
  （`0o700`、`mkdir` 独占创建、命名带随机会话 token）；父目录由目标路径推导且必须已
  存在、为真实目录（祖先不得符号链接，路径防护复用 `paths.py` 规则）。**绝不把 staging
  建在目标根内**（避免半根内残留与递归清理风险）。
- 全量复制 payload 到 sibling staging，全程逐文件对**备份 manifest** 复核（size+sha256
  逐字节一致，`manifest_mismatch` 即中止）；复制完成后对 staging 树执行 §4.4 统一校验
  （§5.3）。staging 树内不产生任何符号链接。
- **任何失败（复制/校验/激活前）**：只清理该已知随机命名 sibling staging（受限递归，
  绝不触碰其它路径），父目录恢复原状；目标路径保持「不存在」或「原样未动」（空壳仅在
  §5.1 显式流程中于锁内移除）。清理完成后允许以同一备份重试（重试收敛）。

### 5.3 activate 前校验与 activate

- 在 staging 全部就绪、**尚未 rename 进目标**时，对 staging 树执行 §4.4 统一校验
  （SQLite 三查、Files hash 全量复核、引用完整性；只读 Repository 指向 staging 树，
  校验语义全部复用既有组件）。恢复场景不额外执行业务快照比对（恢复是原样还原，不是
  迁移）。
- 校验全部通过才 activate；任一失败 → 按 §5.2 清理，不产生任何部分目标。
- **activate = 唯一一步**：目标路径不存在时，对目标执行单次原子
  `os.rename(staging_root, target_root)` 并 fsync 父目录；已存在空目录场景按 §5.1
  先在锁内复核为空并移除空壳，再执行同一次 rename。**不存在任何逐组件中间态**；rename
  后目标即完整激活根。并发语义：两个 restore 同时激活同一目标时，先完成者 rename 成功，
  后到者见非空目标 → 按 §5.1 幂等例外只读 `already_restored` 或 `activation_conflict`
  拒绝，绝不覆盖或产生混合内容。
- 恢复本身**不向目标数据根、目标 DB 或备份目录写任何证据**（数据根保持与备份 manifest
  字节级一致的「备份原样」不变式；system_state/audit 随 DB 原样恢复）。恢复证据 = 恢复
  报告（机器 JSON）写入调用方**显式指定**的 `--evidence-dir`（可选；绝对路径、位于目标与
  备份之外，父目录不存在可安全创建）；未指定时只输出 **stdout 单行 JSON**；restore/verify
  **永不修改备份目录**（不存在任何追加/历史文件写入备份）。
- 审计与证据面（与备份同一模型）：每次 restore 尝试（成功/失败/被拒/`already_restored`
  幂等 no-op）都必须记录于外部 evidence report 与 stdout（action=`restore`、
  object_id=backup_id、结果、目标指纹摘要、报告 sha256）；仅当调用方**显式注入**可用
  的管理审计写端口（写入目标/备份/源之外的独立审计存储，不破坏源或目标）时才追加
  Application audit（event_id 唯一，重试必须新 id）。**审计可用性不是恢复前置条件**：
  无注入端口时 restore 照常执行，审计职责由 evidence report 承担，不得以“无审计端口”
  阻塞恢复或伪造成功。
- 恢复成功返回 `status=restored`（exit 0）；幂等例外按 §5.1 只读返回 `already_restored`
  （exit 0，零写）。

## 6. 统一迁移编排合同（dry-run / apply / verify / report）

### 6.1 语义边界

- 统一迁移 = 面向 **S7-04 正式只读切换**的编排壳：**原样复用** product_v1 的
  `run_inventory` / `rescan_source_tree` / 转换计划 / `apply_service` 整树 apply /
  `run_evidence` / `target_guard`，不重写、不复制其领域逻辑；S7-02 只新增「统一命令与
  报告面、两次确定性比对工具、规范化业务快照比较、机器证据装配」。
- 目标数据根全程保持 `MAINTENANCE_READ_ONLY`（默认模式；迁移链路不调用
  `enable_writes`、不改变 system_state）。
- 四种命令语义：
  - **dry-run**：对显式源根 + 显式（脱敏）映射做只读盘点/转换，输出迁移报告与三哈希
    （源 inventory/facts、转换计划）；零写目标（沿用 product_v1 dry-run CLI 语义）。
  - **apply**：只接受显式源根、新的空目标数据根与映射；先 dry-run 等价判定（源可读、
    全部 READY、无 root issue），再走 product_v1 apply_service + target_guard（新空
    目标判定与 bootstrap 例外、锁内二次复核、维护只读复核）。重复运行/续跑/漂移语义
    完全继承 apply_service（`already_migrated`、needs_review 传播、deterministic 身份）。
  - **verify**：对已 apply 目标执行 §4.4 统一校验（含媒体孤立扫描与唯一约束/账本
    只读复核）+ 规范化业务快照抽取与 report 指纹逐项比对，输出 verify 报告；只读、幂等。
  - **report**：装配统一最终报告（§8.3）并输出 `report.sha256`；该哈希即
    `WriteEnablePreconditions.migration_report_sha256` 的比对对象（S7-05 前不消费）。
- **授权边界**：S7-02 实现只针对合成/脱敏 fixture 源（显式 `--source-products-root`
  等参数指向临时根）运行 dry-run/apply/verify/report 全链路并留测试证据；读取正式
  `workspace/state` 与对正式源执行 apply 是 **S7-04 专属动作**，由 Codex 在 S7-04
  单独请求用户授权；本文件冻结的机器证据集（§8.3）即授权通过后的执行清单。

### 6.2 两次确定性比对（frozen 判定语义）

S7-04 正式迁移的机器核心判定，S7-02 以合成源演练并实现工具：

1. **源快照 hash 不变**：同一源树在以下三个时刻输出 `source_facts_sha256`（复用
   `rescan_source_tree` + `report_source_facts_bytes` 的 canonical 字节）逐字节一致：
   apply A 前、apply A 后、apply B 后；任一时刻不一致 → `source_hash_changed` 阻断。
2. **两次独立迁移**：同一源 + 同一映射分别 apply 到**两个独立新建空目标根** T1、T2
   （两个 run 的身份由源指纹确定性派生，天然同 run_id；证据分别落在各自目标 DB）。
3. **逐项比较**：T1 与 T2 的规范化业务快照（§6.3）逐项比较；两 run 的统一报告与三哈希
   必须一致（`plan_hash_mismatch` 阻断）。
4. **零未解释差异**：比较工具输出差异清单；任何差异都必须带稳定差异 code 与可读类别，
   否则该 run 为 `unexplained_difference`；`compare_not_clean` 阻断 S7-04 切换。
5. 重复 apply 到**同一**目标（第三个 run 等价物）继承 apply_service 的幂等/对账语义：
   返回 `already_migrated` 且零新增（Revision/SKU/Audit/evidence/计数器/文件）。

### 6.3 规范化业务快照（用于跨根字节比较）

- 从目标 SQLite 只读抽取，输出 canonical JSON（沿用 product_v1 `canonical_json_bytes`
  的序列化规则：紧凑、键排序、ASCII、拒绝非有限数）。
- 覆盖范围 = 业务事实表（商品/Revision 元数据、SKU 分配与注册、媒体引用、库存/成本/
  渠道运营等各冻结表），**统一排序规则**（主键/自然键升序，先约定后实现，实现波次在
  Codex 审核下列出逐表投影列清单）。
- **排除**（两 run 合法不同的易变面，避免假阳性）：wall-clock 列（created_at/
  updated_at/occurred_at 等）、审计事件、journal/intent/evidence 表中纯时间与自增面；
  相应替换为**确定性计数与哈希汇总**（如 audit 条数、evidence item 哈希链）纳入报告。
- 抽取器对两棵目标树输出字节级可比结果；实现波次必须为排除/包含边界写代表性正反例
  测试（§9），防止漏比业务列或误比时间列。

## 7. CLI 接口、退出码与机器输出

### 7.1 命令叶子（挂到 S7-01 冻结的统一 `commerce-ops` 树；S7-02 只新增下列叶子与其
独立 CLI 模块，不触碰 S7-01 定义的 web/worker/system/user 文件）

```text
commerce-ops backup create  --data-root <源数据根> --backup-dir <绝对路径> [--label <token>]
commerce-ops backup verify  --backup-dir <绝对路径>/<backup_id>
commerce-ops restore        --backup-dir <绝对路径>/<backup_id> --target-data-root <新空根>
                             [--evidence-dir <目标与备份之外的绝对路径>]
                             [--forbidden-root <绝对路径>]...
commerce-ops migration dry-run   --source-products-root <旧products根> --target-data-root <根> --mapping-file <脱敏JSON>
commerce-ops migration apply     --source-products-root <...> --target-data-root <新空根> --mapping-file <...>
commerce-ops migration verify    --target-data-root <已apply目标>
commerce-ops migration report    --target-data-root <已apply目标>
```

- 参数全部显式绝对路径；错误消息与公开输出**不回显路径值/正文/哈希对应内容**。
- S7-02 叶子 CLI 都是**离线维护模块**：不读取环境变量（与 `cli/product_v1_migration`
  惯例一致），每个源/目标路径都由调用方显式给定并通过 §5 类防护校验；接入 S7-01 统一
  `commerce-ops` 入口树时由 S7-01 入口把其运行时语义（如对当前 env 数据根操作）映射为
  这些显式参数，S7-02 模块本身保持 env-free。
- 除 `migration dry-run` 兼容沿用 `python -m commerce_ops.cli.product_v1_migration` 外，
  各叶子由独立模块承载（建议 `cli/backup.py`、`cli/restore.py`、`cli/migration.py`），
  机器输出与退出码与既有 CLI 一致。
- 审计 action token 建议（machine token 形态）：`backup.create` / `backup.verify` /
  `restore` / `migration.dry_run` / `migration.apply` / `migration.verify` /
  `migration.report`；object_type 分别为 `backup` / `restore` / `migration`。这些 token
  是 evidence report 的记录面；Application audit 追加仅在显式注入管理审计端口时发生
  （§5.3）。

### 7.2 退出码与输出（冻结；与 `cli/product_v1_migration.py` 常量一致）

| 退出码 | 语义 | 典型情形 |
| --- | --- | --- |
| `0` | OK / 幂等 no-op | 备份 verified、verify 通过、restore 成功、`already_restored`、report 就绪 |
| `2` | 确定性阻断结果 | verify 有差异/失败、dry-run blocked、源 hash 变化、`compare_not_clean`、备份未过自动 verify |
| `64` | 用法/参数错误 | 未知子命令、缺失/非法参数、目标非空、target 符号链接、重叠 |
| `70` | 未预期内部错误 | 稳定 `internal_error`（不回显 traceback） |

- stdout 恒为**一行 canonical JSON**（status + report_id/backup_id + 报告/错误摘要）；
  错误同样单行 JSON（code/message/details.reason，复用 `CommerceOpsError.to_public` 形状）。

### 7.3 稳定 reason token（本文件冻结；新增须 Codex 审核）

- 备份：`in_flight_work`、`recovery_required`、`source_drift`、`db_sidecar_present`、
  `unknown_source_content`、`backup_blocked`、`backup_exists`、`corrupt_backup`。
- 恢复：`target_not_empty`、`target_symlink`、`target_ancestor_symlink`、
  `target_overlap`、`staging_failed`、`activation_conflict`、`already_restored`。
- 错误仍携带既有 `ErrorCode` 机器值（`invalid_argument` / `conflict` /
  `invalid_state` / `configuration` / `internal_error` 等），上表 reason 为其 details 细分；
  **不新增任何 `ErrorCode` 值**。
- 校验/DB：`integrity_failure`、`foreign_key_violation`、`schema_mismatch`、
  `schema_checksum_drift`、`manifest_mismatch`、`missing_blob`、`unreferenced_blob`、
  `reference_missing`、`unverified`。
- 迁移比较：`source_hash_changed`、`plan_hash_mismatch`、`unexplained_difference`、
  `compare_not_clean`、`already_migrated`（复用既有状态值）。
- 锁/参数语义复用既有模块 reason（如 `wait_timeout`、`lock_path_not_absolute`），不新增。

## 8. 报告 schema 与 hash

### 8.1 canonical JSON 规则（冻结）

- 所有机器文件（manifest、verify/report、restore 报告、迁移报告）用同一 canonical
  规则：UTF-8 字节、键递归排序、紧凑分隔符、拒绝 NaN/Infinity（与 product_v1
  `canonical_json_bytes` 完全同算法）。备份 manifest 序列化器为 `application/backup`
  内部新增的小工具（编码工具，非领域逻辑复制）；迁移报告复用 product_v1 canonical 函数。
- 任何「sha256」= sha256(canonical JSON 字节) 的 64 位小写 hex。
- **确定性不变式**：可重复执行的机器输出（verify-report、重复 `backup verify` 等）
  schema 不得包含每次执行易变的字段（now/耗时/随机 id 等）；观测时间等元数据只能放
  在**非哈希运行 envelope**（外层 envelope 文件/文件名/stdout 头），不进入确定性报告
  正文，否则重复执行字节不稳定即破坏该输出的复核语义（§3.5）。

### 8.2 备份 manifest（`schema_version: 1`，字段冻结）

```json
{"schema_version": 1,
 "kind": "commerce-ops-backup",
 "backup_id": "<token>",
 "created_at": "<UTC ISO8601>",
 "source_data_root": "<canonical realpath; 备份工件内部字段，错误消息永不携带>",
 "source_runtime_mode": "maintenance_read_only|write_enabled",
 "database": {"relpath": "db/commerce-ops.sqlite3", "size": 0, "sha256": "<hex>",
              "schema_version": 0, "ledger": [{"version":1,"name":"...","checksum":"<hex>"}]},
 "files": [{"relpath": "revisions/<pk>/<rid>/product.json", "size": 0,
            "sha256": "<hex>", "kind": "revision-doc|media-blob|db"}],
 "counts": {"files": 0, "revisions": 0, "media_blobs": 0},
 "exclusions": ["staging", "secrets", "logs"]}
```

- `manifest.sha256` = 上表 canonical 字节的 sha256（自校验锚点）。
- `files` 只锚定 **payload**（db/revisions/media-blobs）；`verify-report.json` 不入
  manifest.files——其完整性由 §3.5 的可重算等价性证明保证（无循环）。

### 8.3 统一迁移最终报告（`schema_version: 1`）与 S7-04 机器证据集

```json
{"schema_version": 1, "kind": "commerce-ops-migration-report",
 "run_ids": ["<A>", "<B>"], "mode": "apply",
 "source": {"products_root": "<canonical>", "inventory_sha256": "<hex>",
            "facts_sha256": "<hex>", "facts_sha256_after_a": "<hex>",
            "facts_sha256_after_b": "<hex>"},
 "mapping_file_sha256": "<hex>",
 "conversion_plan_sha256": "<hex>",
 "targets": {"T1": {"data_root": "<canonical>", "run_sha256": "<hex>",
                    "business_snapshot_sha256": "<hex>", "verify": {}},
             "T2": {}},
 "compare": {"identical": true, "difference_count": 0, "differences": []},
 "counts": {"products": 0, "revisions": 0, "skus": 0, "media_blobs": 0,
            "audit_events": 0, "evidence_items": 0},
 "verification": {"integrity": "ok", "foreign_keys": [], "schema": "current",
                  "media_references": {"checked": 0, "missing": 0}}}
```

- 报告 sha256 = 上述 canonical 字节的 sha256；`commerce-ops migration report` 输出该
  报告并落盘 `report.json` + `report.sha256`（落盘位置显式给定，属运维工件，不在数据根）。
- **S7-04 授权后机器执行清单（证据集，frozen）**：源全量清单/大小/hash（含三时刻
  facts hash）→ 复制到新空数据根 → 双目标独立 apply 两次（§6.2）→ 逐项 compare 零差异
  → 两目标 SQLite integrity/外键/唯一约束（schema/registry 重派生）→ 媒体引用与孤立
  文件 → 规范化业务快照逐项比较 → 统一 report + sha256。任何错误/未解释差异/未知状态/
  损坏媒体都阻止切换（17.2/17.3）。本清单的**工具链**在 S7-02 用合成根实现并留下测试
  证据；正式执行本身只发生在 S7-04。

## 9. 实现拆分（可并行）与故障测试

### 9.1 波次与写集（每波独立 worktree/合同；串行屏障标 ⛔）

| 波次 | 内容（建议最小写集） | 依赖 |
| --- | --- | --- |
| C0 | `application/backup/contracts.py`：manifest/DTO、稳定 reason、backup_id/label 清洗、canonical 序列化小工具；备份目录布局常量 | 无（先行冻结共享合同） |
| B1 | `application/backup/service.py`（create）：§3 全顺序 + 静止点扫描 + 自动 verify 装配 + audit | C0 |
| B2 | `application/backup/restore.py` + `verify.py`：§5 恢复（staging/清理/校验/activate）与备份 verify（§4.4，含供迁移 verify 复用的统一校验原语） | C0（verify 先于 restore 需要的最小只读校验集可并入 C0 波次核对） |
| B3 | `cli/backup.py`、`cli/restore.py` + 故障/幂等测试 | B1、B2 |
| M1 ⛔ | `application/migration/unified/`：编排 + 双目标跑批 + 规范化快照抽取/比较 + report 装配 | B2（复用 §4.4 校验原语）；产品侧复用冻结服务；与 B1/B3 无文件重叠可并行 |
| M2 ⛔ | `cli/migration.py`（apply/verify/report）+ 合成源两次确定性/幂等/故障测试 | M1、B2 |
| Barrier ⛔ | S7-02 相关全量回归 + 安全扫描 + S7-01/S7-02 CLI 合并检查（不触碰 S7-01 写集文件） | 全部 |

- 写集重叠规则：`application/backup/**`、`application/migration/unified/**`、`cli/*` 新
  模块、`commerce-ops/tests/**` 新增测试文件彼此不重叠即可并行；同一文件/共享合同
  （C0、`application/backup/__init__.py`、CLI 入口注册处）设串行屏障。
- 生产写门禁不变：所有实现测试显式设置临时 `COMMERCE_OPS_DATA_ROOT` 与
  `COMMERCE_OPS_SECRETS_ROOT`；从仓库根限定运行
  `uv run --project commerce-ops pytest -q commerce-ops/tests`。

### 9.2 代表性故障/边界测试（正反例；合成临时根）

- **备份**：静止点存在非终态行（pending mutation/running job）→ blocked(reason 精确)；
  锁竞争超时（`wait_timeout`）；枚举后文件被替换/尺寸变化（`source_drift`）；`-wal`/
  `-shm`/热 `-journal` 侧车存在；源根出现未知文件/符号链接（`unknown_source_content`）；
  复制中断/磁盘满（staging 清理、不产生正式备份）；同 backup_id 幂等 no-op 与内容不同
  冲突；verify 重复执行输出字节一致且备份目录 mtime/内容零变化（幂等+不变性）；篡改/
  删除/字节漂移 `verify-report.json` → 独立 verify 重算比对失败 → blocked +
  `corrupt_backup`；目录出现额外未知文件 → `corrupt_backup`。
- **恢复**：目标非空/隐藏文件非空 → `target_not_empty`（除非整树+每项 hash 与 manifest
  精确一致 → 只读 `already_restored`）；目标自身或祖先为符号链接；目标与备份目录/
  `--forbidden-root` realpath 重叠；**sibling staging 写一半被杀**（清理 staging，目标
  保持不存在/原样，无半根）；**activate（rename）前 kill**（目标不存在或空壳已移除，
  残留 sibling staging 由下次运行清理收敛，无部分激活根）；**rename 后 kill**（目标已是
  完整激活根，重复 restore → `already_restored` 零写判定；目标被篡改 →
  `activation_conflict` 不覆盖）；已存在空目录场景（锁内复核空 → 移除空壳 → 单次
  rename，移除与 rename 之间崩溃只留 staging）；DB 副本 integrity/FK/schema 任一失败 →
  中止清理；**备份目录只读不变**：restore/verify 后备份目录无任何新增/变更（hash 前后
  一致），evidence 报告只写入 `--evidence-dir`/stdout。
- **统一迁移**：dry-run 两次输出字节一致；双目标独立 apply 三时刻源 facts hash 不变、
  业务快照逐项一致（含故意注入一列漂移 → `unexplained_difference`/`compare_not_clean`）；
  同一目标重复 apply `already_migrated` 零新增；源在 dry-run 与 apply 之间漂移 →
  `source_hash_changed` 阻断；关键中断点（evidence 建档后、媒体 put 后、finalize 前）
  由既有 apply_service 恢复语义收敛（复用其证据测试，不重复实现）；规范化快照排除/
  包含边界的正反例（时间列不参与字节比较但计数参与）。
- 全部断言退出码（0/2/64/70）、单行 canonical JSON 形状与稳定 reason；公开输出不含
  路径/正文/哈希对应内容；敏感目录零接触。

## 10. 完成门槛（S7-02）

- §2 盘点结论落地：备份/恢复/迁移实现全部消费既有组件，代码审查确认无领域逻辑复制
  （无重复 flock/事务/Repository 损坏判定/转换/guard 实现）。
- 备份：合成数据根（含代表性 revisions + blobs + audit）备份 → 自动 verify 通过 →
  独立 `backup verify` 重算结果与落盘 `verify-report.json` 字节一致；篡改/删除/损坏
  `verify-report.json`（或字节漂移）→ 重算比对失败 → blocked + `corrupt_backup`；篡改
  payload 任一文件/缺文件/目录出现额外未知文件 → blocked + `corrupt_backup`。
- 恢复：备份恢复到新建空根后与 manifest 逐字节一致（含 SQLite 三查、引用完整性），且
  **只经单次根级原子 rename 激活**（无逐组件中间态）；目标非空/符号链接/重叠/中断清理/
  activate 前后 kill/重复恢复等正反例全部通过；备份目录 hash 前后不变（restore/verify
  零写）；evidence 报告写入目标与备份之外的 `--evidence-dir`/stdout。
- 统一迁移：合成旧商品源完成 dry-run/apply(T1)/apply(T2)/verify/report 全链路，两次
  确定性比对零差异、三时刻源 facts hash 一致、报告 sha256 稳定；目标保持
  `MAINTENANCE_READ_ONLY`；无任何写门禁/allowlist/依赖变更。
- CLI：新叶子退出码与单行 JSON 合同测试通过；S7-01/S7-02 CLI 合并检查无冲突。
- 证据：S7-02 相关定向测试 + 相关全量回归（分层门禁）通过；本文件声明范围内未读取
  正式数据/凭证、未启用写入。

## 11. 越界与门禁声明（S7-02 全程）

- 允许写集：`commerce-ops/src/commerce_ops/application/backup/`、
  `application/migration/unified/`、对应 CLI 新模块、`commerce-ops/tests/**` 新增测试；
  任何对既有冻结文件（如 `SQLiteDatabase`、`write_gate`、`target_guard`、product_v1
  模块、`MAINTENANCE_READ_ONLY_ALLOWLIST`）的修改都需要 Codex 单独审核并说明必要性，
  S7-02 默认**只追加新文件**。
- 禁止：读取/复制正式 `workspace`/state/secrets/`.env`/token/订单/日志/媒体；生产 API；
  改写主分支；`enable-writes`；改变数据根、依赖、认证、生产 gate。
- 本文件是合同（plan）交付物，不包含任何真实运行态内容；示例均为合成/无效占位值。
