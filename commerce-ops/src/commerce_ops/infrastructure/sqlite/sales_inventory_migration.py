"""Schema 30: idempotent Sales-to-inventory fulfillment ledger.

The migration is intentionally defined here but registered by the composition
root migration list. It stores only order/item identities and deterministic
fingerprints; buyer and payment detail never enter this ledger or its audit rows.
"""

SALES_INVENTORY_MIGRATION = (
    """
    CREATE TABLE sales_inventory_orders (
        account_key TEXT NOT NULL,
        order_id TEXT NOT NULL,
        source_fingerprint TEXT NOT NULL CHECK(length(source_fingerprint)=64 AND source_fingerprint NOT GLOB '*[^0-9a-f]*'),
        status TEXT NOT NULL CHECK(status IN ('pending','applied','needs_review')),
        reason_code TEXT NOT NULL,
        last_observation_id INTEGER,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(account_key, order_id),
        FOREIGN KEY(account_key, order_id) REFERENCES sales_orders(account_key, order_id)
    ) STRICT
    """,
    """
    CREATE TABLE sales_inventory_order_items (
        account_key TEXT NOT NULL,
        order_id TEXT NOT NULL,
        item_id TEXT NOT NULL,
        variation_id TEXT NOT NULL DEFAULT '',
        source_fingerprint TEXT,
        internal_sku TEXT,
        units_per_sale INTEGER,
        source_quantity INTEGER NOT NULL CHECK(source_quantity >= 0),
        issue_quantity INTEGER,
        status TEXT NOT NULL CHECK(status IN ('pending','applied','needs_review')),
        reason_code TEXT NOT NULL,
        operation_id TEXT UNIQUE,
        idempotency_key TEXT UNIQUE,
        applied_at TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(account_key, order_id, item_id, variation_id),
        FOREIGN KEY(account_key, order_id) REFERENCES sales_inventory_orders(account_key, order_id),
        CHECK(units_per_sale IS NULL OR units_per_sale >= 1),
        CHECK(issue_quantity IS NULL OR issue_quantity >= 1),
        CHECK(status <> 'applied' OR applied_at IS NOT NULL),
        CHECK((internal_sku IS NULL) = (source_fingerprint IS NULL)),
        CHECK((operation_id IS NULL) = (idempotency_key IS NULL))
    ) STRICT
    """,
    "CREATE INDEX sales_inventory_items_by_status ON sales_inventory_order_items(status, updated_at)",
    """
    CREATE TRIGGER sales_inventory_orders_facts_immutable
    BEFORE UPDATE ON sales_inventory_orders
    WHEN NEW.account_key <> OLD.account_key OR NEW.order_id <> OLD.order_id
      OR NEW.source_fingerprint <> OLD.source_fingerprint
      OR NEW.created_at <> OLD.created_at
    BEGIN SELECT RAISE(ABORT, 'sales inventory order facts are immutable'); END
    """,
    """
    CREATE TRIGGER sales_inventory_orders_no_delete
    BEFORE DELETE ON sales_inventory_orders
    BEGIN SELECT RAISE(ABORT, 'sales inventory order ledger is retained'); END
    """,
    """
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
    BEGIN SELECT RAISE(ABORT, 'sales inventory item facts are immutable'); END
    """,
    """
    CREATE TRIGGER sales_inventory_items_no_delete
    BEFORE DELETE ON sales_inventory_order_items
    BEGIN SELECT RAISE(ABORT, 'sales inventory item ledger is retained'); END
    """,
)


def create_sales_inventory_tables(conn: object) -> None:
    """Apply the additive DDL tuple inside the caller's migration transaction."""
    execute = getattr(conn, "execute", None)
    if not callable(execute):
        raise TypeError("conn must be a sqlite connection")
    for statement in SALES_INVENTORY_MIGRATION:
        execute(statement)


__all__ = ["SALES_INVENTORY_MIGRATION", "create_sales_inventory_tables"]
