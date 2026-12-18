"""Narrow, account-scoped candidates. Never rewrite historical SKU or cost facts."""

from commerce_ops.infrastructure.sqlite.existing_listing_binding import _time


class FinanceLinks:
    def __init__(self, database):
        self.database = database

    def read(self, account, now):
        conn = self.database.connect()
        try:
            conn.execute("BEGIN")
            stamp = _time(now)
            aliases = conn.execute(
                """
                SELECT source_product_key,target_product_key FROM existing_listing_binding_migrations
                WHERE effective_at<=?
                UNION SELECT s.source_product_key,m.target_product_key
                FROM existing_listing_binding_batch_sources s
                JOIN existing_listing_binding_batch_migrations m USING(migration_id)
                WHERE m.effective_at<=?
            """,
                (stamp, stamp),
            ).fetchall()
            links = conn.execute(
                """
                SELECT external_listing_id,product_key FROM channel_listings
                WHERE channel_account_key=? AND external_listing_id IS NOT NULL
                UNION SELECT external_listing_id,product_key FROM external_listing_associations
                WHERE channel_account_key=?
            """,
                (account, account),
            ).fetchall()
            return [tuple(r) for r in aliases], [tuple(r) for r in links]
        finally:
            conn.close()
