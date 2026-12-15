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
        total = page["total"]
        incomplete |= page["incomplete"]
        for row in page["reviews"]:
            if row["id"] in rows:
                raise ValueError("review page overlap")
            rows[row["id"]] = dict(row, catalog=page["catalog"])
        if page["next_offset"] is None:
            return dict(reviews=list(rows.values()), incomplete=incomplete or len(rows)!=total)
        offset = page["next_offset"]
    raise ValueError("review page limit")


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
            resources = store.due(key,(now-timedelta(hours=12)).isoformat(),12)
        for item in resources:
            if monotonic()>=deadline:
                return report
            started = datetime.now(timezone.utc).isoformat()
            try:
                data = (workbench._paris_label_reader.fetch_returns(account,deadline)
                        if paris else collect_reviews(sales._gateway,account,item,deadline))
            except Exception:
                store.save(ctx,gate,key,item,started,None)
                report["failed"]+=1
                break
            store.save(ctx,gate,key,item,started,data)
            report["saved"]+=1
    return report
