"""版本化 schema 迁移（S1-02）。

约定（V2 4.4「SQLite/文件迁移统一版本化」的 SQLite 侧落地）：

- ``schema_migrations`` 台账表由运行器幂等创建（``CREATE TABLE IF NOT EXISTS``），
  本身不占用迁移版本；版本化迁移的读取校验与逐版应用发生在**同一个 IMMEDIATE
  事务**内，失败整批回滚、不留半版；并发 ``migrate()`` 因此串行化且幂等——
  两个并发调用都成功，只有一个返回新应用的版本。
- 每个迁移带稳定 ``version``、``name`` 与 ``checksum``。checksum 为语句规范化文本
  （语句按注册顺序以换行连接）的 SHA-256，用于检测「已应用迁移与当前软件不一致」。
- 幂等：已登记版本一律跳过，重复执行不重复写。
- fail-closed（抛 ``ConfigurationError``，消息不含 SQL/路径/值）：
  - 注册迁移版本本身非法（空、不从 1 开始、不连续、重复）；
  - 台账出现当前软件不认识的版本（含由更新软件写入的**更高版本**）；
  - 台账版本号不连续（缺失中间版本）；
  - 已应用版本的 name/checksum 与注册表不一致（checksum 漂移）。

版本 1（``create-mutation-journal-and-product-revisions``）创建
``mutation_journal`` 与 ``product_revisions`` 两张领域表。版本 2
（``create-audit-and-system-state``，S1-05A）在末尾连续追加 ``audit_events``
（含拒绝 UPDATE/DELETE 的 append-only trigger）与单行 ``system_state``。版本 3
（``create-mutation-intents``，S1-04C2B）在末尾连续追加 immutable
``mutation_intents``（含拒绝 UPDATE/DELETE 的 trigger），持久化恢复所需的
MutationIntent 标量与 ExecutionContext（capabilities 为确定性 JSON 文本）。
版本 4（``create-sku-registry``，S2-02B）在末尾连续追加 SKU 品类计数器
``sku_counters``、不可变 Product 序号分配 ``sku_product_allocations`` 与不可变
Variant SKU 注册表 ``sku_assignments``，为后续原子 Repository/UoW 提供数据库
约束（计数器允许受控 UPDATE，分配/注册表只允许 INSERT）。
版本 5（``create-product-apply-intents``，S2-04C2）在末尾连续追加 immutable
``product_apply_intents``（mutation_id 一对一引用 immutable ``mutation_intents``，
含拒绝 UPDATE/DELETE 的 trigger），持久化一次 Product Apply 的 canonical SKU
请求（sku_request_json），供 Product Apply 原子 finalize 与启动恢复补齐 SKU。
版本 6（``create-product-v1-migration-evidence``，S2-04C3A）在末尾连续追加
``migration_run_intents`` 与 ``migration_product_evidence`` 两张表：前者保存离线
商品迁移一次 run 的不可变指纹（run_id / source_inventory_sha256 /
source_facts_sha256 / conversion_plan_sha256 / product_count），后者逐商品保存
（run_id, product_key, source/conversion 指纹, mutation_id, revision_id）与受控
状态/结果字段；身份/指纹列不可 UPDATE、任意行拒绝 DELETE、只允许 pending →
completed / needs_review（run 仅在全部逐商品 completed 后才可 completed），
由数据库 CHECK/UNIQUE/FK/trigger 共同防止孤儿、重复 mutation/revision 与非法
状态/结果形状。
版本 7（``create-intake-sessions``，S3-03B）在末尾连续追加
``intake_sessions`` 单表：一个 Intake Session 只存一行 canonical JSON
（``canonical_document`` BLOB，``codec.encode_session`` 产物），只派生
``session_id``（主键）/ ``version``（非负整数，乐观并发线性 CAS）/ 可选
``mutation_id``（非空时部分唯一索引 —— Apply 重放身份，禁止两个 Session 记录
同一 mutation）三个列；时间与状态等其余内容只在文档内，列与文档的一致性由
Repository 读侧严格复核，损坏/非 canonical 行一律 fail-closed。
版本 8（``create-initial-hero-versions``，S3-03D）在末尾连续追加初始主图三表：
immutable ``product_initial_hero_intents``（pending Hero intent，mutation_id 一对一
引用 immutable ``mutation_intents``，``hero_intent_json`` 为自包含 canonical JSON
object；拒绝 UPDATE/DELETE）、``hero_versions``（版本基础身份
hero_version_id/product_key、来源 Apply mutation ``source_mutation_id``（FK
``mutation_intents`` 且全局 UNIQUE —— 一个 Apply mutation 最多产生一个正式版本）
与创建审计 created_by/created_at 不可改写；版本名由
应用层 Unicode casefold 派生 name_key 并由数据库强制 ``(product_key, name_key)``
唯一；状态只允许 draft→ready→archived 单向推进，只能以 draft 创建，READY/ARCHIVED
后名称不可再改、终态行不可删除）与 ``hero_version_bindings``（每 (版本, Variant)
一条内容寻址绑定，固定 ``sort_order=0`` 且引用 64 位小写 SHA-256；绑定行不可改写，
只允许在父版本仍为 draft 时新增/删除——初始 Apply 在同一 finalize 事务内先建立
DRAFT+绑定再提交为 READY；完整覆盖由编译器/UoW 双重校验）。
版本 9（``create-product-gallery-assets``，S4-02C1）在末尾连续追加两张 immutable
表：全局 ``media_asset_facts``（sha256 主键 + image_format/width/height/byte_size/
created_at 内容事实，同一 SHA 跨 Product 只存一份事实，供 Product Gallery 复用）
与 ``product_gallery_assets``（每 (product_key, sha256) 一条 Product 显式关联，携带
basename/created_by/created_at，sha256 外键引用全局事实；两表均以 trigger 拒绝
UPDATE/DELETE，事实与 Product 关联均只增不改；不存 bytes/路径/临时 ID/角色/顺序）。

版本 10（``enable-independent-media-mutations``，S4-02F1）**无损重建** migration 8 的
``hero_versions`` / ``hero_version_bindings``，并新增统一 append-only
``media_mutations`` 终态幂等台账：

- ``media_mutations`` 每行一条媒体写 mutation 的**终态**记录（mutation_id 主键全局
  唯一；(operation, idempotency_key) 唯一；行写入后 UPDATE/DELETE 一律由 trigger
  拒绝）。operation 只允许 ``media.hero.mutate`` / ``media.gallery.register``，action
  与 operation 严格映射（hero mutate = 已冻结八动作，gallery register =
  ``register``）；request_fingerprint 为 64 位小写 SHA-256；携带 ExecutionContext
  审计字段（actor/source/request_id/triggered_by，worker 必须有 triggered_by）、
  product_key、object_id、status（completed/needs_review，原因与状态配对）与
  occurred_at。表不存媒体 bytes、路径、basename、Product/Revision 正文、凭证或
  异常文本。
- ``hero_versions`` 重建：保留 ``source_mutation_id`` 列名（既有 Product Apply 仍写
  它），但改为**可空**并新增**可空** ``source_hero_mutation_id``；两列分别 FK
  ``mutation_intents`` / ``media_mutations`` 且各自唯一，行级 CHECK 强制**恰好一个**
  非空（SQL 三值逻辑安全）。新增来源身份 trigger：hero 来源必须引用同
  product_key/object_id 的 ``media.hero.mutate`` completed ``create_draft`` /
  ``clone_draft`` 记录，防跨商品/跨版本/错误 action 伪造来源。旧行原样迁移
  （source_mutation_id 保持原值、source_hero_mutation_id 为 NULL）；绑定表无损
  重建，外键仍指向新 ``hero_versions``；状态机、名称唯一、身份/创建审计不可改写、
  DRAFT-only insert、DRAFT->READY->ARCHIVED、终态冻结/不可删除与绑定不可变规则
  与 migration 8 等价（含 NULL 的来源不可改写比较用 ``IS`` 语义，不受三值逻辑
  绕过）。

重建在同一个 IMMEDIATE 事务内完成（``PRAGMA defer_foreign_keys`` 推迟外键到
提交，rename/copy/drop 后终态一致才提交；任一步失败整批回滚，不留临时表/半
ledger/部分重建）。

版本 11（``create-inventory-ledger-and-purchase-cost``，S5-01B）在末尾连续追加
统一库存/采购成本四表：``inventory_operations``（原子操作身份台账：kind +
idempotency_key UNIQUE + 64 位小写十六进制稳定请求指纹 + occurred_at；append-only）、
``inventory_movements``（**权威流水**；追加式，trigger 拒绝 UPDATE/DELETE；
operation_id/internal_sku 分别外键引用 ``inventory_operations`` 与不可变
``sku_assignments``；数量为 SQLite INTEGER（STRICT 表：非整数值/无法无损转整数的
文本/浮点/NULL 被列类型拒绝；bool 与任意文本由 Repository/合同层在绑定前以类型
检查拒绝），带每类型方向 CHECK）与
``inventory_balances``（**可重算缓存**：internal_sku 主键外键引用
``sku_assignments``，on_hand/revision 为 INTEGER；行不可删除、只允许 Repository
在同一 IMMEDIATE 事务内以 revision CAS 更新，绝不独立于流水改写）以及
``purchase_cost_records``（**追加式采购成本**；amount 为 CLP 正整数 INTEGER、
currency 只允许 CLP、set_as_current 0/1；trigger 拒绝 UPDATE/DELETE）。

开户语义：本版本为迁移执行时**全部既有** ``sku_assignments`` 确定性建立
INITIAL=0 流水/余额（operation/movement/balance 三行一套，以各自 ``created_at``
（assigned_at）作为 ``occurred_at``/``updated_at``，不依赖迁移执行时钟），并以
``AFTER INSERT`` trigger 使未来 SKU Apply 对每次 ``sku_assignments`` INSERT 在
**同一 SQLite 事务**内自动建立同样的 0 库存开户（Product Apply 事务回滚时随之
回滚）。重复 ``migrate()`` 由版本台账保证不重复生成。balance/movement 间的
一致性（on_hand == 最新流水 resulting_balance、revision == 该 SKU 流水数、
updated_at == 最新流水时间）由 Repository 读侧逐字段复核，损坏/篡改 fail-closed。

版本 12（``create-channel-allocations-and-reallocation``，S5-02B）在末尾连续追加
渠道库存占用/重分配/对账六表（全部 STRICT）：``channel_allocations``（当前占用
**行缓存**：internal_sku + channel_account_key 双主键，均外键/不透明键规则见下；
confirmed/unknown 非负 INTEGER，行不可删除；writer_type/writer_id/writer_state
三列指向写入该行数量快照的不可变历史记录，读侧据此复核缓存与历史一致）、
``occupancy_change_history``（**追加式占用变更历史**：(change_id, status) 复合主
键；每行保存 operation_id/internal_sku/channel_account_key/quantity_delta、结果
行数量快照与 64 位小写十六进制稳定请求指纹；trigger 拒绝 UPDATE/DELETE）、
``reallocation_plans``（重分配**计划当前状态缓存**：plan_id 主键 + 静态内容
指纹列；状态只允许八个重分配 token）、``reallocation_plan_steps``（计划的
**有序步骤**：(plan_id, ordinal) 主键 + (plan_id, channel_account_key) 唯一；
步骤行静态不可改写）与 ``reallocation_plan_history``（**追加式计划推进历史**：
(plan_id, status, step_index) 复合主键，含执行/停滞步骤渠道与行数量快照及状态
指纹；trigger 拒绝 UPDATE/DELETE），以及 ``reconcile_evidence``（**追加式对账
证据**：reconcile_id 主键 + outcome token + 参考二元组成对 CHECK；trigger 拒绝
UPDATE/DELETE）。身份与数量语义：internal_sku 一律外键引用不可变
``sku_assignments``；channel_account_key 为**不透明账号键**（只做 token 形状
约束，不存账号凭据/secret）；时间定宽 UTC 文本；历史行/证据行永不改写，读侧与
写侧由 Repository 在 IMMEDIATE 事务内以乐观 CAS 复核占用合计不超过 on_hand
（on_hand 来自 migration 11 ``inventory_balances``，超额的存量事实允许保存并进入
BLOCKED，但后续增量一律拒绝）。

版本 13（``create-channel-account-listing-submission-storage``，S6-04A）在末尾连续
追加 S6 渠道运营十一表（全部 STRICT，无 tenant_id，多 Channel Account 同属单一
内部经营主体）：``channel_accounts``（账号静态快照缓存：channel_account_key 主键
且跨渠道唯一；首版 channel 只允许 mercado_libre/paris；status 只允许
enabled/disabled；credential_ref 为**不透明引用** token、config_profile 为非敏感
canonical JSON object —— 任何表都不存真实 secret；身份列不可改写、行不可删除）、
``channel_price_records``（**追加式 CLP 售价历史**：每 (channel_account_key,
internal_sku) 一个单调 price_record_seq，amount 为严格正整数、currency 只允许
CLP；trigger 拒绝 UPDATE/DELETE，current 由 Repository 按序确定性选取，缺失 =
None）、``listing_plans``（Plan **身份行**：plan_id 主键；product_key 外键引用
``sku_product_allocations``、(product_key, source_revision_id) 复合外键引用
``product_revisions`` 保持 Product→Revision→Plan 追溯；adapter/rules/schema 版本
与创建审计随身份冻结；行不可改写，只允许删除全部快照仍为 DRAFT 的草稿）、
``listing_plan_snapshots``（Plan **追加式不可变快照**：每次建草稿/改草稿/确认/取消
落一个新 (plan_id, snapshot_seq) 行，状态/类目内容/账号配置/校验/hero 引用/冻结
payload bytes+哈希全部随快照冻结，**确认后 payload/hash 不可覆盖**（行级不可变，
无覆盖入口）；状态 CHECK 五值、冻结 payload 与状态/确认字段形状由 CHECK 强制）与
``listing_plan_members``（每快照成员行：内部 SKU 外键引用不可变
``sku_assignments``、正整 CLP 售价/发布数量/units_per_sale，成员行不可改写）构成
计划持久层；``channel_listings``（Listing 身份行：channel_account_key + listing_key
复合主键；product/Revision/Plan 外键追溯；外部删除后**重新发布必须新
listing_key** 并以 ``supersedes_listing_key`` 复合自外键引用旧行（旧行终态保留、
外部 ID 不覆盖）；identity/来源/supersedes 列不可改写，external_listing_id 只允许
NULL→值一次，行不可删除）与 ``channel_listing_members``（member_key 唯一、SKU
外键、seller_sku 锁定后不可改、external_variant_id 只允许 NULL→值一次）、
``submissions``（Submission 当前状态行：冻结 payload bytes+sha256+schema 与身份/
来源/幂等列由 trigger 锁定不可改写；状态只允许冻结 11 值且迁移由 Repository 以
冻结纯函数校验；DELETE 只允许 draft）与 ``submission_attempts``（**追加式
Attempt**：每 (submission_id, sequence) 一条已完成执行记录，脱敏 exchange/分类
error 以 canonical JSON 保存；trigger 拒绝 UPDATE/DELETE）保持
Listing→Submission→Attempt 追溯，``channel_jobs``（Worker Job：submission_id
外键；pending/running/succeeded/failed/unknown/canceled 六状态；租约
lease_owner/lease_expires_at 为 DB 内部列（不属于 Job DTO），原子 claim/finish CAS
与租约过期恢复由 Repository 执行；同 submission 同时至多一个 pending/running
（部分唯一索引）；DELETE 拒绝）与 ``channel_observed_snapshots``（每个 Listing 的
**最近一次成功观测缓存**：只允许以更新 observed_at 覆盖同 Listing 行、查询失败
不删除旧快照、不保存历史/原始响应；Listing 外键保证只对本地 Listing 缓存）。
时间统一定宽 UTC 文本；身份 token 拒绝空白/控制字符；审计/历史行不可改写。

版本 14（``create-user-accounts``，S7-01）在末尾连续追加单张 STRICT
``users`` 表（平台**用户权威事实**；Application 合同见
``application.system.users``）：只保存非敏感身份事实——``username``（主键，
冻结规则 ``^[A-Za-z0-9._-]{1,64}$``：只含 1–64 个 ASCII 字母/数字/点/下划线/
连字符，**首字符允许点/下划线/连字符**，**不含 ``@``/``+``** 与空白/控制字符，
DB CHECK 强制；**不含密码/hash/token/密钥列**）、``role``（固定四角色
viewer/editor/publisher/admin）、``enabled``
（0/1）与创建/更新元数据（``created_at``/``created_by``、
``updated_at``/``updated_by`` 均 NOT NULL 且各自成对，``updated_at`` 不得早于
``created_at``；时间为定宽 UTC 文本）。``username`` 一经写入不可改写
（``users_username_immutable`` trigger 拒绝改名）且**无 delete 路径**
（``users_no_delete`` trigger 拒绝 DELETE）；行的删除/改名只能经未来受控演进
（须 Codex 审核），普通 Repository 只提供 add/update/disable/get/list/resolve。

版本 15（``enable-discard-of-unstarted-reallocation-plans``）**无损替换** migration
12 建在三张 reallocation plan 表上的无条件 no-delete trigger 为 guarded delete
（修复迁移 12 无条件 append-only 与 ``SQLiteReallocationStore.discard_plan`` 冻结
语义的冲突：未启动且从未入队的计划按应用层冻结规则本就允许物理删除，计划删除
代码路径已在 S5-02C 就绪，只等该受控删除守卫放开）：

- ``DROP TRIGGER`` 迁移 12 的 ``reallocation_plans_no_delete`` /
  ``reallocation_plan_steps_no_delete`` /
  ``reallocation_plan_history_no_delete``，并在三张同名表上各建一个
  ``*_guarded_delete`` BEFORE DELETE trigger（同 migration 13
  ``listing_plans_guarded_delete`` 的 WHEN-EXISTS 守卫风格）。
- 计划缓存行（``reallocation_plans``）只允许在其仍为**未启动**（status 为
draft/approved）**且从未入队任何 occupancy change** 时删除：occupancy change
  command 与计划以同一 ``operation_id`` 关联（入队校验强制 command 携带所属计划
  operation_id），因此 ``occupancy_change_history`` 是否残留该 operation 的命令
  历史即「该计划是否曾入队」的数据库层判据；执行态/终态、以及任何状态被篡改回
  draft/approved 但已留命令历史的计划仍 fail-closed 拒绝。
- 子行（``reallocation_plan_steps`` / ``reallocation_plan_history``）的守卫以
  「父计划当前存在且满足上述可删条件」为准（通过 reallocation_plans 反查），故
  受控删除必然是**单事务内按子表到父表顺序**（steps → history → plans）；history
  无外键、只允许随未启动父计划一起移除，杜绝单独清除审计推进历史的通用入口。

版本 16（``create-channel-media-uploads``，S7-01g3）在末尾连续追加单张 STRICT
``channel_media_uploads`` 表（**账号级渠道媒体上传记录**；Application 合同见
``application.channel.media_preparation`` 的 ``ChannelMediaUploadRecord`` /
``ChannelMediaUploadRepository``，S7-01g2 冻结）：

- 身份/内容：``upload_id`` 主键；``channel_account_key``/``media_id`` 为不透明
  token（DB 层拒绝空/控制字符/空白，与合同 identity token 规则一致）；
  ``sha256`` 为 64 位小写十六进制（DB CHECK 强制，内容寻址）；READY 缓存键
  ``(channel_account_key, sha256)`` 由 UNIQUE 约束唯一——同账号同内容只允许
  一行，重复 claim 不产生第二行；``status`` 只允许
  pending/ready/failed/unknown；行级 CHECK 强制跨字段不变量（READY 必须携带
  清洗后外部 picture id 且无失败分类、FAILED 必须携带固定失败分类且无外部
  id、PENDING/UNKNOWN 两者皆无），``failure_kind`` 只允许闭合三值；时间为
  定宽 UTC 文本且 ``updated_at`` 不早于 ``created_at``。
- 防线（trigger）：行只能以 ``pending`` 创建（``claim`` 先落 PENDING 才可能
  落终态，绕过 Repository 直接写 READY/FAILED/UNKNOWN 一律 ABORT）；任意行
  拒绝 DELETE（无删除路径）；UPDATE 只允许一次 ``pending``
  →ready/failed/unknown 落终态——身份/内容/``created_at`` 不可改写、终态行
  完全冻结（终态不可改写）、``updated_at`` 不倒退。
- 实现（``infrastructure/sqlite/channel_media_repository.py``）实现冻结
  ``ChannelMediaUploadRepository`` Port（``claim``/``settle``/``find_ready``）：
  唯一冲突/并发竞争/损坏行 fail-closed，稳定错误不解析 SQLite 正文、不回显
  值/SQL/路径；不提供 update/delete/重试/重置 UNKNOWN 接口（自动重试禁止）。

版本 17（``create-write-authorization``，S7-05A）在末尾连续追加单行 STRICT
``write_authorization`` 表（**平台唯一活动写入授权记录**；Application 合同见
``application.system.write_authorization`` 的 ``ActiveAuthorization`` /
``WriteAuthorizationService``，S7-05A 冻结）：

- 单行结构（``id`` 固定为 1 且 CHECK 强制）：``report_sha256``（被授权
  migration_replica final-gate 报告的自哈希，64 位小写十六进制，DB CHECK 强制）、
  ``binding_json``（报告 ``target.binding`` 的**完整** canonical JSON 文本；
  Application 层保证对象形状与逐字段哈希，数据库层只保证非空）、
  ``bundle_dir``（受控证据 bundle 的真实绝对目录定位；读取方在授权时已做
  符号链接/路径逃逸防护，存储值不在任何公开输出出现）、
  ``bundle_manifest_sha256``（证据 manifest 的 canonical 哈希，64 位小写十六
  进制；启动复验以它重新核对 bundle 是否被改写）、``authorized_by`` /
  ``authorized_at`` / ``reason``（授权 actor / 定宽 UTC 时间 / 非空原因）。
  授权历史由 ``audit_events`` 保留，本表只保存当前**唯一**活动授权。
- 行写入**只经** S7-05A 授权 Repository 在同一事务内与 ``system_state`` +
  ``audit_events`` 原子提交（授权成功 = 三者同事务；失败整体回滚，绝不留下
  有状态无授权或已授权无状态的半态）；普通 Repository 无 update/delete 入口。
- 旧数据库升级到版本 17 后本表**无行**：不存在活动授权时系统保持
  ``MAINTENANCE_READ_ONLY``，绝不因升级自动变可写（与 S1-05A ``system_state``
  缺行默认只读一致）。

版本一经发布**永不改写**（名称/SQL/checksum 稳定）；后续 V2 领域表只允许在
注册表末尾连续追加新版本（Files 侧 schema 不在此处）。
"""

from __future__ import annotations

from .shared_color_media_migration import SHARED_COLOR_MEDIA_MIGRATION

import hashlib
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field

from commerce_ops.application.contracts.dto import utc_now
from commerce_ops.application.contracts.errors import ConfigurationError

from ._time import encode_datetime
from .ads_read_migration import ADS_READ_MIGRATION
from .sales_migration import SALES_MIGRATION
from .sales_archive_migration import SALES_ARCHIVE_MIGRATION
from .sales_inventory_migration import SALES_INVENTORY_MIGRATION
from .sales_history_migration import SALES_HISTORY_MIGRATION
from .sales_aftersales_migration import SALES_AFTERSALES_MIGRATION
from .sales_picking_migration import SALES_PICKING_MIGRATION
from .sales_packaging_migration import SALES_PACKAGING_MIGRATION
from .fixed_bundle_config_migration import FIXED_BUNDLE_CONFIG_MIGRATION
from .fixed_bundle_channel_migration import FIXED_BUNDLE_CHANNEL_MIGRATION
from .fixed_bundle_occupancy_migration import FIXED_BUNDLE_OCCUPANCY_MIGRATION
from .fixed_bundle_sales_migration import FIXED_BUNDLE_SALES_MIGRATION
from .promotions_migration import PROMOTIONS_MIGRATION
from .direct_stock_migration import DIRECT_STOCK_MIGRATION
from .fixed_bundle_adjustment_migration import FIXED_BUNDLE_ADJUSTMENT_MIGRATION
from .packaging_channel_migration import PACKAGING_CHANNEL_MIGRATION
from .packaging_inventory_migration import PACKAGING_INVENTORY_FULL_MIGRATION
from .costing_migration import COSTING_MIGRATION
from .sales_origins_migration import SALES_ORIGINS_MIGRATION
from .published_content_migration import PUBLISHED_CONTENT_MIGRATION
from .channel_media_retry_migration import CHANNEL_MEDIA_RETRY_MIGRATION
from .public_media_reference_migration import PUBLIC_MEDIA_REFERENCE_MIGRATION
from .optional_attribute_tasks_migration import OPTIONAL_ATTRIBUTE_TASKS_MIGRATION

# ---------------------------------------------------------------- 台账表

_SCHEMA_MIGRATIONS_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version    INTEGER PRIMARY KEY
               CHECK (version >= 1),
    name       TEXT    NOT NULL CHECK (name <> ''),
    checksum   TEXT    NOT NULL CHECK (checksum <> ''),
    applied_at TEXT    NOT NULL
)
"""

# ---------------------------------------------------------------- 版本 1 DDL

_MUTATION_JOURNAL_DDL = """
CREATE TABLE mutation_journal (
    mutation_id          TEXT PRIMARY KEY NOT NULL
                         CHECK (mutation_id <> ''),
    operation            TEXT NOT NULL
                         CHECK (operation <> ''),
    status               TEXT NOT NULL
                         CHECK (status IN ('pending', 'completed', 'needs_review')),
    idempotency_key      TEXT
                         CHECK (idempotency_key IS NULL OR idempotency_key <> ''),
    payload_ref          TEXT
                         CHECK (payload_ref IS NULL OR payload_ref <> ''),
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    completed_at         TEXT,
    needs_review_reason  TEXT
                         CHECK (needs_review_reason IS NULL OR needs_review_reason <> ''),
    -- 时间线与跨字段约束由 DTO 与数据库共同防御（文本比较基于定宽 UTC 格式）。
    CHECK (completed_at IS NULL OR status = 'completed'),
    CHECK (status <> 'completed' OR completed_at IS NOT NULL),
    CHECK (completed_at IS NULL OR completed_at >= created_at),
    CHECK (needs_review_reason IS NULL OR status = 'needs_review'),
    CHECK (status <> 'needs_review' OR needs_review_reason IS NOT NULL),
    CHECK (updated_at >= created_at)
)
"""

# 非空 idempotency_key 使用唯一约束（NULL 不参与，允许多条无幂等键的 pending 记录）。
_UQ_MUTATION_JOURNAL_IDEMPOTENCY_KEY_DDL = """
CREATE UNIQUE INDEX uq_mutation_journal_idempotency_key
    ON mutation_journal (idempotency_key)
    WHERE idempotency_key IS NOT NULL
"""

# ---------------------------------------------------------------- 版本 19（Product Apply 失败终止）

# v1 的 journal DDL 保持不变；v19 以同名临时表无损重建约束。创建新父表时
# 原表仍在，DROP/RENAME 发生在同一延迟外键事务中，避免子表外键短暂跟随到
# ``*_old`` 名称。reason 继续保留 NEEDS_REVIEW 的失败原因，并允许 ABORTED。
_MUTATION_JOURNAL_V19_DDL = """
CREATE TABLE mutation_journal_new (
    mutation_id          TEXT PRIMARY KEY NOT NULL
                         CHECK (mutation_id <> ''),
    operation            TEXT NOT NULL
                         CHECK (operation <> ''),
    status               TEXT NOT NULL
                         CHECK (status IN ('pending', 'completed', 'needs_review', 'aborted')),
    idempotency_key      TEXT
                         CHECK (idempotency_key IS NULL OR idempotency_key <> ''),
    payload_ref          TEXT
                         CHECK (payload_ref IS NULL OR payload_ref <> ''),
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    completed_at         TEXT,
    needs_review_reason  TEXT
                         CHECK (needs_review_reason IS NULL OR needs_review_reason <> ''),
    CHECK (completed_at IS NULL OR status = 'completed'),
    CHECK (status <> 'completed' OR completed_at IS NOT NULL),
    CHECK (completed_at IS NULL OR completed_at >= created_at),
    CHECK (needs_review_reason IS NULL OR status IN ('needs_review', 'aborted')),
    CHECK (status NOT IN ('needs_review', 'aborted') OR needs_review_reason IS NOT NULL),
    CHECK (status <> 'aborted' OR operation = 'product.apply'),
    CHECK (updated_at >= created_at)
)
"""

_MUTATION_JOURNAL_V19_COPY_DDL = """
INSERT INTO mutation_journal_new (
    mutation_id, operation, status, idempotency_key, payload_ref,
    created_at, updated_at, completed_at, needs_review_reason
)
SELECT mutation_id, operation, status, idempotency_key, payload_ref,
       created_at, updated_at, completed_at, needs_review_reason
