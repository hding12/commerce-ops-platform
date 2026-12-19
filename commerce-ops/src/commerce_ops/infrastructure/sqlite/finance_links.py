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

    @staticmethod
    def _review_state(conn, account, months, targets):
        state = {
            "months": {},
            "targets": {},
            "version": conn.execute(
                "SELECT MAX(version) FROM ads_dataset_versions WHERE channel_account_key=?",
                (account,),
            ).fetchone()[0],
        }
        for month in months:
            row = conn.execute(
                """SELECT s.snapshot_id FROM finance_month_current p
               JOIN finance_month_snapshots s USING(snapshot_id)
               WHERE p.account_key=? AND p.month=? AND s.complete=1""",
                (account, month),
            ).fetchone()
            if row:
                state["months"][month] = row[0]
        for target in targets:
            row = conn.execute(
                "SELECT revision_id FROM product_revisions WHERE product_key=? ORDER BY revision_number DESC LIMIT 1",
                (target,),
            ).fetchone()
            if row:
                state["targets"][target] = row[0]
        return state

    def review_state(self, account, months, targets):
        conn = self.database.connect()
        try:
            conn.execute("BEGIN")
            return self._review_state(conn, account, months, targets)
        finally:
            conn.close()

    def record_review(
        self, context, account, before, evidence, confirm, fingerprint, now, gate
    ):
        """One atomic, append-only finance snapshot revision per affected month."""
        import hashlib, json, uuid
        from commerce_ops.application.contracts import ConflictError
        from commerce_ops.infrastructure.sqlite.finance_repository import (
            SQLiteFinanceRepository,
            _stamp,
        )

        repo = SQLiteFinanceRepository(self.database)
        months = sorted(evidence)
        stamp = _stamp(now)
        request = hashlib.sha256(
            repo._json([account, evidence, confirm]).encode()
        ).hexdigest()
        idem = "ad-review:" + confirm
        conn = self.database.connect()
        try:
            with self.database.transaction(conn):
                repo._gate(gate, context, conn)
                prior = conn.execute(
                    "SELECT job_id,request_fingerprint FROM finance_sync_jobs WHERE actor=? AND idempotency_key=?",
                    (context.actor, idem),
                ).fetchone()
                if prior:
                    if prior[1] != request:
                        raise ConflictError("Ad review already used")
                    return {"job_id": prior[0], "replayed": True}
                if (
                    confirm != fingerprint
                    or self._review_state(conn, account, months, before["targets"])
                    != before
                ):
                    raise ConflictError("Finance review changed")
                if conn.execute(
                    "SELECT 1 FROM finance_sync_jobs WHERE status IN ('queued','running') AND lease_until>?",
                    (stamp,),
                ).fetchone():
                    raise ConflictError("Finance sync active")
                job_id = str(uuid.uuid4())
                conn.execute(
                    """INSERT INTO finance_sync_jobs
                    (job_id,period,account_keys_json,months_json,status,completed_months,total_months,
                    lease_until,request_fingerprint,actor,idempotency_key,created_at,updated_at)
                    VALUES(?,?,?,?,'succeeded',?,?,?,?,?,?,?,?)""",
                    (
                        job_id,
                        months[0][:4],
                        repo._json([account]),
                        repo._json(months),
                        len(months),
                        len(months),
                        stamp,
                        request,
                        context.actor,
                        idem,
                        stamp,
                        stamp,
                    ),
                )
                for month, items in evidence.items():
                    old = before["months"][month]
                    row = conn.execute(
                        "SELECT payload_json,fetched_at FROM finance_month_snapshots WHERE snapshot_id=? AND account_key=? AND month=?",
                        (old, account, month),
                    ).fetchone()
                    payload = json.loads(row[0])
                    review = payload.setdefault("ad_reviews", {})
                    for item, decision in items.items():
                        if item in review and review[item] != decision:
                            raise ConflictError(
                                "Ad review conflicts with a prior decision"
                            )
                        if conn.execute(
                            """SELECT 1 FROM channel_listings WHERE channel_account_key=? AND external_listing_id=?
                          UNION ALL SELECT 1 FROM external_listing_associations WHERE channel_account_key=? AND external_listing_id=?""",
                            (account, item, account, item),
                        ).fetchone():
                            raise ConflictError("A channel link already exists")
                        review[item] = decision
                    raw = repo._json(payload)
                    sid = str(uuid.uuid4())
                    conn.execute(
                        "INSERT INTO finance_month_snapshots VALUES(?,?,?,?,?,?,?,?,?)",
                        (
                            sid,
                            job_id,
                            account,
                            month,
                            raw,
                            hashlib.sha256(raw.encode()).hexdigest(),
                            1,
                            row[1],
                            stamp,
                        ),
                    )
                    cur = conn.execute(
                        "UPDATE finance_month_current SET snapshot_id=? WHERE account_key=? AND month=? AND snapshot_id=?",
                        (sid, account, month, old),
                    )
                    if cur.rowcount != 1:
                        raise ConflictError("Snapshot changed")
                    repo._audit_event(
                        conn,
                        context,
                        "finance.ads.reviewed",
                        job_id,
                        now,
                        {
                            "account_key": account,
                            "month": month,
                            "previous": old,
                            "current": sid,
                            "count": len(items),
                            "fingerprint": confirm,
                        },
                    )
                return {"job_id": job_id, "replayed": False}
        finally:
            conn.close()
