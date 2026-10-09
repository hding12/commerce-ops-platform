"""Additive storage for the latest sanitized shipment manifest observation."""

SALES_PICKING_MIGRATION = (
    """
    CREATE TABLE sales_shipment_contents (
        account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
        shipment_id TEXT NOT NULL,
        manifest_json TEXT,
        observed_at TEXT,
        last_attempt_at TEXT NOT NULL,
        last_outcome TEXT NOT NULL CHECK(last_outcome IN ('available','unavailable','invalid')),
        PRIMARY KEY(account_key, shipment_id),
        CHECK(manifest_json IS NULL OR (json_valid(manifest_json) AND json_type(manifest_json)='array'))
    ) STRICT
    """,
)
