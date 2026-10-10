"""Schema 40: immutable facts and component issue evidence for fixed-bundle sales."""

FIXED_BUNDLE_SALES_MIGRATION = (
    """
    CREATE TABLE sales_inventory_bundle_facts (
        account_key TEXT NOT NULL,
        order_id TEXT NOT NULL,
        item_id TEXT NOT NULL,
        variation_id TEXT NOT NULL DEFAULT '',
        source_fingerprint TEXT NOT NULL CHECK(length(source_fingerprint)=64 AND source_fingerprint NOT GLOB '*[^0-9a-f]*'),
        facts_fingerprint TEXT NOT NULL CHECK(length(facts_fingerprint)=64 AND facts_fingerprint NOT GLOB '*[^0-9a-f]*'),
        facts_json TEXT NOT NULL CHECK(json_valid(facts_json)),
        mapping_fingerprint TEXT NOT NULL CHECK(length(mapping_fingerprint)=64 AND mapping_fingerprint NOT GLOB '*[^0-9a-f]*'),
        product_key TEXT NOT NULL,
        hero_sha256 TEXT CHECK(hero_sha256 IS NULL OR (length(hero_sha256)=64 AND hero_sha256 NOT GLOB '*[^0-9a-f]*')),
        detail_sha256s_json TEXT NOT NULL CHECK(json_valid(detail_sha256s_json)),
        created_at TEXT NOT NULL,
        PRIMARY KEY(account_key, order_id, item_id, variation_id),
        FOREIGN KEY(account_key, order_id, item_id, variation_id)
            REFERENCES sales_inventory_order_items(account_key, order_id, item_id, variation_id)
    ) STRICT
    """,
    """
    CREATE TRIGGER sales_inventory_bundle_facts_no_update
    BEFORE UPDATE ON sales_inventory_bundle_facts
    BEGIN SELECT RAISE(ABORT, 'sales bundle facts are immutable'); END
    """,
    """
    CREATE TRIGGER sales_inventory_bundle_facts_no_delete
    BEFORE DELETE ON sales_inventory_bundle_facts
    BEGIN SELECT RAISE(ABORT, 'sales bundle facts are retained'); END
    """,
    "CREATE INDEX sales_inventory_bundle_facts_order ON sales_inventory_bundle_facts(account_key,order_id)",
)


def create_fixed_bundle_sales_tables(conn: object) -> None:
    """Apply the additive DDL inside the caller's migration transaction."""
    execute = getattr(conn, "execute", None)
    if not callable(execute):
        raise TypeError("conn must be a sqlite connection")
    for statement in FIXED_BUNDLE_SALES_MIGRATION:
        execute(statement)


__all__ = ["FIXED_BUNDLE_SALES_MIGRATION", "create_fixed_bundle_sales_tables"]
