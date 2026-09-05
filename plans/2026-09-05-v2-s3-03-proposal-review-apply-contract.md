# V2 S3-03 Proposal / Review / Apply 细化合同

## 1. 范围与实施屏障

本合同细化 V2 总设计的 S3-03，不改变 Product、Revision、SKU、Product Type、
媒体或生产写门禁的既有权威边界。

实施分三步：

1. S3-03A 冻结纯 Application 合同、canonical codec 与审核编辑状态机。
2. S3-03B 与 S3-03C 在 A 合并后并行：B 实现 SQLite 临时态仓储；C 实现
   Proposal 到首次 `ProductApplyRequest` 的确定性编译与前置校验。
3. S3-03D 只做组合服务与集成门禁：同一幂等请求不得重复 Product/SKU，成功后
   才清理 Intake 临时资料，失败保留全部临时资料。

S3-03 不实现 Web 页面、HTTP 路由、Worker 调度或 Stage 4 媒体编辑能力。

## 2. Intake Session 与状态

一个 `IntakeSession` 只对应一个待创建 Product。状态固定为：

- `DRAFT`：已有输入但没有可审核 Proposal。
- `AI_RUNNING`：当前 AI Run 正在运行；保留原审核稿但禁止修改其输出字段。
- `REVIEW`：当前 Proposal 可编辑、可校验。
- `NEEDS_REGENERATION`：Product Type 已改变；旧的类型字段与维度已清除，禁止 Apply。
- `APPLYING`：已受理一次 Apply；重复调用只允许按相同幂等身份重放。
- `APPLIED`：已生成正式 Product、首个 Revision 与 SKU。
- `ABANDONED`：已放弃；不能恢复写入。

Session 必须保存：`session_id`、`created_by`、`status`、乐观并发 `version`、
临时 `input_text`、`input_manifest_json`、可选当前 Proposal、可选
`source_revision_id`、当前或最近一次 AI Run 审计，以及与当前 Proposal 对应的成功
AI Run 来源审计。`begin_apply` 进入 `APPLYING` 时必须同时冻结
`mutation_id/apply_idempotency_key`；`product_key/revision_id` 只在成功后记录。AI Run
审计至少保留 run ID、冻结 Profile 摘要、终态、起止时间、错误/警告和模型原始文本；
不得保存 credential 或 secret。失败或取消的后续 Run 可以成为最近一次审计，但不得
覆盖当前 Proposal 的成功来源审计。原始图片 bytes 不进入 SQLite，manifest 只允许隔离区相对路径。
`input_text` 和模型原始文本不进入正式 Revision、公开错误或普通日志。

状态变更只返回新的不可变对象。非法状态、错误版本、迟到 AI 结果、APPLIED 后编辑
全部 fail-closed。失败或取消 AI Run 保留原 Proposal；只有成功且 Schema 合法的
完整新 Proposal 才整体替换旧稿。

## 3. Proposal 数据合同

### 3.1 通用规则

- 正式业务文本和值使用 `es-CL`；中文只用于字段名、解释、依据摘要和警告。
- 受控值保存稳定 code 与西语显示值；任意结构化字段值用严格 canonical JSON 表达，
  禁止 binary float、重复 key、非 object 顶层或非有限数。
- AI 建议与人工当前值分开保存。人工编辑后必须保留 `original_ai_value_json`，并标记
  `manually_edited=true`；不提供逐项接受状态。
- AI 生成的 price、cost、stock、publish decision 不得出现在 Proposal。
- 置信度只允许 `HIGH/MEDIUM/LOW`；低置信度不是 Apply Error。

### 3.2 字段建议

每个 `ProposalField` 至少包含：

- 稳定 `field_key`。
- 当前 `value_json` 与 AI 原始 `original_ai_value_json`。
- `label_zh`、`explanation_zh`。
- `confidence`。
- 有序 `evidence`，每项含稳定 `evidence_type`、不透明 `source_id` 和中文摘要。
- 有序 warning code。
- `manually_edited`。

