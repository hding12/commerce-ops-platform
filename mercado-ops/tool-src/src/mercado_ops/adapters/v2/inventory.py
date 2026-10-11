"""Single-stock inventory seam; no generic update payload and no automatic retry."""
from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from .transport import HttpFailure, TransportFailure
from .client import CredentialFailure

_ITEM = re.compile(r"ML[A-Z][0-9]+\Z")
_UP = re.compile(r"ML[A-Z]U[0-9]+\Z")


def _integer(value: object) -> bool:
    return type(value) is int and 0 <= value <= 2147483647


def _read_fixed_bundle_quantity(adapter, account, listing, member, internal_sku: str,
                                result: dict[str, Any], blocked):
    """Read a fixed bundle's platform set count; this path can never enable writes."""
    external = result["external_listing_id"]
    members = tuple(getattr(listing, "members", ()))
    components = tuple(getattr(member, "components", ()))
    matching_components = [component for component in components
                           if getattr(component, "internal_sku", None) == internal_sku]
    if (not isinstance(external, str) or not _ITEM.fullmatch(external) or len(members) != 1
            or getattr(listing, "channel_account_key", None) != getattr(account, "channel_account_key", None)
            or getattr(member, "packaging_kind", None) != "fixed_bundle"
            or len(matching_components) != 1 or getattr(member, "external_variant_id", None) is not None):
        result["reason"] = "inventory_mapping_unavailable"
        return result
    if not adapter._account_enabled(account):
        result["reason"] = "account_disabled"
        return result
    adapter._require_mercado_account(account)
    try:
        doc = adapter._client.get_item(external, credential_ref=account.credential_ref)
        if doc.get("id") != external:
            result.update(status="error", reason="inventory_identity_mismatch")
            return result
        me = adapter._client.get_current_user(credential_ref=account.credential_ref)
        if (type(me.get("id")) is not int or me["id"] <= 0
                or type(doc.get("seller_id")) is not int or me["id"] != doc["seller_id"]):
            result["reason"] = "inventory_seller_mismatch"
            return result
        variations = doc.get("variations", [])
        if not isinstance(variations, list):
            result.update(status="error", reason="inventory_response_invalid")
            return result
        if variations:
            result["reason"] = "inventory_bundle_variations_read_only"
            return result
        quantity = doc.get("available_quantity")
        if not _integer(quantity):
            result.update(status="error", reason="inventory_quantity_unavailable")
            return result
        result["quantity"] = quantity
        if doc.get("status") not in ("active", "paused") or doc.get("sub_status"):
            result["reason"] = "inventory_listing_not_active"
            return result

        expected_seller_sku = getattr(member, "seller_sku", None) or getattr(member, "sale_identity", None)
        actual_seller_skus = set()
        custom_field = doc.get("seller_custom_field")
        if isinstance(custom_field, str) and custom_field:
            actual_seller_skus.add(custom_field)
        attributes = doc.get("attributes", [])
        if not isinstance(attributes, list):
            result.update(status="error", reason="inventory_sku_unavailable")
            return result
        for attribute in attributes:
            if isinstance(attribute, dict) and attribute.get("id") == "SELLER_SKU":
                value = attribute.get("value_name")
                if isinstance(value, str) and value:
                    actual_seller_skus.add(value)
        if not expected_seller_sku or not actual_seller_skus:
            result["reason"] = "inventory_bundle_seller_sku_unavailable"
            return result
        if actual_seller_skus != {expected_seller_sku}:
            result["reason"] = "inventory_sku_mismatch"
            return result
        result.update(status="unsupported", reason="fixed_bundle_inventory_read_only")
        return result
    except (HttpFailure, TransportFailure, CredentialFailure, TimeoutError, ConnectionError):
        result["quantity"] = None
        return blocked("inventory_query_failed", error=True)


