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

    def queue(self, key, now, limit):
        """Two bounded lanes. Reserve up to a quarter for retries, borrow idle slots."""
        conn = self.db.connect()
        try:
            pause = conn.execute("""SELECT max(retry_not_before) FROM sales_feedback
                WHERE account_key=? AND failed=1""", (key,)).fetchone()[0]
            rows = conn.execute("""
                WITH links(item) AS (
                    SELECT external_listing_id FROM channel_listings WHERE channel_account_key=?
                    UNION SELECT external_listing_id FROM external_listing_associations WHERE channel_account_key=?)
                SELECT item, failed,
                    CASE WHEN failed=0 AND json_type(snapshot,'$.pageable') IS NULL
                         AND json_extract(snapshot,'$.rating.scope') IS NULL
                         AND (json_extract(snapshot,'$.incomplete')=1 OR json_array_length(snapshot,'$.reviews')>0)
                         THEN 1 ELSE 0 END AS legacy,
                    CASE WHEN failed=0 THEN json_extract(snapshot,'$.rating.scope') END,
                    CASE WHEN failed=0 THEN json_extract(snapshot,'$.rating.levels') END,
                    json_extract(snapshot,'$.reviews[0].id'),
                    attempted_at IS NULL OR
                    julianday(?) >= julianday(attempted_at) + CASE
                      WHEN failed=0 THEN 720
                      WHEN last_error_code IN ('http_401','http_403','http_429') THEN 60
                      ELSE 5 * (1 << min(4,max(0,failure_count-1))) END / 1440.0
                FROM links LEFT JOIN sales_feedback f ON f.account_key=? AND f.resource=item
                WHERE item GLOB 'MLC[0-9]*' ORDER BY attempted_at,item""", (key,key,now,key)).fetchall()
            normal, retries, waiting = [], [], 0
            # Give each distinct review pool a turn before revisiting its siblings.
            # The first ID is only a scheduling hint, never proof of membership.
            # Preserve this priority across batches: a pool sampled last round
            # should not use the next round's first slot again.
            pools = {hint for _, _, _, scope, _, hint, _ in rows
                     if hint and scope and scope.startswith(("catalog:", "family:"))}
            first, siblings = [], []
            # Rotate the oldest member first. Never suppress retries or
            # unsampled items, and never copy a snapshot to another listing.
            sampled = {(scope, levels, hint) for _, _, _, scope, levels, hint, ready in rows
                       if scope and scope.startswith("family:") and not ready}
            for item, failed, legacy, scope, levels, hint, ready in rows:
                if legacy:
                    (siblings if hint and hint in pools else first).append(item)
                    pools.add(hint)
                    continue
                if ready:
                    if scope and scope.startswith("family:"):
                        pool = (scope, levels, hint)
                        if pool in sampled:
                            continue
                        sampled.add(pool)
                    (retries if failed else normal).append(item)
                elif failed:
                    waiting += 1
            if first or siblings:
                # Keep capacity for normal refreshes during the one-time backfill.
                priority = first + siblings
                slots = max(1, limit // 2)
                normal = priority[:slots] + normal + priority[slots:]
            take = min(len(retries), max(limit // 4, limit - len(normal)))
            batch = retries[:take] + normal[:limit-take]
            counts = dict(refresh_due=len(normal), retry_due=len(retries), retry_waiting=waiting)
            if pause and pause > now:
                return [], dict(counts, paused_until=pause)
            return batch, counts
        finally:
            conn.close()

    def read(self, key, resources):
        conn = self.db.connect()
        try:
            return {item: dict(attempted=attempt, observed=date, failed=bool(failed), error_code=code, failure_count=count,
                               data=json.loads(data) if data else None)
                    for item,attempt,date,failed,data,code,count in conn.execute("""
                    SELECT resource,attempted_at,observed_at,failed,snapshot,last_error_code,failure_count FROM sales_feedback
                    WHERE account_key=? AND resource IN (SELECT value FROM json_each(?))""",
                    (key,json.dumps(sorted(resources))))}
        finally:
            conn.close()

    def save(self, ctx, gate, key, resource, now, data, *, error_code="unexpected", retry_not_before=None):
        payload = json.dumps(data, ensure_ascii=False) if data is not None else None
        conn = self.db.connect()
        try:
            with self.db.transaction(conn):
                gate.require_write_allowed_in_transaction(ctx, "sales.sync", conn)
                conn.execute("""INSERT INTO sales_feedback(account_key,resource,attempted_at,observed_at,snapshot,failed,last_error_code,failure_count,retry_not_before)
                    VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(account_key,resource) DO UPDATE SET
                    attempted_at=excluded.attempted_at, failed=excluded.failed,
                    last_error_code=excluded.last_error_code, retry_not_before=excluded.retry_not_before,
                    failure_count=CASE WHEN excluded.failed THEN sales_feedback.failure_count+1 ELSE 0 END,
                    observed_at=coalesce(excluded.observed_at,sales_feedback.observed_at),
                    snapshot=coalesce(excluded.snapshot,sales_feedback.snapshot)
                    WHERE excluded.attempted_at>sales_feedback.attempted_at""",
                    (key,resource,now,now if payload else None,payload,int(data is None),error_code if data is None else None,int(data is None),retry_not_before))
        finally:
            conn.close()
