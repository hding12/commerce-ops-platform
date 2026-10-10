"""Append-only schema additions for channel plans and packaging-scoped prices.

The main migration registry assigns this tuple schema version 35. Existing rows are
kept intact and receive NULL packaging identity, which is the legacy single-unit scope.
"""

PACKAGING_CHANNEL_MIGRATION = (
    "ALTER TABLE listing_plan_snapshots ADD COLUMN packaging_id TEXT",
    "ALTER TABLE listing_plan_snapshots ADD COLUMN packaging_version INTEGER "
    "CHECK (packaging_version IS NULL OR "
    "(typeof(packaging_version) = 'integer' AND packaging_version >= 1))",
    "ALTER TABLE channel_price_records ADD COLUMN packaging_id TEXT "
    "CHECK (packaging_id IS NULL OR (packaging_id <> '' AND "
    "packaging_id NOT GLOB '*[' || char(1) || '-' || char(32) || char(127) || ']*'))",
    "CREATE INDEX channel_price_scope_current ON channel_price_records "
    "(channel_account_key, internal_sku, packaging_id, price_record_seq DESC)",
)

__all__ = ["PACKAGING_CHANNEL_MIGRATION"]
