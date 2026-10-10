"""Application rules for channel-neutral virtual sales packaging."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Protocol, Sequence

from core.sales_packaging import SalesPackaging, validate_internal_skus, validate_units_per_sale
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


class SalesPackagingStore(Protocol):
    def list(self, product_key: str) -> Sequence[dict[str, object]]: ...
    def save(self, **kwargs: Any) -> tuple[dict[str, object], bool]: ...


class ProductReader(Protocol):
    def get(self, product_key: str, revision_id: str) -> object | None: ...


class HeroVersionReader(Protocol):
    def list(self, product_key: str) -> Sequence[object]: ...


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
        units_per_sale: object = None,
        internal_skus: object,
        hero_version_id: object,
        expected_version: object,
        expected_product_revision_id: object,
        base_unit_confirmed: object = False,
        context: object,
    ) -> dict[str, object]:
        ctx = self._require_context(context, Capability.PRODUCT_WRITE)
        key = _token(product_key, "product_key")
        expected_revision = _token(expected_product_revision_id, "expected_product_revision_id")
        version = _version(expected_version, "expected_version")
        if packaging_id is None:
            if version != 0:
                raise InvalidArgumentError("new packaging must use version zero", details={"field": "expected_version", "reason": "invalid_version"})
            units = self._units(units_per_sale)
        else:
            packaging_id = _token(packaging_id, "packaging_id")
            if units_per_sale is not None:
                units = self._units(units_per_sale)
            else:
                units = None
        try:
            members = validate_internal_skus(internal_skus)
        except ValueError as exc:
            field = "internal_skus"
            raise InvalidArgumentError("invalid sales packaging members", details={"field": field, "reason": "invalid_members"}) from exc
        hero_id = None if hero_version_id is None else _token(hero_version_id, "hero_version_id")
        if not isinstance(base_unit_confirmed, bool):
            raise InvalidArgumentError("base_unit_confirmed must be a bool", details={"field": "base_unit_confirmed", "reason": "invalid_type"})
        idem = self._require_idempotency(ctx)
        self._gate.require_write_allowed(ctx, SAVE_OPERATION)
        metadata, product = self._load_product(key)
        self._require_revision(metadata.revision_id, expected_revision)
        self._require_members(key, product, members)
        self._require_hero(key, hero_id)
        existing = next((item for item in self._store.list(key) if item.get("packaging_id") == packaging_id), None) if packaging_id else None
        if packaging_id is not None and existing is None:
            raise NotFoundError("sales packaging was not found", details={"field": "packaging_id", "reason": "packaging_not_found"})
        if packaging_id is not None and units is not None and units != existing.get("units_per_sale"):
            raise ConflictError("sales packaging unit count is immutable", details={"field": "units_per_sale", "reason": "units_per_sale_immutable"})
        if units is None and existing is not None:
            units = existing.get("units_per_sale")
        now = ensure_aware_datetime(self._clock(), field="occurred_at")
        basis_evidence = self._basis_evidence(product, key, expected_revision, ctx, base_unit_confirmed, existing=existing, confirmed_at=now)
        fingerprint = _fingerprint({"actor": ctx.actor, "product_key": key, "packaging_id": packaging_id, "units_per_sale": units, "internal_skus": members, "hero_version_id": hero_id, "expected_version": version, "expected_product_revision_id": expected_revision, "base_unit_confirmed": base_unit_confirmed})
        packaging_id = packaging_id or self._new_id(key, idem)
        with self._lock:
            self._gate.require_write_allowed(ctx, SAVE_OPERATION)
            latest, current_product = self._load_product(key)
            self._require_revision(latest.revision_id, expected_revision)
            basis_evidence = self._basis_evidence(current_product, key, expected_revision, ctx, base_unit_confirmed, existing=existing, confirmed_at=now)
            self._require_members(key, current_product, members)
            self._require_hero(key, hero_id)
            event = self._event(ctx, idem, SAVE_OPERATION, key, {"product_key": key, "packaging_id": packaging_id, "units_per_sale": units, "expected_version": version, "expected_product_revision_id": expected_revision, "unit_basis_evidence": basis_evidence}, now)
            result, replayed = self._store.save(
                action="save", packaging_id=packaging_id, product_key=key, units_per_sale=units,
                internal_skus=members, hero_version_id=hero_id, active=True if existing is None else bool(existing.get("active")),
                expected_version=version, actor=ctx.actor, source_revision_id=expected_revision,
                unit_basis_revision_id=expected_revision, basis_evidence=basis_evidence, operation=SAVE_OPERATION,
                idempotency_key=idem, fingerprint=fingerprint, event=event, occurred_at=now,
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
        else:
            basis_evidence = existing.get("basis_evidence")
        fingerprint = _fingerprint({"actor": ctx.actor, "product_key": key, "packaging_id": packaging, "active": active, "expected_version": version, "expected_product_revision_id": expected_revision, "base_unit_confirmed": base_unit_confirmed})
        with self._lock:
            self._gate.require_write_allowed(ctx, ACTIVE_OPERATION)
            latest, current_product = self._load_product(key)
            self._require_revision(latest.revision_id, expected_revision)
            if active:
                basis_evidence = self._basis_evidence(current_product, key, expected_revision, ctx, base_unit_confirmed, existing=existing, confirmed_at=now)
                self._require_members(key, current_product, members)
            event = self._event(ctx, idem, ACTIVE_OPERATION, packaging, {"product_key": key, "active": active, "expected_version": version, "expected_product_revision_id": expected_revision, "unit_basis_evidence": basis_evidence}, now)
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
