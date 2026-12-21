"""Read only the authorized daily Product Ads evidence, including ads without orders."""

from datetime import timedelta
from .spend_evidence import orphan_copies
from .permissions import require_ads_access


def daily_spend(service, context, account, start, end):
    require_ads_access(context, account, grants=service._grants, action="read")
    service._active_account(account)
    store = service._store
    version = store.latest_version(account)
    while version is not None and start <= end:
        stop = min(start + timedelta(days=30), end)
        rows = store.records(
            account, version, date_from=start.isoformat(), date_to=stop.isoformat()
        )
        items = {r["entity"]["id"] for r in rows if r["entity"]["level"] == "item"}
        recovered = store.verified_items(account, items, start, stop)
        replaced = {(r["entity"]["id"], r["date"]) for r in recovered}
        skip = orphan_copies(rows)
        for r in rows:
            if (r["date"], r["key"]) in skip:
                continue
            entity = r["entity"]
            if entity["level"] == "campaign":
                yield r["date"], "campaign", entity["id"], r["metrics"].get("spend")
            elif (
                entity["level"] == "item" and (entity["id"], r["date"]) not in replaced
            ):
                kind = (
                    "unassigned"
                    if str(entity.get("parent_key")).startswith("group:unassigned:")
                    else "item"
                )
                yield r["date"], kind, entity["id"], r["metrics"].get("spend")
        for r in recovered:
            yield r["date"], "item", r["entity"]["id"], r["metrics"].get("spend")
        start = stop + timedelta(days=1)