def read_quantity(adapter, account, listing, internal_sku: str) -> dict[str, Any]:
    external = getattr(listing, "external_listing_id", None)
    result = {"quantity": None, "observed_at": datetime.now(timezone.utc).isoformat(),
              "external_listing_id": external, "external_member_id": None,
              "status": "unsupported", "reason": "inventory_mapping_unavailable", "can_sync": False}

    def blocked(reason: str, *, error: bool = False):
        result.update(status="error" if error else "unsupported", reason=reason)
        return result

    members = tuple(getattr(listing, "members", ()))
    match = [m for m in members if getattr(m, "internal_sku", None) == internal_sku]
    bundle_matches = [m for m in members
                      if getattr(m, "packaging_kind", None) == "fixed_bundle"
                      and sum(getattr(component, "internal_sku", None) == internal_sku
                              for component in getattr(m, "components", ())) == 1]
    if len(bundle_matches) == 1 and not match:
        return _read_fixed_bundle_quantity(adapter, account, listing, bundle_matches[0],
                                           internal_sku, result, blocked)
    if (not isinstance(external, str) or not _ITEM.fullmatch(external) or len(match) != 1
            or getattr(listing, "channel_account_key", None) != getattr(account, "channel_account_key", None)):
        return blocked("inventory_mapping_unavailable")
    if not adapter._account_enabled(account):
        return blocked("account_disabled")
    adapter._require_mercado_account(account)
    member = match[0]
    try:
        doc = adapter._client.get_item(external, credential_ref=account.credential_ref)
        if doc.get("id") != external:
            return blocked("inventory_identity_mismatch", error=True)
        me = adapter._client.get_current_user(credential_ref=account.credential_ref)
        if type(me.get("id")) is not int or me["id"] <= 0 or type(doc.get("seller_id")) is not int or me["id"] != doc["seller_id"]:
            result["quantity"] = None
            return blocked("inventory_seller_mismatch")
        variations = doc.get("variations", [])
        if not isinstance(variations, list):
            return blocked("inventory_response_invalid", error=True)
        if variations:
            member_id = getattr(member, "external_variant_id", None)
            matches = [v for v in variations if isinstance(v, dict) and str(v.get("id")) == member_id]
            if member_id and len(matches) == 1 and _integer(matches[0].get("available_quantity")):
                result.update(quantity=matches[0]["available_quantity"], external_member_id=member_id)
            return blocked("inventory_variations_read_only")
        if len(members) != 1 or getattr(member, "external_variant_id", None):
            return blocked("inventory_mapping_unavailable")
        quantity = doc.get("available_quantity")
        if not _integer(quantity):
            return blocked("inventory_quantity_unavailable", error=True)
        result["quantity"] = quantity
        tags = me.get("tags")
        item_tags = doc.get("tags")
        shipping = doc.get("shipping")
        if not isinstance(tags, list) or not isinstance(item_tags, list) or not isinstance(shipping, dict):
            return blocked("inventory_model_unavailable")
        if "warehouse_management" in tags or "warehouse_management" in item_tags:
            return blocked("inventory_multiwarehouse_read_only")
        if shipping.get("logistic_type") in ("fulfillment", "self_service_fulfillment"):
            return blocked("inventory_full_read_only")
        if not isinstance(shipping.get("logistic_type"), str) or not shipping["logistic_type"]:
            return blocked("inventory_model_unavailable")
        if "bundle" in item_tags or doc.get("bundle"):
            return blocked("inventory_bundle_read_only")
        if doc.get("status") not in ("active", "paused") or doc.get("sub_status"):
            return blocked("inventory_listing_not_active")
        expected = getattr(member, "seller_sku", None) or internal_sku
        sku_values = {doc["seller_custom_field"]} if isinstance(doc.get("seller_custom_field"), str) and doc["seller_custom_field"] else set()
        attrs = doc.get("attributes", [])
        if not isinstance(attrs, list):
            return blocked("inventory_sku_unavailable")
        for attribute in attrs:
            if isinstance(attribute, dict) and attribute.get("id") == "SELLER_SKU":
                value = attribute.get("value_name")
                if isinstance(value, str) and value:
                    sku_values.add(value)
        if sku_values != {expected}:
            return blocked("inventory_sku_mismatch")
        up = doc.get("user_product_id")
        if up:
            if not isinstance(up, str) or not _UP.fullmatch(up):
                return blocked("inventory_model_unavailable")
            related = adapter._client.get_inventory_user_product_items(me["id"], up, credential_ref=account.credential_ref)
            paging = related.get("paging")
            if (not isinstance(paging, dict) or type(paging.get("total")) is not int or paging["total"] != 1
                    or related.get("results") != [external]):
                return blocked("inventory_shared_user_product_read_only")
            stock = adapter._client.get_inventory_user_product_stock(up, credential_ref=account.credential_ref)
            locations = stock.get("locations")
            if (stock.get("id") != up or stock.get("user_id") != me["id"]
                    or not isinstance(locations, list) or len(locations) != 1
                    or not isinstance(locations[0], dict) or locations[0].get("type") != "selling_address"
                    or not _integer(locations[0].get("quantity"))):
                return blocked("inventory_distributed_stock_read_only")
            if locations[0]["quantity"] != quantity:
                return blocked("inventory_stock_views_differ")
        result.update(status="ok", reason=None, can_sync=True)
        return result
    except (HttpFailure, TransportFailure, CredentialFailure, TimeoutError, ConnectionError):
        result["quantity"] = None
        return blocked("inventory_query_failed", error=True)


