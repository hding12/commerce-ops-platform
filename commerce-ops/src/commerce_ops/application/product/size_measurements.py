"""Product size-measurement facts saved through the shared revision mutation path."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from typing import Any, Protocol, Sequence, runtime_checkable

from core.v2 import Product, product_from_json
from core.v2.size_measurements import SizeMeasurementRecord, records_from_public, records_to_public

from ..contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    RevisionMetadata,
    RevisionMetadataRepository,
    RevisionSnapshotRepository,
)
from ..contracts._tokens import clean_free_text, clean_required_token
from ..mutation.contracts import MutationRequest, MutationResult
from ..mutation.executor import MutationExecutor, MutationPreconditionChecker

SIZE_MEASUREMENTS_OPERATION = "product.size-measurements.update"
MAX_SIZE_MEASUREMENT_RECORDS = 128


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _records(value: object) -> tuple[SizeMeasurementRecord, ...]:
    if not isinstance(value, (tuple, list)):
        raise _invalid("records", "invalid_type", "records must be an array")
    if len(value) > MAX_SIZE_MEASUREMENT_RECORDS:
        raise _invalid("records", "too_many", "too many size measurement records")
    try:
        if all(isinstance(item, SizeMeasurementRecord) for item in value):
            value = records_to_public(value)  # type: ignore[arg-type]
        elif isinstance(value, tuple):
            value = list(value)
        result = records_from_public(value)
    except Exception:
        # Domain validation errors can contain rejected user values. Keep the
        # Application boundary stable and do not echo their exception text.
        raise _invalid("records", "invalid_records", "size measurement records are invalid") from None
    if not isinstance(result, tuple) or any(not isinstance(item, SizeMeasurementRecord) for item in result):
        raise _invalid("records", "invalid_records", "size measurement records are invalid")
    if len(result) > MAX_SIZE_MEASUREMENT_RECORDS:
        raise _invalid("records", "too_many", "too many size measurement records")
    return result


@dataclass(frozen=True, slots=True, repr=False)
class SizeMeasurementsCommand:
    product_key: str
    expected_revision_id: str
    records: tuple[SizeMeasurementRecord, ...]
    change_reason: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "product_key", clean_required_token(self.product_key, field="product_key"))
        object.__setattr__(self, "expected_revision_id", clean_required_token(self.expected_revision_id, field="expected_revision_id"))
        object.__setattr__(self, "records", _records(self.records))
        reason = clean_free_text(self.change_reason, field="change_reason")
        if reason is None:
            raise _invalid("change_reason", "required", "change_reason is required")
        object.__setattr__(self, "change_reason", reason)

    def __repr__(self) -> str:
        return "SizeMeasurementsCommand(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class SizeMeasurementsView:
    revision_id: str
    records: tuple[SizeMeasurementRecord, ...]
    sku_options: tuple[dict[str, object], ...]

    def to_public(self) -> dict[str, object]:
        return {
            "revision_id": self.revision_id,
            "records": records_to_public(self.records),
            "sku_options": [dict(item) for item in self.sku_options],
        }

    def __repr__(self) -> str:
        return "SizeMeasurementsView(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class SizeMeasurementsResult:
    mutation: MutationResult
    records: tuple[SizeMeasurementRecord, ...]

    def to_public(self) -> dict[str, object]:
        return {
            "revision_id": self.mutation.revision_id,
            "records": records_to_public(self.records),
            "replayed": self.mutation.replayed,
        }

    def __repr__(self) -> str:
        return "SizeMeasurementsResult(<redacted>)"


@runtime_checkable
class ProductReader(Protocol):
    def get(self, product_key: str, revision_id: str) -> Product | None: ...


@runtime_checkable
class SkuAllocationReader(Protocol):
    def get_product_allocation(self, product_key: str) -> object | None: ...


@runtime_checkable
class SizeMeasurementsExecutorFactory(Protocol):
    def __call__(self, precondition_checker: MutationPreconditionChecker) -> MutationExecutor: ...


def _status_is_active(value: object) -> bool:
    return getattr(value, "value", value) == "active"


def _variant_projection(product: Product) -> tuple[set[str], dict[str, tuple[str, str]]]:
    """Return safe labels keyed by variant_key and the current active variant keys."""
    variants: dict[str, tuple[str, str]] = {}
    active: set[str] = set()
    product_active = _status_is_active(product.status)
    for style in product.styles:
        style_name = getattr(getattr(style, "name", None), "value", "")
        style_active = product_active and _status_is_active(getattr(style, "status", None))
        for variant in getattr(style, "variants", ()):
            variant_key = getattr(variant, "variant_key", None)
            if not isinstance(variant_key, str):
                continue
            dims = getattr(variant, "dimensions", None)
            values = getattr(dims, "items", lambda: ())()
            label = " / ".join(str(value) for _, value in values)
            variants[variant_key] = (style_name if isinstance(style_name, str) else "", label)
            if style_active and _status_is_active(getattr(variant, "status", None)):
                active.add(variant_key)
    return active, variants


def _sku_data(product_key: str, product: Product, allocation_reader: SkuAllocationReader) -> tuple[set[str], tuple[dict[str, object], ...]]:
    try:
        allocation = allocation_reader.get_product_allocation(product_key)
    except Exception:
        raise InvalidStateError("product SKU allocation is unavailable", details={"field": "sku_options", "reason": "sku_allocation_unavailable"}) from None
    active_variant_keys, variants = _variant_projection(product)
    if allocation is None:
        return set(), ()
    if getattr(allocation, "product_key", None) != product_key:
        raise InvalidStateError("product SKU allocation is inconsistent", details={"field": "sku_options", "reason": "sku_allocation_product_mismatch"})
    options: list[dict[str, object]] = []
    active_skus: set[str] = set()
    assignments = getattr(allocation, "assignments", None)
    if not isinstance(assignments, (tuple, list)):
        raise InvalidStateError("product SKU allocation is inconsistent", details={"field": "sku_options", "reason": "sku_allocation_invalid"})
    for assignment in assignments:
        sku = getattr(assignment, "internal_sku", None)
        variant_key = getattr(assignment, "variant_key", None)
        if (not isinstance(sku, str) or not isinstance(variant_key, str)
                or getattr(assignment, "product_key", product_key) != product_key):
            raise InvalidStateError("product SKU allocation is inconsistent", details={"field": "sku_options", "reason": "sku_allocation_invalid"})
        labels = variants.get(variant_key)
        if labels is None:
            # An assignment whose Variant no longer exists is historical and is
            # shown as inactive without exposing repository-only metadata.
            style_name, dimensions = "", ""
            is_active = False
        else:
            style_name, dimensions = labels
            is_active = variant_key in active_variant_keys
        if is_active:
            active_skus.add(sku)
        options.append({
            "internal_sku": sku,
            "style_name": style_name,
            "variant_key": variant_key,
            "dimensions": dimensions,
            "active": is_active,
        })
    options.sort(key=lambda item: str(item["internal_sku"]))
    return active_skus, tuple(options)


def _validate_changed_refs(
    product_key: str,
    product: Product,
    existing: tuple[SizeMeasurementRecord, ...],
    proposed: tuple[SizeMeasurementRecord, ...],
    allocation_reader: SkuAllocationReader,
) -> tuple[dict[str, object], ...]:
    existing_by_key = {item.record_key: item for item in existing}
    changed = tuple(record for record in proposed if existing_by_key.get(record.record_key) != record)
    if not changed:
        return ()
    active_skus, options = _sku_data(product_key, product, allocation_reader)
    for record in changed:
        if any(sku not in active_skus for sku in record.sku_refs):
            raise InvalidArgumentError(
                "new or edited measurements must reference active SKUs of this product",
                details={"field": "records.sku_refs", "reason": "sku_not_active_for_product"},
            )
    return options


class SizeMeasurementsPrecondition:
    """Mutation lock-time guard: only the size-measurement field may change."""

    def __init__(self, *, reader: ProductReader, allocation_reader: SkuAllocationReader,
                 expected_revision_id: str, expected_records: tuple[SizeMeasurementRecord, ...]) -> None:
        self._reader = reader
        self._allocations = allocation_reader
        self._revision_id = expected_revision_id
        self._records = expected_records

    def check(self, request: MutationRequest, latest: RevisionMetadata | None) -> None:
        if request.operation != SIZE_MEASUREMENTS_OPERATION:
            raise ConflictError("the size measurement mutation operation is invalid", details={"field": "operation", "reason": "size_measurements_scope_violation"})
        if latest is None or latest.revision_id != self._revision_id:
            raise ConflictError("the product revision changed before saving size measurements", details={"field": "expected_revision_id", "reason": "revision_conflict"})
        product = self._reader.get(request.snapshot.product_key, self._revision_id)
        if not isinstance(product, Product):
            raise NotFoundError("the requested product does not exist", details={"reason": "product_missing"})
        if request.snapshot.product_key != product.product_key:
            raise ConflictError("the size measurement snapshot targets another product", details={"field": "product_key", "reason": "size_measurements_scope_violation"})
        if request.snapshot.media_manifest_sha256 != latest.media_manifest_sha256:
            raise ConflictError("the size measurement snapshot changed media", details={"field": "media_manifest", "reason": "size_measurements_scope_violation"})
        if tuple(product.size_measurements) != self._records:
            raise ConflictError("size measurement facts changed before saving", details={"field": "records", "reason": "size_measurements_conflict"})
        try:
            proposed = product_from_json(request.snapshot.product_json.decode("utf-8"))
        except Exception:
            raise InvalidStateError("the size measurement snapshot is invalid", details={"reason": "size_measurements_snapshot_invalid"}) from None
        expected = Product(
            product.product_id, product.product_key, product.name,
            product_type_key=product.product_type_key,
            adapter_version=product.adapter_version,
            legacy_key=product.legacy_key, status=product.status,
            fields=product.fields, styles=product.styles,
            supplementary_facts=product.supplementary_facts,
            source_description=product.source_description,
            size_measurements=proposed.size_measurements,
        )
        if proposed != expected:
            raise ConflictError("size measurement update changed unrelated product facts", details={"field": "records", "reason": "size_measurements_scope_violation"})
        _validate_changed_refs(
            product.product_key, product, self._records,
            tuple(proposed.size_measurements), self._allocations,
        )


class SizeMeasurementsService:
    def __init__(self, *, product_reader: ProductReader, revision_metadata: RevisionMetadataRepository,
                 snapshot_repository: RevisionSnapshotRepository,
                 executor_factory: SizeMeasurementsExecutorFactory,
                 intent_repository: Any, sku_allocations: SkuAllocationReader) -> None:
        if not isinstance(product_reader, ProductReader):
            raise _invalid("product_reader", "dependency_invalid", "product_reader is not configured")
        if not isinstance(revision_metadata, RevisionMetadataRepository):
            raise _invalid("revision_metadata", "dependency_invalid", "revision_metadata is not configured")
        if not isinstance(snapshot_repository, RevisionSnapshotRepository):
            raise _invalid("snapshot_repository", "dependency_invalid", "snapshot_repository is not configured")
        if not callable(executor_factory):
            raise _invalid("executor_factory", "dependency_invalid", "executor_factory is not configured")
        if not isinstance(sku_allocations, SkuAllocationReader):
            raise _invalid("sku_allocations", "dependency_invalid", "sku_allocations is not configured")
        self._reader = product_reader
        self._metadata = revision_metadata
        self._snapshots = snapshot_repository
        self._executor_factory = executor_factory
        self._intents = intent_repository
        self._allocations = sku_allocations

    @staticmethod
    def _require_read(context: ExecutionContext) -> None:
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.READ):
            raise PermissionDeniedError("read capability is required", details={"reason": "read_required"})

    def get(self, product_key: str, context: ExecutionContext) -> SizeMeasurementsView:
        self._require_read(context)
        key = clean_required_token(product_key, field="product_key")
        metadata = self._metadata.latest(key)
        if metadata is None:
            raise NotFoundError("the requested product does not exist", details={"reason": "product_missing"})
        product = self._reader.get(key, metadata.revision_id)
        if not isinstance(product, Product):
            raise NotFoundError("the requested product does not exist", details={"reason": "revision_missing"})
        _, options = _sku_data(key, product, self._allocations)
        return SizeMeasurementsView(metadata.revision_id, tuple(product.size_measurements), options)

    def update(self, command: SizeMeasurementsCommand, context: ExecutionContext) -> SizeMeasurementsResult:
        if not isinstance(command, SizeMeasurementsCommand):
            raise _invalid("command", "invalid_type", "command must be a SizeMeasurementsCommand")
        self._require_read(context)
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError("product.write capability is required", details={"reason": "product_write_required"})
        metadata = self._metadata.get(command.expected_revision_id)
        if metadata is None or metadata.product_key != command.product_key:
            raise ConflictError("the expected revision does not belong to this product", details={"field": "expected_revision_id", "reason": "revision_conflict"})
        product = self._reader.get(command.product_key, command.expected_revision_id)
        if not isinstance(product, Product):
            raise NotFoundError("the requested product does not exist", details={"reason": "revision_missing"})
        idem = context.idempotency_key
        if not idem:
            raise _invalid("idempotency_key", "required", "an idempotency key is required")
        mutation_id = "size-measurements-" + hashlib.sha256(f"{command.product_key}:{idem}".encode("utf-8")).hexdigest()[:32]
        stored = self._intents.get(mutation_id) if hasattr(self._intents, "get") else None
        if stored is None:
            _validate_changed_refs(command.product_key, product, tuple(product.size_measurements), command.records, self._allocations)
        updated = Product(
            product.product_id, product.product_key, product.name,
            product_type_key=product.product_type_key,
            adapter_version=product.adapter_version,
            legacy_key=product.legacy_key, status=product.status,
            fields=product.fields, styles=product.styles,
            supplementary_facts=product.supplementary_facts,
            source_description=product.source_description,
            size_measurements=command.records,
        )
        if stored is not None:
            context = replace(context, request_id=stored.context.request_id)
        revision_id = hashlib.sha256((command.expected_revision_id + ":size-measurements:" + idem).encode("utf-8")).hexdigest()
        snapshot = self._snapshots.make_snapshot(updated, revision_id)  # type: ignore[attr-defined]
        request = MutationRequest(
            mutation_id=mutation_id, operation=SIZE_MEASUREMENTS_OPERATION,
            context=context, snapshot=snapshot,
            revision_number=metadata.revision_number + 1,
            parent_revision_id=command.expected_revision_id,
            change_reason=command.change_reason,
            restored_from_revision_id=None,
        )
        result = self._executor_factory(
            SizeMeasurementsPrecondition(
                reader=self._reader, allocation_reader=self._allocations,
                expected_revision_id=command.expected_revision_id,
                expected_records=tuple(product.size_measurements),
            )
        ).execute(request)
        return SizeMeasurementsResult(result, command.records)


__all__ = [
    "SIZE_MEASUREMENTS_OPERATION", "SizeMeasurementsCommand", "SizeMeasurementsView",
    "SizeMeasurementsResult", "SizeMeasurementsPrecondition", "SizeMeasurementsService",
]
