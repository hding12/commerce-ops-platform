"""On-demand admin analysis, grouped by actual send time rather than task start."""

from collections import defaultdict, deque
from datetime import datetime, timedelta
from math import ceil

from ...application.request_policy import policy, pool
from .api_dispatch import Dispatch
from .api_usage import _TZ


def _attempts(db, args, extra, high):
    # Bound the read lock while scanning a week. Fix the upper row ID so late
    # writes are visible only on the next refresh. Ties use the row ID.
    last, seq = args[0], 0
    while True:
        batch = db.execute(
            """
            SELECT a.started,endpoint,code,ms,task_id,a.id FROM attempt a
            JOIN task t ON t.id=a.task_id
            WHERE a.started>=? AND a.started<? """
            + extra
            + " AND a.id<=? AND (a.started,a.id)>(?,?) ORDER BY a.started,a.id LIMIT 2048",
            [last, *args[1:], high, last, seq],
        ).fetchall()
        if not batch:
            break
        for last, key, code, ms, task, seq in batch:
            yield last, key, code, ms, task
        if len(batch) < 2048:
            break


def analyze(store, span, shop, source):
    now = datetime.now(_TZ)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    start = today - timedelta(days={"近 7 天": 6, "今天": 0, "昨天": 1}[span])
    stop = today if span == "昨天" else now
    args = [start.timestamp(), stop.timestamp()]
    extra = ""
    for name, value in (("shop", shop), ("source", source)):
        if value:
            extra += f" AND {name}=?"
            args.append(value)

    def row():
        return {
            "sent": 0,
            "limited": 0,
            "errors": 0,
            "peak": 0,
            "blocked": 0,
            "waitMs": 0,
            "retryAfter": 0,
            "affected": 0,
            "lastHit": None,
            "recovered": None,
            "until": None,
        }

    result = defaultdict(row)
    windows = defaultdict(deque)
    affected = defaultdict(set)
    times = defaultdict(list)
    lost = 0
    with store._open() as db:
        if db:
            lost = db.execute(
                "SELECT coalesce(sum(missed),0) FROM loss WHERE at>=? AND at<?",
                args[:2],
            ).fetchone()[0]
            high = db.execute("SELECT coalesce(max(id),0) FROM attempt").fetchone()[0]
            db.commit()
            for ts, key, code, ms, task in _attempts(db, args, extra, high):
                r = result[key]
                r["sent"] += 1
                r["errors"] += int(code is None or code >= 400)
                times[key].append(ms)
                window = windows[key]
                while window and window[0] <= ts - 60:
                    window.popleft()
                window.append(ts)
                r["peak"] = max(r["peak"], len(window))
                if code == 429:
                    r["limited"] += 1
                    affected[key].add(task)
                    r.update(lastHit=ts, recovered=None)
                elif r["lastHit"] and not r["recovered"] and code and 200 <= code < 300:
                    r["recovered"] = ts
    buckets = {}
    faults = []
    pending = 0
    with Dispatch(store)._open() as db:
        if db:
            pending = db.execute("SELECT count(*) FROM backlog").fetchone()[0]
            faults = [
                list(x)
                for x in db.execute(
                    "SELECT kind,sum(n) FROM faults WHERE at>=? AND at<? GROUP BY kind",
                    args[:2],
                )
            ]
            buckets = {
                k: (rpm, until)
                for k, rpm, until in db.execute("SELECT k,rpm,until_at FROM bucket")
            }
            for route, wait, blocked, retry in db.execute(
                """SELECT route,sum(delay),sum(blocked),
                max(CASE WHEN blocked=0 THEN retry ELSE 0 END) FROM decisions WHERE at>=? AND at<? """
                + extra
                + " GROUP BY route",
                args,
            ):
                result[route].update(waitMs=wait, blocked=blocked, retryAfter=retry)
    for key, r in result.items():
        samples = times[key]
        samples.sort()
        cap = policy(key).rpm
        rpm, until = buckets.get(pool(key), (cap, 0))
        r.update(
            endpoint=key,
            affected=len(affected[key]),
            cap=cap,
            rpm=rpm,
            until=until if until > now.timestamp() else None,
            latency=[samples[ceil(len(samples) * p / 100) - 1] for p in (50, 95, 99)]
            if samples
            else [],
        )
    return {
        "routes": sorted(
            result.values(), key=lambda r: (-r["limited"], -r["blocked"], -r["sent"])
        ),
        "pending": pending,
        "faults": faults,
        "lost": lost,
    }
