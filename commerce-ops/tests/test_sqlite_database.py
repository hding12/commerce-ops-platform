"""SQLite 基础设施（连接/事务/迁移/完整性检查）测试（S1-02）。"""

from __future__ import annotations

import datetime as dt
import sqlite3
import threading

import pytest

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ErrorCode,
)
from commerce_ops.infrastructure.sqlite import (
    ForeignKeyViolation,
    IntegrityIssue,
    SQLiteDatabase,
    get_migrations,
)
from commerce_ops.infrastructure.sqlite import migrations as migrations_module
from commerce_ops.infrastructure.sqlite.migrations import SchemaMigration

_FIXED_TS = "2026-01-01T00:00:00.000000+00:00"
_HEX64 = "a" * 64

# 当前尾部版本由注册表动态确定（本文件负责当前尾版本的总注册表断言，已发布
# v1–v14 的历史断言不改写；migration 14 只做尾部连续追加，migration 15 把
# migration 12 三张 reallocation plan 表的无条件 no-delete trigger 替换为
# guarded delete：仅未启动（DRAFT/APPROVED）且无 occupancy_change_history 的
# 计划可在单事务内按子表到父表顺序删除。migration 16（S7-01g3）追加
# channel_media_uploads 单张 STRICT 表与三类 trigger；migration 17（S7-05A）追加
# 平台唯一活动写入授权单行表 write_authorization（无 trigger）。
_TAIL_MIGRATIONS = tuple(migration.version for migration in get_migrations())
_V6_NAME = "create-product-v1-migration-evidence"
_V7_NAME = "create-intake-sessions"
_V8_NAME = "create-initial-hero-versions"
_V9_NAME = "create-product-gallery-assets"
_V10_NAME = "enable-independent-media-mutations"
_V11_NAME = "create-inventory-ledger-and-purchase-cost"
_V12_NAME = "create-channel-allocations-and-reallocation"
_V13_NAME = "create-channel-account-listing-submission-storage"
_V14_NAME = "create-user-accounts"
_V15_NAME = "enable-discard-of-unstarted-reallocation-plans"
_V16_NAME = "create-channel-media-uploads"
_V17_NAME = "create-write-authorization"
_EVIDENCE_TABLES = {"migration_run_intents", "migration_product_evidence"}
_EVIDENCE_TRIGGERS = {
    "migration_run_intents_no_rewrite",
    "migration_run_intents_status_transition",
    "migration_run_intents_require_all_products",
    "migration_run_intents_terminal_immutable",
    "migration_run_intents_no_delete",
    "migration_product_evidence_no_rewrite",
    "migration_product_evidence_status_transition",
    "migration_product_evidence_terminal_immutable",
    "migration_product_evidence_no_delete",
}

# S3-03D migration 8 追加的 Hero 表/trigger。
_HERO_TABLES = {
    "product_initial_hero_intents",
    "hero_versions",
    "hero_version_bindings",
}
_HERO_TRIGGERS = {
    "product_initial_hero_intents_no_update",
    "product_initial_hero_intents_no_delete",
    "hero_versions_no_rewrite",
    "hero_versions_draft_only_insert",
    "hero_versions_status_transition",
    "hero_versions_non_draft_frozen",
    "hero_versions_terminal_no_delete",
    "hero_version_bindings_draft_parent_insert",
    "hero_version_bindings_no_update",
    "hero_version_bindings_draft_parent_delete",
}

# S4-02C1 migration 9 追加的 Gallery 表/trigger。
_GALLERY_TABLES = {
    "media_asset_facts",
    "product_gallery_assets",
}
_GALLERY_TRIGGERS = {
    "media_asset_facts_no_update",
    "media_asset_facts_no_delete",
    "product_gallery_assets_no_update",
    "product_gallery_assets_no_delete",
}

# S4-02F1 migration 10 追加/重建：media_mutations 终态台账表 + append-only
# trigger，以及 hero_versions 重建新增的两个来源身份 trigger。
_V10_ADDED_TABLES = {
    "media_mutations",
}
_V10_ADDED_TRIGGERS = {
    "media_mutations_no_update",
    "media_mutations_no_delete",
    "hero_versions_hero_source_identity_insert",
    "hero_versions_hero_source_identity_update",
}

# S5-01B migration 11 追加的库存/采购成本表与 trigger（inventory_operations /
# inventory_movements / inventory_balances / purchase_cost_records + 开户 trigger）。
_V11_ADDED_TABLES = {
    "inventory_operations",
    "inventory_movements",
    "inventory_balances",
    "purchase_cost_records",
}
_V11_ADDED_TRIGGERS = {
    "inventory_operations_no_update",
    "inventory_operations_no_delete",
    "inventory_movements_no_update",
    "inventory_movements_no_delete",
    "inventory_balances_no_delete",
    "purchase_cost_records_no_update",
    "purchase_cost_records_no_delete",
    "sku_assignments_open_inventory_ledger",
}

# S5-02B migration 12 追加的渠道占用/重分配/对账表与 trigger（六表 + append-only/
# no-delete trigger；见 test_inventory_allocation_schema.py 的逐表断言）。
_V12_ADDED_TABLES = {
    "channel_allocations",
    "occupancy_change_history",
    "reallocation_plans",
    "reallocation_plan_steps",
    "reallocation_plan_history",
    "reconcile_evidence",
}
_V12_ADDED_TRIGGERS = {
    "channel_allocations_no_delete",
    "occupancy_change_history_no_update",
    "occupancy_change_history_no_delete",
    "reallocation_plans_no_delete",
    "reallocation_plan_steps_no_update",
    "reallocation_plan_steps_no_delete",
    "reallocation_plan_history_no_update",
    "reallocation_plan_history_no_delete",
    "reconcile_evidence_no_update",
    "reconcile_evidence_no_delete",
}

# S6-04A migration 13 追加的渠道运营表与 trigger（11 表；见
# test_channel_schema_migration.py 的逐表断言）。
_V13_ADDED_TABLES = {
    "channel_accounts",
    "channel_price_records",
    "listing_plans",
    "listing_plan_snapshots",
    "listing_plan_members",
    "channel_listings",
    "channel_listing_members",
    "submissions",
    "submission_attempts",
    "channel_jobs",
    "channel_observed_snapshots",
}
_V13_ADDED_TRIGGERS = {
    "channel_accounts_no_rewrite",
    "channel_accounts_no_delete",
    "channel_price_records_no_update",
    "channel_price_records_no_delete",
    "listing_plans_no_rewrite",
    "listing_plans_guarded_delete",
    "listing_plan_snapshots_no_update",
    "listing_plan_snapshots_no_delete",
    "listing_plan_members_no_update",
    "listing_plan_members_no_delete",
    "channel_listings_no_rewrite",
    "channel_listings_external_id_once",
    "channel_listings_no_delete",
    "channel_listing_members_no_rewrite",
    "channel_listing_members_external_id_once",
    "channel_listing_members_no_delete",
    "submissions_no_rewrite",
    "submissions_draft_only_delete",
    "submission_attempts_no_update",
    "submission_attempts_no_delete",
    "channel_jobs_no_rewrite",
    "channel_jobs_no_delete",
    "channel_observed_snapshots_no_delete",
}

# S7-01B migration 14 追加的 users 用户权威表与身份不可改写/禁删 trigger。
_V14_ADDED_TABLES = {
    "users",
}
_V14_ADDED_TRIGGERS = {
    "users_username_immutable",
    "users_no_delete",
}

# migration 15 不新增表，只把 migration 12 建在三张 reallocation plan 表上的无条件
# no-delete trigger 替换为 guarded delete（执行态/终态/有命令历史计划仍 fail-closed）。
_V15_DROPPED_TRIGGERS = frozenset(
    {
        "reallocation_plans_no_delete",
        "reallocation_plan_steps_no_delete",
        "reallocation_plan_history_no_delete",
    }
)
_V15_ADDED_TRIGGERS = frozenset(
    {
        "reallocation_plans_guarded_delete",
        "reallocation_plan_steps_guarded_delete",
        "reallocation_plan_history_guarded_delete",
    }
)