字段按所在 Product、Style 或 Variant 的容器确定 scope，不在字段本身重复保存可冲突
owner。所有序列保持用户审核顺序，codec roundtrip 不得重排 Style、Variant 或媒体。

### 3.3 商品结构

`ProposalDraft` 必须表达：

- `ai_run_id`、`product_type_key`、`adapter_version`、`product_key_candidate`、
  `name_es`、`initial_hero_version_name`（默认建议“首版主图”）、Product 字段。
- 至少一个 `DraftStyle`；Style 有临时 ID、可编辑西语名称、字段和有序 Variant。
- 每个 `DraftVariant` 有临时 ID、可编辑审核名称、至多一个 color 当前选择、至多一个
  size 当前选择、字段、有序主图和详情图媒体 ID。每个维度分别保存 AI 原始建议、当前
  值、置信度、依据、警告与人工编辑标记；不保留没有选中值的多候选集合。
- 有序未采用媒体 ID、Proposal 级 Warning/Error、生成时间。

临时 ID 只在 Intake Session 内稳定，不是正式 `product_id/style_id/variant_id`。
正式 ID、key 与 SKU 只能在 Apply 编译阶段由确定性系统生成。

## 4. 审核编辑状态机

S3-03A 必须提供不可变编辑操作：

- 编辑商品名、product key 候选、初始主图版本名和任意建议字段。
- 创建、重命名、删除 Style；创建、重命名、删除 Variant；在 Style 间移动 Variant。
- 在未采用、主图、详情图之间移动媒体；同一媒体可以复用绑定，但同一 Variant 内同一
  角色不得重复，顺序必须显式。
- 合并 Variant：调用方显式指定保留目标与待合并项；字段或维度冲突不自动猜测，必须
  返回稳定冲突错误。
- 拆分 Variant：调用方显式提供新临时 ID、名称和需要移动的媒体；不复制隐含事实。

删除结构只影响临时审核稿，不是正式 Product 归档。结构始终至少保留一个 Style 与
一个 Variant；无法满足时拒绝该次编辑而不是留下非法半状态。

更换 Product Type 时：

- 保留 `name_es`、`product_key_candidate`、初始主图版本名、Style/Variant 审核名称、
  媒体绑定、未采用媒体和原始输入 manifest。
- 清除 Product/Style/Variant 的类型字段、Variant color/size 选择、旧校验结果。
- 写入调用方明确给出的新 `product_type_key/adapter_version`，状态进入
  `NEEDS_REGENERATION`；禁止 Apply，且不得把旧字段静默映射到新类型。

## 5. Repository Port

Application 层冻结 `IntakeSessionRepository`：

- `create(session)`：`session_id` 唯一。
- `get(session_id)`：不存在返回 `None`。
- `save(session, expected_version)`：仅当数据库当前版本等于 expected version 时原子
  更新，并将版本精确增加 1；冲突返回稳定 Conflict。
- `get_by_mutation_id(mutation_id)`：支持 Apply 重放检查。

Repository 不负责授权、AI、Product Apply、清理文件或读取环境变量。SQLite 只保存
canonical JSON；坏行、非 canonical JSON、未知 enum 或不变量破坏均 fail-closed，
不得修复或猜测。

## 6. 首次 Apply 编译与门禁

S3-03C 只做纯确定性编译，输出 `PreparedIntakeApply`，不得自行写 Repository。
该计划包含既有 `ProductApplyRequest`、独立 `InitialHeroVersionIntent`、采用媒体集合和
成功后清理引用；不能向既有 Product Revision codec 注入私有字段：

- 只接受 `REVIEW` Session；`NEEDS_REGENERATION`、AI 运行中或终态均拒绝。
- Product Type 必须由 `(product_type_key, adapter_version)` 精确命中 Registry。
- Proposal Error 必须为零；有 Warning 时调用方必须显式 `warnings_confirmed=true`。
- 使用 Product Type `ProductValidator` 校验必填事实、维度、唯一性与媒体要求。
- 每个活动 Variant 必须至少绑定 1 张主图和 1 张详情图；低置信度本身不阻断。
- `product_key_candidate` 必须是无空格的小写 ASCII kebab-case；重复 key 由注入的
  Registry/allocator 确定性追加序号，不由 AI 决定。
