"""Independent, versioned MLC observation store. No changes to the main DB schema."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from .catalog_read_cache import _private, _stamp
from ...application.contracts import ConfigurationError
from ...application.contracts.errors import ConflictError

_SCHEMA = """
CREATE TABLE IF NOT EXISTS observation(
 id INTEGER PRIMARY KEY, category TEXT NOT NULL, week TEXT NOT NULL,
 digest TEXT NOT NULL, payload TEXT NOT NULL, UNIQUE(category,week,digest));
CREATE TABLE IF NOT EXISTS attempt(
 id INTEGER PRIMARY KEY, shop TEXT NOT NULL, category TEXT NOT NULL, week TEXT NOT NULL,
 actor TEXT NOT NULL, started INTEGER NOT NULL, ended INTEGER, status TEXT NOT NULL,
 snapshot INTEGER REFERENCES observation(id));
CREATE INDEX IF NOT EXISTS attempts ON attempt(week,category,id);
CREATE TABLE IF NOT EXISTS directory(
 category TEXT PRIMARY KEY,name TEXT NOT NULL,parent TEXT,items INTEGER,observed INTEGER);
CREATE TABLE IF NOT EXISTS preference(
 shop TEXT,actor TEXT,category TEXT,word TEXT,enabled INTEGER, revision INTEGER,
 PRIMARY KEY(shop,actor,category,word));
CREATE TABLE IF NOT EXISTS schedules(shop TEXT PRIMARY KEY,actor TEXT, enabled INTEGER,revision INTEGER);
CREATE TABLE IF NOT EXISTS change_log(
 actor TEXT, key TEXT, action TEXT, shop TEXT, fingerprint TEXT, recorded INTEGER,
 PRIMARY KEY(actor,key));
