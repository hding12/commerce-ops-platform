"""Schema 36: per-listing packaging occupancy and immutable effect evidence.

The existing ``channel_allocations`` row remains the authoritative aggregate
safety floor by (internal SKU, account). This additive ledger attributes only
quantities whose listing/member identity is proven; old aggregate quantities
may remain unattributed and are never split heuristically.
"""

PACKAGING_INVENTORY_MIGRATION = (
    """
    CREATE TABLE channel_link_occupancy (
        channel_account_key TEXT NOT NULL,
        listing_key TEXT NOT NULL,
        member_key TEXT NOT NULL,
        internal_sku TEXT NOT NULL REFERENCES sku_assignments(internal_sku),
        packaging_id TEXT,
        plan_id TEXT NOT NULL,
        snapshot_seq INTEGER NOT NULL CHECK(snapshot_seq >= 1),
        units_per_sale INTEGER NOT NULL CHECK(units_per_sale >= 1),
        confirmed_base_units INTEGER NOT NULL DEFAULT 0 CHECK(confirmed_base_units >= 0),
        unknown_base_units INTEGER NOT NULL DEFAULT 0 CHECK(unknown_base_units >= 0),
        updated_at TEXT NOT NULL,
        PRIMARY KEY(channel_account_key, listing_key, member_key),
        FOREIGN KEY(channel_account_key, listing_key, member_key)
            REFERENCES channel_listing_members(channel_account_key, listing_key, member_key)
    ) STRICT
    """,
    """
    CREATE TABLE channel_link_occupancy_effects (
        effect_id TEXT NOT NULL,
        channel_account_key TEXT NOT NULL,
        listing_key TEXT NOT NULL,
        member_key TEXT NOT NULL,
        internal_sku TEXT NOT NULL,
        packaging_id TEXT,
        plan_id TEXT NOT NULL,
        snapshot_seq INTEGER NOT NULL CHECK(snapshot_seq >= 1),
        units_per_sale INTEGER NOT NULL CHECK(units_per_sale >= 1),
        effect_kind TEXT NOT NULL CHECK(effect_kind IN (
            'CONFIRM','MARK_UNKNOWN','CONFIRM_UNKNOWN','RELEASE_CONFIRMED',
            'RESERVE_UNKNOWN','CONFIRM_DISTRIBUTION','RELEASE_DISTRIBUTION','RELEASE_UNKNOWN',
            'BACKFILL_CONFIRMED')),
        base_units INTEGER NOT NULL CHECK(base_units >= 1),
        fingerprint TEXT NOT NULL CHECK(length(fingerprint)=64 AND fingerprint NOT GLOB '*[^0-9a-f]*'),
        occurred_at TEXT NOT NULL,
        PRIMARY KEY(effect_id, effect_kind),
        FOREIGN KEY(channel_account_key, listing_key, member_key)
            REFERENCES channel_listing_members(channel_account_key, listing_key, member_key)
    ) STRICT
    """,
    "CREATE INDEX channel_link_occupancy_by_sku ON channel_link_occupancy(internal_sku, channel_account_key)",
    "CREATE TRIGGER channel_link_occupancy_identity_immutable BEFORE UPDATE ON channel_link_occupancy WHEN NEW.channel_account_key <> OLD.channel_account_key OR NEW.listing_key <> OLD.listing_key OR NEW.member_key <> OLD.member_key OR NEW.internal_sku <> OLD.internal_sku OR NEW.packaging_id IS NOT OLD.packaging_id OR NEW.plan_id <> OLD.plan_id OR NEW.snapshot_seq <> OLD.snapshot_seq OR NEW.units_per_sale <> OLD.units_per_sale BEGIN SELECT RAISE(ABORT, 'channel link occupancy identity is immutable'); END",
    "CREATE TRIGGER channel_link_occupancy_no_delete BEFORE DELETE ON channel_link_occupancy BEGIN SELECT RAISE(ABORT, 'channel link occupancy rows are retained'); END",
    "CREATE TRIGGER channel_link_occupancy_effects_no_update BEFORE UPDATE ON channel_link_occupancy_effects BEGIN SELECT RAISE(ABORT, 'channel link occupancy effects are immutable'); END",
    "CREATE TRIGGER channel_link_occupancy_effects_no_delete BEFORE DELETE ON channel_link_occupancy_effects BEGIN SELECT RAISE(ABORT, 'channel link occupancy effects are immutable'); END",
)

