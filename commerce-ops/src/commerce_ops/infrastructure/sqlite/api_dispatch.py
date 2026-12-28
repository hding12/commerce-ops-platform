"""One atomic admission across processes. No credentials, URLs or payloads."""

import json
from math import ceil
from random import uniform
from time import sleep, time
from types import SimpleNamespace
from uuid import uuid4

from ...application.contracts import ConfigurationError, ExecutionContext, Source
from ...application.request_policy import policy, pool
from .api_usage import UsageStore

_SCHEMA = """
CREATE TABLE bucket(k TEXT PRIMARY KEY, rpm INTEGER, until_at REAL, strikes INTEGER, last REAL, changed REAL, probe TEXT);
CREATE TABLE leases(id TEXT PRIMARY KEY, k TEXT, shop TEXT, started REAL, expires REAL, priority INTEGER);
CREATE INDEX by_start ON leases(started);
CREATE INDEX by_key ON leases(k,started);
CREATE TABLE decisions(at REAL, route TEXT, shop TEXT, source TEXT, delay INTEGER, blocked INTEGER, retry INTEGER, priority INTEGER);
CREATE INDEX by_time ON decisions(at);
CREATE TABLE backlog(task TEXT, batch INTEGER, data TEXT, PRIMARY KEY(task,batch));
CREATE TABLE faults(at REAL, kind TEXT, n INTEGER);
"""
_CTX = ExecutionContext(
    actor="system:api_usage", source=Source.WORKER, triggered_by="system:meter"
)