"""


def compact(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class MarketArchive:
    def __init__(self, paths, database, gate):
        self.root = Path(paths.real_data_root)
        self.folder = self.root / ".market-v1"
        self.file = self.folder / "history.sqlite3"
        self.database, self.gate = database, gate

    def _check(self, create=False):
        _stamp(self.root, directory=True)
        if create:
            self.folder.mkdir(mode=0o700, exist_ok=True)
        if not os.path.lexists(self.folder):
            return False
        _private(self.folder, True)
        if create:
            try:
                os.close(
                    os.open(self.file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                )
            except FileExistsError:
                pass
        if not os.path.lexists(self.file):
            return False
        _private(self.file)
        for suffix in ("-journal", "-wal", "-shm"):
            try:
                _private(str(self.file) + suffix)
            except FileNotFoundError:
                pass
        return True

    @contextmanager
    def _open(self, ctx=None):
        try:
            if ctx is None:
                if not self._check():
                    yield None
                    return
                with closing(
                    sqlite3.connect(
                        self.file.as_uri() + "?mode=ro", uri=True, timeout=2
                    )
                ) as db:
                    db.execute("PRAGMA trusted_schema=OFF")
                    db.execute("BEGIN")
                    yield (
                        db
                        if db.execute("PRAGMA user_version").fetchone()[0] == 1
                        else None
                    )
                return
            # The main BEGIN IMMEDIATE fences maintenance transitions. Never hold it across IO to ML.
            with (
                closing(self.database.connect()) as main,
                self.database.transaction(main),
            ):
                self.gate.require_write_allowed_in_transaction(
                    ctx, "market.archive", main
                )
                self._check(True)
                with closing(sqlite3.connect(self.file, timeout=2)) as db:
                    db.execute("PRAGMA trusted_schema=OFF")
                    db.execute("PRAGMA foreign_keys=ON")
                    version = db.execute("PRAGMA user_version").fetchone()[0]
                    if version == 0:
                        db.executescript(
                            "BEGIN IMMEDIATE;"
                            + _SCHEMA
                            + "PRAGMA user_version=1;COMMIT;"
                        )
                    elif version != 1:
                        raise ValueError()
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        yield db
        except (sqlite3.Error, OSError, ValueError):
            raise ConfigurationError("市场历史库暂不可用") from None

    def settings(self, shop, actor):
        with self._open() as db:
            prefs, schedule = [], None
            if db:
                prefs = [
                    dict(category=c, word=w, enabled=bool(e), revision=r)
                    for c, w, e, r in db.execute(
                        "SELECT category,word,enabled,revision FROM preference WHERE shop=? AND actor=?",
                        (shop, actor),
                    )
                ]
                schedule = db.execute(
                    "SELECT enabled,revision FROM schedules WHERE shop=?", (shop,)
                ).fetchone()
            return dict(
                stars=prefs,
                enabled=bool(schedule and schedule[0]),
                revision=schedule[1] if schedule else 0,
            )

    def change(self, ctx, shop, action, category, word, enabled, revision, key, now):
        digest = sha256(
            compact([shop, action, category, word, enabled, revision]).encode()
        ).hexdigest()
        with self._open(ctx) as db:
            prior = db.execute(
                "SELECT fingerprint FROM change_log WHERE actor=? AND key=?",
                (ctx.actor, key),
            ).fetchone()
            if prior:
                if prior[0] != digest:
                    raise ConflictError("操作标识已使用")
                return
            if action == "schedule":
                before = db.execute(
                    "SELECT revision FROM schedules WHERE shop=?", (shop,)
                ).fetchone()
                if (before[0] if before else 0) != revision:
                    raise ConflictError("采集设置已变化，请刷新")
                db.execute(
                    "INSERT OR REPLACE INTO schedules VALUES(?,?,?,?)",
                    (
                        shop,
                        ctx.triggered_by
                        if ctx.source.value == "cli" and ctx.triggered_by
                        else ctx.actor,
                        int(enabled),
                        revision + 1,
                    ),
                )
            else:
                args = (shop, ctx.actor, category, word)
                before = db.execute(
                    "SELECT revision FROM preference WHERE shop=? AND actor=? AND category=? AND word=?",
                    args,
                ).fetchone()
                if (before[0] if before else 0) != revision:
                    raise ConflictError("关注已变化，请刷新")
                if (
                    enabled
                    and db.execute(
                        "SELECT 1 FROM preference WHERE shop=? AND actor=? AND enabled=1 LIMIT 1 OFFSET 99",
                        args[:2],
                    ).fetchone()
                    is not None
                ):
                    raise ConflictError("每个店铺最多关注 100 项")
                db.execute(
                    "INSERT OR REPLACE INTO preference VALUES(?,?,?,?,?,?)",
                    (*args, int(enabled), revision + 1),
                )
            db.execute(
                "INSERT INTO change_log VALUES(?,?,?,?,?,?)",
                (ctx.actor, key, action, shop, digest, now),
            )

    def schedules(self):
        with self._open() as db:
            return (
                list(
                    db.execute(
                        "SELECT shop,actor FROM schedules WHERE enabled=1 ORDER BY shop"
                    )
                )
                if db
                else []
            )

    def targets(self, shop):
        with self._open() as db:
            if not db:
                return []
            return [
                r[0]
                for r in db.execute(
                    "SELECT DISTINCT category FROM preference WHERE enabled=1 AND shop=? UNION SELECT category FROM directory WHERE parent='MLC' ORDER BY category",
                    (shop,),
                )
            ]

    def no_public(self, cat, week):
        with self._open() as db:
            return bool(db and self._no_public(db, cat, week))

    @staticmethod
    def _no_public(db, cat, week):
        return db.execute(
            "SELECT 1 FROM attempt WHERE category=? AND week=? AND status='no_public' LIMIT 1",
            (cat, week),
        ).fetchone() is not None

    def current(self, cat, week):
        with self._open() as db:
            row = (
                db
                and db.execute(
                    """SELECT o.payload,a.started FROM observation o JOIN attempt a ON a.snapshot=o.id
              WHERE a.category=? AND a.week=? ORDER BY a.id DESC LIMIT 1""",
                    (cat, week),
                ).fetchone()
            )
            return self._observed(*row) if row else None

    @staticmethod
    def _observed(payload, started):
        obj = json.loads(payload)
        obj["fetched_at"] = datetime.fromtimestamp(started, timezone.utc).isoformat()
        return obj

    def overview(self, shop, weeks):
        result = dict(history={}, directory={}, last={})
        with self._open() as db:
            if not db:
                return result
            for cat, name, parent, items, observed in db.execute(
                "SELECT * FROM directory"
            ):
                result["directory"][cat] = dict(
                    name=name, parent=parent, items=items, observed=observed
                )
            for cat, t, s in db.execute(
                """SELECT category,started,status FROM attempt WHERE id IN
                  (SELECT max(id) FROM attempt WHERE shop=? AND week=? GROUP BY category)""",
                (shop, weeks[-1]),
            ):
                result["last"][cat] = dict(at=t, status=s)
            for cat, started in db.execute(
                "SELECT category,max(started) FROM attempt WHERE week=? AND status='no_public' GROUP BY category",
                (weeks[-1],),
            ):
                result["last"][cat] = dict(at=started, status="no_public")
            for cat, w, p, started in db.execute(
                """SELECT a.category,a.week,o.payload,a.started FROM attempt a JOIN observation o ON a.snapshot=o.id
                WHERE a.id IN (SELECT max(id) FROM attempt WHERE week BETWEEN ? AND ?
                AND snapshot IS NOT NULL GROUP BY category,week)""",
                (weeks[0], weeks[-1]),
            ):
                chart = self._observed(p, started)
                if w != weeks[-1]:
                    chart["rows"] = [{"keyword": r["keyword"]} for r in chart["rows"]]
                result["history"].setdefault(cat, {})[w] = chart
            return result

    @staticmethod
    def _due(db, shop, cat, week, now, force):
        if MarketArchive._no_public(db, cat, week):
            return False
        prior = db.execute(
            """SELECT status,started FROM attempt WHERE category=? AND week=?
            AND (shop=? OR status IN ('ok','pending')) ORDER BY id DESC LIMIT 1""",
            (cat, week, shop),
        ).fetchone()
        if prior:
            status, t = prior
            if status == "ok" and (not force or now - t < 3600):
                return False
            if status == "pending" and now - t < 180:
                return False
            if not force and (
                status in ("auth", "missing")
                or now - t < 3600
                or db.execute(
                    "SELECT count(*) FROM attempt WHERE shop=? AND category=? AND week=?",
                    (shop, cat, week),
                ).fetchone()[0]
                >= 3
            ):
                return False
        return True

    def due(self, shop, cats, week, now):
        with self._open() as db:
            if db:
                for cat in cats:
                    if self._due(db, shop, cat, week, now, False):
                        return cat
        return None

    def claim(self, ctx, shop, cat, week, now, force, key=None):
        with self._open(ctx) as db:
            if key:
                digest = sha256(compact([shop, "refresh", cat]).encode()).hexdigest()
                prior = db.execute(
                    "SELECT fingerprint FROM change_log WHERE actor=? AND key=?",
                    (ctx.actor, key),
                ).fetchone()
                if prior:
                    if prior[0] != digest:
                        raise ConflictError("操作标识已使用")
                    return None
            if not self._due(db, shop, cat, week, now, force):
                return None
            if db.execute(
                """SELECT 1 FROM attempt WHERE started>=? AND
                    (started>? OR (status='limited' AND started>?) OR (status='auth' AND shop=? AND started>?)) LIMIT 1""",
                (now - 3600, now - 30, now - 1800, shop, now - 3600),
            ).fetchone():
                return 0
            if (
                db.execute(
                    "SELECT count(*) FROM attempt WHERE week=?", (week,)
                ).fetchone()[0]
                >= 600
            ):
                return 0
            db.execute(
                "UPDATE attempt SET status='timeout',ended=? WHERE status='pending' AND started<=?",
                (now, now - 180),
            )
            if key:
                db.execute(
                    "INSERT INTO change_log VALUES(?,?,?,?,?,?)",
                    (ctx.actor, key, "refresh", shop, digest, now),
                )
            return db.execute(
                "INSERT INTO attempt(shop,category,week,actor,started,status) VALUES(?,?,?,?,?,'pending')",
                (shop, cat, week, ctx.actor, now),
            ).lastrowid

    def finish(self, ctx, ticket, status, now, result=None, entries=()):
        with self._open(ctx) as db:
            row = db.execute(
                "SELECT category,week FROM attempt WHERE id=? AND status='pending'",
                (ticket,),
            ).fetchone()
            if not row:
                return
            sid = None
            if result is not None:
                digest = sha256(compact(result["rows"]).encode()).hexdigest()
                db.execute(
                    "INSERT OR IGNORE INTO observation(category,week,digest,payload) VALUES(?,?,?,?)",
                    (*row, digest, compact(result)),
                )
                sid = db.execute(
                    "SELECT id FROM observation WHERE category=? AND week=? AND digest=?",
                    (*row, digest),
                ).fetchone()[0]
            db.executemany(
                """INSERT INTO directory VALUES(?,?,?,?,?) ON CONFLICT(category) DO UPDATE SET
                name=excluded.name,parent=excluded.parent,items=coalesce(excluded.items,items),
                observed=CASE WHEN excluded.items IS NULL THEN observed ELSE excluded.observed END""",
                [(*item, now if item[-1] is not None else None) for item in entries],
            )
            db.execute(
                "UPDATE attempt SET snapshot=?,ended=?,status=? WHERE id=?",
                (sid, now, status, ticket),
            )