_SALES_INVENTORY_PACKAGING_COLUMNS = (
    ("packaging_id", "TEXT"),
    ("listing_key", "TEXT"),
    ("member_key", "TEXT"),
    ("plan_id", "TEXT"),
    ("snapshot_seq", "INTEGER"),
    ("mapping_fingerprint", "TEXT"),
    ("sale_occurred_at", "TEXT"),
    ("cost_record_id", "TEXT"),
    ("unit_cost_amount", "INTEGER"),
    ("cost_effective_at", "TEXT"),
    ("line_cost_amount", "INTEGER"),
    ("cost_status", "TEXT NOT NULL DEFAULT 'unknown' CHECK(cost_status IN ('known','unknown'))"),
)

_SALES_INVENTORY_PACKAGING_TRIGGER = """
CREATE TRIGGER sales_inventory_items_facts_immutable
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
        OR NEW.line_cost_amount IS NOT OLD.line_cost_amount OR NEW.cost_status IS NOT OLD.cost_status))
  OR (OLD.packaging_id IS NOT NULL AND NEW.packaging_id IS NOT OLD.packaging_id)
  OR (OLD.listing_key IS NOT NULL AND NEW.listing_key IS NOT OLD.listing_key)
  OR (OLD.member_key IS NOT NULL AND NEW.member_key IS NOT OLD.member_key)
  OR (OLD.plan_id IS NOT NULL AND NEW.plan_id IS NOT OLD.plan_id)
  OR (OLD.snapshot_seq IS NOT NULL AND NEW.snapshot_seq IS NOT OLD.snapshot_seq)
  OR (OLD.mapping_fingerprint IS NOT NULL AND NEW.mapping_fingerprint IS NOT OLD.mapping_fingerprint)
  OR (OLD.sale_occurred_at IS NOT NULL AND NEW.sale_occurred_at IS NOT OLD.sale_occurred_at)
  OR (OLD.cost_record_id IS NOT NULL AND NEW.cost_record_id IS NOT OLD.cost_record_id)
  OR (OLD.unit_cost_amount IS NOT NULL AND NEW.unit_cost_amount IS NOT OLD.unit_cost_amount)
  OR (OLD.cost_effective_at IS NOT NULL AND NEW.cost_effective_at IS NOT OLD.cost_effective_at)
  OR (OLD.line_cost_amount IS NOT NULL AND NEW.line_cost_amount IS NOT OLD.line_cost_amount)
  OR (OLD.cost_status='known' AND NEW.cost_status <> OLD.cost_status)
BEGIN SELECT RAISE(ABORT, 'sales inventory item facts are immutable'); END
"""

# The migration registry accepts static SQL tuples only. Keep this complete
# tuple for schema 36; the smaller tuple above remains useful to occupancy-only
# fixtures, while the helper below conditionally adds the sales extension.
PACKAGING_INVENTORY_FULL_MIGRATION = (
    *PACKAGING_INVENTORY_MIGRATION,
    *(f"ALTER TABLE sales_inventory_order_items ADD COLUMN {name} {declaration}"
      for name, declaration in _SALES_INVENTORY_PACKAGING_COLUMNS),
    "DROP TRIGGER IF EXISTS sales_inventory_items_facts_immutable",
    _SALES_INVENTORY_PACKAGING_TRIGGER,
)


def create_packaging_inventory_tables(conn: object) -> None:
    execute = getattr(conn, "execute", None)
    if not callable(execute):
        raise TypeError("conn must be a sqlite connection")
    for statement in PACKAGING_INVENTORY_MIGRATION:
        execute(statement)
    # Schema 30's fulfillment ledger is extended additively. Existing completed
    # rows retain NULL identities/costs and the explicit default cost_status;
    # no historical value is inferred during migration.
    exists = execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sales_inventory_order_items'"
    ).fetchone()
    if exists is not None:
        columns = {str(row[1]) for row in execute("PRAGMA table_info(sales_inventory_order_items)").fetchall()}
        for name, declaration in _SALES_INVENTORY_PACKAGING_COLUMNS:
            if name not in columns:
                execute(f"ALTER TABLE sales_inventory_order_items ADD COLUMN {name} {declaration}")
        execute("DROP TRIGGER IF EXISTS sales_inventory_items_facts_immutable")
        execute(_SALES_INVENTORY_PACKAGING_TRIGGER)


__all__ = ["PACKAGING_INVENTORY_MIGRATION", "PACKAGING_INVENTORY_FULL_MIGRATION",
           "create_packaging_inventory_tables"]