def write_quantity(adapter, account, listing, internal_sku: str, quantity: int, *, expected_quantity: int | None = None) -> dict[str, Any]:
    result = {"status": "definitely_rejected", "external_listing_id": getattr(listing, "external_listing_id", None),
              "external_member_id": None, "reason": "inventory_quantity_invalid"}
    if not _integer(quantity) or (expected_quantity is not None and not _integer(expected_quantity)):
        return result
    current = read_quantity(adapter, account, listing, internal_sku)
    if not current["can_sync"]:
        result["reason"] = current["reason"]
        return result
    if expected_quantity is not None and current["quantity"] != expected_quantity:
        result["reason"] = "inventory_remote_changed"
        return result
    try:
        doc = adapter._client.put_item(current["external_listing_id"], {"available_quantity": quantity}, credential_ref=account.credential_ref)
        if doc.get("id") != current["external_listing_id"]:
            result.update(status="unknown", reason="inventory_write_response_invalid")
        else:
            result.update(status="accepted", reason=None)
    except CredentialFailure:
        result["reason"] = "inventory_credentials_unavailable"
    except HttpFailure as exc:
        result.update(status="definitely_rejected" if 400 <= exc.status < 500 and exc.status != 408 else "unknown",
                      reason="inventory_write_rejected" if 400 <= exc.status < 500 and exc.status != 408 else "inventory_write_uncertain")
    except (TransportFailure, TimeoutError, ConnectionError):
        result.update(status="unknown", reason="inventory_write_uncertain")
    return result