- 使用 `source_revision_id` 做乐观并发；新商品必须为 `None`。若 key 已有正式 Revision
  或 source 不匹配，必须在任何持久化前拒绝。
- 所有正式 ID、revision ID、mutation ID、`hero_version_id` 和 SKU basis 均由注入的
  确定性 Port/调用方提供或生成；测试使用固定值，不依赖随机时间。初始主图 intent
  必须自包含 `hero_version_id`、`product_key`、版本名与全量活动 Variant 绑定，不能在
  提交阶段临时发明正式身份。
- 初始主图版本名称在 Apply 前执行 V2 统一规则：长度 1–60，不允许任何 Unicode
  空白，只允许中文/西班牙语等 Unicode 字母、数字、`-`、`_`；失败不得进入 pending。
- Product snapshot 使用 product-core canonical JSON；其中 Variant 有序详情图和媒体
  manifest 继续完全遵循既有 product-core codec。初始主图版本不得塞入该严格 manifest，
  而以独立不可变 intent 表达版本名及每个活动 Variant 恰好一张主图的内容寻址绑定。
- S3-03D 只为初始版本增加最小持久化与 Product Apply UoW 扩展，使其与首个 Revision、
  SKU 和 Audit 属于同一 mutation 的可恢复提交；不在 S3-03 实现版本切换、编辑、归档
  或渠道发送，这些仍属于 Stage 4。
- 全部 SKU 初始库存为 0；S3-03 不写库存表、不接受价格、成本或发布决定。

## 7. 组合与提交语义

S3-03D 的组合服务顺序固定：

1. 读取 Session 并检查 actor/capability、状态、乐观版本、幂等键与 Warning 确认。
2. 纯编译并完成 Product Type/媒体/Revision 前置校验，得到
   `ProductApplyRequest + InitialHeroVersionIntent`。
3. 将 Session 以 compare-and-swap 标记 `APPLYING`。
4. 复用既有 `ProductApplyExecutor` 流程，并以最小 intake 扩展把初始主图 intent 纳入
   pending/finalize；全局写锁、维护只读门禁、Revision、Files、SKU、Audit 与重放语义
   不得另写第二套。finalize/recovery 以请求 `ExecutionContext.actor` 和执行器同一显式
   时钟生成创建者/创建时间，并把初始版本提交为 `READY`。
5. Product Apply 成功后原子记录 `APPLIED` 终态；相同 mutation/idempotency 重放不得
   重复 Product、Revision 或 SKU。
6. 只有正式 Revision 与媒体 manifest 已 durable 且 Session 已记录 APPLIED 后，才对
   原始自然语言、文档、未采用媒体与临时推理副本执行 best-effort 清理；Session 中
   `input_text` 必须清空，只保留最终 Apply 对应的最小 AI Run 审计。

任何失败都不得清理临时资料。若 Product Apply 已成功而 Session 终态记录失败，恢复
必须通过 mutation journal 重放后补记 APPLIED，不能再次创建 Product/SKU。

`REVIEW -> APPLYING` 的同一次 CAS 还必须保存最小 Apply 计划检查点：已分配的
`product_key`、`revision_id`、`hero_version_id` 与覆盖 Product snapshot、SKU intent、
Hero intent、mutation/context 的 canonical `apply_plan_sha256`。这是为了封闭“Session
已进入 APPLYING、Product pending 尚未落库”之间的崩溃窗口：此时重试必须以保存的
`product_key` 重建计划并严格核对哈希，不能再次运行可产生不同后缀的 key 分配结果。
APPLYING/APPLIED 均保留该检查点；不同正式身份、不同计划哈希或不同
mutation/idempotency 的重试一律在任何正式写入前冲突。该检查点不包含价格、库存、
成本、发布决定、媒体 bytes、原始自然语言或模型 raw text。