# S7-01g3 migration 16 追加的 channel_media_uploads STRICT 单表与三类 trigger；
# migration 17（S7-05A create-write-authorization）追加平台唯一活动写入授权单行表
# write_authorization（不新增 trigger）。
_V16_ADDED_TABLES = {
    "channel_media_uploads",
}
_V16_ADDED_TRIGGERS = frozenset(
    {
        "channel_media_uploads_pending_only_insert",
        "channel_media_uploads_no_delete",
        "channel_media_uploads_settle_only_update",
    }
)
_V17_ADDED_TABLES = {
    "write_authorization",
}
_V20_ADDED_TABLES = {
    "catalog_taxonomy_state",
    "catalog_categories",
    "catalog_classifications",
    "catalog_classification_idempotency",
}
_V20_ADDED_TRIGGERS = {"catalog_categories_no_delete"}
_V21_ADDED_TABLES = {"machine_credentials", "machine_credential_audit"}
_V22_ADDED_TABLES = {"channel_command_idempotency"}
_V23_ADDED_TABLES = {
    "size_grid_drafts", "size_grid_managed", "size_grid_operations",
    "size_grid_local_idempotency",
}
_V24_ADDED_TABLES = {"intake_deferred_reviews", "intake_deferred_review_idempotency"}
_V25_ADDED_TABLES = {"ads_account_grants", "ads_access_idempotency", "ads_read_snapshots"}
_V26_ADDED_TABLES = {
    "inventory_distributions", "inventory_distribution_history",
    "inventory_distribution_idempotency",
}
_V27_ADDED_TABLES = {
    "sales_orders", "sales_shipments", "sales_sync_state", "sales_item_picture_cache",
    "sales_shipment_refresh_failures", "sales_machine_account_grants",
    "sales_machine_grant_idempotency",
}
_V28_ADDED_TABLES = {"sales_shipment_contents"}
_V29_ADDED_TABLES = {
    "sales_resource_snapshots", "sales_resource_observations", "sales_order_archive_refresh",
}
_V30_ADDED_TABLES = {"sales_inventory_orders", "sales_inventory_order_items"}
_V31_ADDED_TABLES = {"sales_history_tasks"}
_V32_ADDED_TABLES = {
    "sales_aftersales_sync_state", "sales_aftersales_cases", "sales_aftersales_snapshots",
    "sales_aftersales_observations",
}
_V33_ADDED_TABLES = {"external_listing_associations", "external_listing_association_idempotency"}
_V34_ADDED_TABLES = {
    "sales_packaging_identities", "sales_packaging_versions", "sales_packaging_idempotency",
}
_V36_ADDED_TABLES = {"channel_link_occupancy", "channel_link_occupancy_effects"}
_V37_ADDED_TABLES = {"fixed_bundle_identities", "fixed_bundle_versions"}
_V38_ADDED_TABLES = {"fixed_bundle_plan_members", "fixed_bundle_listing_members"}
_V39_ADDED_TABLES = {"fixed_bundle_channel_occupancy", "fixed_bundle_channel_occupancy_effects"}
_V40_ADDED_TABLES = {"sales_inventory_bundle_facts"}
_V41_ADDED_TABLES = {"fixed_bundle_distribution_occupancy_effects"}
# Migrations 42..49 add these frozen tables; keep this list explicit so a new
# migration table cannot silently become part of the expected schema.
_V42_ADDED_TABLES = {
    "promotions_plans", "promotions_idempotency", "promotions_item_locks", "promotions_audit",
}
_V43_ADDED_TABLES = {
    "direct_stock_plans", "direct_stock_idempotency", "direct_stock_confirmation_idempotency",
    "direct_stock_locks", "direct_stock_audit",
}
_V44_ADDED_TABLES = {
    "costing_account_rules", "costing_rule_idempotency", "costing_rule_history",
    "costing_estimates", "costing_estimate_idempotency",
}
_V45_ADDED_TABLES = {
    "sales_order_discount_snapshots", "sales_order_discount_observations",
}
_V46_ADDED_TABLES = {
    "published_content_plans", "published_content_idempotency",
    "published_content_confirmation_idempotency", "published_content_locks",
    "published_content_audit",
}
_V47_ADDED_TABLES = {
    "channel_media_retry_intents", "channel_media_upload_attempts",
}
_V48_ADDED_TABLES = {"optional_attribute_tasks"}
_V49_ADDED_TABLES = {
    "ads_analytics_runs", "ads_analytics_segments", "ads_dataset_versions",
    "ads_daily_versions", "ads_daily_heads", "ads_analytics_fences",
}
_V50_ADDED_TABLES = {"channel_plan_drafts", "channel_plan_draft_idempotency"}
_V51_ADDED_TABLES = {"channel_publish_recoveries"}
_V52_ADDED_TABLES = {
    "existing_listing_binding_migrations", "existing_listing_binding_versions",
    "existing_listing_binding_occupancy", "existing_listing_binding_occupancy_effects",
    "existing_listing_binding_effects", "existing_listing_binding_idempotency",
}
_V53_ADDED_TABLES = {
    "existing_listing_binding_batch_migrations", "existing_listing_binding_batch_sources",
    "existing_listing_binding_batch_versions", "existing_listing_binding_batch_components",
    "existing_listing_binding_batch_occupancy", "existing_listing_binding_batch_occupancy_effects",
    "existing_listing_binding_batch_idempotency",
}
_V42_ADDED_TRIGGERS = {"promotions_audit_no_update", "promotions_audit_no_delete"}
_V43_ADDED_TRIGGERS = {
    "direct_stock_idempotency_no_update", "direct_stock_idempotency_no_delete",
    "direct_stock_confirmation_idempotency_no_update",
    "direct_stock_confirmation_idempotency_no_delete",
    "direct_stock_audit_no_update", "direct_stock_audit_no_delete",
}
_V44_ADDED_TRIGGERS = {
    "costing_estimates_no_update", "costing_estimates_no_delete",
    "costing_rule_history_no_update", "costing_rule_history_no_delete",
    "costing_rule_idempotency_no_update", "costing_rule_idempotency_no_delete",
    "costing_estimate_idempotency_no_update", "costing_estimate_idempotency_no_delete",
}
_V45_ADDED_TRIGGERS = {
    "sales_order_discount_snapshots_no_update", "sales_order_discount_snapshots_no_delete",
    "sales_order_discount_observations_no_update", "sales_order_discount_observations_no_delete",
}
_V46_ADDED_TRIGGERS = {
    "published_content_idempotency_no_update", "published_content_idempotency_no_delete",
    "published_content_confirmation_idempotency_no_update",
    "published_content_confirmation_idempotency_no_delete",
    "published_content_audit_no_update", "published_content_audit_no_delete",
}
_V47_ADDED_TRIGGERS = {
    "channel_media_retry_intents_no_rewrite", "channel_media_retry_intents_no_delete",
    "channel_media_upload_attempts_insert_pending", "channel_media_upload_attempts_settle_only",
    "channel_media_upload_attempts_no_delete",
}
_V48_ADDED_TRIGGERS = {
    "optional_attribute_task_identity_immutable", "optional_attribute_task_status_transition",
    "optional_attribute_task_no_delete",
}
_V49_ADDED_TRIGGERS = {
    "ads_daily_versions_no_update", "ads_daily_versions_no_delete",
    "ads_dataset_versions_no_update", "ads_dataset_versions_no_delete",
}
_V50_ADDED_TRIGGERS = {
    "channel_plan_draft_identity_immutable", "channel_plan_draft_no_delete",
    "channel_plan_draft_idempotency_no_update", "channel_plan_draft_idempotency_no_delete",
}
_V51_ADDED_TRIGGERS = {
    "channel_publish_recovery_identity_immutable", "channel_publish_recovery_no_delete",
}
_V52_ADDED_TRIGGERS = {
    "existing_listing_binding_migrations_no_update", "existing_listing_binding_migrations_no_delete",
    "existing_listing_binding_versions_no_update", "existing_listing_binding_versions_no_delete",
    "existing_listing_binding_occupancy_no_update", "existing_listing_binding_occupancy_no_delete",
    "existing_listing_binding_occupancy_effects_no_update", "existing_listing_binding_occupancy_effects_no_delete",
    "existing_listing_binding_effects_no_update", "existing_listing_binding_effects_no_delete",
    "existing_listing_binding_idempotency_no_update", "existing_listing_binding_idempotency_no_delete",
    "existing_listing_binding_order_pair_check", "existing_listing_binding_order_update_pair_check",
}
_V53_ADDED_TRIGGERS = {
    "batch_binding_sales_item_pair_check", "batch_binding_sales_item_insert_pair_check",
    "batch_binding_sales_item_immutable", "batch_binding_sales_fact_immutable",
    "existing_listing_binding_batch_migrations_no_update", "existing_listing_binding_batch_migrations_no_delete",
    "existing_listing_binding_batch_sources_no_update", "existing_listing_binding_batch_sources_no_delete",
    "existing_listing_binding_batch_versions_no_update", "existing_listing_binding_batch_versions_no_delete",
    "existing_listing_binding_batch_components_no_update", "existing_listing_binding_batch_components_no_delete",
    "existing_listing_binding_batch_occupancy_no_update", "existing_listing_binding_batch_occupancy_no_delete",
    "existing_listing_binding_batch_occupancy_effects_no_update", "existing_listing_binding_batch_occupancy_effects_no_delete",
    "existing_listing_binding_batch_idempotency_no_update", "existing_listing_binding_batch_idempotency_no_delete",
}
# Versions 54-57 are additive; keep this exact inventory current without changing old DDL.
_V54_ADDED_TABLES = {"channel_public_media_references"}
_V55_ADDED_TABLES = {"hero_color_media_bindings"}
_V56_ADDED_TABLES = {"paris_sales_suborders", "paris_sales_sync_state"}
_V59_ADDED_TABLES = {"product_performance_cursor","product_performance_days"}
_V58_ADDED_TABLES = {"hero_usage_plans"}
_V57_ADDED_TABLES = {"finance_sync_jobs", "finance_month_snapshots", "finance_month_current"}
_LATER_ADDED_TABLES = (
    _V21_ADDED_TABLES | _V22_ADDED_TABLES | _V23_ADDED_TABLES | _V24_ADDED_TABLES
    | _V25_ADDED_TABLES | _V26_ADDED_TABLES | _V27_ADDED_TABLES | _V28_ADDED_TABLES
    | _V29_ADDED_TABLES | _V30_ADDED_TABLES | _V31_ADDED_TABLES | _V32_ADDED_TABLES
    | _V33_ADDED_TABLES | _V34_ADDED_TABLES | _V36_ADDED_TABLES
    | _V37_ADDED_TABLES | _V38_ADDED_TABLES | _V39_ADDED_TABLES | _V40_ADDED_TABLES | _V41_ADDED_TABLES
    | _V42_ADDED_TABLES | _V43_ADDED_TABLES | _V44_ADDED_TABLES | _V45_ADDED_TABLES
    | _V46_ADDED_TABLES | _V47_ADDED_TABLES | _V48_ADDED_TABLES | _V49_ADDED_TABLES
    | _V50_ADDED_TABLES | _V51_ADDED_TABLES | _V52_ADDED_TABLES | _V53_ADDED_TABLES
    | _V54_ADDED_TABLES | _V55_ADDED_TABLES | _V56_ADDED_TABLES | _V57_ADDED_TABLES | _V58_ADDED_TABLES | _V59_ADDED_TABLES | {"product_visit_schedule"}
    | {"sales_feedback", "machine_grants", "machine_refresh_history", "machine_grant_events", "web_grant_requests"}
    | {"stock_refresh", "stock_cooldown", "stock_budget", "stock_requests", "stock_readback"}
)
_LATER_ADDED_TRIGGERS = {
    "grant_fixed", "grant_owner_change", "grant_event_fixed", "grant_event_keep",
    "stock_event_insert", "stock_event_update",
    "public_media_reference_no_update", "public_media_reference_no_delete",
    "hero_color_media_insert_draft", "hero_color_media_delete_draft", "hero_color_media_no_update",
    "finance_month_snapshots_no_update", "finance_month_snapshots_no_delete",
    "fixed_bundle_distribution_occupancy_effect_no_update",
    "fixed_bundle_distribution_occupancy_effect_no_delete",
    "machine_credentials_identity_immutable", "machine_credentials_no_delete",
    "machine_credential_audit_no_update", "machine_credential_audit_no_delete",
    "channel_command_idempotency_no_update", "channel_command_idempotency_no_delete",
    "intake_deferred_review_idempotency_no_update", "intake_deferred_review_idempotency_no_delete",
    "ads_account_grants_no_delete", "ads_access_idempotency_no_update",
    "ads_access_idempotency_no_delete", "inventory_distributions_identity_immutable",
    "inventory_distributions_no_delete", "inventory_distribution_history_no_update",
    "inventory_distribution_history_no_delete", "inventory_distribution_idempotency_no_update",
    "inventory_distribution_idempotency_no_delete", "sales_machine_grant_idempotency_no_update",
    "sales_machine_grant_idempotency_no_delete", "sales_resource_snapshots_no_update",
    "sales_resource_snapshots_no_delete", "sales_resource_observations_no_update",
    "sales_resource_observations_no_delete", "sales_inventory_orders_facts_immutable",
    "sales_inventory_orders_no_delete", "sales_inventory_items_facts_immutable",
    "sales_inventory_items_no_delete", "sales_history_task_identity_immutable",
    "sales_history_task_no_delete", "sales_aftersales_snapshots_no_update",
    "sales_aftersales_snapshots_no_delete", "sales_aftersales_observations_no_update",
    "sales_aftersales_observations_no_delete", "external_association_listing_no_duplicate",
    "channel_listing_no_association_duplicate", "channel_listing_no_association_duplicate_update",
    "sales_packaging_versions_immutable_update", "sales_packaging_versions_immutable_delete",
    "sales_packaging_hero_product_guard", "sales_packaging_identity_product_guard",
    "sales_packaging_identity_immutable", "sales_packaging_identity_no_delete",
    "sales_packaging_current_version_exists", "sales_packaging_idempotency_immutable_update",
    "sales_packaging_idempotency_immutable_delete", "channel_link_occupancy_identity_immutable",
    "channel_link_occupancy_no_delete", "channel_link_occupancy_effects_no_update",
    "channel_link_occupancy_effects_no_delete",
    "fixed_bundle_versions_immutable_update", "fixed_bundle_versions_immutable_delete",
    "fixed_bundle_version_identity_product_guard", "fixed_bundle_identity_immutable",
    "fixed_bundle_identity_no_delete", "fixed_bundle_current_version_exists",
    "fixed_bundle_plan_member_insert_guard", "fixed_bundle_plan_member_no_update",
    "fixed_bundle_plan_member_no_delete", "listing_plan_member_no_bundle_mix",
    "fixed_bundle_listing_member_insert_guard", "fixed_bundle_listing_member_identity_immutable",
    "fixed_bundle_listing_member_external_id_once", "fixed_bundle_listing_member_no_delete",
    "channel_listing_member_no_bundle_mix", "fixed_bundle_occupancy_no_delete",
    "fixed_bundle_occupancy_effect_no_update", "fixed_bundle_occupancy_effect_no_delete",
    "sales_inventory_bundle_facts_no_update", "sales_inventory_bundle_facts_no_delete",
    *_V42_ADDED_TRIGGERS, *_V43_ADDED_TRIGGERS, *_V44_ADDED_TRIGGERS,
    *_V45_ADDED_TRIGGERS, *_V46_ADDED_TRIGGERS, *_V47_ADDED_TRIGGERS,
    *_V48_ADDED_TRIGGERS, *_V49_ADDED_TRIGGERS, *_V50_ADDED_TRIGGERS,
    *_V51_ADDED_TRIGGERS, *_V52_ADDED_TRIGGERS, *_V53_ADDED_TRIGGERS,
}


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "infra.db")


