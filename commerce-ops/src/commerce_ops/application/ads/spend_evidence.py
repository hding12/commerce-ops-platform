"""Deduplicate only orphan item copies that reconcile BOTH levels of Product Ads."""

from collections import defaultdict
from decimal import Decimal, InvalidOperation


def orphan_copies(rows):
    parents = {}
    children = defaultdict(list)
    controls = {}
    for row in rows:
        entity = row["entity"]
        level = entity["level"]
        if level == "campaign":
            controls[row["date"], row["key"]] = row
        elif level == "group":
            parents[row["date"], row["key"]] = row
        elif level == "item":
            group = entity.get("parent_key") or ""
            parts = group.split(":")
            if len(parts) == 3 and parts[0] == "group" and parts[1] != "unassigned":
                children[row["date"], "campaign:" + parts[1]].append(row)
    excluded = set()

    def value(row):
        return Decimal(str(row["metrics"]["spend"]))

    by_campaign = defaultdict(dict)
    for (day, name), group in parents.items():
        by_campaign[day, group["entity"].get("parent_key")][name] = group
    for scope, items in children.items():
        groups = by_campaign[scope]
        if not groups or scope not in controls:
            continue
        orphans = [r for r in items if r["entity"]["parent_key"] not in groups]
        if not orphans:
            continue
        confirmed = defaultdict(list)
        totals = defaultdict(Decimal)
        try:
            for r in items:
                parent = r["entity"]["parent_key"]
                if parent in groups:
                    confirmed[r["entity"]["id"]].append(r)
                    totals[parent] += value(r)
            if any(totals[k] != value(v) for k, v in groups.items()):
                continue
            if sum(totals.values()) != value(controls[scope]):
                continue
            duplicates = set()
            for r in orphans:
                if not value(r):
                    continue
                match = confirmed[r["entity"]["id"]]
                if len(match) != 1 or match[0]["metrics"] != r["metrics"]:
                    break
                duplicates.add((r["date"], r["key"]))
            else:
                excluded.update(duplicates)
        except (InvalidOperation, KeyError, TypeError):
            continue
    return excluded
