"""SQLite 基础设施（S1-02）。

范围（S1-01 已冻结合同的 SQLite 侧落地，见实施计划 §4.1 S1-02）：

- ``SQLiteDatabase``：显式路径的连接 factory、``BEGIN IMMEDIATE`` 事务助手、
  版本化迁移（``migrate()``）与只读完整性检查。
- ``SQLiteMutationJournalRepository`` / ``SQLiteRevisionMetadataRepository``：
  S1-01 ``application.contracts.repositories`` 两个 Port 的实现。
- ``SQLiteMutationUnitOfWork``（S1-04C2C + S1-04D0B）：migration 3 immutable ``mutation_intents``
  之上的单一 SQLite 实现，同时满足 S1-04C2A ``MutationIntentRepository``（只读
  ``get``）与 ``MutationUnitOfWork``（``create_pending`` / ``finalize_success``）
  以及 S1-04D0A ``MutationRecoveryUnitOfWork``（``resume_success``）三个 runtime
  Protocol；每个写边界各自在同一 ``SQLiteDatabase.transaction`` 内原子完成
  （pending intent+journal 单事务；Revision metadata + 完成 Audit + journal
  pending→completed 单事务；恢复补齐 metadata/audit + pending→completed 单事务），
  损坏/篡改行 fail-closed。
- ``SQLiteSkuRegistryRepository``（S2-02C）：migration 4 ``create-sku-registry`` 三张表
  之上的 ``application.product.SkuRegistryPort`` 实现；首次分配在单个
  ``SQLiteDatabase.transaction``（BEGIN IMMEDIATE）内完成（未分配检查 + 品类计数器
  原子递增 + allocation/assignments 插入，任一步失败整体回滚、不留空号），构造依赖
  注入 clock 与 write_guard；读取为无写事务只读查询。SKU 分配逻辑已提取为同连接/同
  事务可复用内部函数（``sku_repository`` 模块级），供 Product Apply 原子 finalize /
  resume 复用。
- ``SQLiteMutationUnitOfWork`` Product Apply 扩展（S2-04C2，migration 5
  ``product_apply_intents``）：``create_product_pending``（intent + pending journal +
  Product Apply SKU intent 同一事务原子写入）、``finalize_product_success``
  （product_number + 全量 SKU + Revision metadata + 完成 Audit + journal
  pending→completed 同一事务；普通 finalize 不得完成带 SKU intent 的记录）、
  ``resume_success`` 识别 Product Apply intent（同一恢复事务补齐 SKU/metadata/audit/
  completed）；另提供只读 ``SQLiteProductApplyIntentRepository``（按 mutation_id
  canonical 解码回 ``SkuAllocationRequest``）。
- ``SQLiteMutationUnitOfWork`` 初始 Hero intent 扩展（S3-03D1B2，migration 8
  ``create-initial-hero-versions``）：``create_product_pending`` 可选携带
  ``InitialHeroVersionIntent``（与 intent/journal/SKU intent 同一 pending 事务保存
  canonical Hero intent；None 保持既有普通 Product Apply / V1 迁移行为，零 Hero
  业务行）；``finalize_product_success`` 与 Product Apply 分支的 ``resume_success``
  在既有同一事务内从持久 ``MutationIntent.actor`` 与显式 ``completed_at`` 创建或
  严格核对 READY 初始 Hero Version（每活动 Variant 恰一条 ``sort_order=0`` 绑定，
  与持久 SKU request 的 Variant 集合一致；既有行只允许逐字段完全一致重放，缺失/
  多余/损坏/漂移 fail-closed，不覆盖）；只读
  ``SQLiteProductApplyIntentRepository`` 同时满足
  ``ProductApplyHeroIntentRepository``（``get_hero_intent`` 严格读取，损坏/非
  canonical/缺失配对关系 fail-closed）。
- ``SQLiteMigrationEvidenceRepository``（S2-04C3A，migration 6
  ``create-product-v1-migration-evidence``）：``application.migration.product_v1``
  ``MigrationEvidenceRepository`` Port 的实现——``create_run(run, items)`` 单事务
  建档 + 同 intent 幂等重放、``get_run`` / ``list_items``、逐商品与 run 的受控
  pending → completed / needs_review 转换（终态同内容重放幂等、异内容/反向稳定
  冲突），损坏/非 canonical 行 fail-closed。
- ``SQLiteIntakeSessionRepository``（S3-03B，migration 7 ``create-intake-sessions``）：
  ``application.intake.IntakeSessionRepository`` Protocol 的实现——单行 canonical
  JSON（``codec.encode_session`` 产物存 ``canonical_document``），只派生
  session_id/version/mutation_id 列；``create`` 只接受 version 0 DRAFT（重复
  session_id 稳定冲突），``save`` 在单个 ``SQLiteDatabase.transaction``
  （BEGIN IMMEDIATE）内线性 CAS（存储版本 == expected_version 且 session.version
  == expected_version+1 才原子 +1；冲突/跳版本/回退/缺失全部零写入），
  ``get_by_mutation_id`` APPLYING 即命中；列 ↔ 文档交叉复核，损坏/非 canonical
  行 fail-closed（ConfigurationError，不回显内容）。
- ``SQLiteInventoryLedgerRepository``（S5-01B，migration 11
  ``create-inventory-ledger-and-purchase-cost``）：``application.inventory``
  ``InventoryLedgerRepository`` Protocol 的实现——在 ``inventory_operations`` /
  ``inventory_movements`` / ``inventory_balances`` 之上实现 SKU 流水（**权威事实**）
  与余额缓存（**可重算缓存**）的读写：三类原子提交（adjustment/stocktake/reclassify）
  各自在单个 ``SQLiteDatabase.transaction``（BEGIN IMMEDIATE）内「operation 身份行
  + 全部流水追加 + revision CAS 余额更新」，全有或全无；重放按 operation_id +
  idempotency_key + 稳定请求指纹返回既有结果，内容漂移/幂等键占用返回稳定冲突；
  读回逐字段复核（余额必须与最新流水一致、revision 必须等于该 SKU 流水数、流水
  必须与其 operation 身份一致），损坏/篡改/未知枚举 fail-closed。SKU 开户由
  migration 11 为存量 sku_assignments backfill + ``AFTER INSERT`` trigger 在未来
  SKU Apply 的同一事务自动完成（INITIAL=0）。
- ``SQLitePurchaseCostRepository``（S5-01B，migration 11）：
  ``application.inventory`` ``PurchaseCostRepository`` Protocol 的实现——追加式
  ``purchase_cost_records``（行含 ``set_as_current`` 标记一律不可变、无行级 current
  约束）；``append`` 同 cost_record_id 同内容幂等、异内容冲突；``current`` 取全部
  显式标记行中按 ``(created_at DESC, cost_record_id DESC)`` 最新的记录，无标记返回
  None（绝不返回 0）；``list`` 同序返回完整历史；读回逐字段严格解码，损坏/篡改
  fail-closed。
- ``SQLiteChannelAllocationRepository``（S5-02B，migration 12
  ``create-channel-allocations-and-reallocation``）：``application.inventory.allocation``
  ``ChannelAllocationRepository`` Protocol 的实现——在 ``channel_allocations``（当前
  占用行缓存，带指向不可变历史的 writer 指针）+ ``occupancy_change_history``（追加式
  (change_id, status) 快照：operation 身份/数量差/结果行快照/64 位指纹）之上实现
  读取与 ``commit_change``；每次提交在单个 ``SQLiteDatabase.transaction``
  （BEGIN IMMEDIATE）内「历史追加或幂等重放 + 占用行缓存同步」；以冻结纯函数
  按存储基行确定性推导结果行并与调用方 ``resulting`` 比对（陈旧基行/取消或普通
  释放删减 UNKNOWN/丢更新一律稳定 ``ConflictError``）；不超分配乐观 CAS（on_hand
  来自 migration 11 ``inventory_balances`` 严格读 + SKU 全部渠道行合计，并发竞争
  最后库存时最多一个成功）。读回逐行复核 writer 指向的历史快照一致，损坏/篡改/
  未知枚举/负数量 fail-closed（``corrupt_stored_record``）。
- ``SQLiteReallocationRepository``（S5-02B）：重分配计划持久化——计划静态内容
  （operation/sku/有序步骤）建档后不可变；每次推进（中性状态推进或步骤结果/对账）
  在同一事务内「追加 (plan_id, status, step_index) 推进历史 + 更新计划缓存 + 同步
  步骤渠道占用行」，以冻结纯函数（``record_reallocation_step_outcome`` /
  ``reconcile_reallocation_step``）按存储态重算并与调用方计划比对；断点恢复从已
  提交状态继续，不重复已确认步骤，减量 FAILED/UNKNOWN 后不执行增量；终态不可再
  推进。读侧复核缓存与最新推进历史一致、步骤有序、静态指纹一致，损坏 fail-closed。
- ``SQLiteReconciliationRepository``（S5-02B）：``ReconciliationRepository`` Protocol
  的实现——``reconcile_evidence`` 纯追加式；同 ``reconcile_id`` 同内容重放幂等、
  异内容稳定 ``ConflictError``；``list`` 按 occurred_at/reconcile_id 升序返回。
- ``SQLiteReallocationStore``（S5-02C，migration 12）：
  ``application.inventory.allocation_service.ReallocationStore`` Protocol 的统一
  SQLite 实现（Web/CLI/Worker 重分配编排的**唯一存储写面**）——九个方法各自在单
  个 ``SQLiteDatabase.transaction``（BEGIN IMMEDIATE）内原子更新所需计划（追加
  reallocation_plan_history + 更新缓存）、步骤命令（追加 occupancy_change_history）
  与占用行（channel_allocations，plan-writer 指向推进历史）；直接复用
  ``allocation_repository`` 模块级 helper（严格读、指纹、不超分配乐观 CAS），不
  实例化任何自提交 Repository，无半状态。计划按 (plan_id, operation_id/内容) 幂等、
  命令按 (change_id, status)+指纹幂等；身份/内容漂移与并发陈旧基行稳定
  ``ConflictError``；增方向结果经乐观 CAS 复核总库存（越界 ``would_over_allocate``）；
  UNKNOWN 只能经显式 reconcile 离开、FAILED/终态不再推进，冻结语义保持。discard_plan
  先执行冻结守卫（只丢弃未启动且无命令的计划；缺失幂等；已启动/终止拒绝），再在单
  事务内按 FK 安全顺序删除计划行；当前 schema（迁移 12 三张 plan 表均无条件
  append-only trigger）对**已持久化**计划的删除被数据库拒绝 → 稳定
  ``ConfigurationError``（``plan_records_immutable``，fail-closed，不假装成功），
  删除逻辑待 guarded-delete 迁移放开后即真实生效。读回逐行复核 writer 历史/缓存/
  静态指纹一致，损坏/篡改/未知 token/负数量 fail-closed
  （``corrupt_stored_record``）。
- ``SQLiteChannelAccountRepository`` / ``SQLiteChannelPriceRepository`` /
  ``SQLiteListingPlanRepository`` / ``SQLiteChannelListingRepository`` /
  ``SQLiteSubmissionRepository`` / ``SQLiteChannelJobRepository`` /
  ``SQLiteObservedSnapshotRepository``（S6-04A，migration 13
  ``create-channel-account-listing-submission-storage``）：S6-01 冻结渠道纯合同
  的 SQLite 持久化。多 Channel Account 无 tenant_id、只存 ``credential_ref`` 不透明
  引用（不存真实 secret）；CLP 售价/Plan 快照/Attempt 为追加式不可变历史（Plan 确认
  即冻结 payload+hash，之后只落新快照，无覆盖入口）；FK 链保持
  Product→Revision→Plan→Member→Listing→Submission→Attempt 追溯（外部删除重发 =
  新 listing_key + supersedes 自外键）；Submission 冻结 payload/身份列由 trigger 锁定；
  Job claim/finish/cancel 原子 CAS + 租约列 + 过期恢复（同 SKU 未过期 running 即拒绝
  领取，渠道 IO 不进事务）；Observed Snapshot 每 Listing 一行只以更新 observed_at
  覆盖（查询失败不删旧快照）。读回逐字段严格解码 + 冻结 DTO 构造器复核，损坏/
  篡改 fail-closed（``corrupt_stored_record``）。
- ``SQLiteHeroVersionRepository``（S4-01c，migration 8 ``create-initial-hero-versions``）：
  ``application.media.repository.HeroVersionRepository`` Protocol 的实现——把 S4-01b
  纯状态机安全接入既有 ``hero_versions``/``hero_version_bindings`` 表：确定性读取
  （``get`` / 按 product_key 的 ``list``，绑定按领域 canonical variant_id 序、list 按
  created_at + hero_version_id 序）；``create_draft`` 要求 DRAFT + 显式已存在来源
  ``source_mutation_id``（版本行与全部绑定同一事务；ID/名称/来源占用冲突 fail-closed，
  同内容重放不伪装新建成功）；CAS ``save(previous, current)`` 先在同一事务内逐字段
  核对数据库快照与 previous 完全一致，只允许 DRAFT->DRAFT / DRAFT->READY /
  READY->ARCHIVED 单向写入（终态不改名/改绑定，并发/旧快照稳定 conflict，
  不 last-write-wins）；CAS ``delete_draft(previous)`` 只删精确一致的 DRAFT（先删绑定
  再删版本行）。损坏行/坏状态/坏时间/重复绑定/非法 sha/name 一律 fail-closed
  （ConfigurationError ``corrupt_stored_record``），不解析 SQLite 异常正文，不回显
  动态名称/ID/SHA/时间。
- ``SQLiteUserRepository``（S7-01，migration 14 ``create-user-accounts``）：
  ``application.system.users`` ``UserRepository`` Protocol 的实现——平台**用户权威
  存储**：只保存非敏感身份事实（username/四角色/enabled/创建与更新时间元数据，无
  密码/hash/token/密钥列）；写操作（add/update/disable）各自在单个
  ``SQLiteDatabase.transaction``（BEGIN IMMEDIATE）内原子完成（重复 add → 稳定
  ConflictError、目标缺失 → NotFoundError、无实际变化幂等 no-op、IntegrityError
  防御路径确定性分类、不解析 SQLite 正文）；get/list 确定性只读；``resolve(actor)``
  满足 Web ``UserAccessResolver``——存在且 enabled 的合法用户返回 Role，未知/禁用/
  非法 actor 返回 None（fail-closed），损坏行抛 ConfigurationError
  （``corrupt_stored_record``）。
- ``SQLiteUserTransaction``（S7-01a6a，migration 14 ``users`` 表之上）：
  ``application.system.user_management`` ``UserTransaction`` Protocol 的实现——
  供跨 users.caddy 协调的用户变更可恢复事务使用的**显式 begin/commit/rollback**
  用户事务（与 ``SQLiteUserRepository`` 读-改-写语义一致：重复 add/NotFound/幂等
  no-op/``stale_updated_at``，不解析 SQLite 正文）；``begin()`` 单连接
  BEGIN IMMEDIATE，此后 add/update/disable 在同一未提交事务内执行，协调方在外部
  Caddy validate/reload 成功前**不得 commit**；``commit()`` 失败抛稳定 storage
  错误并关闭连接（绝不留下已提交的半变更），``rollback()`` 真实回滚（协调方禁止
  用 DELETE 补偿新用户），提交/回滚后事务结束；未 begin 时任何操作 →
  InvalidStateError（``user_transaction_not_active``）。
- ``SQLiteChannelMediaUploadRepository``（S7-01g3，migration 16
  ``create-channel-media-uploads``）：``application.channel.media_preparation``
  （S7-01g2 冻结）``ChannelMediaUploadRepository`` Protocol 的实现——单张 STRICT
  ``channel_media_uploads`` 表以 ``(channel_account_key, sha256)`` UNIQUE 唯一承载
  账号级上传记录（PENDING/READY/FAILED/UNKNOWN）；``claim`` 在单个 IMMEDIATE
  事务内先读后写（不存在 → 创建 PENDING；同内容 PENDING/READY 幂等复用；内容漂移
  稳定 ConflictError；FAILED/UNKNOWN 禁止自动重试），``settle`` 同一事务内
  pending → ready/failed/unknown CAS（等内容终态零写入幂等、漂移 fail-closed），
  ``find_ready`` 只返回 READY；状态/跨字段不变量由 DB CHECK + trigger 与冻结 DTO
  双重约束（pending-only insert、无 delete、终态不可改写防线），损坏/篡改/并发
  竞争 fail-closed（ConfigurationError ``corrupt_stored_record``/``storage_failure``、
  ConflictError，不回显 SQL/路径/值）；不提供 update/delete/重试/重置 UNKNOWN 接口。

本模块只使用 Python 标准库 ``sqlite3``；不提前实现 Files（S1-03）、Mutation 执行器
（S1-04C/D）、恢复服务（S1-04D）或任何尚未冻结的 V2 领域表。
"""

