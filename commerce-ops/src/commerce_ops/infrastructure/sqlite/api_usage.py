"""Independent local ledger. Batches commit only after network I/O."""

import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from time import time
from zoneinfo import ZoneInfo

from ...application.contracts import ConfigurationError, ExecutionContext, Source
from .catalog_read_cache import _private, _stamp

_TZ = ZoneInfo("America/Santiago")
_SCHEMA = """
CREATE TABLE task(
 id TEXT PRIMARY KEY, started REAL, ended REAL, module TEXT, action TEXT, shop TEXT,
 source TEXT, actor TEXT, parent TEXT, state TEXT, cached INTEGER DEFAULT 0,
 sent INTEGER DEFAULT 0, retries INTEGER DEFAULT 0, limited INTEGER DEFAULT 0,
 failed INTEGER DEFAULT 0, uncertain INTEGER DEFAULT 0, batch INTEGER DEFAULT -1);
CREATE INDEX task_time ON task(started);
CREATE TABLE attempt(
 id INTEGER PRIMARY KEY, task_id TEXT REFERENCES task(id) ON DELETE CASCADE,
 started REAL, endpoint TEXT, code INTEGER, ms INTEGER, reason TEXT, retry INTEGER);
CREATE INDEX task_events ON attempt(task_id,id);
CREATE INDEX event_time ON attempt(started);
CREATE TABLE rollup(
 grain TEXT, bucket INTEGER, shop TEXT, module TEXT, endpoint TEXT,
 sent INTEGER, retries INTEGER, limited INTEGER, errors INTEGER, ms INTEGER, cached INTEGER,
 PRIMARY KEY(grain,bucket,shop,module,endpoint)) WITHOUT ROWID;
CREATE TABLE loss(at REAL, missed INTEGER);
CREATE TABLE housekeeping(last REAL);
INSERT INTO housekeeping VALUES(0);
"""
_SUM = """INSERT INTO rollup VALUES(?,?,?,?,?,?,?,?,?,?,?)
 ON CONFLICT DO UPDATE SET sent=sent+excluded.sent,retries=retries+excluded.retries,
 limited=limited+excluded.limited,errors=errors+excluded.errors,ms=ms+excluded.ms,cached=cached+excluded.cached"""
_ISSUE = "state IN ('待对账','执行异常','未完成')"
_DIMENSIONS = {"module", "action", "shop", "actor", "endpoint"}
_STATUS = {
    "全部任务": "1",
    "需关注": _ISSUE,
    "触发 429": "limited>0",
    "有重试": "retries>0",
    "缓存命中": "cached>0",
    "暂无公开榜单": "state='暂无公开榜单'",
}


def local(ts):
    return datetime.fromtimestamp(ts, _TZ)


def buckets(ts):
    yield "hour", int(ts) // 3600 * 3600
    yield (
        "day",
        int(
            local(ts)
            .replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
            .timestamp()
        ),
    )


