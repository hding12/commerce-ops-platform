"""Bounded local feedback refresh, called after order collection under the sales lock."""
from datetime import datetime, timedelta, timezone
from time import monotonic

from commerce_ops.application.contracts import Source, Capability
from commerce_ops.application.contracts.errors import PermissionDeniedError


def collect_reviews(reader, account, item, deadline):
    rows = {}
    offset = 0
    total = None
    incomplete = False
    for _ in range(100):
        if monotonic() >= deadline:
            raise TimeoutError()
        page = reader.fetch_reviews(account, item, offset, deadline=deadline)
        if total is not None and total != page["total"]:
            raise ValueError("review count changed")
        if offset == 0:
            rating = page.get("rating")
            pageable = page.get("pageable", page["total"])
        elif rating != page.get("rating") or pageable != page.get("pageable",page["total"]):
            raise ValueError("review summary changed")
        total = page["total"]
        incomplete |= page["incomplete"]
        for row in page["reviews"]:
            if row["id"] in rows:
                raise ValueError("review page overlap")
            rows[row["id"]] = dict(row, catalog=page["catalog"])
        if page["next_offset"] is None:
            return dict(reviews=list(rows.values()), incomplete=incomplete or len(rows)!=total,
                        rating=rating, pageable=pageable, total=total)
        offset = page["next_offset"]
    raise ValueError("review page limit")


def _error_code(exc):
    status = getattr(exc, "http_status", None) or getattr(exc, "status", None)
    if type(status) is int and 400 <= status <= 599:
        return f"http_{status}"
    if isinstance(exc, TimeoutError):
        return "timeout"
    code = getattr(exc, "code", None)
    if code in ("upstream_unavailable", "invalid_reviews", "invalid_returns", "item_not_owned",
                "seller_or_suborder_mismatch", "missing_return_evidence", "incomplete_returns",
                "sync_budget_exhausted", "request_budget_exceeded", "upstream_read_failed"):
        return code
    return "invalid_response" if isinstance(exc, (ValueError, KeyError, TypeError)) else "unexpected"


def _pause_until(now, retry_after, failures):
    from email.utils import parsedate_to_datetime
    delay = now + timedelta(minutes=5 * 2 ** min(failures, 5))
    if retry_after:
        try:
            requested = (now + timedelta(seconds=int(retry_after)) if str(retry_after).isdigit()
                         else parsedate_to_datetime(retry_after).astimezone(timezone.utc))
            delay = max(delay, requested)
        except (OverflowError, TypeError, ValueError):
            pass
    return delay.isoformat()


def sync_feedback(ctx, workbench, keys, paris_keys):
    if ctx.source != Source.CLI or not ctx.has_capability(Capability.ADMIN) or ctx.actor.startswith("machine:"):
        raise PermissionDeniedError("Admin required")
    store = workbench.feedback
    sales = workbench._sales
    gate = sales._write_gate
    gate.require_write_allowed(ctx, "sales.sync")
    deadline = monotonic()+45
    report = {"saved":0,"failed":0}
    for key in [*paris_keys,*keys]:
        paris = key in paris_keys
        sales._require_identity(ctx,"sync",key)
        account = workbench._accounts.get_account(key)
        expected = "paris" if paris else "mercado_libre"
        if not account or account.status.value != "enabled" or account.channel.value != expected:
            continue
        now = datetime.now(timezone.utc)
        if paris:
            last = store.read(key,["returns"]).get("returns")
            if last and last["attempted"] > (now-timedelta(minutes=30)).isoformat():
                continue
            resources = ["returns"]
        else:
            resources, counts = store.queue(key, now.isoformat(), 12)
            report.setdefault("queue_at_start", {})[key] = counts
        for item in resources:
            if monotonic()>=deadline:
                return report
            started = datetime.now(timezone.utc).isoformat()
            try:
                data = (workbench._paris_label_reader.fetch_returns(account,deadline)
                        if paris else collect_reviews(sales._gateway,account,item,deadline))
            except Exception as exc:
                code = _error_code(exc)
                options = {"error_code": code}
                if not paris and code in ("http_401", "http_403", "http_429"):
                    prior = store.read(key, [item]).get(item, {})
                    options["retry_not_before"] = _pause_until(
                        datetime.now(timezone.utc), getattr(exc, "retry_after", None),
                        prior.get("failure_count", 0))
                store.save(ctx,gate,key,item,started,None,**options)
                report["failed"] += 1
                errors = report.setdefault("errors", {}).setdefault(key, {})
                errors[code] = errors.get(code, 0) + 1
                if code in ("http_401", "http_403", "http_429", "request_budget_exceeded", "sync_budget_exhausted"):
                    break
                continue
            store.save(ctx,gate,key,item,started,data)
            report["saved"]+=1
    return report

def rating_summary(snapshots, reviews):
    """Count one consistent distribution per ML catalog/family. Never sum overlapping sets."""
    groups, owners = {}, {}
    shared, legacy = set(), set()
    for snap in snapshots:
        if not snap or not snap.get("observed") or snap.get("failed"):
            return None
        data = snap["data"]
        rating = data.get("rating")
        fingerprint = frozenset((row["id"], row["stars"]) for row in data["reviews"])
        if not rating:
            if fingerprint and "pageable" not in data and data["incomplete"]:
                legacy.add(fingerprint)
                continue
            if data["reviews"] or data["incomplete"]:
                return None
            continue
        scope = rating["scope"]
        if scope.startswith(("family:", "catalog:")) and fingerprint:
            shared.add(fingerprint)
        if groups.setdefault(scope, rating) != rating:
            return None
        for row in data["reviews"]:
            if owners.setdefault(row["id"], scope) != scope:
                return None
    if not groups or not legacy.issubset(shared):
        return None
    levels = [sum(g["levels"][i] for g in groups.values()) for i in range(5)]
    if sum(levels) < len(reviews):
        return None
    for i, n in enumerate(levels, 1):
        if sum(row["stars"] == i for row in reviews) > n:
            return None
    stars = (next(iter(groups.values()))["average"] if len(groups) == 1
             else round(sum(i*n for i,n in enumerate(levels,1))/sum(levels),2))
    return dict(count=sum(levels), stars=stars, levels=levels)