from __future__ import annotations

from .database import (
    ForeignKeyViolation,
    IntegrityIssue,
    SQLiteDatabase,
)
from .migrations import (
    SchemaMigration,
    current_schema_version,
    get_migrations,
)
from .mutation_uow import (
    SQLiteMutationUnitOfWork,
    SQLiteProductApplyIntentRepository,
)
from .migration_repository import SQLiteMigrationEvidenceRepository
from .intake_repository import SQLiteIntakeSessionRepository
from .hero_repository import SQLiteHeroVersionRepository
from .inventory_repository import SQLiteInventoryLedgerRepository
from .inventory_cost_repository import SQLitePurchaseCostRepository
from .allocation_repository import (
    SQLiteChannelAllocationRepository,
    SQLiteReallocationRepository,
    SQLiteReconciliationRepository,
)
from .reallocation_store import SQLiteReallocationStore
from .channel_repository import (
    SQLiteChannelAccountRepository,
    SQLiteChannelJobRepository,
    SQLiteChannelListingRepository,
    SQLiteChannelPriceRepository,
    SQLiteChannelStore,
    SQLiteListingPlanRepository,
    SQLiteObservedSnapshotRepository,
    SQLiteSubmissionRepository,
)
from .repositories import (
    SQLiteMutationJournalRepository,
    SQLiteRevisionMetadataRepository,
)
# S7 商品库修复：product_revisions 之上的活动 Revision 只读查询（商品目录页面）。
from .product_catalog_repository import SQLiteProductCatalogRepository
from .sku_repository import SQLiteSkuRegistryRepository
from .user_repository import SQLiteUserRepository
from .user_transaction import SQLiteUserTransaction
from .channel_media_repository import SQLiteChannelMediaUploadRepository

