"""S2-04C3B 目标 guard 与引导（infrastructure/migration/product_v1/target_guard.py）。

对调用方显式提供的目标数据根（``DataPaths`` + ``SQLiteDatabase``，都是只读使用）
做 **fail-closed 只读检查**，把「新空目标」与「同一 run 受控续跑」区分开；任何
其它形态都在**任何写入前**拒绝——离线迁移的实际写许可只能由 guard 证明。

判定（``MigrationTargetSqliteFilesGuard.inspect(expectation)``）：

- ``NEW_EMPTY``：目标根不存在/空目录，布局已初始化但除 ``schema_migrations``
  与**默认** system state（无行或 maintenance_read_only 默认行）外没有任何
  migration evidence、mutation/intent/product_apply_intent、Revision metadata、
  SKU、audit、权威/暂存 Revision 或 media Blob；**尚未迁移的空 SQLite 文件
  （无任何表）同样视为 NEW_EMPTY**（bootstrap 中断可产生，幂等引导收敛）；
  布局中没有未知文件/目录/symlink。``staging`` 只允许 ``initialize()`` 能产生
  的受管组合（空 / 仅 ``revisions`` / ``revisions`` + 空 ``intake``，均真实目录）；
  ``staging/intake`` 是 Stage 3 交互入库会话暂存根，对离线迁移目标必须为空。
- ``MATCHING_RUN``：目标只含**一个** run，且与 ``expectation`` 的 immutable
  intent（run_id、三个整树指纹、product_count）与全部逐商品 intent
  （product_key、source/conversion 哈希、mutation/revision 身份）**时间无关地**
  完全一致；数据库其它行、权威/暂存 Revision、media Blob、staging 全部属于该
  run 的期望集合（SKU 归属按 ``product_key → product_id`` 精确配对校验；
  migration 11 SKU 开户台账三表只允许每个 run assignment 恰一组自动开户行，
  逐字段冻结）。migration 9/10 媒体表语义由 ``expectation.gallery_seed_required``
  **显式决定**（S7-04i；guard 绝不根据表是否为空猜测）：

  - ``gallery_seed_required=True``（正式 maintenance composition 注入
    Gallery）：``media_mutations`` 始终零行；``media_asset_facts`` /
    ``product_gallery_assets`` 只接受本 run Gallery seed（S7-04f）派生行——
    每条关联 ``(product_key, sha256)`` 必须属于 expectation 对应商品的
    ``media_blob_sha256`` 且引用存在的事实，每个事实必须被合法关联引用，
    pending/needs_review 商品允许崩溃恢复的合法子集；**completed** 商品的关联
    必须精确覆盖其期望媒体 SHA 集，缺覆盖/全空一律 fail-closed（seed-less 旧
    目标应重新迁移，见 ``_require_matching_media_rows``）；
  - ``gallery_seed_required=False``（未注入 Gallery 的测试/旧可选 service）：
    三张媒体表必须**全空**（media_mutations 由离线迁移 run 永不写；无 Gallery
    seed 即 media_asset_facts / product_gallery_assets 也无派生行），completed
    目标可幂等复跑，任何媒体行 fail-closed（见 ``_require_empty_media_rows``）。

  migration 8 初始主图三表语义由 ``expectation.hero_seed_required`` **显式决定**
  （S7-04k；guard 绝不根据表是否为空猜测）：

  - ``hero_seed_required=True``（开启初始主图 seed 的执行器，默认 maintenance
    composition）：允许并**精确验证**本 run 的 Hero 三表派生行——每张表只接受
    ``ExpectedProductApply.initial_hero_version`` 描述的 intent/READY
    Version/binding 行；状态与逐商品 journal 生命周期一致（pending journal =
    恰一条匹配 intent、无 Version；completed journal = intent + 恰一条 READY
    Version + 全部绑定，created_at/updated_at == journal completed_at；无
    journal = 零行）；任何额外、跨商品、错误来源、非 ready、名称/SHA/variant/
    时间漂移 → fail-closed（见 ``_require_matching_hero_rows``）；
  - ``hero_seed_required=False``（默认；测试/旧可选 service）：三表必须**全空**
    （completed 目标可幂等复跑；任何 Hero 行 fail-closed，见
    ``_require_no_hero_rows``）。

  ``staging/intake`` 同样只允许为空（不得与交互入库运行态混用）。
  ``gallery_seed_required`` / ``hero_seed_required`` 只表达**当前执行器**的目标
  归属合同，不进入 run identity/evidence/业务指纹：同一 run_id 由注入/未注入
  两种执行器产生时，guard 按各自期望严格放行本方派生形态，互相不能误放行。
  NEW_EMPTY 对 Hero/Gallery 三表一律要求全空（无 run 即无派生行）。

拒绝（稳定 ``CommerceOpsError``，details.reason 区分；公开错误不含路径/正文）：

- 布局含未知条目/symlink/未知 blob（不在期望集合）/未知 staging/权威 Revision
  未知 key/rid、db 目录未知文件 → ``unknown_target_content``。
- 数据库含未知表、schema 版本与当前注册表不一致、business 行不属于该 run 的
  mutation/revision/product/media/audit 集合 → ``unknown_target_content`` /
  ``schema_mismatch`` / ``unknown_rows``。
- migration 9/10 媒体表（``media_asset_facts`` / ``product_gallery_assets`` /
  ``media_mutations``）：NEW_EMPTY 必须三表零行（无 run 即无 Gallery seed）。
  MATCHING_RUN 按 ``expectation.gallery_seed_required`` 显式分流（不猜测）：
  true → 只接受 run Gallery seed 派生行——不属于 run 的 Gallery 关联/额外或
  dangling 事实、``media_mutations`` 行、completed 商品缺覆盖 → ``unknown_rows``
  （关联缺全局事实的孤儿行 → ``corrupt_target``）；false → 三表必须全空，任何
  媒体行 → ``unknown_rows``。
- migration 11-13 运营域行（库存/成本/再分配/占用/渠道运营表；含 SKU 开户台账
  的缺失、额外、重复或字段漂移）与 migration 16 账号级渠道媒体上传运行态
  （``channel_media_uploads``）→ ``unknown_target_content``；migration 14
  平台用户账号域（``users``）任意行、migration 17 写入授权运行态
  （``write_authorization``，enable-writes 活动授权记录）任何行同样 →
  ``unknown_target_content``（空表均作为受管结构接受）。
- run 存在但 identity/items 与期望不一致、存在多个 run → ``run_identity_conflict``
  / ``run_items_conflict`` / ``multiple_runs``。
- 损坏状态（行解码/证据 decode 失败、blob 内容与名字不符、残缺 staging/权威
  目录）→ ``corrupt_target``。

``MigrationTargetBootstrapperImpl``：**锁外写入的唯一例外（bootstrap 例外）**。
冻结合同要求所有目标写持全局锁，但锁文件位于 db 目录内，从未初始化目标上无法
先取锁——因此把**纯受管布局/schema 引导**定义为唯一例外：只写空目录与 schema
（零业务/evidence/media 写）、幂等、可重复收敛（含半初始化/并发打断）；真正写
许可仍由 guard 在**锁内二次复核**（服务在锁内再次 inspect + 维护只读复核）后
才允许 evidence/media/mutation 写入。

安全纪律：本模块所有检查只用 ``lstat``（不跟随符号链接）、只读 SQLite
（``mode=ro``，不创建文件）、不修改源/目标；媒体 blob 内容校验经
``O_NOFOLLOW + fstat 常规文件 + fd 内容读取``（拒绝 lstat/open 竞态下的
symlink/替换）；公开错误不携带路径/JSON 正文/异常 repr。本模块只依赖标准库 +
既有 Application 合同/Service 期望类型 + 同一 infrastructure 的既有 Repository
只读解码。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from typing import Final
from urllib.parse import quote

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.migration.product_v1.apply_service import (
    ExpectedProductApply,
    TargetExpectation,
    TargetInspection,
    TargetVerdict,
)
from commerce_ops.application.migration.product_v1.run_evidence import (
    MigrationProductEvidence,
    MigrationRunIntent,
)
from commerce_ops.application.product.hero import (
    HeroVersionBinding,
    InitialHeroVersionIntent,
    derive_hero_version_name_key,
    encode_initial_hero_version_intent,
)
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.migration_repository import (
    SQLiteMigrationEvidenceRepository,
)

# ---------------------------------------------------------------------------
# 稳定 reason token（新增须 Codex 审核）
# ---------------------------------------------------------------------------

R_UNKNOWN_TARGET_CONTENT = "unknown_target_content"
R_UNKNOWN_ROWS = "unknown_rows"
R_SCHEMA_MISMATCH = "schema_mismatch"
R_RUN_IDENTITY_CONFLICT = "run_identity_conflict"
R_RUN_ITEMS_CONFLICT = "run_items_conflict"
R_MULTIPLE_RUNS = "multiple_runs"
R_CORRUPT_TARGET = "corrupt_target"
R_TARGET_SYMLINK = "target_symlink"
R_NOT_DIRECTORY = "not_a_directory"
R_INVALID_TYPE = "invalid_type"
R_MISSING_DATABASE = "missing_database"
R_TARGET_ROOT_MISMATCH = "target_root_mismatch"
R_DATABASE_PATH_MISMATCH = "database_path_mismatch"

#: 受管顶层目录名（相对 data root）。
_ROOT_DIRS: Final[frozenset[str]] = frozenset({"db", "revisions", "media-blobs", "staging"})

#: db 目录允许条目（SQLite 文件 + 约定全局写锁文件）。
_DB_FILES: Final[frozenset[str]] = frozenset({"commerce-ops.sqlite3", "commerce-ops.sqlite3.lock"})

#: 权威 Revision 目录允许文件。
_REVISION_FILES: Final[frozenset[str]] = frozenset({"product.json", "media-manifest.json"})

#: staging 内容目录允许文件。
_STAGING_FILES: Final[frozenset[str]] = frozenset(
    {"artifact.json", "product.json", "media-manifest.json"}
)

#: staging 顶层合法的受管名称组合：``DataPaths.initialize()`` 固定创建
#: ``revisions`` 与 ``intake``（后者为 Stage 3 交互入库会话暂存根）；中断/
#: 完整推进只可能留下空 staging、仅 ``revisions``、或 ``revisions`` + ``intake``
#: 三种形状。“仅 intake” 不可能是受管引导产物，与其它未知条目一样 fail-closed。
_ALLOWED_STAGING_NAME_SETS: Final[frozenset[frozenset[str]]] = frozenset(
    {frozenset(), frozenset({"revisions"}), frozenset({"revisions", "intake"})}
)

#: schema_migrations 之外的期望业务表（迁移 1..17 完整固定词表，与当前权威
#: migration 结果精确一致）：migration 7 的 ``intake_sessions``、migration 8
#: 的三张初始主图表（``product_initial_hero_intents`` / ``hero_versions`` /
#: ``hero_version_bindings``）、migration 9/10 的三张媒体表
#: （``media_asset_facts`` / ``product_gallery_assets`` /
#: ``media_mutations``；NEW_EMPTY 三表零行；MATCHING_RUN 按
#: ``expectation.gallery_seed_required`` 显式分流——true 只接受 run Gallery seed
#: 派生行（见 ``_MEDIA_INTERACTIVE_TABLES`` / ``_require_matching_media_rows``），
#: false 三表必须全空（见 ``_require_empty_media_rows``））、migration 11-13 新增的
#: S5 库存/成本/分配与 S6 渠道运营业务域表、migration 16 新增的账号级渠道
#: 媒体上传记录（``channel_media_uploads``，S7-01g）见
#: ``_OPERATIONAL_DOMAIN_TABLES``；migration 14 新增的平台用户账号域
#: ``users`` 见 ``_ACCOUNT_DOMAIN_TABLES``；migration 17 新增的写入授权运行态
#: （``write_authorization``，S7-05A enable-writes）见
#: ``_AUTHORIZATION_DOMAIN_TABLES``。后续已注册 migration 的所有新表也纳入精确
#: 表集；除 migration 20 的固定分类种子外，离线 migration 不写这些新业务域。
#: 它们都可被当前软件识别为合法 schema 表，但不得与离线迁移目标混用（行级
#: 拒绝 reason 见各检查：Intake/Hero/交互运行态表零行 → unknown_rows；媒体三表
#: 按 ``expectation.gallery_seed_required`` 分流（true：run Gallery seed 派生行，
#: unknown_rows/corrupt_target 语义见 ``_require_matching_media_rows``；false：
#: 三表全空，任何行 unknown_rows，见 ``_require_empty_media_rows``）；运营域表零行/归属性 →
#: unknown_target_content——SKU 开户台账行在 MATCHING_RUN 允许 run 自行派生的
#: 部分，其余运营域表两形态均必须零行）。
# 当前已登记的 55–65 版本新增表。仅接受空表，两个离线迁移分支均不拥有这些行。
_LATER_OPERATIONAL_TABLES: Final[tuple[str, ...]] = (
    "hero_color_media_bindings", "paris_sales_suborders", "paris_sales_sync_state",
    "finance_sync_jobs", "finance_month_snapshots", "finance_month_current",
    "hero_usage_plans", "product_performance_cursor", "product_performance_days",
    "product_visit_schedule", "sales_feedback", "machine_grants", "machine_grant_events",
    "machine_refresh_history", "web_grant_requests", "stock_refresh", "stock_cooldown",
    "stock_budget", "stock_requests", "stock_readback",
)

_EXPECTED_TABLES: Final[frozenset[str]] = frozenset(
    {
        *_LATER_OPERATIONAL_TABLES,
        "schema_migrations",
        "mutation_journal",
        "product_revisions",
        "audit_events",
        "system_state",
        "mutation_intents",
        "sku_counters",
        "sku_product_allocations",
        "sku_assignments",
        "product_apply_intents",
        "product_structure_intents",
        "migration_run_intents",
        "migration_product_evidence",
        "intake_sessions",
        "product_initial_hero_intents",
        "hero_versions",
        "hero_version_bindings",
        "media_asset_facts",
        "product_gallery_assets",
        "media_mutations",
        # ---- migration 11/12/13 新增业务域表（S5 库存/成本、S6 渠道运营）----
        "inventory_balances",
        "inventory_movements",
        "inventory_operations",
        "purchase_cost_records",
        "reconcile_evidence",
        "reallocation_plans",
        "reallocation_plan_steps",
        "reallocation_plan_history",
        "occupancy_change_history",
        "channel_accounts",
        "channel_allocations",
        "channel_price_records",
        "channel_listings",
        "channel_listing_members",
        "channel_observed_snapshots",
        "listing_plans",
        "listing_plan_members",
        "listing_plan_snapshots",
        "submissions",
        "submission_attempts",
        "channel_jobs",
        # ---- migration 14 新增平台用户账号域（S7-01）----
        "users",
        # ---- migration 16 新增账号级渠道媒体上传运行态（S7-01g3）----
        "channel_media_uploads",
        # ---- migration 17 新增写入授权运行态（S7-05A enable-writes）----
        "write_authorization",
        # ---- migration 20..40 后续注册表结构 ----
        "catalog_taxonomy_state",
        "catalog_categories",
        "catalog_classifications",
        "catalog_classification_idempotency",
        "intake_deferred_reviews",
        "intake_deferred_review_idempotency",
        "machine_credentials",
        "machine_credential_audit",
        "channel_command_idempotency",
        "size_grid_managed",
        "size_grid_operations",
        "size_grid_drafts",
        "size_grid_local_idempotency",
        "ads_account_grants",
        "ads_access_idempotency",
        "ads_read_snapshots",
        "inventory_distributions",
        "inventory_distribution_history",
        "inventory_distribution_idempotency",
        "sales_aftersales_cases",
        "sales_aftersales_observations",
        "sales_aftersales_snapshots",
        "sales_aftersales_sync_state",
        "sales_history_tasks",
        "sales_inventory_order_items",
        "sales_inventory_orders",
        "sales_item_picture_cache",
        "sales_machine_account_grants",
        "sales_machine_grant_idempotency",
        "sales_order_archive_refresh",
        "sales_orders",
        "sales_resource_observations",
        "sales_resource_snapshots",
        "sales_shipment_contents",
        "sales_shipment_refresh_failures",
        "sales_shipments",
        "sales_sync_state",
        "external_listing_associations",
        "external_listing_association_idempotency",
        "sales_packaging_identities",
        "sales_packaging_versions",
        "sales_packaging_idempotency",
        "channel_link_occupancy",
        "channel_link_occupancy_effects",
        # ---- migration 37..40 固定组合运行态结构 ----
        "fixed_bundle_identities",
        "fixed_bundle_versions",
        "fixed_bundle_plan_members",
        "fixed_bundle_listing_members",
        "fixed_bundle_channel_occupancy",
        "fixed_bundle_channel_occupancy_effects",
        "sales_inventory_bundle_facts",
        "promotions_plans",
        "promotions_idempotency",
        "promotions_item_locks",
        "promotions_audit",
        "direct_stock_plans",
        "direct_stock_idempotency",
        "direct_stock_confirmation_idempotency",
        "direct_stock_locks",
        "direct_stock_audit",
        "fixed_bundle_distribution_occupancy_effects",
        "costing_account_rules",
        "costing_rule_idempotency",
        "costing_rule_history",
        "costing_estimates",
        "costing_estimate_idempotency",
        "sales_order_discount_snapshots",
        "sales_order_discount_observations",
        # ---- migrations 47..49: retries, optional attributes, Ads analytics ----
        "channel_media_retry_intents",
        "channel_media_upload_attempts",
        "channel_public_media_references",
        "optional_attribute_tasks",
        "ads_analytics_fences",
        "ads_analytics_runs",
        "ads_analytics_segments",
        "ads_daily_heads",
        "ads_daily_versions",
        "ads_dataset_versions",
        "published_content_audit",
        "published_content_confirmation_idempotency",
        "published_content_idempotency",
        "published_content_locks",
        "published_content_plans",
        # ---- migrations 50..53: draft/recovery and existing-listing bindings ----
        "channel_plan_drafts",
        "channel_plan_draft_idempotency",
        "channel_publish_recoveries",
        "existing_listing_binding_migrations",
        "existing_listing_binding_versions",
        "existing_listing_binding_occupancy",
        "existing_listing_binding_occupancy_effects",
        "existing_listing_binding_effects",
        "existing_listing_binding_idempotency",
        "existing_listing_binding_batch_migrations",
        "existing_listing_binding_batch_sources",
        "existing_listing_binding_batch_versions",
        "existing_listing_binding_batch_components",
        "existing_listing_binding_batch_occupancy",
        "existing_listing_binding_batch_occupancy_effects",
        "existing_listing_binding_batch_idempotency",
    }
)

#: 媒体三张表（migration 9/10）：media asset 全局事实 / product gallery 显式
#: 关联 / media mutation 台账。NEW_EMPTY 仍要求**三表零行**（无 run 即无
#: Gallery seed）；MATCHING_RUN 语义由 ``TargetExpectation.gallery_seed_required``
#: **显式决定**（S7-04i；guard 绝不按表内容猜测）：
#:
#: - ``True``：``media_mutations`` 仍必须零行（离线迁移 run 永不写终态媒体写
#:   台账），``media_asset_facts`` / ``product_gallery_assets`` 允许本 run 的
#:   Gallery seed（S7-04f）派生行——逐行归属 + 事实引用完整性 + completed 商品
#:   精确覆盖校验（见 ``_require_matching_media_rows``），其余任何行 fail-closed；
#: - ``False``（未注入 Gallery 的测试/旧可选 service）：三表必须全空（无 seed
#:   即无派生行），completed 目标可幂等复跑；任何媒体行 fail-closed（见
#:   ``_require_empty_media_rows``）。
_MEDIA_INTERACTIVE_TABLES: Final[tuple[str, ...]] = (
    "media_asset_facts",
    "product_gallery_assets",
    "media_mutations",
)

#: migration 11-13 新增的运营业务域表与 migration 16 新增的账号级渠道媒体上传
#: 记录（``channel_media_uploads``）。V1 离线迁移 run **不主动写这些域**；例外
#: 是 migration 11 的 SKU 开户台账：SKU assignment 的 INSERT 触发器会自动打开
#: inventory ledger（``_INVENTORY_LEDGER_TABLES`` 三表各一行，行由 run 的
#: assignment SKU 派生）。它们作为受管结构允许以完全空状态存在（不再误报
#: schema_mismatch），但出现**不能归属于 run 的行**一律以稳定
#: ``unknown_target_content``（ConfigurationError）fail-closed——与同 run 可
#: 归属表的 ``unknown_rows`` 语义区分：这些行意味着目标承载了迁移期之后的
#: 运营内容（等价文件侧未知内容），不是「未归属到本 run 的 evidence 行」。
#:
#: - ``_INVENTORY_LEDGER_TABLES``：MATCHING_RUN 对每个 run assignment 精确要求且
#:   只允许三张表各一条自动开户行（逐字段冻结，见下方 ``_SKU_OPEN_*`` 常量与
#:   ``_require_inventory_ledger_rows``），NEW_EMPTY 必须零行；
#: - ``_FOREIGN_OPERATIONAL_TABLES``：NEW_EMPTY/MATCHING_RUN 均必须零行
#:   （成本/对账/再分配/占用 + 渠道账号/分配/价格/Listing/snapshot/计划/
#:   Submission/Job + 账号级渠道媒体上传记录等渠道运行态域，迁移 run 永不写）。
_INVENTORY_LEDGER_TABLES: Final[tuple[str, ...]] = (
    "inventory_balances",
    "inventory_movements",
    "inventory_operations",
)

#: migration 11-13 其余运营域表与 migration 16 新增的账号级渠道媒体上传运行态
#: 表（``channel_media_uploads``，S7-01g3）以及后续注册 migration 新增的运营表：
#: V1 离线迁移 run **永不写**这些域，
#: NEW_EMPTY/MATCHING_RUN 均必须零行。
_FOREIGN_OPERATIONAL_TABLES: Final[tuple[str, ...]] = (
    *_LATER_OPERATIONAL_TABLES,
    # S5 成本 / 对账 / 再分配 / 占用历史
    "purchase_cost_records",
    "reconcile_evidence",
    "reallocation_plans",
    "reallocation_plan_steps",
    "reallocation_plan_history",
    "occupancy_change_history",
    # S6 渠道账号 / 分配 / 价格
    "channel_accounts",
    "channel_allocations",
    "channel_price_records",
    # S6 Listing / observed snapshot
    "channel_listings",
    "channel_listing_members",
    "channel_observed_snapshots",
    # S6 Listing 计划（plan/snapshot/member）
    "listing_plans",
    "listing_plan_members",
    "listing_plan_snapshots",
    # S6 Submission / Job
    "submissions",
    "submission_attempts",
    "channel_jobs",
    # S7-01g 账号级渠道媒体上传记录（claim→settle 媒体准备/上传结果缓存；
    # 离线迁移 run 永不写，非空行 = 迁移期后的渠道运行态内容 → fail-closed）
    "channel_media_uploads",
    # migration 20 仅安装固定导航 taxonomy seed；分类修改 / 幂等操作是运行态。
    "catalog_classifications",
    "catalog_classification_idempotency",
    "intake_deferred_reviews",
    "intake_deferred_review_idempotency",
    # Migrations 21..40 的账号、授权关联、尺码、广告、分配、销售、渠道命令、包装与固定组合运行态。
    "machine_credentials",
    "machine_credential_audit",
    "channel_command_idempotency",
    "size_grid_managed",
    "size_grid_operations",
    "size_grid_drafts",
    "size_grid_local_idempotency",
    "ads_account_grants",
    "ads_access_idempotency",
    "ads_read_snapshots",
    "inventory_distributions",
    "inventory_distribution_history",
    "inventory_distribution_idempotency",
    "sales_aftersales_cases",
    "sales_aftersales_observations",
    "sales_aftersales_snapshots",
    "sales_aftersales_sync_state",
    "sales_history_tasks",
    "sales_inventory_order_items",
    "sales_inventory_orders",
    "sales_item_picture_cache",
    "sales_machine_account_grants",
    "sales_machine_grant_idempotency",
    "sales_order_archive_refresh",
    "sales_orders",
    "sales_resource_observations",
    "sales_resource_snapshots",
    "sales_shipment_contents",
    "sales_shipment_refresh_failures",
    "sales_shipments",
    "sales_sync_state",
    "external_listing_associations",
    "external_listing_association_idempotency",
    "sales_packaging_identities",
    "sales_packaging_versions",
    "sales_packaging_idempotency",
    "channel_link_occupancy",
    "channel_link_occupancy_effects",
    "fixed_bundle_identities",
    "fixed_bundle_versions",
    "fixed_bundle_plan_members",
    "fixed_bundle_listing_members",
    "fixed_bundle_channel_occupancy",
    "fixed_bundle_channel_occupancy_effects",
    "sales_inventory_bundle_facts",
    "promotions_plans",
    "promotions_idempotency",
    "promotions_item_locks",
    "promotions_audit",
    "direct_stock_plans",
    "direct_stock_idempotency",
    "direct_stock_confirmation_idempotency",
    "direct_stock_locks",
    "direct_stock_audit",
    "fixed_bundle_distribution_occupancy_effects",
        "costing_account_rules",
    "costing_rule_idempotency",
    "costing_rule_history",
    "costing_estimates",
    "costing_estimate_idempotency",
    "sales_order_discount_snapshots",
    "sales_order_discount_observations",
    # Migrations 47-49: channel retry, optional attributes, and Ads analytics.
    "channel_media_retry_intents",
    "channel_media_upload_attempts",
    "channel_public_media_references",
    "optional_attribute_tasks",
    "ads_analytics_fences",
    "ads_analytics_runs",
    "ads_analytics_segments",
    "ads_daily_heads",
    "ads_daily_versions",
    "ads_dataset_versions",
    "published_content_audit",
    "published_content_confirmation_idempotency",
    "published_content_idempotency",
    "published_content_locks",
    "published_content_plans",
    # Migrations 50-53 add publishing drafts/recovery and existing-listing
    # binding state. The offline product migration never owns these records.
    "channel_plan_drafts",
    "channel_plan_draft_idempotency",
    "channel_publish_recoveries",
    "existing_listing_binding_migrations",
    "existing_listing_binding_versions",
    "existing_listing_binding_occupancy",
    "existing_listing_binding_occupancy_effects",
    "existing_listing_binding_effects",
    "existing_listing_binding_idempotency",
    "existing_listing_binding_batch_migrations",
    "existing_listing_binding_batch_sources",
    "existing_listing_binding_batch_versions",
    "existing_listing_binding_batch_components",
    "existing_listing_binding_batch_occupancy",
    "existing_listing_binding_batch_occupancy_effects",
    "existing_listing_binding_batch_idempotency",
)

#: NEW_EMPTY 零行全集（含台账三表：无 run 即无 assignment，台账必须为空）。
_OPERATIONAL_DOMAIN_TABLES: Final[tuple[str, ...]] = (
    _INVENTORY_LEDGER_TABLES + _FOREIGN_OPERATIONAL_TABLES
)

#: migration 14 平台用户账号域（``users`` 单表）。V1 离线迁移 run **永不写**；
#: NEW_EMPTY 与 MATCHING_RUN 目标都必须**零行**——该域承载的是平台身份/账号
#: 事实，任何用户行都意味着目标携带了迁移期之后的业务/身份内容（等价文件侧
#: 未知内容），以稳定 ``unknown_target_content``（ConfigurationError）
#: fail-closed（与 ``_FOREIGN_OPERATIONAL_TABLES`` 相同的零行门禁语义；空表则
#: 作为受管结构被识别，不误报 schema_mismatch）。
_ACCOUNT_DOMAIN_TABLES: Final[tuple[str, ...]] = ("users",)

#: migration 17 平台写入授权域（``write_authorization`` 单表，S7-05A）。V1 离线
#: 迁移 run **永不写**；NEW_EMPTY 与 MATCHING_RUN 目标都必须**零行**——该表承载
#: 的是 enable-writes 写入授权事实（单行 ``id=1`` CHECK 的活动授权记录，只有
#: Admin 在 Stage 7 门禁全过后显式授权才会写入），任何授权行都意味着目标已执行
#: 迁移期之后的写入授权/业务内容（等价文件侧未知内容），以稳定
#: ``unknown_target_content``（ConfigurationError）fail-closed（与
#: ``_FOREIGN_OPERATIONAL_TABLES`` / ``_ACCOUNT_DOMAIN_TABLES`` 相同的零行门禁
#: 语义；空表则作为受管结构被识别，不误报 schema_mismatch）。
_AUTHORIZATION_DOMAIN_TABLES: Final[tuple[str, ...]] = ("write_authorization",)

#: SKU 开户自动行（migration 11）的冻结派生值：migration 11 在
#: ``sku_assignments`` 的 INSERT 触发器与 v10→v11 backfill 中，为每个
#: assignment 在**同一事务**内确定性生成恰好一组「自动开户」行（balance +
#: initial movement + adjustment operation 各一条），id 与时间都由该
#: assignment 派生：时间 = ``assignment.created_at``；reason/actor/fingerprint
#: 为软件固定串（跨 SKU/run/商品恒定，行为实测确认）。MATCHING_RUN 逐字段
#: 冻结这些值：任何其它形态（正式 receipt/manual_adjustment/stocktake 流水、
#: 字段漂移、缺失、额外）都是未知内容。
_SKU_OPEN_OP_ID_PREFIX: Final[str] = "inv-op-initial-"
_SKU_OPEN_MV_ID_PREFIX: Final[str] = "inv-mv-initial-"
_SKU_OPEN_OPERATION_KIND: Final[str] = "adjustment"
_SKU_OPEN_MOVEMENT_TYPE: Final[str] = "initial"
_SKU_OPEN_REASON: Final[str] = (
    "sku apply opens the inventory ledger at zero balance"
)
_SKU_OPEN_ACTOR: Final[str] = "system:product-apply"
#: 软件侧固定的开户 request_fingerprint（固定开户内容的 64 位小写 hex，跨
#: SKU/run 恒定；不是 reason 的 sha256，作为独立常量冻结）。
_SKU_OPEN_FINGERPRINT: Final[str] = (
    "1eb2c388e0c16bfaf65f9073e14ab237a24b35aece35a689fe90d7ad7a4269e8"
)


def _sku_open_sku(prefix: str, identifier: str) -> str | None:
    """自动开户行 id → assignment sku（id 必须恰为 ``prefix + sku``）。

    非该前缀的 id（正式库存流水、漂移形态）返回 None。"""
    if not identifier.startswith(prefix):
        return None
    return identifier[len(prefix):]


def _raise(configuration: bool, *, reason: str, message: str = "") -> None:
    message = message or "the migration target failed its read-only guard check"
    if configuration:
        raise ConfigurationError(message, details={"reason": reason})
    raise InvalidStateError(message, details={"reason": reason})


def _configuration(*, reason: str, message: str = "") -> None:
    _raise(True, reason=reason, message=message)


def _conflict(*, reason: str, message: str = "") -> None:
    message = message or "the migration target conflicts with this run"
    raise ConflictError(message, details={"reason": reason})


# ---------------------------------------------------------------------------
# 确定性（时间无关）intent 比较
# ---------------------------------------------------------------------------


def _same_run_identity(expected: MigrationRunIntent, stored: MigrationRunIntent) -> bool:
    return (
        expected.run_id == stored.run_id
        and expected.source_inventory_sha256 == stored.source_inventory_sha256
        and expected.source_facts_sha256 == stored.source_facts_sha256
        and expected.conversion_plan_sha256 == stored.conversion_plan_sha256
        and expected.product_count == stored.product_count
    )


def _same_item_identity(
    expected: MigrationProductEvidence, stored: MigrationProductEvidence
) -> bool:
    return (
        expected.run_id == stored.run_id
        and expected.product_key == stored.product_key
        and expected.source_sha256 == stored.source_sha256
        and expected.conversion_sha256 == stored.conversion_sha256
        and expected.mutation_id == stored.mutation_id
        and expected.revision_id == stored.revision_id
    )


# ---------------------------------------------------------------------------
# 布局只读枚举（lstat；不跟随符号链接）
# ---------------------------------------------------------------------------


_KIND_DIR: Final[str] = "dir"
_KIND_FILE: Final[str] = "file"
_KIND_SYMLINK: Final[str] = "symlink"
_KIND_OTHER: Final[str] = "other"


def _kind_of(path: str) -> str:
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        raise ConfigurationError(
            "the migration target could not be inspected",
            details={"reason": R_CORRUPT_TARGET},
        ) from exc
    if stat.S_ISLNK(mode):
        return _KIND_SYMLINK
    if stat.S_ISDIR(mode):
        return _KIND_DIR
    if stat.S_ISREG(mode):
        return _KIND_FILE
    return _KIND_OTHER


def _entries_of(directory: str) -> dict[str, str]:
    """返回目录直接子条目 name→kind（lstat；任何失败 fail-closed）。"""
    try:
        names = sorted(os.listdir(directory))
    except OSError as exc:
        raise ConfigurationError(
            "the migration target directory could not be read",
            details={"reason": R_CORRUPT_TARGET},
        ) from exc
    result: dict[str, str] = {}
    for name in names:
        kind = _kind_of(os.path.join(directory, name))
        if kind == "missing":  # 枚举后消失：竞态 → fail-closed
            _configuration(reason=R_CORRUPT_TARGET, message="target entry disappeared during inspection")
        result[name] = kind
    return result


def _require_no_symlink(entries: dict[str, str], where: str) -> None:
    if any(kind == _KIND_SYMLINK for kind in entries.values()):
        _configuration(reason=R_TARGET_SYMLINK, message=f"target {where} contains a symbolic link")


def _child_entries(directory: str) -> dict[str, str]:
    """子目录条目（仅当条目本身是真实目录才枚举；symlink/文件/缺失返回空且由
    lstat 分类判定——绝不在枚举时跟随符号链接）。"""
    kind = _kind_of(directory)
    if kind == _KIND_SYMLINK:
        _configuration(reason=R_TARGET_SYMLINK, message="a managed layout entry is a symbolic link")
    if kind != _KIND_DIR:
        return {}
    return _entries_of(directory)


def _require_managed_staging_shape(
    *, staging_entries: dict[str, str], staging_intake_entries: dict[str, str]
) -> None:
    """staging 顶层只接受 ``DataPaths.initialize()`` 能产生的受管组合。

    - 名称集合必须是 空 / 仅 ``revisions`` / ``revisions`` + ``intake``；
    - 出现的受管名称必须是**真实目录**（符号链接 / 文件占位 fail-closed）；
    - ``staging/intake`` 是 Stage 3 交互入库会话暂存根，对离线迁移目标必须
      **为空**：其中任何文件、目录或符号链接都以稳定 ``unknown_target_content``
      拒绝（与数据库 Intake 行零行门禁一致，文件侧不再放行）。

    ``staging/revisions`` 桶内逐商品内容校验由调用方按 verdict 另行执行
    （NEW_EMPTY 要求空桶；MATCHING_RUN 校验期望 staged payload 集合）。
    """
    if frozenset(staging_entries) not in _ALLOWED_STAGING_NAME_SETS:
        _configuration(reason=R_UNKNOWN_TARGET_CONTENT, message="staging carries unknown entries")
    for kind in staging_entries.values():
        if kind == _KIND_SYMLINK:
            _configuration(reason=R_TARGET_SYMLINK, message="a managed staging entry is a symbolic link")
        if kind != _KIND_DIR:
            _configuration(reason=R_NOT_DIRECTORY, message="a managed staging entry is not a directory")
    if staging_intake_entries:
        _configuration(
            reason=R_UNKNOWN_TARGET_CONTENT,
            message="intake staging must be empty for an offline migration target",
        )


def _read_blob_regular_file(path: str) -> bytes:
    """O_NOFOLLOW + fstat 常规文件 + fd 内容读取（媒体 blob 只读校验）。

    在 lstat 分类与打开之间条目被替换为 symlink/目录/其它 → open 安全失败
    （ELOOP/ENOTDIR/...）或 fstat 类型不符，一律 fail-closed
    （ConfigurationError corrupt_target），绝不跟随链接、绝不重开路径。
    """
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ConfigurationError(
            "a media blob could not be opened safely",
            details={"reason": R_CORRUPT_TARGET},
        ) from exc
    try:
        try:
            mode = os.fstat(fd).st_mode
        except OSError as exc:
            raise ConfigurationError(
                "a media blob could not be inspected",
                details={"reason": R_CORRUPT_TARGET},
            ) from exc
        if not stat.S_ISREG(mode):
            raise ConfigurationError(
                "a media blob is not a regular file",
                details={"reason": R_CORRUPT_TARGET},
            )
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
    except OSError as exc:
        raise ConfigurationError(
            "a media blob could not be read",
            details={"reason": R_CORRUPT_TARGET},
        ) from exc
    finally:
        os.close(fd)


class _TargetContent:
    """一次 inspect 期内的布局/DB 只读事实集合（内部；不暴露路径）。"""

    __slots__ = (
        "root_exists",
        "db_exists",
        "root_entries",
        "db_entries",
        "revisions_entries",
        "media_entries",
        "staging_entries",
        "staging_revisions_entries",
        "staging_intake_entries",
    )

    def __init__(self, paths: object) -> None:
        root = paths.real_data_root
        kind = _kind_of(root)
        if kind == "missing":
            self.root_exists = False
            self.db_exists = False
            self.root_entries = {}
            self.db_entries = {}
            self.revisions_entries = {}
            self.media_entries = {}
            self.staging_entries = {}
            self.staging_revisions_entries = {}
            self.staging_intake_entries = {}
            return
        if kind == _KIND_SYMLINK:
            _configuration(reason=R_TARGET_SYMLINK, message="target root is a symbolic link")
        if kind != _KIND_DIR:
            _configuration(reason=R_NOT_DIRECTORY, message="target root is not a directory")
        self.root_exists = True
        root_entries = _entries_of(root)
        _require_no_symlink(root_entries, "root")
        unexpected = set(root_entries) - set(_ROOT_DIRS)
        if unexpected:
            _configuration(
                reason=R_UNKNOWN_TARGET_CONTENT,
                message="target root carries entries outside the managed layout",
            )
        db_dir = os.path.join(root, "db")
        revisions = os.path.join(root, "revisions")
        media = os.path.join(root, "media-blobs")
        staging = os.path.join(root, "staging")
        self.db_entries = _child_entries(db_dir)
        self.revisions_entries = _child_entries(revisions)
        self.media_entries = _child_entries(media)
        self.staging_entries = _child_entries(staging)
        staging_revisions = os.path.join(staging, "revisions")
        self.staging_revisions_entries = _child_entries(staging_revisions)
        staging_intake = os.path.join(staging, "intake")
        self.staging_intake_entries = _child_entries(staging_intake)
        if not set(self.db_entries).issubset(_DB_FILES):
            _configuration(reason=R_UNKNOWN_TARGET_CONTENT, message="db directory carries unknown files")
        _require_no_symlink(self.db_entries, "db")
        self.db_exists = "commerce-ops.sqlite3" in self.db_entries


#: 最小路径读面：真实现直接传 ``DataPaths``（仅使用 real_data_root / db_path）。
class DataPathsLike:
    """guard 只消费的 DataPaths 读面占位。"""

    real_data_root: str
    db_path: str


class MigrationTargetSqliteFilesGuard:
    """``MigrationTargetGuard`` 的真实实现（DataPaths + SQLiteDatabase，只读）。

    路径不变量（先于任何 inspect/写判定，fail-closed）：

    - 注入的 ``SQLiteDatabase`` 必须是该 ``DataPaths`` 的 ``db_path`` 目标
      （canonical realpath 精确对应）；
    - ``TargetExpectation.target_data_root``（来自 ``MigrationReport`` 的
      canonical realpath）必须与注入 ``DataPaths.real_data_root`` 精确一致。

    报告指向 A 而 guard/服务依赖指向 B 时，在**任何** SQLite/Files/Blob/
    evidence 写入前以稳定安全错误拒绝；错误不回显任何路径。
    """

    def __init__(self, paths: object, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        if not hasattr(paths, "real_data_root"):
            raise TypeError("paths must provide real_data_root")
        if not hasattr(paths, "db_path"):
            raise TypeError("paths must provide db_path")
        self._paths = paths
        self._database = database
        self._require_database_matches_paths()
        self._evidence = SQLiteMigrationEvidenceRepository(database)

    def _require_database_matches_paths(self) -> None:
        """注入的 SQLiteDatabase 必须是该 DataPaths.db_path 的目标。"""
        expected = os.path.join(self._paths.real_data_root, "db", "commerce-ops.sqlite3")
        try:
            actual = os.path.realpath(self._database.path)
        except (TypeError, ValueError) as exc:  # pragma: no cover - 路径已词法校验
            raise ConfigurationError(
                "the sqlite database path is not usable",
                details={"reason": R_DATABASE_PATH_MISMATCH},
            ) from exc
        if actual != expected:
            raise ConfigurationError(
                "the sqlite database does not belong to the guard data root",
                details={"reason": R_DATABASE_PATH_MISMATCH},
            )

    def _require_target_root_matches(self, expectation: TargetExpectation) -> None:
        """报告目标根必须与 guard 注入的 DataPaths.real_data_root 精确对应。

        用 ``os.path.realpath`` 做安全 canonical 比较（报告侧已是 realpath，
        再次解析只收窄到当前文件系统的 canonical 形态）；不一致 → 稳定
        ConfigurationError（reason ``target_root_mismatch``），不回显路径。
        """
        try:
            resolved = os.path.realpath(expectation.target_data_root)
        except (TypeError, ValueError) as exc:  # pragma: no cover - 词法已校验
            raise ConfigurationError(
                "the migration target root is not usable",
                details={"reason": R_TARGET_ROOT_MISMATCH},
            ) from exc
        if resolved != self._paths.real_data_root:
            raise ConfigurationError(
                "the migration report target does not match the guard data root",
                details={"reason": R_TARGET_ROOT_MISMATCH},
            )

    # ------------------------------------------------------------ inspect

    def inspect(self, expectation: TargetExpectation) -> TargetInspection:
        if not isinstance(expectation, TargetExpectation):
            raise InvalidArgumentError(
                "expectation must be a TargetExpectation",
                details={"field": "expectation", "reason": R_INVALID_TYPE},
            )
        self._require_target_root_matches(expectation)
        content = _TargetContent(self._paths)
        expected_by_key = {product.product_key: product for product in expectation.products}
        if content.db_exists and self._database_has_no_tables():
            # 空/尚未迁移的 SQLite 文件（自身 bootstrap 中断可产生）：其中不可能有
            # 任何业务行；要求文件侧同样为空 → NEW_EMPTY（幂等引导收敛）。
            self._require_layout_empty(content)
            return TargetInspection(
                verdict=TargetVerdict.NEW_EMPTY, run=expectation.run, items=expectation.items
            )
        if content.db_exists:
            self._inspect_database(content, expectation, expected_by_key)
        else:
            self._inspect_layout_without_database(content)
        if not content.db_exists:
            # 目标还没有数据库：布局必须为空/受管空目录 → NEW_EMPTY。
            self._require_layout_empty(content)
            return TargetInspection(
                verdict=TargetVerdict.NEW_EMPTY, run=expectation.run, items=expectation.items
            )
        return self._decide_on_database(content, expectation, expected_by_key)

    def _database_has_no_tables(self) -> bool:
        """db 文件存在但其中没有任何用户表（未迁移/空 SQLite）。"""
        conn = _open_read_only(self._database.path)
        try:
            try:
                row = conn.execute(
                    "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
                ).fetchone()
            except sqlite3.Error as exc:
                raise ConfigurationError(
                    "the target database is not a readable sqlite database",
                    details={"reason": R_CORRUPT_TARGET},
                ) from exc
            return int(row[0]) == 0
        finally:
            conn.close()

    # ------------------------------------------------------------ layout

    def _inspect_layout_without_database(self, content: _TargetContent) -> None:
        """无 db 时的受管布局形状校验（目录必须是真实目录，无未知内容）。"""
        root = self._paths.real_data_root
        if not content.root_exists:
            return
        # 期望的受管目录必须存在且为真实目录；其余 root 条目已在构造时拒绝。
        for name in _ROOT_DIRS:
            kind = _kind_of(os.path.join(root, name))
            if kind == "missing":
                continue  # 布局可能尚未引导（空目标）
            if kind != _KIND_DIR:
                _configuration(reason=R_NOT_DIRECTORY, message="managed layout entry is not a directory")

    def _require_layout_empty(self, content: _TargetContent) -> None:
        """NEW_EMPTY 前置：revisions/media-blobs 为空；staging 只允许受管组合
        （``revisions`` 空桶 + ``intake`` 为真实空目录；staging/intake 内任何
        内容 / 符号链接都 fail-closed）。"""
        if content.revisions_entries:
            _configuration(reason=R_UNKNOWN_TARGET_CONTENT, message="revisions carry content before the first run")
        if content.media_entries:
            _configuration(reason=R_UNKNOWN_TARGET_CONTENT, message="media blobs exist before the first run")
        _require_managed_staging_shape(
            staging_entries=content.staging_entries,
            staging_intake_entries=content.staging_intake_entries,
        )
        if content.staging_revisions_entries:
            _configuration(reason=R_UNKNOWN_TARGET_CONTENT, message="staging revisions exist before the first run")

    def _inspect_matching_layout(
        self,
        content: _TargetContent,
        expectation: TargetExpectation,
        expected_by_key: dict[str, ExpectedProductApply],
    ) -> None:
        """MATCHING_RUN 的布局集合检查（权威/暂存/media 全在期望集合内）。"""
        root = self._paths.real_data_root
        expected_payload_refs = {product.payload_ref for product in expectation.products}
        # revisions/<product_key>/<revision_id>/
        for name, kind in content.revisions_entries.items():
            if kind != _KIND_DIR:
                _configuration(reason=R_UNKNOWN_TARGET_CONTENT, message="revisions carries an unknown entry")
            if name not in expected_by_key:
                _configuration(reason=R_UNKNOWN_TARGET_CONTENT, message="revisions contains an unknown product")
            product_dir = os.path.join(root, "revisions", name)
            product_entries = _entries_of(product_dir)
            _require_no_symlink(product_entries, "revision product dir")
            expected = expected_by_key[name]
            for revision_name, revision_kind in product_entries.items():
                if revision_kind != _KIND_DIR or revision_name != expected.revision_id:
                    _configuration(reason=R_UNKNOWN_TARGET_CONTENT, message="revisions contains an unknown revision")
                revision_dir = os.path.join(product_dir, revision_name)
                revision_files = _entries_of(revision_dir)
                if set(revision_files) != _REVISION_FILES or any(
                    kind != _KIND_FILE for kind in revision_files.values()
                ):
                    _configuration(reason=R_CORRUPT_TARGET, message="an authoritative revision is damaged")
        # media-blobs/<sha256>
        expected_blobs = {sha for product in expectation.products for sha in product.media_blob_sha256}
        for name, kind in content.media_entries.items():
            if kind != _KIND_FILE:
                _configuration(reason=R_UNKNOWN_TARGET_CONTENT, message="media-blobs carries an unknown entry")
            if name not in expected_blobs:
                _configuration(reason=R_UNKNOWN_TARGET_CONTENT, message="media-blobs contains an unknown blob")
            blob_path = os.path.join(root, "media-blobs", name)
            data = _read_blob_regular_file(blob_path)
            if hashlib.sha256(data).hexdigest() != name:
                _configuration(reason=R_CORRUPT_TARGET, message="a media blob content does not match its name")
        # staging/revisions/<payload_ref>/（staging/intake 必须为空且为真实目录；
        # 未知条目/符号链接/非目录占位由 _require_managed_staging_shape fail-closed）
        _require_managed_staging_shape(
            staging_entries=content.staging_entries,
            staging_intake_entries=content.staging_intake_entries,
        )
        for name, kind in content.staging_revisions_entries.items():
            if kind != _KIND_DIR:
                _configuration(reason=R_UNKNOWN_TARGET_CONTENT, message="staging carries an unknown entry")
            if name not in expected_payload_refs:
                _configuration(reason=R_UNKNOWN_TARGET_CONTENT, message="staging contains an unknown staged revision")
            staged_dir = os.path.join(root, "staging", "revisions", name)
            staged_files = _entries_of(staged_dir)
            if set(staged_files) != _STAGING_FILES or any(kind != _KIND_FILE for kind in staged_files.values()):
                _configuration(reason=R_CORRUPT_TARGET, message="a staged revision is damaged")

    # ------------------------------------------------------------ db

    def _inspect_database(
        self,
        content: _TargetContent,
        expectation: TargetExpectation,
        expected_by_key: dict[str, ExpectedProductApply],
    ) -> None:
        """db 存在的集合/形状检查（schema + rows 集合；evidence 单独判定）。"""
        conn = _open_read_only(self._paths.db_path)
        try:
            self._require_schema_current(conn)
            self._inspect_layout_content_given_database(content)
            run_rows = conn.execute(
                "SELECT count(*) FROM migration_run_intents"
            ).fetchone()
            run_count = int(run_rows[0])
            if run_count == 0:
                self._require_new_empty_database(conn, content)
            elif run_count == 1:
                self._require_matching_rows(conn, expectation, expected_by_key)
                self._inspect_matching_layout(content, expectation, expected_by_key)
            else:
                _conflict(reason=R_MULTIPLE_RUNS)
        finally:
            conn.close()

    def _inspect_layout_content_given_database(self, content: _TargetContent) -> None:
        """db 存在时受管目录必须齐全（布局已引导）。"""
        root = self._paths.real_data_root
        missing = [name for name in _ROOT_DIRS if _kind_of(os.path.join(root, name)) != _KIND_DIR]
        if missing:
            _configuration(reason=R_UNKNOWN_TARGET_CONTENT, message="managed layout is incomplete")

    def _require_schema_current(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()
        versions = [int(row[0]) for row in rows]
        from commerce_ops.infrastructure.sqlite.migrations import get_migrations

        registered = [migration.version for migration in get_migrations()]
        if not versions or versions != registered:
            _configuration(reason=R_SCHEMA_MISMATCH, message="database schema version does not match this software")
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        actual = {str(row[0]) for row in tables}
        if actual != set(_EXPECTED_TABLES):
            _configuration(reason=R_SCHEMA_MISMATCH, message="database table set is unexpected")
        self._require_static_catalog_seed(conn)

    @staticmethod
    def _require_static_catalog_seed(conn: sqlite3.Connection) -> None:
        """Permit only the exact catalog seed installed by the registered migration.

        The V1 offline run does not own catalog taxonomy edits. Version 20 installs a
        fixed navigation baseline, so verify every seed row against that migration's
        statements while all user classifications/idempotency rows remain forbidden.
        """
        from commerce_ops.infrastructure.sqlite.migrations import get_migrations

        matches = [
            migration for migration in get_migrations()
            if migration.name == "create-catalog-taxonomy-classifications"
        ]
        if len(matches) != 1:
            _configuration(
                reason=R_SCHEMA_MISMATCH,
                message="the registered catalog taxonomy migration is unavailable",
            )
        baseline = sqlite3.connect(":memory:")
        try:
            for statement in matches[0].statements:
                baseline.execute(statement)
            expected_state = tuple(
                tuple(row) for row in baseline.execute(
                    "SELECT id, taxonomy_version FROM catalog_taxonomy_state ORDER BY id"
                )
            )
            expected_categories = tuple(
                tuple(row) for row in baseline.execute(
                    "SELECT category_id, parent_id, label, sort_order"
                    " FROM catalog_categories ORDER BY sort_order, category_id"
                )
            )
        except sqlite3.Error as exc:
            _configuration(
                reason=R_SCHEMA_MISMATCH,
                message="the registered catalog taxonomy seed cannot be evaluated",
            )
        finally:
            baseline.close()
        actual_state = tuple(
            tuple(row) for row in conn.execute(
                "SELECT id, taxonomy_version FROM catalog_taxonomy_state ORDER BY id"
            )
        )
        actual_categories = tuple(
            tuple(row) for row in conn.execute(
                "SELECT category_id, parent_id, label, sort_order"
                " FROM catalog_categories ORDER BY sort_order, category_id"
            )
        )
        if actual_state != expected_state or actual_categories != expected_categories:
            _configuration(
                reason=R_UNKNOWN_TARGET_CONTENT,
                message="catalog taxonomy rows must match the registered migration seed",
            )

    def _require_new_empty_database(
        self, conn: sqlite3.Connection, content: _TargetContent
    ) -> None:
        """无 run 行：所有业务表必须为空，且权威/媒体/暂存目录不得有内容。
        （system_state 的维护只读复核由编排服务在锁内读取 SystemStateRepository
        完成，guard 不代行；guard 侧重 evidence/mutation/sku 等业务行集合。）"""
        empty_tables = (
            "mutation_journal",
            "mutation_intents",
            "product_apply_intents",
            "product_structure_intents",
            "product_revisions",
            "audit_events",
            "sku_counters",
            "sku_product_allocations",
            "sku_assignments",
            "migration_product_evidence",
            # 交互入库运行态：NEW_EMPTY 目标不得携带任何 Intake 行。
            "intake_sessions",
            # migration 8 初始主图运行态：NEW_EMPTY 目标同样三表零行。
            "product_initial_hero_intents",
            "hero_versions",
            "hero_version_bindings",
        )
        # migration 9/10 媒体三表（media asset 事实 / gallery 关联 / media
        # mutation 台账）：NEW_EMPTY 无 run 即无 Gallery seed，同样三表零行
        # （MATCHING_RUN 语义由 expectation.gallery_seed_required 显式分流：
        # true 的 run 派生行放行规则见 _require_matching_media_rows；false 三表
        # 必须全空，见 _require_empty_media_rows）。
        empty_tables = empty_tables + _MEDIA_INTERACTIVE_TABLES
        for table in empty_tables:
            row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
            if int(row[0]) != 0:
                _conflict(reason=R_UNKNOWN_ROWS, message="database rows exist without run evidence")
        # migration 11-13 运营业务域表（含 SKU 开户台账三表）与 migration 16
        # 账号级渠道媒体上传运行态（``channel_media_uploads``）以及 migration 17
        # 写入授权运行态（``write_authorization``）：NEW_EMPTY 目标同样零行
        # （无 run 即无 assignment，台账必空；媒体上传/写入授权记录都是迁移期
        # 之后的运行态内容）；任一新增行都以稳定 unknown_target_content
        # fail-closed（这些域行存在即目标承载了迁移期之后的运营/授权内容，等价
        # 文件侧未知内容，与可归属表的 unknown_rows 区分）。
        self._require_zero_operational_domain_rows(conn)
        # staging 顶层形状（受管组合 + intake 空桶）在任何 verdict 前一致 fail-closed。
        _require_managed_staging_shape(
            staging_entries=content.staging_entries,
            staging_intake_entries=content.staging_intake_entries,
        )
        if content.revisions_entries or content.media_entries or content.staging_revisions_entries:
            _configuration(
                reason=R_UNKNOWN_TARGET_CONTENT,
                message="file content exists without run evidence",
            )

    def _require_matching_rows(
        self,
        conn: sqlite3.Connection,
        expectation: TargetExpectation,
        expected_by_key: dict[str, ExpectedProductApply],
    ) -> None:
        """单 run 的 identity 匹配 + business 行集合归属检查。"""
        stored_run = self._evidence.get_run(expectation.run.run_id)
        if stored_run is None:
            _conflict(reason=R_RUN_IDENTITY_CONFLICT, message="a different migration run exists in the target")
        if not _same_run_identity(expectation.run, stored_run):
            _conflict(reason=R_RUN_IDENTITY_CONFLICT)
        stored_items = self._evidence.list_items(expectation.run.run_id)
        if len(stored_items) != len(expectation.items):
            _conflict(reason=R_RUN_ITEMS_CONFLICT)
        by_key = {item.product_key: item for item in stored_items}
        for item in expectation.items:
            stored = by_key.get(item.product_key)
            if stored is None or not _same_item_identity(item, stored):
                _conflict(reason=R_RUN_ITEMS_CONFLICT)
        mutation_ids = {item.mutation_id for item in expectation.items}
        self._require_journal_rows(conn, mutation_ids)
        self._require_intent_rows(conn, mutation_ids)
        self._require_revision_rows(conn, expected_by_key)
        # SKU 归属：按 product_key → product_id **精确配对**校验（不是独立集合）。
        self._require_sku_rows(conn, expected_by_key)
        self._require_audit_rows(conn, mutation_ids)
        # MATCHING_RUN 续跑目标同样零 Intake 行：离线迁移目标不得与交互入库运行态混用。
        self._require_no_intake_rows(conn)
        # MATCHING_RUN 初始主图三表（migration 8）语义由
        # TargetExpectation.hero_seed_required 显式决定（S7-04k；guard 绝不按表
        # 内容猜测）：true（执行器把逐商品 InitialHeroVersionIntent 随 Product
        # Apply 提交为 READY）→ 允许并精确验证本 run 派生行（intent/READY
        # Version/binding 与逐商品 journal 生命周期一致，见
        # ``_require_matching_hero_rows``）；false（默认；测试/旧可选 service）→
        # 三表必须全空，completed 目标可幂等复跑（见 ``_require_no_hero_rows``）。
        if expectation.hero_seed_required:
            self._require_matching_hero_rows(conn, expected_by_key)
        else:
            self._require_no_hero_rows(conn)
        # MATCHING_RUN 媒体三表（migration 9/10）语义由
        # TargetExpectation.gallery_seed_required 显式决定（S7-04i；guard 绝不
        # 按表内容猜测）：true（执行器注入 Gallery）→ 只接受本 run Gallery seed
        # 派生行且 completed 商品精确覆盖（completed_keys 取自有证据状态：只对
        # DB 中已 completed 的商品要求覆盖）；false（未注入 Gallery 的执行器）→
        # 三表必须全空，completed 目标可幂等复跑。
        if expectation.gallery_seed_required:
            completed_keys = {
                str(row["product_key"])
                for row in conn.execute(
                    "SELECT product_key, status FROM migration_product_evidence"
                    " WHERE run_id = ?",
                    (expectation.run.run_id,),
                )
                if str(row["status"]) == "completed"
            }
            self._require_matching_media_rows(conn, expected_by_key, completed_keys)
        else:
            self._require_empty_media_rows(conn)
        # migration 11 SKU 开户台账行（balances/movements/operations）由 run 的
        # assignment SKU 派生：逐行归属校验（本方法在 _require_sku_rows 之后调用，
        # sku_assignments 已确认全部属于 run），不能归属的台账行 →
        # unknown_target_content fail-closed。
        self._require_inventory_ledger_rows(conn)
        # MATCHING_RUN 续跑目标同样零其余运营/渠道/授权运行态域行（migration 11-13
        # 成本/对账/再分配/占用 + 渠道账号/分配/价格/Listing/snapshot/计划/
        # Submission/Job + migration 16 账号级渠道媒体上传记录 + migration 17
        # 写入授权记录）：即使 run evidence 完全匹配也必须拒绝
        # （unknown_target_content）。
        self._require_no_foreign_operational_rows(conn)

    def _require_no_intake_rows(self, conn: sqlite3.Connection) -> None:
        row = conn.execute("SELECT count(*) FROM intake_sessions").fetchone()
        if int(row[0]) != 0:
            _conflict(reason=R_UNKNOWN_ROWS, message="intake sessions must not mix with an offline migration target")

    def _require_no_hero_rows(self, conn: sqlite3.Connection) -> None:
        """初始主图三表（migration 8）必须零行：初始 Hero intent/版本/绑定属交互
        入库 Apply 运行态，不得与离线迁移目标混用（S7-04k
        ``hero_seed_required=False`` 分支；未开启初始主图 seed 的执行器从不写
        Hero 行，completed 目标即可幂等复跑）。"""
        self._require_zero_rows(
            conn,
            ("product_initial_hero_intents", "hero_versions", "hero_version_bindings"),
            "initial hero rows must not mix with an offline migration target",
        )

    @staticmethod
    def _expected_hero_intent_canonical(product: ExpectedProductApply) -> str:
        """由逐商品期望（``ExpectedInitialHeroVersion``）重建 deterministic 期望
        intent 的 canonical JSON 文本（与迁移 UoW 持久化同一编码纪律；guard 只做
        文本精确比较，不读取/回显正文）。
        """
        from commerce_ops.application.migration.product_v1.apply_service import (
            ExpectedInitialHeroVersion,
        )

        expected = product.initial_hero_version
        if not isinstance(expected, ExpectedInitialHeroVersion):
            raise ConfigurationError(
                "a hero-seeded expectation must carry an initial hero version",
                details={"reason": R_CORRUPT_TARGET},
            )
        intent = InitialHeroVersionIntent(
            hero_version_id=expected.hero_version_id,
            product_key=product.product_key,
            version_name=expected.version_name,
            bindings=[
                HeroVersionBinding(variant_id=pair[0], sha256=pair[1])
                for pair in expected.bindings
            ],
        )
        return encode_initial_hero_version_intent(intent)

    def _require_matching_hero_rows(
        self,
        conn: sqlite3.Connection,
        expected_by_key: dict[str, ExpectedProductApply],
    ) -> None:
        """MATCHING_RUN（仅当 ``hero_seed_required=True``，S7-04k）：migration 8
        初始主图三表按本 run 派生集合**精确归属校验**。

        S7-04k 起开启 seed 的执行器把逐商品 ``InitialHeroVersionIntent`` 随既有
        Product Apply UoW 持久化：pending journal 事务写 immutable
        ``product_initial_hero_intents`` 行，finalize 同一事务写 READY
        ``hero_versions`` + 全部 ``hero_version_bindings``（每活动 Variant 恰一条、
        sort_order=0），created_at/updated_at == 该 mutation 的 journal
        ``completed_at``。续跑目标上这些行是 run 自己的派生行，不再按零行拒绝；
        只读校验：

        - 每张表所有行必须**可归属**到期望商品的 ``initial_hero_version``（intent
          行按 mutation_id、version/binding 按期望 hero_version_id 与 source
          mutation 配对）；任何额外、跨商品、错误来源、未知 id 行 →
          ``unknown_rows`` fail-closed；
        - 逐商品状态与 **journal 生命周期**精确一致：无 journal → 三表零行；
          pending/needs_review journal → 恰一条 canonical 精确匹配的 intent 行、
          **无** version/binding 行（崩溃窗口）；completed journal → intent 行 +
          恰一条 ``ready`` Version 行（身份/名称/name_key/source mutation/
          created_by/created_at == journal completed_at 逐字段）+ 绑定行集
          **精确等于**期望绑定集（variant/sha/sort_order/created_at）——任何
          缺失、多余、非 ready、名称/SHA/variant/时间漂移、损坏形状 →
          ``unknown_rows`` / ``corrupt_target`` fail-closed（绝不把不完整/漂移
          Hero 当作本 run 放行，seed-less 旧目标应重新迁移）；
        - completed 商品（journal completed）即使 evidence 仍 pending 也要求
          完整匹配——Hero 三行族与 journal 完成同事务，不存在合法半态。
        """
        from commerce_ops.application.migration.product_v1.apply_service import (
            ExpectedInitialHeroVersion,
        )

        def _conflict_row(message: str) -> None:
            _conflict(reason=R_UNKNOWN_ROWS, message=message)

        # 期望集合：mutation_id → 期望商品；hero_version_id → 期望商品。
        by_mutation: dict[str, ExpectedProductApply] = {}
        by_version_id: dict[str, ExpectedProductApply] = {}
        expected_intent_text: dict[str, str] = {}
        for product in expected_by_key.values():
            by_mutation[product.mutation_id] = product
            expected = product.initial_hero_version
            if not isinstance(expected, ExpectedInitialHeroVersion):
                _conflict_row(
                    "a hero-seeded expectation must carry an initial hero version"
                )
            by_version_id[expected.hero_version_id] = product
            expected_intent_text[product.mutation_id] = (
                self._expected_hero_intent_canonical(product)
            )

        intent_rows = conn.execute(
            "SELECT mutation_id, hero_intent_json FROM product_initial_hero_intents"
        ).fetchall()
        version_rows = conn.execute(
            "SELECT hero_version_id, product_key, version_name, name_key,"
            " source_mutation_id, status, created_by, created_at, updated_at"
            " FROM hero_versions"
        ).fetchall()
        binding_rows = conn.execute(
            "SELECT hero_version_id, variant_id, sort_order, media_sha256, created_at"
            " FROM hero_version_bindings"
        ).fetchall()
        journal_rows = conn.execute(
            "SELECT mutation_id, status, completed_at FROM mutation_journal"
        ).fetchall()
        journal_state = {
            str(row["mutation_id"]): (str(row["status"]), row["completed_at"])
            for row in journal_rows
        }

        # ① 全局归属：三表所有行都必须落在本 run 期望集合内（额外/跨商品/错误
        # 来源 → unknown_rows）。
        for row in intent_rows:
            mutation_id = str(row["mutation_id"])
            if mutation_id not in by_mutation:
                _conflict_row("an initial hero intent row is not part of this run")
        version_by_id: dict[str, sqlite3.Row] = {}
        for row in version_rows:
            mutation_id = str(row["source_mutation_id"])
            product = by_mutation.get(mutation_id)
            if product is None:
                _conflict_row("a hero version row is not part of this run")
            if (
                str(row["hero_version_id"]) != product.initial_hero_version.hero_version_id
                or str(row["product_key"]) != product.product_key
            ):
                _conflict_row("a hero version row is not this run's expected version")
            version_by_id[str(row["hero_version_id"])] = row
        bindings_by_version: dict[str, list[sqlite3.Row]] = {}
        for row in binding_rows:
            hero_version_id = str(row["hero_version_id"])
            if hero_version_id not in by_version_id:
                _conflict_row("a hero binding row is not part of this run")
            if hero_version_id not in version_by_id:
                _configuration(
                    reason=R_CORRUPT_TARGET,
                    message="a hero binding row lacks its hero version row",
                )
            bindings_by_version.setdefault(hero_version_id, []).append(row)

        # ② 逐商品状态核对（与 journal 生命周期一致；见方法 docstring）。
        for product in expected_by_key.values():
            mutation_id = product.mutation_id
            expected = product.initial_hero_version
            expected_name_key = derive_hero_version_name_key(expected.version_name)
            expected_bindings = {
                (variant_id, sha256) for variant_id, sha256 in expected.bindings
            }
            state = journal_state.get(mutation_id)
            intent_row = next(
                (
                    row
                    for row in intent_rows
                    if str(row["mutation_id"]) == mutation_id
                ),
                None,
            )
            version_row = version_by_id.get(expected.hero_version_id)
            if state is None:
                # 无 journal：商品 apply 尚未开始（或从未写入）→ 三表必须零行。
                if intent_row is not None or version_row is not None:
                    _conflict_row(
                        "initial hero rows exist before the product apply journal"
                    )
                continue
            status, completed_at = state
            if status in ("pending", "needs_review"):
                # pending/needs_review journal：同一 pending 事务已写 intent 行；
                # version/binding 只在 finalize 事务出现 → 不允许存在。
                if intent_row is None:
                    _conflict_row("a pending journal lacks its initial hero intent")
                if str(intent_row["hero_intent_json"]) != expected_intent_text[mutation_id]:
                    _conflict_row("an initial hero intent drifts from this run's plan")
                if version_row is not None:
                    _conflict_row(
                        "a pending journal must not carry a hero version row"
                    )
                continue
            if status != "completed":
                _configuration(
                    reason=R_CORRUPT_TARGET,
                    message="an unexpected journal status cannot own hero rows",
                )
            # completed journal：必须完整匹配（intent + 恰一条 READY Version +
            # 全部绑定；created_at/updated_at == journal completed_at）。
            if completed_at is None:
                _configuration(
                    reason=R_CORRUPT_TARGET,
                    message="a completed journal is missing its completion time",
                )
            completed_text = str(completed_at)
            if intent_row is None or str(intent_row["hero_intent_json"]) != expected_intent_text[mutation_id]:
                _conflict_row("a completed journal lacks its exact initial hero intent")
            if version_row is None:
                _conflict_row("a completed journal lacks its ready hero version")
            if not (
                str(version_row["hero_version_id"]) == expected.hero_version_id
                and str(version_row["product_key"]) == product.product_key
                and str(version_row["version_name"]) == expected.version_name
                and str(version_row["name_key"]) == expected_name_key
                and str(version_row["source_mutation_id"]) == mutation_id
                and str(version_row["status"]) == "ready"
                and str(version_row["created_by"]) == expected.created_by
                and str(version_row["created_at"]) == completed_text
                and str(version_row["updated_at"]) == completed_text
            ):
                _conflict_row("a hero version row drifts from this run's plan")
            stored_bindings = bindings_by_version.get(expected.hero_version_id, [])
            if len(stored_bindings) != len(expected.bindings):
                _conflict_row("hero binding rows do not cover this run's plan")
            for row in stored_bindings:
                if (
                    str(row["variant_id"]),
                    str(row["media_sha256"]),
                ) not in expected_bindings:
                    _conflict_row("a hero binding row drifts from this run's plan")
                if int(row["sort_order"]) != 0 or str(row["created_at"]) != completed_text:
                    _conflict_row("a hero binding row drifts from this run's plan")

    def _require_empty_media_rows(self, conn: sqlite3.Connection) -> None:
        """MATCHING_RUN（``gallery_seed_required=False``，S7-04i）：migration
        9/10 媒体三表必须全空。

        未注入 ``ProductGalleryRepository`` 的执行器（测试/旧可选 service）从不
        写 Gallery seed 派生行：media_asset_facts / product_gallery_assets /
        media_mutations 三表都应保持零行，completed 目标即可幂等复跑。任一媒体
        行都意味着该目标被**其它**执行器（注入 Gallery 的 seed 或交互媒体运行
        态）写过 → 稳定 ``unknown_rows`` fail-closed（同一 run_id 由注入/未注入
        两种执行器产生时互相不能误放行）。guard 只按 expectation 的显式字段判定，
        不根据表内容猜测。
        """
        for table in _MEDIA_INTERACTIVE_TABLES:
            row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
            if int(row[0]) != 0:
                _conflict(
                    reason=R_UNKNOWN_ROWS,
                    message="media rows must be absent when this executor does not"
                    " seed the gallery",
                )

    def _require_matching_media_rows(
        self,
        conn: sqlite3.Connection,
        expected_by_key: dict[str, ExpectedProductApply],
        completed_keys: set[str],
    ) -> None:
        """MATCHING_RUN（仅当 ``gallery_seed_required=True``）：migration 9/10
        媒体三表按本 run 派生集合归属校验。

        S7-04f 起 V1 离线迁移 Apply 在 Product Apply 完成后、item evidence
        完成前，把该商品全部计划媒体确定性登记为 Product Gallery 素材：每个
        期望内容 SHA 一条 ``product_gallery_assets`` 关联（对应
        ``media_asset_facts`` 全局事实在同一事务内先写；跨商品同 SHA 复用一份
        事实），**永不写 ``media_mutations``**。续跑目标上这些行是 run 自己的
        派生行，不再按零行拒绝；只读校验：

        - ``media_mutations`` 必须始终零行（交互媒体写终态台账；离线迁移 run
          永不写）→ ``unknown_rows``；
        - 每条 ``product_gallery_assets`` 关联必须可归属：``product_key`` 属于
          期望商品且 ``sha256`` 属于该商品 ``media_blob_sha256``（额外 SHA /
          错商品关联 → ``unknown_rows``）；该 sha 的 ``media_asset_facts`` 全局
          事实必须存在（缺失 = 孤儿关联/损坏 → ``corrupt_target``）；
        - 每个 ``media_asset_facts.sha256`` 必须被至少一条合法 Gallery 关联引用
          （seed 先写事实再写关联；dangling/额外事实 → ``unknown_rows``）；
        - 崩溃恢复：pending / needs_review 商品的关联允许期望 SHA 集的**合法
          子集**（seed 逐素材独立事务登记，中途崩溃可留下部分行，续跑对账补齐
          seed 后收敛）；**completed** 商品的关联必须**精确覆盖**该商品期望媒体
          SHA 集（任何缺失 → ``unknown_rows`` fail-closed，绝不把不完整 seed
          当作 completed 放行）。本方法只在 ``gallery_seed_required=True``
          （执行器注入 Gallery）时被调用：seed 与 evidence 完成同属一次 Apply，
          completed 即应已 full seed，故覆盖要求对每个 completed 商品**无条件**
          生效——无 seed 内容的 completed 目标一律 fail-closed（不兼容 seed-less
          旧目标，应重新迁移），也不允许整表删除后绕过（任何局部/零行 content
          都不得漏检）。未注入 Gallery 的执行器走 ``_require_empty_media_rows``。
        """
        expected_shas_by_key = {
            key: frozenset(product.media_blob_sha256)
            for key, product in expected_by_key.items()
        }
        count = conn.execute("SELECT count(*) FROM media_mutations").fetchone()
        if int(count[0]) != 0:
            _conflict(
                reason=R_UNKNOWN_ROWS,
                message="media mutation rows must not mix with an offline migration target",
            )
        fact_rows = conn.execute("SELECT sha256 FROM media_asset_facts").fetchall()
        fact_shas = {str(row["sha256"]) for row in fact_rows}
        association_rows = conn.execute(
            "SELECT product_key, sha256 FROM product_gallery_assets"
        ).fetchall()
        associated_by_key: dict[str, set[str]] = {}
        for row in association_rows:
            product_key = str(row["product_key"])
            sha256 = str(row["sha256"])
            expected_shas = expected_shas_by_key.get(product_key)
            if expected_shas is None or sha256 not in expected_shas:
                _conflict(
                    reason=R_UNKNOWN_ROWS,
                    message="a gallery association row is not part of this run",
                )
            if sha256 not in fact_shas:
                _configuration(
                    reason=R_CORRUPT_TARGET,
                    message="a gallery association lacks its media asset fact",
                )
            associated_by_key.setdefault(product_key, set()).add(sha256)
        referenced_shas: set[str] = set()
        for shas in associated_by_key.values():
            referenced_shas.update(shas)
        for sha256 in fact_shas:
            if sha256 not in referenced_shas:
                _conflict(
                    reason=R_UNKNOWN_ROWS,
                    message="a media asset fact is not part of this run",
                )
        # completed 商品必须精确覆盖期望媒体 SHA 集（额外关联已在上面拒绝，故
        # “覆盖”等价于集合相等）；pending/needs_review 商品不在此列（合法子集）。
        for key, expected_shas in expected_shas_by_key.items():
            if key not in completed_keys:
                continue
            if not expected_shas <= associated_by_key.get(key, set()):
                _conflict(
                    reason=R_UNKNOWN_ROWS,
                    message="a completed product's gallery rows do not cover its expected media",
                )

    def _require_zero_operational_domain_rows(self, conn: sqlite3.Connection) -> None:
        """NEW_EMPTY：migration 11-13 全部运营域表（含 SKU 开户台账三表）与
        migration 16 账号级渠道媒体上传运行态表（``channel_media_uploads``）
        必须零行。

        无 run 即无 SKU assignment，因而台账也必须为空；channel_media_uploads
        是迁移期之后的渠道媒体准备/上传运行态，V1 离线迁移 run 永不写。任一
        新增行都以稳定 ConfigurationError reason ``unknown_target_content``
        fail-closed。
        """
        for table in _OPERATIONAL_DOMAIN_TABLES:
            row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
            if int(row[0]) != 0:
                _configuration(
                    reason=R_UNKNOWN_TARGET_CONTENT,
                    message="operational domain rows must not mix with an offline migration target",
                )
        # migration 14 平台用户账号域同样必须零行（NEW_EMPTY 目标不得携带任何
        # 身份/账号事实；无 run 即无账号创建路径，空表是受管结构的合法默认）。
        self._require_zero_account_domain_rows(conn)
        # migration 17 写入授权域同样必须零行（NEW_EMPTY 目标不得携带任何
        # enable-writes 活动授权事实；授权只能由迁移期后的 Admin 显式执行，
        # 空表是受管结构的合法默认）。
        self._require_zero_authorization_domain_rows(conn)

    def _require_zero_account_domain_rows(self, conn: sqlite3.Connection) -> None:
        """NEW_EMPTY/MATCHING_RUN 共用：migration 14 ``users`` 表必须零行。

        V1 迁移 run 永不写平台用户账号域；出现任意用户行即目标承载了迁移期
        之后的身份/业务内容，以稳定 ConfigurationError reason
        ``unknown_target_content`` fail-closed（空表作为受管结构被识别，不误报
        schema_mismatch）。
        """
        for table in _ACCOUNT_DOMAIN_TABLES:
            row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
            if int(row[0]) != 0:
                _configuration(
                    reason=R_UNKNOWN_TARGET_CONTENT,
                    message="account rows must not mix with an offline migration target",
                )

    def _require_zero_authorization_domain_rows(self, conn: sqlite3.Connection) -> None:
        """NEW_EMPTY/MATCHING_RUN 共用：migration 17 ``write_authorization`` 表
        必须零行。

        V1 迁移 run 永不写写入授权域；``write_authorization`` 是单行
        （``id=1`` CHECK）的 enable-writes 活动授权记录——出现任意授权行即目标
        承载了迁移期之后的写入授权事实（等价文件侧未知内容），以稳定
        ConfigurationError reason ``unknown_target_content`` fail-closed（空表
        作为受管结构被识别，不误报 schema_mismatch）。把该表纳入 guard 精确表集
        只放宽结构识别，**不**放宽非空目标保护。
        """
        for table in _AUTHORIZATION_DOMAIN_TABLES:
            row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
            if int(row[0]) != 0:
                _configuration(
                    reason=R_UNKNOWN_TARGET_CONTENT,
                    message="authorization rows must not mix with an offline migration target",
                )

    def _require_inventory_ledger_rows(self, conn: sqlite3.Connection) -> None:
        """MATCHING_RUN：migration 11 SKU 开户台账**精确冻结**校验。

        SKU assignment 的 INSERT 触发器（及 v10→v11 backfill）为每个 run
        assignment 在**同一事务**内确定性生成恰好一组自动开户行：balance
        （on_hand=0/revision=1）、initial movement（delta/result=0）与
        adjustment operation 各一条，occurred_at/updated_at 都等于该
        assignment 的 ``created_at``。

        本方法在 ``_require_sku_rows`` 之后调用（此时 ``sku_assignments`` 的
        全部行已确认属于 run），对**每个** assignment 精确要求且**只允许**：

        - balance：恰一条 (internal_sku=sku, on_hand=0, revision=1,
          updated_at=assignment.created_at)；
        - movement：恰一条（movement_id=``inv-mv-initial-``+sku、
          operation_id=``inv-op-initial-``+sku、internal_sku=sku、
          movement_type=``initial``、quantity_delta=0、resulting_balance=0、
          reason/actor_id=固定串、idempotency_key=``inv-op-initial-``+sku、
          occurred_at=assignment.created_at、reference_type/reference_id
          均 NULL）；
        - operation：恰一条（operation_id=``inv-op-initial-``+sku、
          kind=``adjustment``、idempotency_key 同 operation_id、
          request_fingerprint=固定串、occurred_at=assignment.created_at）。

        三表行数必须精确等于 assignment 数且逐行逐字段一致：**任何缺失、
        额外、重复或字段漂移**（包括合法 SKU 上的正式
        receipt/manual_adjustment/stocktake 等库存流水）都以稳定
        ``unknown_target_content`` fail-closed。
        """
        assignments = {
            str(row["internal_sku"]): str(row["created_at"])
            for row in conn.execute(
                "SELECT internal_sku, created_at FROM sku_assignments"
            )
        }
        count = len(assignments)

        def _reject(message: str) -> None:
            _configuration(reason=R_UNKNOWN_TARGET_CONTENT, message=message)

        if count == 0:
            # 无 assignment 即无开户行：任一自动开户表出现行 → fail-closed。
            for table in _INVENTORY_LEDGER_TABLES:
                row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
                if int(row[0]) != 0:
                    _reject("inventory ledger rows exist without sku assignments")
            return

        # balances：internal_sku 主键唯一 → 行数 == count 且逐行属于某个
        # assignment 即构成双射（无额外/缺失），字段再精确冻结。
        balance_rows = conn.execute(
            "SELECT internal_sku, on_hand, revision, updated_at"
            " FROM inventory_balances"
        ).fetchall()
        if len(balance_rows) != count:
            _reject("inventory balance rows do not match this run's sku count")
        for row in balance_rows:
            created_at = assignments.get(str(row["internal_sku"]))
            if (
                created_at is None
                or int(row["on_hand"]) != 0
                or int(row["revision"]) != 1
                or str(row["updated_at"]) != created_at
            ):
                _reject("an inventory balance is not this run's auto-open row")

        # movements：movement_id 主键唯一；每条必须是本 run 某 assignment 的
        # 自动开户 movement（id=inv-mv-initial-<sku>）且逐字段冻结。行数 ==
        # count 且前缀+sku 单射 ⇒ 每个 assignment 恰有一条（无缺失/额外）。
        movement_rows = conn.execute(
            "SELECT movement_id, operation_id, internal_sku, movement_type,"
            " quantity_delta, resulting_balance, reason, actor_id,"
            " idempotency_key, occurred_at, reference_type, reference_id"
            " FROM inventory_movements"
        ).fetchall()
        if len(movement_rows) != count:
            _reject("inventory movement rows do not match this run's sku count")
        for row in movement_rows:
            sku = _sku_open_sku(_SKU_OPEN_MV_ID_PREFIX, str(row["movement_id"]))
            created_at = assignments.get(sku) if sku is not None else None
            if (
                created_at is None
                or str(row["internal_sku"]) != sku
                or str(row["operation_id"]) != _SKU_OPEN_OP_ID_PREFIX + sku
                or str(row["movement_type"]) != _SKU_OPEN_MOVEMENT_TYPE
                or int(row["quantity_delta"]) != 0
                or int(row["resulting_balance"]) != 0
                or str(row["reason"]) != _SKU_OPEN_REASON
                or str(row["actor_id"]) != _SKU_OPEN_ACTOR
                or str(row["idempotency_key"]) != _SKU_OPEN_OP_ID_PREFIX + sku
                or str(row["occurred_at"]) != created_at
                or row["reference_type"] is not None
                or row["reference_id"] is not None
            ):
                _reject("an inventory movement is not this run's auto-open row")

        # operations：operation_id 主键唯一；同上逐字段冻结。
        operation_rows = conn.execute(
            "SELECT operation_id, kind, idempotency_key, request_fingerprint,"
            " occurred_at FROM inventory_operations"
        ).fetchall()
        if len(operation_rows) != count:
            _reject("inventory operation rows do not match this run's sku count")
        for row in operation_rows:
            sku = _sku_open_sku(_SKU_OPEN_OP_ID_PREFIX, str(row["operation_id"]))
            created_at = assignments.get(sku) if sku is not None else None
            if (
                created_at is None
                or str(row["kind"]) != _SKU_OPEN_OPERATION_KIND
                or str(row["idempotency_key"]) != _SKU_OPEN_OP_ID_PREFIX + sku
                or str(row["request_fingerprint"]) != _SKU_OPEN_FINGERPRINT
                or str(row["occurred_at"]) != created_at
            ):
                _reject("an inventory operation is not this run's auto-open row")

    def _require_no_foreign_operational_rows(self, conn: sqlite3.Connection) -> None:
        """MATCHING_RUN：V1 迁移 run 永不写的其余运营/渠道/授权运行态域表必须零行。

        覆盖 migration 11-13 成本/对账/再分配/占用与渠道账号/分配/价格/Listing/
        snapshot/计划/Submission/Job 域，migration 16 新增的账号级渠道媒体上传
        记录（``channel_media_uploads``）以及 migration 17 新增的写入授权记录
        （``write_authorization``）；任一新增行都以稳定 ConfigurationError reason
        ``unknown_target_content`` fail-closed。
        """
        for table in _FOREIGN_OPERATIONAL_TABLES:
            row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
            if int(row[0]) != 0:
                _configuration(
                    reason=R_UNKNOWN_TARGET_CONTENT,
                    message="operational domain rows must not mix with an offline migration target",
                )
        # MATCHING_RUN 续跑目标同样零用户账号行（migration 14）：即使 run evidence
        # 完全匹配，出现任意用户行也必须拒绝（unknown_target_content）。
        self._require_zero_account_domain_rows(conn)
        # MATCHING_RUN 续跑目标同样零写入授权行（migration 17）：即使 run evidence
        # 完全匹配，出现任意 enable-writes 活动授权记录也必须拒绝
        # （unknown_target_content）。
        self._require_zero_authorization_domain_rows(conn)

    @staticmethod
    def _require_zero_rows(
        conn: sqlite3.Connection, tables: tuple[str, ...], message: str
    ) -> None:
        """任一给定业务表存在行 → 稳定 unknown_rows（NEW_EMPTY/MATCHING_RUN 共用）。"""
        for table in tables:
            row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
            if int(row[0]) != 0:
                _conflict(reason=R_UNKNOWN_ROWS, message=message)

    def _require_journal_rows(self, conn: sqlite3.Connection, mutation_ids: set[str]) -> None:
        rows = conn.execute("SELECT mutation_id, operation FROM mutation_journal").fetchall()
        for row in rows:
            if str(row["mutation_id"]) not in mutation_ids or str(row["operation"]) != "product.apply":
                _conflict(reason=R_UNKNOWN_ROWS, message="a journal row is not part of this run")

    def _require_intent_rows(self, conn: sqlite3.Connection, mutation_ids: set[str]) -> None:
        for table in ("mutation_intents", "product_apply_intents"):
            rows = conn.execute(f"SELECT mutation_id FROM {table}").fetchall()
            for row in rows:
                if str(row["mutation_id"]) not in mutation_ids:
                    _conflict(reason=R_UNKNOWN_ROWS, message="an intent row is not part of this run")

    def _require_revision_rows(
        self, conn: sqlite3.Connection, expected_by_key: dict[str, ExpectedProductApply]
    ) -> None:
        expected_by_revision = {product.revision_id: product for product in expected_by_key.values()}
        rows = conn.execute(
            "SELECT revision_id, product_key, mutation_id, revision_number"
            " FROM product_revisions"
        ).fetchall()
        for row in rows:
            product = expected_by_revision.get(str(row["revision_id"]))
            if (
                product is None
                or str(row["product_key"]) != product.product_key
                or str(row["mutation_id"]) != product.mutation_id
                or int(row["revision_number"]) != 1
            ):
                _conflict(reason=R_UNKNOWN_ROWS, message="a revision row is not part of this run")

    def _require_sku_rows(
        self, conn: sqlite3.Connection, expected_by_key: dict[str, ExpectedProductApply]
    ) -> None:
        """SKU 表行归属：每个 Product allocation 必须与期望按
        ``product_key → product_id`` **精确配对**（key 与 id 同属同一期望商品），
        assignment 的 product_id 必须属于该配对集合。"""
        by_product_key = {product.product_key: product for product in expected_by_key.values()}
        allowed_ids = {product.product_id for product in by_product_key.values()}
        allowed_type_keys = {product.product_type_key for product in by_product_key.values()}
        rows = conn.execute("SELECT product_type_key FROM sku_counters").fetchall()
        for row in rows:
            if str(row["product_type_key"]) not in allowed_type_keys:
                _conflict(reason=R_UNKNOWN_ROWS, message="a sku counter row is not part of this run")
        rows = conn.execute("SELECT product_key, product_id FROM sku_product_allocations").fetchall()
        for row in rows:
            product = by_product_key.get(str(row["product_key"]))
            if product is None or product.product_id != str(row["product_id"]):
                _conflict(reason=R_UNKNOWN_ROWS, message="a sku allocation row is not part of this run")
        rows = conn.execute("SELECT product_id FROM sku_assignments").fetchall()
        for row in rows:
            if str(row["product_id"]) not in allowed_ids:
                _conflict(reason=R_UNKNOWN_ROWS, message="a sku assignment row is not part of this run")

    def _require_audit_rows(
        self,
        conn: sqlite3.Connection,
        mutation_ids: set[str],
    ) -> None:
        from commerce_ops.application.mutation.audit import _completion_event_id

        expected_ids = {_completion_event_id(mutation_id) for mutation_id in mutation_ids}
        rows = conn.execute(
            "SELECT event_id, action, object_type, object_id, change_summary FROM audit_events"
        ).fetchall()
        for row in rows:
            event_id = str(row["event_id"])
            if (
                event_id not in expected_ids
                or str(row["action"]) != "product.apply"
                or str(row["object_type"]) != "mutation"
                or str(row["object_id"]) not in mutation_ids
            ):
                _conflict(reason=R_UNKNOWN_ROWS, message="an audit row is not part of this run")
            # 完成审计的 change_summary 属确定性结构；解码损坏即 fail-closed。
            if row["change_summary"] is not None:
                try:
                    summary = json.loads(str(row["change_summary"]))
                    if not isinstance(summary, dict):
                        raise ValueError
                except ValueError as exc:
                    raise ConfigurationError(
                        "an audit change summary is corrupt",
                        details={"reason": R_CORRUPT_TARGET},
                    ) from exc

    # ------------------------------------------------------------ decide

    def _decide_on_database(
        self,
        content: _TargetContent,
        expectation: TargetExpectation,
        expected_by_key: dict[str, ExpectedProductApply],
    ) -> TargetInspection:
        """db 已存在：run 已建档时 MATCHING_RUN；无 run 行时 NEW_EMPTY。"""
        del content, expected_by_key
        conn = _open_read_only(self._database.path)
        try:
            run_row = conn.execute("SELECT count(*) FROM migration_run_intents").fetchone()
        finally:
            conn.close()
        if int(run_row[0]) == 0:
            return TargetInspection(
                verdict=TargetVerdict.NEW_EMPTY, run=expectation.run, items=expectation.items
            )
        stored_run = self._evidence.get_run(expectation.run.run_id)
        if stored_run is None:
            _conflict(reason=R_RUN_IDENTITY_CONFLICT, message="a different migration run exists in the target")
        stored_items = self._evidence.list_items(expectation.run.run_id)
        return TargetInspection(verdict=TargetVerdict.MATCHING_RUN, run=stored_run, items=stored_items)


# ---------------------------------------------------------------------------
# 只读 SQLite 连接（mode=ro；不创建文件）
# ---------------------------------------------------------------------------


def _open_read_only(path: str) -> sqlite3.Connection:
    if not os.path.isfile(path):
        _configuration(reason=R_MISSING_DATABASE, message="the target database file is missing")
    uri = f"file:{quote(os.path.abspath(path), safe='/')}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, autocommit=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
    except sqlite3.Error as exc:
        raise ConfigurationError(
            "the target database could not be opened read-only",
            details={"reason": R_CORRUPT_TARGET},
        ) from exc
    return conn


# ---------------------------------------------------------------------------
# 引导器（新空目标）
# ---------------------------------------------------------------------------


class MigrationTargetBootstrapperImpl:
    """``MigrationTargetBootstrapper`` 的真实实现（幂等布局 + schema 引导）。

    **锁外写入的唯一例外（bootstrap 例外）**：冻结合同要求所有目标写持全局锁，
    但锁文件位于 db 目录内——从未初始化的目标上无法先取锁。因此把**纯受管
    布局/schema 引导**定义为唯一例外：在 guard 判定 NEW_EMPTY（只读）后、取全局
    写锁前，幂等创建受管空目录并把 schema 迁移到当前版本。约束：

    - 只写空目录与 schema，**零业务/evidence/media 写**；
    - 幂等、可重复收敛（含半初始化/并发打断后的重复引导）；
    - 真正写许可仍由 guard 在**锁内**二次复核证明（服务在锁内再次 inspect +
      维护只读复核后才允许 evidence/media/mutation 写入）。
    """

    def __init__(self, paths: object, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        if not hasattr(paths, "initialize"):
            raise TypeError("paths must provide initialize()")
        self._paths = paths
        self._database = database

    def ensure_initialized(self) -> None:
        """幂等初始化目标（布局 + schema）。

        注意：``DataPaths.initialize`` 逐目录创建，中途失败可能留下**部分空目录**
        （无业务内容）；本方法**不声称**失败整体回滚/不留半态——幂等重复调用
        （或并发下的另一次引导）会把缺目录补齐并把 schema 原子迁移到当前版本，
        不存在业务/evidence/media 半态。失败统一上抛稳定错误。
        """
        try:
            self._paths.initialize()
            self._database.migrate()
        except (CommerceOpsError, sqlite3.Error) as exc:
            if isinstance(exc, CommerceOpsError):
                raise
            raise ConfigurationError(
                "the migration target could not be initialized",
                details={"reason": R_CORRUPT_TARGET},
            ) from exc


__all__ = [
    "MigrationTargetSqliteFilesGuard",
    "MigrationTargetBootstrapperImpl",
    "R_UNKNOWN_TARGET_CONTENT",
    "R_UNKNOWN_ROWS",
    "R_SCHEMA_MISMATCH",
    "R_RUN_IDENTITY_CONFLICT",
    "R_RUN_ITEMS_CONFLICT",
    "R_MULTIPLE_RUNS",
    "R_CORRUPT_TARGET",
    "R_TARGET_SYMLINK",
    "R_TARGET_ROOT_MISMATCH",
    "R_DATABASE_PATH_MISMATCH",
]
