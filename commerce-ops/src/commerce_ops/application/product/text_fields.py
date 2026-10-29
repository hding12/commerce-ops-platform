"""Narrow mutation service for one existing Product-level TEXT field."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from typing import Any, Protocol, runtime_checkable

from core.product_types import FieldType, ProductTypeRegistry, TextConstraint
from core.v2 import FieldScope, FieldState, FieldValue, FormalText, Product, ProductStatus, product_from_json
from core.v2.errors import InvalidArgumentError as CoreInvalidArgumentError

from ..contracts import (
    Capability, ConflictError, ExecutionContext, InvalidArgumentError,
    InvalidStateError, NotFoundError, PermissionDeniedError,
    RevisionMetadataRepository, RevisionSnapshotRepository,
)
from ..contracts._tokens import clean_free_text, clean_required_token
from ..mutation.contracts import MutationRequest, MutationResult
from ..mutation.executor import MutationExecutor, MutationPreconditionChecker

PRODUCT_TEXT_FIELD_OPERATION = "product.text-field.update"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


@dataclass(frozen=True, slots=True, repr=False)
class ProductTextFieldCommand:
    product_key: str
    expected_revision_id: str
    field_key: str
    value: str
    change_reason: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "product_key", clean_required_token(self.product_key, field="product_key"))
        object.__setattr__(self, "expected_revision_id", clean_required_token(self.expected_revision_id, field="expected_revision_id"))
        object.__setattr__(self, "field_key", clean_required_token(self.field_key, field="field_key"))
        if not isinstance(self.value, str):
            raise _invalid("value", "invalid_type", "value must be text")
        reason = clean_free_text(self.change_reason, field="change_reason")
        if reason is None:
            raise _invalid("change_reason", "required", "change_reason is required")
        object.__setattr__(self, "change_reason", reason)

    def __repr__(self) -> str:
        return "ProductTextFieldCommand(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class ProductTextFieldResult:
    mutation: MutationResult
    field_key: str
    value: str

    def to_public(self) -> dict[str, object]:
        return {"revision_id": self.mutation.revision_id, "field_key": self.field_key,
                "value": self.value, "replayed": self.mutation.replayed}

    def __repr__(self) -> str:
        return "ProductTextFieldResult(<redacted>)"


@runtime_checkable
class ProductTextFieldReader(Protocol):
    def get(self, product_key: str, revision_id: str) -> Product | None: ...


@runtime_checkable
class ProductTextFieldExecutorFactory(Protocol):
    def __call__(self, precondition_checker: MutationPreconditionChecker) -> MutationExecutor: ...


def _definition(product_types: ProductTypeRegistry, product: Product, field_key: str):
    definition = product_types.get(product.product_type_key, product.adapter_version)
    if definition is None:
        raise InvalidStateError("the product type definition is unavailable", details={"reason": "product_type_definition_missing"})
    matches = [item for item in definition.fields if item.field_key == field_key]
    if len(matches) != 1:
        raise InvalidArgumentError("the requested Product text field is not registered", details={"field": "field_key", "reason": "field_not_registered"})
    field = matches[0]
    product_policy = next((item for item in field.scope_policies if item.scope is FieldScope.PRODUCT), None)
    if field.field_type is not FieldType.TEXT or type(field.constraints) is not TextConstraint or product_policy is None:
        raise InvalidArgumentError("only registered Product-level TEXT fields can be updated", details={"field": "field_key", "reason": "field_not_product_text"})
    if field_key not in product.fields:
        raise InvalidArgumentError("the Product text field is not present on this Product", details={"field": "field_key", "reason": "field_not_present"})
    return field


def _formal_value(product_types: ProductTypeRegistry, product: Product, field_key: str, value: object) -> FormalText:
    field = _definition(product_types, product, field_key)
    if not isinstance(value, str):
        raise _invalid("value", "invalid_type", "value must be text")
    try:
        formal = FormalText(value)
    except CoreInvalidArgumentError as exc:
        raise _invalid("value", str(exc.details.get("reason", "invalid_value")), "value is not valid es-CL text") from None
    constraint = field.constraints
    if len(formal.value) > constraint.max_length:
        raise _invalid("value", "text_too_long", "value exceeds the registered text limit")
    return formal


class ProductTextFieldPrecondition:
    """Lock-time CAS and full Product comparison; exactly one declared field may differ."""

    def __init__(self, *, reader: ProductTextFieldReader, product_types: ProductTypeRegistry,
                 expected_revision_id: str, field_key: str, expected_value: FieldValue,
                 proposed_value: FormalText) -> None:
        self._reader = reader
        self._product_types = product_types
        self._revision_id = expected_revision_id
        self._field_key = field_key
        self._expected_value = expected_value
        self._proposed_value = proposed_value

    def check(self, request: MutationRequest, latest) -> None:
        if request.operation != PRODUCT_TEXT_FIELD_OPERATION:
            raise ConflictError("the Product text mutation operation is invalid", details={"reason": "text_field_scope_violation"})
        if latest is None or latest.revision_id != self._revision_id:
            raise ConflictError("the Product revision changed before saving", details={"field": "expected_revision_id", "reason": "revision_conflict"})
        current = self._reader.get(request.snapshot.product_key, self._revision_id)
        if not isinstance(current, Product) or current.product_key != request.snapshot.product_key:
            raise NotFoundError("the requested product does not exist", details={"reason": "revision_missing"})
        if current.status is ProductStatus.ARCHIVED:
            raise InvalidStateError("restore the archived product before editing", details={"field": "product_key", "reason": "archived"})
        if request.snapshot.media_manifest_sha256 != latest.media_manifest_sha256:
            raise ConflictError("the Product text snapshot changed media", details={"field": "media_manifest", "reason": "text_field_scope_violation"})
        if current.fields.get(self._field_key) != self._expected_value:
            raise ConflictError("the Product text field changed before saving", details={"field": "field_key", "reason": "text_field_conflict"})
        try:
            proposed = product_from_json(request.snapshot.product_json.decode("utf-8"))
        except Exception:
            raise InvalidStateError("the Product text snapshot is invalid", details={"reason": "text_field_snapshot_invalid"}) from None
        fields = dict(current.fields)
        fields[self._field_key] = FieldValue(FieldState.VALUE, value=self._proposed_value)
        _definition(self._product_types, current, self._field_key)
        expected = Product(current.product_id, current.product_key, current.name,
            product_type_key=current.product_type_key, adapter_version=current.adapter_version,
            legacy_key=current.legacy_key, status=current.status, fields=fields,
            styles=current.styles, supplementary_facts=current.supplementary_facts,
            source_description=current.source_description, size_measurements=current.size_measurements)
        if proposed != expected:
            raise ConflictError("Product text update changed fields outside its declared scope", details={"field": "field_key", "reason": "text_field_scope_violation"})


class ProductTextFieldService:
    def __init__(self, *, product_reader: ProductTextFieldReader,
                 revision_metadata: RevisionMetadataRepository,
                 snapshot_repository: RevisionSnapshotRepository,
                 executor_factory: ProductTextFieldExecutorFactory,
                 intent_repository: Any, product_types: ProductTypeRegistry) -> None:
        if not isinstance(product_reader, ProductTextFieldReader):
            raise _invalid("product_reader", "dependency_invalid", "product reader is not configured")
        if not isinstance(revision_metadata, RevisionMetadataRepository):
            raise _invalid("revision_metadata", "dependency_invalid", "revision metadata is not configured")
        if not isinstance(snapshot_repository, RevisionSnapshotRepository):
            raise _invalid("snapshot_repository", "dependency_invalid", "snapshot repository is not configured")
        if not callable(executor_factory) or type(product_types) is not ProductTypeRegistry:
            raise _invalid("dependencies", "dependency_invalid", "Product text dependencies are not configured")
        self._reader, self._metadata, self._snapshots = product_reader, revision_metadata, snapshot_repository
        self._executor_factory, self._intents, self._product_types = executor_factory, intent_repository, product_types

    def update(self, command: ProductTextFieldCommand, context: ExecutionContext) -> ProductTextFieldResult:
        if not isinstance(command, ProductTextFieldCommand):
            raise _invalid("command", "invalid_type", "command must be a ProductTextFieldCommand")
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError("product.write capability is required", details={"reason": "product_write_required"})
        metadata = self._metadata.get(command.expected_revision_id)
        if metadata is None or metadata.product_key != command.product_key:
            raise ConflictError("the expected revision does not belong to this product", details={"field": "expected_revision_id", "reason": "revision_conflict"})
        product = self._reader.get(command.product_key, command.expected_revision_id)
        if not isinstance(product, Product):
            raise NotFoundError("the requested product does not exist", details={"reason": "revision_missing"})
        if product.status is ProductStatus.ARCHIVED:
            raise InvalidStateError("restore the archived product before editing", details={"field": "product_key", "reason": "archived"})
        formal = _formal_value(self._product_types, product, command.field_key, command.value)
        existing = product.fields[command.field_key]
        if not isinstance(existing, FieldValue):
            raise InvalidStateError("the Product text field value is invalid", details={"field": "field_key", "reason": "field_value_invalid"})
        updated_fields = dict(product.fields)
        updated_fields[command.field_key] = FieldValue(FieldState.VALUE, value=formal)
        updated = Product(product.product_id, product.product_key, product.name,
            product_type_key=product.product_type_key, adapter_version=product.adapter_version,
            legacy_key=product.legacy_key, status=product.status, fields=updated_fields,
            styles=product.styles, supplementary_facts=product.supplementary_facts,
            source_description=product.source_description, size_measurements=product.size_measurements)
        idem = context.idempotency_key
        if not idem:
            raise _invalid("idempotency_key", "required", "an idempotency key is required")
        mutation_id = "product-text-field-" + hashlib.sha256(f"{command.product_key}:{command.field_key}:{idem}".encode()).hexdigest()[:32]
        stored = self._intents.get(mutation_id) if hasattr(self._intents, "get") else None
        if stored is not None:
            context = replace(context, request_id=stored.context.request_id)
        revision_id = hashlib.sha256((command.expected_revision_id + ":product-text-field:" + command.field_key + ":" + idem).encode()).hexdigest()
        snapshot = self._snapshots.make_snapshot(updated, revision_id)  # type: ignore[attr-defined]
        request = MutationRequest(mutation_id=mutation_id, operation=PRODUCT_TEXT_FIELD_OPERATION,
            context=context, snapshot=snapshot, revision_number=metadata.revision_number + 1,
            parent_revision_id=command.expected_revision_id, change_reason=command.change_reason,
            restored_from_revision_id=None)
        mutation = self._executor_factory(ProductTextFieldPrecondition(reader=self._reader,
            product_types=self._product_types, expected_revision_id=command.expected_revision_id,
            field_key=command.field_key, expected_value=existing, proposed_value=formal)).execute(request)
        return ProductTextFieldResult(mutation, command.field_key, formal.value)


__all__ = ["PRODUCT_TEXT_FIELD_OPERATION", "ProductTextFieldCommand", "ProductTextFieldResult",
           "ProductTextFieldPrecondition", "ProductTextFieldService"]