FROM mutation_journal
"""

_MUTATION_JOURNAL_V19_FK_GUARD_DDL = """
CREATE TEMP TABLE mutation_journal_v19_fk_guard (
    violation_count INTEGER NOT NULL CHECK (violation_count = 0)
)
"""

_MUTATION_JOURNAL_V19_FK_GUARD_INSERT_DDL = """
INSERT INTO mutation_journal_v19_fk_guard (violation_count)
SELECT count(*) FROM pragma_foreign_key_check
"""

_PRODUCT_REVISIONS_DDL = """
CREATE TABLE product_revisions (
    revision_id           TEXT PRIMARY KEY NOT NULL
                          CHECK (revision_id <> ''),
    product_key           TEXT NOT NULL
                          CHECK (product_key <> ''),
    revision_number       INTEGER NOT NULL
                          CHECK (typeof(revision_number) = 'integer')
                          CHECK (revision_number >= 1),
    -- 父修订 / 回滚源必须属于同一 product_key（可空复合外键，见文件底部表级
    -- FOREIGN KEY 与 UNIQUE (product_key, revision_id)）；禁止 self-reference。
    parent_revision_id        TEXT,
    product_sha256            TEXT NOT NULL
                              CHECK (length(product_sha256) = 64
                                     AND product_sha256 NOT GLOB '*[^0-9a-f]*'),
    media_manifest_sha256     TEXT NOT NULL
                              CHECK (length(media_manifest_sha256) = 64
                                     AND media_manifest_sha256 NOT GLOB '*[^0-9a-f]*'),
    -- Revision -> Mutation 审计链：每个修订必须引用一条存在的 journal 记录。
    mutation_id               TEXT NOT NULL
                              REFERENCES mutation_journal (mutation_id)
                              CHECK (mutation_id <> ''),
    changed_by                TEXT NOT NULL
                              CHECK (changed_by <> ''),
    change_reason             TEXT
                              CHECK (change_reason IS NULL OR change_reason <> ''),
    restored_from_revision_id TEXT,
    created_at                TEXT NOT NULL,
    UNIQUE (product_key, revision_number),
    -- 复合外键父键：同一商品内 revision_id 唯一。
    UNIQUE (product_key, revision_id),
    FOREIGN KEY (product_key, parent_revision_id)
        REFERENCES product_revisions (product_key, revision_id),
    FOREIGN KEY (product_key, restored_from_revision_id)
        REFERENCES product_revisions (product_key, revision_id),
    CHECK (parent_revision_id IS NULL OR parent_revision_id <> revision_id),
    CHECK (restored_from_revision_id IS NULL OR restored_from_revision_id <> revision_id)
)
"""

# ---------------------------------------------------------------- 版本 2 DDL（S1-05A）

_AUDIT_EVENTS_DDL = """
CREATE TABLE audit_events (
    event_id       TEXT PRIMARY KEY NOT NULL
                   CHECK (event_id <> ''),
    actor          TEXT NOT NULL
                   CHECK (actor <> ''),
    source         TEXT NOT NULL
                   CHECK (source IN ('web', 'cli', 'worker')),
    request_id     TEXT
                   CHECK (request_id IS NULL OR request_id <> ''),
    -- worker 事件必须记录触发者（与 ExecutionContext 合同一致）。
    triggered_by   TEXT
                   CHECK (triggered_by IS NULL OR triggered_by <> ''),
    action         TEXT NOT NULL
                   CHECK (action <> ''),
    object_type    TEXT NOT NULL
                   CHECK (object_type <> ''),
    object_id      TEXT NOT NULL
                   CHECK (object_id <> ''),
    -- 确定性变更摘要（严格 JSON 文本，DTO 层保证；NULL 表示无摘要）。
    change_summary TEXT,
    result         TEXT NOT NULL
                   CHECK (result IN ('success', 'failure', 'denied')),
    reason         TEXT
                   CHECK (reason IS NULL OR reason <> ''),
    -- 定宽 UTC 文本（文本比较即时间比较，配合 ORDER BY 排序确定性）。
    occurred_at    TEXT NOT NULL,
    CHECK (source <> 'worker' OR triggered_by IS NOT NULL)
)
"""

# append-only：数据库层拒绝 UPDATE/DELETE（审计只允许 INSERT）。
_AUDIT_EVENTS_NO_UPDATE_DDL = """
CREATE TRIGGER audit_events_no_update
BEFORE UPDATE ON audit_events
BEGIN
    SELECT RAISE(ABORT, 'audit_events are append-only');
END
"""

_AUDIT_EVENTS_NO_DELETE_DDL = """
CREATE TRIGGER audit_events_no_delete
BEFORE DELETE ON audit_events
BEGIN
    SELECT RAISE(ABORT, 'audit_events are append-only');
END
"""

_SYSTEM_STATE_DDL = """
CREATE TABLE system_state (
    -- 单行表：id 固定为 1（新系统首启只读；写入仅由 Admin 显式门禁进入）。
    id         INTEGER PRIMARY KEY
               CHECK (id = 1),
    mode       TEXT NOT NULL
               CHECK (mode IN ('maintenance_read_only', 'write_enabled')),
    updated_at TEXT,
    updated_by TEXT
               CHECK (updated_by IS NULL OR updated_by <> ''),
    reason     TEXT
               CHECK (reason IS NULL OR reason <> ''),
    -- 更新元数据必须成对出现；write_enabled 必须记录谁在何时、为何开启。
    CHECK ((updated_at IS NULL) = (updated_by IS NULL)),
    CHECK (
        mode <> 'write_enabled'
        OR (updated_at IS NOT NULL
            AND updated_by IS NOT NULL
            AND reason IS NOT NULL AND reason <> '')
    )
)
"""


# ---------------------------------------------------------------- 版本 3 DDL（S1-04C2B）

_MUTATION_INTENTS_DDL = """
CREATE TABLE mutation_intents (
    -- immutable MutationIntent 标量 + ExecutionContext（恢复依据，只允许 INSERT）。
    -- 不提供清理或级联删除：intent 一经写入不可改写、不可移除。
    mutation_id              TEXT PRIMARY KEY NOT NULL
                             REFERENCES mutation_journal (mutation_id)
                             CHECK (mutation_id <> ''),
    operation                TEXT NOT NULL
                             CHECK (operation <> ''),
    actor                    TEXT NOT NULL
                             CHECK (actor <> ''),
    source                   TEXT NOT NULL
                             CHECK (source IN ('web', 'cli', 'worker')),
    -- capabilities 为确定性 JSON 文本；完整语义（集合内容/确定性序列化）由
    -- DTO/UoW 校验，数据库层只保证非空。
    capabilities_json        TEXT NOT NULL
                             CHECK (capabilities_json <> ''),
    request_id               TEXT
                             CHECK (request_id IS NULL OR request_id <> ''),
    idempotency_key          TEXT
                             CHECK (idempotency_key IS NULL OR idempotency_key <> ''),
    -- worker 意图必须记录触发者（与 ExecutionContext 合同一致）。
    triggered_by             TEXT
                             CHECK (triggered_by IS NULL OR triggered_by <> ''),
    product_key              TEXT NOT NULL
                             CHECK (product_key <> ''),
    revision_id              TEXT NOT NULL
                             CHECK (revision_id <> ''),
    revision_number          INTEGER NOT NULL
                             CHECK (typeof(revision_number) = 'integer')
                             CHECK (revision_number >= 1),
    -- 同商品修订链（父修订/回滚源）：intent 先于权威 Revision 持久化，不能外键
    -- 引用 product_revisions；数据库层拒绝空 token 与自引用，链的跨行一致性由
    -- DTO/UoW 在写入前校验。
    parent_revision_id           TEXT
                                 CHECK (parent_revision_id IS NULL
                                        OR parent_revision_id <> ''),
    product_sha256               TEXT NOT NULL
                                 CHECK (length(product_sha256) = 64
                                        AND product_sha256 NOT GLOB '*[^0-9a-f]*'),
    media_manifest_sha256        TEXT NOT NULL
                                 CHECK (length(media_manifest_sha256) = 64
                                        AND media_manifest_sha256 NOT GLOB '*[^0-9a-f]*'),
    change_reason                TEXT
                                 CHECK (change_reason IS NULL OR change_reason <> ''),
    restored_from_revision_id    TEXT
                                 CHECK (restored_from_revision_id IS NULL
                                        OR restored_from_revision_id <> ''),
    CHECK (source <> 'worker' OR triggered_by IS NOT NULL),
    CHECK (parent_revision_id IS NULL OR parent_revision_id <> revision_id),
    CHECK (restored_from_revision_id IS NULL
           OR restored_from_revision_id <> revision_id)
)
"""

# immutable：数据库层拒绝 UPDATE/DELETE（intent 只允许 INSERT）。
_MUTATION_INTENTS_NO_UPDATE_DDL = """
CREATE TRIGGER mutation_intents_no_update
BEFORE UPDATE ON mutation_intents
BEGIN
    SELECT RAISE(ABORT, 'mutation_intents are immutable');
END
"""

_MUTATION_INTENTS_NO_DELETE_DDL = """
CREATE TRIGGER mutation_intents_no_delete
BEFORE DELETE ON mutation_intents
BEGIN
    SELECT RAISE(ABORT, 'mutation_intents are immutable');
END
"""


# ---------------------------------------------------------------- 版本 4 DDL（S2-02B）

# SKU 品类计数器：按 product_type_key 记录已分配的最大 Product 序号。
# 该表允许受控 UPDATE（后续原子 Repository/UoW 在同一 IMMEDIATE 事务内递增），
# 但任何写入都不得出现负数或非整数。
_SKU_COUNTERS_DDL = """
CREATE TABLE sku_counters (
    product_type_key     TEXT PRIMARY KEY NOT NULL
                         CHECK (product_type_key <> ''
                                AND product_type_key NOT GLOB
                                    '*[' || char(1) || '-' || char(31)
                                    || char(127) || ']*'),
    last_product_number  INTEGER NOT NULL
                         CHECK (typeof(last_product_number) = 'integer')
                         CHECK (last_product_number >= 0),
    updated_at           TEXT NOT NULL
)
"""

# Product 序号分配（immutable）：product_key 全局唯一；同 product_type_key 内的
# product_number 唯一（品类计数器与序号分配的分派语义由 S2-02A/Repository 校验，
# 数据库层只拒绝重复分配与非法序号/编号）。legacy_key 标记该行源自旧 workspace
# 编号（1）或新计数器分派（0），只允许 0/1。
_SKU_PRODUCT_ALLOCATIONS_DDL = """
CREATE TABLE sku_product_allocations (
    product_id       TEXT PRIMARY KEY NOT NULL
                     CHECK (product_id <> ''
                            AND product_id NOT GLOB
                                '*[' || char(1) || '-' || char(31)
                                || char(127) || ']*'),
    product_key      TEXT NOT NULL UNIQUE
                     CHECK (product_key <> ''
                            AND product_key NOT GLOB
                                '*[' || char(1) || '-' || char(31)
                                || char(127) || ']*'),
    product_type_key TEXT NOT NULL
                     CHECK (product_type_key <> ''
                            AND product_type_key NOT GLOB
                                '*[' || char(1) || '-' || char(31)
                                || char(127) || ']*'),
    -- category_code：2–5 位大写 A–Z（渠道侧品类代码的数据库层最小约束）。
    category_code    TEXT NOT NULL
                     CHECK (category_code NOT GLOB '*[^A-Z]*')
                     CHECK (length(category_code) BETWEEN 2 AND 5),
    product_number   INTEGER NOT NULL
                     CHECK (typeof(product_number) = 'integer')
                     CHECK (product_number >= 1),
    legacy_key       INTEGER NOT NULL
                     CHECK (typeof(legacy_key) = 'integer')
                     CHECK (legacy_key IN (0, 1)),
    created_at       TEXT NOT NULL,
    UNIQUE (product_type_key, product_number)
)
"""

# immutable：Product 序号分配一经写入不可改写、不可移除（后续 Repository/UoW
# 的原子性依赖该约束；不提供清理或级联删除）。
_SKU_PRODUCT_ALLOCATIONS_NO_UPDATE_DDL = """
CREATE TRIGGER sku_product_allocations_no_update
BEFORE UPDATE ON sku_product_allocations
BEGIN
    SELECT RAISE(ABORT, 'sku_product_allocations are immutable');
END
"""

_SKU_PRODUCT_ALLOCATIONS_NO_DELETE_DDL = """
CREATE TRIGGER sku_product_allocations_no_delete
BEFORE DELETE ON sku_product_allocations
BEGIN
    SELECT RAISE(ABORT, 'sku_product_allocations are immutable');
END
"""

# Variant SKU 注册表（immutable）：internal_sku 全局主键；product_id 外键引用已
# 存在的 Product allocation；同 product 内 variant_id 与 variant_key 各自唯一。
# identity token（product_id/variant_id/variant_key/internal_sku）数据库层拒绝
# 空文本与控制字符；basis_json 必须为确定性 JSON object（先 json_valid 短路，
# 避免对非法文本调用 json_type 时抛错，再要求顶层为 object）。variant_legacy_key
# 与 V2 Variant.legacy_key 布尔语义一致（只接受 0/1 整数）。完整 SKU 格式与
# 字段语义由 S2-02A/Repository 校验，数据库层只做最小不可变约束。
_SKU_ASSIGNMENTS_DDL = """
CREATE TABLE sku_assignments (
    internal_sku TEXT PRIMARY KEY NOT NULL
                 CHECK (internal_sku <> ''
                        AND internal_sku NOT GLOB
                            '*[' || char(1) || '-' || char(31)
                            || char(127) || ']*'),
    product_id   TEXT NOT NULL
                 REFERENCES sku_product_allocations (product_id)
                 CHECK (product_id <> ''
                        AND product_id NOT GLOB
                            '*[' || char(1) || '-' || char(31)
                            || char(127) || ']*'),
    variant_id   TEXT NOT NULL
                 CHECK (variant_id <> ''
                        AND variant_id NOT GLOB
                            '*[' || char(1) || '-' || char(31)
                            || char(127) || ']*'),
    variant_key  TEXT NOT NULL
                 CHECK (variant_key <> ''
                        AND variant_key NOT GLOB
                            '*[' || char(1) || '-' || char(31)
                            || char(127) || ']*'),
    variant_legacy_key INTEGER NOT NULL
                 CHECK (typeof(variant_legacy_key) = 'integer')
                 CHECK (variant_legacy_key IN (0, 1)),
    basis_json   TEXT NOT NULL
                 CHECK (basis_json NOT GLOB
                            '*[' || char(1) || '-' || char(31)
                            || char(127) || ']*')
                 CHECK (CASE WHEN json_valid(basis_json)
                             THEN json_type(basis_json) = 'object'
                             ELSE 0 END),
    created_at   TEXT NOT NULL,
    UNIQUE (product_id, variant_id),
    UNIQUE (product_id, variant_key)
)
"""

# immutable：SKU 一经分配不可改写、不可移除（不提供清理或级联删除）。
_SKU_ASSIGNMENTS_NO_UPDATE_DDL = """
CREATE TRIGGER sku_assignments_no_update
BEFORE UPDATE ON sku_assignments
BEGIN
    SELECT RAISE(ABORT, 'sku_assignments are immutable');
END
"""

_SKU_ASSIGNMENTS_NO_DELETE_DDL = """
CREATE TRIGGER sku_assignments_no_delete
BEFORE DELETE ON sku_assignments
BEGIN
    SELECT RAISE(ABORT, 'sku_assignments are immutable');
END
"""


# ---------------------------------------------------------------- 版本 5 DDL（S2-04C2）

# Product Apply SKU intent（immutable）：mutation_id 一对一引用 immutable
# mutation_intents（一次 Product Apply 的持久 SKU 请求，崩溃恢复确定性来源）。
# sku_request_json 必须为严格 canonical JSON object（数据库层最小约束：非空、
# 无控制字符、json object 形状；canonical 文本语义由应用层严格编解码校验）。
_PRODUCT_APPLY_INTENTS_DDL = """
CREATE TABLE product_apply_intents (
    mutation_id      TEXT PRIMARY KEY NOT NULL
                     REFERENCES mutation_intents (mutation_id)
                     CHECK (mutation_id <> ''
                            AND mutation_id NOT GLOB
                                '*[' || char(1) || '-' || char(31)
                                || char(127) || ']*'),
    sku_request_json TEXT NOT NULL
                     CHECK (sku_request_json <> '')
                     CHECK (sku_request_json NOT GLOB
                                '*[' || char(1) || '-' || char(31)
                                || char(127) || ']*')
                     CHECK (CASE WHEN json_valid(sku_request_json)
                                 THEN json_type(sku_request_json) = 'object'
                                 ELSE 0 END)
)
"""

# immutable：Product Apply SKU intent 一经写入不可改写、不可移除（恢复确定性
# 与 SKU 不重复分配依赖该约束；不提供清理或级联删除）。
_PRODUCT_APPLY_INTENTS_NO_UPDATE_DDL = """
CREATE TRIGGER product_apply_intents_no_update
BEFORE UPDATE ON product_apply_intents
BEGIN
    SELECT RAISE(ABORT, 'product_apply_intents are immutable');
END
"""

_PRODUCT_APPLY_INTENTS_NO_DELETE_DDL = """
CREATE TRIGGER product_apply_intents_no_delete
BEFORE DELETE ON product_apply_intents
BEGIN
    SELECT RAISE(ABORT, 'product_apply_intents are immutable');
END
"""

# Product structure append intent (immutable): a single incremental Variant
# allocation request persisted with the mutation journal.  This is deliberately
# separate from product_apply_intents: the latter is the first-apply, full
# allocation contract and must keep rejecting an already allocated Product.
_PRODUCT_STRUCTURE_INTENTS_DDL = """
CREATE TABLE product_structure_intents (
    mutation_id      TEXT PRIMARY KEY NOT NULL
                     REFERENCES mutation_intents (mutation_id)
                     CHECK (mutation_id <> ''
                            AND mutation_id NOT GLOB
                                '*[' || char(1) || '-' || char(31)
                                || char(127) || ']*'),
    sku_request_json TEXT NOT NULL
                     CHECK (sku_request_json <> '')
                     CHECK (sku_request_json NOT GLOB
                                '*[' || char(1) || '-' || char(31)
                                || char(127) || ']*')
                     CHECK (CASE WHEN json_valid(sku_request_json)
                                 THEN json_type(sku_request_json) = 'object'
                                 ELSE 0 END)
)
"""

_PRODUCT_STRUCTURE_INTENTS_NO_UPDATE_DDL = """
CREATE TRIGGER product_structure_intents_no_update
BEFORE UPDATE ON product_structure_intents
BEGIN
    SELECT RAISE(ABORT, 'product_structure_intents are immutable');
END
"""

_PRODUCT_STRUCTURE_INTENTS_NO_DELETE_DDL = """
CREATE TRIGGER product_structure_intents_no_delete
BEFORE DELETE ON product_structure_intents
BEGIN
    SELECT RAISE(ABORT, 'product_structure_intents are immutable');
END
"""


# ---------------------------------------------------------------- 版本 6 DDL（S2-04C3A）

# 迁移运行证据：run 头部（immutable intent）。identity/指纹列数据库层最小约束：
# 非空、拒绝控制字符与空格（含 char(32)，见 ``NOT GLOB`` 范围）；时间统一为定宽
# UTC 文本（文本比较即时间比较，配合时间线 CHECK）。状态只允许三值，终态形状由
# CHECK 与状态转换 trigger 共同约束。
_MIGRATION_RUN_INTENTS_DDL = """
CREATE TABLE migration_run_intents (
    run_id                  TEXT PRIMARY KEY NOT NULL
                            CHECK (run_id <> ''
                                   AND run_id NOT GLOB
                                       '*[' || char(1) || '-' || char(32)
                                       || char(127) || ']*'),
    source_inventory_sha256 TEXT NOT NULL
                            CHECK (length(source_inventory_sha256) = 64
                                   AND source_inventory_sha256
                                       NOT GLOB '*[^0-9a-f]*'),
    source_facts_sha256     TEXT NOT NULL
                            CHECK (length(source_facts_sha256) = 64
                                   AND source_facts_sha256
                                       NOT GLOB '*[^0-9a-f]*'),
    conversion_plan_sha256  TEXT NOT NULL
                            CHECK (length(conversion_plan_sha256) = 64
                                   AND conversion_plan_sha256
                                       NOT GLOB '*[^0-9a-f]*'),
    product_count           INTEGER NOT NULL
                            CHECK (typeof(product_count) = 'integer')
                            CHECK (product_count >= 1),
    status                  TEXT NOT NULL
                            CHECK (status IN ('pending', 'completed', 'needs_review')),
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    completed_at            TEXT
                            CHECK (completed_at IS NULL OR completed_at <> ''),
    needs_review_reason     TEXT
                            CHECK (needs_review_reason IS NULL OR needs_review_reason <> ''),
    -- 时间线与跨字段形状（completed/needs_review 与对应字段成对出现）。
    CHECK (completed_at IS NULL OR status = 'completed'),
    CHECK (status <> 'completed' OR completed_at IS NOT NULL),
    CHECK (completed_at IS NULL OR completed_at >= created_at),
    CHECK (needs_review_reason IS NULL OR status = 'needs_review'),
    CHECK (status <> 'needs_review' OR needs_review_reason IS NOT NULL),
    CHECK (updated_at >= created_at)
)
"""

# 逐商品证据（immutable intent 身份 + 受控状态/结果）。product_key 必须覆盖
# product_count 个商品且 (run_id, product_key) 主键唯一；mutation_id / revision_id
# 全局唯一（防止跨 run 重复 mutation/revision 证据）。完成结果列（product_number /
# product_sha256 / media_manifest_sha256 / sku_allocation_sha256）与 completed_at
# 只在 completed 行成对出现；needs_review 行必须携带 reason 且不得伪造完成字段。
_MIGRATION_PRODUCT_EVIDENCE_DDL = """
CREATE TABLE migration_product_evidence (
    run_id                  TEXT NOT NULL
                            REFERENCES migration_run_intents (run_id)
                            CHECK (run_id <> ''
                                   AND run_id NOT GLOB
                                       '*[' || char(1) || '-' || char(32)
                                       || char(127) || ']*'),
    product_key             TEXT NOT NULL
                            CHECK (product_key <> ''
                                   AND product_key NOT GLOB
                                       '*[' || char(1) || '-' || char(32)
                                       || char(127) || ']*'),
    source_sha256           TEXT NOT NULL
                            CHECK (length(source_sha256) = 64
                                   AND source_sha256 NOT GLOB '*[^0-9a-f]*'),
    conversion_sha256       TEXT NOT NULL
                            CHECK (length(conversion_sha256) = 64
                                   AND conversion_sha256 NOT GLOB '*[^0-9a-f]*'),
    mutation_id             TEXT NOT NULL
                            CHECK (mutation_id <> ''
                                   AND mutation_id NOT GLOB
                                       '*[' || char(1) || '-' || char(32)
                                       || char(127) || ']*'),
    revision_id             TEXT NOT NULL
                            CHECK (revision_id <> ''
                                   AND revision_id NOT GLOB
                                       '*[' || char(1) || '-' || char(32)
                                       || char(127) || ']*'),
    status                  TEXT NOT NULL
                            CHECK (status IN ('pending', 'completed', 'needs_review')),
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    completed_at            TEXT
                            CHECK (completed_at IS NULL OR completed_at <> ''),
    needs_review_reason     TEXT
                            CHECK (needs_review_reason IS NULL OR needs_review_reason <> ''),
    product_number          INTEGER
                            CHECK (product_number IS NULL
                                   OR (typeof(product_number) = 'integer'
                                       AND product_number >= 1)),
    product_sha256          TEXT
                            CHECK (product_sha256 IS NULL
                                   OR (length(product_sha256) = 64
                                       AND product_sha256 NOT GLOB '*[^0-9a-f]*')),
    media_manifest_sha256   TEXT
                            CHECK (media_manifest_sha256 IS NULL
                                   OR (length(media_manifest_sha256) = 64
                                       AND media_manifest_sha256 NOT GLOB '*[^0-9a-f]*')),
    sku_allocation_sha256   TEXT
                            CHECK (sku_allocation_sha256 IS NULL
                                   OR (length(sku_allocation_sha256) = 64
                                       AND sku_allocation_sha256 NOT GLOB '*[^0-9a-f]*')),
    PRIMARY KEY (run_id, product_key),
    -- 完成结果形状：completed 必须完整，非 completed 必须全部为空。
    CHECK (status <> 'completed' OR (completed_at IS NOT NULL
           AND product_number IS NOT NULL AND product_sha256 IS NOT NULL
           AND media_manifest_sha256 IS NOT NULL
           AND sku_allocation_sha256 IS NOT NULL)),
    CHECK (status = 'completed' OR (completed_at IS NULL
           AND product_number IS NULL AND product_sha256 IS NULL
           AND media_manifest_sha256 IS NULL AND sku_allocation_sha256 IS NULL)),
    CHECK (completed_at IS NULL OR completed_at >= created_at),
    CHECK (needs_review_reason IS NULL OR status = 'needs_review'),
    CHECK (status <> 'needs_review' OR needs_review_reason IS NOT NULL),
    CHECK (updated_at >= created_at)
)
"""

# 身份/指纹列不可 UPDATE：任何把它们改写成不同值的 UPDATE 一律 ABORT。
_MIGRATION_RUN_INTENTS_NO_REWRITE_DDL = """
CREATE TRIGGER migration_run_intents_no_rewrite
BEFORE UPDATE ON migration_run_intents
FOR EACH ROW
WHEN NEW.run_id <> OLD.run_id
  OR NEW.source_inventory_sha256 <> OLD.source_inventory_sha256
  OR NEW.source_facts_sha256 <> OLD.source_facts_sha256
  OR NEW.conversion_plan_sha256 <> OLD.conversion_plan_sha256
  OR NEW.product_count <> OLD.product_count
  OR NEW.created_at <> OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'migration run identity is immutable');
END
"""

# 状态只允许 pending -> completed / needs_review；反向/终态间迁移一律拒绝。
_MIGRATION_RUN_INTENTS_STATUS_TRANSITION_DDL = """
CREATE TRIGGER migration_run_intents_status_transition
BEFORE UPDATE OF status ON migration_run_intents
FOR EACH ROW
WHEN OLD.status <> NEW.status
BEGIN
    SELECT CASE
        WHEN OLD.status = 'pending'
             AND NEW.status IN ('completed', 'needs_review')
        THEN NULL
        ELSE RAISE(ABORT, 'illegal migration run status transition')
    END;
END
"""

# run 只有在全部逐商品证据都 completed 后才允许 completed（数据库层不变量）。
# 除拒绝任何非 completed 的逐商品证据外，还必须要求逐商品**实际行数**精确等于
# run 的 product_count：即使把某些证据行删除（缺行/零行）也不能借缺失行绕过
# 完成判定，任何行数不足都必须 fail-closed。
_MIGRATION_RUN_INTENTS_REQUIRE_ALL_PRODUCTS_DDL = """
CREATE TRIGGER migration_run_intents_require_all_products
BEFORE UPDATE OF status ON migration_run_intents
FOR EACH ROW
WHEN NEW.status = 'completed' AND (
    (SELECT count(*) FROM migration_product_evidence
     WHERE run_id = NEW.run_id) <> NEW.product_count
    OR EXISTS (
        SELECT 1 FROM migration_product_evidence
        WHERE run_id = NEW.run_id AND status <> 'completed'))
BEGIN
    SELECT RAISE(ABORT, 'migration run completed with missing or unfinished products');
END
"""

# 终态 run 行整体不可改写（时间/原因/状态都不允许再动）。
_MIGRATION_RUN_INTENTS_TERMINAL_IMMUTABLE_DDL = """
CREATE TRIGGER migration_run_intents_terminal_immutable
BEFORE UPDATE ON migration_run_intents
FOR EACH ROW
WHEN OLD.status <> 'pending'
 AND (NEW.status <> OLD.status
      OR NEW.updated_at <> OLD.updated_at
      OR NEW.completed_at <> OLD.completed_at
      OR NEW.needs_review_reason <> OLD.needs_review_reason)
BEGIN
    SELECT RAISE(ABORT, 'terminal migration runs are immutable');
END
"""

_MIGRATION_RUN_INTENTS_NO_DELETE_DDL = """
CREATE TRIGGER migration_run_intents_no_delete
BEFORE DELETE ON migration_run_intents
BEGIN
    SELECT RAISE(ABORT, 'migration_run_intents are immutable');
END
"""

# 逐商品证据：身份/指纹/时间列不可 UPDATE。
_MIGRATION_PRODUCT_EVIDENCE_NO_REWRITE_DDL = """
CREATE TRIGGER migration_product_evidence_no_rewrite
BEFORE UPDATE ON migration_product_evidence
FOR EACH ROW
WHEN NEW.run_id <> OLD.run_id
  OR NEW.product_key <> OLD.product_key
  OR NEW.source_sha256 <> OLD.source_sha256
  OR NEW.conversion_sha256 <> OLD.conversion_sha256
  OR NEW.mutation_id <> OLD.mutation_id
  OR NEW.revision_id <> OLD.revision_id
  OR NEW.created_at <> OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'migration product evidence identity is immutable');
END
"""

# 逐商品状态只允许 pending -> completed / needs_review。
_MIGRATION_PRODUCT_EVIDENCE_STATUS_TRANSITION_DDL = """
CREATE TRIGGER migration_product_evidence_status_transition
BEFORE UPDATE OF status ON migration_product_evidence
FOR EACH ROW
WHEN OLD.status <> NEW.status
BEGIN
    SELECT CASE
        WHEN OLD.status = 'pending'
             AND NEW.status IN ('completed', 'needs_review')
        THEN NULL
        ELSE RAISE(ABORT, 'illegal migration product evidence status transition')
    END;
