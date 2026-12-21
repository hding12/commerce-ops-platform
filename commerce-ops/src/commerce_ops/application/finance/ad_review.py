"""Admin review of historic listing spend. Never writes channel or SKU bindings."""

import hashlib
import json
import re
from collections import defaultdict
from decimal import Decimal

from commerce_ops.application.contracts import (
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
    Source,
)
from commerce_ops.application.finance.reporting import money


def review_ads(service, context, account, decisions, *, confirm=None):
    """Preview a month/item/product-or-null matrix. Confirm only an identical projection."""
    service._identity(context, sync=True)
    if context.source != Source.CLI:
        raise PermissionDeniedError("Finance ad reviews require an administrative CLI")
    if not account or service._account_keys(context, account) != [account]:
        raise InvalidArgumentError("Select one finance account")
    if not isinstance(decisions, dict) or not 1 <= len(decisions) <= 12:
        raise InvalidArgumentError("Missing finance months")
    months = sorted(decisions)
    year = months[0][:4]
    for month, items in decisions.items():
        if (
            service._period(month) != [month]
            or month[:4] != year
            or not isinstance(items, dict)
            or not items
        ):
            raise InvalidArgumentError("Invalid finance review period")
        for item, product in items.items():
            if not re.fullmatch(r"MLC[0-9]+", item) or (
                product is not None
                and not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,199}", product)
            ):
                raise InvalidArgumentError("Invalid ad review identity")
    targets = {p for items in decisions.values() for p in items.values() if p}
    port = service._profit_links
    before = port.review_state(account, months, targets)
    if (
        len(before["months"]) != len(months)
        or len(before["targets"]) != len(targets)
        or before["version"] is None
    ):
        raise InvalidStateError("Missing finance snapshot, ad dataset or product")
    report = service.product_profit(context, period=year, account_key=account)
    if not report["ads_allowed"]:
        raise PermissionDeniedError("Ads permission required")
    seen = defaultdict(Decimal)
    for row in report["products"]:
        for ad in row["spend"]:
            m, item = ad["day"][:7], ad["item"]
            if item not in decisions.get(m, {}):
                continue
            if row["product"] is not None and (
                row["product"] != decisions[m][item] or not ad.get("reviewed")
            ):
                raise ConflictError("Listing already attributed")
            seen[m, item] += money(ad["amount"])
    for month in report["months"]:
        for entry in month.get("uncarded", []):
            seen[month["month"], entry["item"]] += money(entry["amount"])
    evidence = {}
    for m, items in decisions.items():
        evidence[m] = {}
        for item, product in items.items():
            if seen[m, item] <= 0:
                raise InvalidStateError("No positive spend for reviewed listing")
            evidence[m][item] = {
                "product": product,
                "spend": format(seen[m, item], "f"),
            }
    payload = [account, before, evidence]
    fingerprint = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    if confirm is None:
        return {"fingerprint": fingerprint, "evidence": evidence}
    if not isinstance(confirm, str) or not re.fullmatch("[a-f0-9]{64}", confirm):
        raise InvalidArgumentError("Invalid review fingerprint")
    if context.idempotency_key not in (None, "ad-review:" + confirm):
        raise InvalidArgumentError("Finance review request identities differ")
    service._gate.require_write_allowed(context, "finance.sync")
    # The port accepts a stale fingerprint only as an exact, previously recorded replay.
    return port.record_review(
        context,
        account,
        before,
        evidence,
        confirm,
        fingerprint,
        service._clock(),
        service._gate,
    )
