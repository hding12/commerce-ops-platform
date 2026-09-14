# Mercado V2 发布遗漏 Description 紧急修复合同（2026-09-14）

> 角色：本文件是本轮**已授权**的最小修复合同（任务 `2026-09-14-description-hotfix`），
> 不替代 V2 权威设计合同（`plans/2026-09-02-commerce-ops-platform-v2-design.md`）与
> 实施计划。本文件只描述 Description 修复的最小闭环，不展开完整发布重构。

## 1. 根因（已确认）

- `mercado_payload` 编译的 create-item payload **不含 description**（官方 create item
  文档无此字段；描述经独立资源维护）。
- V2 首版 `adapter.publish` 只 `POST /items`，Worker 随即把 Submission 记为成功，
  因此「发布成功」但描述从未写入。
- 旧实现 `mercado-ops core/publish_create.py::_post_setup` 已有独立步骤：`POST
  /items/{id}/description`（body `{"plain_text": ...}`），失败再 `PUT`，并读回核对。
- 若把描述写与 item 创建放在**同一次** `adapter.publish` 调用里连续两次写、统一返回
  成功/失败，则「item 已创建、描述失败」会丢失外部 ID → 明确禁止。

## 2. 修复合同（最小完整闭环）

### 2.1 独立冻结的描述 payload

- 新 schema token：`mercado.item-description.v1`；文档恒为
  `{"plain_text": <纯文本>}`（键名 `plain_text`）。
- 文案来源：**已确认计划**的 `ListingContent.description`（计划仅在 `draft` 可编辑，
  确认即冻结），经 `normalize_description_plain_text` 转换为渠道纯文本：受控 Markdown
  子集（标题 `#`、`*`/`-`/`+` 与有序列表标记、引用 `>`、强调/行内代码、链接/图片
  语法、水平线、围栏代码标记）确定性去标记并保留段落；统一换行、去行尾空白、
  折叠连续空行、去首尾空行；上限 20000 字符为**本地**护栏（渠道侧官方上限由渠道
  文档决定，不假设），超限不静默截断而是拒绝。
- Worker 只发送 `FrozenPayload.payload_bytes`（逐字节冻结），绝不重新读取草稿或最新
  内容。旧 publish payload 完全不变（`publish` 仍只有一次 `POST /items`）。
- **Item POST 前验证可编译**：发布门禁（`DESCRIPTION_INVALID`，PLAN 范围）对渠道
  支持描述的发布在创建 item **之前**校验确认描述可归一/冻结；不可编译则 fail-closed
  阻断，不创建 item（描述在 item 创建后由独立步骤补写，否则会产生缺描述的新 item）。

### 2.2 独立步骤（复用既有 Submission/Job；无需新表）

- 描述步骤 = 一条**独立** `Submission`（`operation=update` + 描述 schema）+
  一条独立 `Job`（`job_type=channel.description`）；身份由来源 publish Submission
  派生：`<publish_submission_id>.description`（重试序号 `.1`、`.2`…）。
- 生成时机：item 创建成功、外部 ID 与占用落库的**同一事务**内由
  `ChannelStore.finalize_execution` 的 `description_submission` / `description_job`
  参数植入（新增可选参数，向后兼容）；**创建结果为 UNKNOWN 后只读对账确认存在**
  的对账终态路径派生**同一个**描述步骤 id，两条路径收敛一致。
- **绝不因描述失败回滚 item 创建**：描述步骤植入失败只回滚保存点
  （`SAVEPOINT description_step`），item 创建 / 外部 ID / 占用照常提交；缺失由显式
  补齐入口恢复。Worker 侧生成也先做纯校验，校验失败（数据漂移/渠道不支持）返回
  `None`，不影响发布终态。
- 描述步骤**不**应用价格/库存 payload、不产生 `SkuOccupancyEffect`、不修改 Listing、
  不重新创建 Item。

### 2.3 渠道执行语义（Adapter 描述写面）

新增（**不进入既有 8 方法 Port 门禁**，由 `supports_description` 能力探测）：

- `write_description(account, listing, payload) -> DescriptionWriteResult`
  1. 读冻结 payload（非描述 payload / 空 / 超长 → `description_payload_invalid`，零 HTTP 写）；
  2. **先 GET** `/items/{id}/description`：
     - 404（渠道明确无描述）→ `POST {"plain_text": ...}` → **再 GET 读回**：逐字符相同
       → `changed=True`；不同 → `description_verification_mismatch`（不静默接受）；
       读回 404/坏形状 → 不确定传输（写可能已到达）；
     - 200 且文本逐字符相同 → **零写请求** `changed=False`（核验完成）；
     - 200 且文本不同 → `description_conflict`（**绝不静默覆盖**）；
     - 200 但缺 `plain_text`/非 str → 不确定传输（**不得**当作无描述）；
     - 其它 4xx/5xx → 已分类 `ChannelError`；超时/断线 → 不确定传输。
- `read_description(account, listing) -> DescriptionStatusResult`
  只有渠道明确 404 才 `found=False`；缺文本/坏形状 → 不确定传输；其它错误分类失败。

Mercado v2 Adapter `supports_description = True`；Bridge 转发能力并透传两个方法（对
不支持的渠道 fail-closed）。Paris 与测试 fake 不声明该能力 → 发布成功后不生成描述
步骤，行为与修复前一致（旧流程兼容）。

