"""Application service for catalogue navigation classifications."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Protocol

from core.catalog_taxonomy import TaxonomyNode, TaxonomyTree, suggest_category

from ..audit import AuditEvent, AuditResult
from ..contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
)
from ..contracts.dto import utc_now
from ..system.write_gate import MaintenanceWriteGate


@dataclass(frozen=True, slots=True)
class CatalogCategory:
    category_id: str
    parent_id: str | None
    label: str
    sort_order: int

    def to_public(self) -> dict[str, object]:
        return {"category_id": self.category_id, "parent_id": self.parent_id, "label": self.label, "sort_order": self.sort_order}


@dataclass(frozen=True, slots=True)
class CatalogClassification:
    product_key: str
    category_id: str | None
    category_path: tuple[str, ...]
    classification_source: str
    classification_version: int
    needs_refinement: bool

    def to_public(self) -> dict[str, object]:
        return {"product_key": self.product_key, "category_id": self.category_id, "category_path": list(self.category_path), "classification_source": self.classification_source, "classification_version": self.classification_version, "needs_refinement": self.needs_refinement}


def request_fingerprint(payload: object) -> str:
    try:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise InvalidArgumentError("classification request is not JSON-safe", details={"field": "payload", "reason": "invalid_json"}) from exc
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class CatalogClassificationStore(Protocol):
    def snapshot(self, product_keys: Any = ()) -> Any: ...
    def apply_assignments(self, **kwargs: Any) -> tuple[dict[str, object], bool]: ...
    def update_category(self, **kwargs: Any) -> tuple[dict[str, object], bool]: ...


class ProductCatalogReader(Protocol):
    def list_products(self, context: ExecutionContext) -> Any: ...

    def list_classification_products(self, context: ExecutionContext) -> Any: ...

    def list_classification_identities(self, context: ExecutionContext) -> Any: ...

    def get_classification_product(self, metadata: Any, context: ExecutionContext) -> Any: ...


def _token(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise InvalidArgumentError("invalid classification field", details={"field": field, "reason": "invalid"})
    return value.strip()


class CatalogClassificationService:
    """Coordinates authorization, lock/gate revalidation, storage and projections."""

    def __init__(self, *, store: CatalogClassificationStore, gate: MaintenanceWriteGate, write_lock: Any, product_catalog: ProductCatalogReader, clock: Any = utc_now) -> None:
        self._store = store
        self._gate = gate
        self._lock = write_lock
        self._products = product_catalog
        self._clock = clock

    def list_classifications(self, context: ExecutionContext) -> dict[str, object]:
        self._require_read(context)
        identities = getattr(self._products, "list_classification_identities", None)
        suggestion_reader = getattr(self._products, "get_classification_product", None)
        if callable(identities) and callable(suggestion_reader):
            product_items = identities(context)
            keys = tuple(_token(getattr(item, "product_key", None), "product_key") for item in product_items)
            taxonomy_version, categories, assignments = self._store.snapshot(keys)
            unresolved = [item for item in product_items if _token(getattr(item, "product_key", None), "product_key") not in assignments]
            suggestions = {}
            for metadata in unresolved:
                projected = suggestion_reader(metadata, context)
                expected_key = _token(getattr(metadata, "product_key", None), "product_key")
                actual_key = _token(getattr(projected, "product_key", None), "product_key")
                if actual_key != expected_key:
                    raise InvalidStateError("classification product identity mismatch", details={"field": "product_key", "reason": "identity_mismatch"})
                suggestions[expected_key] = projected
        else:
            minimal = getattr(self._products, "list_classification_products", None)
            if callable(minimal):
                product_items = minimal(context)
            else:
                listing = self._products.list_products(context)
                product_items = getattr(listing, "items", ())
            keys = tuple(_token(getattr(item, "product_key", None), "product_key") for item in product_items)
            taxonomy_version, categories, assignments = self._store.snapshot(keys)
            suggestions = {item.product_key: item for item in product_items}
        tree = TaxonomyTree(TaxonomyNode(c.category_id, c.parent_id, c.label, c.sort_order) for c in categories)
        items = []
        for product in product_items:
            key = _token(getattr(product, "product_key", None), "product_key")
            assignment = assignments.get(key)
            if assignment is not None:
                items.append(assignment.to_public())
                continue
            suggestion_input = suggestions[key]
            suggestion = suggest_category(getattr(suggestion_input, "name", ""), getattr(suggestion_input, "product_type_key", None), tree=tree)
            items.append({
                "product_key": key, "category_id": suggestion.category_id,
                "category_path": list(suggestion.category_path),
                "classification_source": "suggested" if suggestion.category_id is not None else "unclassified",
                "classification_version": 0, "needs_refinement": suggestion.needs_refinement,
            })
        return {"taxonomy_version": taxonomy_version, "categories": [c.to_public() for c in categories], "items": items,
                "can_write": context.has_capability(Capability.PRODUCT_WRITE), "can_manage": context.has_capability(Capability.ADMIN)}

    def suggest(self, name: str, product_type_key: str | None, context: ExecutionContext) -> dict[str, object]:
        self._require_read(context)
        taxonomy_version, categories, _ = self._store.snapshot()
        tree = TaxonomyTree(TaxonomyNode(c.category_id, c.parent_id, c.label, c.sort_order) for c in categories)
        suggestion = suggest_category(_token(name, "name"), product_type_key, tree=tree)
        return {"category_id": suggestion.category_id, "category_path": list(suggestion.category_path), "needs_refinement": suggestion.needs_refinement}

    def apply_classifications(self, *, updates: object, change_reason: object, context: ExecutionContext) -> dict[str, object]:
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError("context must be an ExecutionContext", details={"field": "context", "reason": "invalid_type"})
        if not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError("actor lacks required capability", details={"capability": Capability.PRODUCT_WRITE.value, "reason": "insufficient_capability"})
        if not isinstance(updates, list) or not updates or len(updates) > 100:
            raise InvalidArgumentError("updates must contain between one and one hundred items", details={"field": "updates", "reason": "invalid_length"})
        reason = _token(change_reason, "change_reason")
        operation = "catalog.classification.assign"
        self._gate.require_write_allowed(context, operation)
        listing = self._products.list_products(context)
        known_products = {_token(getattr(item, "product_key", None), "product_key") for item in getattr(listing, "items", ())}
        normalized: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, raw in enumerate(updates):
            if not isinstance(raw, dict):
                raise InvalidArgumentError("update must be an object", details={"field": f"updates[{index}]", "reason": "invalid_type"})
            if set(raw) != {"product_key", "category_id", "expected_version"}:
                raise InvalidArgumentError("update has unknown or missing fields", details={"field": f"updates[{index}]", "reason": "invalid_fields"})
            key = _token(raw["product_key"], "product_key")
            if key not in known_products:
                raise InvalidArgumentError("product does not exist", details={"field": "product_key", "reason": "product_not_found"})
            if key in seen:
                raise InvalidArgumentError("updates must not repeat a product key", details={"field": "updates", "reason": "duplicate_product_key"})
            seen.add(key)
            category_id = None if raw["category_id"] is None else _token(raw["category_id"], "category_id")
            expected = raw["expected_version"]
            if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
                raise InvalidArgumentError("expected_version must be a non-negative integer", details={"field": "expected_version", "reason": "invalid_version"})
            normalized.append({"product_key": key, "category_id": category_id, "expected_version": expected})
        key = context.idempotency_key
        if not key:
            raise InvalidArgumentError("an idempotency key is required", details={"field": "idempotency_key", "reason": "missing"})
        fingerprint = request_fingerprint({"actor": context.actor, "updates": normalized, "change_reason": reason})
        now = self._clock()
        event = AuditEvent.from_context(
            context,
            event_id=self._event_id("classification", context.actor, key),
            action="catalog.classification.assign",
            object_type="catalog.classification",
            object_id="batch",
            result=AuditResult.SUCCESS,
            change_summary={
                "count": len(normalized),
                "change_reason": reason,
                # Keep the audit trace useful without copying product content.
                "updates": [
                    {
                        "product_key": item["product_key"],
                        "category_id": item["category_id"],
                        "expected_version": item["expected_version"],
                    }
                    for item in normalized
                ],
            },
            reason=reason,
            occurred_at=now,
        )
        response = {"items": self._project_updates(normalized), "replayed": False}
        with self._lock:
            self._gate.require_write_allowed(context, operation)
            result, replayed = self._store.apply_assignments(updates=tuple(normalized), operation=operation, idempotency_key=key, fingerprint=fingerprint, event=event, response=response, occurred_at=now)
        return {**result, "replayed": replayed}

    def update_category(self, *, category_id: object, parent_id: object, label: object, sort_order: object, expected_taxonomy_version: object, context: ExecutionContext) -> dict[str, object]:
        if not context.has_capability(Capability.ADMIN):
            raise PermissionDeniedError("actor lacks required capability", details={"capability": Capability.ADMIN.value, "reason": "insufficient_capability"})
        category = CatalogCategory(_token(category_id, "category_id"), None if parent_id is None else _token(parent_id, "parent_id"), _token(label, "label"), sort_order if isinstance(sort_order, int) and not isinstance(sort_order, bool) and sort_order >= 0 else -1)
        if category.sort_order < 0:
            raise InvalidArgumentError("sort_order must be a non-negative integer", details={"field": "sort_order", "reason": "invalid"})
        if isinstance(expected_taxonomy_version, bool) or not isinstance(expected_taxonomy_version, int) or expected_taxonomy_version < 1:
            raise InvalidArgumentError("expected_taxonomy_version must be a positive integer", details={"field": "expected_taxonomy_version", "reason": "invalid_version"})
        key = context.idempotency_key
        if not key:
            raise InvalidArgumentError("an idempotency key is required", details={"field": "idempotency_key", "reason": "missing"})
        fingerprint = request_fingerprint({"actor": context.actor, "category_id": category.category_id, "parent_id": category.parent_id, "label": category.label, "sort_order": category.sort_order, "expected_taxonomy_version": expected_taxonomy_version})
        now = self._clock()
        event = AuditEvent.from_context(context, event_id=self._event_id("category", context.actor, key), action="catalog.category.update", object_type="catalog.category", object_id=category.category_id, result=AuditResult.SUCCESS, change_summary=category.to_public(), occurred_at=now)
        self._gate.require_write_allowed(context, "catalog.category.update")
        with self._lock:
            self._gate.require_write_allowed(context, "catalog.category.update")
            # Store checks idempotency before reading the current tree. A replay must
            # return its frozen response even after later taxonomy edits.
            response = {"taxonomy_version": expected_taxonomy_version + 1, "categories": [], "replayed": False}
            result, replayed = self._store.update_category(category=category, expected_taxonomy_version=expected_taxonomy_version, operation="catalog.category.update", idempotency_key=key, fingerprint=fingerprint, event=event, response=response, occurred_at=now)
        return {**result, "replayed": replayed}

    @staticmethod
    def _project_updates(updates: list[dict[str, Any]]) -> list[dict[str, object]]:
        return [{"product_key": item["product_key"], "category_id": item["category_id"], "category_path": [], "classification_source": "manual", "classification_version": item["expected_version"] + 1, "needs_refinement": item["category_id"] is None} for item in updates]

    @staticmethod
    def _event_id(kind: str, actor: str, key: str) -> str:
        return "evt-" + hashlib.sha256(f"catalog:{kind}\0{actor}\0{key}".encode()).hexdigest()

    @staticmethod
    def _require_read(context: ExecutionContext) -> None:
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.READ):
            raise PermissionDeniedError("actor lacks required capability", details={"capability": Capability.READ.value, "reason": "insufficient_capability"})


__all__ = ["CatalogCategory", "CatalogClassification", "CatalogClassificationService", "CatalogClassificationStore", "request_fingerprint"]