### 7.1 S3-03D 最小持久化边界

S3-03D 只增加首次入库不可缺少的主图版本持久化，不提前实现 Stage 4 的克隆、编辑、
归档、删除、渠道选择或界面：

- `InitialHeroVersionIntent` 是 Product Apply 的独立附加意图，但必须纳入同一个
  `mutation_id`。pending 事务同时保存 Mutation intent、SKU intent 与 Hero intent；
  缺失、损坏或重放不一致全部 fail-closed。
- SQLite migration 8 追加 `product_initial_hero_intents`、`hero_versions` 与
  `hero_version_bindings`。版本基础身份与创建审计不可改写；名称以应用层 Unicode
  `casefold()` 派生 `name_key`，并由数据库强制 `(product_key, name_key)` 唯一。
- 状态仍采用 `DRAFT -> READY -> ARCHIVED`。首次 Apply 在同一 SQLite finalize 事务
  内先建立完整绑定再提交为 `READY`；S3-03 不公开 DRAFT 编辑或 ARCHIVED 操作。
- 每条初始绑定固定 `sort_order=0`；同一版本内每个活动 Variant 恰好一条绑定，内容
  只引用 64 位小写 SHA-256。完整覆盖由编译器和 UoW 双重校验。
- 正常 finalize 与 mutation recovery 的 `resume_success` 都必须在写 Revision、全量
  SKU、Audit、journal completed 的同一事务中创建或严格核对初始 Hero Version。
  `created_by` 从持久 MutationIntent 的 `ExecutionContext.actor` 派生，`created_at`
  使用执行器传入的同一个显式 `completed_at`，不得在 Repository 内另读时钟。
- 无 Hero intent 的既有 Product Apply 与 Product V1 离线迁移保持原行为；离线迁移
  目标守卫识别 migration 8 的表结构，但要求三张 Hero 表始终零行。

### 7.2 媒体与 Session 恢复边界

- Intake 编排在 Session 仍为 REVIEW 时先读取并校验所有已采用媒体的临时 bytes，
  内容哈希必须等于 `MediaFact.sha256`；随后 CAS 为 APPLYING，再把媒体幂等写入统一
  `MediaBlobRepository`，最后调用既有 `ProductApplyExecutor`，不得另写提交链路。
- 内容寻址媒体允许在 Product pending 前形成无害孤儿 blob；不提供删除，重试重复
  `put` 必须返回相同 SHA-256。任何缺失、哈希不符或存储违约都保留 APPLYING 和临时
  资料，供同一 mutation/idempotency 重试。
- APPLYING 重试必须使用同一 mutation/idempotency。若 journal 不存在则继续首次
  提交；若 pending 则调用既有定向 recovery；若 completed 则以 Product Apply 重放
  结果补记 Session APPLIED。不同身份一律冲突。
- Product Apply 成功后先 CAS 保存 APPLIED，再单独 CAS 清空 `input_text`，最后按
  `session_id` best-effort 清理整个 Intake 临时命名空间。清理失败不得回滚正式结果，
  必须返回稳定 warning；重放 APPLIED Session 时允许再次执行未完成的文本清空和
  临时区清理，但绝不重新编译或创建 Product/SKU/Hero Version。

### 7.3 S3-03D 组合服务合同

S3-03D 提供单一 `IntakeApplyService` Application Service，不增加 HTTP、CLI、Worker
或 infrastructure 实现。公开输入 `IntakeApplyCommand` 至少携带 `session_id`、
`expected_version`、`mutation_id`、`ExecutionContext`、`IntakeIdentityPlan`、
`MediaFact` 集合、`warnings_confirmed` 与可选 `change_reason`；幂等键只取自
`ExecutionContext.idempotency_key`，缺失即在任何 IO 前拒绝。服务必须在读取/写入
Session 前检查 `Capability.PRODUCT_WRITE`，Viewer 不得把 Session 推进为 APPLYING。