def _raw(path: str, *, foreign_keys: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(path, autocommit=True)
    if foreign_keys:
        conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _seed_raw_mutation(path: str, mutation_id: str = "mut-1") -> None:
    conn = _raw(path)
    try:
        conn.execute(
            "INSERT INTO mutation_journal (mutation_id, operation, status, idempotency_key,"
            " payload_ref, created_at, updated_at, completed_at, needs_review_reason)"
            " VALUES (?, 'product.apply', 'pending', NULL, NULL, ?, ?, NULL, NULL)",
            (mutation_id, _FIXED_TS, _FIXED_TS),
        )
    finally:
        conn.close()


def _tables(path: str) -> set[str]:
    conn = _raw(path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {str(row[0]) for row in rows}
    finally:
        conn.close()


def _triggers(path: str) -> set[str]:
    conn = _raw(path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger'"
        ).fetchall()
        return {str(row[0]) for row in rows}
    finally:
        conn.close()


def _ledger(path: str) -> list[tuple[int, str, str]]:
    conn = _raw(path)
    try:
        rows = conn.execute(
            "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()
        return [(int(r[0]), str(r[1]), str(r[2])) for r in rows]
    finally:
        conn.close()


# ------------------------------------------------------------ 路径与构造


def test_database_requires_explicit_path() -> None:
    with pytest.raises(ConfigurationError):
        SQLiteDatabase(None)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError):
        SQLiteDatabase(123)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError):
        SQLiteDatabase("   ")
    with pytest.raises(ConfigurationError):
        SQLiteDatabase("bad\npath")


def test_database_path_is_stripped_to_canonical_value(tmp_path) -> None:
    target = str(tmp_path / "ok.db")
    db = SQLiteDatabase(f"  {target}  ")
    assert db.path == target  # 返回 stripped 规范值
    assert SQLiteDatabase("\t" + target + "\t").path == target
    with pytest.raises(ConfigurationError):
        SQLiteDatabase("   ")


def test_database_accepts_pathlike_and_validates_busy_timeout(tmp_path) -> None:
    db = SQLiteDatabase(tmp_path / "ok.db")
    assert db.path == str(tmp_path / "ok.db")
    assert SQLiteDatabase(str(tmp_path / "x.db"), busy_timeout_ms=0).path == str(tmp_path / "x.db")
    for bad in (True, -1, "5000", 1.5):
        with pytest.raises(ConfigurationError):
            SQLiteDatabase(str(tmp_path / "x.db"), busy_timeout_ms=bad)  # type: ignore[arg-type]


# ------------------------------------------------------------ 连接 factory


def test_connect_returns_independent_connections_with_required_pragmas(db_path) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    first = db.connect()
    second = db.connect()
    try:
        assert first is not second
        assert not first.in_transaction
        assert int(first.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
        assert int(first.execute("PRAGMA busy_timeout").fetchone()[0]) == 5_000
        assert int(second.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
        # 行工厂支持按列名读取
        row = first.execute(
            "SELECT version, name FROM schema_migrations WHERE version = 1"
        ).fetchone()
        assert row["version"] == 1
        assert row["name"].startswith("create-")
    finally:
        first.close()
        second.close()


# ------------------------------------------------------------ 事务助手


def test_transaction_commits_on_success_and_rolls_back_on_error(db_path) -> None:
    db = SQLiteDatabase(db_path)
    conn = _raw(db_path)
    conn.execute("CREATE TABLE scratch (v TEXT)")
    conn.close()

    c1 = db.connect()
    try:
        with db.transaction(c1):
            c1.execute("INSERT INTO scratch VALUES ('kept')")
        assert not c1.in_transaction
        # 提交对其他连接可见
        other = _raw(db_path)
        try:
            assert other.execute("SELECT count(*) FROM scratch").fetchone()[0] == 1
        finally:
            other.close()

        with pytest.raises(RuntimeError, match="boom"):
            with db.transaction(c1):
                c1.execute("INSERT INTO scratch VALUES ('discarded')")
                raise RuntimeError("boom")
        assert not c1.in_transaction
        other = _raw(db_path)
        try:
            assert other.execute("SELECT count(*) FROM scratch").fetchone()[0] == 1
        finally:
            other.close()
    finally:
        c1.close()


def test_transaction_rejects_nesting_and_leaves_no_open_transaction(db_path) -> None:
    db = SQLiteDatabase(db_path)
    conn = _raw(db_path)
    conn.execute("CREATE TABLE scratch (v TEXT)")
    conn.close()
    c1 = db.connect()
    try:
        with db.transaction(c1):
            with pytest.raises(CommerceOpsError):
                with db.transaction(c1):
                    c1.execute("INSERT INTO scratch VALUES ('x')")
        assert not c1.in_transaction
    finally:
        c1.close()


# ------------------------------------------------------------ 迁移


def test_migrate_is_idempotent_and_creates_only_frozen_tables(db_path) -> None:
    db = SQLiteDatabase(db_path)
    assert db.schema_version() == 0
    assert db.migrate() == _TAIL_MIGRATIONS
    assert db.schema_version() == _TAIL_MIGRATIONS[-1]
    # S1-02 三张表 + S1-05A 两张表 + S1-04C2B 一张表 + S2-02B 三张表
    # + S2-04C2 product_apply_intents + S2-04C3A 迁移运行证据两表
    # + S3-03B intake_sessions + S3-03D 初始 Hero 三表 + S4-02C1 Gallery 两表
    # + S4-02F1 media_mutations 台账表 + S5-01B 库存/采购成本四表
    # + S5-02B 渠道占用/重分配/对账六表 + S7-01g3 channel_media_uploads
    # + S7-05A write_authorization + migration 20..53 后续表；trigger 不属于 table
    assert _tables(db_path) == {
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
        "intake_sessions",
    } | _EVIDENCE_TABLES | _HERO_TABLES | _GALLERY_TABLES | _V10_ADDED_TABLES \
        | _V11_ADDED_TABLES | _V12_ADDED_TABLES | _V13_ADDED_TABLES | _V14_ADDED_TABLES \
        | _V16_ADDED_TABLES | _V17_ADDED_TABLES | _V20_ADDED_TABLES \
        | _LATER_ADDED_TABLES | {"product_structure_intents"}
    assert _triggers(db_path) == {
        "audit_events_no_update",
        "audit_events_no_delete",
        "mutation_intents_no_update",
        "mutation_intents_no_delete",
        "sku_product_allocations_no_update",
        "sku_product_allocations_no_delete",
        "sku_assignments_no_update",
        "sku_assignments_no_delete",
        "product_apply_intents_no_update",
        "product_apply_intents_no_delete",
    } | _EVIDENCE_TRIGGERS | _HERO_TRIGGERS | _GALLERY_TRIGGERS \
        | _V10_ADDED_TRIGGERS | _V11_ADDED_TRIGGERS \
        | (_V12_ADDED_TRIGGERS - _V15_DROPPED_TRIGGERS) \
        | _V15_ADDED_TRIGGERS | _V13_ADDED_TRIGGERS | _V14_ADDED_TRIGGERS | _V16_ADDED_TRIGGERS \
        | _V20_ADDED_TRIGGERS | _LATER_ADDED_TRIGGERS \
        | {"product_structure_intents_no_update", "product_structure_intents_no_delete"}
    assert db.migrate() == ()  # 幂等：重复执行不重复写
    ledger = _ledger(db_path)
    assert len(ledger) == len(_TAIL_MIGRATIONS)
    version, name, checksum = ledger[0]
    assert version == 1
    assert name == "create-mutation-journal-and-product-revisions"
    registered = get_migrations()
    assert registered[0].version == 1
    assert checksum == registered[0].checksum
    assert name == registered[0].name
    version, name, checksum = ledger[1]
    assert version == 2
    assert name == "create-audit-and-system-state"
    assert registered[1].version == 2
    assert checksum == registered[1].checksum
    assert name == registered[1].name
    version, name, checksum = ledger[2]
    assert version == 3
    assert name == "create-mutation-intents"
    assert registered[2].version == 3
    assert checksum == registered[2].checksum
    assert name == registered[2].name
    version, name, checksum = ledger[3]
    assert version == 4
    assert name == "create-sku-registry"
    assert registered[3].version == 4
    assert checksum == registered[3].checksum
    assert name == registered[3].name
    # 追加的 migration 5 同样稳定登记（不改写 1-4）。
    version, name, checksum = ledger[4]
    assert version == 5
    assert name == "create-product-apply-intents"
    assert registered[4].version == 5
    assert checksum == registered[4].checksum
    assert name == registered[4].name
    # 追加的 migration 6 同样稳定登记（不改写 1-5）。
    version, name, checksum = ledger[5]
    assert version == 6
    assert name == _V6_NAME
    assert registered[5].version == 6
    assert checksum == registered[5].checksum
    assert name == registered[5].name
    # 追加的 migration 7 同样稳定登记（不改写 1-6）。
    version, name, checksum = ledger[6]
    assert version == 7
    assert name == _V7_NAME
    assert registered[6].version == 7
    assert checksum == registered[6].checksum
    assert name == registered[6].name
    # 追加的 migration 8 同样稳定登记（不改写 1-7）。
    version, name, checksum = ledger[7]
    assert version == 8
    assert name == _V8_NAME
    assert registered[7].version == 8
    assert checksum == registered[7].checksum
    assert name == registered[7].name
    # 追加的 migration 9 同样稳定登记（不改写 1-8）。
    version, name, checksum = ledger[8]
    assert version == 9
    assert name == _V9_NAME
    assert registered[8].version == 9
    assert checksum == registered[8].checksum
    assert name == registered[8].name
    # 追加的 migration 10 同样稳定登记（不改写 1-9）。
    version, name, checksum = ledger[9]
    assert version == 10
    assert name == _V10_NAME
    assert registered[9].version == 10
    assert checksum == registered[9].checksum
    assert name == registered[9].name
    # 追加的 migration 11 同样稳定登记（不改写 1-10）。
    version, name, checksum = ledger[10]
    assert version == 11
    assert name == _V11_NAME
    assert registered[10].version == 11
    assert checksum == registered[10].checksum
    assert name == registered[10].name
    # 追加的 migration 12 同样稳定登记（不改写 1-11）。
    version, name, checksum = ledger[11]
    assert version == 12
    assert name == _V12_NAME
    assert registered[11].version == 12
    assert checksum == registered[11].checksum
    assert name == registered[11].name
    # 追加的 migration 13（S6-04A）同样稳定登记（不改写 1-12）。
    version, name, checksum = ledger[12]
    assert version == 13
    assert name == _V13_NAME
    assert registered[12].version == 13
    assert checksum == registered[12].checksum
    assert name == registered[12].name
    # 追加的 migration 14（S7-01B users）同样稳定登记（不改写 1-13）。
    version, name, checksum = ledger[13]
    assert version == 14
    assert name == _V14_NAME
    assert registered[13].version == 14
    assert checksum == registered[13].checksum
    assert name == registered[13].name
    # 追加的 migration 15（guarded plan delete）同样稳定登记（不改写 1-14）。
    version, name, checksum = ledger[14]
    assert version == 15
    assert name == _V15_NAME
    assert registered[14].version == 15
    assert checksum == registered[14].checksum
    assert name == registered[14].name
    # 追加的 migration 16（S7-01g3 channel media uploads）同样稳定登记（不改写 1-15）。
    version, name, checksum = ledger[15]
    assert version == 16
    assert name == _V16_NAME
    assert registered[15].version == 16
    assert checksum == registered[15].checksum
    assert name == registered[15].name
    # 追加的 migration 17（S7-05A write_authorization）同样稳定登记（不改写 1-16）。
    version, name, checksum = ledger[16]
    assert version == 17
    assert name == _V17_NAME
    assert registered[16].version == 17
    assert checksum == registered[16].checksum
    assert name == registered[16].name

    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT applied_at FROM schema_migrations WHERE version = 1"
        ).fetchone()
        parsed = dt.datetime.fromisoformat(str(row[0]))
        assert parsed.tzinfo is not None
        assert parsed.utcoffset() == dt.timedelta(0)
    finally:
        conn.close()


def test_migrate_fails_closed_on_unknown_higher_version(db_path) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    conn = _raw(db_path)
    conn.execute(
        "INSERT INTO schema_migrations (version, name, checksum, applied_at) VALUES (?, ?, ?, ?)",
        (99, "future-version", "f" * 64, _FIXED_TS),
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        db.migrate()
    error = exc_info.value
    assert error.code is ErrorCode.CONFIGURATION
    assert error.details["reason"] == "unknown_schema_version"
    assert str(db_path) not in str(error)
    assert str(db_path) not in repr(error)
    # fail-closed：台账保持原状，没有部分写入
    assert [row[0] for row in _ledger(db_path)] == [
        *_TAIL_MIGRATIONS, 99,
    ]


def test_migrate_fails_closed_on_checksum_drift(db_path) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    conn = _raw(db_path)
    conn.execute(
        "UPDATE schema_migrations SET checksum = ? WHERE version = 1", ("d" * 64,)
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        db.migrate()
    assert exc_info.value.details["reason"] == "checksum_drift"


def test_migrate_fails_closed_on_name_drift(db_path) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    conn = _raw(db_path)
    conn.execute("UPDATE schema_migrations SET name = 'tampered-name' WHERE version = 1")
    conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        db.migrate()
    assert exc_info.value.details["reason"] == "checksum_drift"


def test_migrate_fails_closed_on_ledger_gap(db_path) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    # 制造台账空洞（删除 version 2 登记行，表结构保留）：运行器必须拒绝而非重放
    conn = _raw(db_path)
    conn.execute("DELETE FROM schema_migrations WHERE version = 2")
    conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        db.migrate()
    assert exc_info.value.details["reason"] == "migration_gap"


def test_migrate_fails_closed_on_invalid_registry(db_path, monkeypatch) -> None:
    real = get_migrations()
    fake = lambda version: SchemaMigration(  # noqa: E731
        version=version, name=f"fake-v{version}", statements=("SELECT 1",)
    )
    cases = {
        "registry_empty": (),
        "registry_duplicate_version": (real[0], real[0]),
        "registry_versions_must_start_at_one": (fake(2),),
        "registry_versions_not_contiguous": (real[0], fake(3)),
    }
    for reason, patched in cases.items():
        db = SQLiteDatabase(db_path + f".{reason}.db")
        monkeypatch.setattr(migrations_module, "MIGRATIONS", patched)
        with pytest.raises(ConfigurationError) as exc_info:
            db.migrate()
        assert exc_info.value.details["reason"] == reason


def test_migrate_rolls_back_failed_version(db_path, monkeypatch) -> None:
    db = SQLiteDatabase(db_path)
    monkeypatch.setattr(
        migrations_module,
        "MIGRATIONS",
        (
            SchemaMigration(
                version=1,
                name="broken-migration",
                statements=(
                    "CREATE TABLE partial_mig_test (v INTEGER)",
                    "THIS IS NOT VALID SQL;",
                ),
            ),
        ),
    )
    with pytest.raises(ConfigurationError):
        db.migrate()
    # 事务回滚：失败版本的 DDL 不留半版，台账无该版本
    assert "partial_mig_test" not in _tables(db_path)
    assert _ledger(db_path) == []
    monkeypatch.undo()
    # 恢复真实注册表后可正常迁移（不残留半版状态）
    assert db.migrate() == _TAIL_MIGRATIONS
    assert "partial_mig_test" not in _tables(db_path)


def test_concurrent_migrate_is_idempotent_and_both_succeed(db_path) -> None:
    """两个并发 migrate() 都成功，且只有一个返回新应用版本（IMMEDIATE 锁内重读台账）。"""
    database_a = SQLiteDatabase(db_path)
    database_b = SQLiteDatabase(db_path)
    results: list[object] = []
    errors: list[Exception] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def run(database: SQLiteDatabase) -> None:
        try:
            barrier.wait(timeout=10)
            newly = database.migrate()
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
            return
        with lock:
            results.append(newly)

    threads = [
        threading.Thread(target=run, args=(database_a,)),
        threading.Thread(target=run, args=(database_b,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert sorted(results) == [(), _TAIL_MIGRATIONS]
    # 台账完整登记，schema 就绪；再次 migrate 仍幂等
    assert len(_ledger(db_path)) == len(_TAIL_MIGRATIONS)
    assert database_a.schema_version() == _TAIL_MIGRATIONS[-1]
    assert SQLiteDatabase(db_path).migrate() == ()


# ------------------------------------------------------------ migration 15（guarded plan delete）


def test_v14_ledger_upgrades_to_v15_appending_guarded_delete(db_path, monkeypatch) -> None:
    """既有 v14 库升级到 v15 只追加版本 15：migration 12 建在三张 reallocation
    plan 表上的无条件 no-delete trigger 被替换为 guarded delete，幂等重跑、不
    重复登记、不扰动既有表结构。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:14])
    db = SQLiteDatabase(db_path)
    assert db.migrate() == tuple(range(1, 15))
    assert db.schema_version() == 14
    # v14 最终 schema：三张 plan 表仍是无条件 no-delete（guarded 尚未出现）。
    assert _V15_DROPPED_TRIGGERS <= _triggers(db_path)
    assert not (_V15_ADDED_TRIGGERS & _triggers(db_path))
    # 本测试隔离 v15 单步增量语义：以「只认到 v15 的软件」复验升级（v16/v17 的
    # 完整升级由总注册表/current-tail 断言另行覆盖），只追加缺失的 version 15。
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:15])
    assert db.migrate() == (15,)
    assert db.schema_version() == 15
    # 无条件 no-delete 已被 guarded delete 替换，无残留旧 trigger。
    assert not (_V15_DROPPED_TRIGGERS & _triggers(db_path))
    assert _V15_ADDED_TRIGGERS <= _triggers(db_path)
    assert db.migrate() == ()  # 幂等重跑不重复写。
    assert len(_ledger(db_path)) == 15
    assert db.foreign_key_check() == ()


def test_v15_failure_rolls_back_whole_batch_and_keeps_v14_schema(db_path, monkeypatch) -> None:
    """version 15 语句失败时整批回滚：v14 库的台账、三张 plan 表的无条件
    no-delete trigger 与表结构都回到升级前；恢复真实注册表后干净整批应用 v15。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:14])
    db = SQLiteDatabase(db_path)
    assert db.migrate() == tuple(range(1, 15))
    ledger_v14 = _ledger(db_path)
    broken_v15 = SchemaMigration(
        version=15,
        name=_V15_NAME,
        statements=(
            "DROP TRIGGER reallocation_plans_no_delete",
            "THIS IS NOT VALID SQL;",
        ),
    )
    monkeypatch.setattr(migrations_module, "MIGRATIONS", (*real[:14], broken_v15))
    with pytest.raises(ConfigurationError):
        db.migrate()
    # 以「只认到 v15 的软件」复验（v16/v17 完整升级由 total-registry/current-tail 断言
    # 另行覆盖）：先切回含真实 v15 的注册表再整批应用，不留半版状态。
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:15])
    # 整批回滚：台账原样、无部分 trigger 替换（旧 trigger 仍在、guarded 未创建）。
    assert _ledger(db_path) == ledger_v14
    assert [row[0] for row in ledger_v14] == list(range(1, 15))
    assert _V15_DROPPED_TRIGGERS <= _triggers(db_path)
    assert not (_V15_ADDED_TRIGGERS & _triggers(db_path))
    # 恢复缺失的 version 15 后干净整批追加，不残留半版状态。
    assert db.migrate() == (15,)
    assert db.schema_version() == 15
    assert not (_V15_DROPPED_TRIGGERS & _triggers(db_path))
    assert _V15_ADDED_TRIGGERS <= _triggers(db_path)


def test_v40_failure_rolls_back_bundle_facts_ddl_and_retry_succeeds(db_path, monkeypatch) -> None:
    """Schema 40 失败不留半个销售 facts 表或台账行，之后可从 v39 干净重试。"""
    real = get_migrations()
    db = SQLiteDatabase(db_path)
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:39])
    assert db.migrate() == tuple(range(1, 40))
    ledger_v39 = _ledger(db_path)
    audit_conn = db.connect()
    try:
        audit_count_v39 = int(audit_conn.execute("SELECT count(*) FROM audit_events").fetchone()[0])
    finally:
        audit_conn.close()
    assert db.schema_version() == 39
    assert "sales_inventory_bundle_facts" not in _tables(db_path)

    migration_v40 = real[39]
    broken_v40 = SchemaMigration(
        version=40,
        name=migration_v40.name,
        statements=(*migration_v40.statements, "THIS IS NOT VALID SQL;"),
    )
    monkeypatch.setattr(migrations_module, "MIGRATIONS", (*real[:39], broken_v40))
    with pytest.raises(ConfigurationError):
        db.migrate()

    assert db.schema_version() == 39
    assert _ledger(db_path) == ledger_v39
    audit_conn = db.connect()
    try:
        assert int(audit_conn.execute("SELECT count(*) FROM audit_events").fetchone()[0]) == audit_count_v39
    finally:
        audit_conn.close()
    assert "sales_inventory_bundle_facts" not in _tables(db_path)
    assert not ({"sales_inventory_bundle_facts_no_update", "sales_inventory_bundle_facts_no_delete"}
                & _triggers(db_path))

    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:40])
    assert db.migrate() == (40,)
    assert db.schema_version() == 40
    assert "sales_inventory_bundle_facts" in _tables(db_path)
    assert {"sales_inventory_bundle_facts_no_update", "sales_inventory_bundle_facts_no_delete"} \
        <= _triggers(db_path)
    assert db.migrate() == ()