class UsageStore:
    schema = _SCHEMA
    def __init__(self, paths, database, gate):
        self.root = Path(paths.real_data_root)
        self.folder = self.root / ".api-usage-v1"
        self.file = self.folder / "usage.sqlite3"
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
                        self.file.as_uri() + "?mode=ro", uri=True, timeout=0.45
                    )
                ) as db:
                    db.execute("PRAGMA trusted_schema=OFF")
                    db.execute("BEGIN")
                    if db.execute("PRAGMA user_version").fetchone()[0] != 1:
                        raise ValueError()
                    yield db
                return
            # The main BEGIN IMMEDIATE fences maintenance transitions. Never hold it across IO to ML.
            with closing(self.database.connect()) as main:
                main.execute("PRAGMA busy_timeout=450")
                with self.database.transaction(main):
                    self.gate.require_write_allowed_in_transaction(
                        ctx, "api_usage.record", main
                    )
                    self._check(True)
                    with closing(sqlite3.connect(self.file, timeout=0.45)) as db:
                        db.execute("PRAGMA trusted_schema=OFF")
                        db.execute("PRAGMA foreign_keys=ON")
                        version = db.execute("PRAGMA user_version").fetchone()[0]
                        if version == 0:
                            db.executescript(
                                "BEGIN IMMEDIATE;"
                                + self.schema
                                + "PRAGMA user_version=1;COMMIT;"
                            )
                        elif version != 1:
                            raise ValueError()
                        with db:
                            db.execute("BEGIN IMMEDIATE")
                            yield db
        except (sqlite3.Error, OSError, ValueError) as exc:
            failure = ConfigurationError("API 用量库暂不可用")
            failure.failure_kind = (
                getattr(exc, "sqlite_errorname", None) or type(exc).__name__
            )
            raise failure from None

    def record(self, task, events, final, missed):
        from .api_dispatch import Dispatch
        from time import sleep

        control = Dispatch(self)
        for i in range(3):
            try:
                control.drain(self, task.id)
                return self._record(task, events, final, missed)
            except (ConfigurationError, ValueError) as exc:
                kind = getattr(exc, "failure_kind", type(exc).__name__)
                if i == 2:
                    control.enqueue(task, events, final, missed, kind)
                    return
                sleep(0.04 * (i + 1))

    def _record(self, task, events, final, missed):
        now = time()
        ctx = ExecutionContext(
            actor="system:api_usage", source=Source.WORKER, triggered_by="system:meter"
        )
        with self._open(ctx) as db:
            db.row_factory = sqlite3.Row
            db.execute(
                """INSERT OR IGNORE INTO task(id,started,module,action,shop,source,actor,parent,state)
                VALUES(?,?,?,?,?,?,?,?,'未完成')""",
                (
                    task.id,
                    task.started,
                    task.module,
                    task.action,
                    task.shop,
                    task.source,
                    task.actor,
                    task.parent,
                ),
            )
            row = db.execute("SELECT * FROM task WHERE id=?", (task.id,)).fetchone()
            if row["ended"] is not None or row["batch"] >= task.batch:
                return
            if missed:
                db.execute("INSERT INTO loss VALUES(?,?)", (now, missed))
            previous = db.execute(
                "SELECT endpoint,code FROM attempt WHERE task_id=? ORDER BY id DESC LIMIT 1",
                (task.id,),
            ).fetchone()
            failed, unknown, retries, limited = (
                row[k] for k in ("failed", "uncertain", "retries", "limited")
            )
            for ts, route, code, ms, reason in events:
                # Only this validator has an explicit in-call retry contract.
                retry = int(
                    previous is not None
                    and route == "POST /items/validate"
                    and previous[0] == route
                    and previous[1] == 429
                )
                limit = int(code == 429)
                error = int(not code or code >= 400)
                failed += error - retry
                retries += retry
                limited += limit
                if not route.startswith(("GET ", "HEAD ", "POST /items/validate")) and (
                    not code or code >= 500 or code == 408
                ):
                    unknown = 1
                db.execute(
                    "INSERT INTO attempt(task_id,started,endpoint,code,ms,reason,retry) VALUES(?,?,?,?,?,?,?)",
                    (task.id, ts, route, code, ms, reason, retry),
                )
                for grain, bucket in buckets(ts):
                    db.execute(
                        _SUM,
                        (
                            grain,
                            bucket,
                            task.shop,
                            task.module,
                            route,
                            1,
                            retry,
                            limit,
                            error,
                            ms,
                            0,
                        ),
                    )
                previous = (route, code)
            if final and task.cached:
                for grain, bucket in buckets(task.started):
                    db.execute(
                        _SUM,
                        (
                            grain,
                            bucket,
                            task.shop,
                            task.module,
                            "local",
                            0,
                            0,
                            0,
                            0,
                            0,
                            task.cached,
                        ),
                    )
            state = "未完成"
            if final:
                state = (
                    "待对账"
                    if unknown
                    else "未完成"
                    if task.incomplete
                    else task.state
                    or ("执行异常" if failed else "重试成功" if retries else "请求成功")
                )
            db.execute(
                """UPDATE task SET ended=?,state=?,cached=?,sent=sent+?,retries=?,limited=?,failed=?,uncertain=?,batch=? WHERE id=?""",
                (
                    now if final else None,
                    state,
                    task.cached,
                    len(events),
                    retries,
                    limited,
                    failed,
                    unknown,
                    task.batch,
                    task.id,
                ),
            )
            if db.execute("SELECT last FROM housekeeping").fetchone()[0] < now - 3600:
                removed = db.execute(
                    "DELETE FROM task WHERE id IN (SELECT id FROM task WHERE started<? LIMIT 1000)",
                    (now - 14 * 86400,),
                )
                db.execute("DELETE FROM loss WHERE at<?", (now - 14 * 86400,))
                day = local(now).date()
                index = day.year * 12 + day.month - 1 - 13
                cutoff = datetime(index // 12, index % 12 + 1, 1, tzinfo=_TZ)
                db.execute(
                    "DELETE FROM rollup WHERE grain='hour' AND bucket<?",
                    (now - 90 * 86400,),
                )
                db.execute(
                    "DELETE FROM rollup WHERE grain='day' AND bucket<?",
                    (cutoff.timestamp(),),
                )
                db.execute(
                    "UPDATE housekeeping SET last=?",
                    (now if removed.rowcount < 1000 else now - 3595,),
                )

    def analysis(self, span, shop, source):
        from .usage_analysis import analyze

        return analyze(self, span, shop, source)

    def report(
        self,
        *,
        span="今天",
        shop="",
        source="",
        by="module",
        status="全部任务",
        period="",
        group="",
        q="",
        page=1,
    ):
        now = datetime.now(_TZ)
        today = now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
        daily = span == "近 7 天"
        start = today - timedelta(days=6 if daily else int(span == "昨天"))
        end = today if span == "昨天" else now
        fmt = "%m/%d" if daily else "%H:00"
        labels = (
            [(start + timedelta(days=i)).strftime(fmt) for i in range(7)]
            if daily
            else [f"{i:02}:00" for i in range(24 if span == "昨天" else now.hour + 1)]
        )
        periods = {s: {"label": s, "n": 0, "hits": 0} for s in labels}
        result = {
            "shops": [],
            "sources": [],
            "periods": list(periods.values()),
            "ranked": [],
            "sent": 0,
            "count": 0,
            "cached": 0,
            "retries": 0,
            "limited": 0,
            "issueCount": 0,
            "matched": 0,
            "rows": [],
            "lost": 0,
            "rangeLabel": start.strftime("%m/%d %H:%M")
            + " – "
            + (end - timedelta(seconds=1) if span == "昨天" else end).strftime(
                "%m/%d %H:%M"
            ),
        }
        with self._open() as db:
            if db is None:
                return result
            db.row_factory = sqlite3.Row
            args = [start.timestamp(), end.timestamp()]
            where = "started>=? AND started<?"
            for dim in ("shop", "source"):
                result[dim + "s"] = [
                    r[0]
                    for r in db.execute(
                        f"SELECT DISTINCT {dim} FROM task WHERE {where} ORDER BY 1",
                        args,
                    )
                ]
            result["lost"] = db.execute(
                "SELECT COALESCE(sum(missed),0) FROM loss WHERE at>=? AND at<?", args
            ).fetchone()[0]
            for field, value in (("shop", shop), ("source", source)):
                if value:
                    where += " AND " + field + "=?"
                    args.append(value)
            totals = db.execute(
                f"""SELECT count(*) AS count,sum(sent) sent,sum(cached) cached,
                  sum(retries) retries,sum(limited) limited,sum({_ISSUE}) issueCount FROM task WHERE {where}""",
                args,
            ).fetchone()
            result.update({k: v or 0 for k, v in dict(totals).items()})
            hours = list(
                db.execute(
                    f"""SELECT CAST(started/3600 AS INTEGER)*3600 ts,sum(sent) n,sum(limited) hits
                            FROM task WHERE {where} GROUP BY 1""",
                    args,
                )
            )
            selected = []
            for row in hours:
                label = local(row["ts"]).strftime(fmt)
                if label in periods:
                    periods[label]["n"] += row["n"]
                    periods[label]["hits"] += row["hits"]
                if period == label:
                    selected.append(row["ts"])
            if by not in _DIMENSIONS:
                raise ValueError("invalid grouping")
            if by == "endpoint":
                sql = f"SELECT endpoint,count(*) n FROM attempt WHERE task_id IN (SELECT id FROM task WHERE {where})"
            else:
                sql = f"SELECT {by},sum(sent) n FROM task WHERE {where}"
            result["ranked"] = [
                list(r)
                for r in db.execute(
                    sql + " GROUP BY 1 HAVING n>0 ORDER BY n DESC,1 LIMIT 5", args
                )
            ]
            if period:
                if not selected:
                    return result
                where += (
                    " AND CAST(started/3600 AS INTEGER)*3600 IN ("
                    + ",".join("?" for _ in selected)
                    + ")"
                )
                args += selected
            if group:
                where += " AND " + (
                    (
                        "EXISTS(SELECT 1 FROM attempt WHERE task_id=task.id AND endpoint=? AND code=429)"
                        if status == "触发 429"
                        else "EXISTS(SELECT 1 FROM attempt WHERE task_id=task.id AND endpoint=?)"
                    )
                    if by == "endpoint"
                    else by + "=?"
                )
                args.append(group)
            if q.strip():
                where += """ AND (instr(lower(id||' '||parent||' '||action||' '||actor),lower(?))>0 OR
                         EXISTS(SELECT 1 FROM attempt WHERE task_id=task.id AND instr(lower(endpoint),lower(?))>0))"""
                args.extend([q.strip(), q.strip()])
            where += " AND " + _STATUS[status]
            result["matched"] = db.execute(
                "SELECT count(*) FROM task WHERE " + where, args
            ).fetchone()[0]
            for task in db.execute(
                "SELECT * FROM task WHERE "
                + where
                + " ORDER BY started DESC,id DESC LIMIT 8 OFFSET ?",
                [*args, (page - 1) * 8],
            ):
                result["rows"].append(self._detail(db, task))
        return result

    @staticmethod
    def _detail(db, task):
        steps = []
        for row in db.execute(
            "SELECT * FROM attempt WHERE task_id=? ORDER BY id", (task["id"],)
        ):
            step = {
                "endpoint": row["endpoint"],
                "code": row["code"],
                "retry": bool(row["retry"]),
                "reason": row["reason"],
                "name": "重试"
                if row["retry"]
                else "读取"
                if row["endpoint"].startswith("GET ")
                else "提交",
            }
            if not steps or any(steps[-1][k] != v for k, v in step.items()):
                steps.append(dict(**step, count=0, ms=0))
            steps[-1]["count"] += 1
            steps[-1]["ms"] += row["ms"]
        if task["cached"]:
            steps.append(
                {
                    "endpoint": "本地快照" if task["sent"] else "本地归档",
                    "code": None,
                    "retry": False,
                    "name": "缓存命中",
                    "reason": "",
                    "count": 0,
                    "ms": 0,
                }
            )
        notes = {
            "待对账": "写请求结果不确定，请先核对渠道状态，避免重复提交。",
            "暂无公开榜单": "该类目本周暂无公开榜单。",
            "未完成": "任务尚未结束或记录不完整。",
        }
        stamp = local(task["started"])
        return {
            "id": task["id"],
            "action": task["action"],
            "module": task["module"],
            "parent": task["parent"],
            "shop": task["shop"],
            "source": task["source"],
            "actor": task["actor"],
            "state": task["state"],
            "steps": steps,
            "date": stamp.strftime("%m/%d"),
            "time": stamp.strftime("%H:%M:%S"),
            "note": notes.get(task["state"], ""),
        }
