"""One completed snapshot per ML listing or Paris seller. No customer records."""
import json

FEEDBACK_SQL = ("""CREATE TABLE sales_feedback (
    account_key TEXT NOT NULL REFERENCES channel_accounts(channel_account_key),
    resource TEXT NOT NULL,
    attempted_at TEXT NOT NULL,
    observed_at TEXT,
    snapshot TEXT CHECK(snapshot IS NULL OR json_valid(snapshot)),
    failed INTEGER NOT NULL CHECK(failed IN (0,1)),
    PRIMARY KEY(account_key,resource)
) STRICT""",)


class FeedbackStore:
    def __init__(self, database):
        self.db = database

    def due(self, key, before, limit):
        conn = self.db.connect()
        try:
            return [row[0] for row in conn.execute("""
                WITH links(item) AS (
                    SELECT external_listing_id FROM channel_listings WHERE channel_account_key=?
                    UNION SELECT external_listing_id FROM external_listing_associations WHERE channel_account_key=?)
                SELECT item FROM links LEFT JOIN sales_feedback f ON f.account_key=? AND f.resource=item
                WHERE item GLOB 'MLC[0-9]*' AND (attempted_at IS NULL OR attempted_at<?)
                ORDER BY attempted_at, item LIMIT ?""", (key,key,key,before,limit))]
        finally:
            conn.close()

    def read(self, key, resources):
        conn = self.db.connect()
        try:
            return {item: dict(attempted=attempt, observed=date, failed=bool(failed),
                               data=json.loads(data) if data else None)
                    for item,attempt,date,failed,data in conn.execute("""
                    SELECT resource,attempted_at,observed_at,failed,snapshot FROM sales_feedback
                    WHERE account_key=? AND resource IN (SELECT value FROM json_each(?))""",
                    (key,json.dumps(sorted(resources))))}
        finally:
            conn.close()

    def save(self, ctx, gate, key, resource, now, data):
        payload = json.dumps(data, ensure_ascii=False) if data is not None else None
        conn = self.db.connect()
        try:
            with self.db.transaction(conn):
                gate.require_write_allowed_in_transaction(ctx, "sales.sync", conn)
                conn.execute("""INSERT INTO sales_feedback(account_key,resource,attempted_at,observed_at,snapshot,failed)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(account_key,resource) DO UPDATE SET
                    attempted_at=excluded.attempted_at, failed=excluded.failed,
                    observed_at=coalesce(excluded.observed_at,sales_feedback.observed_at),
                    snapshot=coalesce(excluded.snapshot,sales_feedback.snapshot)
                    WHERE excluded.attempted_at>sales_feedback.attempted_at""",
                    (key,resource,now,now if payload else None,payload,int(data is None)))
        finally:
            conn.close()
