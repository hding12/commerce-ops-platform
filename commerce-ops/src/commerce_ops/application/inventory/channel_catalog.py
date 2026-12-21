"""Read-only account inventory catalog assembled from confirmed listings and snapshots."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from commerce_ops.application.contracts import ExecutionContext, utc_now
from commerce_ops.application.contracts.errors import CommerceOpsError, InvalidArgumentError, PermissionDeniedError
from commerce_ops.application.channel._common import clean_identity_token


class ChannelInventoryCatalogService:
    """Project local confirmed listings, latest observations and safe sales totals."""

    def __init__(self, *, query: object, snapshots: object, sales: object | None,
                 sales_repository: object, clock: Callable[[], datetime] = utc_now,
                 packaging: object | None = None, associations: object | None = None) -> None:
        for dependency, names in ((query, ("list_accounts", "get_account", "list_listings_for_account")),
                                  (snapshots, ("get",)),
                                  (sales_repository, ("sales_by_item_variation",))):
            if any(not callable(getattr(dependency, name, None)) for name in names):
                raise InvalidArgumentError("Channel inventory catalog dependency is invalid",
                                           details={"reason": "dependency_invalid"})
        if sales is not None and not callable(getattr(sales, "accounts", None)):
            raise InvalidArgumentError("Channel inventory sales dependency is invalid",
                                       details={"reason": "dependency_invalid"})
        if not callable(clock):
            raise InvalidArgumentError("Channel inventory clock is invalid", details={"reason": "dependency_invalid"})
        self._query, self._snapshots, self._sales = query, snapshots, sales
        self._sales_repository, self._clock = sales_repository, clock
        self._packaging = packaging
        self._associations = associations

    def accounts(self, context: ExecutionContext) -> dict[str, Any]:
        rows = self._query.list_accounts(context)
        return {"accounts": [{"channel_account_key": account.channel_account_key,
                               "display_name": account.display_name,
                               "channel": account.channel.value,
                               "status": account.status.value} for account in rows]}

    def catalog(self, context: ExecutionContext, account_key: str, *, product_key: str | None = None) -> dict[str, Any]:
        if product_key is not None:
            product_key = clean_identity_token(product_key, field="product_key")
        account = self._query.get_account(context, account_key)
        bindings = {}
        scoped_reader = getattr(self._query, "list_listings_for_account_product", None)
        if product_key is not None:
            resolve = getattr(self._query, "effective_listing_bindings", None)
            bindings = {
                (b["origin_product_key"], b["listing_key"], b["member_key"]): b
                for b in (resolve(context, product_key) if callable(resolve) else ())
                if b["channel_account_key"] == account_key and b["target_product_key"] == product_key
            }
        if product_key is not None and callable(scoped_reader):
            sources = {product_key, *(origin for origin, _, _ in bindings)}
            listings = tuple(row for source in sorted(sources)
                             for row in scoped_reader(context, account_key, source))
        else:
            listings = self._query.list_listings_for_account(context, account_key)
        if product_key is not None:
            # Keep source identities intact for snapshots and confirmed packaging.
            listings = tuple(row for row in listings if row.channel_account_key == account_key and (
                row.product_key == product_key or any(
                    (row.product_key, row.listing_key, m.member_key) in bindings for m in row.members)))
        # Canceled plans can leave active local rows without a channel target.
        listings = tuple(row for row in listings
                         if isinstance(row.external_listing_id, str) and row.external_listing_id.strip())
        sales_allowed, coverage = self._sales_access(context, account_key) if product_key is None else (False, None)
        now = self._clock()
        if not isinstance(now, datetime) or now.tzinfo is None:
            raise InvalidArgumentError("Channel inventory clock must return an aware datetime",
                                       details={"reason": "invalid_clock"})
        today = now.astimezone(ZoneInfo("America/Santiago")).date()
        until = today.isoformat()
        since = (today - timedelta(days=29)).isoformat()
        aggregate = (self._sales_repository.sales_by_item_variation(account_key, since=since, until=until)
                    if sales_allowed and product_key is None else None)
        complete = bool(aggregate and aggregate.get("sales_complete"))
        sold = {(row["item_id"], row.get("variation_id")): row["sold_quantity"]
                for row in (aggregate or {}).get("rows", ())}
        rows: list[dict[str, Any]] = []
        snapshot_reader = getattr(self._snapshots, "get_many", None)
        snapshots = snapshot_reader(account_key, [row.listing_key for row in listings]) if callable(snapshot_reader) else None
        packaging_reader = getattr(self._packaging, "get_confirmed_member_packaging_many", None)
        packaging = packaging_reader(account_key, [(row.listing_key, m.member_key) for row in listings
                                     for m in row.members if m.packaging_kind != "fixed_bundle"]) if callable(packaging_reader) else None
        for listing in listings:
            snapshot = snapshots.get(listing.listing_key) if snapshots is not None else self._snapshots.get(account_key, listing.listing_key)
            values = snapshot.values if snapshot is not None else {}
            if not isinstance(values, Mapping):
                values = {}
            for member in listing.members:
                variant = member.external_variant_id
                variation_key = str(variant) if variant is not None else ""
                thumb = _snapshot_thumbnail(values, variation_key)
                total_units = sum(component.quantity for component in member.components)
                units = total_units if member.packaging_kind == "fixed_bundle" else None
                facts = None
                if member.packaging_kind != "fixed_bundle" and self._packaging is not None:
                    try:
                        facts = (packaging.get((listing.listing_key, member.member_key)) if packaging is not None else
                                 self._packaging.get_confirmed_member_packaging(account_key, listing.listing_key, member.member_key))
                    except CommerceOpsError:
                        facts = None
                    candidate = facts.get("units_per_sale") if isinstance(facts, Mapping) else None
                    if type(candidate) is int and candidate > 0:
                        units = candidate
                effective_sku = (facts.get("internal_sku") if isinstance(facts, Mapping) else None)
                if not isinstance(effective_sku, str) or not effective_sku.strip():
                    effective_sku = member.internal_sku
                effective_product = (facts.get("product_key", facts.get("target_product_key"))
                                     if isinstance(facts, Mapping) else None)
                if not isinstance(effective_product, str) or not effective_product.strip():
                    effective_product = listing.product_key
                if product_key is not None:
                    if effective_product != product_key:
                        continue
                    if listing.product_key != product_key:
                        binding = bindings.get((listing.product_key, listing.listing_key, member.member_key))
                        version = facts.get("batch_binding_version_id") or facts.get("binding_version_id")
                        if (not binding or binding["binding_version_id"] != version
                                or binding["target_internal_sku"] != effective_sku):
                            continue
                effective_name = facts.get("packaging_name") if isinstance(facts, Mapping) else None
                if not isinstance(effective_name, str) or not effective_name.strip():
                    if isinstance(facts, Mapping) and facts.get("binding_version_id") is not None:
                        # The member's label is frozen source evidence. Once bound,
                        # show the effective target pack size instead of that label.
                        effective_name = f"{units} 件套" if units and units > 1 else "单件" if units == 1 else None
                    else:
                        effective_name = member.packaging_name or (
                            f"{units} 件套" if units and units > 1 else "单件" if units == 1 else None
                        )
                rows.append({
                    "row_key": f"{listing.listing_key}:{member.member_key}",
                    "product_key": effective_product,
                    "listing_key": listing.listing_key,
                    "member_key": member.member_key,
                    "external_listing_id": listing.external_listing_id,
                    "external_member_id": variant,
                    "internal_sku": effective_sku,
                    "packaging_kind": (member.packaging_kind
                                       if member.packaging_kind == "fixed_bundle" else
                                       "same_sku" if units is not None else None),
                    "family_id": _snapshot_value(values, "family_id"),
                    "title": _snapshot_value(values, "title"),
                    "label": _snapshot_label(values, variation_key),
                    "thumbnail": thumb,
                    "lifecycle_status": listing.lifecycle_status.value,
                    "listing_status": _snapshot_listing_status(values),
                    "sold_quantity_30d": (sold.get((listing.external_listing_id, variant), 0)
                                           if sales_allowed and complete else None),
                    "sales_as_of": (aggregate or {}).get("sales_as_of") if sales_allowed and product_key is None else None,
                    "sales_complete": complete if sales_allowed and product_key is None else False,
                    "packaging_name": effective_name,
                    "units_per_sale": units,
                    "binding_version_id": facts.get("binding_version_id") if isinstance(facts, Mapping) else None,
                    "target_kind": "fixed_bundle" if member.packaging_kind == "fixed_bundle" else "sku",
                    "bundle_components": ([{"internal_sku": component.internal_sku,
                                             "quantity_per_set": component.quantity}
                                            for component in member.components]
                                           if member.packaging_kind == "fixed_bundle" else None),
                })
        if self._associations is not None:
            # Account authorization above always precedes provenance reads. Never
            # create synthetic publishing records or change inventory allocations.
            known = {(row["external_listing_id"], str(row["external_member_id"] or "")): row for row in rows}
            for association in self._associations.list_for_account(account_key, product_key=product_key):
                if association.get("channel_account_key") != account_key or (product_key is not None and association.get("product_key") != product_key):
                    raise InvalidArgumentError("association scope mismatch", details={"reason": "association_scope_mismatch"})
                values = association.get("evidence", {}).get("observed_values", {})
                for member in association["members"]:
                    variant = member.get("external_variant_id")
                    identity = (association["external_listing_id"], str(variant or ""))
                    existing = known.get(identity)
                    if existing is not None:
                        if existing["internal_sku"] != member["internal_sku"] or existing["product_key"] != association["product_key"]:
                            raise InvalidArgumentError("listing mapping conflicts", details={"reason": "listing_mapping_conflict"})
                        continue
                    row = {
                        "row_key": f"{association['listing_key']}:{member['member_key']}",
                        "listing_key": association["listing_key"], "member_key": member["member_key"],
                        "product_key": association["product_key"], "internal_sku": member["internal_sku"],
                        "external_listing_id": identity[0], "external_member_id": variant,
                        "origin": "external_association", "packaging_kind": None,
                        "packaging_name": None, "units_per_sale": None, "binding_version_id": None,
                        "family_id": _snapshot_value(values, "family_id"),
                        "title": _snapshot_value(values, "title"),
                        "label": _snapshot_label(values, identity[1]),
                        "thumbnail": _snapshot_thumbnail(values, identity[1]),
                        "lifecycle_status": association["lifecycle_status"],
                        "listing_status": _snapshot_listing_status(values),
                        "sold_quantity_30d": sold.get((identity[0], variant), 0) if sales_allowed and complete else None,
                        "sales_as_of": (aggregate or {}).get("sales_as_of") if sales_allowed else None,
                        "sales_complete": complete if sales_allowed else False,
                        "target_kind": "sku", "bundle_components": None,
                    }
                    rows.append(row)
                    known[identity] = row
        rows.sort(key=lambda row: (
            row["sold_quantity_30d"] is None,
            -(row["sold_quantity_30d"] or 0),
            row["product_key"], row["listing_key"], row["member_key"],
        ))
        return {"account": {"channel_account_key": account.channel_account_key,
                            "display_name": account.display_name, "channel": account.channel.value},
                "rows": rows,
                "sales_coverage": coverage if sales_allowed and product_key is None else None,
                "sales_as_of": (aggregate or {}).get("sales_as_of") if sales_allowed and product_key is None else None,
                "sales_complete": complete if sales_allowed and product_key is None else False}

    def _sales_access(self, context: ExecutionContext, account_key: str) -> tuple[bool, Any]:
        if self._sales is None:
            return False, None
        try:
            visible = self._sales.accounts(context)
        except PermissionDeniedError:
            return False, None
        for row in visible:
            if isinstance(row, Mapping) and row.get("channel_account_key") == account_key:
                return True, row.get("coverage")
        return False, None


def _snapshot_value(values: Mapping[str, Any], key: str) -> str | int | None:
    value = values.get(key)
    return value if isinstance(value, (str, int)) and not isinstance(value, bool) else None


def _snapshot_listing_status(values: Mapping[str, Any]) -> str | None:
    value = values.get("channel_status")
    return value if isinstance(value, str) else None


def _snapshot_label(values: Mapping[str, Any], variation_key: str) -> str | None:
    keys = ((f"variation.{variation_key}.label", f"variation.{variation_key}.variation_label")
            if variation_key else ("variation_label", "label"))
    for key in keys:
        value = values.get(key)
        if isinstance(value, str):
            return value
    return None


def _snapshot_thumbnail(values: Mapping[str, Any], variation_key: str) -> str | None:
    keys = ((f"variation.{variation_key}.thumbnail_url", f"variation.{variation_key}.picture_url")
            if variation_key else ("thumbnail_url", "picture_url"))
    for key in keys:
        value = values.get(key)
        if isinstance(value, str) and value.startswith("https://"):
            return value
    return None


__all__ = ["ChannelInventoryCatalogService"]
