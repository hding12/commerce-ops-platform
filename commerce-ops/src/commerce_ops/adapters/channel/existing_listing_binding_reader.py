"""商品卡归并的受控只读渠道证据接线；不写远端商品。"""
from __future__ import annotations

import hashlib
import json

from commerce_ops.application.channel.existing_listing_binding import (
    BatchRemoteLinkFact, BindingRemoteLinkFact,
)
from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.services import ChannelQueryService
from commerce_ops.application.contracts import InvalidStateError


def _invalid(reason: str) -> InvalidStateError:
    return InvalidStateError("渠道链接信息不足，未执行商品合并", details={"reason": reason})


def _units(attributes: object) -> int:
    if not isinstance(attributes, list):
        raise _invalid("remote_packaging_missing")
    values = [row.get("value_name") for row in attributes if isinstance(row, dict) and row.get("id") == "UNITS_PER_PACK"]
    if len(values) != 1 or not isinstance(values[0], (str, int)) or isinstance(values[0], bool):
        raise _invalid("remote_packaging_missing")
    value = str(values[0]).strip()
    if not value.isascii() or not value.isdigit() or int(value) < 2:
        raise _invalid("remote_packaging_invalid")
    return int(value)


class BindingRemoteFactsReader:
    """Called inside the Admin Application flow with an already authorized context."""

    def __init__(self, query: ChannelQueryService, gateway: object, context: object):
        self._query, self._gateway, self._context = query, gateway, context

    def __call__(self, request, members):
        result = []
        for product_key in (request.source_product_key, request.target_product_key):
            for listing in self._query.list_listings_for_product(self._context, product_key):
                if listing.product_key != product_key or listing.channel.value != "mercado_libre":
                    raise _invalid("unsupported_listing_identity")
                account = self._query.get_account(self._context, listing.channel_account_key)
                doc = self._gateway.fetch(account, listing.external_listing_id)
                if not isinstance(doc, dict) or doc.get("id") != listing.external_listing_id:
                    raise _invalid("remote_identity_mismatch")
                if doc.get("status") not in {"active", "paused"}:
                    raise _invalid("remote_listing_not_active_or_paused")
                variations = doc.get("variations", [])
                if not isinstance(variations, list):
                    raise _invalid("remote_variations_invalid")
                by_id = {str(row["id"]): row for row in variations if isinstance(row, dict) and row.get("id") is not None}
                if len(by_id) != len(variations):
                    raise _invalid("remote_variations_invalid")
                expected_ids = {str(member.external_variant_id) for member in listing.members if member.external_variant_id is not None}
                if expected_ids != set(by_id):
                    raise _invalid("remote_variation_coverage_mismatch")
                fingerprint = hashlib.sha256(json.dumps(
                    {key: doc.get(key) for key in ("id", "seller_id", "owner_id", "site_id", "status", "available_quantity", "attributes", "variations")},
                    sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                ).encode()).hexdigest()
                for member in listing.members:
                    row = by_id[str(member.external_variant_id)] if member.external_variant_id is not None else doc
                    if member.external_variant_id is None and len(listing.members) != 1:
                        raise _invalid("remote_member_ambiguous")
                    quantity = row.get("available_quantity")
                    if type(quantity) is not int or quantity < 0:
                        raise _invalid("remote_quantity_missing")
                    attributes = row.get("attributes", [])
                    if not isinstance(attributes, list) or not any(isinstance(attr, dict) and attr.get("id") == "UNITS_PER_PACK" for attr in attributes):
                        attributes = doc.get("attributes")
                    result.append(BindingRemoteLinkFact(listing.channel_account_key, listing.listing_key,
                        member.member_key, fingerprint, quantity, _units(attributes)))
        expected = {(member.channel_account_key, member.listing_key, member.member_key) for member in members}
        actual = {(member.channel_account_key, member.listing_key, member.member_key) for member in result}
        if expected != actual or len(actual) != len(result):
            raise _invalid("listing_coverage_changed")
        return tuple(result)


