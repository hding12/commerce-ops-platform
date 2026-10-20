"""Additive, append-only storage for explicit single/fixed-bundle binding batches."""

FIXED_BUNDLE_BINDING_BATCH_MIGRATION = (
    """CREATE TABLE existing_listing_binding_batch_migrations (
        migration_id TEXT PRIMARY KEY NOT NULL CHECK(migration_id <> ''),
        actor TEXT NOT NULL CHECK(actor <> ''),
        target_product_key TEXT NOT NULL REFERENCES sku_product_allocations(product_key),
        target_revision_id TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint)=64 AND request_fingerprint NOT GLOB '*[^0-9a-f]*'),
        evidence_fingerprint TEXT NOT NULL CHECK(length(evidence_fingerprint)=64 AND evidence_fingerprint NOT GLOB '*[^0-9a-f]*'),
        effective_at TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY(target_product_key,target_revision_id) REFERENCES product_revisions(product_key,revision_id)
    ) STRICT""",
    """CREATE TABLE existing_listing_binding_batch_sources (
        migration_id TEXT NOT NULL REFERENCES existing_listing_binding_batch_migrations(migration_id),
        source_product_key TEXT NOT NULL REFERENCES sku_product_allocations(product_key),
        source_revision_id TEXT NOT NULL,
        PRIMARY KEY(migration_id,source_product_key),
        FOREIGN KEY(source_product_key,source_revision_id) REFERENCES product_revisions(product_key,revision_id)
    ) STRICT""",
    """CREATE TABLE existing_listing_binding_batch_versions (
        binding_version_id TEXT PRIMARY KEY NOT NULL CHECK(binding_version_id <> ''),
        migration_id TEXT NOT NULL REFERENCES existing_listing_binding_batch_migrations(migration_id),
        channel_account_key TEXT NOT NULL,
        listing_key TEXT NOT NULL,
        member_key TEXT NOT NULL,
        source_product_key TEXT NOT NULL REFERENCES sku_product_allocations(product_key),
        source_internal_sku TEXT NOT NULL REFERENCES sku_assignments(internal_sku),
        source_variant_key TEXT NOT NULL,
        source_plan_id TEXT NOT NULL REFERENCES listing_plans(plan_id),
        source_snapshot_seq INTEGER NOT NULL CHECK(source_snapshot_seq >= 1),
        source_units_per_sale INTEGER NOT NULL CHECK(source_units_per_sale >= 1),
        target_product_key TEXT NOT NULL REFERENCES sku_product_allocations(product_key),
        target_kind TEXT NOT NULL CHECK(target_kind IN ('single','fixed_bundle')),
        target_internal_sku TEXT REFERENCES sku_assignments(internal_sku),
        target_variant_key TEXT,
        target_packaging_id TEXT,
        target_packaging_version INTEGER,
        target_units_per_sale INTEGER NOT NULL CHECK(target_units_per_sale >= 1),
        remote_fingerprint TEXT NOT NULL CHECK(length(remote_fingerprint)=64 AND remote_fingerprint NOT GLOB '*[^0-9a-f]*'),
        effective_at TEXT NOT NULL,
        UNIQUE(channel_account_key,listing_key,member_key,effective_at),
        FOREIGN KEY(channel_account_key,listing_key,member_key)
            REFERENCES channel_listing_members(channel_account_key,listing_key,member_key),
        CHECK((target_kind='single' AND target_internal_sku IS NOT NULL AND target_variant_key IS NOT NULL
               AND target_packaging_id IS NULL AND target_packaging_version IS NULL AND target_units_per_sale=1)
           OR (target_kind='fixed_bundle' AND target_internal_sku IS NULL AND target_variant_key IS NULL
               AND target_packaging_id IS NOT NULL AND target_packaging_version IS NOT NULL AND target_units_per_sale>=2))
    ) STRICT""",
    "CREATE INDEX existing_listing_binding_batch_effective ON existing_listing_binding_batch_versions(channel_account_key,listing_key,member_key,effective_at DESC)",
    "CREATE INDEX existing_listing_binding_batch_target ON existing_listing_binding_batch_versions(target_product_key,target_internal_sku,effective_at)",
    """CREATE TABLE existing_listing_binding_batch_components (
        binding_version_id TEXT NOT NULL REFERENCES existing_listing_binding_batch_versions(binding_version_id),
        internal_sku TEXT NOT NULL REFERENCES sku_assignments(internal_sku),
        quantity_per_sale INTEGER NOT NULL CHECK(quantity_per_sale >= 1),
        ordinal INTEGER NOT NULL CHECK(ordinal >= 1),
        PRIMARY KEY(binding_version_id,internal_sku),
        UNIQUE(binding_version_id,ordinal)
    ) STRICT""",
    """CREATE TABLE existing_listing_binding_batch_occupancy (
        binding_version_id TEXT NOT NULL REFERENCES existing_listing_binding_batch_versions(binding_version_id),
        channel_account_key TEXT NOT NULL,
        listing_key TEXT NOT NULL,
        member_key TEXT NOT NULL,
        internal_sku TEXT NOT NULL REFERENCES sku_assignments(internal_sku),
        quantity_per_sale INTEGER NOT NULL CHECK(quantity_per_sale >= 1),
        confirmed_base_units INTEGER NOT NULL CHECK(confirmed_base_units >= 0),
        unknown_base_units INTEGER NOT NULL CHECK(unknown_base_units >= 0),
        PRIMARY KEY(binding_version_id,internal_sku)
    ) STRICT""",
    """CREATE TABLE existing_listing_binding_batch_occupancy_effects (
        effect_id TEXT PRIMARY KEY NOT NULL CHECK(effect_id <> ''),
        binding_version_id TEXT NOT NULL REFERENCES existing_listing_binding_batch_versions(binding_version_id),
        internal_sku TEXT NOT NULL REFERENCES sku_assignments(internal_sku),
        effect_kind TEXT NOT NULL CHECK(effect_kind IN ('CONFIRM','MARK_UNKNOWN','CONFIRM_UNKNOWN','RELEASE_CONFIRMED','RESERVE_UNKNOWN','RELEASE_UNKNOWN')),
        confirmed_delta INTEGER NOT NULL,
        unknown_delta INTEGER NOT NULL,
        fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64 AND fingerprint NOT GLOB '*[^0-9a-f]*'),
        occurred_at TEXT NOT NULL,
        UNIQUE(binding_version_id,internal_sku,effect_id)
    ) STRICT""",
    """CREATE TABLE existing_listing_binding_batch_idempotency (
        actor TEXT NOT NULL CHECK(actor <> ''),
        idempotency_key TEXT NOT NULL CHECK(idempotency_key <> ''),
        request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint)=64 AND request_fingerprint NOT GLOB '*[^0-9a-f]*'),
        migration_id TEXT NOT NULL UNIQUE REFERENCES existing_listing_binding_batch_migrations(migration_id),
        created_at TEXT NOT NULL,
        PRIMARY KEY(actor,idempotency_key)
    ) STRICT""",
    "ALTER TABLE sales_inventory_order_items ADD COLUMN batch_binding_version_id TEXT REFERENCES existing_listing_binding_batch_versions(binding_version_id)",
    "ALTER TABLE sales_inventory_order_items ADD COLUMN batch_binding_effective_at TEXT",
    "ALTER TABLE sales_inventory_bundle_facts ADD COLUMN batch_binding_version_id TEXT REFERENCES existing_listing_binding_batch_versions(binding_version_id)",
    """CREATE TRIGGER batch_binding_sales_item_pair_check
       BEFORE UPDATE ON sales_inventory_order_items
       WHEN (NEW.batch_binding_version_id IS NULL) <> (NEW.batch_binding_effective_at IS NULL)
       BEGIN SELECT RAISE(ABORT, 'batch binding order facts must be paired'); END""",
    """CREATE TRIGGER batch_binding_sales_item_insert_pair_check
       BEFORE INSERT ON sales_inventory_order_items
       WHEN (NEW.batch_binding_version_id IS NULL) <> (NEW.batch_binding_effective_at IS NULL)
       BEGIN SELECT RAISE(ABORT, 'batch binding order facts must be paired'); END""",
    """CREATE TRIGGER batch_binding_sales_item_immutable
       BEFORE UPDATE ON sales_inventory_order_items
       WHEN (OLD.batch_binding_version_id IS NOT NULL AND NEW.batch_binding_version_id IS NOT OLD.batch_binding_version_id)
         OR (OLD.batch_binding_effective_at IS NOT NULL AND NEW.batch_binding_effective_at IS NOT OLD.batch_binding_effective_at)
       BEGIN SELECT RAISE(ABORT, 'batch binding order facts are immutable'); END""",
    """CREATE TRIGGER batch_binding_sales_fact_immutable
       BEFORE UPDATE ON sales_inventory_bundle_facts
       WHEN NEW.batch_binding_version_id IS NOT OLD.batch_binding_version_id
       BEGIN SELECT RAISE(ABORT, 'batch binding sales facts are immutable'); END""",
)

for _table, _label in (
    ("existing_listing_binding_batch_migrations", "batch migration"),
    ("existing_listing_binding_batch_sources", "batch sources"),
    ("existing_listing_binding_batch_versions", "batch versions"),
    ("existing_listing_binding_batch_components", "batch components"),
    ("existing_listing_binding_batch_occupancy", "batch occupancy"),
    ("existing_listing_binding_batch_occupancy_effects", "batch occupancy effects"),
    ("existing_listing_binding_batch_idempotency", "batch idempotency"),
):
    FIXED_BUNDLE_BINDING_BATCH_MIGRATION += (
        f"CREATE TRIGGER {_table}_no_update BEFORE UPDATE ON {_table} BEGIN SELECT RAISE(ABORT, '{_label} are immutable'); END",
        f"CREATE TRIGGER {_table}_no_delete BEFORE DELETE ON {_table} BEGIN SELECT RAISE(ABORT, '{_label} are retained'); END",
    )

__all__ = ["FIXED_BUNDLE_BINDING_BATCH_MIGRATION"]