class Dispatch(UsageStore):
    schema = _SCHEMA

    def __init__(self, usage):
        self.root, self.folder = usage.root, usage.folder
        self.file = self.folder / "dispatch.sqlite3"
        self.database, self.gate = usage.database, usage.gate

    def admit(self, route, shop, source, level, ttl, *, now=None, last_try=False):
        key, p = pool(route), policy(route)
        with self._open(_CTX) as db:
            t = time() if now is None else now
            db.execute(
                "DELETE FROM leases WHERE started<=? AND expires<=?", (t - 60, t)
            )
            db.execute(
                "DELETE FROM decisions WHERE rowid IN (SELECT rowid FROM decisions WHERE at<? LIMIT 200)",
                (t - 14 * 86400,),
            )
            db.execute("DELETE FROM faults WHERE at<?", (t - 14 * 86400,))
            db.execute(
                "INSERT OR IGNORE INTO bucket VALUES(?,?,0,0,0,?,'')", (key, p.rpm, t)
            )
            rpm, until, strikes, last = db.execute(
                "SELECT rpm,until_at,strikes,last FROM bucket WHERE k=?",
                (key,),
            ).fetchone()
            rpm = min(rpm, p.rpm)
            wait = max(0, until - t, last + p.spacing - t)
            live, active, recent = 0, 0, []
            app, seller = [], []
            for k, s, start, expires in db.execute(
                "SELECT k,shop,started,expires FROM leases ORDER BY started"
            ):
                if start > t - 60:
                    app.append(start)
                    if s == shop:
                        seller.append(start)
                    if k == key:
                        recent.append(start)
                if expires > t:
                    live += 1
                    active += int(k == key)
            # Reserve headroom for interactive operations and reconciliation.
            cap = (600, 570, 540, 480, 420)[level]
            for stamps, limit in ((app, cap), (seller, min(cap, 540)), (recent, rpm)):
                if len(stamps) >= limit:
                    wait = max(wait, stamps[-limit] + 60 - t)
            if (
                live >= (16 if level <= 1 else 12)
                or active >= p.parallel
                or (strikes and active)
            ):
                wait = max(wait, 0.25)
            if wait > 0:
                if last_try or wait > 1:
                    db.execute(
                        "INSERT INTO decisions VALUES(?,?,?,?,?,?,?,?)",
                        (t, route, shop, source, 0, 1, ceil(wait), level),
                    )
                return None, wait
            lease = uuid4().hex
            db.execute(
                "INSERT INTO leases VALUES(?,?,?,?,?,?)",
                (lease, key, shop, t, t + ttl, level),
            )
            db.execute(
                "UPDATE bucket SET last=?,probe=? WHERE k=?",
                (t, lease if strikes else "", key),
            )
            return lease, 0

    def cancel(self, lease):
        with self._open(_CTX) as db:
            db.execute("DELETE FROM leases WHERE id=?", (lease,))

    def finish(
        self, route, shop, source, level, lease, code, wait_ms, retry, *, now=None
    ):
        # Retry only the idempotent local lease update, never the network operation.
        for attempt in range(3):
            try:
                return self._finish(
                    route, shop, source, level, lease, code, wait_ms, retry, now=now
                )
            except ConfigurationError as exc:
                kind = getattr(exc, "failure_kind", "")
                if attempt == 2 or not kind.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")):
                    raise
                sleep(0.05 * (attempt + 1))

    def _finish(self, route, shop, source, level, lease, code, wait_ms, retry, *, now):
        key, p = pool(route), policy(route)
        with self._open(_CTX) as db:
            t = time() if now is None else now
            if not db.execute(
                "UPDATE leases SET expires=0 WHERE id=? AND k=? AND expires>0",
                (lease, key),
            ).rowcount:
                return
            rpm, until, strikes, changed, probe = db.execute(
                "SELECT rpm,until_at,strikes,changed,probe FROM bucket WHERE k=?",
                (key,),
            ).fetchone()
            if code == 429:
                secs = max(
                    retry, min(3600, p.cooldown * (1, 3, 6, 12)[min(strikes, 3)])
                )
                if not retry:
                    secs += uniform(0, min(30, secs * 0.1))
                db.execute(
                    "UPDATE bucket SET rpm=?,until_at=?,strikes=strikes+1,changed=?,probe='' WHERE k=?",
                    (
                        max(1, rpm // 2) if p.adaptive else rpm,
                        max(until, t + secs),
                        t,
                        key,
                    ),
                )
            elif code and 200 <= code < 300 and (not strikes or probe == lease):
                if strikes:
                    db.execute(
                        "UPDATE bucket SET strikes=0,until_at=0,changed=?,probe='' WHERE k=?",
                        (t, key),
                    )
                elif p.adaptive and rpm < p.rpm and t - changed >= 900:
                    db.execute(
                        "UPDATE bucket SET rpm=?,changed=? WHERE k=?",
                        (min(p.rpm, rpm + max(1, p.rpm // 10)), t, key),
                    )
            if wait_ms or code == 429:
                db.execute(
                    "INSERT INTO decisions VALUES(?,?,?,?,?,?,?,?)",
                    (t, route, shop, source, wait_ms, 0, retry, level),
                )

    def enqueue(self, task, events, final, missed, kind):
        fields = (
            "module",
            "action",
            "shop",
            "source",
            "actor",
            "id",
            "started",
            "parent",
            "state",
            "cached",
            "batch",
            "incomplete",
        )
        raw = json.dumps([{k: getattr(task, k) for k in fields}, events, final, missed])
        with self._open(_CTX) as db:
            if db.execute("SELECT count(*) FROM backlog").fetchone()[0] >= 2048:
                raise ValueError("meter queue full")
            db.execute(
                "INSERT OR IGNORE INTO backlog VALUES(?,?,?)",
                (task.id, task.batch, raw),
            )
            db.execute("INSERT INTO faults VALUES(?,?,?)", (time(), kind, len(events)))

    def drain(self, usage, task_id):
        with self._open() as db:
            if not db:
                return
            rows = db.execute(
                "SELECT task,batch,data FROM backlog ORDER BY task=? DESC,task,batch LIMIT 8",
                (task_id,),
            ).fetchall()
        for key, batch, data in rows:
            meta, events, final, missed = json.loads(data)
            usage._record(SimpleNamespace(**meta), events, final, missed)
            with self._open(_CTX) as db:
                db.execute("DELETE FROM backlog WHERE task=? AND batch=?", (key, batch))
        if len(rows) == 8 and rows[-1][0] == task_id:
            raise ValueError("pending earlier batches")