# ------------------------------------------------------------ migration 2（S1-05A）


def test_v4_ledger_upgrades_to_v5_and_v5_rerun_is_idempotent(db_path, monkeypatch) -> None:
    """S2-04C2：v4 台账升级只追加缺失版本（v5/v6），v5 重跑幂等且不重复写。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:4])
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2, 3, 4)
    assert db.schema_version() == 4
    assert "product_apply_intents" not in _tables(db_path)
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real)
    # v4 -> 当前：只追加缺失的 version 5/6/7/8/9/10/11/12/13/14/15/16/17，不重放 1-4。
    assert db.migrate() == _TAIL_MIGRATIONS[4:]
    assert db.schema_version() == _TAIL_MIGRATIONS[-1]
    assert "product_apply_intents" in _tables(db_path)
    assert _EVIDENCE_TABLES <= _tables(db_path)
    ledger = _ledger(db_path)
    assert [row[0] for row in ledger] == list(_TAIL_MIGRATIONS)
    # 已发布 v1-v4 名称/checksum 不改写；v5/v6/v7/v8/v9/v10 登记与注册表一致。
    for index, migration in enumerate(real[:4]):
        assert ledger[index][1] == migration.name
        assert ledger[index][2] == migration.checksum
    assert ledger[4][1] == real[4].name
    assert ledger[4][2] == real[4].checksum
    assert ledger[5][1] == real[5].name
    assert ledger[5][2] == real[5].checksum
    assert ledger[6][1] == real[6].name
    assert ledger[6][2] == real[6].checksum
    assert ledger[7][1] == real[7].name
    assert ledger[7][2] == real[7].checksum
    assert ledger[8][1] == real[8].name
    assert ledger[8][2] == real[8].checksum
    assert ledger[9][1] == real[9].name
    assert ledger[9][2] == real[9].checksum
    # 重跑幂等：不再新增任何版本，也不写重复台账。
    assert db.migrate() == ()
    assert len(_ledger(db_path)) == len(_TAIL_MIGRATIONS)
    assert db.schema_version() == _TAIL_MIGRATIONS[-1]


# ------------------------------------------------------------ migration 2（S1-05A）


def test_v1_ledger_upgrades_to_current_version_without_reapplying_v1(db_path, monkeypatch) -> None:
    """旧软件（只认识 version 1）迁移到 version 1 后，升级版软件只追加缺失版本。"""
    real = get_migrations()
    v1 = real[0]
    monkeypatch.setattr(migrations_module, "MIGRATIONS", (v1,))
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1,)
    assert db.schema_version() == 1
    monkeypatch.undo()
    # 升级到当前软件：只应用缺失的 version 2/3/4/5/6/7/8/9/10/11/12/13/14/15/16/17，
    # 不重放 version 1
    assert db.migrate() == _TAIL_MIGRATIONS[1:]
    assert db.schema_version() == _TAIL_MIGRATIONS[-1]
    ledger = _ledger(db_path)
    assert [row[0] for row in ledger] == list(_TAIL_MIGRATIONS)
    # version 1/2/3/4/5/6/7/8 的名称与 checksum 未变（已发布 migration 不被改写）
    assert ledger[0][1] == real[0].name
    assert ledger[0][2] == real[0].checksum
    assert ledger[1][1] == "create-audit-and-system-state"
    assert ledger[1][2] == real[1].checksum
    assert ledger[2][1] == "create-mutation-intents"
    assert ledger[2][2] == real[2].checksum
    assert ledger[3][1] == "create-sku-registry"
    assert ledger[3][2] == real[3].checksum
    assert ledger[4][1] == "create-product-apply-intents"
    assert ledger[4][2] == real[4].checksum
    assert ledger[5][1] == _V6_NAME
    assert ledger[5][2] == real[5].checksum
    assert ledger[6][1] == _V7_NAME
    assert ledger[6][2] == real[6].checksum
    assert ledger[7][1] == _V8_NAME
    assert ledger[7][2] == real[7].checksum
    # version 9/10/11 与注册表一致（追加登记，不改写 1-8）。
    assert ledger[8][1] == _V9_NAME
    assert ledger[8][2] == real[8].checksum
    assert ledger[9][1] == _V10_NAME
    assert ledger[9][2] == real[9].checksum
    assert ledger[10][1] == _V11_NAME
    assert ledger[10][2] == real[10].checksum
    assert ledger[11][1] == _V12_NAME
    assert ledger[11][2] == real[11].checksum
    assert ledger[12][1] == _V13_NAME
    assert ledger[12][2] == real[12].checksum
    assert ledger[13][1] == _V14_NAME
    assert ledger[13][2] == real[13].checksum
    # version 15 与注册表一致（追加登记，不改写 1-14）。
    assert ledger[14][1] == _V15_NAME
    assert ledger[14][2] == real[14].checksum
    # version 16/17 与注册表一致（追加登记，不改写 1-15）。
    assert ledger[15][1] == _V16_NAME
    assert ledger[15][2] == real[15].checksum
    assert ledger[16][1] == _V17_NAME
    assert ledger[16][2] == real[16].checksum
    assert _tables(db_path) == {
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
        "intake_sessions",
    } | _EVIDENCE_TABLES | _HERO_TABLES | _GALLERY_TABLES | _V10_ADDED_TABLES \
        | _V11_ADDED_TABLES | _V12_ADDED_TABLES | _V13_ADDED_TABLES | _V14_ADDED_TABLES \
        | _V16_ADDED_TABLES | _V17_ADDED_TABLES | _V20_ADDED_TABLES \
        | _LATER_ADDED_TABLES | {"product_structure_intents"}


def test_migrate_fails_closed_on_v2_checksum_drift(db_path) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    conn = _raw(db_path)
    conn.execute(
        "UPDATE schema_migrations SET checksum = ? WHERE version = 2", ("d" * 64,)
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        db.migrate()
    assert exc_info.value.details == {"reason": "checksum_drift", "version": 2}
    # 台账未被部分改写
    assert len(_ledger(db_path)) == len(_TAIL_MIGRATIONS)


def test_migrate_rolls_back_failed_v2_as_whole_batch(db_path, monkeypatch) -> None:
    """version 2 失败时整批回滚：v1 的 DDL 与台账登记都不残留。"""
    real = get_migrations()
    v1 = SchemaMigration(
        version=1,
        name=real[0].name,
        statements=real[0].statements,
    )
    broken_v2 = SchemaMigration(
        version=2,
        name="create-audit-and-system-state",
        statements=(
            "CREATE TABLE partial_v2_table (v INTEGER)",
            "THIS IS NOT VALID SQL;",
        ),
    )
    monkeypatch.setattr(migrations_module, "MIGRATIONS", (v1, broken_v2))
    db = SQLiteDatabase(db_path)
    with pytest.raises(ConfigurationError):
        db.migrate()
    # 整批回滚：无半版表、无任何台账登记
    assert "partial_v2_table" not in _tables(db_path)
    assert "audit_events" not in _tables(db_path)
    assert "system_state" not in _tables(db_path)
    assert _ledger(db_path) == []
    monkeypatch.undo()
    # 恢复真实注册表后可完整迁移到当前版本（17），不残留半版状态。
    assert db.migrate() == _TAIL_MIGRATIONS
    assert "partial_v2_table" not in _tables(db_path)
    assert {"audit_events", "system_state", "mutation_intents"} <= _tables(db_path)
    assert [row[0] for row in _ledger(db_path)] == [
        *_TAIL_MIGRATIONS,
    ]


# ------------------------------------------------------------ migration 3（S1-04C2B）


_INTENT_COLUMNS = (
    "mutation_id",
    "operation",
    "actor",
    "source",
    "capabilities_json",
    "request_id",
    "idempotency_key",
    "triggered_by",
    "product_key",
    "revision_id",
    "revision_number",
    "parent_revision_id",
    "product_sha256",
    "media_manifest_sha256",
    "change_reason",
    "restored_from_revision_id",
)


_ILLEGAL_INTENT_ROWS: list[tuple[str, dict[str, object]]] = [
    ("empty_mutation_id", {"mutation_id": ""}),
    ("empty_operation", {"operation": ""}),
    ("empty_actor", {"actor": ""}),
    ("invalid_source", {"source": "root"}),
    ("empty_capabilities_json", {"capabilities_json": ""}),
    ("null_capabilities_json", {"capabilities_json": None}),
    ("empty_request_id", {"request_id": ""}),
    ("empty_idempotency_key", {"idempotency_key": ""}),
    ("empty_triggered_by", {"triggered_by": ""}),
    ("empty_product_key", {"product_key": ""}),
    ("empty_revision_id", {"revision_id": ""}),
    ("empty_change_reason", {"change_reason": ""}),
    ("empty_parent_revision_id", {"parent_revision_id": ""}),
    ("empty_restored_from_revision_id", {"restored_from_revision_id": ""}),
    ("zero_revision_number", {"revision_number": 0}),
    ("negative_revision_number", {"revision_number": -3}),
    ("text_real_revision_number", {"revision_number": "2.5"}),
    ("real_revision_number", {"revision_number": 1.5}),
    ("short_product_sha256", {"product_sha256": "a" * 63}),
    ("long_product_sha256", {"product_sha256": "a" * 65}),
    ("uppercase_product_sha256", {"product_sha256": "A" + "a" * 63}),
    ("nonhex_product_sha256", {"product_sha256": "z" + "a" * 63}),
    ("short_media_sha256", {"media_manifest_sha256": "b" * 63}),
    ("uppercase_media_sha256", {"media_manifest_sha256": "B" + "b" * 63}),
    ("nonhex_media_sha256", {"media_manifest_sha256": "g" + "b" * 63}),
    ("worker_without_triggered_by", {"source": "worker", "triggered_by": None}),
    ("self_parent_revision", {"parent_revision_id": "rev-2"}),
    ("self_restored_from_revision", {"restored_from_revision_id": "rev-2"}),
]


def _valid_intent_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "mutation_id": "mut-1",
        "operation": "product.apply",
        "actor": "alice@example.com",
        "source": "web",
        "capabilities_json": '["read","product.write"]',
        "request_id": "req-intent-1",
        "idempotency_key": "idem-intent-1",
        "triggered_by": None,
        "product_key": "cal-0001",
        "revision_id": "rev-2",
        "revision_number": 2,
        "parent_revision_id": "rev-1",
        "product_sha256": _HEX64,
        "media_manifest_sha256": "b" * 64,
        "change_reason": "import corrected style",
        "restored_from_revision_id": None,
    }
    row.update(overrides)
    return row


def _insert_intent(conn: sqlite3.Connection, row: dict[str, object]) -> None:
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    conn.execute(
        f"INSERT INTO mutation_intents ({columns}) VALUES ({placeholders})",
        tuple(row.values()),
    )


def _seed_journal_pending(
    conn: sqlite3.Connection, mutation_id: str, idempotency_key: object
) -> None:
    conn.execute(
        "INSERT INTO mutation_journal (mutation_id, operation, status, idempotency_key,"
        " payload_ref, created_at, updated_at, completed_at, needs_review_reason)"
        " VALUES (?, 'product.apply', 'pending', ?, NULL, ?, ?, NULL, NULL)",
        (mutation_id, idempotency_key, _FIXED_TS, _FIXED_TS),
    )


def _intent_count(path: str) -> int:
    conn = _raw(path)
    try:
        row = conn.execute("SELECT count(*) FROM mutation_intents").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0])


def test_migration_registry_is_contiguous_and_frozen() -> None:
    registered = get_migrations()
    assert [migration.version for migration in registered] == list(range(1, len(registered) + 1))
    assert len({migration.name for migration in registered}) == len(_TAIL_MIGRATIONS)
    # v1-v18 历史断言不被削弱：尾部连续追加 v19（migration 1-18 保持原样）。
    assert registered[3].version == 4
    assert registered[3].name == "create-sku-registry"
    assert registered[4].version == 5
    assert registered[4].name == "create-product-apply-intents"
    assert registered[5].version == 6
    assert registered[5].name == _V6_NAME
    assert registered[6].version == 7
    assert registered[6].name == _V7_NAME
    assert registered[7].version == 8
    assert registered[7].name == _V8_NAME
    assert registered[8].version == 9
    assert registered[8].name == _V9_NAME
    assert registered[9].version == 10
    assert registered[9].name == _V10_NAME
    assert registered[10].version == 11
    assert registered[10].name == _V11_NAME
    assert registered[11].version == 12
    assert registered[11].name == _V12_NAME
    assert registered[12].version == 13
    assert registered[12].name == _V13_NAME
    assert registered[13].version == 14
    assert registered[13].name == _V14_NAME
    assert registered[14].version == 15
    assert registered[14].name == _V15_NAME
    assert registered[15].version == 16
    assert registered[15].name == _V16_NAME
    assert registered[16].version == 17
    assert registered[16].name == _V17_NAME
    # checksum 只由语句决定：同语句重建得到的 checksum 与注册表一致（稳定性契约）
    rebuilt = tuple(
        SchemaMigration(version=m.version, name=m.name, statements=m.statements)
        for m in registered
    )
    assert [r.checksum for r in rebuilt] == [m.checksum for m in registered]


def test_migration_3_intent_columns_pk_and_fk(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        info = {
            str(row[1]): {"type": str(row[2]), "notnull": bool(row[3]), "pk": int(row[5])}
            for row in conn.execute("PRAGMA table_info(mutation_intents)")
        }
        fks = conn.execute("PRAGMA foreign_key_list(mutation_intents)").fetchall()
    finally:
        conn.close()
    assert list(info) == list(_INTENT_COLUMNS)
    assert info["mutation_id"]["pk"] == 1
    assert sum(column["pk"] for column in info.values()) == 1  # 单一主键
    assert info["mutation_id"]["type"] == "TEXT"
    assert info["revision_number"]["type"] == "INTEGER"
    for name in (
        "mutation_id",
        "operation",
        "actor",
        "source",
        "capabilities_json",
        "product_key",
        "revision_id",
        "revision_number",
        "product_sha256",
        "media_manifest_sha256",
    ):
        assert info[name]["notnull"] is True, name
    for name in (
        "request_id",
        "idempotency_key",
        "triggered_by",
        "parent_revision_id",
        "change_reason",
        "restored_from_revision_id",
    ):
        assert info[name]["notnull"] is False, name
    # 仅一个外键：mutation_id -> mutation_journal；不提供级联删除/清理
    assert len(fks) == 1
    fk = fks[0]
    assert str(fk[2]) == "mutation_journal"
    assert str(fk[3]) == "mutation_id"
    assert str(fk[4]) == "mutation_id"
    assert str(fk[5]).upper() == "NO ACTION"
    assert str(fk[6]).upper() == "NO ACTION"


def test_v2_ledger_upgrades_to_current_version_without_reapplying_earlier(
    db_path, monkeypatch
) -> None:
    """旧软件（只认识 version 1/2）迁移到 version 2 后，升级版软件只追加缺失版本。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", (real[0], real[1]))
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2)
    assert db.schema_version() == 2
    monkeypatch.undo()
    # 升级到当前软件：只应用缺失的 version 3/4/5/6/7/8/9/10/11/12/13/14/15/16/17，
    # 不重放 version 1/2
    assert db.migrate() == _TAIL_MIGRATIONS[2:]
    assert db.schema_version() == _TAIL_MIGRATIONS[-1]
    ledger = _ledger(db_path)
    assert [row[0] for row in ledger] == list(_TAIL_MIGRATIONS)
    # 已发布版本 1/2/3/4/5/6/7/8/9 的名称与 checksum 未被改写；version 10 与注册表一致
    assert ledger[0][1:] == (real[0].name, real[0].checksum)
    assert ledger[1][1:] == (real[1].name, real[1].checksum)
    assert ledger[2][1:] == (real[2].name, real[2].checksum)
    assert ledger[3][1:] == (real[3].name, real[3].checksum)
    assert ledger[4][1:] == (real[4].name, real[4].checksum)
    assert ledger[5][1:] == (real[5].name, real[5].checksum)
    assert ledger[6][1:] == (real[6].name, real[6].checksum)
    assert ledger[7][1:] == (real[7].name, real[7].checksum)
    assert ledger[8][1:] == (real[8].name, real[8].checksum)
    assert ledger[9][1:] == (real[9].name, real[9].checksum)
    assert ledger[10][1:] == (real[10].name, real[10].checksum)
    assert ledger[11][1:] == (real[11].name, real[11].checksum)
    assert ledger[12][1:] == (real[12].name, real[12].checksum)
    assert ledger[13][1:] == (real[13].name, real[13].checksum)
    # version 15 与注册表一致（追加登记，不改写 1-14）。
    assert ledger[14][1:] == (real[14].name, real[14].checksum)
    # version 16/17 与注册表一致（追加登记，不改写 1-15）。
    assert ledger[15][1:] == (real[15].name, real[15].checksum)
    assert ledger[16][1:] == (real[16].name, real[16].checksum)
    assert "mutation_intents" in _tables(db_path)
    assert {"sku_counters", "sku_product_allocations", "sku_assignments"} <= _tables(
        db_path
    )
    assert "product_apply_intents" in _tables(db_path)
    assert _EVIDENCE_TABLES <= _tables(db_path)
    assert "intake_sessions" in _tables(db_path)
    assert _GALLERY_TABLES <= _tables(db_path)
    assert _V10_ADDED_TABLES <= _tables(db_path)


