"""Application rules for channel-neutral virtual sales packaging."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any, Protocol, Sequence

from core.sales_packaging import (
    FixedBundleComposition,
    SalesPackaging,
    validate_internal_skus,
    validate_units_per_sale,
)
from core.v2 import ItemStatus, ProductStatus

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    RevisionMetadataRepository,
    ensure_aware_datetime,
    utc_now,
)
from commerce_ops.application.system.write_gate import MaintenanceWriteGate

READ_OPERATION = "product.packaging.read"
SAVE_OPERATION = "product.packaging.save"
ACTIVE_OPERATION = "product.packaging.set_active"
_MULTI_UNIT_FORMATS = frozenset({"bundle", "bundled", "pack", "multipack", "multi_unit", "set", "kit"})
_UNSET = object()
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


class SalesPackagingStore(Protocol):
    def list(self, product_key: str) -> Sequence[dict[str, object]]: ...
    def save(self, **kwargs: Any) -> tuple[dict[str, object], bool]: ...
    def save_fixed(self, **kwargs: Any) -> tuple[dict[str, object], bool]: ...


class ProductReader(Protocol):
    def get(self, product_key: str, revision_id: str) -> object | None: ...


class HeroVersionReader(Protocol):
    def list(self, product_key: str) -> Sequence[object]: ...


class ProductGalleryReader(Protocol):
    def get(self, product_key: str, sha256: str) -> object | None: ...


class MediaBlobReader(Protocol):
    def contains(self, sha256: str) -> bool: ...


class SkuAllocationReader(Protocol):
    def get_product_allocation(self, product_key: str) -> object | None: ...


def _token(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip() or any(ord(c) < 0x20 or ord(c) == 0x7f for c in value):
        raise InvalidArgumentError("invalid sales packaging field", details={"field": field, "reason": "invalid"})
    return value


def _version(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InvalidArgumentError("invalid sales packaging version", details={"field": field, "reason": "invalid_version"})
    return value


def _value(raw: object) -> object | None:
    if getattr(raw, "state", None) is None or getattr(getattr(raw, "state", None), "value", None) != "value":
        return None
    value = getattr(raw, "value", None)
    return getattr(value, "code", value)


def _unit_basis(product: object) -> tuple[bool, str | None]:
    """Require explicit structured evidence that the base stock unit is one item."""
    fields = getattr(product, "fields", {})
    if not isinstance(fields, dict) and not hasattr(fields, "get"):
        return False, "unit_basis_unknown"
    units = _value(fields.get("units_per_pack"))
    sale_format = _value(fields.get("sale_format"))
    if isinstance(sale_format, str) and sale_format.casefold() in _MULTI_UNIT_FORMATS:
        return False, "conflicting_unit_basis"
    if type(units) is not int:
        return False, "unit_basis_unknown"
    if units != 1:
        return False, "existing_multi_unit_product"
    # units_per_pack is a formally typed integer field; when present as exactly 1 it
    # is direct evidence. An explicit non-single sale_format is contradictory evidence.
    return True, None


def _active_product_variant_keys(product: object) -> set[str]:
    result: set[str] = set()
    if getattr(product, "status", None) is not ProductStatus.ACTIVE:
        return result
    for style in getattr(product, "styles", ()):
        if getattr(style, "status", None) is not ItemStatus.ACTIVE:
            continue
        for variant in getattr(style, "variants", ()):
            variant_key = getattr(variant, "variant_key", None)
            if getattr(variant, "status", None) is ItemStatus.ACTIVE and isinstance(variant_key, str):
                result.add(variant_key)
    return result


class SalesPackagingService:
    """Shared web/machine Application service for configuration and history."""

    def __init__(
        self,
        *,
        store: SalesPackagingStore,
        metadata: RevisionMetadataRepository,
        products: ProductReader,
        sku_allocations: SkuAllocationReader,
        hero_versions: HeroVersionReader,
        gallery: ProductGalleryReader | None = None,
        media_blobs: MediaBlobReader | None = None,
        write_lock: Any,
        write_gate: MaintenanceWriteGate,
        clock: Any = utc_now,
        id_factory: Any = None,
    ) -> None:
        self._store = store
        self._metadata = metadata
        self._products = products
        self._sku_allocations = sku_allocations
        self._heroes = hero_versions
        self._gallery = gallery
        self._media_blobs = media_blobs
        self._lock = write_lock
        self._gate = write_gate
        self._clock = clock
        self._id_factory = id_factory

    def list(self, product_key: object, context: object) -> dict[str, object]:
        ctx = self._require_context(context, Capability.READ)
        key = _token(product_key, "product_key")
        metadata, product = self._load_product(key)
        can_write = ctx.has_capability(Capability.PRODUCT_WRITE)
        items = [dict(item) for item in self._store.list(key)]
        for item in items:
            if item.get("kind", "uniform") == "fixed_bundle":
                item["publish_readiness"] = self._publish_readiness(
                    key, item, metadata.revision_id, product,
                )
        return {
            "product_key": key,
            "current_product_revision_id": metadata.revision_id,
            "items": items,
            "unit_basis_blocked_reason": _unit_basis(product)[1],
            "unit_basis_confirmation_required": not _unit_basis(product)[0] and _unit_basis(product)[1] == "unit_basis_unknown",
            "base_unit_confirmation_required": not _unit_basis(product)[0] and _unit_basis(product)[1] == "unit_basis_unknown",
            "unit_basis_action": None if _unit_basis(product)[0] else "确认：该商品库存中的1件代表1件单品",
            "can_write": can_write,
        }

    def save(
        self,
        product_key: object,
        *,
        packaging_id: object = None,
        units_per_sale: object = _UNSET,
        internal_skus: object = _UNSET,
        hero_version_id: object = _UNSET,
        kind: object = "uniform",
        name: object = _UNSET,
        components: object = _UNSET,
        hero_sha256: object = _UNSET,
        detail_sha256s: object = _UNSET,
        expected_version: object,
        expected_product_revision_id: object,
        base_unit_confirmed: object = False,
        context: object,
    ) -> dict[str, object]:
        ctx = self._require_context(context, Capability.PRODUCT_WRITE)
        key = _token(product_key, "product_key")
        if not isinstance(kind, str) or kind not in {"uniform", "fixed_bundle"}:
            raise InvalidArgumentError("invalid sales packaging kind", details={"field": "kind", "reason": "invalid_kind"})
        expected_revision = _token(expected_product_revision_id, "expected_product_revision_id")
        version = _version(expected_version, "expected_version")
        fixed: dict[str, object] | None = None
        if kind == "fixed_bundle":
            if any(value is not _UNSET for value in (units_per_sale, internal_skus, hero_version_id)):
                raise InvalidArgumentError("fixed bundle payload cannot mix uniform packaging fields", details={"field": "payload", "reason": "mixed_packaging_kind"})
            fixed = self._fixed_values(name, components, hero_sha256, detail_sha256s)
            units = int(fixed["units_per_sale"])
            members = tuple(fixed["internal_skus"])
        else:
            if any(value is not _UNSET for value in (name, components, hero_sha256, detail_sha256s)):
                raise InvalidArgumentError("uniform packaging payload cannot mix fixed bundle fields", details={"field": "payload", "reason": "mixed_packaging_kind"})
            if packaging_id is None:
                if version != 0:
                    raise InvalidArgumentError("new packaging must use version zero", details={"field": "expected_version", "reason": "invalid_version"})
                units = self._units(units_per_sale)
            else:
                packaging_id = _token(packaging_id, "packaging_id")
                if units_per_sale is not _UNSET and units_per_sale is not None:
                    units = self._units(units_per_sale)
                else:
                    units = None
            try:
                members = validate_internal_skus(internal_skus)
            except ValueError as exc:
                raise InvalidArgumentError("invalid sales packaging members", details={"field": "internal_skus", "reason": "invalid_members"}) from exc
            hero_id = None if hero_version_id is _UNSET or hero_version_id is None else _token(hero_version_id, "hero_version_id")
        if not isinstance(base_unit_confirmed, bool):
            raise InvalidArgumentError("base_unit_confirmed must be a bool", details={"field": "base_unit_confirmed", "reason": "invalid_type"})
        idem = self._require_idempotency(ctx)
        self._gate.require_write_allowed(ctx, SAVE_OPERATION)
        metadata, product = self._load_product(key)
        self._require_revision(metadata.revision_id, expected_revision)
        self._require_members(key, product, members)
        if kind == "uniform":
            self._require_hero(key, hero_id)
        else:
            assert fixed is not None
            self._require_bundle_media(key, fixed)
        existing = next((item for item in self._store.list(key) if item.get("packaging_id") == packaging_id), None) if packaging_id else None
        if packaging_id is not None and existing is None:
            raise NotFoundError("sales packaging was not found", details={"field": "packaging_id", "reason": "packaging_not_found"})
        if existing is not None and existing.get("kind", "uniform") != kind:
            raise ConflictError("sales packaging kind cannot be changed", details={"field": "kind", "reason": "packaging_kind_immutable"})
        if kind == "uniform" and packaging_id is not None and units is not None and units != existing.get("units_per_sale"):
            raise ConflictError("sales packaging unit count is immutable", details={"field": "units_per_sale", "reason": "units_per_sale_immutable"})
        if kind == "uniform" and units is None and existing is not None:
            units = existing.get("units_per_sale")
        now = ensure_aware_datetime(self._clock(), field="occurred_at")
        basis_evidence = self._basis_evidence(product, key, expected_revision, ctx, base_unit_confirmed, existing=existing, confirmed_at=now)
        if fixed is not None:
            fingerprint_payload = {"actor": ctx.actor, "product_key": key, "packaging_id": packaging_id,
                                  "kind": kind, "name": fixed["name"], "components": fixed["components"],
                                  "hero_sha256": fixed["hero_sha256"], "detail_sha256s": fixed["detail_sha256s"],
                                  "expected_version": version, "expected_product_revision_id": expected_revision,
                                  "base_unit_confirmed": base_unit_confirmed}
        else:
            # Keep the original uniform fingerprint byte-for-byte stable so stored v36
            # idempotency records continue to replay after the schema upgrade.
            fingerprint_payload = {"actor": ctx.actor, "product_key": key, "packaging_id": packaging_id,
                                   "units_per_sale": units, "internal_skus": members, "hero_version_id": hero_id,
                                   "expected_version": version, "expected_product_revision_id": expected_revision,
                                   "base_unit_confirmed": base_unit_confirmed}
        fingerprint = _fingerprint(fingerprint_payload)
        packaging_id = packaging_id or self._new_id(key, idem)
        with self._lock:
            self._gate.require_write_allowed(ctx, SAVE_OPERATION)
            latest, current_product = self._load_product(key)
            self._require_revision(latest.revision_id, expected_revision)
            basis_evidence = self._basis_evidence(current_product, key, expected_revision, ctx, base_unit_confirmed, existing=existing, confirmed_at=now)
            self._require_members(key, current_product, members)
            if kind == "uniform":
                self._require_hero(key, hero_id)
            else:
                assert fixed is not None
                self._require_bundle_media(key, fixed)
            summary = {"product_key": key, "packaging_id": packaging_id, "kind": kind,
                       "units_per_sale": units, "expected_version": version,
                       "expected_product_revision_id": expected_revision,
                       "unit_basis_evidence": basis_evidence}
            if fixed is not None:
                summary.update({"name": fixed["name"], "components": fixed["components"],
                                "hero_sha256": fixed["hero_sha256"], "detail_sha256s": list(fixed["detail_sha256s"])})
            event = self._event(ctx, idem, SAVE_OPERATION, key, summary, now)
            if fixed is not None:
                result, replayed = self._store.save_fixed(
                    action="save", packaging_id=packaging_id, product_key=key, name=fixed["name"],
                    components=fixed["components"], units_per_sale=units, internal_skus=members,
                    hero_sha256=fixed["hero_sha256"], detail_sha256s=fixed["detail_sha256s"],
                    active=True if existing is None else bool(existing.get("active")), expected_version=version,
                    actor=ctx.actor, source_revision_id=expected_revision, unit_basis_revision_id=expected_revision,
                    basis_evidence=basis_evidence, operation=SAVE_OPERATION, idempotency_key=idem,
                    fingerprint=fingerprint, event=event, occurred_at=now,
                )
            else:
                result, replayed = self._store.save(
                    action="save", packaging_id=packaging_id, product_key=key, units_per_sale=units,
                    internal_skus=members, hero_version_id=hero_id, active=True if existing is None else bool(existing.get("active")),
                    expected_version=version, actor=ctx.actor, source_revision_id=expected_revision,
                    unit_basis_revision_id=expected_revision, basis_evidence=basis_evidence, operation=SAVE_OPERATION,
                    idempotency_key=idem, fingerprint=fingerprint, event=event, occurred_at=now,
                )
            if kind == "fixed_bundle":
                result["publish_readiness"] = self._publish_readiness(
                    key, result, latest.revision_id, current_product,
                )
        return {"packaging": result, "replayed": replayed}

    def set_active(
        self,
        product_key: object,
        packaging_id: object,
        *,
        active: object,
        expected_version: object,
        expected_product_revision_id: object,
        base_unit_confirmed: object = False,
        context: object,
    ) -> dict[str, object]:
        ctx = self._require_context(context, Capability.PRODUCT_WRITE)
        key = _token(product_key, "product_key")
        packaging = _token(packaging_id, "packaging_id")
        if not isinstance(active, bool):
            raise InvalidArgumentError("active must be a bool", details={"field": "active", "reason": "invalid_type"})
        if not isinstance(base_unit_confirmed, bool):
            raise InvalidArgumentError("base_unit_confirmed must be a bool", details={"field": "base_unit_confirmed", "reason": "invalid_type"})
        version = _version(expected_version, "expected_version")
        expected_revision = _token(expected_product_revision_id, "expected_product_revision_id")
        idem = self._require_idempotency(ctx)
        self._gate.require_write_allowed(ctx, ACTIVE_OPERATION)
        metadata, product = self._load_product(key)
        self._require_revision(metadata.revision_id, expected_revision)
        existing = next((item for item in self._store.list(key) if item.get("packaging_id") == packaging), None)
        if existing is None:
            raise NotFoundError("sales packaging was not found", details={"field": "packaging_id", "reason": "packaging_not_found"})
        members = tuple(existing.get("internal_skus", ()))
        now = ensure_aware_datetime(self._clock(), field="occurred_at")
        if active:
            basis_evidence = self._basis_evidence(product, key, expected_revision, ctx, base_unit_confirmed, existing=existing, confirmed_at=now)
            self._require_members(key, product, members)
            if existing.get("kind", "uniform") == "fixed_bundle":
                self._require_bundle_media(key, existing)
        else:
            basis_evidence = existing.get("basis_evidence")
        if existing.get("kind", "uniform") == "fixed_bundle":
            fingerprint_payload = {"actor": ctx.actor, "product_key": key, "packaging_id": packaging,
                                  "kind": "fixed_bundle", "active": active,
                                  "expected_version": version, "expected_product_revision_id": expected_revision,
                                  "base_unit_confirmed": base_unit_confirmed}
        else:
            fingerprint_payload = {"actor": ctx.actor, "product_key": key, "packaging_id": packaging,
                                   "active": active, "expected_version": version,
                                   "expected_product_revision_id": expected_revision,
                                   "base_unit_confirmed": base_unit_confirmed}
        fingerprint = _fingerprint(fingerprint_payload)
        with self._lock:
            self._gate.require_write_allowed(ctx, ACTIVE_OPERATION)
            latest, current_product = self._load_product(key)
            self._require_revision(latest.revision_id, expected_revision)
            if active:
                basis_evidence = self._basis_evidence(current_product, key, expected_revision, ctx, base_unit_confirmed, existing=existing, confirmed_at=now)
                self._require_members(key, current_product, members)
            event_summary = {"product_key": key, "packaging_id": packaging,
                             "kind": existing.get("kind", "uniform"), "active": active,
                             "expected_version": version,
                             "expected_product_revision_id": expected_revision,
                             "unit_basis_evidence": basis_evidence}
            if existing.get("kind", "uniform") == "fixed_bundle":
                event_summary.update({"name": existing.get("name"), "components": existing.get("components"),
                                      "hero_sha256": existing.get("hero_sha256"),
                                      "detail_sha256s": existing.get("detail_sha256s")})
            event = self._event(ctx, idem, ACTIVE_OPERATION, packaging, event_summary, now)
            if existing.get("kind", "uniform") == "fixed_bundle":
                result, replayed = self._store.save_fixed(
                    action="set_active", packaging_id=packaging, product_key=key,
                    name=existing.get("name"), components=existing.get("components"),
                    units_per_sale=existing.get("units_per_sale"), internal_skus=members,
                    hero_sha256=existing.get("hero_sha256"), detail_sha256s=existing.get("detail_sha256s"), active=active,
                    expected_version=version, actor=ctx.actor, source_revision_id=expected_revision,
                    unit_basis_revision_id=expected_revision if active else existing.get("unit_basis_revision_id"),
                    basis_evidence=basis_evidence, operation=ACTIVE_OPERATION,
                    idempotency_key=idem, fingerprint=fingerprint, event=event, occurred_at=now,
                )
                result["publish_readiness"] = self._publish_readiness(
                    key, result, latest.revision_id, current_product,
                )
            else:
                result, replayed = self._store.save(
                    action="set_active", packaging_id=packaging, product_key=key,
                    units_per_sale=existing.get("units_per_sale"), internal_skus=members,
                    hero_version_id=existing.get("hero_version_id"), active=active,
                    expected_version=version, actor=ctx.actor, source_revision_id=expected_revision,
                    unit_basis_revision_id=expected_revision if active else existing.get("unit_basis_revision_id"), basis_evidence=basis_evidence, operation=ACTIVE_OPERATION,
                    idempotency_key=idem, fingerprint=fingerprint, event=event, occurred_at=now,
                )
        return {"packaging": result, "replayed": replayed}

    def _load_product(self, key: str) -> tuple[object, object]:
        metadata = self._metadata.latest(key)
        if metadata is None:
            raise NotFoundError("product was not found", details={"field": "product_key", "reason": "product_not_found"})
        product = self._products.get(key, metadata.revision_id)
        if product is None or getattr(product, "product_key", None) != key:
            raise InvalidStateError("product revision is unavailable", details={"reason": "product_revision_unavailable"})
        return metadata, product

    @staticmethod
    def _require_revision(actual: str, expected: str) -> None:
        if actual != expected:
            raise ConflictError("product changed; refresh and retry", details={"field": "expected_product_revision_id", "reason": "product_revision_conflict"})

    def _basis_evidence(self, product: object, product_key: str, revision_id: str, context: ExecutionContext, confirmed: object, *, existing: dict[str, object] | None = None, confirmed_at: datetime | None = None) -> dict[str, object]:
        valid, reason = _unit_basis(product)
        if reason in {"existing_multi_unit_product", "conflicting_unit_basis"}:
            raise InvalidStateError("sales packaging conflicts with the product's recorded unit basis", details={"reason": reason})
        if valid:
            return {"basis": "units_per_pack=1", "source": "product_revision", "product_revision_id": revision_id}
        if existing is not None and existing.get("unit_basis_revision_id") == revision_id:
            previous = existing.get("basis_evidence")
            if isinstance(previous, dict) and previous.get("source") == "user_confirmation":
                return previous
        if not isinstance(confirmed, bool):
            raise InvalidArgumentError("base_unit_confirmed must be a bool", details={"field": "base_unit_confirmed", "reason": "invalid_type"})
        if not confirmed:
            raise InvalidStateError("confirm that one inventory unit represents one single item", details={"reason": "unit_basis_confirmation_required", "field": "base_unit_confirmed"})
        confirmed_at = ensure_aware_datetime(confirmed_at or self._clock(), field="confirmed_at")
        return {"basis": "one inventory unit represents one item", "source": "user_confirmation", "actor": context.actor, "product_revision_id": revision_id, "confirmed_at": confirmed_at.isoformat()}

    def _require_members(self, product_key: str, product: object, members: Sequence[str]) -> None:
        active_variant_keys = _active_product_variant_keys(product)
        allocation = self._sku_allocations.get_product_allocation(product_key)
        if allocation is None:
            active: set[str] = set()
        else:
            if getattr(allocation, "product_key", None) != product_key:
                raise InvalidStateError("product SKU allocation is inconsistent", details={"reason": "sku_allocation_product_mismatch"})
            active = {
                assignment.internal_sku
                for assignment in getattr(allocation, "assignments", ())
                if getattr(assignment, "variant_key", None) in active_variant_keys
                and isinstance(getattr(assignment, "internal_sku", None), str)
            }
        if any(member not in active for member in members):
            raise InvalidArgumentError("sales packaging members must be active SKUs of this product", details={"field": "internal_skus", "reason": "sku_not_active_for_product"})

    def _require_hero(self, key: str, hero_id: str | None) -> None:
        if hero_id is None:
            return
        versions = self._heroes.list(key)
        if not any(getattr(item, "hero_version_id", None) == hero_id and getattr(item, "product_key", key) == key for item in versions):
            raise InvalidArgumentError("hero version must belong to this product", details={"field": "hero_version_id", "reason": "hero_version_product_mismatch"})

    @staticmethod
    def _fixed_values(name: object, components: object, hero_sha256: object, detail_sha256s: object) -> dict[str, object]:
        if name is _UNSET or components is _UNSET or hero_sha256 is _UNSET or detail_sha256s is _UNSET:
            raise InvalidArgumentError("fixed bundle fields are required", details={"field": "payload", "reason": "missing_fixed_bundle_fields"})
        try:
            label = _token(name, "name")
            composition = FixedBundleComposition(tuple(components) if isinstance(components, (tuple, list)) else components)
        except (TypeError, ValueError) as exc:
            raise InvalidArgumentError("invalid fixed bundle name or components", details={"field": "components", "reason": "invalid_components"}) from exc
        if not isinstance(detail_sha256s, (list, tuple)):
            raise InvalidArgumentError("detail_sha256s must be an array", details={"field": "detail_sha256s", "reason": "invalid_type"})
        hero = None if hero_sha256 is None else SalesPackagingService._sha256(hero_sha256, "hero_sha256")
        details = tuple(SalesPackagingService._sha256(item, "detail_sha256s") for item in detail_sha256s)
        refs = ([hero] if hero is not None else []) + list(details)
        if len(refs) != len(set(refs)):
            raise InvalidArgumentError("fixed bundle media references must be unique", details={"field": "detail_sha256s", "reason": "duplicate_media_reference"})
        return {
            "name": label,
            "components": composition.to_public(),
            "units_per_sale": composition.units_per_sale,
            "internal_skus": tuple(item.internal_sku for item in composition.components),
            "hero_sha256": hero,
            "detail_sha256s": details,
        }

    @staticmethod
    def _sha256(value: object, field: str) -> str:
        if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
            raise InvalidArgumentError("media reference must be a lowercase SHA-256", details={"field": field, "reason": "invalid_sha256"})
        return value

    def _require_bundle_media(self, product_key: str, bundle: dict[str, object]) -> None:
        if self._gallery is None or self._media_blobs is None:
            raise InvalidStateError("fixed bundle media repositories are unavailable", details={"reason": "media_repository_unavailable"})
        refs = ([bundle["hero_sha256"]] if bundle["hero_sha256"] is not None else []) + list(bundle["detail_sha256s"])
        for digest in refs:
            asset = self._gallery.get(product_key, digest)
            if asset is None or getattr(asset, "product_key", product_key) != product_key:
                raise InvalidArgumentError("media reference must be registered in this Product Gallery", details={"field": "media", "reason": "gallery_reference_missing"})
            if not self._media_blobs.contains(digest):
                raise InvalidArgumentError("Gallery media blob is unavailable", details={"field": "media", "reason": "media_blob_missing"})

    def _publish_readiness(
        self, product_key: str, item: dict[str, object], current_revision_id: str,
        product: object,
    ) -> dict[str, object]:
        issues: list[dict[str, str]] = []
        if item.get("hero_sha256") is None:
            issues.append({"field": "hero_sha256", "reason": "missing_hero", "message": "请为组合选择主图。"})
        if not item.get("detail_sha256s"):
            issues.append({"field": "detail_sha256s", "reason": "missing_detail", "message": "请至少为组合选择一张详情图。"})
        basis_revision = item.get("unit_basis_revision_id")
        if basis_revision != current_revision_id:
            issues.append({"field": "current_product_revision_id", "reason": "product_revision_changed", "message": "商品版本已变化，请检查组合的单件库存依据。"})

        try:
            active_variants = _active_product_variant_keys(product)
            allocation = self._sku_allocations.get_product_allocation(product_key)
            active_skus = set() if allocation is None else {
                assignment.internal_sku
                for assignment in getattr(allocation, "assignments", ())
                if getattr(assignment, "variant_key", None) in active_variants
                and isinstance(getattr(assignment, "internal_sku", None), str)
            }
            if allocation is not None and getattr(allocation, "product_key", None) != product_key:
                active_skus = set()
        except Exception:
            active_skus = set()
            issues.append({"field": "components", "reason": "component_validation_unavailable", "message": "暂时无法核验组合组件的商品 SKU 状态。"})
        if not any(issue["field"] == "components" for issue in issues):
            for index, component in enumerate(item.get("components", ())):
                sku = component.get("internal_sku") if isinstance(component, dict) else None
                if not isinstance(sku, str) or sku not in active_skus:
                    issues.append({"field": f"components[{index}].internal_sku", "reason": "component_sku_inactive", "message": "该组件 SKU 已不属于商品的活动 SKU。"})

        refs = []
        hero = item.get("hero_sha256")
        if isinstance(hero, str):
            refs.append(("hero_sha256", hero))
        refs.extend((f"detail_sha256s[{index}]", digest)
                    for index, digest in enumerate(item.get("detail_sha256s", ()))
                    if isinstance(digest, str))
        for field, digest in refs:
            try:
                asset = None if self._gallery is None else self._gallery.get(product_key, digest)
                if asset is None or getattr(asset, "product_key", product_key) != product_key:
                    issues.append({"field": field, "reason": "gallery_reference_missing", "message": "该图片已不在当前商品 Gallery 中。"})
                elif self._media_blobs is None or not self._media_blobs.contains(digest):
                    issues.append({"field": field, "reason": "media_blob_missing", "message": "该图片文件当前不可用。"})
            except Exception:
                issues.append({"field": field, "reason": "media_validation_unavailable", "message": "暂时无法核验该图片素材。"})
        return {"ready": not issues, "issues": issues}

    @staticmethod
    def _require_context(context: object, capability: Capability) -> ExecutionContext:
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError("context must be an ExecutionContext", details={"field": "context", "reason": "invalid_type"})
        if not context.has_capability(capability):
            raise PermissionDeniedError("actor lacks required capability", details={"capability": capability.value, "reason": "insufficient_capability"})
        return context

    @staticmethod
    def _require_idempotency(context: ExecutionContext) -> str:
        if not context.idempotency_key:
            raise InvalidArgumentError("an idempotency key is required", details={"field": "idempotency_key", "reason": "missing"})
        return context.idempotency_key

    @staticmethod
    def _units(value: object) -> int:
        try:
            return validate_units_per_sale(value)
        except ValueError as exc:
            raise InvalidArgumentError("units_per_sale must be an integer between 2 and 2147483647", details={"field": "units_per_sale", "reason": "invalid_units_per_sale"}) from exc

    def _new_id(self, key: str, idem: str) -> str:
        if callable(self._id_factory):
            return self._id_factory()
        return "pkg_" + hashlib.sha256((key + "\0" + idem).encode()).hexdigest()[:32]

    @staticmethod
    def _event(context: ExecutionContext, idem: str, operation: str, object_id: str, summary: dict[str, object], occurred_at: datetime) -> AuditEvent:
        event_id = hashlib.sha256(("sales-packaging\0" + operation + "\0" + context.actor + "\0" + idem).encode()).hexdigest()
        return AuditEvent.from_context(context, event_id=event_id, action=operation, object_type="product.sales_packaging", object_id=object_id, result=AuditResult.SUCCESS, change_summary=summary, reason="sales_packaging_updated", occurred_at=occurred_at)


def _fingerprint(payload: object) -> str:
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


__all__ = ["SalesPackagingService", "SalesPackagingStore"]