组合服务只依赖以下既有 Port/服务和一个最小临时区 Port：

- `IntakeSessionRepository`、`ProductApplyExecutor`、`MutationRecoveryService`、
  `MediaBlobRepository`、显式时钟，以及 S3-03C 的 Product Type、product key、
  snapshot factory 依赖；不得导入 SQLite、Files 实现或环境变量。
- `IntakeTemporaryStorage` 只暴露
  `read_media(session_id, media_id) -> bytes | None` 与幂等
  `cleanup_session(session_id) -> None`。公开错误不得回显路径、文件名、bytes 或输入正文。
- `compute_intake_apply_plan_sha256(PreparedIntakeApply)` 使用带 schema 标识的 canonical
  JSON 计算 64 位小写 SHA-256，覆盖 Product snapshot 内容哈希、完整 SKU canonical
  intent、完整 Hero canonical intent，以及 Mutation intent/ExecutionContext 的全部
  确定性字段；不包含媒体 bytes、临时路径、原始自然语言、清理引用或时钟。

首次 REVIEW 路径固定为：读取并核对 `expected_version`；纯编译；按 Proposal 遍历顺序
去重收集全部已绑定媒体，从临时区各读取一次并以实际 bytes 重算 SHA-256，任一缺失、
类型违约或哈希不符都在 CAS/Blob/Product 零写入时失败；计算计划哈希；调用
`begin_apply` 并以原版本执行一次 CAS；随后仅把已验证并缓存的采用媒体 bytes 幂等
`put` 到统一 Blob Repository，返回哈希必须与事实一致；最后调用既有
`ProductApplyExecutor`，不得复制其锁、门禁、pending/finalize 或恢复算法。

APPLYING 重试必须先核对 mutation/idempotency 与已保存 product/revision/hero 身份；
使用已保存 `product_key` 的只读固定 allocator 和同一 Proposal/身份映射重建计划，
不得再次调用可分配新后缀的 allocator。重建哈希必须逐字节等于检查点，漂移时在任何
新 Blob/Product 写入前冲突。之后重复媒体验证/幂等 put；Product executor 若报告
`pending_recovery_required`，只允许调用 `MutationRecoveryService.recover_one` 后再让
同一 executor 做严格重放，不得自行判断持久证据或伪造完成结果。

只有 Product result 为 COMPLETED 才可把同一 Session CAS 为 APPLIED；并发 CAS 冲突时
只允许重读并接受已经以同一 mutation/计划身份持久化的 APPLIED，不得覆盖。随后单独
CAS 清空 `input_text` 并 best-effort 清理整个临时命名空间，任一清理失败只设置稳定
`cleanup_warning`，不回滚 Product 或 APPLIED。APPLIED 幂等重放只核对 capability、
mutation/idempotency 与持久身份，然后重试文本/命名空间清理并返回原正式身份；不得
重新编译、读取/写入媒体 Blob、执行 Product Apply 或分配新身份。Product result 为
NEEDS_REVIEW、恢复失败、检查点漂移、错误身份或未知异常均保留 APPLYING 与全部临时资料。

## 8. 验收最小集

- DTO/codec 构造、canonical roundtrip、坏 JSON/未知字段/重复 key/非法值拒绝。
- 全部结构编辑正反例、Product Type 切换清理、迟到 AI 结果、人工编辑保留原建议。
- SQLite create/get/CAS、并发冲突、损坏行、迁移幂等与失败回滚。
- Proposal 到 Product/Revision/SKU 的确定性编译；缺 Adapter、缺必填、媒体不足、
  Warning 未确认、错误 source revision 全部零写入。
- Apply 成功、同幂等重放、Product Apply 成功后 Session 补记恢复、失败不清理、成功后
  清理失败不回滚正式数据。
- 只使用显式临时数据根与 fake/内存 Port；不得读取正式 state/secrets 或访问网络。
