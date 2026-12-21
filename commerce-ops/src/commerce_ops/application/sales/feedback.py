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
                if paris and code == "http_404" and hasattr(workbench._paris_label_reader, "fetch_return_links"):
                    try:
                        links = workbench._paris_label_reader.fetch_return_links(account, deadline)
                    except Exception as fallback_error:
                        store.save(ctx, gate, key, "return_links", started, None,
                                   error_code=_error_code(fallback_error))
                    else:
                        store.save(ctx, gate, key, "return_links", started, links)
                        report.setdefault("return_links", {})[key] = sum(line["linked"] for line in links)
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
    group_rows = {}
    families = {}
    for snap in snapshots:
        if not snap or not snap.get("observed") or snap.get("failed"):
            return None
        data = snap["data"]
        rating = data.get("rating")
        fingerprint = frozenset((row["id"], row["stars"]) for row in data["reviews"])
        if not rating:
            # Legacy completeness describes the detail list, not the presence
            # of an official distribution. Match the entire set, never a prefix.
            if fingerprint and "pageable" not in data:
                legacy.add(fingerprint)
                continue
            if data["reviews"] or data["incomplete"]:
                return None
            continue
        scope = rating["scope"]
        if scope.startswith(("family:", "catalog:")) and fingerprint:
            shared.add(fingerprint)
        if scope.startswith("family:"):
            families.setdefault(scope, []).append((snap["observed"], rating, fingerprint))
        elif groups.setdefault(scope, rating) != rating:
            return None
        observed = group_rows.setdefault(scope, {})
        for row in data["reviews"]:
            if owners.setdefault(row["id"], scope) != scope:
                return None
            if observed.setdefault(row["id"], row["stars"]) != row["stars"]:
                return None
    for scope, samples in families.items():
        # A newer distribution supersedes older ones only with monotone
        # star counts and complete coverage of their visible review IDs.
        newest, current, _ = max(samples, key=lambda sample: sample[0])
        visible = set().union(*(ids for _, stat, ids in samples if stat == current))
        for when, prior, ids in samples:
            if prior == current:
                continue
            if (when >= newest or prior["total"] >= current["total"]
                    or not ids.issubset(visible)
                    or any(a > b for a, b in zip(prior["levels"], current["levels"]))):
                return None
        groups[scope] = current
    if not groups or not legacy.issubset(shared):
        return None
    # A conflicting distribution on one family must not be masked by
    # extra ratings with the same star value on a different family.
    for scope, rows in group_rows.items():
        counts = [0] * 5
        for star in rows.values():
            counts[star-1] += 1
        if any(n > bound for n, bound in zip(counts, groups[scope]["levels"])):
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


def review_rollup(snapshots):
    """Shared card/detail projection. Only use a detail mean for a fully known set."""
    latest = {}
    missing = partial = 0
    dates = []
    has_distribution = False
    for snap in snapshots:
        if not snap or not snap.get("observed"):
            missing += 1
            continue
        observed = snap["observed"]
        dates.append(observed)
        data = snap["data"]
        partial += int(bool(snap.get("failed") or data["incomplete"]))
        has_distribution |= bool(data.get("rating"))
        for row in data["reviews"]:
            if row["id"] not in latest or latest[row["id"]][0] < observed:
                latest[row["id"]] = (observed, row)
    details = [row for _, row in latest.values()]
    rating = rating_summary(snapshots, details)
    basis = "official" if rating else None
    if details and not (has_distribution or missing or partial):
        levels = [0] * 5
        for row in details:
            levels[row["stars"]-1] += 1
        rating = dict(count=len(details), levels=levels,
                      stars=round(sum(r["stars"] for r in details)/len(details), 2))
        basis = "details"
    pending = rating is None and bool(missing or partial or has_distribution)
    return dict(total=len(snapshots), missing=missing, partial=partial,
                oldest=min(dates, default=None), reviews=details, rating=rating,
                rating_basis=basis, rating_pending=pending)