def read_fixed_bundle_quantity(adapter, account, listing, member, frozen_mapping) -> dict[str, Any]:
    """Read one explicitly frozen fixed bundle; the generic SKU reader stays read-only."""
    external = getattr(listing, "external_listing_id", None)
    result = {"quantity": None, "observed_at": datetime.now(timezone.utc).isoformat(),
              "external_listing_id": external, "external_member_id": None,
              "status": "unsupported", "reason": "fixed_bundle_mapping_unavailable", "can_sync": False}

    def blocked(reason: str, *, error: bool = False):
        result.update(status="error" if error else "unsupported", reason=reason)
        return result

    members = tuple(getattr(listing, "members", ()))
    components = tuple(getattr(member, "components", ()))
    expected = frozen_mapping.get("components") if isinstance(frozen_mapping, Mapping) else None
    actual_components = sorted((getattr(c, "internal_sku", None), getattr(c, "quantity", None)) for c in components)
    expected_components = sorted((c.get("internal_sku"), c.get("quantity")) for c in expected
                                 if isinstance(c, Mapping)) if isinstance(expected, (list, tuple)) else []
    if (not isinstance(frozen_mapping, Mapping)
            or not isinstance(external, str) or not _ITEM.fullmatch(external) or len(members) != 1
            or getattr(listing, "channel_account_key", None) != getattr(account, "channel_account_key", None)
            or getattr(member, "packaging_kind", None) != "fixed_bundle"
            or members[0] is not member or getattr(member, "external_variant_id", None) is not None
            or frozen_mapping.get("channel_account_key") != getattr(account, "channel_account_key", None)
            or frozen_mapping.get("listing_key") != getattr(listing, "listing_key", None)
            or frozen_mapping.get("member_key") != getattr(member, "member_key", None)
            or frozen_mapping.get("external_listing_id") != external
            or frozen_mapping.get("sale_identity") != getattr(member, "sale_identity", None)
            or not actual_components or len({row[0] for row in actual_components}) != len(actual_components)
            or actual_components != expected_components):
        return result
    if not adapter._account_enabled(account):
        return blocked("account_disabled")
    adapter._require_mercado_account(account)
    try:
        doc = adapter._client.get_item(external, credential_ref=account.credential_ref)
        if doc.get("id") != external:
            return blocked("inventory_identity_mismatch", error=True)
        me = adapter._client.get_current_user(credential_ref=account.credential_ref)
        if (type(me.get("id")) is not int or me["id"] <= 0 or type(doc.get("seller_id")) is not int
                or me["id"] != doc["seller_id"]):
            return blocked("inventory_seller_mismatch")
        if not isinstance(doc.get("variations", []), list) or doc.get("variations", []):
            return blocked("inventory_bundle_variations_read_only")
        quantity = doc.get("available_quantity")
        if not _integer(quantity):
            return blocked("inventory_quantity_unavailable", error=True)
        if doc.get("status") not in ("active", "paused") or doc.get("sub_status"):
            return blocked("inventory_listing_not_active")
        actual_seller_skus = set()
        custom_field = doc.get("seller_custom_field")
        if isinstance(custom_field, str) and custom_field:
            actual_seller_skus.add(custom_field)
        attributes = doc.get("attributes", [])
        if not isinstance(attributes, list):
            return blocked("inventory_sku_unavailable")
        for attribute in attributes:
            if isinstance(attribute, dict) and attribute.get("id") == "SELLER_SKU":
                value = attribute.get("value_name")
                if isinstance(value, str) and value:
                    actual_seller_skus.add(value)
        if actual_seller_skus != {member.sale_identity}:
            return blocked("inventory_sku_mismatch")
        tags, item_tags, shipping = me.get("tags"), doc.get("tags"), doc.get("shipping")
        if not isinstance(tags, list) or not isinstance(item_tags, list) or not isinstance(shipping, dict):
            return blocked("inventory_model_unavailable")
        if "warehouse_management" in tags or "warehouse_management" in item_tags:
            return blocked("inventory_multiwarehouse_read_only")
        if shipping.get("logistic_type") in ("fulfillment", "self_service_fulfillment"):
            return blocked("inventory_full_read_only")
        if not isinstance(shipping.get("logistic_type"), str) or not shipping["logistic_type"]:
            return blocked("inventory_model_unavailable")
        if "bundle" in item_tags or doc.get("bundle"):
            return blocked("inventory_bundle_read_only")
        result.update(quantity=quantity, status="ok", reason=None, can_sync=True)
        return result
    except (HttpFailure, TransportFailure, CredentialFailure, TimeoutError, ConnectionError):
        result["quantity"] = None
        return blocked("inventory_query_failed", error=True)


def write_fixed_bundle_quantity(adapter, account, listing, member, frozen_mapping,
                                quantity: int, *, expected_quantity: int) -> dict[str, Any]:
    """CAS write one whole fixed bundle, reachable only through its dedicated port."""
    result = {"status": "definitely_rejected", "external_listing_id": getattr(listing, "external_listing_id", None),
              "external_member_id": None, "reason": "inventory_quantity_invalid"}
    if not _integer(quantity) or not _integer(expected_quantity):
        return result
    current = read_fixed_bundle_quantity(adapter, account, listing, member, frozen_mapping)
    if not current["can_sync"]:
        result["reason"] = current["reason"]
        return result
    if current["quantity"] != expected_quantity:
        result["reason"] = "inventory_remote_changed"
        return result
    try:
        doc = adapter._client.put_item(current["external_listing_id"], {"available_quantity": quantity},
                                       credential_ref=account.credential_ref)
        if doc.get("id") != current["external_listing_id"]:
            result.update(status="unknown", reason="inventory_write_response_invalid")
        else:
            result.update(status="accepted", reason=None)
    except CredentialFailure:
        result["reason"] = "inventory_credentials_unavailable"
    except HttpFailure as exc:
        result.update(status="definitely_rejected" if 400 <= exc.status < 500 and exc.status != 408 else "unknown",
                      reason="inventory_write_rejected" if 400 <= exc.status < 500 and exc.status != 408 else "inventory_write_uncertain")
    except (TransportFailure, TimeoutError, ConnectionError):
        result.update(status="unknown", reason="inventory_write_uncertain")
    return result