def test_mutation_intents_accepts_valid_rows_referencing_journal(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    web = _valid_intent_row(mutation_id="mut-web")
    worker = _valid_intent_row(
        mutation_id="mut-worker",
        actor="system:nightly-import",
        source="worker",
        product_key="cal-0002",
        revision_id="rev-1",
        revision_number=1,
        parent_revision_id=None,
        idempotency_key="idem-worker-1",
        triggered_by="alice@example.com",
        restored_from_revision_id=None,
    )
    conn = _raw(db_path, foreign_keys=True)
    try:
        for mutation_id, row in (("mut-web", web), ("mut-worker", worker)):
            _seed_journal_pending(conn, mutation_id, row["idempotency_key"])
            _insert_intent(conn, row)
    finally:
        conn.close()
    # 全部字段原样读回（外键关联 + 列往返）
    conn = _raw(db_path)
    try:
        for mutation_id, row in (("mut-web", web), ("mut-worker", worker)):
            stored = conn.execute(
                f"SELECT {', '.join(_INTENT_COLUMNS)} FROM mutation_intents"
                " WHERE mutation_id = ?",
                (mutation_id,),
            ).fetchone()
            assert tuple(stored) == tuple(row.values())
    finally:
        conn.close()
    assert _intent_count(db_path) == 2


def test_mutation_intents_rejects_orphan_without_journal_row(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    row = _valid_intent_row(mutation_id="mut-orphan")
    conn = _raw(db_path, foreign_keys=True)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert_intent(conn, row)
    finally:
        conn.close()
    assert _intent_count(db_path) == 0


@pytest.mark.parametrize(("case_id", "overrides"), _ILLEGAL_INTENT_ROWS)
def test_mutation_intents_rejects_illegal_rows(
    db_path, case_id: str, overrides: dict[str, object]
) -> None:
    del case_id  # 仅用于参数化可读 id
    SQLiteDatabase(db_path).migrate()
    row = _valid_intent_row(**overrides)
    conn = _raw(db_path)  # 关闭外键：隔离验证表级约束
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert_intent(conn, row)
    finally:
        conn.close()
    assert _intent_count(db_path) == 0


def test_mutation_intents_rejects_duplicate_mutation_id(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    row = _valid_intent_row(mutation_id="mut-dup")
    conn = _raw(db_path)
    try:
        _insert_intent(conn, row)
        with pytest.raises(sqlite3.IntegrityError):
            _insert_intent(conn, row)
    finally:
        conn.close()
    assert _intent_count(db_path) == 1


def test_mutation_intents_rejects_update_and_delete_via_triggers(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    row = _valid_intent_row(mutation_id="mut-immutable")
    conn = _raw(db_path, foreign_keys=True)
    try:
        _seed_journal_pending(conn, "mut-immutable", row["idempotency_key"])
        _insert_intent(conn, row)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE mutation_intents SET change_reason = 'tampered'"
                " WHERE mutation_id = 'mut-immutable'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "DELETE FROM mutation_intents WHERE mutation_id = 'mut-immutable'"
            )
    finally:
        conn.close()
    # immutable：UPDATE/DELETE 均被拒，行原样保留
    conn = _raw(db_path)
    try:
        stored = conn.execute(
            "SELECT change_reason FROM mutation_intents"
            " WHERE mutation_id = 'mut-immutable'"
        ).fetchone()
    finally:
        conn.close()
    assert tuple(stored) == ("import corrected style",)
    assert _intent_count(db_path) == 1


def test_mutation_intents_journal_reference_is_not_cascade_deleted(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    row = _valid_intent_row(mutation_id="mut-fk")
    conn = _raw(db_path, foreign_keys=True)
    try:
        _seed_journal_pending(conn, "mut-fk", row["idempotency_key"])
        _insert_intent(conn, row)
        # 无级联清理：删除被引用的 journal 行必须被外键拒绝
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM mutation_journal WHERE mutation_id = 'mut-fk'")
    finally:
        conn.close()
    assert _intent_count(db_path) == 1
    conn = _raw(db_path)
    try:
        journal_rows = conn.execute(
            "SELECT count(*) FROM mutation_journal WHERE mutation_id = 'mut-fk'"
        ).fetchone()
    finally:
        conn.close()
    assert journal_rows is not None
    assert int(journal_rows[0]) == 1


def test_migrate_fails_closed_on_v3_checksum_drift(db_path) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    conn = _raw(db_path)
    conn.execute(
        "UPDATE schema_migrations SET checksum = ? WHERE version = 3", ("d" * 64,)
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        db.migrate()
    assert exc_info.value.details == {"reason": "checksum_drift", "version": 3}
    # 台账未被部分改写
    assert len(_ledger(db_path)) == len(_TAIL_MIGRATIONS)


def test_migrate_rolls_back_failed_v3_as_whole_batch(db_path, monkeypatch) -> None:
    """version 3 失败时整批回滚：此前版本的 DDL 与台账登记都不残留。"""
    real = get_migrations()
    broken_v3 = SchemaMigration(
        version=3,
        name="create-mutation-intents",
        statements=(
            "CREATE TABLE partial_v3_table (v INTEGER)",
            "THIS IS NOT VALID SQL;",
        ),
    )
    monkeypatch.setattr(migrations_module, "MIGRATIONS", (real[0], real[1], broken_v3))
    db = SQLiteDatabase(db_path)
    with pytest.raises(ConfigurationError):
        db.migrate()
    assert "partial_v3_table" not in _tables(db_path)
    assert "mutation_intents" not in _tables(db_path)
    assert "audit_events" not in _tables(db_path)
    assert _ledger(db_path) == []
    monkeypatch.undo()
    # 恢复真实注册表后可完整迁移到当前版本（不残留半版状态）
    assert db.migrate() == _TAIL_MIGRATIONS
    assert "partial_v3_table" not in _tables(db_path)
    assert "mutation_intents" in _tables(db_path)
    assert [row[0] for row in _ledger(db_path)] == [
        *_TAIL_MIGRATIONS,
    ]


def test_upgrade_to_v3_failure_keeps_v2_state_intact(db_path, monkeypatch) -> None:
    """已有 version 2 的库在 version 3 失败时整批回滚，台账与表结构回到升级前。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", (real[0], real[1]))
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2)
    ledger_v2 = _ledger(db_path)
    broken_v3 = SchemaMigration(
        version=3,
        name="create-mutation-intents",
        statements=(
            "CREATE TABLE partial_v3_table (v INTEGER)",
            "THIS IS NOT VALID SQL;",
        ),
    )
    monkeypatch.setattr(migrations_module, "MIGRATIONS", (real[0], real[1], broken_v3))
    with pytest.raises(ConfigurationError):
        db.migrate()
    monkeypatch.undo()
    # 台账与既有 v2 表原样保留；v3 DDL 无半版残留
    assert _ledger(db_path) == ledger_v2
    assert [row[0] for row in ledger_v2] == [1, 2]
    assert "partial_v3_table" not in _tables(db_path)
    assert "mutation_intents" not in _tables(db_path)
    assert {"audit_events", "system_state"} <= _tables(db_path)
    # 恢复真实注册表后只追加缺失的 version 3/4/5/6/7/8/9/10/11/12/13/14/15/16/17
    # （version 3 失败场景仍保持 v2 原状）
    assert db.migrate() == _TAIL_MIGRATIONS[2:]
    assert db.schema_version() == _TAIL_MIGRATIONS[-1]
    assert [row[0] for row in _ledger(db_path)] == [
        *_TAIL_MIGRATIONS,
    ]
    assert "mutation_intents" in _tables(db_path)
    assert "product_apply_intents" in _tables(db_path)
    assert _EVIDENCE_TABLES <= _tables(db_path)
    assert _GALLERY_TABLES <= _tables(db_path)
    assert _V10_ADDED_TABLES <= _tables(db_path)


# ------------------------------------------------------------ 完整性检查（只读）


def test_integrity_and_foreign_key_checks_are_read_only_and_structured(db_path) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    import pathlib

    database_file = pathlib.Path(db_path)

    # 只读检查本身不改文件
    before_reads = database_file.read_bytes()
    assert db.integrity_check() == (IntegrityIssue(detail="ok"),)
    assert db.foreign_key_check() == ()
    assert database_file.read_bytes() == before_reads

    # 先建合法 mutation，使唯一剩余失效引用为「同商品 parent 缺失」
    _seed_raw_mutation(db_path, mutation_id="mut-1")
    conn = _raw(db_path, foreign_keys=False)
    try:
        conn.execute(
            "INSERT INTO product_revisions"
            " (revision_id, product_key, revision_number, parent_revision_id,"
            "  product_sha256, media_manifest_sha256, mutation_id, changed_by,"
            "  change_reason, restored_from_revision_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("rev-orphan", "cal-0001", 1, "missing-parent", _HEX64, _HEX64, "mut-1", "alice", None, None, _FIXED_TS),
        )
    finally:
        conn.close()

    before_checks = database_file.read_bytes()
    violations = db.foreign_key_check()
    assert len(violations) == 1
    violation = violations[0]
    assert isinstance(violation, ForeignKeyViolation)
    assert violation.table == "product_revisions"
    assert violation.parent == "product_revisions"
    assert isinstance(violation.fkid, int)
    assert isinstance(violation.rowid, int)
    # integrity_check 检查 b-tree 完整性，仍应为 ok
    assert db.integrity_check() == (IntegrityIssue(detail="ok"),)
    # 只读检查不修改文件、不产生 sidecar 文件
    assert database_file.read_bytes() == before_checks
    leftover = [p.name for p in database_file.parent.iterdir() if p.name != database_file.name]
    assert leftover == []


def test_schema_version_does_not_create_missing_database(db_path) -> None:
    import pathlib

    target = pathlib.Path(db_path)
    assert not target.exists()
    db = SQLiteDatabase(db_path)
    assert db.schema_version() == 0
    # 只读查询：文件不存在时直接返回 0，不创建文件、无 sidecar、不抛错、不泄漏路径
    assert not target.exists()
    assert list(target.parent.iterdir()) == []
    # 已迁移库仍返回正确版本（经只读连接查询）
    db.migrate()
    assert target.exists()
    assert db.schema_version() == _TAIL_MIGRATIONS[-1]
    assert SQLiteDatabase(db_path).schema_version() == _TAIL_MIGRATIONS[-1]


def test_schema_version_reads_existing_unmigrated_database(db_path) -> None:
    import pathlib

    # 制造一个已存在但从未迁移的空库文件（等价于外部预创建场景）
    SQLiteDatabase(db_path).connect().close()
    target = pathlib.Path(db_path)
    assert target.exists()
    assert SQLiteDatabase(db_path).schema_version() == 0


def test_read_only_checks_require_existing_database(db_path) -> None:
    db = SQLiteDatabase(db_path)
    with pytest.raises(ConfigurationError) as exc_info:
        db.integrity_check()
    assert exc_info.value.details["reason"] == "missing_database"
    with pytest.raises(ConfigurationError):
        db.foreign_key_check()