class BindingBatchRemoteFactsReader:
    """Read and fingerprint every source/target listing for an explicit batch.

    Target packaging is selected by the trusted request. This reader therefore
    validates remote identity and availability without deriving packaging from
    listing attributes or quantity.

    Paris product identity and variant fields follow the official GET
    ``/v2/products/{id}`` OpenAPI documentation (reviewed 2026-10-27,
    https://back-dev-portal.ecomm.cencosud.cl/documentations). Stock quantity
    follows its non-deprecated GET ``/v2/stock`` filter by verified Marketplace
    variant SKU; the separate ``/v2/stock/sku/{skuParent}`` operation is marked
    deprecated. The stock query is read-only and is not treated as an atomic
    snapshot or consistency guarantee.
    """

    def __init__(self, query: ChannelQueryService, gateway: object, context: object,
                 *, paris_gateway: object | None = None):
        self._query, self._gateway, self._context = query, gateway, context
        self._paris_gateway = paris_gateway

    def _paris_listing_facts(self, account, listing):
        gateway = self._paris_gateway
        if (gateway is None
                or not callable(getattr(gateway, "description_update_read", None))
                or not callable(getattr(gateway, "read_inventory_quantity", None))):
            raise _invalid("paris_remote_reader_unavailable")
        members = tuple(listing.members)
        if not members:
            raise _invalid("remote_variation_coverage_mismatch")
        doc = gateway.description_update_read(account, listing)
        if (not isinstance(doc, dict) or doc.get("id") != listing.external_listing_id
                or not isinstance(doc.get("sellerId"), str) or not doc["sellerId"]):
            raise _invalid("remote_identity_mismatch")
        variants = doc.get("variants")
        if not isinstance(variants, list) or len(variants) != len(members):
            raise _invalid("remote_variation_coverage_mismatch")
        by_id: dict[str, dict] = {}
        for row in variants:
            if (not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]
                    or not isinstance(row.get("sku"), str) or not row["sku"]
                    or not isinstance(row.get("skuSeller"), str) or not row["skuSeller"]):
                raise _invalid("remote_variations_invalid")
            if row["id"] in by_id:
                raise _invalid("remote_variations_invalid")
            by_id[row["id"]] = row
        expected_ids = [member.external_variant_id for member in members]
        if (any(not isinstance(value, str) or not value for value in expected_ids)
                or len(set(expected_ids)) != len(expected_ids)
                or set(expected_ids) != set(by_id)):
            raise _invalid("remote_variation_coverage_mismatch")
        quantity_by_id: dict[str, int] = {}
        for member in members:
            external_variant_id = member.external_variant_id
            row = by_id[external_variant_id]
            seller_sku = getattr(member, "seller_sku", None) or member.internal_sku
            if not isinstance(seller_sku, str) or not seller_sku or row["skuSeller"] != seller_sku:
                raise _invalid("remote_variant_identity_mismatch")
            if not isinstance(member.internal_sku, str) or not member.internal_sku:
                raise _invalid("remote_quantity_missing")
            observation = gateway.read_inventory_quantity(account, listing, member.internal_sku)
            quantity = getattr(observation, "quantity", None)
            if (getattr(observation, "status", None) != "unsupported"
                    or getattr(observation, "reason", None) != "inventory_sync_unsupported"
                    or type(quantity) is not int or quantity < 0
                    or getattr(observation, "external_listing_id", None) != listing.external_listing_id
                    or getattr(observation, "external_member_id", None) not in {None, external_variant_id}):
                raise _invalid("remote_quantity_missing")
            quantity_by_id[external_variant_id] = quantity
        fingerprint_payload = {
            "channel": Channel.PARIS.value,
            "product_id": doc["id"],
            "seller_id": doc["sellerId"],
            "variants": [
                {"id": variant_id, "sku": by_id[variant_id]["sku"],
                 "skuSeller": by_id[variant_id]["skuSeller"],
                 "quantity": quantity_by_id[variant_id]}
                for variant_id in sorted(by_id)
            ],
        }
        fingerprint = hashlib.sha256(json.dumps(
            fingerprint_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8")).hexdigest()
        return fingerprint, quantity_by_id

    def __call__(self, request, members):
        result = []
        for product_key in (*[row.product_key for row in request.source_products], request.target_product_key):
            for listing in self._query.list_listings_for_product(self._context, product_key):
                if listing.lifecycle_status.value not in {"active", "stopping"}:
                    continue
                if listing.product_key != product_key or listing.channel not in {Channel.MERCADO_LIBRE, Channel.PARIS}:
                    raise _invalid("unsupported_listing_identity")
                account = self._query.get_account(self._context, listing.channel_account_key)
                if listing.channel is Channel.PARIS:
                    fingerprint, quantity_by_id = self._paris_listing_facts(account, listing)
                    for member in listing.members:
                        result.append(BatchRemoteLinkFact(
                            listing.channel_account_key, listing.listing_key,
                            member.member_key, fingerprint,
                            quantity_by_id[member.external_variant_id],
                        ))
                    continue
                doc = self._gateway.fetch(account, listing.external_listing_id)
                if not isinstance(doc, dict) or doc.get("id") != listing.external_listing_id:
                    raise _invalid("remote_identity_mismatch")
                if doc.get("status") not in {"active", "paused"}:
                    raise _invalid("remote_listing_not_active_or_paused")
                variations = doc.get("variations", [])
                if not isinstance(variations, list):
                    raise _invalid("remote_variations_invalid")
                by_id = {str(row["id"]): row for row in variations
                         if isinstance(row, dict) and row.get("id") is not None}
                if len(by_id) != len(variations):
                    raise _invalid("remote_variations_invalid")
                expected_ids = {str(member.external_variant_id) for member in listing.members
                                if member.external_variant_id is not None}
                if expected_ids != set(by_id):
                    raise _invalid("remote_variation_coverage_mismatch")
                fingerprint = hashlib.sha256(json.dumps(
                    {key: doc.get(key) for key in (
                        "id", "seller_id", "owner_id", "site_id", "status",
                        "available_quantity", "attributes", "variations",
                    )}, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                ).encode()).hexdigest()
                for member in listing.members:
                    row = by_id[str(member.external_variant_id)] if member.external_variant_id is not None else doc
                    if member.external_variant_id is None and len(listing.members) != 1:
                        raise _invalid("remote_member_ambiguous")
                    quantity = row.get("available_quantity")
                    if type(quantity) is not int or quantity < 0:
                        raise _invalid("remote_quantity_missing")
                    result.append(BatchRemoteLinkFact(
                        listing.channel_account_key, listing.listing_key,
                        member.member_key, fingerprint, quantity,
                    ))
        expected = {(member.channel_account_key, member.listing_key, member.member_key)
                    for member in members}
        actual = {(member.channel_account_key, member.listing_key, member.member_key)
                  for member in result}
        if expected != actual or len(actual) != len(result):
            raise _invalid("listing_coverage_changed")
        return tuple(result)
