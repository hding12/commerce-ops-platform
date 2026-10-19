"""桥接本地活动 Listing 与专用渠道库存 Adapter。"""

from __future__ import annotations

from dataclasses import replace
from typing import Mapping

from commerce_ops.application.channel.inventory_adapter import (
    InventoryChannelAdapter, InventoryChannelRead, InventoryChannelWrite,
)
from commerce_ops.application.channel.listings import ListingLifecycleStatus
from commerce_ops.application.channel.fixed_bundle import PACKAGING_KIND_FIXED_BUNDLE


class ChannelInventorySource:
    __slots__ = ("_store", "_adapters", "_clock")

    def __init__(self, *, store: object, adapters: Mapping[object, object], clock: object) -> None:
        if not callable(getattr(store, "list_accounts", None)) or not callable(getattr(store, "list_listings_for_account", None)):
            raise TypeError("channel inventory source requires a ChannelStore")
        self._store, self._adapters, self._clock = store, dict(adapters), clock

    def list_links(self, product_key: str, internal_sku: str):
        rows = []
        for account in self._store.list_accounts():
            for listing in self._store.list_listings_for_account(account.channel_account_key):
                if listing.lifecycle_status is not ListingLifecycleStatus.ACTIVE:
                    continue
                for member in listing.members:
                    projected_listing, projected_member = self._project_effective_member(account, listing, member)
                    if (projected_listing.product_key == product_key
                            and _member_contains_sku(projected_member, internal_sku)):
                        rows.append((account, projected_listing, projected_member))
        return tuple(sorted(rows, key=lambda row: (row[0].channel_account_key, row[1].listing_key)))

    def list_links_for_product(self, product_key: str, internal_skus):
        """Single pass over the active listings for a product, indexed by SKU."""
        wanted = set(internal_skus)
        result = {sku: [] for sku in wanted}
        if not wanted:
            return result
        for account in self._store.list_accounts():
            for listing in self._store.list_listings_for_account(account.channel_account_key):
                if listing.lifecycle_status is not ListingLifecycleStatus.ACTIVE:
                    continue
                for member in listing.members:
                    projected_listing, projected_member = self._project_effective_member(account, listing, member)
                    if projected_listing.product_key != product_key:
                        continue
                    member_skus = _member_skus(projected_member).intersection(wanted)
                    for internal_sku in member_skus:
                        result[internal_sku].append((account, projected_listing, projected_member))
        return {sku: tuple(sorted(rows, key=lambda row: (row[0].channel_account_key, row[1].listing_key)))
                for sku, rows in result.items()}

    def list_accounts(self):
        return tuple(sorted(self._store.list_accounts(), key=lambda account: account.channel_account_key))

    def has_pending_job_for_sku(self, internal_sku: str) -> bool:
        method = getattr(self._store, "has_pending_job_for_sku", None)
        return bool(method(internal_sku)) if callable(method) else False

    def get_confirmed_member_packaging(self, account_key: str, listing_key: str,
                                       member_key: str):
        method = getattr(self._store, "get_confirmed_member_packaging", None)
        return method(account_key, listing_key, member_key) if callable(method) else None

    def get_link_occupancy(self, account_key: str, listing_key: str, member_key: str):
        method = getattr(self._store, "get_link_occupancy", None)
        return method(account_key, listing_key, member_key) if callable(method) else None

    def _project_effective_member(self, account: object, listing: object, member: object):
        """Return a one-member inventory projection while preserving remote identity.

        ChannelListing and ListingMember remain immutable historical records in
        storage. A binding-aware packaging read supplies the effective product,
        variant, and SKU only for this inventory operation.
        """
        if member.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE:
            return listing, member
        packaging = self.get_confirmed_member_packaging(
            account.channel_account_key, listing.listing_key, member.member_key,
        )
        if not isinstance(packaging, Mapping):
            return listing, member
        sku = packaging.get("internal_sku")
        product = packaging.get("product_key", packaging.get("target_product_key", listing.product_key))
        variant = packaging.get("variant_key", packaging.get("target_variant_key", member.variant_key))
        if not isinstance(sku, str) or not sku.strip() or not isinstance(product, str) or not product.strip():
            return listing, member
        if sku == member.internal_sku and product == listing.product_key and variant == member.variant_key:
            return listing, member
        projected_member = replace(member, internal_sku=sku, product_key=product, variant_key=variant)
        projected_listing = replace(listing, product_key=product, members=(projected_member,))
        return projected_listing, projected_member

    def get_confirmed_bundle_mapping(self, account_key: str, listing: object, member: object):
        method = getattr(self._store, "get_confirmed_bundle_mapping", None)
        if not callable(method):
            return None
        return method(account_key, listing.external_listing_id, member.external_variant_id)

    def get_fixed_bundle_link_occupancy(self, account_key: str, listing_key: str,
                                        member_key: str, internal_sku: str):
        method = getattr(self._store, "get_fixed_bundle_link_occupancy", None)
        if not callable(method):
            return None
        return method(account_key, listing_key, member_key, internal_sku)

    def read(self, account: object, listing: object, internal_sku: str) -> InventoryChannelRead:
        now = self._clock.now()
        adapter = self._adapters.get(account.channel)
        method = getattr(adapter, "read_inventory_quantity", None)
        if not callable(method):
            return InventoryChannelRead("unsupported", None, listing.external_listing_id, None, now, "inventory_sync_unsupported")
        try:
            result = method(account, listing, internal_sku)
        except Exception:  # noqa: BLE001 - keep public status safe and fail closed
            return InventoryChannelRead("error", None, listing.external_listing_id, None, now, "channel_read_failed")
        if not isinstance(result, InventoryChannelRead):
            return InventoryChannelRead("error", None, listing.external_listing_id, None, now, "channel_read_invalid")
        members = [item for item in listing.members if _member_contains_sku(item, internal_sku)]
        if len(members) != 1:
            return InventoryChannelRead("blocked", result.quantity, listing.external_listing_id,
                                        result.external_member_id, result.observed_at,
                                        "inventory_mapping_unavailable")
        member = members[0]
        bundle_member = member.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE
        if ((result.status == "ok" or bundle_member and result.status == "unsupported")
                and (result.external_listing_id != listing.external_listing_id
                     or result.external_member_id != member.external_variant_id)):
            return InventoryChannelRead("blocked", result.quantity, listing.external_listing_id,
                                        result.external_member_id, result.observed_at, "listing_link_changed")
        return result

    def read_bundle(self, account: object, listing: object, member: object, mapping: Mapping[str, object]) -> InventoryChannelRead:
        """Use the explicitly scoped fixed-bundle quantity reader."""
        now = self._clock.now()
        if (getattr(member, "packaging_kind", None) != PACKAGING_KIND_FIXED_BUNDLE
                or len(getattr(listing, "members", ())) != 1
                or mapping.get("channel_account_key") != account.channel_account_key
                or mapping.get("listing_key") != listing.listing_key
                or mapping.get("member_key") != member.member_key
                or mapping.get("external_listing_id") != listing.external_listing_id
                or mapping.get("sale_identity") != member.sale_identity):
            return InventoryChannelRead("blocked", None, listing.external_listing_id,
                                        member.external_variant_id, now, "fixed_bundle_mapping_unavailable")
        adapter = self._adapters.get(account.channel)
        method = getattr(adapter, "read_fixed_bundle_inventory_quantity", None)
        if not callable(method):
            return InventoryChannelRead("unsupported", None, listing.external_listing_id,
                                        member.external_variant_id, now, "fixed_bundle_inventory_unsupported")
        try:
            result = method(account, listing, member, mapping)
        except Exception:  # noqa: BLE001 - keep public status safe and fail closed
            return InventoryChannelRead("error", None, listing.external_listing_id,
                                        member.external_variant_id, now, "channel_read_failed")
        if not isinstance(result, InventoryChannelRead):
            return InventoryChannelRead("error", None, listing.external_listing_id,
                                        member.external_variant_id, now, "channel_read_invalid")
        if (result.status == "ok" and (result.external_listing_id != listing.external_listing_id
                or result.external_member_id != member.external_variant_id)):
            return InventoryChannelRead("blocked", result.quantity, listing.external_listing_id,
                                        result.external_member_id, result.observed_at, "listing_link_changed")
        return result

    def write_bundle(self, account: object, listing: object, member: object,
                     mapping: Mapping[str, object], quantity: int, *, expected_quantity: int) -> InventoryChannelWrite:
        if (getattr(member, "packaging_kind", None) != PACKAGING_KIND_FIXED_BUNDLE
                or len(getattr(listing, "members", ())) != 1
                or mapping.get("channel_account_key") != account.channel_account_key
                or mapping.get("listing_key") != listing.listing_key
                or mapping.get("member_key") != member.member_key
                or mapping.get("external_listing_id") != listing.external_listing_id
                or mapping.get("sale_identity") != member.sale_identity):
            return InventoryChannelWrite("unsupported", listing.external_listing_id,
                                         member.external_variant_id, "fixed_bundle_mapping_unavailable")
        adapter = self._adapters.get(account.channel)
        method = getattr(adapter, "write_fixed_bundle_inventory_quantity", None)
        if not callable(method):
            return InventoryChannelWrite("unsupported", listing.external_listing_id,
                                         member.external_variant_id, "fixed_bundle_inventory_unsupported")
        return method(account, listing, member, mapping, quantity, expected_quantity=expected_quantity)

    def write(self, account: object, listing: object, internal_sku: str, quantity: int, *, expected_quantity: int) -> InventoryChannelWrite:
        if any(member.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE
               and _member_contains_sku(member, internal_sku) for member in listing.members):
            return InventoryChannelWrite("unsupported", listing.external_listing_id, None,
                                         "fixed_bundle_inventory_read_only")
        adapter = self._adapters.get(account.channel)
        method = getattr(adapter, "write_inventory_quantity", None)
        if not callable(method):
            return InventoryChannelWrite("unsupported", listing.external_listing_id, None, "inventory_sync_unsupported")
        return method(account, listing, internal_sku, quantity, expected_quantity=expected_quantity)


def _member_skus(member: object) -> set[str]:
    if getattr(member, "packaging_kind", None) != PACKAGING_KIND_FIXED_BUNDLE:
        sku = getattr(member, "internal_sku", None)
        return {sku} if isinstance(sku, str) else set()
    return {
        component.internal_sku for component in getattr(member, "components", ())
        if isinstance(getattr(component, "internal_sku", None), str)
    }


def _member_contains_sku(member: object, internal_sku: str) -> bool:
    return internal_sku in _member_skus(member)


__all__ = ["ChannelInventorySource"]