### 2.4 Worker 分派与失败/未知纪律

- `run_once` 把 `channel.description` 与其他发送 Job 一并走发送闸门
  （账号状态 / 权限 / 维护只读门禁不变）；`_run_send` 按 **payload schema** 分派到
  `adapter.write_description`，不按 operation 猜。
- 失败分类复用既有接缝：已分类失败 → `FAILED`；超时/断线 → `UNKNOWN`
  （**不自动重发**）；描述步骤终态落库不产生占用效果。
- 对账（`channel.reconcile`）：描述步骤只做 `read_description`（GET）：
  - 读回文本与冻结文本相同 → `SUCCEEDED`（核验完成，零写）；
  - 渠道明确 404 → `FAILED`（`description_missing`；可由显式补齐重建）；
  - 读回文本不同 → `NEEDS_REVIEW`（人工决定，不静默覆盖）；
  - 其它错误/不确定 → `NEEDS_REVIEW`（不得把错误当「无描述」）。
- 崩溃恢复：RUNNING 描述 Job → Submission `UNKNOWN` + Job `UNKNOWN`（不重放写，
  外部 ID/占用保留）。

### 2.5 显式补齐入口

`ChannelCommandService`（CLI 应用服务，供 CLI 与后续 Web 动作复用）：

- `preview_description_backfill(context, publish_submission_id)`（只读 `read`）：
  从历史**成功** publish Submission 关联已确认计划冻结文案，校验
  来源 operation=SUCCEEDED、计划 confirmed 且账号一致、目标 Listing 存在且已回填
  外部 ID，返回 `DescriptionPreview`（文案 + `description_sha256` + 下一个序号）。
- `backfill_description(context, publish_submission_id, expected_description_sha256)`：
  需 `channel.publish` 能力 + 维护写门禁；要求回传预览哈希一致（否则
  `description_preview_stale`）；开放描述步骤存在 → `description_step_open`；相同
  文本已成功 → 幂等返回既有结果；否则创建**新**描述步骤（`create_description_step`
  同事务落两行）。**只补描述**：不重提 publish、不改 Item/价格/图片/占用。

CLI：`commerce-ops channel description backfill --publish-submission-id <ID>`（预览，
只读）与 `... --apply --expected-sha256 <HEX64>`（写入；Admin 能力 + 维护门禁）。
输出单行 canonical JSON（`kind=commerce-ops-channel-description-preview` /
`commerce-ops-channel-description-backfill`）。

### 2.6 Web 呈现

Listing 详情页新增 `#listing-description-state`，**按同来源最新步骤**投影（更新的步骤
取代旧 failed，不被历史失败永久影响）：item 已创建且（已确认计划有描述 或 已存在描述
步骤）时，若最新描述步骤未成功（含**任务缺失/被取消**、failed、needs_review、进行中）
则明确显示「商品已创建，描述待补齐 / 描述补齐失败 / 描述需人工复核（未全部成功）」，
列出描述补写步骤状态并保留外部 Item ID；描述未成功时**不显示全部成功**。文案不暴露
endpoint/body/schema 等实现术语。识别依据是
`payload.payload_schema_version === "mercado.item-description.v1"`（既有 API 投影已
包含）。

计划页 Job 跟踪（`jobTracker`）**不得在 item 创建成功时停止**：发布任务全部终态后，
按冻结合同确定性派生描述子任务 id（`<publish_submission_id>.description.job.1`）继续
轮询，存在未终结描述子任务时保持追踪与自动刷新（渠道不支持/描述为空/未植入时探测
不到即不追踪）。

## 3. 验证范围

- 定向：`commerce-ops/tests/test_channel_description.py`（冻结/Markdown 转纯文本/原子生成/
  空描述/Item POST 前验证/失败/未知/对账（含对账成功派生同一描述步骤）/恢复/补齐/
  授权零写）、`test_channel_store_sqlite.py -k description`（真实 SQLite 同事务植入 +
  保存点不丢 item + 补齐幂等/漂移）、`mercado-ops/tool-src/tests/test_v2_description.py`
  （GET 先行、零写核验、冲突拒绝、读回/不确定分类）、`test_cli_channel_accounts.py`
  （CLI 预览/写入/授权）、`test_channel_frontend_contracts.py`（页面状态节点、最新步骤
  投影、计划页描述子任务追踪与无实现术语文案）、`test_channel_worker.py` /
  `test_mercado_payload_composer.py`（既有回归）。
- 未完成项：真实浏览器点击/输入验证（本 worktree 环境无浏览器驱动）需由 Codex 在正式
  树完成；Web API 写动作（`web/api/channel.py`）不在本任务写集内，显式补齐入口当前以
  CLI 应用服务提供。

## 4. 边界声明

- 本修复不改 V2 数据根、包边界、生产写门禁、认证授权或依赖版本。
- 不新增数据库表或迁移：描述步骤复用既有 `submissions` / `channel_jobs` 行。
- 权威设计合同仅作**小范围**补充：`plans/2026-09-02-commerce-ops-platform-v2-design.md`
  §12.5/§13.1 已确认「有限独立后续写步骤、每 Submission 一次写、失败不自动重发、
  描述独立资源与只读对账」的语义，不改其它架构决策。