__all__ = [
    "SQLiteDatabase",
    "SQLiteMutationJournalRepository",
    "SQLiteRevisionMetadataRepository",
    "SQLiteProductCatalogRepository",
    "SQLiteMutationUnitOfWork",
    "SQLiteProductApplyIntentRepository",
    "SQLiteMigrationEvidenceRepository",
    "SQLiteIntakeSessionRepository",
    "SQLiteHeroVersionRepository",
    "SQLiteInventoryLedgerRepository",
    "SQLitePurchaseCostRepository",
    "SQLiteChannelAllocationRepository",
    "SQLiteReallocationRepository",
    "SQLiteReconciliationRepository",
    "SQLiteReallocationStore",
    "SQLiteSkuRegistryRepository",
    "SQLiteUserRepository",
    "SQLiteUserTransaction",
    "SQLiteChannelMediaUploadRepository",
    "SQLiteChannelAccountRepository",
    "SQLiteChannelPriceRepository",
    "SQLiteListingPlanRepository",
    "SQLiteChannelListingRepository",
    "SQLiteSubmissionRepository",
    "SQLiteChannelJobRepository",
    "SQLiteObservedSnapshotRepository",
    "SQLiteChannelStore",
    "SchemaMigration",
    "IntegrityIssue",
    "ForeignKeyViolation",
    "get_migrations",
    "current_schema_version",
]