END
"""

# 终态逐商品行整体不可改写（含完成结果列与时间）。
_MIGRATION_PRODUCT_EVIDENCE_TERMINAL_IMMUTABLE_DDL = """
CREATE TRIGGER migration_product_evidence_terminal_immutable
BEFORE UPDATE ON migration_product_evidence
FOR EACH ROW
WHEN OLD.status <> 'pending'
 AND (NEW.status <> OLD.status
      OR NEW.updated_at <> OLD.updated_at
      OR NEW.completed_at <> OLD.completed_at
      OR NEW.needs_review_reason <> OLD.needs_review_reason
      OR NEW.product_number <> OLD.product_number
      OR NEW.product_sha256 <> OLD.product_sha256
      OR NEW.media_manifest_sha256 <> OLD.media_manifest_sha256
      OR NEW.sku_allocation_sha256 <> OLD.sku_allocation_sha256)
BEGIN
    SELECT RAISE(ABORT, 'terminal migration product evidence is immutable');
END
"""

_MIGRATION_PRODUCT_EVIDENCE_NO_DELETE_DDL = """
CREATE TRIGGER migration_product_evidence_no_delete
BEFORE DELETE ON migration_product_evidence
BEGIN
    SELECT RAISE(ABORT, 'migration_product_evidence are immutable');
END
"""

# mutation_id / revision_id 全局唯一：同一次迁移证据中一个 mutation/revision 只允许
# 一条逐商品证据（防止重复分配/重复证据；app 层幂等判定依赖该约束）。
_UQ_MIGRATION_EVIDENCE_MUTATION_ID_DDL = """
CREATE UNIQUE INDEX uq_migration_product_evidence_mutation_id
    ON migration_product_evidence (mutation_id)
"""

_UQ_MIGRATION_EVIDENCE_REVISION_ID_DDL = """
CREATE UNIQUE INDEX uq_migration_product_evidence_revision_id
    ON migration_product_evidence (revision_id)
"""


# ---------------------------------------------------------------- 版本 7 DDL（S3-03B）

# Intake Session 临时态（SQLite 只保存 canonical JSON 单行文档）。
# 只派生 session_id / version / mutation_id 三个列：主键、乐观并发线性 CAS 的
# 非负版本、Apply 重放身份（非空时全局唯一，禁止两个 Session 记录同一
# mutation）。时间/状态/Proposal/AI Run 审计等其余内容只保存在文档内（不设
# 可漂移的重复列）；列与文档身份/版本/mutation 的一致性由 Repository 读侧严格
# 复核，损坏/篡改行 fail-closed。identity token 数据库层拒绝空文本与控制字符；
# canonical_document 必须为非空 BLOB/TEXT（canonical 文本语义由应用层严格
# 编解码校验，数据库层只保证非空形状）。
_INTAKE_SESSIONS_DDL = """
CREATE TABLE intake_sessions (
    session_id         TEXT PRIMARY KEY NOT NULL
                       CHECK (session_id <> ''
                              AND session_id NOT GLOB
                                  '*[' || char(1) || '-' || char(32)
                                  || char(127) || ']*'),
    version            INTEGER NOT NULL
                       CHECK (typeof(version) = 'integer')
                       CHECK (version >= 0),
    mutation_id        TEXT
                       CHECK (mutation_id IS NULL
                              OR (mutation_id <> ''
                                  AND mutation_id NOT GLOB
                                      '*[' || char(1) || '-' || char(32)
                                      || char(127) || ']*')),
    canonical_document BLOB NOT NULL
                       CHECK (typeof(canonical_document) IN ('blob', 'text'))
                       CHECK (length(canonical_document) > 0)
)
"""

# mutation_id 非空时唯一（Apply 重放身份；NULL 不参与，多条 DRAFT 行可并存）。
_UQ_INTAKE_SESSIONS_MUTATION_ID_DDL = """
CREATE UNIQUE INDEX uq_intake_sessions_mutation_id
    ON intake_sessions (mutation_id)
    WHERE mutation_id IS NOT NULL
