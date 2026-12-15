from __future__ import annotations

from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.product_management_references import SQLiteProductManagementReferenceQuery


def test_reference_query_returns_only_product_scoped_identity_without_plan_payload_decode(tmp_path):
    database = SQLiteDatabase(tmp_path / "references.sqlite3")
    conn = database.connect()
    try:
        conn.executescript("""
            CREATE TABLE listing_plans(plan_id TEXT, channel_account_key TEXT, product_key TEXT);
            CREATE TABLE listing_plan_snapshots(plan_id TEXT, content_json TEXT);
            CREATE TABLE channel_listings(listing_key TEXT, channel_account_key TEXT, product_key TEXT);
            INSERT INTO listing_plans VALUES ('target-plan', 'acct-target', 'target-product');
            INSERT INTO listing_plans VALUES ('other-plan', 'acct-other', 'other-product');
            INSERT INTO listing_plan_snapshots VALUES ('target-plan', 'deliberately-not-json');
            INSERT INTO listing_plan_snapshots VALUES ('other-plan', 'also-not-json');
            INSERT INTO channel_listings VALUES ('target-listing', 'acct-target', 'target-product');
            INSERT INTO channel_listings VALUES ('target-listing', 'acct-second', 'target-product');
            INSERT INTO channel_listings VALUES ('other-listing', 'acct-other', 'other-product');
        """)
    finally:
        conn.close()

    result = SQLiteProductManagementReferenceQuery(database).list_product_references("target-product")
    assert result == {
        "plans": ({"channel_account_key": "acct-target", "product_key": "target-product", "plan_id": "target-plan"},),
        "listings": (
            {"channel_account_key": "acct-second", "product_key": "target-product", "listing_key": "target-listing"},
            {"channel_account_key": "acct-target", "product_key": "target-product", "listing_key": "target-listing"},
        ),
    }
