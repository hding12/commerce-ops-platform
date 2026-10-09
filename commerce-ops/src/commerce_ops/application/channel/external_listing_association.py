"""受控认领外部既有商品 Listing；不创建本地发布或库存事实。"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol

from commerce_ops.application.contracts import Capability, ConflictError, ExecutionContext
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError, PermissionDeniedError
from commerce_ops.application.contracts.errors import CommerceOpsError, NotFoundError


class ExternalListingGateway(Protocol):
    def fetch(self, account: object, external_listing_id: str) -> Mapping[str, Any]: ...


class ExternalListingAssociationStore(Protocol):
    def inspect(self, *, product_key: str, channel_account_key: str,
                external_listing_id: str, mappings: tuple[dict[str, str | None], ...],
                active_variant_keys: frozenset[str]) -> dict[str, Any]: ...
    def confirm(self, *, context: ExecutionContext, product_key: str, channel_account_key: str,
                external_listing_id: str, source_revision_id: str, mappings: tuple[dict[str, str | None], ...],
                active_variant_keys: frozenset[str],
                evidence: dict[str, Any], fingerprint: str, association_id: str,
                idempotency_key: str, request_fingerprint: str, occurred_at: datetime,
                write_gate: object) -> dict[str, Any]: ...
    def get_idempotent_result(self, *, actor: str, idempotency_key: str,
                              request_fingerprint: str) -> dict[str, Any] | None: ...
    def list_for_product(self, product_key: str) -> tuple[dict[str, Any], ...]: ...
    def get(self, *, channel_account_key: str, association_id: str) -> dict[str, Any] | None: ...


_ITEM_ID = re.compile(r"MLC[0-9]+\Z")


def _token(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or any(ord(c) < 33 or ord(c) == 127 for c in value):
        raise InvalidArgumentError("external listing association input is invalid", details={"field": field, "reason": "invalid_value"})
    return value


def _normalized_mappings(value: object) -> tuple[dict[str, str | None], ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or len(value) > 100:
        raise InvalidArgumentError("external listing mappings are invalid", details={"field": "mappings", "reason": "invalid_value"})
    result: list[dict[str, str | None]] = []
    external_seen: set[str | None] = set()
    sku_seen: set[str] = set()
    for row in value:
        if not isinstance(row, Mapping) or set(row) != {"external_variation_id", "internal_sku"}:
            raise InvalidArgumentError("external listing mappings are invalid", details={"field": "mappings", "reason": "invalid_value"})
        ext = row["external_variation_id"]
        if ext is not None:
            ext = _token(ext, "external_variation_id")
        sku = _token(row["internal_sku"], "internal_sku")
        if ext in external_seen or sku in sku_seen:
            raise InvalidArgumentError("external listing mappings contain duplicates", details={"field": "mappings", "reason": "duplicate_mapping"})
        external_seen.add(ext)
        sku_seen.add(sku)
        result.append({"external_variation_id": ext, "internal_sku": sku})
    return tuple(result)


def _fingerprint(remote: Mapping[str, Any]) -> tuple[str, dict[str, Any], tuple[dict[str, Any], ...]]:
    item_id = remote.get("id")
    seller_id, owner_id = remote.get("seller_id"), remote.get("owner_id")
    if not isinstance(item_id, (str, int)) or str(item_id) == "" or str(seller_id) != str(owner_id) or owner_id in (None, ""):
        raise InvalidStateError("external listing ownership could not be verified", details={"field": "owner", "reason": "owner_unverified"})
    if remote.get("site_id") != "MLC":
        raise InvalidStateError("external listing site could not be verified", details={"field": "site_id", "reason": "site_mismatch"})
    raw_variations = remote.get("variations", [])
    if not isinstance(raw_variations, list):
        raise InvalidStateError("external listing structure is invalid", details={"field": "variations", "reason": "invalid_remote_structure"})
    variations: list[dict[str, Any]] = []
    for row in raw_variations:
        if not isinstance(row, Mapping) or row.get("id") in (None, ""):
            raise InvalidStateError("external listing structure is invalid", details={"field": "variations", "reason": "invalid_remote_structure"})
        attrs = row.get("attribute_combinations", [])
        pictures = row.get("picture_ids", [])
        if not isinstance(attrs, list) or not isinstance(pictures, list):
            raise InvalidStateError("external listing structure is invalid", details={"field": "variations", "reason": "invalid_remote_structure"})
        variations.append({"external_variation_id": str(row["id"]), "seller_sku": _seller_sku(row),
                           "attribute_combinations": attrs, "picture_ids": pictures})
    if len({row["external_variation_id"] for row in variations}) != len(variations):
        raise InvalidStateError("external listing structure is invalid", details={"field": "variations", "reason": "duplicate_remote_variation"})
    if not variations:
        variations.append({"external_variation_id": None, "seller_sku": _seller_sku(remote),
                           "attribute_combinations": [], "picture_ids": remote.get("pictures", []) if isinstance(remote.get("pictures", []), list) else []})
    # Prices and available quantity are intentionally outside the identity fingerprint.
    evidence = {"item_id": str(item_id), "seller_id": str(seller_id), "owner_id": str(owner_id),
                "site_id": remote.get("site_id"), "variations": variations}
    canonical = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return digest, evidence, tuple(variations)


def _seller_sku(item: Mapping[str, Any]) -> object:
    """Read the explicit platform SELLER_SKU attribute without fuzzy matching."""
    direct = item.get("seller_custom_field")
    if direct not in (None, ""):
        return direct
    attributes = item.get("attributes", ())
    if isinstance(attributes, list):
        for attribute in attributes:
            if isinstance(attribute, Mapping) and attribute.get("id") == "SELLER_SKU":
                return attribute.get("value_name", attribute.get("value_id"))
    return None


class ExternalListingAssociationService:
    """Admin-only preview/confirm service. Confirmation re-reads the remote item."""
    __slots__ = ("_query", "_gateway", "_store", "_revision", "_active_variants", "_write_gate", "_now", "_id_factory", "_write_lock")

    def __init__(self, *, query: object, gateway: ExternalListingGateway, store: ExternalListingAssociationStore,
                 current_revision: object, write_gate: object, now: object, id_factory: object,
                 active_variant_keys: object | None = None, write_lock: object | None = None) -> None:
        self._query, self._gateway, self._store = query, gateway, store
        self._revision, self._write_gate, self._now, self._id_factory = current_revision, write_gate, now, id_factory
        self._active_variants = active_variant_keys or (lambda _key: frozenset())
        self._write_lock = write_lock

    @staticmethod
    def _admin(context: ExecutionContext) -> None:
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.ADMIN):
            raise PermissionDeniedError("Admin capability is required for external listing association", details={"reason": "admin_required"})

    def preview(self, context: ExecutionContext, *, product_key: object, channel_account_key: object,
                external_listing_id: object, mappings: object) -> dict[str, Any]:
        self._admin(context)
        product = _token(product_key, "product_key")
        account_key = _token(channel_account_key, "channel_account_key")
        external = _token(external_listing_id, "external_listing_id")
        if not _ITEM_ID.fullmatch(external):
            raise InvalidArgumentError("external listing id is invalid", details={"field": "external_listing_id", "reason": "invalid_value"})
        mapping_rows = _normalized_mappings(mappings)
        account = self._query.get_account(context, account_key)
        remote = self._gateway.fetch(account, external)
        fingerprint, evidence, remote_rows = _fingerprint(remote)
        if evidence["item_id"] != external:
            raise InvalidStateError("external listing identity changed", details={"field": "external_listing_id", "reason": "remote_identity_mismatch"})
        revision = self._revision(product)
        active_variants = frozenset(self._active_variants(product))
        local = self._store.inspect(product_key=product, channel_account_key=account_key,
                                    external_listing_id=external, mappings=mapping_rows,
                                    active_variant_keys=active_variants)
        mapped = {row["external_variation_id"]: row["internal_sku"] for row in mapping_rows}
        valid_skus = set(local.get("valid_mapped_skus", ()))
        projected = tuple({**row, "mapped_internal_sku": mapped.get(row["external_variation_id"]),
                           "mapping_status": ("unmapped" if row["external_variation_id"] not in mapped else
                                              "mapped" if mapped[row["external_variation_id"]] in valid_skus else "sku_or_variant_inactive")}
                          for row in remote_rows)
        remote_ids = {row["external_variation_id"] for row in remote_rows}
        extra = set(mapped) - remote_ids
        return {"product_key": product, "channel_account_key": account_key, "external_listing_id": external,
                "product_revision_id": revision, "remote_fingerprint": fingerprint,
                "owner_verified": True, "variants": projected, "extra_mapping_ids": sorted(x for x in extra if x is not None),
                "mapping_complete": (not extra and len(mapped) == len(remote_rows)
                                     and all(row["external_variation_id"] in mapped and mapped[row["external_variation_id"]] in valid_skus for row in remote_rows)),
                "inventory_management_status": "unreconciled", **local}

    def confirm(self, context: ExecutionContext, *, product_key: object, channel_account_key: object,
                external_listing_id: object, expected_revision_id: object, remote_fingerprint: object,
                mappings: object) -> dict[str, Any]:
        self._admin(context)
        product = _token(product_key, "product_key")
        account_key = _token(channel_account_key, "channel_account_key")
        external = _token(external_listing_id, "external_listing_id")
        expected_revision = _token(expected_revision_id, "expected_revision_id")
        fingerprint_expected = _token(remote_fingerprint, "remote_fingerprint")
        mapping_rows = _normalized_mappings(mappings)
        key = context.idempotency_key
        if not key:
            raise InvalidArgumentError("idempotency key is required", details={"field": "idempotency_key", "reason": "required"})
        canonical_request = json.dumps({"product": product, "account": account_key, "external": external,
                                        "revision": expected_revision, "preview_fingerprint": fingerprint_expected,
                                        "mappings": mapping_rows}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        request_fp = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
        replay = self._store.get_idempotent_result(actor=context.actor, idempotency_key=key,
                                                   request_fingerprint=request_fp)
        if replay is not None:
            return replay
        account = self._query.get_account(context, account_key)
        remote = self._gateway.fetch(account, external)
        fingerprint, evidence, remote_rows = _fingerprint(remote)
        if evidence["item_id"] != external or fingerprint != fingerprint_expected:
            raise ConflictError("external listing changed after preview", details={"field": "remote_fingerprint", "reason": "remote_drift"})
        actual_ids = {row["external_variation_id"] for row in remote_rows}
        if (len(mapping_rows) != len(remote_rows)
                or {row["external_variation_id"] for row in mapping_rows} != actual_ids):
            raise InvalidArgumentError("every external variation must map exactly once", details={"field": "mappings", "reason": "mapping_incomplete"})
        evidence["seller_skus"] = {str(row["external_variation_id"]): row.get("seller_sku") for row in remote_rows}
        evidence["observed_values"] = remote.get("observed_values", {})
        from contextlib import nullcontext
        lock_scope = self._write_lock if self._write_lock is not None else nullcontext()
        with lock_scope:
            if self._revision(product) != expected_revision:
                raise ConflictError("product changed after preview", details={"field": "expected_revision_id", "reason": "revision_conflict"})
            active_variants = frozenset(self._active_variants(product))
            occurred_at = self._now()
            return self._store.confirm(context=context, product_key=product, channel_account_key=account_key,
                                       external_listing_id=external, source_revision_id=expected_revision,
                                       mappings=mapping_rows, active_variant_keys=active_variants,
                                       evidence=evidence, fingerprint=fingerprint,
                                       association_id=self._id_factory(), idempotency_key=key,
                                       request_fingerprint=request_fp, occurred_at=occurred_at,
                                       write_gate=self._write_gate)

    def list_for_product(self, context: ExecutionContext, product_key: object) -> tuple[dict[str, Any], ...]:
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.READ):
            raise PermissionDeniedError("channel read capability is required", details={"reason": "read_required"})
        return self._store.list_for_product(_token(product_key, "product_key"))

    def read_association(self, context: ExecutionContext, *, channel_account_key: object,
                         association_id: object) -> dict[str, Any]:
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.READ):
            raise PermissionDeniedError("channel read capability is required", details={"reason": "read_required"})
        account_key = _token(channel_account_key, "channel_account_key")
        assoc = _token(association_id, "association_id")
        row = self._store.get(channel_account_key=account_key, association_id=assoc)
        if row is None:
            raise NotFoundError("external listing association was not found", details={"reason": "association_not_found"})
        try:
            account = self._query.get_account(context, account_key)
            remote = self._gateway.fetch(account, row["external_listing_id"])
            digest, evidence, _variants = _fingerprint(remote)
            if evidence["item_id"] != row["external_listing_id"]:
                raise InvalidStateError("external listing identity changed", details={"reason": "remote_identity_mismatch"})
            changed = digest != row["remote_fingerprint"]
            return {**row, "live_status": "changed" if changed else "current",
                    "mapping_needs_review": changed,
                    "observed_values": remote.get("observed_values", {}), "current_remote_fingerprint": digest,
                    "queried_at": self._now().isoformat()}
        except CommerceOpsError:
            return {**row, "live_status": "unknown", "observed_values": None,
                    "mapping_needs_review": False, "current_remote_fingerprint": None,
                    "queried_at": self._now().isoformat(),
                    "historical_observed_values": row.get("evidence", {}).get("observed_values", {})}


__all__ = ["ExternalListingAssociationService", "ExternalListingGateway"]