"""


# ---------------------------------------------------------------- 版本 8 DDL（S3-03D）

# 主图版本（每个版本一行）。版本基础身份（hero_version_id/product_key）、
# 来源 Apply mutation（source_mutation_id）与创建审计（created_by/created_at）不可
# 改写；版本名由应用层 Unicode casefold 派生 name_key 并由数据库强制
# (product_key, name_key) 唯一。source_mutation_id 一对一引用 immutable
# ``mutation_intents`` 并全局 UNIQUE —— 一个 Product Apply mutation 最多产生一个
# 正式 Hero Version，保证可审计/崩溃恢复关联；初始 Apply 在同一 finalize 事务内
# 创建版本时写入同一个 mutation_id。identity token/名称列数据库层拒绝空文本、
# 控制字符与 ASCII 空白（完整 V2 10.3 名称规则由应用层严格校验，数据库只做最小
# 可防御约束）；状态只允许 draft/ready/archived 三值。
_HERO_VERSIONS_DDL = """
CREATE TABLE hero_versions (
    hero_version_id     TEXT PRIMARY KEY NOT NULL
                        CHECK (hero_version_id <> ''
                               AND hero_version_id NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    product_key         TEXT NOT NULL
                        CHECK (product_key <> ''
                               AND product_key NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    version_name        TEXT NOT NULL
                        CHECK (version_name <> ''
                               AND version_name NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    name_key            TEXT NOT NULL
                        CHECK (name_key <> ''
                               AND name_key NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    source_mutation_id  TEXT NOT NULL
                        REFERENCES mutation_intents (mutation_id)
                        CHECK (source_mutation_id <> ''
                               AND source_mutation_id NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    status              TEXT NOT NULL
                        CHECK (status IN ('draft', 'ready', 'archived')),
    created_by          TEXT NOT NULL
                        CHECK (created_by <> ''),
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE (product_key, name_key),
    UNIQUE (source_mutation_id),
    CHECK (updated_at >= created_at)
)
"""

# 版本基础身份、来源 mutation 与创建审计不可改写：任何把它们改写成不同值的
# UPDATE 一律 ABORT。
_HERO_VERSIONS_NO_REWRITE_DDL = """
CREATE TRIGGER hero_versions_no_rewrite
BEFORE UPDATE ON hero_versions
FOR EACH ROW
WHEN NEW.hero_version_id <> OLD.hero_version_id
  OR NEW.product_key <> OLD.product_key
  OR NEW.source_mutation_id <> OLD.source_mutation_id
  OR NEW.created_by <> OLD.created_by
  OR NEW.created_at <> OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'hero version identity and creation audit are immutable');
END
"""

# 版本只能以 DRAFT 创建（初始 Apply 在同一 finalize 事务内先建 DRAFT+绑定，再
# 以状态迁移提交为 READY；不允许直接写入 READY/ARCHIVED 行绕过绑定顺序）。
_HERO_VERSIONS_DRAFT_ONLY_INSERT_DDL = """
CREATE TRIGGER hero_versions_draft_only_insert
BEFORE INSERT ON hero_versions
FOR EACH ROW
WHEN NEW.status <> 'draft'
BEGIN
    SELECT RAISE(ABORT, 'hero versions must be created as draft');
END
"""

# 状态只允许 draft -> ready / ready -> archived 的单向推进；其余一律拒绝。
_HERO_VERSIONS_STATUS_TRANSITION_DDL = """
CREATE TRIGGER hero_versions_status_transition
BEFORE UPDATE OF status ON hero_versions
FOR EACH ROW
WHEN OLD.status <> NEW.status
BEGIN
    SELECT CASE
        WHEN OLD.status = 'draft' AND NEW.status = 'ready' THEN NULL
        WHEN OLD.status = 'ready' AND NEW.status = 'archived' THEN NULL
        ELSE RAISE(ABORT, 'illegal hero version status transition')
    END;
END
"""

# READY/ARCHIVED 后不可变：非 draft 行只允许一次 ready -> archived 状态迁移
# （名称/name_key/身份/创建审计全部保持不变，updated_at 不倒退）；改名只能在
# DRAFT 期进行，改动 = 克隆新版本。
_HERO_VERSIONS_NON_DRAFT_FROZEN_DDL = """
CREATE TRIGGER hero_versions_non_draft_frozen
BEFORE UPDATE ON hero_versions
FOR EACH ROW
WHEN OLD.status <> 'draft'
 AND NOT (OLD.status = 'ready'
          AND NEW.status = 'archived'
          AND NEW.hero_version_id = OLD.hero_version_id
          AND NEW.product_key = OLD.product_key
          AND NEW.version_name = OLD.version_name
          AND NEW.name_key = OLD.name_key
          AND NEW.created_by = OLD.created_by
          AND NEW.created_at = OLD.created_at
          AND NEW.updated_at >= OLD.updated_at)
BEGIN
    SELECT RAISE(ABORT, 'hero versions are immutable once ready');
END
"""

# 终态（READY/ARCHIVED）版本行不可删除；DRAFT 行在无绑定引用时可删除。
_HERO_VERSIONS_TERMINAL_NO_DELETE_DDL = """
CREATE TRIGGER hero_versions_terminal_no_delete
BEFORE DELETE ON hero_versions
FOR EACH ROW
WHEN OLD.status <> 'draft'
BEGIN
    SELECT RAISE(ABORT, 'terminal hero versions are immutable');
END
"""

# Variant 主图绑定行：每 (版本, Variant) 恰好一条（复合主键；初始 Apply 固定
# sort_order=0），内容只引用 64 位小写 SHA-256；identity token 数据库层拒绝空
# 文本/控制字符/空白，顺序为非负整数。完整覆盖（每个活动 Variant 恰好一条）由
# 编译器与 UoW 双重校验。
_HERO_VERSION_BINDINGS_DDL = """
CREATE TABLE hero_version_bindings (
    hero_version_id TEXT NOT NULL
                    REFERENCES hero_versions (hero_version_id)
                    CHECK (hero_version_id <> ''
                           AND hero_version_id NOT GLOB
                               '*[' || char(1) || '-' || char(32)
                               || char(127) || ']*'),
    variant_id      TEXT NOT NULL
                    CHECK (variant_id <> ''
                           AND variant_id NOT GLOB
                               '*[' || char(1) || '-' || char(32)
                               || char(127) || ']*'),
    sort_order      INTEGER NOT NULL
                    CHECK (typeof(sort_order) = 'integer')
                    CHECK (sort_order >= 0),
    media_sha256    TEXT NOT NULL
                    CHECK (length(media_sha256) = 64
                           AND media_sha256 NOT GLOB '*[^0-9a-f]*'),
    created_at      TEXT NOT NULL,
    PRIMARY KEY (hero_version_id, variant_id)
)
"""

# 绑定只能写入仍为 DRAFT 的父版本（READY/ARCHIVED 后绑定不可改；父版本缺失或
# 非 draft 一律拒绝——初始 Apply 先建 DRAFT 版本再插绑定）。
_HERO_VERSION_BINDINGS_DRAFT_PARENT_INSERT_DDL = """
CREATE TRIGGER hero_version_bindings_draft_parent_insert
BEFORE INSERT ON hero_version_bindings
FOR EACH ROW
WHEN (SELECT status FROM hero_versions
      WHERE hero_version_id = NEW.hero_version_id) <> 'draft'
BEGIN
    SELECT RAISE(ABORT, 'hero bindings can only be added to a draft hero version');
END
"""

# 绑定行是不可变行：改写一律 ABORT（编辑/重排 = DRAFT 期删除后重建）。
_HERO_VERSION_BINDINGS_NO_UPDATE_DDL = """
CREATE TRIGGER hero_version_bindings_no_update
BEFORE UPDATE ON hero_version_bindings
BEGIN
    SELECT RAISE(ABORT, 'hero version bindings are immutable rows');
END
"""

# 绑定删除只允许在父版本仍为 DRAFT 时（READY/ARCHIVED 后绑定不可改）。
_HERO_VERSION_BINDINGS_DRAFT_PARENT_DELETE_DDL = """
CREATE TRIGGER hero_version_bindings_draft_parent_delete
BEFORE DELETE ON hero_version_bindings
FOR EACH ROW
WHEN (SELECT status FROM hero_versions
      WHERE hero_version_id = OLD.hero_version_id) <> 'draft'
BEGIN
    SELECT RAISE(ABORT, 'hero bindings can only be removed from a draft hero version');
END
"""

# 初始 Hero intent（immutable pending）：mutation_id 一对一引用 immutable
# mutation_intents（一次 Product Apply 的持久初始主图意图，崩溃恢复确定性来源，
# 与 SKU intent 同一 mutation_id）。hero_intent_json 必须为严格 canonical JSON
# object（数据库层最小约束：非空、无控制字符、json object 形状；自包含身份/
# 绑定/名称的 canonical 文本语义由应用层严格编解码校验，数据库只保证形状）。
_PRODUCT_INITIAL_HERO_INTENTS_DDL = """
CREATE TABLE product_initial_hero_intents (
    mutation_id      TEXT PRIMARY KEY NOT NULL
                     REFERENCES mutation_intents (mutation_id)
                     CHECK (mutation_id <> ''
                            AND mutation_id NOT GLOB
                                '*[' || char(1) || '-' || char(31)
                                || char(127) || ']*'),
    hero_intent_json TEXT NOT NULL
                     CHECK (hero_intent_json <> '')
                     CHECK (hero_intent_json NOT GLOB
                                '*[' || char(1) || '-' || char(31)
                                || char(127) || ']*')
                     CHECK (CASE WHEN json_valid(hero_intent_json)
                                 THEN json_type(hero_intent_json) = 'object'
                                 ELSE 0 END)
)
"""

# immutable：初始 Hero intent 一经写入不可改写、不可移除（恢复确定性依赖该约束；
# 不提供清理或级联删除）。
_PRODUCT_INITIAL_HERO_INTENTS_NO_UPDATE_DDL = """
CREATE TRIGGER product_initial_hero_intents_no_update
BEFORE UPDATE ON product_initial_hero_intents
BEGIN
    SELECT RAISE(ABORT, 'product_initial_hero_intents are immutable');
END
"""

_PRODUCT_INITIAL_HERO_INTENTS_NO_DELETE_DDL = """
CREATE TRIGGER product_initial_hero_intents_no_delete
BEFORE DELETE ON product_initial_hero_intents
BEGIN
    SELECT RAISE(ABORT, 'product_initial_hero_intents are immutable');
END
"""


# ---------------------------------------------------------------- 版本 9 DDL（S4-02C1）

# 全局内容事实（immutable）：同一 SHA-256 内容跨 Product 只存一份可解码事实
# （image_format/width/height/byte_size + 事实首次创建时间），供 Product Gallery
# 关联行复用（跨 Product 去重基础）。sha256 数据库层强制 64 位小写十六进制；
# 尺寸与字节数为正整数（typeof integer）；image_format 为稳定小写格式码形状的非空
# 文本、无控制字符（完整代码词表由应用层严格校验，数据库只做最小防御）。媒体
# bytes 不入本表（内容寻址 Blob 单份存储，见 MediaBlobRepository）；本表行只增不改。
_MEDIA_ASSET_FACTS_DDL = """
CREATE TABLE media_asset_facts (
    sha256       TEXT PRIMARY KEY NOT NULL
                 CHECK (length(sha256) = 64
                        AND sha256 NOT GLOB '*[^0-9a-f]*'),
    image_format TEXT NOT NULL
                 CHECK (image_format <> ''
                        AND image_format NOT GLOB
                            '*[' || char(1) || '-' || char(31)
                            || char(127) || ']*'),
    width        INTEGER NOT NULL
                 CHECK (typeof(width) = 'integer')
                 CHECK (width >= 1),
    height       INTEGER NOT NULL
                 CHECK (typeof(height) = 'integer')
                 CHECK (height >= 1),
    byte_size    INTEGER NOT NULL
                 CHECK (typeof(byte_size) = 'integer')
                 CHECK (byte_size >= 1),
    created_at   TEXT NOT NULL
)
"""

# immutable：全局事实一经写入不可改写、不可移除（内容寻址复用与去重的确定性基础；
# 不提供清理或级联删除）。
_MEDIA_ASSET_FACTS_NO_UPDATE_DDL = """
CREATE TRIGGER media_asset_facts_no_update
BEFORE UPDATE ON media_asset_facts
BEGIN
    SELECT RAISE(ABORT, 'media_asset_facts are immutable');
END
"""

_MEDIA_ASSET_FACTS_NO_DELETE_DDL = """
CREATE TRIGGER media_asset_facts_no_delete
BEFORE DELETE ON media_asset_facts
BEGIN
    SELECT RAISE(ABORT, 'media_asset_facts are immutable');
END
"""

# Product → Gallery 关联（immutable）：每 (product_key, sha256) 一条素材行，显式
# 携带该 Product 的 basename 与登记审计（created_by/created_at）；sha256 外键引用
# 全局 ``media_asset_facts``（同一 sha 内容可被多 Product 各登记一行，复用同一份
# 事实、不复制）。identity token（product_key）数据库层拒绝空文本、控制字符与
# ASCII 空白；basename/created_by 拒绝空文本与控制字符（basename 允许内部空格，
# 完整脱敏规则由应用层校验）。不存 bytes/路径/临时 ID/角色/顺序（Gallery 只浏览
# 素材，归属绑定由 Hero/详情图显式引用表达）；本表行只增不改。
_PRODUCT_GALLERY_ASSETS_DDL = """
CREATE TABLE product_gallery_assets (
    product_key TEXT NOT NULL
                CHECK (product_key <> ''
                       AND product_key NOT GLOB
                           '*[' || char(1) || '-' || char(32)
                           || char(127) || ']*'),
    sha256      TEXT NOT NULL
                REFERENCES media_asset_facts (sha256)
                CHECK (length(sha256) = 64
                       AND sha256 NOT GLOB '*[^0-9a-f]*'),
    basename    TEXT NOT NULL
                CHECK (basename <> ''
                       AND basename NOT GLOB
                           '*[' || char(1) || '-' || char(31)
                           || char(127) || ']*'),
    created_by  TEXT NOT NULL
                CHECK (created_by <> ''
                       AND created_by NOT GLOB
                           '*[' || char(1) || '-' || char(31)
                           || char(127) || ']*'),
    created_at  TEXT NOT NULL,
    PRIMARY KEY (product_key, sha256)
)
"""

# immutable：Product Gallery 关联行一经写入不可改写、不可移除（Gallery 无编辑/
# 清空/删除语义；不提供清理或级联删除）。
_PRODUCT_GALLERY_ASSETS_NO_UPDATE_DDL = """
CREATE TRIGGER product_gallery_assets_no_update
BEFORE UPDATE ON product_gallery_assets
BEGIN
    SELECT RAISE(ABORT, 'product_gallery_assets are immutable');
END
"""

_PRODUCT_GALLERY_ASSETS_NO_DELETE_DDL = """
CREATE TRIGGER product_gallery_assets_no_delete
BEFORE DELETE ON product_gallery_assets
BEGIN
    SELECT RAISE(ABORT, 'product_gallery_assets are immutable');
END
"""


# ---------------------------------------------------------------- 版本 10 DDL（S4-02F1）

# 统一媒体写 mutation 的**终态幂等台账**（append-only；行只允许 INSERT）。
# mutation_id 主键全局唯一；(operation, idempotency_key) 表级唯一（幂等键为
# 媒体写栈的显式必填键，NULL 不合法）。operation/action 严格映射到已冻结的
# media.hero.mutate 八动作或 media.gallery.register 的 register；request_fingerprint
# 强制 64 位小写十六进制（请求规范指纹，供重放判定）。ExecutionContext 审计字段
# （actor/source/request_id/triggered_by）与 product_key/object_id 只存身份 token
# （数据库层最小防御：非空、无控制字符与 ASCII 空白）；worker 来源必须携带
# triggered_by。status 只允许终态 completed/needs_review，needs_review_reason 与
# 状态配对；occurred_at 为定宽 UTC 文本（encode_datetime canonical 形状，数据库层
# 有最小形状 CHECK）。本表**不存**媒体 bytes、路径、basename、Product/Revision 正文、
# 凭证或异常文本。
_MEDIA_MUTATIONS_DDL = """
CREATE TABLE media_mutations (
    mutation_id         TEXT PRIMARY KEY NOT NULL
                        CHECK (mutation_id <> ''
                               AND mutation_id NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    operation           TEXT NOT NULL
                        CHECK (operation IN ('media.hero.mutate',
                                             'media.gallery.register')),
    action              TEXT NOT NULL
                        CHECK (action <> ''
                               AND action NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    idempotency_key     TEXT NOT NULL
                        CHECK (idempotency_key <> ''
                               AND idempotency_key NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    -- 64 位小写十六进制：请求规范指纹（重放判定依据）。
    request_fingerprint TEXT NOT NULL
                        CHECK (length(request_fingerprint) = 64
                               AND request_fingerprint NOT GLOB '*[^0-9a-f]*'),
    actor               TEXT NOT NULL
                        CHECK (actor <> ''
                               AND actor NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    source              TEXT NOT NULL
                        CHECK (source IN ('web', 'cli', 'worker')),
    request_id          TEXT
                        CHECK (request_id IS NULL
                               OR (request_id <> ''
                                   AND request_id NOT GLOB
                                       '*[' || char(1) || '-' || char(32)
                                       || char(127) || ']*')),
    triggered_by        TEXT
                        CHECK (triggered_by IS NULL
                               OR (triggered_by <> ''
                                   AND triggered_by NOT GLOB
                                       '*[' || char(1) || '-' || char(32)
                                       || char(127) || ']*')),
    product_key         TEXT NOT NULL
                        CHECK (product_key <> ''
                               AND product_key NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    object_id           TEXT NOT NULL
                        CHECK (object_id <> ''
                               AND object_id NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    status              TEXT NOT NULL
                        CHECK (status IN ('completed', 'needs_review')),
    needs_review_reason TEXT
                        CHECK (needs_review_reason IS NULL
                               OR needs_review_reason <> ''),
    -- 定宽 UTC 文本（``_time.encode_datetime`` 产物
    -- YYYY-MM-DDTHH:MM:SS.ffffff+00:00）。数据库层最小形状防御：GLOB 全串匹配
    -- 隐含严格长度与 T/小数点/冒号/+00:00 分隔位置及数字占位；月份/日期/时钟的
    -- 语义范围由写入方编码保证，读侧严格回解校验。
    occurred_at         TEXT NOT NULL
                        CHECK (occurred_at GLOB
                               ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                || '+00:00')),
    -- operation/action 严格映射：media.hero.mutate 只允许冻结八动作；
    -- media.gallery.register 只允许 register（禁止跨家族 action 混写）。
    CHECK ((operation = 'media.hero.mutate'
            AND action IN ('create_draft', 'clone_draft', 'rename_draft',
                           'set_binding', 'remove_binding', 'promote',
                           'archive', 'delete_draft'))
           OR (operation = 'media.gallery.register' AND action = 'register')),
    -- worker 来源必须记录触发者（ExecutionContext 合同一致）。
    CHECK (source <> 'worker' OR triggered_by IS NOT NULL),
    -- 原因与状态配对：needs_review 必须携带原因；原因只在 needs_review 出现。
    CHECK (needs_review_reason IS NULL OR status = 'needs_review'),
    CHECK (status <> 'needs_review' OR needs_review_reason IS NOT NULL),
    UNIQUE (operation, idempotency_key)
)
"""

# append-only：终态台账行一经写入不可改写、不可移除（幂等判定依赖该约束；
# 不提供清理或级联删除）。
_MEDIA_MUTATIONS_NO_UPDATE_DDL = """
CREATE TRIGGER media_mutations_no_update
BEFORE UPDATE ON media_mutations
BEGIN
    SELECT RAISE(ABORT, 'media_mutations are append-only');
END
"""

_MEDIA_MUTATIONS_NO_DELETE_DDL = """
CREATE TRIGGER media_mutations_no_delete
BEFORE DELETE ON media_mutations
BEGIN
    SELECT RAISE(ABORT, 'media_mutations are append-only');
END
"""

# hero_versions 重建（版本 10）：迁移 8 版本行的**无损演进**。保留
# source_mutation_id 列名（既有 Product Apply 仍写它，FK mutation_intents 且全局
# 唯一），但改为可空；新增可空 source_hero_mutation_id（FK media_mutations 且
# 全局唯一）。两列必须恰好一个非空（行级 CHECK，NULL 用 ``IS`` 语义判定，不受
# 三值逻辑影响）；其余列/CHECK/唯一约束与 migration 8 逐项等价，另加两个来源
# 身份 trigger（见下）。
_HERO_VERSIONS_V10_DDL = """
CREATE TABLE hero_versions (
    hero_version_id         TEXT PRIMARY KEY NOT NULL
                            CHECK (hero_version_id <> ''
                                   AND hero_version_id NOT GLOB
                                       '*[' || char(1) || '-' || char(32)
                                       || char(127) || ']*'),
    product_key             TEXT NOT NULL
                            CHECK (product_key <> ''
                                   AND product_key NOT GLOB
                                       '*[' || char(1) || '-' || char(32)
                                       || char(127) || ']*'),
    version_name            TEXT NOT NULL
                            CHECK (version_name <> ''
                                   AND version_name NOT GLOB
                                       '*[' || char(1) || '-' || char(32)
                                       || char(127) || ']*'),
    name_key                TEXT NOT NULL
                            CHECK (name_key <> ''
                                   AND name_key NOT GLOB
                                       '*[' || char(1) || '-' || char(32)
                                       || char(127) || ']*'),
    -- 两种来源恰好一个非空：旧 Product Apply（mutation_intents，列名保持兼容）
    -- 或独立 Hero mutation（media_mutations，source_hero_mutation_id）。
    source_mutation_id      TEXT
                            REFERENCES mutation_intents (mutation_id)
                            CHECK (source_mutation_id IS NULL
                                   OR (source_mutation_id <> ''
                                       AND source_mutation_id NOT GLOB
                                           '*[' || char(1) || '-' || char(32)
                                           || char(127) || ']*')),
    source_hero_mutation_id TEXT
                            REFERENCES media_mutations (mutation_id)
                            CHECK (source_hero_mutation_id IS NULL
                                   OR (source_hero_mutation_id <> ''
                                       AND source_hero_mutation_id NOT GLOB
                                           '*[' || char(1) || '-' || char(32)
                                           || char(127) || ']*')),
    status                  TEXT NOT NULL
                            CHECK (status IN ('draft', 'ready', 'archived')),
    created_by              TEXT NOT NULL
                            CHECK (created_by <> ''),
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    UNIQUE (product_key, name_key),
    UNIQUE (source_mutation_id),
    UNIQUE (source_hero_mutation_id),
    CHECK ((source_mutation_id IS NULL) <> (source_hero_mutation_id IS NULL)),
    CHECK (updated_at >= created_at)
)
"""

# 版本基础身份、两种来源 mutation 与创建审计不可改写。比较用 ``IS``（NOT NULL 与
# NULL 之间双向不可改写、NULL 与 NULL 视为相等），任何把它们改写成不同值的
# UPDATE 一律 ABORT；NULL 不会被三值逻辑绕过。
_HERO_VERSIONS_NO_REWRITE_V10_DDL = """
CREATE TRIGGER hero_versions_no_rewrite
BEFORE UPDATE ON hero_versions
FOR EACH ROW
WHEN NOT (NEW.hero_version_id IS OLD.hero_version_id
      AND NEW.product_key IS OLD.product_key
      AND NEW.source_mutation_id IS OLD.source_mutation_id
      AND NEW.source_hero_mutation_id IS OLD.source_hero_mutation_id
      AND NEW.created_by IS OLD.created_by
      AND NEW.created_at IS OLD.created_at)
BEGIN
    SELECT RAISE(ABORT, 'hero version identity and creation audit are immutable');
END
"""

# 来源身份（独立 Hero mutation 来源）：source_hero_mutation_id 非空时，必须引用
# 同 product_key / 同 object_id（= 本版本 hero_version_id）的 media.hero.mutate
# completed CREATE_DRAFT 或 CLONE_DRAFT 记录。INSERT/UPDATE 双 trigger，防止跨商品
# /跨版本/错误 action/非 completed 的伪造来源。
_HERO_VERSIONS_HERO_SOURCE_IDENTITY_INSERT_DDL = """
CREATE TRIGGER hero_versions_hero_source_identity_insert
BEFORE INSERT ON hero_versions
FOR EACH ROW
WHEN NEW.source_hero_mutation_id IS NOT NULL
 AND NOT EXISTS (
     SELECT 1 FROM media_mutations
     WHERE mutation_id = NEW.source_hero_mutation_id
       AND operation = 'media.hero.mutate'
       AND action IN ('create_draft', 'clone_draft')
       AND status = 'completed'
       AND product_key = NEW.product_key
       AND object_id = NEW.hero_version_id)
BEGIN
    SELECT RAISE(ABORT, 'hero version source is not its own create or clone media mutation');
END
"""

_HERO_VERSIONS_HERO_SOURCE_IDENTITY_UPDATE_DDL = """
CREATE TRIGGER hero_versions_hero_source_identity_update
BEFORE UPDATE ON hero_versions
FOR EACH ROW
WHEN NEW.source_hero_mutation_id IS NOT NULL
 AND NOT EXISTS (
     SELECT 1 FROM media_mutations
     WHERE mutation_id = NEW.source_hero_mutation_id
       AND operation = 'media.hero.mutate'
       AND action IN ('create_draft', 'clone_draft')
       AND status = 'completed'
       AND product_key = NEW.product_key
       AND object_id = NEW.hero_version_id)
BEGIN
    SELECT RAISE(ABORT, 'hero version source is not its own create or clone media mutation');
END
"""

# 重建用 SQL 常量：版本 10 注册表的语句文本（migration 8 的 DDL 常量保持冻结）。
# 无源数据丢失的迁移顺序见 ``_REBUILD_HERO_TO_V10_STATEMENTS`` 注释。
_HERO_VERSIONS_COPY_TO_V10_DDL = """
INSERT INTO hero_versions (hero_version_id, product_key, version_name, name_key,
                           source_mutation_id, source_hero_mutation_id, status,
                           created_by, created_at, updated_at)
SELECT hero_version_id, product_key, version_name, name_key,
       source_mutation_id, NULL, status, created_by, created_at, updated_at
FROM hero_versions_old
"""

_HERO_VERSION_BINDINGS_COPY_TO_V10_DDL = """
INSERT INTO hero_version_bindings (hero_version_id, variant_id, sort_order,
                                   media_sha256, created_at)
SELECT hero_version_id, variant_id, sort_order, media_sha256, created_at
FROM hero_version_bindings_old
"""

# 终态冻结（版本 10 重建等价版）：READY/ARCHIVED 后不可变。与 migration 8 同语义
# （只允许一次 ready -> archived 状态迁移，名称/name_key/身份/两种来源/创建审计
# 全部不变，updated_at 不倒退），比较全部用 ``IS``，NULL 来源比较不受三值逻辑影响。
_HERO_VERSIONS_NON_DRAFT_FROZEN_V10_DDL = """
CREATE TRIGGER hero_versions_non_draft_frozen
BEFORE UPDATE ON hero_versions
FOR EACH ROW
WHEN OLD.status <> 'draft'
 AND NOT (OLD.status = 'ready'
          AND NEW.status = 'archived'
          AND NEW.hero_version_id IS OLD.hero_version_id
          AND NEW.product_key IS OLD.product_key
          AND NEW.version_name IS OLD.version_name
          AND NEW.name_key IS OLD.name_key
          AND NEW.source_mutation_id IS OLD.source_mutation_id
          AND NEW.source_hero_mutation_id IS OLD.source_hero_mutation_id
          AND NEW.created_by IS OLD.created_by
          AND NEW.created_at IS OLD.created_at
          AND NEW.updated_at >= OLD.updated_at)
BEGIN
    SELECT RAISE(ABORT, 'hero versions are immutable once ready');
END
"""


# ---------------------------------------------------------------- 版本 11 DDL（S5-01B）

# 统一库存/成本表。四张表均为 STRICT 表：INTEGER 列只接受整数存储（无法无损转
# 成整数的文本/浮点/NULL 被 SQLite 列类型拒绝；bool 与任意文本由 Repository/合同
# 层在绑定前以类型检查拒绝——SQLite 无法在存储层区分 bool(1) 与 int(1)，整数形态
# 文本（如 '5'）会被 SQLite 无损转换后存储）。全部 identity token 列沿用既有
# 约定拒绝空文本、ASCII 空白与控制字符；时间为定宽 UTC 文本（文本比较即时间比较）。

# 原子操作身份台账：一次 adjust/stocktake/reclassify（或 SKU 开户自动 INITIAL）
# 占一行。operation_id 主键 + idempotency_key 全局 UNIQUE 共同阻止身份漂移；
# request_fingerprint 保存稳定请求指纹供内容漂移检测；行 append-only。
_INVENTORY_OPERATIONS_DDL = """
CREATE TABLE inventory_operations (
    operation_id        TEXT PRIMARY KEY NOT NULL
                        CHECK (operation_id <> ''
                               AND operation_id NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    -- 原子提交类别：adjustment（含 INITIAL/RECEIPT/MANUAL_ADJUSTMENT 与 SKU 开户
    -- 自动 INITIAL）、stocktake、reclassify。
    kind                TEXT NOT NULL
                        CHECK (kind IN ('adjustment', 'stocktake', 'reclassify')),
    idempotency_key     TEXT NOT NULL
                        CHECK (idempotency_key <> ''
                               AND idempotency_key NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    -- 稳定请求指纹（64 位小写十六进制）：同一 operation 的内容漂移检测依据。
    request_fingerprint TEXT NOT NULL
                        CHECK (length(request_fingerprint) = 64
                               AND request_fingerprint NOT GLOB '*[^0-9a-f]*'),
    occurred_at         TEXT NOT NULL
                        CHECK (occurred_at GLOB
                               ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                || '+00:00')),
    UNIQUE (idempotency_key)
) STRICT
"""

# append-only：操作身份台账行一经写入不可改写、不可移除。
_INVENTORY_OPERATIONS_NO_UPDATE_DDL = """
CREATE TRIGGER inventory_operations_no_update
BEFORE UPDATE ON inventory_operations
BEGIN
    SELECT RAISE(ABORT, 'inventory_operations are append-only');
END
"""

_INVENTORY_OPERATIONS_NO_DELETE_DDL = """
CREATE TRIGGER inventory_operations_no_delete
BEFORE DELETE ON inventory_operations
BEGIN
    SELECT RAISE(ABORT, 'inventory_operations are append-only');
END
"""

# 权威库存流水（追加式；每行记录一次确定性余额迁移）。数量列为 SQLite INTEGER
# （STRICT 存储）；每类型方向静态规则与 DTO 一致（INITIAL 零差额零余额、RECEIPT>0、
# MANUAL_ADJUSTMENT≠0、OUT<0、IN>0）；reference_type/reference_id 全有或全无；
# 行本身只允许 INSERT。
_INVENTORY_MOVEMENTS_DDL = """
CREATE TABLE inventory_movements (
    movement_id        TEXT PRIMARY KEY NOT NULL
                       CHECK (movement_id <> ''
                              AND movement_id NOT GLOB
                                  '*[' || char(1) || '-' || char(32)
                                  || char(127) || ']*'),
    operation_id       TEXT NOT NULL
                       REFERENCES inventory_operations (operation_id)
                       CHECK (operation_id <> ''
                              AND operation_id NOT GLOB
                                  '*[' || char(1) || '-' || char(32)
                                  || char(127) || ']*'),
    internal_sku       TEXT NOT NULL
                       REFERENCES sku_assignments (internal_sku)
                       CHECK (internal_sku <> ''
                              AND internal_sku NOT GLOB
                                  '*[' || char(1) || '-' || char(32)
                                  || char(127) || ']*'),
    movement_type      TEXT NOT NULL
                       CHECK (movement_type IN ('initial', 'receipt',
                                                'manual_adjustment',
                                                'stocktake_adjustment',
                                                'sku_reclassify_out',
                                                'sku_reclassify_in')),
    quantity_delta     INTEGER NOT NULL,
    resulting_balance  INTEGER NOT NULL
                       CHECK (resulting_balance >= 0),
    reason             TEXT NOT NULL
                       CHECK (reason <> ''),
    actor_id           TEXT NOT NULL
                       CHECK (actor_id <> ''
                              AND actor_id NOT GLOB
                                  '*[' || char(1) || '-' || char(32)
                                  || char(127) || ']*'),
    idempotency_key    TEXT NOT NULL
                       CHECK (idempotency_key <> ''
                              AND idempotency_key NOT GLOB
                                  '*[' || char(1) || '-' || char(32)
                                  || char(127) || ']*'),
    occurred_at        TEXT NOT NULL
                       CHECK (occurred_at GLOB
                              ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                               || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                               || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                               || '+00:00')),
    reference_type     TEXT
                       CHECK (reference_type IS NULL
                              OR (reference_type <> ''
                                  AND reference_type NOT GLOB
                                      '*[' || char(1) || '-' || char(32)
                                      || char(127) || ']*')),
    reference_id       TEXT
                       CHECK (reference_id IS NULL
                              OR (reference_id <> ''
                                  AND reference_id NOT GLOB
                                      '*[' || char(1) || '-' || char(32)
                                      || char(127) || ']*')),
    -- 参考来源二元组必须成对出现（与合同一致）。
    CHECK ((reference_type IS NULL) = (reference_id IS NULL)),
    -- 每类型静态方向/取值规则（与 InventoryMovement DTO 一致，防御性重复）。
    CHECK (movement_type <> 'initial' OR (quantity_delta = 0 AND resulting_balance = 0)),
    CHECK (movement_type <> 'receipt' OR quantity_delta > 0),
    CHECK (movement_type <> 'manual_adjustment' OR quantity_delta <> 0),
    CHECK (movement_type <> 'sku_reclassify_out' OR quantity_delta < 0),
    CHECK (movement_type <> 'sku_reclassify_in' OR quantity_delta > 0)
) STRICT
"""

# 权威流水追加式：UPDATE/DELETE 一律拒绝（审计/对账重算依赖完整不可变历史）。
_INVENTORY_MOVEMENTS_NO_UPDATE_DDL = """
CREATE TRIGGER inventory_movements_no_update
BEFORE UPDATE ON inventory_movements
BEGIN
    SELECT RAISE(ABORT, 'inventory_movements are append-only');
END
"""

_INVENTORY_MOVEMENTS_NO_DELETE_DDL = """
CREATE TRIGGER inventory_movements_no_delete
BEFORE DELETE ON inventory_movements
BEGIN
    SELECT RAISE(ABORT, 'inventory_movements are append-only');
END
"""

# SKU 当前余额缓存（可重算；开户后行不可删除，只允许 Repository 在同一事务内以
# revision CAS 更新；任何独立于流水的 DELETE/INSERT 都破坏与流水的可核对关系，
# 读侧以最新流水/流水数 fail-closed 校验）。
_INVENTORY_BALANCES_DDL = """
CREATE TABLE inventory_balances (
    internal_sku TEXT PRIMARY KEY NOT NULL
                 REFERENCES sku_assignments (internal_sku)
                 CHECK (internal_sku <> ''
                        AND internal_sku NOT GLOB
                            '*[' || char(1) || '-' || char(32)
                            || char(127) || ']*'),
    on_hand      INTEGER NOT NULL
                 CHECK (on_hand >= 0),
    revision     INTEGER NOT NULL
                 CHECK (revision >= 1),
    updated_at   TEXT NOT NULL
                 CHECK (updated_at GLOB
                        ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                         || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                         || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                         || '+00:00'))
) STRICT
"""

# 余额缓存行不可删除（SKU 一经开户，余额行与流水共同存续）。
_INVENTORY_BALANCES_NO_DELETE_DDL = """
CREATE TRIGGER inventory_balances_no_delete
BEFORE DELETE ON inventory_balances
BEGIN
    SELECT RAISE(ABORT, 'inventory balance rows are not removable');
END
"""

# 追加式采购成本记录：amount 为 CLP 正整数（0 由 DTO/合同层拒绝，缺失成本 =
# 无记录/None）；currency 首版只允许 CLP；set_as_current 为显式 0/1 标记（旧行
# 永不改写，current 参考由读侧确定性推导）。行只允许 INSERT。
_PURCHASE_COST_RECORDS_DDL = """
CREATE TABLE purchase_cost_records (
    cost_record_id     TEXT PRIMARY KEY NOT NULL
                       CHECK (cost_record_id <> ''
                              AND cost_record_id NOT GLOB
                                  '*[' || char(1) || '-' || char(32)
                                  || char(127) || ']*'),
    internal_sku       TEXT NOT NULL
                       REFERENCES sku_assignments (internal_sku)
                       CHECK (internal_sku <> ''
                              AND internal_sku NOT GLOB
                                  '*[' || char(1) || '-' || char(32)
                                  || char(127) || ']*'),
    amount             INTEGER NOT NULL
                       CHECK (amount >= 1),
    currency           TEXT NOT NULL
                       CHECK (currency = 'CLP'),
    effective_at       TEXT NOT NULL
                       CHECK (effective_at GLOB
                              ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                               || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                               || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                               || '+00:00')),
    recorded_by        TEXT NOT NULL
                       CHECK (recorded_by <> ''
                              AND recorded_by NOT GLOB
                                  '*[' || char(1) || '-' || char(32)
                                  || char(127) || ']*'),
    reason             TEXT NOT NULL
                       CHECK (reason <> ''),
    created_at         TEXT NOT NULL
                       CHECK (created_at GLOB
                              ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                               || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                               || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                               || '+00:00')),
    receipt_reference  TEXT
                       CHECK (receipt_reference IS NULL
                              OR (receipt_reference <> ''
                                  AND receipt_reference NOT GLOB
                                      '*[' || char(1) || '-' || char(32)
                                      || char(127) || ']*')),
    set_as_current     INTEGER NOT NULL
                       CHECK (set_as_current IN (0, 1))
) STRICT
"""

# 追加式：成本行（含 set_as_current 标记）一经写入不可改写、不可移除。
_PURCHASE_COST_RECORDS_NO_UPDATE_DDL = """
CREATE TRIGGER purchase_cost_records_no_update
BEFORE UPDATE ON purchase_cost_records
BEGIN
    SELECT RAISE(ABORT, 'purchase_cost_records are append-only');
END
"""

_PURCHASE_COST_RECORDS_NO_DELETE_DDL = """
CREATE TRIGGER purchase_cost_records_no_delete
BEFORE DELETE ON purchase_cost_records
BEGIN
    SELECT RAISE(ABORT, 'purchase_cost_records are append-only');
END
"""

# SKU 开户固定指纹（自动 INITIAL 无外部请求，恒为同一确定字面量；不参与重放
# 判定，只为满足 64 位十六进制形状）。值为 sha256('sku-assignment-initial-open')。
_SKU_INITIAL_OPEN_FINGERPRINT = "1eb2c388e0c16bfaf65f9073e14ab237a24b35aece35a689fe90d7ad7a4269e8"

# 开户自动 INITIAL 的固定原因/actor/身份前缀（trigger 与 backfill 使用同一批常量，
# 保证两条路径产生的行逐字段一致；identity 列数据库层拒绝空白/控制字符）。
_SKU_INITIAL_REASON = "sku apply opens the inventory ledger at zero balance"
_SKU_INITIAL_ACTOR = "system:product-apply"

# 既有 SKU backfill：为迁移执行时全部已存在的 sku_assignments 确定性建立
# INITIAL=0 开户（operation + movement + balance 三行一套；时间 = 各自
# assigned_at/created_at，不依赖迁移执行时钟）。trigger 尚未创建，因此只针对
# 存量行执行一次；版本台账保证重复 migrate 不重复生成。
_INVENTORY_INITIAL_BACKFILL_OPERATIONS_DDL = """
INSERT INTO inventory_operations
    (operation_id, kind, idempotency_key, request_fingerprint, occurred_at)
SELECT 'inv-op-initial-' || internal_sku, 'adjustment',
       'inv-op-initial-' || internal_sku, '%s', created_at
FROM sku_assignments
ORDER BY rowid
""" % _SKU_INITIAL_OPEN_FINGERPRINT

_INVENTORY_INITIAL_BACKFILL_MOVEMENTS_DDL = """
INSERT INTO inventory_movements
    (movement_id, operation_id, internal_sku, movement_type, quantity_delta,
     resulting_balance, reason, actor_id, idempotency_key, occurred_at,
     reference_type, reference_id)
SELECT 'inv-mv-initial-' || internal_sku, 'inv-op-initial-' || internal_sku,
       internal_sku, 'initial', 0, 0, '%s', '%s',
       'inv-op-initial-' || internal_sku, created_at, NULL, NULL
FROM sku_assignments
ORDER BY rowid
""" % (_SKU_INITIAL_REASON, _SKU_INITIAL_ACTOR)

_INVENTORY_INITIAL_BACKFILL_BALANCES_DDL = """
INSERT INTO inventory_balances (internal_sku, on_hand, revision, updated_at)
SELECT internal_sku, 0, 1, created_at
FROM sku_assignments
ORDER BY rowid
"""

# 未来 SKU Apply 自动开户：任何 sku_assignments INSERT 都在**同一 SQLite 事务**
# 内建立 INITIAL=0 开户（与 backfill 完全相同的行形状与常量）。Product Apply / V1
# 迁移事务回滚时，这些行随 INSERT 一同回滚；不提供清理或级联删除。
_SKU_ASSIGNMENTS_OPEN_INVENTORY_LEDGER_DDL = """
CREATE TRIGGER sku_assignments_open_inventory_ledger
AFTER INSERT ON sku_assignments
FOR EACH ROW
BEGIN
    INSERT INTO inventory_operations
        (operation_id, kind, idempotency_key, request_fingerprint, occurred_at)
    VALUES ('inv-op-initial-' || NEW.internal_sku, 'adjustment',
            'inv-op-initial-' || NEW.internal_sku, '%s', NEW.created_at);
    INSERT INTO inventory_movements
        (movement_id, operation_id, internal_sku, movement_type, quantity_delta,
         resulting_balance, reason, actor_id, idempotency_key, occurred_at,
         reference_type, reference_id)
    VALUES ('inv-mv-initial-' || NEW.internal_sku,
            'inv-op-initial-' || NEW.internal_sku, NEW.internal_sku, 'initial',
            0, 0, '%s', '%s', 'inv-op-initial-' || NEW.internal_sku,
            NEW.created_at, NULL, NULL);
    INSERT INTO inventory_balances (internal_sku, on_hand, revision, updated_at)
    VALUES (NEW.internal_sku, 0, 1, NEW.created_at);
END
""" % (_SKU_INITIAL_OPEN_FINGERPRINT, _SKU_INITIAL_REASON, _SKU_INITIAL_ACTOR)


# ---------------------------------------------------------------- 版本 12 DDL（S5-02B）

# 渠道库存占用 / 安全重分配 / UNKNOWN 对账六表（全部 STRICT）。约定：
#  - internal_sku 一律外键引用不可变 sku_assignments；channel_account_key 为不透明
#    账号键，只做 token 形状约束（数据库层拒绝空文本与控制字符），不存任何凭据。
#  - 历史/推进/证据行 append-only（trigger 拒绝 UPDATE/DELETE）；状态 token 与
#    合同枚举精确一致；时间统一定宽 UTC 文本；指纹为 64 位小写十六进制。
#  - 数量列 INTEGER（STRICT：文本/浮点/NULL 被列类型拒绝；bool 与任意文本由
#    Repository/合同层在绑定前以类型检查拒绝）。

# 当前占用行缓存：唯一身份 (internal_sku, channel_account_key)；confirmed 与
# unknown 均为非负整数；行一经建立不可删除。writer_* 三列指向**写入该行当前
# 数量快照**的不可变历史行（occupancy_change_history 或 reallocation_plan_history），
# 供 Repository 读侧逐行复核缓存与历史一致（损坏/篡改 fail-closed）；Repository
# 在同一 IMMEDIATE 事务内追加历史 + 更新缓存，绝不独立改写。
_CHANNEL_ALLOCATIONS_DDL = """
CREATE TABLE channel_allocations (
    internal_sku              TEXT NOT NULL
                              REFERENCES sku_assignments (internal_sku)
                              CHECK (internal_sku <> ''
                                     AND internal_sku NOT GLOB
                                         '*[' || char(1) || '-' || char(32)
                                         || char(127) || ']*'),
    channel_account_key       TEXT NOT NULL
                              CHECK (channel_account_key <> ''
                                     AND channel_account_key NOT GLOB
                                         '*[' || char(1) || '-' || char(32)
                                         || char(127) || ']*'),
    confirmed_quantity        INTEGER NOT NULL
                              CHECK (confirmed_quantity >= 0),
    unknown_exposure_quantity INTEGER NOT NULL
                              CHECK (unknown_exposure_quantity >= 0),
    writer_type               TEXT NOT NULL
                              CHECK (writer_type IN ('change', 'plan')),
    writer_id                 TEXT NOT NULL
                              CHECK (writer_id <> ''
                                     AND writer_id NOT GLOB
                                         '*[' || char(1) || '-' || char(32)
                                         || char(127) || ']*'),
    writer_state              TEXT NOT NULL
                              CHECK (writer_state <> ''
                                     AND writer_state NOT GLOB
                                         '*[' || char(1) || '-' || char(32)
                                         || char(127) || ']*'),
    PRIMARY KEY (internal_sku, channel_account_key)
) STRICT
"""

# 占用行不可删除（占用历史/审计依赖行永久存续；归零行保留）。
_CHANNEL_ALLOCATIONS_NO_DELETE_DDL = """
CREATE TRIGGER channel_allocations_no_delete
BEFORE DELETE ON channel_allocations
BEGIN
    SELECT RAISE(ABORT, 'channel allocation rows are not removable');
END
"""

# 单渠道占用变更的**追加式历史**：(change_id, status) 复合主键保证每个计划状态至多
# 落一次（状态机无环；同键重放由 Repository 判定幂等/漂移）。每行保存该提交的
# operation 身份、目标行数量快照（结果占用行）与稳定请求指纹。
_OCCUPANCY_CHANGE_HISTORY_DDL = """
CREATE TABLE occupancy_change_history (
    change_id              TEXT NOT NULL
                           CHECK (change_id <> ''
                                  AND change_id NOT GLOB
                                      '*[' || char(1) || '-' || char(32)
                                      || char(127) || ']*'),
    status                 TEXT NOT NULL
                           CHECK (status IN ('draft', 'confirmed', 'queued',
                                             'cancelled', 'succeeded', 'unknown',
                                             'failed', 'needs_review')),
    operation_id           TEXT NOT NULL
                           CHECK (operation_id <> ''
                                  AND operation_id NOT GLOB
                                      '*[' || char(1) || '-' || char(32)
                                      || char(127) || ']*'),
    internal_sku           TEXT NOT NULL
                           REFERENCES sku_assignments (internal_sku)
                           CHECK (internal_sku <> ''
                                  AND internal_sku NOT GLOB
                                      '*[' || char(1) || '-' || char(32)
                                      || char(127) || ']*'),
    channel_account_key    TEXT NOT NULL
                           CHECK (channel_account_key <> ''
                                  AND channel_account_key NOT GLOB
                                      '*[' || char(1) || '-' || char(32)
                                      || char(127) || ']*'),
    quantity_delta         INTEGER NOT NULL
                           CHECK (quantity_delta <> 0),
    confirmed_after        INTEGER NOT NULL
                           CHECK (confirmed_after >= 0),
    unknown_after          INTEGER NOT NULL
                           CHECK (unknown_after >= 0),
    request_fingerprint    TEXT NOT NULL
                           CHECK (length(request_fingerprint) = 64
                                  AND request_fingerprint NOT GLOB '*[^0-9a-f]*'),
    PRIMARY KEY (change_id, status)
) STRICT
"""

# append-only：占用变更历史一经写入不可改写、不可移除。
_OCCUPANCY_CHANGE_HISTORY_NO_UPDATE_DDL = """
CREATE TRIGGER occupancy_change_history_no_update
BEFORE UPDATE ON occupancy_change_history
BEGIN
    SELECT RAISE(ABORT, 'occupancy change history is append-only');
END
"""

_OCCUPANCY_CHANGE_HISTORY_NO_DELETE_DDL = """
CREATE TRIGGER occupancy_change_history_no_delete
BEFORE DELETE ON occupancy_change_history
BEGIN
    SELECT RAISE(ABORT, 'occupancy change history is append-only');
END
"""

# 重分配计划**当前状态缓存**：plan_id 主键 + operation_id/internal_sku 静态身份 +
# 八个状态 token + 步进下标；content_fingerprint 冻结计划静态内容（operation/sku/
# 有序步骤）供读侧复核。状态/下标推进只允许 Repository 在同一 IMMEDIATE 事务内
# 与 reallocation_plan_history 追加同步完成。
_REALLOCATION_PLANS_DDL = """
CREATE TABLE reallocation_plans (
    plan_id             TEXT PRIMARY KEY NOT NULL
                        CHECK (plan_id <> ''
                               AND plan_id NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    operation_id        TEXT NOT NULL
                        CHECK (operation_id <> ''
                               AND operation_id NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    internal_sku        TEXT NOT NULL
                        REFERENCES sku_assignments (internal_sku)
                        CHECK (internal_sku <> ''
                               AND internal_sku NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    status              TEXT NOT NULL
                        CHECK (status IN ('draft', 'approved', 'decreasing',
                                          'increasing', 'succeeded', 'unknown',
                                          'failed', 'needs_review')),
    step_index          INTEGER NOT NULL
                        CHECK (step_index >= 0),
    content_fingerprint TEXT NOT NULL
                        CHECK (length(content_fingerprint) = 64
                               AND content_fingerprint NOT GLOB '*[^0-9a-f]*')
) STRICT
"""

# 计划缓存行不可删除（与历史/审计共存续）。
_REALLOCATION_PLANS_NO_DELETE_DDL = """
CREATE TRIGGER reallocation_plans_no_delete
BEFORE DELETE ON reallocation_plans
BEGIN
    SELECT RAISE(ABORT, 'reallocation plan rows are not removable');
END
"""

# 计划的**有序步骤**：先减后增排序（静态校验在 Repository 以合同 DTO 构造/读回
# 复核；数据库层只约束单行形状）。(plan_id, ordinal) 主键、同一计划渠道唯一。
_REALLOCATION_PLAN_STEPS_DDL = """
CREATE TABLE reallocation_plan_steps (
    plan_id             TEXT NOT NULL
                        REFERENCES reallocation_plans (plan_id)
                        CHECK (plan_id <> ''
                               AND plan_id NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    ordinal             INTEGER NOT NULL
                        CHECK (ordinal >= 0),
    channel_account_key TEXT NOT NULL
                        CHECK (channel_account_key <> ''
                               AND channel_account_key NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    quantity_delta      INTEGER NOT NULL
                        CHECK (quantity_delta <> 0),
    PRIMARY KEY (plan_id, ordinal),
    UNIQUE (plan_id, channel_account_key)
) STRICT
"""

# 步骤静态不可改写（同一计划一旦建档，渠道/数量/顺序不再变化）。
_REALLOCATION_PLAN_STEPS_NO_UPDATE_DDL = """
CREATE TRIGGER reallocation_plan_steps_no_update
BEFORE UPDATE ON reallocation_plan_steps
BEGIN
    SELECT RAISE(ABORT, 'reallocation plan steps are immutable');
END
"""

_REALLOCATION_PLAN_STEPS_NO_DELETE_DDL = """
CREATE TRIGGER reallocation_plan_steps_no_delete
BEFORE DELETE ON reallocation_plan_steps
BEGIN
    SELECT RAISE(ABORT, 'reallocation plan steps are immutable');
END
"""

# 重分配计划的**追加式推进历史**：(plan_id, status, step_index) 复合主键 —— 状态
# 机无环且 step_index 单调推进，任一 (状态, 下标) 至多落一次；同键重放由 Repository
# 判定幂等/漂移。DRAFT/APPROVED 中性推进行不涉占用行（channel/数量快照为 NULL）；
# 执行/停滞/对账推进行记录该步骤渠道与结果行数量快照（与 channel_allocations 的
# writer 指针互相对齐）。
_REALLOCATION_PLAN_HISTORY_DDL = """
CREATE TABLE reallocation_plan_history (
    plan_id              TEXT NOT NULL
                         CHECK (plan_id <> ''
                                AND plan_id NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    status               TEXT NOT NULL
                         CHECK (status IN ('draft', 'approved', 'decreasing',
                                           'increasing', 'succeeded', 'unknown',
                                           'failed', 'needs_review')),
    step_index           INTEGER NOT NULL
                         CHECK (step_index >= 0),
    channel_account_key  TEXT
                         CHECK (channel_account_key IS NULL
                                OR (channel_account_key <> ''
                                    AND channel_account_key NOT GLOB
                                        '*[' || char(1) || '-' || char(32)
                                        || char(127) || ']*')),
    confirmed_after      INTEGER
                         CHECK (confirmed_after IS NULL OR confirmed_after >= 0),
    unknown_after        INTEGER
                         CHECK (unknown_after IS NULL OR unknown_after >= 0),
    request_fingerprint  TEXT NOT NULL
                         CHECK (length(request_fingerprint) = 64
                                AND request_fingerprint NOT GLOB '*[^0-9a-f]*'),
    PRIMARY KEY (plan_id, status, step_index),
    -- 执行/停滞行必须成对携带步骤渠道与行数量快照；中性行三者全空。
    CHECK ((channel_account_key IS NULL) = (confirmed_after IS NULL)),
    CHECK ((confirmed_after IS NULL) = (unknown_after IS NULL))
) STRICT
"""

# append-only：计划推进历史一经写入不可改写、不可移除。
_REALLOCATION_PLAN_HISTORY_NO_UPDATE_DDL = """
CREATE TRIGGER reallocation_plan_history_no_update
BEFORE UPDATE ON reallocation_plan_history
BEGIN
    SELECT RAISE(ABORT, 'reallocation plan history is append-only');
END
"""

_REALLOCATION_PLAN_HISTORY_NO_DELETE_DDL = """
CREATE TRIGGER reallocation_plan_history_no_delete
BEFORE DELETE ON reallocation_plan_history
BEGIN
    SELECT RAISE(ABORT, 'reallocation plan history is append-only');
END
"""

# ---------------------------------------------------------------- 版本 15 受控删除守卫

# migration 15 用下列 guarded delete trigger 替换上面三个无条件 no-delete
# trigger（修复迁移 12 无条件 append-only 与 ReallocationStore.discard_plan 冻结
# 语义的冲突）。删除只允许一种受控形状：计划缓存行仍为 DRAFT/APPROVED（未启动）
# 且从未入队任何 occupancy change —— 命令历史以 operation_id 关联计划（入队时命令
# 的 operation_id 必须等于所属计划 operation_id），故 occupancy_change_history
# 残留该 operation 的行即「曾入队」的数据库层判据；执行态/终态/任何已留命令历史
# 的计划（含状态被篡改回 draft/approved 的形态）仍由数据库 fail-closed 拒绝。
# 子行守卫反查父计划当前状态，受控删除因此必须是「单事务内按子表到父表顺序」
# （steps → history → plans），history 行只允许随未启动父计划一起移除。

_REALLOCATION_PLANS_GUARDED_DELETE_DDL = """
CREATE TRIGGER reallocation_plans_guarded_delete
BEFORE DELETE ON reallocation_plans
FOR EACH ROW
WHEN OLD.status NOT IN ('draft', 'approved')
  OR EXISTS (
      SELECT 1 FROM occupancy_change_history AS c
      WHERE c.operation_id = OLD.operation_id)
BEGIN
    SELECT RAISE(ABORT, 'reallocation plans are removable only while unstarted');
END
"""

_REALLOCATION_PLAN_STEPS_GUARDED_DELETE_DDL = """
CREATE TRIGGER reallocation_plan_steps_guarded_delete
BEFORE DELETE ON reallocation_plan_steps
FOR EACH ROW
WHEN NOT EXISTS (
    SELECT 1 FROM reallocation_plans AS p
    WHERE p.plan_id = OLD.plan_id
      AND p.status IN ('draft', 'approved')
      AND NOT EXISTS (
          SELECT 1 FROM occupancy_change_history AS c
          WHERE c.operation_id = p.operation_id))
BEGIN
    SELECT RAISE(ABORT, 'reallocation plan steps are removable only with their unstarted plan');
END
"""

_REALLOCATION_PLAN_HISTORY_GUARDED_DELETE_DDL = """
CREATE TRIGGER reallocation_plan_history_guarded_delete
BEFORE DELETE ON reallocation_plan_history
FOR EACH ROW
WHEN NOT EXISTS (
    SELECT 1 FROM reallocation_plans AS p
    WHERE p.plan_id = OLD.plan_id
      AND p.status IN ('draft', 'approved')
      AND NOT EXISTS (
          SELECT 1 FROM occupancy_change_history AS c
          WHERE c.operation_id = p.operation_id))
BEGIN
    SELECT RAISE(ABORT, 'reallocation plan history is removable only with its unstarted plan');
END
"""

# 追加式对账证据：reconcile_id 主键；outcome 精确三 token；参考来源二元组成对出现；
# occurred_at 定宽 UTC（时间由证据 DTO 携带，Repository 不读时钟）。
_RECONCILE_EVIDENCE_DDL = """
CREATE TABLE reconcile_evidence (
    reconcile_id        TEXT PRIMARY KEY NOT NULL
                        CHECK (reconcile_id <> ''
                               AND reconcile_id NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    internal_sku        TEXT NOT NULL
                        REFERENCES sku_assignments (internal_sku)
                        CHECK (internal_sku <> ''
                               AND internal_sku NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    channel_account_key TEXT NOT NULL
                        CHECK (channel_account_key <> ''
                               AND channel_account_key NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    outcome             TEXT NOT NULL
                        CHECK (outcome IN ('confirmed', 'unknown', 'failed')),
    reason              TEXT NOT NULL
                        CHECK (reason <> ''),
    actor_id            TEXT NOT NULL
                        CHECK (actor_id <> ''
                               AND actor_id NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    occurred_at         TEXT NOT NULL
                        CHECK (occurred_at GLOB
                               ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                || '+00:00')),
    reference_type      TEXT
                        CHECK (reference_type IS NULL
                               OR (reference_type <> ''
                                   AND reference_type NOT GLOB
                                       '*[' || char(1) || '-' || char(32)
                                       || char(127) || ']*')),
    reference_id        TEXT
                        CHECK (reference_id IS NULL
                               OR (reference_id <> ''
                                   AND reference_id NOT GLOB
                                       '*[' || char(1) || '-' || char(32)
                                       || char(127) || ']*')),
    request_fingerprint TEXT NOT NULL
                        CHECK (length(request_fingerprint) = 64
                               AND request_fingerprint NOT GLOB '*[^0-9a-f]*'),
    CHECK ((reference_type IS NULL) = (reference_id IS NULL))
) STRICT
"""

# append-only：对账证据一经写入不可改写、不可移除。
_RECONCILE_EVIDENCE_NO_UPDATE_DDL = """
CREATE TRIGGER reconcile_evidence_no_update
BEFORE UPDATE ON reconcile_evidence
BEGIN
    SELECT RAISE(ABORT, 'reconcile evidence is append-only');
END
"""

_RECONCILE_EVIDENCE_NO_DELETE_DDL = """
CREATE TRIGGER reconcile_evidence_no_delete
BEFORE DELETE ON reconcile_evidence
BEGIN
    SELECT RAISE(ABORT, 'reconcile evidence is append-only');
END
"""


# ---------------------------------------------------------------- 版本 13 DDL（S6-04A）

# S6 渠道运营：Channel Account / 售价历史 / Listing Plan / Listing / Submission /
# Attempt / Job / Observed Snapshot（全部 STRICT）。约定：
#  - 无 tenant_id：多 Channel Account 同属单一内部经营主体（V2 12.1）。
#  - internal_sku 一律外键引用不可变 sku_assignments；product_key 外键引用
#    sku_product_allocations；(product_key, source_revision_id) 复合外键引用
#    product_revisions（Product→Revision→Plan/Listing 追溯）。
#  - channel_account_key 为不透明账号键（只做 token 形状约束，**不存任何凭据**）；
#    credential_ref 只是不透明引用 token；config_profile/values 等 JSON 列不承载
#    secret（敏感命名键由合同层结构拒绝，DB 只保证 canonical JSON 形状）。
#  - 追加式历史/快照/Attempt 行一律 trigger 拒绝 UPDATE/DELETE；身份列不可改写。

# 账号静态快照（行缓存；身份列不可改写、行不可删除）。credential_ref 是**不透明
# 引用** token（真实 secret 在仓库/DB 之外）；display_name 为界面自由文本。
_CHANNEL_ACCOUNTS_DDL = """
CREATE TABLE channel_accounts (
    channel_account_key TEXT PRIMARY KEY NOT NULL
                        CHECK (channel_account_key <> ''
                               AND channel_account_key NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    channel              TEXT NOT NULL
                        CHECK (channel IN ('mercado_libre', 'paris')),
    display_name         TEXT NOT NULL
                        CHECK (display_name <> ''
                               AND display_name NOT GLOB
                                   '*[' || char(1) || '-' || char(8)
                                   || char(11) || char(12)
                                   || char(14) || '-' || char(31)
                                   || char(127) || ']*'),
    status               TEXT NOT NULL
                        CHECK (status IN ('enabled', 'disabled')),
    credential_ref       TEXT NOT NULL
                        CHECK (credential_ref <> ''
                               AND credential_ref NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    config_profile       TEXT NOT NULL
                        CHECK (config_profile <> '')
                        CHECK (CASE WHEN json_valid(config_profile)
                                    THEN json_type(config_profile) = 'object'
                                    ELSE 0 END),
    created_at           TEXT NOT NULL
                        CHECK (created_at GLOB
                               ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                || '+00:00'))
) STRICT
"""

# 账号身份/创建审计不可改写（display_name/status/credential_ref/config_profile 的
# 受控更新由 Repository CAS 执行）。
_CHANNEL_ACCOUNTS_NO_REWRITE_DDL = """
CREATE TRIGGER channel_accounts_no_rewrite
BEFORE UPDATE ON channel_accounts
FOR EACH ROW
WHEN NEW.channel_account_key <> OLD.channel_account_key
  OR NEW.channel <> OLD.channel
  OR NEW.created_at <> OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'channel account identity is immutable');
END
"""

_CHANNEL_ACCOUNTS_NO_DELETE_DDL = """
CREATE TRIGGER channel_accounts_no_delete
BEFORE DELETE ON channel_accounts
BEGIN
    SELECT RAISE(ABORT, 'channel accounts are not removable');
END
"""

# 追加式 CLP 售价历史：每 (account, sku) 的 price_record_seq 单调递增（append 序），
# amount 严格 CLP 正整数（缺失 = 无行/None，0 在 DB 层被拒）；行不可改写。
_CHANNEL_PRICE_RECORDS_DDL = """
CREATE TABLE channel_price_records (
    channel_account_key TEXT NOT NULL
                        REFERENCES channel_accounts (channel_account_key)
                        CHECK (channel_account_key <> ''
                               AND channel_account_key NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    -- 去正规化的渠道 token（append 时由 Repository 与账号行复核一致；行不可改写）。
    channel              TEXT NOT NULL
                        CHECK (channel IN ('mercado_libre', 'paris')),
    internal_sku         TEXT NOT NULL
                        REFERENCES sku_assignments (internal_sku)
                        CHECK (internal_sku <> ''
                               AND internal_sku NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    price_record_seq     INTEGER NOT NULL
                        CHECK (typeof(price_record_seq) = 'integer')
                        CHECK (price_record_seq >= 1),
    amount               INTEGER NOT NULL
                        CHECK (amount >= 1),
    currency             TEXT NOT NULL
                        CHECK (currency = 'CLP'),
    -- set_by 允许空串（None 默认归一）；非空时必须为身份 token。
    set_by               TEXT NOT NULL
                        CHECK (set_by = '' OR (set_by <> ''
                              AND set_by NOT GLOB
                                  '*[' || char(1) || '-' || char(32)
                                  || char(127) || ']*')),
    occurred_at          TEXT NOT NULL
                        CHECK (occurred_at GLOB
                               ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                || '+00:00')),
    note                 TEXT
                        CHECK (note IS NULL OR note <> ''),
    PRIMARY KEY (channel_account_key, internal_sku, price_record_seq)
) STRICT
"""

_CHANNEL_PRICE_RECORDS_NO_UPDATE_DDL = """
CREATE TRIGGER channel_price_records_no_update
BEFORE UPDATE ON channel_price_records
BEGIN
    SELECT RAISE(ABORT, 'channel price records are append-only');
END
"""

_CHANNEL_PRICE_RECORDS_NO_DELETE_DDL = """
CREATE TRIGGER channel_price_records_no_delete
BEFORE DELETE ON channel_price_records
BEGIN
    SELECT RAISE(ABORT, 'channel price records are append-only');
END
"""

# Listing Plan 身份行（不可改写；FK 追溯 Product→Revision→Plan）。
# product_key 引用商品分配、(product_key, source_revision_id) 复合引用修订。
_LISTING_PLANS_DDL = """
CREATE TABLE listing_plans (
    plan_id              TEXT PRIMARY KEY NOT NULL
                         CHECK (plan_id <> ''
                                AND plan_id NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    channel              TEXT NOT NULL
                         CHECK (channel IN ('mercado_libre', 'paris')),
    channel_account_key  TEXT NOT NULL
                         REFERENCES channel_accounts (channel_account_key)
                         CHECK (channel_account_key <> ''
                                AND channel_account_key NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    product_key          TEXT NOT NULL
                         REFERENCES sku_product_allocations (product_key)
                         CHECK (product_key <> ''
                                AND product_key NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    source_revision_id   TEXT NOT NULL
                         CHECK (source_revision_id <> ''
                                AND source_revision_id NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    listing_mode         TEXT NOT NULL
                         CHECK (listing_mode IN ('one_listing_with_variations',
                                                 'one_listing_per_sku')),
    adapter_version      TEXT NOT NULL
                         CHECK (adapter_version <> ''
                                AND adapter_version NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    rules_version        TEXT NOT NULL
                         CHECK (rules_version <> ''
                                AND rules_version NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    schema_version       TEXT NOT NULL
                         CHECK (schema_version <> ''
                                AND schema_version NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    created_by           TEXT NOT NULL
                         CHECK (created_by <> ''
                                AND created_by NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    created_at           TEXT NOT NULL
                         CHECK (created_at GLOB
                                ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                 || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                 || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                 || '+00:00')),
    FOREIGN KEY (product_key, source_revision_id)
        REFERENCES product_revisions (product_key, revision_id)
) STRICT
"""

# Plan 身份不可改写；只允许 Repository 显式删除**全部快照仍为 DRAFT** 的草稿计划
# （存在任何非 draft 快照/被引用即拒绝）。
_LISTING_PLANS_NO_REWRITE_DDL = """
CREATE TRIGGER listing_plans_no_rewrite
BEFORE UPDATE ON listing_plans
BEGIN
    SELECT RAISE(ABORT, 'listing plan identity is immutable');
END
"""

_LISTING_PLANS_GUARDED_DELETE_DDL = """
CREATE TRIGGER listing_plans_guarded_delete
BEFORE DELETE ON listing_plans
FOR EACH ROW
WHEN EXISTS (
    SELECT 1 FROM listing_plan_snapshots AS s
    WHERE s.plan_id = OLD.plan_id AND s.status <> 'draft')
BEGIN
    SELECT RAISE(ABORT, 'non-draft listing plans are not removable');
END
"""

# Plan 追加式不可变快照：每 (plan_id, snapshot_seq) 一行完整计划状态。类目/内容/
# 校验/账号配置/hero 引用以 canonical JSON 保存；确认后冻结 payload bytes + sha256 +
# schema + frozen_at（含后续 blocked/canceled 状态行，payload 逐字段保持）。
# 状态/字段形状 CHECK 与 ListingPlan DTO 的跨字段校验一致（draft 无 payload；非
# draft 必须有；confirmed 必须有 confirmed_at/by；canceled 必须有取消元数据）。
_LISTING_PLAN_SNAPSHOTS_DDL = """
CREATE TABLE listing_plan_snapshots (
    plan_id                  TEXT NOT NULL
                             REFERENCES listing_plans (plan_id)
                             CHECK (plan_id <> ''
                                    AND plan_id NOT GLOB
                                        '*[' || char(1) || '-' || char(32)
                                        || char(127) || ']*'),
    snapshot_seq             INTEGER NOT NULL
                             CHECK (typeof(snapshot_seq) = 'integer')
                             CHECK (snapshot_seq >= 1),
    status                   TEXT NOT NULL
                             CHECK (status IN ('draft', 'confirmed',
                                               'blocked_price_changed',
                                               'partially_canceled',
                                               'canceled')),
    stale                    INTEGER NOT NULL
                             CHECK (stale IN (0, 1)),
    stale_reasons_json       TEXT NOT NULL
                             CHECK (CASE WHEN json_valid(stale_reasons_json)
                                         THEN json_type(stale_reasons_json) = 'array'
                                         ELSE 0 END),
    content_json             TEXT NOT NULL
                             CHECK (CASE WHEN json_valid(content_json)
                                         THEN json_type(content_json) = 'object'
                                         ELSE 0 END),
    account_config_json      TEXT NOT NULL
                             CHECK (CASE WHEN json_valid(account_config_json)
                                         THEN json_type(account_config_json) = 'object'
                                         ELSE 0 END),
    hero_version_refs_json   TEXT NOT NULL
                             CHECK (CASE WHEN json_valid(hero_version_refs_json)
                                         THEN json_type(hero_version_refs_json) = 'array'
                                         ELSE 0 END),
    validation_json          TEXT NOT NULL
                             CHECK (CASE WHEN json_valid(validation_json)
                                         THEN json_type(validation_json) = 'array'
                                         ELSE 0 END),
    updated_at               TEXT NOT NULL
                             CHECK (updated_at GLOB
                                    ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                     || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                     || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                     || '+00:00')),
    frozen_payload_bytes     BLOB
                             CHECK (frozen_payload_bytes IS NULL
                                    OR length(frozen_payload_bytes) > 0),
    frozen_payload_sha256     TEXT
                             CHECK (frozen_payload_sha256 IS NULL
                                    OR (length(frozen_payload_sha256) = 64
                                        AND frozen_payload_sha256
                                            NOT GLOB '*[^0-9a-f]*')),
    payload_schema_version   TEXT
                             CHECK (payload_schema_version IS NULL
                                    OR (payload_schema_version <> ''
                                        AND payload_schema_version NOT GLOB
                                            '*[' || char(1) || '-' || char(32)
                                            || char(127) || ']*')),
    payload_frozen_at        TEXT
                             CHECK (payload_frozen_at IS NULL
                                    OR payload_frozen_at GLOB
                                       ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                        || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                        || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                        || '+00:00')),
    confirmed_by             TEXT
                             CHECK (confirmed_by IS NULL
                                    OR (confirmed_by <> ''
                                        AND confirmed_by NOT GLOB
                                            '*[' || char(1) || '-' || char(32)
                                            || char(127) || ']*')),
    confirmed_at             TEXT
                             CHECK (confirmed_at IS NULL
                                    OR confirmed_at GLOB
                                       ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                        || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                        || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                        || '+00:00')),
    canceled_reason          TEXT
                             CHECK (canceled_reason IS NULL
                                    OR canceled_reason <> ''),
    canceled_by              TEXT
                             CHECK (canceled_by IS NULL
                                    OR (canceled_by <> ''
                                        AND canceled_by NOT GLOB
                                            '*[' || char(1) || '-' || char(32)
                                            || char(127) || ']*')),
    canceled_at              TEXT
                             CHECK (canceled_at IS NULL
                                    OR canceled_at GLOB
                                       ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                        || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                        || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                        || '+00:00')),
    PRIMARY KEY (plan_id, snapshot_seq),
    -- 冻结 payload 四列全有或全无（与确认语义一致）。
    CHECK (((frozen_payload_bytes IS NULL)
            AND (frozen_payload_sha256 IS NULL)
            AND (payload_schema_version IS NULL)
            AND (payload_frozen_at IS NULL))
           OR ((frozen_payload_bytes IS NOT NULL)
               AND (frozen_payload_sha256 IS NOT NULL)
               AND (payload_schema_version IS NOT NULL)
               AND (payload_frozen_at IS NOT NULL))),
    -- draft 不允许 payload/确认元数据；非 draft 必须有冻结 payload。
    CHECK (status <> 'draft'
           OR (frozen_payload_bytes IS NULL
               AND confirmed_by IS NULL AND confirmed_at IS NULL)),
    CHECK (status = 'draft'
           OR (frozen_payload_bytes IS NOT NULL
               AND frozen_payload_sha256 IS NOT NULL)),
    -- stale 只允许出现在 draft 且必须携带原因（两向：非 draft 恒空原因、stale 恒非空）。
    CHECK (stale = 0 OR status = 'draft'),
    CHECK (stale = 1 OR stale_reasons_json = '[]'),
    CHECK (stale = 0 OR stale_reasons_json <> '[]'),
    CHECK (status <> 'confirmed'
           OR (confirmed_by IS NOT NULL AND confirmed_at IS NOT NULL)),
    CHECK (status NOT IN ('canceled', 'partially_canceled')
           OR (canceled_reason IS NOT NULL
               AND canceled_by IS NOT NULL AND canceled_at IS NOT NULL))
) STRICT
"""

# Plan 快照追加式不可改写：UPDATE 一律拒绝；DELETE 只允许在**该计划全部快照仍为
# DRAFT** 时进行（Repository 物理删除纯草稿计划用；任何非 draft 快照存在即终态
# 保留——确认后 payload/hash 没有删除/覆盖入口）。
_LISTING_PLAN_SNAPSHOTS_NO_UPDATE_DDL = """
CREATE TRIGGER listing_plan_snapshots_no_update
BEFORE UPDATE ON listing_plan_snapshots
BEGIN
    SELECT RAISE(ABORT, 'listing plan snapshots are append-only');
END
"""

_LISTING_PLAN_SNAPSHOTS_NO_DELETE_DDL = """
CREATE TRIGGER listing_plan_snapshots_no_delete
BEFORE DELETE ON listing_plan_snapshots
FOR EACH ROW
WHEN EXISTS (
    SELECT 1 FROM listing_plan_snapshots AS s
    WHERE s.plan_id = OLD.plan_id AND s.status <> 'draft')
BEGIN
    SELECT RAISE(ABORT, 'non-draft listing plan snapshots are immutable');
END
"""

# 每快照的 member 行：internal_sku 外键不可变 sku_assignments；售价/数量均为严格
# 正整数；member 行不可改写（计划确认后价格变化不会改写本行，只会使计划 BLOCKED）。
_LISTING_PLAN_MEMBERS_DDL = """
CREATE TABLE listing_plan_members (
    plan_id           TEXT NOT NULL
                      CHECK (plan_id <> ''
                             AND plan_id NOT GLOB
                                 '*[' || char(1) || '-' || char(32)
                                 || char(127) || ']*'),
    snapshot_seq      INTEGER NOT NULL
                      CHECK (typeof(snapshot_seq) = 'integer')
                      CHECK (snapshot_seq >= 1),
    member_ordinal    INTEGER NOT NULL
                      CHECK (typeof(member_ordinal) = 'integer')
                      CHECK (member_ordinal >= 1),
    internal_sku      TEXT NOT NULL
                      REFERENCES sku_assignments (internal_sku)
                      CHECK (internal_sku <> ''
                             AND internal_sku NOT GLOB
                                 '*[' || char(1) || '-' || char(32)
                                 || char(127) || ']*'),
    variant_key       TEXT NOT NULL
                      CHECK (variant_key <> ''
                             AND variant_key NOT GLOB
                                 '*[' || char(1) || '-' || char(32)
                                 || char(127) || ']*'),
    price_clp         INTEGER NOT NULL
                      CHECK (price_clp >= 1),
    publish_quantity  INTEGER NOT NULL
                      CHECK (publish_quantity >= 1),
    units_per_sale    INTEGER NOT NULL
                      CHECK (units_per_sale >= 1),
    seller_sku        TEXT
                      CHECK (seller_sku IS NULL
                             OR (seller_sku <> ''
                                 AND seller_sku NOT GLOB
                                     '*[' || char(1) || '-' || char(32)
                                     || char(127) || ']*')),
    PRIMARY KEY (plan_id, snapshot_seq, member_ordinal),
    UNIQUE (plan_id, snapshot_seq, internal_sku),
    FOREIGN KEY (plan_id, snapshot_seq)
        REFERENCES listing_plan_snapshots (plan_id, snapshot_seq)
) STRICT
"""

# 每快照成员不可改写；DELETE 只允许在**该计划全部快照仍为 DRAFT** 时进行（与
# 快照删除同一守卫；Repository 物理删除纯草稿计划时先删成员再删快照）。
_LISTING_PLAN_MEMBERS_NO_UPDATE_DDL = """
CREATE TRIGGER listing_plan_members_no_update
BEFORE UPDATE ON listing_plan_members
BEGIN
    SELECT RAISE(ABORT, 'listing plan members are immutable');
END
"""

_LISTING_PLAN_MEMBERS_NO_DELETE_DDL = """
CREATE TRIGGER listing_plan_members_no_delete
BEFORE DELETE ON listing_plan_members
FOR EACH ROW
WHEN EXISTS (
    SELECT 1 FROM listing_plan_snapshots AS s
    WHERE s.plan_id = OLD.plan_id AND s.status <> 'draft')
BEGIN
    SELECT RAISE(ABORT, 'non-draft listing plan members are immutable');
END
"""

# Listing 身份行：唯一范围 = channel_account_key + listing_key（账号键全局唯一）。
# 外部删除后的重新发布必须新 listing_key 并以 supersedes_listing_key 复合自外键
# 引用旧行；旧记录保持终态、外部 ID 不回填到新记录。
_CHANNEL_LISTINGS_DDL = """
CREATE TABLE channel_listings (
    channel_account_key    TEXT NOT NULL
                           REFERENCES channel_accounts (channel_account_key)
                           CHECK (channel_account_key <> ''
                                  AND channel_account_key NOT GLOB
                                      '*[' || char(1) || '-' || char(32)
                                      || char(127) || ']*'),
    listing_key            TEXT NOT NULL
                           CHECK (listing_key <> ''
                                  AND listing_key NOT GLOB
                                      '*[' || char(1) || '-' || char(32)
                                      || char(127) || ']*'),
    channel                TEXT NOT NULL
                           CHECK (channel IN ('mercado_libre', 'paris')),
    listing_mode           TEXT NOT NULL
                           CHECK (listing_mode IN ('one_listing_with_variations',
                                                   'one_listing_per_sku')),
    product_key            TEXT NOT NULL
                           REFERENCES sku_product_allocations (product_key)
                           CHECK (product_key <> ''
                                  AND product_key NOT GLOB
                                      '*[' || char(1) || '-' || char(32)
                                      || char(127) || ']*'),
    source_revision_id     TEXT NOT NULL
                           CHECK (source_revision_id <> ''
                                  AND source_revision_id NOT GLOB
                                      '*[' || char(1) || '-' || char(32)
                                      || char(127) || ']*'),
    created_from_plan_id   TEXT NOT NULL
                           REFERENCES listing_plans (plan_id)
                           CHECK (created_from_plan_id <> ''
                                  AND created_from_plan_id NOT GLOB
                                      '*[' || char(1) || '-' || char(32)
                                      || char(127) || ']*'),
    created_by             TEXT NOT NULL
                           CHECK (created_by <> ''
                                  AND created_by NOT GLOB
                                      '*[' || char(1) || '-' || char(32)
                                      || char(127) || ']*'),
    created_at             TEXT NOT NULL
                           CHECK (created_at GLOB
                                  ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                   || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                   || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                   || '+00:00')),
    lifecycle_status       TEXT NOT NULL
                           CHECK (lifecycle_status IN ('active', 'stopping',
                                                       'stopped', 'archived',
                                                       'external_deleted')),
    external_listing_id    TEXT
                           CHECK (external_listing_id IS NULL
                                  OR (external_listing_id <> ''
                                      AND external_listing_id NOT GLOB
                                          '*[' || char(1) || '-' || char(32)
                                          || char(127) || ']*')),
    supersedes_listing_key TEXT
                           CHECK (supersedes_listing_key IS NULL
                                  OR (supersedes_listing_key <> ''
                                      AND supersedes_listing_key NOT GLOB
                                          '*[' || char(1) || '-' || char(32)
                                          || char(127) || ']*')),
    PRIMARY KEY (channel_account_key, listing_key),
    FOREIGN KEY (channel_account_key, supersedes_listing_key)
        REFERENCES channel_listings (channel_account_key, listing_key),
    FOREIGN KEY (product_key, source_revision_id)
        REFERENCES product_revisions (product_key, revision_id),
    CHECK (supersedes_listing_key IS NULL
           OR supersedes_listing_key <> listing_key)
) STRICT
"""

# Listing 身份/来源/supersedes 列不可改写（旧记录外部 ID 保留在旧行上）。
_CHANNEL_LISTINGS_NO_REWRITE_DDL = """
CREATE TRIGGER channel_listings_no_rewrite
BEFORE UPDATE ON channel_listings
FOR EACH ROW
WHEN NEW.channel_account_key <> OLD.channel_account_key
  OR NEW.listing_key <> OLD.listing_key
  OR NEW.channel <> OLD.channel
  OR NEW.listing_mode <> OLD.listing_mode
  OR NEW.product_key <> OLD.product_key
  OR NEW.source_revision_id <> OLD.source_revision_id
  OR NEW.created_from_plan_id <> OLD.created_from_plan_id
  OR NEW.created_by <> OLD.created_by
  OR NEW.created_at <> OLD.created_at
  OR NEW.supersedes_listing_key <> OLD.supersedes_listing_key
BEGIN
    SELECT RAISE(ABORT, 'channel listing identity is immutable');
END
"""

# 外部 ID 只允许 NULL → 值一次（发布成功回填后不可覆盖）。
_CHANNEL_LISTINGS_EXTERNAL_ID_ONCE_DDL = """
CREATE TRIGGER channel_listings_external_id_once
BEFORE UPDATE OF external_listing_id ON channel_listings
FOR EACH ROW
WHEN OLD.external_listing_id IS NOT NULL
 AND NEW.external_listing_id <> OLD.external_listing_id
BEGIN
    SELECT RAISE(ABORT, 'channel listing external id is not rewritable');
END
"""

# 终态保留：Listing 行不可删除（旧记录用于审计与替代链）。
_CHANNEL_LISTINGS_NO_DELETE_DDL = """
CREATE TRIGGER channel_listings_no_delete
BEFORE DELETE ON channel_listings
BEGIN
    SELECT RAISE(ABORT, 'channel listings are not removable');
END
"""

# Listing member 行（member_key 本 Listing 内唯一、internal_sku 不重复）。
_CHANNEL_LISTING_MEMBERS_DDL = """
CREATE TABLE channel_listing_members (
    channel_account_key  TEXT NOT NULL
                         CHECK (channel_account_key <> ''
                                AND channel_account_key NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    listing_key          TEXT NOT NULL
                         CHECK (listing_key <> ''
                                AND listing_key NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    member_key           TEXT NOT NULL
                         CHECK (member_key <> ''
                                AND member_key NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    product_key          TEXT NOT NULL
                         CHECK (product_key <> ''
                                AND product_key NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    variant_key          TEXT NOT NULL
                         CHECK (variant_key <> ''
                                AND variant_key NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    internal_sku         TEXT NOT NULL
                         REFERENCES sku_assignments (internal_sku)
                         CHECK (internal_sku <> ''
                                AND internal_sku NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    seller_sku           TEXT
                         CHECK (seller_sku IS NULL
                                OR (seller_sku <> ''
                                    AND seller_sku NOT GLOB
                                        '*[' || char(1) || '-' || char(32)
                                        || char(127) || ']*')),
    external_variant_id  TEXT
                         CHECK (external_variant_id IS NULL
                                OR (external_variant_id <> ''
                                    AND external_variant_id NOT GLOB
                                        '*[' || char(1) || '-' || char(32)
                                        || char(127) || ']*')),
    PRIMARY KEY (channel_account_key, listing_key, member_key),
    UNIQUE (channel_account_key, listing_key, internal_sku),
    FOREIGN KEY (channel_account_key, listing_key)
        REFERENCES channel_listings (channel_account_key, listing_key)
) STRICT
"""

# member 身份/来源/SKU/seller_sku 列不可改写（seller_sku 发布后锁定语义的 DB 侧
# 硬约束：任何改写都拒绝）；external_variant_id 只允许 NULL → 值一次。
_CHANNEL_LISTING_MEMBERS_NO_REWRITE_DDL = """
CREATE TRIGGER channel_listing_members_no_rewrite
BEFORE UPDATE ON channel_listing_members
FOR EACH ROW
WHEN NEW.channel_account_key <> OLD.channel_account_key
  OR NEW.listing_key <> OLD.listing_key
  OR NEW.member_key <> OLD.member_key
  OR NEW.product_key <> OLD.product_key
  OR NEW.variant_key <> OLD.variant_key
  OR NEW.internal_sku <> OLD.internal_sku
  OR NEW.seller_sku <> OLD.seller_sku
BEGIN
    SELECT RAISE(ABORT, 'channel listing member identity is immutable');
END
"""

_CHANNEL_LISTING_MEMBERS_EXTERNAL_ID_ONCE_DDL = """
CREATE TRIGGER channel_listing_members_external_id_once
BEFORE UPDATE OF external_variant_id ON channel_listing_members
FOR EACH ROW
WHEN OLD.external_variant_id IS NOT NULL
 AND NEW.external_variant_id <> OLD.external_variant_id
BEGIN
    SELECT RAISE(ABORT, 'channel listing member external id is not rewritable');
END
"""

_CHANNEL_LISTING_MEMBERS_NO_DELETE_DDL = """
CREATE TRIGGER channel_listing_members_no_delete
BEFORE DELETE ON channel_listing_members
BEGIN
    SELECT RAISE(ABORT, 'channel listing members are not removable');
END
"""

# Submission 当前状态行：payload bytes + sha256 + schema + frozen_at 冻结；身份/
# 来源/幂等列由 trigger 锁定。状态只允许冻结 11 值；DELETE 只允许 draft。
_SUBMISSIONS_DDL = """
CREATE TABLE submissions (
    submission_id        TEXT PRIMARY KEY NOT NULL
                         CHECK (submission_id <> ''
                                AND submission_id NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    channel              TEXT NOT NULL
                         CHECK (channel IN ('mercado_libre', 'paris')),
    channel_account_key  TEXT NOT NULL
                         CHECK (channel_account_key <> ''
                                AND channel_account_key NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    operation            TEXT NOT NULL
                         CHECK (operation IN ('publish', 'update', 'stop')),
    listing_key          TEXT NOT NULL
                         CHECK (listing_key <> ''
                                AND listing_key NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    plan_id              TEXT
                         REFERENCES listing_plans (plan_id)
                         CHECK (plan_id IS NULL
                                OR (plan_id <> ''
                                    AND plan_id NOT GLOB
                                        '*[' || char(1) || '-' || char(32)
                                        || char(127) || ']*')),
    source_revision_id   TEXT
                         REFERENCES product_revisions (revision_id)
                         CHECK (source_revision_id IS NULL
                                OR (source_revision_id <> ''
                                    AND source_revision_id NOT GLOB
                                        '*[' || char(1) || '-' || char(32)
                                        || char(127) || ']*')),
    payload_bytes        BLOB NOT NULL
                         CHECK (length(payload_bytes) > 0),
    payload_sha256       TEXT NOT NULL
                         CHECK (length(payload_sha256) = 64
                                AND payload_sha256 NOT GLOB '*[^0-9a-f]*'),
    payload_schema       TEXT NOT NULL
                         CHECK (payload_schema <> ''
                                AND payload_schema NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    payload_frozen_at    TEXT NOT NULL
                         CHECK (payload_frozen_at GLOB
                                ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                 || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                 || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                 || '+00:00')),
    idempotency_key      TEXT
                         CHECK (idempotency_key IS NULL
                                OR (idempotency_key <> ''
                                    AND idempotency_key NOT GLOB
                                        '*[' || char(1) || '-' || char(32)
                                        || char(127) || ']*')),
    resubmits_submission_id TEXT
                         REFERENCES submissions (submission_id)
                         CHECK (resubmits_submission_id IS NULL
                                OR (resubmits_submission_id <> ''
                                    AND resubmits_submission_id NOT GLOB
                                        '*[' || char(1) || '-' || char(32)
                                        || char(127) || ']*')),
    created_by           TEXT NOT NULL
                         CHECK (created_by <> ''
                                AND created_by NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*'),
    created_at           TEXT NOT NULL
                         CHECK (created_at GLOB
                                ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                 || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                 || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                 || '+00:00')),
    status               TEXT NOT NULL
                         CHECK (status IN ('draft', 'confirmed', 'queued',
                                           'blocked', 'sending', 'succeeded',
                                           'failed', 'unknown', 'reconciling',
                                           'needs_review', 'canceled')),
    updated_at           TEXT NOT NULL
                         CHECK (updated_at GLOB
                                ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                 || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                 || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                 || '+00:00')),
    confirmed_at         TEXT
                         CHECK (confirmed_at IS NULL
                                OR confirmed_at GLOB
                                   ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                    || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                    || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                    || '+00:00')),
    queued_at            TEXT
                         CHECK (queued_at IS NULL
                                OR queued_at GLOB
                                   ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                    || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                    || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                    || '+00:00')),
    sending_started_at   TEXT
                         CHECK (sending_started_at IS NULL
                                OR sending_started_at GLOB
                                   ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                    || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                    || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                    || '+00:00')),
    blocked_reason       TEXT
                         CHECK (blocked_reason IS NULL OR blocked_reason <> ''),
    blocked_at           TEXT
                         CHECK (blocked_at IS NULL
                                OR blocked_at GLOB
                                   ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                    || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                    || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                    || '+00:00')),
    needs_review_reason  TEXT
                         CHECK (needs_review_reason IS NULL
                                OR needs_review_reason <> ''),
    canceled_reason      TEXT
                         CHECK (canceled_reason IS NULL OR canceled_reason <> ''),
    canceled_by          TEXT
                         CHECK (canceled_by IS NULL
                                OR (canceled_by <> ''
                                    AND canceled_by NOT GLOB
                                        '*[' || char(1) || '-' || char(32)
                                        || char(127) || ']*')),
    canceled_at          TEXT
                         CHECK (canceled_at IS NULL
                                OR canceled_at GLOB
                                   ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                    || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                    || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                    || '+00:00')),
    FOREIGN KEY (channel_account_key, listing_key)
        REFERENCES channel_listings (channel_account_key, listing_key),
    CHECK (resubmits_submission_id IS NULL
           OR resubmits_submission_id <> submission_id)
) STRICT
"""

# Submission 身份/来源/冻结 payload 列不可改写（payload 与哈希不可覆盖）；状态与
# 状态相关元数据列由 Repository 以冻结状态机 CAS 更新。
_SUBMISSIONS_NO_REWRITE_DDL = """
CREATE TRIGGER submissions_no_rewrite
BEFORE UPDATE ON submissions
FOR EACH ROW
WHEN NEW.submission_id <> OLD.submission_id
  OR NEW.channel <> OLD.channel
  OR NEW.channel_account_key <> OLD.channel_account_key
  OR NEW.operation <> OLD.operation
  OR NEW.listing_key <> OLD.listing_key
  OR NEW.plan_id <> OLD.plan_id
  OR NEW.source_revision_id <> OLD.source_revision_id
  OR NEW.payload_bytes IS NOT OLD.payload_bytes
  OR NEW.payload_sha256 <> OLD.payload_sha256
  OR NEW.payload_schema <> OLD.payload_schema
  OR NEW.payload_frozen_at <> OLD.payload_frozen_at
  OR NEW.idempotency_key <> OLD.idempotency_key
  OR NEW.resubmits_submission_id <> OLD.resubmits_submission_id
  OR NEW.created_by <> OLD.created_by
  OR NEW.created_at <> OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'submission identity and frozen payload are immutable');
END
"""

# 只允许物理删除 DRAFT Submission（V2 13.4：draft 可删除，其余状态保留审计）。
_SUBMISSIONS_DRAFT_ONLY_DELETE_DDL = """
CREATE TRIGGER submissions_draft_only_delete
BEFORE DELETE ON submissions
FOR EACH ROW
WHEN OLD.status <> 'draft'
BEGIN
    SELECT RAISE(ABORT, 'only draft submissions are removable');
END
"""

# 追加式 Attempt（一次已完成执行）：exchange/error 为 canonical JSON；行不可改写。
_SUBMISSION_ATTEMPTS_DDL = """
CREATE TABLE submission_attempts (
    attempt_id       TEXT PRIMARY KEY NOT NULL
                     CHECK (attempt_id <> ''
                            AND attempt_id NOT GLOB
                                '*[' || char(1) || '-' || char(32)
                                || char(127) || ']*'),
    submission_id    TEXT NOT NULL
                     REFERENCES submissions (submission_id)
                     CHECK (submission_id <> ''
                            AND submission_id NOT GLOB
                                '*[' || char(1) || '-' || char(32)
                                || char(127) || ']*'),
    sequence         INTEGER NOT NULL
                     CHECK (typeof(sequence) = 'integer')
                     CHECK (sequence >= 1),
    kind             TEXT NOT NULL
                     CHECK (kind IN ('send', 'reconcile')),
    outcome          TEXT NOT NULL
                     CHECK (outcome IN ('succeeded', 'failed', 'unknown')),
    started_at       TEXT NOT NULL
                     CHECK (started_at GLOB
                            ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                             || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                             || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                             || '+00:00')),
    finished_at      TEXT NOT NULL
                     CHECK (finished_at GLOB
                            ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                             || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                             || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                             || '+00:00')),
    exchange_json    TEXT NOT NULL
                     CHECK (CASE WHEN json_valid(exchange_json)
                                 THEN json_type(exchange_json) = 'object'
                                 ELSE 0 END),
    error_json       TEXT
                     CHECK (error_json IS NULL
                            OR (CASE WHEN json_valid(error_json)
                                     THEN json_type(error_json) = 'object'
                                     ELSE 0 END)),
    uncertain_reason TEXT
                     CHECK (uncertain_reason IS NULL
                            OR uncertain_reason IN ('timeout',
                                'connection_dropped', 'response_parse_failed',
                                'response_lost', 'reconcile_unresolved')),
    note             TEXT
                     CHECK (note IS NULL OR note <> ''),
    UNIQUE (submission_id, sequence),
    CHECK (finished_at >= started_at)
) STRICT
"""

_SUBMISSION_ATTEMPTS_NO_UPDATE_DDL = """
CREATE TRIGGER submission_attempts_no_update
BEFORE UPDATE ON submission_attempts
BEGIN
    SELECT RAISE(ABORT, 'submission attempts are append-only');
END
"""

_SUBMISSION_ATTEMPTS_NO_DELETE_DDL = """
CREATE TRIGGER submission_attempts_no_delete
BEFORE DELETE ON submission_attempts
BEGIN
    SELECT RAISE(ABORT, 'submission attempts are append-only');
END
"""

# Worker Job：submission_id 外键追溯；租约列（lease_owner/lease_expires_at）为 DB
# 内部列（不属于 Job DTO），原子 claim/finish/heartbeat/过期恢复由 Repository 执行。
_CHANNEL_JOBS_DDL = """
CREATE TABLE channel_jobs (
    job_id           TEXT PRIMARY KEY NOT NULL
                     CHECK (job_id <> ''
                            AND job_id NOT GLOB
                                '*[' || char(1) || '-' || char(32)
                                || char(127) || ']*'),
    job_type         TEXT NOT NULL
                     CHECK (job_type <> ''
                            AND job_type NOT GLOB
                                '*[' || char(1) || '-' || char(32)
                                || char(127) || ']*'),
    submission_id    TEXT NOT NULL
                     REFERENCES submissions (submission_id)
                     CHECK (submission_id <> ''
                            AND submission_id NOT GLOB
                                '*[' || char(1) || '-' || char(32)
                                || char(127) || ']*'),
    created_by       TEXT NOT NULL
                     CHECK (created_by <> ''
                            AND created_by NOT GLOB
                                '*[' || char(1) || '-' || char(32)
                                || char(127) || ']*'),
    created_at       TEXT NOT NULL
                     CHECK (created_at GLOB
                            ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                             || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                             || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                             || '+00:00')),
    status           TEXT NOT NULL
                     CHECK (status IN ('pending', 'running', 'succeeded',
                                       'failed', 'unknown', 'canceled')),
    updated_at       TEXT NOT NULL
                     CHECK (updated_at GLOB
                            ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                             || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                             || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                             || '+00:00')),
    started_at       TEXT
                     CHECK (started_at IS NULL
                            OR started_at GLOB
                               ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                || '+00:00')),
    finished_at      TEXT
                     CHECK (finished_at IS NULL
                            OR finished_at GLOB
                               ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                || '+00:00')),
    note             TEXT
                     CHECK (note IS NULL OR note <> ''),
    lease_owner      TEXT
                     CHECK (lease_owner IS NULL
                            OR (lease_owner <> ''
                                AND lease_owner NOT GLOB
                                    '*[' || char(1) || '-' || char(32)
                                    || char(127) || ']*')),
    lease_expires_at TEXT
                     CHECK (lease_expires_at IS NULL
                            OR lease_expires_at GLOB
                               ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                || '+00:00')),
    CHECK (status <> 'running'
           OR (started_at IS NOT NULL
               AND lease_owner IS NOT NULL
               AND lease_expires_at IS NOT NULL)),
    CHECK (status NOT IN ('succeeded', 'failed', 'unknown', 'canceled')
           OR started_at IS NULL OR finished_at IS NOT NULL)
) STRICT
"""

# Job 身份/来源列不可改写（状态/租约由 Repository 原子 CAS 更新）。
_CHANNEL_JOBS_NO_REWRITE_DDL = """
CREATE TRIGGER channel_jobs_no_rewrite
BEFORE UPDATE ON channel_jobs
FOR EACH ROW
WHEN NEW.job_id <> OLD.job_id
  OR NEW.job_type <> OLD.job_type
  OR NEW.submission_id <> OLD.submission_id
  OR NEW.created_by <> OLD.created_by
  OR NEW.created_at <> OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'channel job identity is immutable');
END
"""

_CHANNEL_JOBS_NO_DELETE_DDL = """
CREATE TRIGGER channel_jobs_no_delete
BEFORE DELETE ON channel_jobs
BEGIN
    SELECT RAISE(ABORT, 'channel jobs are not removable');
END
"""

# 同一 submission 同时至多一个 pending/running Job（部分唯一索引；重放由
# Repository 判定幂等，多余的并发 pending 直接 fail-closed）。
_UQ_CHANNEL_JOBS_ACTIVE_SUBMISSION_DDL = """
CREATE UNIQUE INDEX uq_channel_jobs_active_submission
    ON channel_jobs (submission_id)
    WHERE status IN ('pending', 'running')
"""

# Observed Snapshot：每个 Listing 一行**最近一次成功观测缓存**（可丢弃；不保存
# 查询历史/原始响应）。只允许以更新 observed_at 覆盖同一 Listing 行；查询失败不
# 删除旧快照；行不可删除（保留最近成功记录直至被更新的成功观测替换）。
_CHANNEL_OBSERVED_SNAPSHOTS_DDL = """
CREATE TABLE channel_observed_snapshots (
    channel_account_key TEXT NOT NULL
                        CHECK (channel_account_key <> ''
                               AND channel_account_key NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    listing_key         TEXT NOT NULL
                        CHECK (listing_key <> ''
                               AND listing_key NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    -- 去正规化的渠道 token（put 时由 Repository 与 Listing 行复核一致）。
    channel             TEXT NOT NULL
                        CHECK (channel IN ('mercado_libre', 'paris')),
    external_listing_id TEXT
                        CHECK (external_listing_id IS NULL
                               OR (external_listing_id <> ''
                                   AND external_listing_id NOT GLOB
                                       '*[' || char(1) || '-' || char(32)
                                       || char(127) || ']*')),
    observed_at         TEXT NOT NULL
                        CHECK (observed_at GLOB
                               ('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                                || 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'
                                || '.[0-9][0-9][0-9][0-9][0-9][0-9]'
                                || '+00:00')),
    values_json         TEXT NOT NULL
                        CHECK (CASE WHEN json_valid(values_json)
                                    THEN json_type(values_json) = 'object'
                                    ELSE 0 END),
    PRIMARY KEY (channel_account_key, listing_key),
    FOREIGN KEY (channel_account_key, listing_key)
        REFERENCES channel_listings (channel_account_key, listing_key)
) STRICT
"""

_CHANNEL_OBSERVED_SNAPSHOTS_NO_DELETE_DDL = """
CREATE TRIGGER channel_observed_snapshots_no_delete
BEFORE DELETE ON channel_observed_snapshots
BEGIN
    SELECT RAISE(ABORT, 'observed snapshots are not removable');
END
"""


# ---------------------------------------------------------------- 版本 14 DDL（S7-01）

# 平台用户权威事实（``application.system.users`` 冻结合同）：只保存非敏感身份
# 事实，无密码/hash/token/密钥列。username 冻结规则 ^[A-Za-z0-9._-]{1,64}$（只含
# 1–64 个 ASCII 字母/数字/点/下划线/连字符；首字符允许点/下划线/连字符；不含
# @/+ 与空白/控制字符）；role 只允许固定四角色；enabled 为 0/1；
# created_by/updated_by 为非空身份 token（拒绝空白/控制字符，允许
# system:... 自动化身份）。username 不可改写且行不可删除（无 delete 路径）。
_USERS_DDL = """
CREATE TABLE users (
    username   TEXT PRIMARY KEY NOT NULL
               CHECK (username <> ''
                      AND username NOT GLOB '*[^A-Za-z0-9._-]*'
                      AND length(username) <= 64),
    role       TEXT NOT NULL
               CHECK (role IN ('viewer', 'editor', 'publisher', 'admin')),
    enabled    INTEGER NOT NULL
               CHECK (enabled IN (0, 1)),
    -- 定宽 UTC 文本（文本比较即时间比较）。
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL
               CHECK (created_by <> ''
                      AND created_by NOT GLOB
                          '*[' || char(1) || '-' || char(32) || char(127) || ']*'),
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL
               CHECK (updated_by <> ''
                      AND updated_by NOT GLOB
                          '*[' || char(1) || '-' || char(32) || char(127) || ']*'),
    -- 更新元数据成对且不早于创建时间。
    CHECK (updated_at >= created_at)
) STRICT
"""

# username 一经写入不可改写（改名等于删除重建，无该路径）。
_USERS_USERNAME_IMMUTABLE_DDL = """
CREATE TRIGGER users_username_immutable
BEFORE UPDATE ON users
FOR EACH ROW
WHEN NEW.username <> OLD.username
BEGIN
    SELECT RAISE(ABORT, 'user usernames are immutable');
END
"""

# 无 delete 路径：用户账号一旦建立只能 update/disable，不可删除。
_USERS_NO_DELETE_DDL = """
CREATE TRIGGER users_no_delete
BEFORE DELETE ON users
BEGIN
    SELECT RAISE(ABORT, 'users are not removable');
END
"""


# ---------------------------------------------------------------- 版本 16 DDL（S7-01g3）

# 账号级渠道媒体上传记录（``application.channel.media_preparation`` 冻结的
# ``ChannelMediaUploadRecord`` 持久化）。READY 缓存键 = (channel_account_key,
# sha256) 由 UNIQUE 约束唯一；行级 CHECK 强制四状态与跨字段不变量（READY 必须
# 携带清洗后外部 picture id 且无失败分类、FAILED 必须携带固定分类且无外部 id、
# PENDING/UNKNOWN 两者皆无）；身份 token 拒绝空/控制字符/空白，sha256 为 64 位
# 小写十六进制，时间为定宽 UTC 文本且 updated_at 不早于 created_at。表不存
# 媒体 bytes、路径、basename、凭证或渠道原始响应。
_CHANNEL_MEDIA_UPLOADS_DDL = """
CREATE TABLE channel_media_uploads (
    upload_id           TEXT PRIMARY KEY NOT NULL
                        CHECK (upload_id <> ''
                               AND upload_id NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    channel_account_key TEXT NOT NULL
                        CHECK (channel_account_key <> ''
                               AND channel_account_key NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    media_id            TEXT NOT NULL
                        CHECK (media_id <> ''
                               AND media_id NOT GLOB
                                   '*[' || char(1) || '-' || char(32)
                                   || char(127) || ']*'),
    sha256              TEXT NOT NULL
                        CHECK (length(sha256) = 64
                               AND sha256 NOT GLOB '*[^0-9a-f]*'),
    status              TEXT NOT NULL
                        CHECK (status IN ('pending', 'ready', 'failed',
                                          'unknown')),
    -- 定宽 UTC 文本（文本比较即时间比较）。
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    -- 可选结果：READY 携带安全外部 picture id；FAILED 只携带固定失败分类。
    external_picture_id TEXT
                        CHECK (external_picture_id IS NULL
                               OR (external_picture_id <> ''
                                   AND external_picture_id NOT GLOB
                                       '*[' || char(1) || '-' || char(32)
                                       || char(127) || ']*')),
    failure_kind        TEXT
                        CHECK (failure_kind IS NULL OR failure_kind IN
                               ('invalid_media', 'rejected', 'channel_error')),
    CHECK (updated_at >= created_at),
    -- 跨字段不变量：READY 必须有外部 id 且无分类；FAILED 必须有分类且无外部
    -- id；PENDING/UNKNOWN 两者皆无（同时强制 status 必须命中上方四值之一）。
    CHECK ((status = 'pending' AND external_picture_id IS NULL
            AND failure_kind IS NULL)
           OR (status = 'ready' AND external_picture_id IS NOT NULL
               AND failure_kind IS NULL)
           OR (status = 'failed' AND external_picture_id IS NULL
               AND failure_kind IS NOT NULL)
           OR (status = 'unknown' AND external_picture_id IS NULL
               AND failure_kind IS NULL)),
    -- READY 缓存键：同账号同内容至多一行（重复 claim 复用现有行）。
    UNIQUE (channel_account_key, sha256)
) STRICT
"""

# 只能以 pending 创建：claim 先原子落 PENDING，之后才能 settle 落终态；绕过
# Repository 直接写 READY/FAILED/UNKNOWN 行一律拒绝（防止伪造终态/结果）。
_CHANNEL_MEDIA_UPLOADS_PENDING_ONLY_INSERT_DDL = """
CREATE TRIGGER channel_media_uploads_pending_only_insert
BEFORE INSERT ON channel_media_uploads
FOR EACH ROW
WHEN NEW.status <> 'pending'
BEGIN
    SELECT RAISE(ABORT, 'channel media upload rows must be claimed as pending');
END
"""

# 无 delete 路径：上传记录一经 claim 只能 settle 落终态，不可删除。
_CHANNEL_MEDIA_UPLOADS_NO_DELETE_DDL = """
CREATE TRIGGER channel_media_uploads_no_delete
BEFORE DELETE ON channel_media_uploads
BEGIN
    SELECT RAISE(ABORT, 'channel media upload rows are not removable');
END
"""

# UPDATE 只允许一次 pending → ready/failed/unknown 落终态：身份/内容/created_at
# 不可改写、终态行完全冻结（终态不可改写，等内容重试由 Repository 零写入幂等
# 返回，不产生 UPDATE）、updated_at 不倒退。其余一律 ABORT。
_CHANNEL_MEDIA_UPLOADS_SETTLE_ONLY_UPDATE_DDL = """
CREATE TRIGGER channel_media_uploads_settle_only_update
BEFORE UPDATE ON channel_media_uploads
FOR EACH ROW
WHEN NOT (OLD.status = 'pending'
          AND NEW.status IN ('ready', 'failed', 'unknown')
          AND NEW.upload_id = OLD.upload_id
          AND NEW.channel_account_key = OLD.channel_account_key
          AND NEW.media_id = OLD.media_id
          AND NEW.sha256 = OLD.sha256
          AND NEW.created_at = OLD.created_at
          AND NEW.updated_at >= OLD.updated_at)
BEGIN
    SELECT RAISE(ABORT,
                 'channel media upload rows only allow a single pending to terminal settle');
END
"""

# ---------------------------------------------------------------- 版本 17 DDL（S7-05A）

_WRITE_AUTHORIZATION_DDL = """
CREATE TABLE write_authorization (
    -- 单行表：id 固定为 1（平台唯一活动写入授权；历史由 audit_events 保留）。
    id                     INTEGER PRIMARY KEY NOT NULL
                           CHECK (id = 1),
    report_sha256          TEXT NOT NULL
                           CHECK (length(report_sha256) = 64
                                  AND report_sha256 NOT GLOB '*[^0-9a-f]*'),
    binding_json           TEXT NOT NULL
                           CHECK (binding_json <> ''),
    bundle_dir             TEXT NOT NULL
                           CHECK (bundle_dir <> ''),
    bundle_manifest_sha256 TEXT NOT NULL
                           CHECK (length(bundle_manifest_sha256) = 64
                                  AND bundle_manifest_sha256 NOT GLOB '*[^0-9a-f]*'),
    authorized_by          TEXT NOT NULL
                           CHECK (authorized_by <> ''),
    authorized_at          TEXT NOT NULL,
    reason                 TEXT NOT NULL
                           CHECK (reason <> '')
)
"""

# ---------------------------------------------------------------- 版本 20（独立商品导航分类元数据）

# 分类元数据故意不引用 product_revisions：商品可先入库再归类，且分类变化不能
# 令 Revision/Listing Plan 失效。审计、幂等台账与业务行由 Application 在同一
# BEGIN IMMEDIATE 事务内写入。
_CATALOG_TAXONOMY_DDL = (
"""
CREATE TABLE catalog_taxonomy_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    taxonomy_version INTEGER NOT NULL CHECK (typeof(taxonomy_version) = 'integer' AND taxonomy_version >= 1)
)
""",
"""
CREATE TABLE catalog_categories (
    category_id TEXT PRIMARY KEY NOT NULL CHECK (category_id <> ''),
    parent_id TEXT REFERENCES catalog_categories(category_id),
    label TEXT NOT NULL CHECK (label <> ''),
    sort_order INTEGER NOT NULL CHECK (typeof(sort_order) = 'integer' AND sort_order >= 0),
    UNIQUE(parent_id, label)
)
""",
"""
CREATE INDEX catalog_categories_parent_order ON catalog_categories(parent_id, sort_order, category_id);
""",
"""
CREATE TABLE catalog_classifications (
    product_key TEXT PRIMARY KEY NOT NULL CHECK (product_key <> ''),
    category_id TEXT REFERENCES catalog_categories(category_id),
    classification_source TEXT NOT NULL CHECK (classification_source IN ('manual', 'suggested', 'unclassified')),
    classification_version INTEGER NOT NULL CHECK (typeof(classification_version) = 'integer' AND classification_version >= 0),
    needs_refinement INTEGER NOT NULL CHECK (needs_refinement IN (0, 1))
)
""",
"""
CREATE TABLE catalog_classification_idempotency (
    operation TEXT NOT NULL CHECK (operation <> ''),
    idempotency_key TEXT NOT NULL CHECK (idempotency_key <> ''),
    request_fingerprint TEXT NOT NULL CHECK (length(request_fingerprint) = 64 AND request_fingerprint NOT GLOB '*[^0-9a-f]*'),
    response_json TEXT NOT NULL CHECK (response_json <> ''),
    created_at TEXT NOT NULL,
    PRIMARY KEY(operation, idempotency_key)
)
""",
"""
CREATE TRIGGER catalog_categories_no_delete
BEFORE DELETE ON catalog_categories
BEGIN SELECT RAISE(ABORT, 'catalog categories are not deletable'); END;
""",
)

_CATALOG_TAXONOMY_SEED_DDL = """
INSERT INTO catalog_taxonomy_state (id, taxonomy_version) VALUES (1, 1)
"""
_CATALOG_TAXONOMY_CATEGORIES_SEED_DDL = """
INSERT INTO catalog_categories (category_id, parent_id, label, sort_order) VALUES
('home-textiles', NULL, '家居家纺', 0), ('floor-mats', 'home-textiles', '地垫', 1),
('underwear-socks', NULL, '内衣与袜子', 2), ('kids-underwear', 'underwear-socks', '儿童内衣', 3),
('boys-underpants', 'kids-underwear', '男童内裤', 4), ('adult-underwear', 'underwear-socks', '成人内衣', 5),
('men-underpants', 'adult-underwear', '男士内裤', 6), ('baby-socks', 'underwear-socks', '婴儿袜', 7),
('women-underpants', 'adult-underwear', '女士内裤', 8), ('clothing', NULL, '服装', 9),
('women-clothing', 'clothing', '女士服装', 10), ('women-camisoles', 'women-clothing', '吊带衫', 11),
('cleaning', NULL, '清洁用品', 12), ('cleaning-wipes', 'cleaning', '清洁湿巾', 13),
('cushions-covers', 'home-textiles', '坐垫与抱枕', 14), ('seat-cushions', 'cushions-covers', '坐垫', 15),
('bathroom-textiles', 'home-textiles', '卫浴用品', 16), ('shower-curtains', 'bathroom-textiles', '浴帘', 17),
('bathroom-sets', 'bathroom-textiles', '卫浴三件套', 18), ('cushion-covers', 'cushions-covers', '抱枕套', 19),
('girls-underpants', 'kids-underwear', '女童内裤', 20), ('hats-accessories', NULL, '帽子与配饰', 21),
('hats', 'hats-accessories', '帽子', 22), ('adult-sun-hats', 'hats', '成人遮阳帽', 23),
('towels', 'home-textiles', '毛巾与浴巾', 24), ('towel-sets', 'towels', '毛巾套装', 25),
('women-trousers', 'women-clothing', '长裤与打底裤', 26), ('luggage-travel', NULL, '箱包出行', 27),
('rolling-luggage', 'luggage-travel', '拉杆行李箱', 28), ('electronics', NULL, '数码设备', 29),
('touchscreen-displays', 'electronics', '触控显示设备', 30), ('dance-handkerchiefs', 'hats-accessories', '舞蹈手帕', 31),
('women-pajamas', 'women-clothing', '睡衣套装', 32), ('men-clothing', 'clothing', '男士服装', 33),
('men-ponchos', 'men-clothing', '斗篷', 34), ('shawls', 'hats-accessories', '披肩', 35),
('women-shorts', 'women-clothing', '短裤', 36), ('girls-sun-hats', 'hats', '女童遮阳帽', 37),
('cowboy-hats', 'hats', '牛仔帽', 38), ('sports-bras', 'adult-underwear', '运动内衣', 39),
('beach-towels', 'towels', '沙滩巾', 40), ('kids-clothing', 'clothing', '童装', 41),
('girls-cropped-tops', 'kids-clothing', '女童短背心', 42);
"""

# ---------------------------------------------------------------- 版本 21（机器身份凭证）

_MACHINE_CREDENTIALS_DDL = """
CREATE TABLE machine_credentials (
    credential_id TEXT PRIMARY KEY NOT NULL
        CHECK (length(credential_id) BETWEEN 16 AND 64 AND credential_id NOT GLOB '*[^A-Za-z0-9_-]*'),
    name TEXT NOT NULL
        CHECK (length(name) BETWEEN 1 AND 64 AND name GLOB '[A-Za-z0-9]*' AND name NOT GLOB '*[^A-Za-z0-9._-]*'),
    role TEXT NOT NULL CHECK (role IN ('viewer', 'editor', 'publisher', 'admin')),
    scopes_json TEXT NOT NULL CHECK (scopes_json <> ''),
    token_sha256 TEXT NOT NULL CHECK (length(token_sha256) = 64 AND token_sha256 NOT GLOB '*[^0-9a-f]*'),
    issued_at REAL NOT NULL CHECK (typeof(issued_at) IN ('integer', 'real') AND issued_at >= 0),
    expires_at REAL NOT NULL CHECK (typeof(expires_at) IN ('integer', 'real') AND expires_at > issued_at AND expires_at - issued_at <= 2592000),
    revoked_at REAL CHECK (revoked_at IS NULL OR (typeof(revoked_at) IN ('integer', 'real') AND revoked_at >= issued_at))
) STRICT
"""
_MACHINE_CREDENTIAL_AUDIT_DDL = """
CREATE TABLE machine_credential_audit (
    event_id TEXT PRIMARY KEY NOT NULL CHECK (event_id <> ''),
    credential_id TEXT NOT NULL REFERENCES machine_credentials(credential_id),
    event_type TEXT NOT NULL CHECK (event_type IN ('issued', 'revoked')),
    actor TEXT NOT NULL CHECK (actor <> ''),
    reason TEXT NOT NULL CHECK (reason <> ''),
    occurred_at REAL NOT NULL CHECK (typeof(occurred_at) IN ('integer', 'real') AND occurred_at >= 0)
) STRICT
"""
_MACHINE_CREDENTIAL_IDENTITY_IMMUTABLE_DDL = """
CREATE TRIGGER machine_credentials_identity_immutable
BEFORE UPDATE ON machine_credentials
WHEN NEW.credential_id IS NOT OLD.credential_id
  OR NEW.name IS NOT OLD.name OR NEW.role IS NOT OLD.role
  OR NEW.scopes_json IS NOT OLD.scopes_json OR NEW.token_sha256 IS NOT OLD.token_sha256
  OR NEW.issued_at IS NOT OLD.issued_at OR NEW.expires_at IS NOT OLD.expires_at
  OR OLD.revoked_at IS NOT NULL OR NEW.revoked_at IS NULL
BEGIN SELECT RAISE(ABORT, 'machine credential identity is immutable'); END
"""
_MACHINE_CREDENTIAL_NO_DELETE_DDL = """
CREATE TRIGGER machine_credentials_no_delete
BEFORE DELETE ON machine_credentials
BEGIN SELECT RAISE(ABORT, 'machine credentials are not deletable'); END
"""
_MACHINE_CREDENTIAL_AUDIT_IMMUTABLE_DDL = """
CREATE TRIGGER machine_credential_audit_no_update
BEFORE UPDATE ON machine_credential_audit
BEGIN SELECT RAISE(ABORT, 'machine credential audit is immutable'); END
"""
_MACHINE_CREDENTIAL_AUDIT_NO_DELETE_DDL = """
CREATE TRIGGER machine_credential_audit_no_delete
BEFORE DELETE ON machine_credential_audit
BEGIN SELECT RAISE(ABORT, 'machine credential audit is immutable'); END
"""

# 渠道命令重放引用不可变 plan snapshot / price history 行；业务写与此 receipt
# 在 SQLiteChannelStore 的同一 IMMEDIATE 事务内提交。
_CHANNEL_COMMAND_IDEMPOTENCY_DDL = """
CREATE TABLE channel_command_idempotency (
    actor TEXT NOT NULL CHECK (actor <> ''),
    operation TEXT NOT NULL CHECK (operation IN ('plan.create', 'plan.update', 'plan.clone', 'price.set')),
    idempotency_key TEXT NOT NULL CHECK (idempotency_key <> ''),
    request_fingerprint TEXT NOT NULL CHECK (length(request_fingerprint) = 64 AND request_fingerprint NOT GLOB '*[^0-9a-f]*'),
    result_kind TEXT NOT NULL CHECK (result_kind IN ('plan', 'price')),
    result_id TEXT NOT NULL CHECK (result_id <> ''),
    result_aux TEXT NOT NULL CHECK (result_aux <> ''),
    result_seq INTEGER NOT NULL CHECK (typeof(result_seq) = 'integer' AND result_seq > 0),
    PRIMARY KEY(actor, operation, idempotency_key)
) STRICT
"""
_CHANNEL_COMMAND_IDEMPOTENCY_NO_UPDATE_DDL = """
CREATE TRIGGER channel_command_idempotency_no_update
BEFORE UPDATE ON channel_command_idempotency
BEGIN SELECT RAISE(ABORT, 'channel command receipt is immutable'); END
"""
_CHANNEL_COMMAND_IDEMPOTENCY_NO_DELETE_DDL = """
CREATE TRIGGER channel_command_idempotency_no_delete
BEFORE DELETE ON channel_command_idempotency
BEGIN SELECT RAISE(ABORT, 'channel command receipt is immutable'); END
"""

_SIZE_GRID_DRAFTS_DDL = """
CREATE TABLE size_grid_drafts (
    draft_id TEXT PRIMARY KEY NOT NULL CHECK (draft_id <> ''),
    channel_account_key TEXT NOT NULL CHECK (channel_account_key <> ''),
    category_id TEXT NOT NULL CHECK (category_id <> ''),
    domain_id TEXT,
    name TEXT NOT NULL CHECK (name <> ''),
    template_attributes_json TEXT NOT NULL CHECK (template_attributes_json <> ''),
    rows_json TEXT NOT NULL CHECK (rows_json <> ''),
    measure_type TEXT CHECK (measure_type IS NULL OR measure_type IN ('BODY_MEASURE', 'CLOTHING_MEASURE')),
    schema_fingerprint TEXT NOT NULL CHECK (length(schema_fingerprint) = 64),
    preview_json TEXT,
    version INTEGER NOT NULL CHECK (typeof(version) = 'integer' AND version > 0),
    created_by TEXT NOT NULL CHECK (created_by <> ''),
    updated_by TEXT NOT NULL CHECK (updated_by <> ''),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT
"""
_SIZE_GRID_MANAGED_DDL = """
CREATE TABLE size_grid_managed (
    channel_account_key TEXT NOT NULL CHECK (channel_account_key <> ''),
    grid_id TEXT NOT NULL CHECK (grid_id <> ''),
    category_id TEXT NOT NULL CHECK (category_id <> ''),
    domain_id TEXT NOT NULL CHECK (domain_id <> ''),
    name TEXT NOT NULL CHECK (name <> ''),
    remote_fingerprint TEXT NOT NULL CHECK (length(remote_fingerprint) = 64),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    version INTEGER NOT NULL CHECK (typeof(version) = 'integer' AND version > 0),
    updated_by TEXT NOT NULL CHECK (updated_by <> ''),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (channel_account_key, grid_id)
) STRICT
"""
_SIZE_GRID_OPERATIONS_DDL = """
CREATE TABLE size_grid_operations (
    operation_id TEXT PRIMARY KEY NOT NULL CHECK (operation_id <> ''),
    kind TEXT NOT NULL CHECK (kind IN ('create', 'rename')),
    channel_account_key TEXT NOT NULL CHECK (channel_account_key <> ''),
    category_id TEXT NOT NULL CHECK (category_id <> ''),
    grid_id TEXT,
    draft_id TEXT,
    idempotency_key TEXT NOT NULL UNIQUE CHECK (idempotency_key <> ''),
    request_fingerprint TEXT NOT NULL CHECK (length(request_fingerprint) = 64),
    request_json TEXT NOT NULL CHECK (request_json <> ''),
    status TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed', 'unknown')),
    result_json TEXT,
    error_json TEXT,
    actor TEXT NOT NULL CHECK (actor <> ''),
    version INTEGER NOT NULL CHECK (typeof(version) = 'integer' AND version > 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT
"""
_SIZE_GRID_LOCAL_IDEMPOTENCY_DDL = """
CREATE TABLE size_grid_local_idempotency (
    actor TEXT NOT NULL CHECK (actor <> ''),
    action TEXT NOT NULL CHECK (action <> ''),
    idempotency_key TEXT NOT NULL CHECK (idempotency_key <> ''),
    request_fingerprint TEXT NOT NULL CHECK (length(request_fingerprint) = 64),
    result_json TEXT NOT NULL CHECK (result_json <> ''),
    created_at TEXT NOT NULL,
    PRIMARY KEY (actor, action, idempotency_key)
) STRICT
"""
_INTAKE_DEFERRED_REVIEWS_DDL = """
CREATE TABLE intake_deferred_reviews (
    product_key TEXT NOT NULL CHECK (product_key <> ''),
    note_id TEXT NOT NULL CHECK (note_id <> ''),
    version INTEGER NOT NULL CHECK (typeof(version) = 'integer' AND version > 0),
    review_note TEXT NOT NULL CHECK (review_note <> '' AND length(review_note) <= 4000),
    actor TEXT NOT NULL CHECK (actor <> ''),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (product_key, note_id)
) STRICT
"""
_INTAKE_DEFERRED_REVIEW_IDEMPOTENCY_DDL = """
CREATE TABLE intake_deferred_review_idempotency (
    actor TEXT NOT NULL CHECK (actor <> ''),
    operation TEXT NOT NULL CHECK (operation <> ''),
    idempotency_key TEXT NOT NULL CHECK (idempotency_key <> ''),
    request_fingerprint TEXT NOT NULL CHECK (length(request_fingerprint) = 64 AND request_fingerprint NOT GLOB '*[^0-9a-f]*'),
    response_json TEXT NOT NULL CHECK (response_json <> ''),
    created_at TEXT NOT NULL,
    PRIMARY KEY (actor, operation, idempotency_key)
) STRICT
"""
_INTAKE_DEFERRED_REVIEW_IDEMPOTENCY_IMMUTABLE_DDL = """
CREATE TRIGGER intake_deferred_review_idempotency_no_update
BEFORE UPDATE ON intake_deferred_review_idempotency
BEGIN SELECT RAISE(ABORT, 'intake deferred review idempotency is immutable'); END
"""
_INTAKE_DEFERRED_REVIEW_IDEMPOTENCY_NO_DELETE_DDL = """
CREATE TRIGGER intake_deferred_review_idempotency_no_delete
BEFORE DELETE ON intake_deferred_review_idempotency
BEGIN SELECT RAISE(ABORT, 'intake deferred review idempotency is immutable'); END
"""

# 版本 26：发布后库存分配同步计划。当前记录仅保留可恢复的安全投影；每次状态
# 推进另追加 history，真实审计事件仍写标准 audit_events 并与状态/占用同事务。
_INVENTORY_DISTRIBUTIONS_DDL = """
CREATE TABLE inventory_distributions (
    distribution_id TEXT PRIMARY KEY NOT NULL CHECK (distribution_id <> ''),
    operation_id TEXT NOT NULL UNIQUE CHECK (operation_id <> ''),
    product_key TEXT NOT NULL CHECK (product_key <> ''),
    actor_id TEXT NOT NULL CHECK (actor_id <> ''),
    idempotency_key TEXT NOT NULL CHECK (idempotency_key <> ''),
    reason TEXT NOT NULL CHECK (reason <> ''),
    status TEXT NOT NULL CHECK (status IN ('PREVIEW','QUEUED','RUNNING','UNKNOWN','SUCCEEDED','FAILED','NEEDS_REVIEW')),
    document_json TEXT NOT NULL CHECK (json_valid(document_json)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (actor_id, idempotency_key)
) STRICT
"""
_INVENTORY_DISTRIBUTIONS_IDENTITY_IMMUTABLE_DDL = """
CREATE TRIGGER inventory_distributions_identity_immutable
BEFORE UPDATE ON inventory_distributions
WHEN NEW.distribution_id <> OLD.distribution_id OR NEW.operation_id <> OLD.operation_id
  OR NEW.product_key <> OLD.product_key OR NEW.actor_id <> OLD.actor_id
  OR NEW.idempotency_key <> OLD.idempotency_key OR NEW.reason <> OLD.reason
  OR NEW.created_at <> OLD.created_at
BEGIN SELECT RAISE(ABORT, 'inventory distribution identity is immutable'); END
"""
_INVENTORY_DISTRIBUTIONS_NO_DELETE_DDL = """
CREATE TRIGGER inventory_distributions_no_delete
BEFORE DELETE ON inventory_distributions
BEGIN SELECT RAISE(ABORT, 'inventory distributions are permanent'); END
"""
_INVENTORY_DISTRIBUTION_HISTORY_DDL = """
CREATE TABLE inventory_distribution_history (
    distribution_id TEXT NOT NULL REFERENCES inventory_distributions(distribution_id),
    sequence INTEGER NOT NULL CHECK (sequence >= 1),
    status TEXT NOT NULL CHECK (status IN ('PREVIEW','QUEUED','RUNNING','UNKNOWN','SUCCEEDED','FAILED','NEEDS_REVIEW')),
    document_sha256 TEXT NOT NULL CHECK (length(document_sha256)=64 AND document_sha256 NOT GLOB '*[^0-9a-f]*'),
    occurred_at TEXT NOT NULL,
    PRIMARY KEY (distribution_id, sequence)
) STRICT
"""
_INVENTORY_DISTRIBUTION_HISTORY_NO_UPDATE_DDL = """
CREATE TRIGGER inventory_distribution_history_no_update
BEFORE UPDATE ON inventory_distribution_history
BEGIN SELECT RAISE(ABORT, 'inventory distribution history is append-only'); END
"""
_INVENTORY_DISTRIBUTION_HISTORY_NO_DELETE_DDL = """
CREATE TRIGGER inventory_distribution_history_no_delete
BEFORE DELETE ON inventory_distribution_history
BEGIN SELECT RAISE(ABORT, 'inventory distribution history is append-only'); END
"""
_INVENTORY_DISTRIBUTION_IDEMPOTENCY_DDL = """
CREATE TABLE inventory_distribution_idempotency (
    actor_id TEXT NOT NULL CHECK (actor_id <> ''),
    operation TEXT NOT NULL CHECK (operation IN ('confirm','reconcile')),
    idempotency_key TEXT NOT NULL CHECK (idempotency_key <> ''),
    distribution_id TEXT NOT NULL REFERENCES inventory_distributions(distribution_id),
    PRIMARY KEY(actor_id,operation,idempotency_key)
) STRICT
"""
_INVENTORY_DISTRIBUTION_IDEMPOTENCY_IMMUTABLE_DDL = """
CREATE TRIGGER inventory_distribution_idempotency_no_update
BEFORE UPDATE ON inventory_distribution_idempotency
BEGIN SELECT RAISE(ABORT, 'inventory distribution idempotency is immutable'); END
"""
_INVENTORY_DISTRIBUTION_IDEMPOTENCY_NO_DELETE_DDL = """
CREATE TRIGGER inventory_distribution_idempotency_no_delete
BEFORE DELETE ON inventory_distribution_idempotency
BEGIN SELECT RAISE(ABORT, 'inventory distribution idempotency is immutable'); END
"""


# ---------------------------------------------------------------- 注册表


@dataclass(frozen=True, slots=True)
class SchemaMigration:
    """一个版本化 schema 迁移（版本、名称、语句与稳定 checksum）。"""

    version: int
    name: str
    statements: tuple[str, ...]
    checksum: str = field(init=False, repr=True)

    def __post_init__(self) -> None:
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise ValueError("migration version must be a positive integer")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("migration name must be a non-empty string")
        if not isinstance(self.statements, tuple) or not self.statements:
            raise ValueError("migration statements must be a non-empty tuple")
        for statement in self.statements:
            if not isinstance(statement, str) or not statement.strip():
                raise ValueError("migration statements must be non-empty SQL strings")
        object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(
            self,
            "checksum",
            hashlib.sha256("\n".join(self.statements).encode("utf-8")).hexdigest(),
        )


from .ads_analytics_migration import ADS_ANALYTICS_MIGRATION
from .packaging_binding_migration import PACKAGING_BINDING_MIGRATION
from .fixed_bundle_binding_batch_migration import FIXED_BUNDLE_BINDING_BATCH_MIGRATION

from .paris_sales_migration import PARIS_SALES_MIGRATION
from .finance_migration import FINANCE_MIGRATION
from .stock_refresh import DDL as STOCK_REFRESH_DDL
from .hero_usage_migration import HERO_USAGE_MIGRATION

from .feedback import FEEDBACK_SQL

MIGRATIONS: tuple[SchemaMigration, ...] = (
    SchemaMigration(
        version=1,
        name="create-mutation-journal-and-product-revisions",
        statements=(
            _MUTATION_JOURNAL_DDL,
            _UQ_MUTATION_JOURNAL_IDEMPOTENCY_KEY_DDL,
            _PRODUCT_REVISIONS_DDL,
        ),
    ),
    SchemaMigration(
        version=2,
        name="create-audit-and-system-state",
        statements=(
            _AUDIT_EVENTS_DDL,
            _AUDIT_EVENTS_NO_UPDATE_DDL,
            _AUDIT_EVENTS_NO_DELETE_DDL,
            _SYSTEM_STATE_DDL,
        ),
    ),
    SchemaMigration(
        version=3,
        name="create-mutation-intents",
        statements=(
            _MUTATION_INTENTS_DDL,
            _MUTATION_INTENTS_NO_UPDATE_DDL,
            _MUTATION_INTENTS_NO_DELETE_DDL,
        ),
    ),
    SchemaMigration(
        version=4,
        name="create-sku-registry",
        statements=(
            _SKU_COUNTERS_DDL,
            _SKU_PRODUCT_ALLOCATIONS_DDL,
            _SKU_PRODUCT_ALLOCATIONS_NO_UPDATE_DDL,
            _SKU_PRODUCT_ALLOCATIONS_NO_DELETE_DDL,
            _SKU_ASSIGNMENTS_DDL,
            _SKU_ASSIGNMENTS_NO_UPDATE_DDL,
            _SKU_ASSIGNMENTS_NO_DELETE_DDL,
        ),
    ),
    SchemaMigration(
        version=5,
        name="create-product-apply-intents",
        statements=(
            _PRODUCT_APPLY_INTENTS_DDL,
            _PRODUCT_APPLY_INTENTS_NO_UPDATE_DDL,
            _PRODUCT_APPLY_INTENTS_NO_DELETE_DDL,
        ),
    ),
    SchemaMigration(
        version=6,
        name="create-product-v1-migration-evidence",
        statements=(
            _MIGRATION_RUN_INTENTS_DDL,
            _MIGRATION_PRODUCT_EVIDENCE_DDL,
            _MIGRATION_RUN_INTENTS_NO_REWRITE_DDL,
            _MIGRATION_RUN_INTENTS_STATUS_TRANSITION_DDL,
            _MIGRATION_RUN_INTENTS_REQUIRE_ALL_PRODUCTS_DDL,
            _MIGRATION_RUN_INTENTS_TERMINAL_IMMUTABLE_DDL,
            _MIGRATION_RUN_INTENTS_NO_DELETE_DDL,
            _MIGRATION_PRODUCT_EVIDENCE_NO_REWRITE_DDL,
            _MIGRATION_PRODUCT_EVIDENCE_STATUS_TRANSITION_DDL,
            _MIGRATION_PRODUCT_EVIDENCE_TERMINAL_IMMUTABLE_DDL,
            _MIGRATION_PRODUCT_EVIDENCE_NO_DELETE_DDL,
            _UQ_MIGRATION_EVIDENCE_MUTATION_ID_DDL,
            _UQ_MIGRATION_EVIDENCE_REVISION_ID_DDL,
        ),
    ),
    SchemaMigration(
        version=7,
        name="create-intake-sessions",
        statements=(
            _INTAKE_SESSIONS_DDL,
            _UQ_INTAKE_SESSIONS_MUTATION_ID_DDL,
        ),
    ),
    SchemaMigration(
        version=8,
        name="create-initial-hero-versions",
        statements=(
            _HERO_VERSIONS_DDL,
            _HERO_VERSIONS_NO_REWRITE_DDL,
            _HERO_VERSIONS_DRAFT_ONLY_INSERT_DDL,
            _HERO_VERSIONS_STATUS_TRANSITION_DDL,
            _HERO_VERSIONS_NON_DRAFT_FROZEN_DDL,
            _HERO_VERSIONS_TERMINAL_NO_DELETE_DDL,
            _HERO_VERSION_BINDINGS_DDL,
            _HERO_VERSION_BINDINGS_DRAFT_PARENT_INSERT_DDL,
            _HERO_VERSION_BINDINGS_NO_UPDATE_DDL,
            _HERO_VERSION_BINDINGS_DRAFT_PARENT_DELETE_DDL,
            _PRODUCT_INITIAL_HERO_INTENTS_DDL,
            _PRODUCT_INITIAL_HERO_INTENTS_NO_UPDATE_DDL,
            _PRODUCT_INITIAL_HERO_INTENTS_NO_DELETE_DDL,
        ),
    ),
    SchemaMigration(
        version=9,
        name="create-product-gallery-assets",
        statements=(
            _MEDIA_ASSET_FACTS_DDL,
            _MEDIA_ASSET_FACTS_NO_UPDATE_DDL,
            _MEDIA_ASSET_FACTS_NO_DELETE_DDL,
            _PRODUCT_GALLERY_ASSETS_DDL,
            _PRODUCT_GALLERY_ASSETS_NO_UPDATE_DDL,
            _PRODUCT_GALLERY_ASSETS_NO_DELETE_DDL,
        ),
    ),
    SchemaMigration(
        version=10,
        name="enable-independent-media-mutations",
        statements=(
            # 重建在同一个 IMMEDIATE 事务内完成：推迟外键到提交，rename/copy/drop
            # 期间不触发即时 FK 检查；终态一致（绑定/版本指向重建后的新表）才提交。
            "PRAGMA defer_foreign_keys = ON",
            _MEDIA_MUTATIONS_DDL,
            _MEDIA_MUTATIONS_NO_UPDATE_DDL,
            _MEDIA_MUTATIONS_NO_DELETE_DDL,
            # 先重命名旧 hero 表（child 外键/trigger 引用跟随到 *_old 名），再以最终
            # 表名建新表并逐行迁移（source_mutation_id 原值保留、
            # source_hero_mutation_id 置 NULL）；随后同样重建绑定表使外键指向新表；
            # 最后删旧表（自动清除同名旧 trigger）并按 v10 语义重建 trigger。
            "ALTER TABLE hero_versions RENAME TO hero_versions_old",
            _HERO_VERSIONS_V10_DDL,
            _HERO_VERSIONS_COPY_TO_V10_DDL,
            "ALTER TABLE hero_version_bindings RENAME TO hero_version_bindings_old",
            _HERO_VERSION_BINDINGS_DDL,
            _HERO_VERSION_BINDINGS_COPY_TO_V10_DDL,
            "DROP TABLE hero_version_bindings_old",
            "DROP TABLE hero_versions_old",
            _HERO_VERSION_BINDINGS_DRAFT_PARENT_INSERT_DDL,
            _HERO_VERSION_BINDINGS_NO_UPDATE_DDL,
            _HERO_VERSION_BINDINGS_DRAFT_PARENT_DELETE_DDL,
            _HERO_VERSIONS_NO_REWRITE_V10_DDL,
            _HERO_VERSIONS_DRAFT_ONLY_INSERT_DDL,
            _HERO_VERSIONS_STATUS_TRANSITION_DDL,
            _HERO_VERSIONS_NON_DRAFT_FROZEN_V10_DDL,
            _HERO_VERSIONS_TERMINAL_NO_DELETE_DDL,
            _HERO_VERSIONS_HERO_SOURCE_IDENTITY_INSERT_DDL,
            _HERO_VERSIONS_HERO_SOURCE_IDENTITY_UPDATE_DDL,
        ),
    ),
    SchemaMigration(
        version=11,
        name="create-inventory-ledger-and-purchase-cost",
        statements=(
            _INVENTORY_OPERATIONS_DDL,
            _INVENTORY_OPERATIONS_NO_UPDATE_DDL,
            _INVENTORY_OPERATIONS_NO_DELETE_DDL,
            _INVENTORY_MOVEMENTS_DDL,
            _INVENTORY_MOVEMENTS_NO_UPDATE_DDL,
            _INVENTORY_MOVEMENTS_NO_DELETE_DDL,
            _INVENTORY_BALANCES_DDL,
            _INVENTORY_BALANCES_NO_DELETE_DDL,
            _PURCHASE_COST_RECORDS_DDL,
            _PURCHASE_COST_RECORDS_NO_UPDATE_DDL,
            _PURCHASE_COST_RECORDS_NO_DELETE_DDL,
            _INVENTORY_INITIAL_BACKFILL_OPERATIONS_DDL,
            _INVENTORY_INITIAL_BACKFILL_MOVEMENTS_DDL,
            _INVENTORY_INITIAL_BACKFILL_BALANCES_DDL,
            _SKU_ASSIGNMENTS_OPEN_INVENTORY_LEDGER_DDL,
        ),
    ),
    SchemaMigration(
        version=12,
        name="create-channel-allocations-and-reallocation",
        statements=(
            _CHANNEL_ALLOCATIONS_DDL,
            _CHANNEL_ALLOCATIONS_NO_DELETE_DDL,
            _OCCUPANCY_CHANGE_HISTORY_DDL,
            _OCCUPANCY_CHANGE_HISTORY_NO_UPDATE_DDL,
            _OCCUPANCY_CHANGE_HISTORY_NO_DELETE_DDL,
            _REALLOCATION_PLANS_DDL,
            _REALLOCATION_PLANS_NO_DELETE_DDL,
            _REALLOCATION_PLAN_STEPS_DDL,
            _REALLOCATION_PLAN_STEPS_NO_UPDATE_DDL,
            _REALLOCATION_PLAN_STEPS_NO_DELETE_DDL,
            _REALLOCATION_PLAN_HISTORY_DDL,
            _REALLOCATION_PLAN_HISTORY_NO_UPDATE_DDL,
            _REALLOCATION_PLAN_HISTORY_NO_DELETE_DDL,
            _RECONCILE_EVIDENCE_DDL,
            _RECONCILE_EVIDENCE_NO_UPDATE_DDL,
            _RECONCILE_EVIDENCE_NO_DELETE_DDL,
        ),
    ),
    SchemaMigration(
        version=13,
        name="create-channel-account-listing-submission-storage",
        statements=(
            _CHANNEL_ACCOUNTS_DDL,
            _CHANNEL_ACCOUNTS_NO_REWRITE_DDL,
            _CHANNEL_ACCOUNTS_NO_DELETE_DDL,
            _CHANNEL_PRICE_RECORDS_DDL,
            _CHANNEL_PRICE_RECORDS_NO_UPDATE_DDL,
            _CHANNEL_PRICE_RECORDS_NO_DELETE_DDL,
            _LISTING_PLANS_DDL,
            _LISTING_PLANS_NO_REWRITE_DDL,
            _LISTING_PLANS_GUARDED_DELETE_DDL,
            _LISTING_PLAN_SNAPSHOTS_DDL,
            _LISTING_PLAN_SNAPSHOTS_NO_UPDATE_DDL,
            _LISTING_PLAN_SNAPSHOTS_NO_DELETE_DDL,
            _LISTING_PLAN_MEMBERS_DDL,
            _LISTING_PLAN_MEMBERS_NO_UPDATE_DDL,
            _LISTING_PLAN_MEMBERS_NO_DELETE_DDL,
            _CHANNEL_LISTINGS_DDL,
            _CHANNEL_LISTINGS_NO_REWRITE_DDL,
            _CHANNEL_LISTINGS_EXTERNAL_ID_ONCE_DDL,
            _CHANNEL_LISTINGS_NO_DELETE_DDL,
            _CHANNEL_LISTING_MEMBERS_DDL,
            _CHANNEL_LISTING_MEMBERS_NO_REWRITE_DDL,
            _CHANNEL_LISTING_MEMBERS_EXTERNAL_ID_ONCE_DDL,
            _CHANNEL_LISTING_MEMBERS_NO_DELETE_DDL,
            _SUBMISSIONS_DDL,
            _SUBMISSIONS_NO_REWRITE_DDL,
            _SUBMISSIONS_DRAFT_ONLY_DELETE_DDL,
            _SUBMISSION_ATTEMPTS_DDL,
            _SUBMISSION_ATTEMPTS_NO_UPDATE_DDL,
            _SUBMISSION_ATTEMPTS_NO_DELETE_DDL,
            _CHANNEL_JOBS_DDL,
            _CHANNEL_JOBS_NO_REWRITE_DDL,
            _CHANNEL_JOBS_NO_DELETE_DDL,
            _UQ_CHANNEL_JOBS_ACTIVE_SUBMISSION_DDL,
            _CHANNEL_OBSERVED_SNAPSHOTS_DDL,
            _CHANNEL_OBSERVED_SNAPSHOTS_NO_DELETE_DDL,
        ),
    ),
    SchemaMigration(
        version=14,
        name="create-user-accounts",
        statements=(
            _USERS_DDL,
            _USERS_USERNAME_IMMUTABLE_DDL,
            _USERS_NO_DELETE_DDL,
        ),
    ),
    SchemaMigration(
        version=15,
        name="enable-discard-of-unstarted-reallocation-plans",
        statements=(
            # 替换 migration 12 三张 plan 表的无条件 no-delete trigger 为 guarded
            # delete：删除迁移 12 无条件 append-only 与 ReallocationStore.discard_plan
            # 冻结语义的冲突；执行态/终态/已入队命令历史计划仍由数据库 fail-closed。
            "DROP TRIGGER reallocation_plan_steps_no_delete",
            "DROP TRIGGER reallocation_plan_history_no_delete",
            "DROP TRIGGER reallocation_plans_no_delete",
            _REALLOCATION_PLAN_STEPS_GUARDED_DELETE_DDL,
            _REALLOCATION_PLAN_HISTORY_GUARDED_DELETE_DDL,
            _REALLOCATION_PLANS_GUARDED_DELETE_DDL,
        ),
    ),
    SchemaMigration(
        version=16,
        name="create-channel-media-uploads",
        statements=(
            _CHANNEL_MEDIA_UPLOADS_DDL,
            _CHANNEL_MEDIA_UPLOADS_PENDING_ONLY_INSERT_DDL,
            _CHANNEL_MEDIA_UPLOADS_NO_DELETE_DDL,
            _CHANNEL_MEDIA_UPLOADS_SETTLE_ONLY_UPDATE_DDL,
        ),
    ),
    SchemaMigration(
        version=17,
        name="create-write-authorization",
        statements=(
            _WRITE_AUTHORIZATION_DDL,
        ),
    ),
    SchemaMigration(
        version=18,
        name="create-product-structure-intents",
        statements=(
            _PRODUCT_STRUCTURE_INTENTS_DDL,
            _PRODUCT_STRUCTURE_INTENTS_NO_UPDATE_DDL,
            _PRODUCT_STRUCTURE_INTENTS_NO_DELETE_DDL,
        ),
    ),
    SchemaMigration(
        version=19,
        name="enable-aborted-product-apply-mutations",
        statements=(
            # 保持 foreign_keys=ON；仅推迟本事务内 DROP/RENAME 期间的检查。
            "PRAGMA defer_foreign_keys = ON",
            _MUTATION_JOURNAL_V19_DDL,
            _MUTATION_JOURNAL_V19_COPY_DDL,
            "DROP TABLE mutation_journal",
            "ALTER TABLE mutation_journal_new RENAME TO mutation_journal",
            _UQ_MUTATION_JOURNAL_IDEMPOTENCY_KEY_DDL,
            # 在关闭 deferred FK 前先让 SQLite 对全库当前引用做显式零计数校验。
            _MUTATION_JOURNAL_V19_FK_GUARD_DDL,
            _MUTATION_JOURNAL_V19_FK_GUARD_INSERT_DDL,
            "DROP TABLE mutation_journal_v19_fk_guard",
            "PRAGMA defer_foreign_keys = OFF",
        ),
    ),
    SchemaMigration(
        version=20,
        name="create-catalog-taxonomy-classifications",
        statements=(*_CATALOG_TAXONOMY_DDL, _CATALOG_TAXONOMY_SEED_DDL, _CATALOG_TAXONOMY_CATEGORIES_SEED_DDL),
    ),
    SchemaMigration(
        version=21,
        name="create-machine-identity-credentials",
        statements=(
            _MACHINE_CREDENTIALS_DDL,
            _MACHINE_CREDENTIAL_AUDIT_DDL,
            _MACHINE_CREDENTIAL_IDENTITY_IMMUTABLE_DDL,
            _MACHINE_CREDENTIAL_NO_DELETE_DDL,
            _MACHINE_CREDENTIAL_AUDIT_IMMUTABLE_DDL,
            _MACHINE_CREDENTIAL_AUDIT_NO_DELETE_DDL,
        ),
    ),
    SchemaMigration(
        version=22,
        name="create-channel-command-idempotency",
        statements=(
            _CHANNEL_COMMAND_IDEMPOTENCY_DDL,
            _CHANNEL_COMMAND_IDEMPOTENCY_NO_UPDATE_DDL,
            _CHANNEL_COMMAND_IDEMPOTENCY_NO_DELETE_DDL,
        ),
    ),
    SchemaMigration(
        version=23,
        name="create-size-grid-management-state",
        statements=(
            _SIZE_GRID_DRAFTS_DDL,
            _SIZE_GRID_MANAGED_DDL,
            _SIZE_GRID_OPERATIONS_DDL,
            _SIZE_GRID_LOCAL_IDEMPOTENCY_DDL,
            "CREATE INDEX size_grid_drafts_by_account ON size_grid_drafts(channel_account_key, updated_at)",
            "CREATE INDEX size_grid_operations_by_draft ON size_grid_operations(draft_id, created_at)",
        ),
    ),
    SchemaMigration(
        version=24,
        name="create-intake-deferred-reviews",
        statements=(
            _INTAKE_DEFERRED_REVIEWS_DDL,
            _INTAKE_DEFERRED_REVIEW_IDEMPOTENCY_DDL,
            _INTAKE_DEFERRED_REVIEW_IDEMPOTENCY_IMMUTABLE_DDL,
            _INTAKE_DEFERRED_REVIEW_IDEMPOTENCY_NO_DELETE_DDL,
        ),
    ),
    SchemaMigration(
        version=25,
        name="create-ads-read-snapshots-and-account-grants",
        statements=ADS_READ_MIGRATION,
    ),
    SchemaMigration(
        version=26,
        name="create-inventory-distribution-sync",
        statements=(
            _INVENTORY_DISTRIBUTIONS_DDL,
            _INVENTORY_DISTRIBUTIONS_IDENTITY_IMMUTABLE_DDL,
            _INVENTORY_DISTRIBUTIONS_NO_DELETE_DDL,
            _INVENTORY_DISTRIBUTION_HISTORY_DDL,
            _INVENTORY_DISTRIBUTION_HISTORY_NO_UPDATE_DDL,
            _INVENTORY_DISTRIBUTION_HISTORY_NO_DELETE_DDL,
            _INVENTORY_DISTRIBUTION_IDEMPOTENCY_DDL,
            _INVENTORY_DISTRIBUTION_IDEMPOTENCY_IMMUTABLE_DDL,
            _INVENTORY_DISTRIBUTION_IDEMPOTENCY_NO_DELETE_DDL,
            "CREATE INDEX inventory_distributions_product_recent ON inventory_distributions(product_key, created_at DESC, distribution_id DESC)",
            "CREATE INDEX inventory_distributions_queue ON inventory_distributions(status, created_at, distribution_id)",
        ),
    ),
    SchemaMigration(version=27, name="create-sales-read-index", statements=SALES_MIGRATION),
    SchemaMigration(version=28, name="create-sales-shipment-contents", statements=SALES_PICKING_MIGRATION),
    SchemaMigration(version=29, name="create-sales-resource-snapshots", statements=SALES_ARCHIVE_MIGRATION),
    SchemaMigration(version=30, name="create-sales-inventory-ledger", statements=SALES_INVENTORY_MIGRATION),
    SchemaMigration(version=31, name="create-sales-history-tasks", statements=SALES_HISTORY_MIGRATION),
    SchemaMigration(version=32, name="create-sales-aftersales-archive", statements=SALES_AFTERSALES_MIGRATION),
    SchemaMigration(
        version=33,
        name="create-external-listing-associations",
        statements=(
            """CREATE TABLE external_listing_associations (
                association_id TEXT PRIMARY KEY NOT NULL CHECK(association_id <> ''),
                channel_account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
                external_listing_id TEXT NOT NULL CHECK(external_listing_id <> ''),
                product_key TEXT NOT NULL REFERENCES sku_product_allocations(product_key),
                source_revision_id TEXT NOT NULL,
                mapping_json TEXT NOT NULL CHECK(json_valid(mapping_json) AND json_type(mapping_json)='array'),
                evidence_json TEXT NOT NULL CHECK(json_valid(evidence_json) AND json_type(evidence_json)='object'),
                remote_fingerprint TEXT NOT NULL CHECK(length(remote_fingerprint)=64),
                created_by TEXT NOT NULL CHECK(created_by <> ''),
                created_at TEXT NOT NULL,
                UNIQUE(channel_account_key, external_listing_id),
                FOREIGN KEY(product_key, source_revision_id) REFERENCES product_revisions(product_key, revision_id)
            ) STRICT""",
            "CREATE INDEX idx_external_listing_associations_product ON external_listing_associations(product_key, created_at, association_id)",
            """CREATE TABLE external_listing_association_idempotency (
                actor TEXT NOT NULL CHECK(actor <> ''),
                idempotency_key TEXT NOT NULL CHECK(idempotency_key <> ''),
                request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint)=64),
                association_id TEXT NOT NULL REFERENCES external_listing_associations(association_id),
                created_at TEXT NOT NULL,
                PRIMARY KEY(actor, idempotency_key)
            ) STRICT""",
            """CREATE TRIGGER external_association_listing_no_duplicate
            BEFORE INSERT ON external_listing_associations
            WHEN EXISTS (SELECT 1 FROM channel_listings l WHERE l.channel_account_key=NEW.channel_account_key AND l.external_listing_id=NEW.external_listing_id)
            BEGIN SELECT RAISE(ABORT, 'external listing already belongs to native listing'); END""",
            """CREATE TRIGGER channel_listing_no_association_duplicate
            BEFORE INSERT ON channel_listings
            WHEN NEW.external_listing_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM external_listing_associations a
                WHERE a.channel_account_key=NEW.channel_account_key AND a.external_listing_id=NEW.external_listing_id)
            BEGIN SELECT RAISE(ABORT, 'external listing already belongs to association'); END""",
            """CREATE TRIGGER channel_listing_no_association_duplicate_update
            BEFORE UPDATE OF channel_account_key, external_listing_id ON channel_listings
            WHEN NEW.external_listing_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM external_listing_associations a
                WHERE a.channel_account_key=NEW.channel_account_key AND a.external_listing_id=NEW.external_listing_id)
            BEGIN SELECT RAISE(ABORT, 'external listing already belongs to association'); END""",
        ),
    ),
    SchemaMigration(version=34, name="create-sales-packaging-configurations", statements=SALES_PACKAGING_MIGRATION),
    SchemaMigration(version=35, name="create-channel-packaging-snapshots-prices", statements=PACKAGING_CHANNEL_MIGRATION),
    SchemaMigration(version=36, name="create-packaging-occupancy-and-sales-facts", statements=PACKAGING_INVENTORY_FULL_MIGRATION),
    SchemaMigration(version=37, name="create-fixed-bundle-configurations", statements=FIXED_BUNDLE_CONFIG_MIGRATION),
    SchemaMigration(version=38, name="create-fixed-bundle-channel-snapshots", statements=FIXED_BUNDLE_CHANNEL_MIGRATION),
    SchemaMigration(version=39, name="create-fixed-bundle-send-reservations", statements=FIXED_BUNDLE_OCCUPANCY_MIGRATION),
    SchemaMigration(version=40, name="create-fixed-bundle-sales-facts", statements=FIXED_BUNDLE_SALES_MIGRATION),
    SchemaMigration(version=41, name="enable-fixed-bundle-inventory-adjustments", statements=FIXED_BUNDLE_ADJUSTMENT_MIGRATION),
    SchemaMigration(version=42, name="create-promotions-batch-operations", statements=PROMOTIONS_MIGRATION),
    SchemaMigration(version=43, name="create-direct-channel-stock-plans", statements=DIRECT_STOCK_MIGRATION),
    SchemaMigration(version=44, name="create-costing-rules-and-estimate-history", statements=COSTING_MIGRATION),
    SchemaMigration(version=45, name="create-sales-discount-evidence", statements=SALES_ORIGINS_MIGRATION),
    SchemaMigration(version=46, name="create-published-content-plans", statements=PUBLISHED_CONTENT_MIGRATION),
    SchemaMigration(version=47, name="create-explicit-channel-media-retries", statements=CHANNEL_MEDIA_RETRY_MIGRATION),
    SchemaMigration(version=48, name="create-optional-attribute-tasks", statements=OPTIONAL_ATTRIBUTE_TASKS_MIGRATION),
    SchemaMigration(version=49, name="create-ads-analytics-history-and-refresh", statements=ADS_ANALYTICS_MIGRATION),
    SchemaMigration(
        version=50,
        name="create-channel-publishing-work-drafts",
        statements=(
            """CREATE TABLE channel_plan_drafts (
                draft_id TEXT PRIMARY KEY NOT NULL CHECK(draft_id <> ''),
                owner_actor TEXT NOT NULL CHECK(owner_actor <> ''),
                channel_account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
                product_key TEXT NOT NULL REFERENCES sku_product_allocations(product_key),
                version INTEGER NOT NULL CHECK(version >= 0),
                status TEXT NOT NULL CHECK(status IN ('draft','linked')),
                snapshot_json TEXT NOT NULL CHECK(json_valid(snapshot_json) AND json_type(snapshot_json)='object'),
                plan_id TEXT REFERENCES listing_plans(plan_id),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                CHECK((status='draft' AND plan_id IS NULL) OR (status='linked' AND plan_id IS NOT NULL))
            ) STRICT""",
            """CREATE TABLE channel_plan_draft_idempotency (
                actor TEXT NOT NULL CHECK(actor <> ''),
                idempotency_key TEXT NOT NULL CHECK(idempotency_key <> ''),
                request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint)=64),
                draft_id TEXT NOT NULL REFERENCES channel_plan_drafts(draft_id),
                created_at TEXT NOT NULL,
                PRIMARY KEY(actor, idempotency_key)
            ) STRICT""",
            "CREATE INDEX channel_plan_drafts_owner_recent ON channel_plan_drafts(owner_actor, updated_at DESC, draft_id)",
            """CREATE TRIGGER channel_plan_draft_identity_immutable
            BEFORE UPDATE OF draft_id, owner_actor, channel_account_key, product_key, created_at ON channel_plan_drafts
            BEGIN SELECT RAISE(ABORT, 'channel plan draft identity is immutable'); END""",
            """CREATE TRIGGER channel_plan_draft_no_delete
            BEFORE DELETE ON channel_plan_drafts
            BEGIN SELECT RAISE(ABORT, 'channel plan drafts are retained'); END""",
            """CREATE TRIGGER channel_plan_draft_idempotency_no_update
            BEFORE UPDATE ON channel_plan_draft_idempotency
            BEGIN SELECT RAISE(ABORT, 'channel plan draft idempotency is immutable'); END""",
            """CREATE TRIGGER channel_plan_draft_idempotency_no_delete
            BEFORE DELETE ON channel_plan_draft_idempotency
            BEGIN SELECT RAISE(ABORT, 'channel plan draft idempotency is immutable'); END""",
        ),
    ),
    SchemaMigration(
        version=51,
        name="create-paris-publish-recovery-links",
        statements=(
            """CREATE TABLE channel_publish_recoveries (
                recovery_plan_id TEXT PRIMARY KEY NOT NULL REFERENCES listing_plans(plan_id),
                source_plan_id TEXT NOT NULL REFERENCES listing_plans(plan_id),
                source_submission_ids_json TEXT NOT NULL
                    CHECK(json_valid(source_submission_ids_json)
                          AND json_type(source_submission_ids_json)='array'),
                source_fingerprint TEXT NOT NULL CHECK(length(source_fingerprint)=64
                    AND source_fingerprint NOT GLOB '*[^0-9a-f]*'),
                owner_actor TEXT NOT NULL CHECK(owner_actor <> ''),
                idempotency_key TEXT NOT NULL CHECK(idempotency_key <> ''),
                created_at TEXT NOT NULL,
                confirmation_json TEXT
                    CHECK(confirmation_json IS NULL OR json_valid(confirmation_json)),
                confirmed_at TEXT,
                CHECK(recovery_plan_id <> source_plan_id),
                UNIQUE(owner_actor, idempotency_key)
            ) STRICT""",
            "CREATE INDEX channel_publish_recoveries_source ON channel_publish_recoveries(source_plan_id, created_at, recovery_plan_id)",
            """CREATE TRIGGER channel_publish_recovery_identity_immutable
            BEFORE UPDATE OF recovery_plan_id, source_plan_id, source_submission_ids_json,
                source_fingerprint, owner_actor, idempotency_key, created_at
            ON channel_publish_recoveries
            BEGIN SELECT RAISE(ABORT, 'publish recovery identity is immutable'); END""",
            """CREATE TRIGGER channel_publish_recovery_no_delete
            BEFORE DELETE ON channel_publish_recoveries
            BEGIN SELECT RAISE(ABORT, 'publish recovery links are retained'); END""",
        ),
    ),
    SchemaMigration(version=52, name="create-existing-listing-packaging-bindings", statements=PACKAGING_BINDING_MIGRATION),
    SchemaMigration(version=53, name="create-explicit-fixed-bundle-binding-batches", statements=FIXED_BUNDLE_BINDING_BATCH_MIGRATION),
    SchemaMigration(version=54, name="create-explicit-public-media-references", statements=PUBLIC_MEDIA_REFERENCE_MIGRATION),
    SchemaMigration(version=55, name="create-shared-colour-media", statements=(
        "PRAGMA defer_foreign_keys = ON",
        "DROP TRIGGER hero_versions_hero_source_identity_insert",
        "DROP TRIGGER hero_versions_hero_source_identity_update",
        _MEDIA_MUTATIONS_DDL.replace("CREATE TABLE media_mutations (", "CREATE TABLE media_mutations_shared_new (").replace("'set_binding', 'remove_binding', 'promote'", "'set_binding', 'remove_binding', 'set_group_binding', 'remove_group_binding', 'promote'"),
        "INSERT INTO media_mutations_shared_new SELECT * FROM media_mutations",
        "DROP TABLE media_mutations",
        "ALTER TABLE media_mutations_shared_new RENAME TO media_mutations",
        _MEDIA_MUTATIONS_NO_UPDATE_DDL,
        _MEDIA_MUTATIONS_NO_DELETE_DDL,
        _HERO_VERSIONS_HERO_SOURCE_IDENTITY_INSERT_DDL,
        _HERO_VERSIONS_HERO_SOURCE_IDENTITY_UPDATE_DDL,
        "CREATE TEMP TABLE shared_media_fk_guard (violations INTEGER CHECK (violations = 0))",
        "INSERT INTO shared_media_fk_guard SELECT COUNT(*) FROM pragma_foreign_key_check",
        "DROP TABLE shared_media_fk_guard",
        "PRAGMA defer_foreign_keys = OFF",
        *SHARED_COLOR_MEDIA_MIGRATION,
    )) ,
    SchemaMigration(version=56, name="create-paris-sales-projections", statements=PARIS_SALES_MIGRATION),
    SchemaMigration(version=57, name="create-manual-finance-snapshots", statements=FINANCE_MIGRATION),
    SchemaMigration(version=58, name="project-hero-usage", statements=HERO_USAGE_MIGRATION),
    SchemaMigration(version=59, name="product-performance-history", statements=(
        """CREATE TABLE product_performance_cursor (
          account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
          item TEXT NOT NULL, checked_at TEXT NOT NULL, last_success TEXT,
          started TEXT, family TEXT, PRIMARY KEY(account_key,item)
        ) STRICT""",
        """CREATE TABLE product_performance_days (
          account_key TEXT NOT NULL, item TEXT NOT NULL, day TEXT NOT NULL,
          visits INTEGER CHECK(visits>=0), window_start TEXT, window_end TEXT,
          price INTEGER CHECK(price>=0), stock INTEGER CHECK(stock>=0), observed_at TEXT,
          PRIMARY KEY(account_key,item,day),
          FOREIGN KEY(account_key,item) REFERENCES product_performance_cursor(account_key,item)
        ) STRICT""",
    )),
    SchemaMigration(version=60, name="product-visit-schedule", statements=(
        """CREATE TABLE product_visit_schedule (
          account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
          item TEXT NOT NULL, requested_at TEXT, succeeded_at TEXT,
          failure TEXT, attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts>=0),
          retry_at TEXT, PRIMARY KEY(account_key,item)
        ) STRICT""",
    )),
    SchemaMigration(version=61, name="sales-feedback", statements=FEEDBACK_SQL),
    SchemaMigration(version=62, name="feedback-retries", statements=(
        "ALTER TABLE sales_feedback ADD COLUMN last_error_code TEXT",
        "ALTER TABLE sales_feedback ADD COLUMN retry_not_before TEXT",
        "ALTER TABLE sales_feedback ADD COLUMN failure_count INTEGER NOT NULL DEFAULT 0 CHECK(failure_count>=0)",
        "UPDATE sales_feedback SET failure_count=1,last_error_code='legacy_unknown' WHERE failed=1",
    )),
    SchemaMigration(version=63, name="machine-grants", statements=(
        """CREATE TABLE machine_grants(
            grant_id TEXT PRIMARY KEY, name TEXT NOT NULL, owner TEXT NOT NULL REFERENCES users(username),
            role TEXT NOT NULL CHECK(role IN ('viewer','editor','publisher','admin')),
            scopes_json TEXT NOT NULL, issued REAL NOT NULL, expires REAL NOT NULL CHECK(expires>issued),
            revoked REAL, generation INTEGER NOT NULL DEFAULT 0,
            refresh_hash TEXT NOT NULL UNIQUE CHECK(length(refresh_hash)=64),
            access_hash TEXT, access_start REAL, access_end REAL CHECK(access_end<=expires)
        ) STRICT""",
        """CREATE TABLE machine_refresh_history(
            grant_id TEXT NOT NULL REFERENCES machine_grants(grant_id),
            digest TEXT NOT NULL CHECK(length(digest)=64), PRIMARY KEY(grant_id,digest)
        ) STRICT""",
        """CREATE TABLE machine_grant_events(
            id INTEGER PRIMARY KEY, grant_id TEXT NOT NULL REFERENCES machine_grants(grant_id),
            event TEXT NOT NULL, actor TEXT NOT NULL, reason TEXT NOT NULL, at REAL NOT NULL
        ) STRICT""",
        """CREATE TRIGGER grant_fixed BEFORE UPDATE ON machine_grants
           WHEN OLD.revoked IS NOT NULL OR NEW.grant_id IS NOT OLD.grant_id
             OR NEW.owner IS NOT OLD.owner OR NEW.name IS NOT OLD.name OR NEW.role IS NOT OLD.role
             OR NEW.scopes_json IS NOT OLD.scopes_json OR NEW.expires IS NOT OLD.expires
             OR NEW.issued IS NOT OLD.issued
           BEGIN SELECT RAISE(ABORT,'immutable grant'); END""",
        """CREATE TRIGGER grant_owner_change AFTER UPDATE OF role,enabled ON users
           WHEN NEW.role<>OLD.role OR NEW.enabled<>OLD.enabled
           BEGIN
             INSERT INTO machine_grant_events(grant_id,event,actor,reason,at)
             SELECT grant_id,'owner_change',NEW.updated_by,'授权人角色或状态变更',unixepoch()
             FROM machine_grants WHERE owner=NEW.username AND revoked IS NULL;
             UPDATE machine_grants SET revoked=unixepoch() WHERE owner=NEW.username AND revoked IS NULL;
           END""",
        """CREATE TRIGGER grant_event_fixed BEFORE UPDATE ON machine_grant_events
           BEGIN SELECT RAISE(ABORT,'immutable grant audit'); END""",
        """CREATE TRIGGER grant_event_keep BEFORE DELETE ON machine_grant_events
           BEGIN SELECT RAISE(ABORT,'immutable grant audit'); END""",
    )),
    SchemaMigration(version=64, name="web-grant-requests", statements=(
        """CREATE TABLE web_grant_requests(
            actor TEXT NOT NULL, request_key TEXT NOT NULL, action TEXT NOT NULL,
            grant_id TEXT NOT NULL REFERENCES machine_grants(grant_id) DEFERRABLE INITIALLY DEFERRED,
            PRIMARY KEY(actor,request_key)
        ) STRICT""",
    )),
    SchemaMigration(version=65, name="stock-refresh", statements=STOCK_REFRESH_DDL),
)


def get_migrations() -> tuple[SchemaMigration, ...]:
    """返回注册表（运行时读取，便于测试注入受控迁移集）。"""
    return MIGRATIONS


def current_schema_version() -> int:
    """返回当前软件已知的最高 schema 版本（无迁移时为 0）。"""
    migrations = get_migrations()
    return migrations[-1].version if migrations else 0


def _validate_migration_registry(migrations: Sequence[SchemaMigration]) -> None:
    """注册表必须从版本 1 起连续、无重复、非空；异常 fail-closed。"""
    if not migrations:
        raise ConfigurationError(
            "schema migration registry is empty",
            details={"reason": "registry_empty"},
        )
    versions = [migration.version for migration in migrations]
    if len(set(versions)) != len(versions):
        raise ConfigurationError(
            "schema migration registry contains duplicate versions",
            details={"reason": "registry_duplicate_version"},
        )
    if versions[0] != 1:
        raise ConfigurationError(
            "schema migration registry versions must start at 1",
            details={"reason": "registry_versions_must_start_at_one"},
        )
    if versions != list(range(1, len(versions) + 1)):
        raise ConfigurationError(
            "schema migration registry versions must be contiguous",
            details={"reason": "registry_versions_not_contiguous"},
        )


# ---------------------------------------------------------------- 运行器

_TransactionFactory = Callable[[sqlite3.Connection], AbstractContextManager[None]]


def run_migrations(
    conn: sqlite3.Connection,
    *,
    transaction: _TransactionFactory,
) -> tuple[int, ...]:
    """在给定连接上执行待应用迁移，返回本次新应用的版本元组（幂等、并发安全）。

    并发安全策略：在 IMMEDIATE 写事务内**重新读取并校验**台账后逐版应用，事务外
    只做幂等 bootstrap 与纯内存的注册表校验。两个并发 ``migrate()`` 因此串行化：
    先到者应用并登记，后到者在锁内看到已应用版本后直接成功返回空元组。
    任何 ``sqlite3.Error`` 被转换为不泄漏 SQL/路径的 ``ConfigurationError``
    （保留原因为 ``__cause__`` 供受控日志）。
    """
    migrations = get_migrations()
    _validate_migration_registry(migrations)
    try:
        # bootstrap：台账表幂等创建，不占迁移版本；置于事务外使失败回滚不抹掉台账。
        conn.execute(_SCHEMA_MIGRATIONS_DDL)
    except sqlite3.Error as exc:
        raise ConfigurationError(
            "schema migration failed",
            details={"reason": "migration_failed"},
        ) from exc

    by_version: dict[int, SchemaMigration] = {m.version: m for m in migrations}
    newly_applied: list[int] = []
    try:
        with transaction(conn):
            rows = conn.execute(
                "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
            ).fetchall()
            applied: dict[int, tuple[str, str]] = {}
            for row in rows:
                applied[int(row[0])] = (str(row[1]), str(row[2]))

            unknown = sorted(set(applied) - set(by_version))
            if unknown:
                raise ConfigurationError(
                    "database schema was migrated by a version this software does not support",
                    details={"reason": "unknown_schema_version", "version": unknown[0]},
                )

            versions = sorted(applied)
            if versions != list(range(1, len(versions) + 1)):
                raise ConfigurationError(
                    "schema migration ledger is missing intermediate versions",
                    details={"reason": "migration_gap"},
                )

            for version, (name, checksum) in applied.items():
                registered = by_version[version]
                if registered.name != name or registered.checksum != checksum:
                    raise ConfigurationError(
                        "applied schema migration no longer matches this software",
                        details={"reason": "checksum_drift", "version": version},
                    )

            for migration in migrations:
                if migration.version in applied:
                    continue
                for statement in migration.statements:
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, checksum, applied_at)"
                    " VALUES (?, ?, ?, ?)",
                    (
                        migration.version,
                        migration.name,
                        migration.checksum,
                        encode_datetime(utc_now()),
                    ),
                )
                newly_applied.append(migration.version)
        return tuple(newly_applied)
    except sqlite3.Error as exc:
        raise ConfigurationError(
            "schema migration failed",
            details={"reason": "migration_failed"},
        ) from exc
