"""Add-only storage for historical listing packaging bindings and occupancy."""

PACKAGING_BINDING_MIGRATION = (
    """CREATE TABLE existing_listing_binding_migrations (
        migration_id TEXT PRIMARY KEY NOT NULL CHECK(migration_id <> ''),
        actor TEXT NOT NULL CHECK(actor <> ''),
        source_product_key TEXT NOT NULL REFERENCES sku_product_allocations(product_key),
        target_product_key TEXT NOT NULL REFERENCES sku_product_allocations(product_key),
        source_revision_id TEXT NOT NULL,
        target_revision_id TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint)=64 AND request_fingerprint NOT GLOB '*[^0-9a-f]*'),
        evidence_fingerprint TEXT NOT NULL CHECK(length(evidence_fingerprint)=64 AND evidence_fingerprint NOT GLOB '*[^0-9a-f]*'),
        effective_at TEXT NOT NULL,
        created_at TEXT NOT NULL,
        CHECK(source_product_key <> target_product_key),
        FOREIGN KEY(source_product_key, source_revision_id) REFERENCES product_revisions(product_key, revision_id),
        FOREIGN KEY(target_product_key, target_revision_id) REFERENCES product_revisions(product_key, revision_id)
    ) STRICT""",
    """CREATE TABLE existing_listing_binding_versions (
        binding_version_id TEXT PRIMARY KEY NOT NULL CHECK(binding_version_id <> ''),
        migration_id TEXT NOT NULL REFERENCES existing_listing_binding_migrations(migration_id),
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
        target_internal_sku TEXT NOT NULL REFERENCES sku_assignments(internal_sku),
        target_variant_key TEXT NOT NULL,
        target_packaging_id TEXT NOT NULL,
        target_packaging_version INTEGER NOT NULL CHECK(target_packaging_version >= 1),
        target_units_per_sale INTEGER NOT NULL CHECK(target_units_per_sale >= 2),
        remote_units_per_sale INTEGER NOT NULL CHECK(remote_units_per_sale >= 2),
        remote_fingerprint TEXT NOT NULL CHECK(length(remote_fingerprint)=64 AND remote_fingerprint NOT GLOB '*[^0-9a-f]*'),
        effective_at TEXT NOT NULL,
        UNIQUE(channel_account_key, listing_key, member_key, effective_at),
        FOREIGN KEY(channel_account_key, listing_key, member_key)
            REFERENCES channel_listing_members(channel_account_key, listing_key, member_key)
    ) STRICT""",
    "CREATE INDEX existing_listing_binding_effective ON existing_listing_binding_versions(channel_account_key, listing_key, member_key, effective_at DESC)",
    "CREATE INDEX existing_listing_binding_target ON existing_listing_binding_versions(target_product_key, target_internal_sku, effective_at)",
    """CREATE TABLE existing_listing_binding_occupancy (
        migration_id TEXT NOT NULL REFERENCES existing_listing_binding_migrations(migration_id),
        binding_version_id TEXT NOT NULL REFERENCES existing_listing_binding_versions(binding_version_id),
        channel_account_key TEXT NOT NULL,
        listing_key TEXT NOT NULL,
        member_key TEXT NOT NULL,
        internal_sku TEXT NOT NULL REFERENCES sku_assignments(internal_sku),
        packaging_id TEXT NOT NULL,
        plan_id TEXT NOT NULL REFERENCES listing_plans(plan_id),
        snapshot_seq INTEGER NOT NULL CHECK(snapshot_seq >= 1),
        units_per_sale INTEGER NOT NULL CHECK(units_per_sale >= 1),
        confirmed_base_units INTEGER NOT NULL CHECK(confirmed_base_units >= 0),
        unknown_base_units INTEGER NOT NULL CHECK(unknown_base_units >= 0),
        PRIMARY KEY(migration_id, channel_account_key, listing_key, member_key)
    ) STRICT""",
    """CREATE TABLE existing_listing_binding_occupancy_effects (
        effect_id TEXT PRIMARY KEY NOT NULL CHECK(effect_id <> ''),
        binding_version_id TEXT NOT NULL REFERENCES existing_listing_binding_versions(binding_version_id),
        effect_kind TEXT NOT NULL CHECK(effect_kind IN ('CONFIRM','MARK_UNKNOWN','CONFIRM_UNKNOWN','RELEASE_CONFIRMED','RESERVE_UNKNOWN','RELEASE_UNKNOWN')),
        confirmed_delta INTEGER NOT NULL,
        unknown_delta INTEGER NOT NULL,
        fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64 AND fingerprint NOT GLOB '*[^0-9a-f]*'),
        occurred_at TEXT NOT NULL
    ) STRICT""",
    """CREATE TABLE existing_listing_binding_effects (
        effect_id TEXT PRIMARY KEY NOT NULL CHECK(effect_id <> ''),
        migration_id TEXT NOT NULL REFERENCES existing_listing_binding_migrations(migration_id),
        channel_account_key TEXT NOT NULL,
        source_internal_sku TEXT NOT NULL REFERENCES sku_assignments(internal_sku),
        target_internal_sku TEXT NOT NULL REFERENCES sku_assignments(internal_sku),
        old_confirmed_units INTEGER NOT NULL CHECK(old_confirmed_units >= 0),
        old_unknown_units INTEGER NOT NULL CHECK(old_unknown_units >= 0),
        new_confirmed_units INTEGER NOT NULL CHECK(new_confirmed_units >= 0),
        new_unknown_units INTEGER NOT NULL CHECK(new_unknown_units >= 0),
        occurred_at TEXT NOT NULL
    ) STRICT""",
    """CREATE TABLE existing_listing_binding_idempotency (
        actor TEXT NOT NULL CHECK(actor <> ''),
        idempotency_key TEXT NOT NULL CHECK(idempotency_key <> ''),
        request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint)=64 AND request_fingerprint NOT GLOB '*[^0-9a-f]*'),
        migration_id TEXT NOT NULL UNIQUE REFERENCES existing_listing_binding_migrations(migration_id),
        created_at TEXT NOT NULL,
        PRIMARY KEY(actor, idempotency_key)
    ) STRICT""",
    """CREATE TRIGGER existing_listing_binding_migrations_no_update BEFORE UPDATE ON existing_listing_binding_migrations
    BEGIN SELECT RAISE(ABORT, 'listing binding migration is immutable'); END""",
    """CREATE TRIGGER existing_listing_binding_migrations_no_delete BEFORE DELETE ON existing_listing_binding_migrations
    BEGIN SELECT RAISE(ABORT, 'listing binding migration is retained'); END""",
    """CREATE TRIGGER existing_listing_binding_versions_no_update BEFORE UPDATE ON existing_listing_binding_versions
    BEGIN SELECT RAISE(ABORT, 'listing binding versions are immutable'); END""",
    """CREATE TRIGGER existing_listing_binding_versions_no_delete BEFORE DELETE ON existing_listing_binding_versions
    BEGIN SELECT RAISE(ABORT, 'listing binding versions are retained'); END""",
    """CREATE TRIGGER existing_listing_binding_occupancy_no_update BEFORE UPDATE ON existing_listing_binding_occupancy
    BEGIN SELECT RAISE(ABORT, 'listing binding occupancy is immutable'); END""",
    """CREATE TRIGGER existing_listing_binding_occupancy_no_delete BEFORE DELETE ON existing_listing_binding_occupancy
    BEGIN SELECT RAISE(ABORT, 'listing binding occupancy is retained'); END""",
    """CREATE TRIGGER existing_listing_binding_occupancy_effects_no_update BEFORE UPDATE ON existing_listing_binding_occupancy_effects
    BEGIN SELECT RAISE(ABORT, 'listing binding occupancy effects are immutable'); END""",
    """CREATE TRIGGER existing_listing_binding_occupancy_effects_no_delete BEFORE DELETE ON existing_listing_binding_occupancy_effects
    BEGIN SELECT RAISE(ABORT, 'listing binding occupancy effects are retained'); END""",
    """CREATE TRIGGER existing_listing_binding_effects_no_update BEFORE UPDATE ON existing_listing_binding_effects
    BEGIN SELECT RAISE(ABORT, 'listing binding effects are immutable'); END""",
    """CREATE TRIGGER existing_listing_binding_effects_no_delete BEFORE DELETE ON existing_listing_binding_effects
    BEGIN SELECT RAISE(ABORT, 'listing binding effects are retained'); END""",
    """CREATE TRIGGER existing_listing_binding_idempotency_no_update BEFORE UPDATE ON existing_listing_binding_idempotency
    BEGIN SELECT RAISE(ABORT, 'listing binding idempotency is immutable'); END""",
    """CREATE TRIGGER existing_listing_binding_idempotency_no_delete BEFORE DELETE ON existing_listing_binding_idempotency
    BEGIN SELECT RAISE(ABORT, 'listing binding idempotency is retained'); END""",
    "ALTER TABLE sales_inventory_order_items ADD COLUMN binding_version_id TEXT REFERENCES existing_listing_binding_versions(binding_version_id)",
    "ALTER TABLE sales_inventory_order_items ADD COLUMN binding_effective_at TEXT",
    """CREATE TRIGGER existing_listing_binding_order_pair_check
    BEFORE INSERT ON sales_inventory_order_items
    WHEN (NEW.binding_version_id IS NULL) <> (NEW.binding_effective_at IS NULL)
    BEGIN SELECT RAISE(ABORT, 'listing binding order facts must be paired'); END""",
    "DROP TRIGGER sales_inventory_items_facts_immutable",
    """CREATE TRIGGER sales_inventory_items_facts_immutable
    BEFORE UPDATE ON sales_inventory_order_items
    WHEN NEW.account_key <> OLD.account_key OR NEW.order_id <> OLD.order_id
      OR NEW.item_id <> OLD.item_id OR NEW.variation_id <> OLD.variation_id
      OR (OLD.source_fingerprint IS NOT NULL AND NEW.source_fingerprint IS NOT OLD.source_fingerprint)
      OR (OLD.internal_sku IS NOT NULL AND NEW.internal_sku IS NOT OLD.internal_sku)
      OR (OLD.units_per_sale IS NOT NULL AND NEW.units_per_sale IS NOT OLD.units_per_sale)
      OR NEW.source_quantity <> OLD.source_quantity
      OR (OLD.issue_quantity IS NOT NULL AND NEW.issue_quantity IS NOT OLD.issue_quantity)
      OR (OLD.operation_id IS NOT NULL AND NEW.operation_id IS NOT OLD.operation_id)
      OR (OLD.idempotency_key IS NOT NULL AND NEW.idempotency_key IS NOT OLD.idempotency_key)
      OR (OLD.applied_at IS NOT NULL AND NEW.applied_at IS NOT OLD.applied_at)
      OR (OLD.operation_id IS NOT NULL AND (
            NEW.packaging_id IS NOT OLD.packaging_id OR NEW.listing_key IS NOT OLD.listing_key
            OR NEW.member_key IS NOT OLD.member_key OR NEW.plan_id IS NOT OLD.plan_id
            OR NEW.snapshot_seq IS NOT OLD.snapshot_seq OR NEW.mapping_fingerprint IS NOT OLD.mapping_fingerprint
            OR NEW.sale_occurred_at IS NOT OLD.sale_occurred_at OR NEW.cost_record_id IS NOT OLD.cost_record_id
            OR NEW.unit_cost_amount IS NOT OLD.unit_cost_amount OR NEW.cost_effective_at IS NOT OLD.cost_effective_at
            OR NEW.line_cost_amount IS NOT OLD.line_cost_amount OR NEW.cost_status IS NOT OLD.cost_status
            OR NEW.binding_version_id IS NOT OLD.binding_version_id OR NEW.binding_effective_at IS NOT OLD.binding_effective_at))
      OR (OLD.binding_version_id IS NOT NULL AND NEW.binding_version_id IS NOT OLD.binding_version_id)
      OR (OLD.binding_effective_at IS NOT NULL AND NEW.binding_effective_at IS NOT OLD.binding_effective_at)
    BEGIN SELECT RAISE(ABORT, 'sales inventory item facts are immutable'); END""",
    """CREATE TRIGGER existing_listing_binding_order_update_pair_check
    BEFORE UPDATE ON sales_inventory_order_items
    WHEN (NEW.binding_version_id IS NULL) <> (NEW.binding_effective_at IS NULL)
    BEGIN SELECT RAISE(ABORT, 'listing binding order facts must be paired'); END""",
)
