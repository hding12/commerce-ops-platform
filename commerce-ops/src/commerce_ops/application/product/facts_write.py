"""Scoped Product/Style facts mutation service."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from typing import Any, Protocol, runtime_checkable

from core.product_types import FieldType, ProductTypeRegistry, TextConstraint
from core.v2 import (FieldScope, FieldState, FieldValue, FormalText, ItemStatus,
                     Product, ProductStatus, Style, product_from_json)
from core.v2.errors import InvalidArgumentError as CoreInvalidArgumentError

from ..contracts import (Capability, ConflictError, ExecutionContext,
    InvalidStateError, NotFoundError, PermissionDeniedError,
    RevisionMetadataRepository, RevisionSnapshotRepository)
from ..mutation.contracts import MutationRequest, MutationResult
from ..mutation.executor import MutationExecutor, MutationPreconditionChecker
from ..contracts._tokens import clean_free_text, clean_required_token
from ..contracts.errors import InvalidArgumentError


@dataclass(frozen=True, slots=True, repr=False)
class ProductFactsWriteCommand:
    product_key: str
    expected_revision_id: str
    target: str
    style_id: str | None
    key: str
    value: str
    change_reason: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "product_key", clean_required_token(self.product_key, field="product_key"))
        object.__setattr__(self, "expected_revision_id", clean_required_token(self.expected_revision_id, field="expected_revision_id"))
        object.__setattr__(self, "key", clean_required_token(self.key, field="key"))
        if self.target not in ("product", "style"):
            raise InvalidArgumentError("target must be product or style", details={"field": "target", "reason": "invalid_value"})
        if self.target == "style":
            object.__setattr__(self, "style_id", clean_required_token(self.style_id, field="style_id"))
        elif self.style_id is not None:
            raise InvalidArgumentError("style_id is only valid for Style facts", details={"field": "style_id", "reason": "unexpected"})
        if not isinstance(self.value, str):
            raise InvalidArgumentError("value must be text", details={"field": "value", "reason": "invalid_type"})
        reason = clean_free_text(self.change_reason, field="change_reason")
        if reason is None:
            raise InvalidArgumentError("change_reason is required", details={"field": "change_reason", "reason": "required"})
        object.__setattr__(self, "change_reason", reason)

    def __repr__(self) -> str:
        return "ProductFactsWriteCommand(<redacted>)"


PRODUCT_FACTS_WRITE_OPERATION = "product.facts.write"


@dataclass(frozen=True, slots=True, repr=False)
class ProductFactsWriteResult:
    mutation: MutationResult
    target: str
    key: str
    value: str

    def to_public(self) -> dict[str, object]:
        return {"revision_id": self.mutation.revision_id, "target": self.target,
                "key": self.key, "value": self.value, "replayed": self.mutation.replayed}

    def __repr__(self) -> str:
        return "ProductFactsWriteResult(<redacted>)"


@runtime_checkable
class _Reader(Protocol):
    def get(self, product_key: str, revision_id: str) -> Product | None: ...


@runtime_checkable
class _ExecutorFactory(Protocol):
    def __call__(self, precondition_checker: MutationPreconditionChecker) -> MutationExecutor: ...


def _field(product_types: ProductTypeRegistry, product: Product, key: str, scope: FieldScope):
    from ..intake.generic_adapter import GENERIC_FACT_PRIMARY_FIELDS
    if key not in {row[0] for row in GENERIC_FACT_PRIMARY_FIELDS}:
        raise InvalidArgumentError("the requested fact key is not supported", details={"field": "key", "reason": "field_not_registered"})
    definition = product_types.get(product.product_type_key, product.adapter_version)
    if definition is None:
        raise InvalidStateError("the product type definition is unavailable", details={"reason": "product_type_definition_missing"})
    entries = [entry for entry in definition.fields if entry.field_key == key]
    if len(entries) != 1:
        raise InvalidArgumentError("the requested fact key is not registered", details={"field": "key", "reason": "field_not_registered"})
    entry = entries[0]
    policy = next((policy for policy in entry.scope_policies if policy.scope is scope), None)
    if entry.field_type is not FieldType.TEXT or type(entry.constraints) is not TextConstraint or policy is None:
        raise InvalidArgumentError("the fact is not a TEXT field in the requested scope", details={"field": "key", "reason": "field_scope_mismatch"})
    return entry


def _text(product_types: ProductTypeRegistry, product: Product, key: str, scope: FieldScope, value: object) -> FormalText:
    entry = _field(product_types, product, key, scope)
    if not isinstance(value, str):
        raise InvalidArgumentError("value must be text", details={"field": "value", "reason": "invalid_type"})
    try:
        text = FormalText(value)
    except CoreInvalidArgumentError as exc:
        raise InvalidArgumentError("value is not valid es-CL text", details={"field": "value", "reason": exc.details.get("reason", "invalid_value")}) from None
    if len(text.value) > entry.constraints.max_length:
        raise InvalidArgumentError("value exceeds registered text limit", details={"field": "value", "reason": "text_too_long"})
    return text


class ProductFactsWritePrecondition:
    def __init__(self, *, reader, product_types, command, previous, proposed):
        self.reader, self.product_types, self.command = reader, product_types, command
        self.previous, self.proposed = previous, proposed

    def check(self, request: MutationRequest, latest) -> None:
        c = self.command
        if request.operation != PRODUCT_FACTS_WRITE_OPERATION or latest is None or latest.revision_id != c.expected_revision_id:
            raise ConflictError("the Product revision changed before saving", details={"field": "expected_revision_id", "reason": "revision_conflict"})
        current = self.reader.get(c.product_key, c.expected_revision_id)
        if not isinstance(current, Product) or current.status is ProductStatus.ARCHIVED:
            raise InvalidStateError("the product is unavailable for editing", details={"reason": "archived" if isinstance(current, Product) else "revision_missing"})
        if request.snapshot.media_manifest_sha256 != latest.media_manifest_sha256:
            raise ConflictError("fact update changed media", details={"reason": "facts_scope_violation"})
        try:
            proposed = product_from_json(request.snapshot.product_json.decode("utf-8"))
        except Exception:
            raise InvalidStateError("the Product facts snapshot is invalid", details={"reason": "facts_snapshot_invalid"}) from None
        _text(self.product_types, current, c.key, FieldScope.PRODUCT if c.target == "product" else FieldScope.STYLE, self.proposed.value)
        fields = dict(current.fields)
        styles = current.styles
        if c.target == "product":
            if current.fields.get(c.key) != self.previous:
                raise ConflictError("fact changed before saving", details={"reason": "facts_conflict"})
            fields[c.key] = FieldValue(FieldState.VALUE, value=self.proposed)
        else:
            old_style = next((s for s in current.styles if s.style_id == c.style_id), None)
            if old_style is None or old_style.status is ItemStatus.ARCHIVED or old_style.fields.get(c.key) != self.previous:
                raise ConflictError("Style fact changed before saving", details={"reason": "facts_conflict"})
            replacement = Style(old_style.style_id, old_style.style_key, name=old_style.name, status=old_style.status,
                fields={**old_style.fields, c.key: FieldValue(FieldState.VALUE, value=self.proposed)},
                variants=old_style.variants, shared_detail_media=old_style.shared_detail_media)
            styles = tuple(replacement if s.style_id == c.style_id else s for s in current.styles)
        expected = Product(current.product_id, current.product_key, current.name, product_type_key=current.product_type_key,
            adapter_version=current.adapter_version, legacy_key=current.legacy_key, status=current.status, fields=fields,
            styles=styles, supplementary_facts=current.supplementary_facts, source_description=current.source_description,
            size_measurements=current.size_measurements)
        if proposed != expected:
            raise ConflictError("fact update changed data outside its declared scope", details={"reason": "facts_scope_violation"})


class ProductFactsWriteService:
    def __init__(self, *, product_reader, revision_metadata, snapshot_repository, executor_factory, intent_repository, product_types):
        if not isinstance(product_reader, _Reader) or not isinstance(revision_metadata, RevisionMetadataRepository) or not isinstance(snapshot_repository, RevisionSnapshotRepository) or not callable(executor_factory) or type(product_types) is not ProductTypeRegistry:
            raise InvalidArgumentError("Product facts dependencies are not configured", details={"reason": "dependency_invalid"})
        self.reader, self.metadata, self.snapshots = product_reader, revision_metadata, snapshot_repository
        self.executor_factory, self.intents, self.product_types = executor_factory, intent_repository, product_types

    def update(self, command: ProductFactsWriteCommand, context: ExecutionContext) -> ProductFactsWriteResult:
        if not isinstance(command, ProductFactsWriteCommand):
            raise InvalidArgumentError("command must be ProductFactsWriteCommand", details={"field": "command", "reason": "invalid_type"})
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError("product.write capability is required", details={"reason": "product_write_required"})
        metadata = self.metadata.get(command.expected_revision_id)
        if metadata is None or metadata.product_key != command.product_key:
            raise ConflictError("the expected revision does not belong to this product", details={"reason": "revision_conflict"})
        product = self.reader.get(command.product_key, command.expected_revision_id)
        if not isinstance(product, Product):
            raise NotFoundError("the requested product does not exist", details={"reason": "revision_missing"})
        if product.status is ProductStatus.ARCHIVED:
            raise InvalidStateError("restore the archived product before editing", details={"reason": "archived"})
        scope = FieldScope.PRODUCT if command.target == "product" else FieldScope.STYLE
        entity = product if scope is FieldScope.PRODUCT else next((s for s in product.styles if s.style_id == command.style_id), None)
        if entity is None or (scope is FieldScope.STYLE and entity.status is ItemStatus.ARCHIVED):
            raise NotFoundError("the requested Style does not exist", details={"reason": "style_missing"})
        value = _text(self.product_types, product, command.key, scope, command.value)
        old = entity.fields.get(command.key)
        if old is not None and not isinstance(old, FieldValue):
            raise InvalidStateError("the fact value is invalid", details={"reason": "field_value_invalid"})
        fields = dict(entity.fields)
        fields[command.key] = FieldValue(FieldState.VALUE, value=value)
        if scope is FieldScope.PRODUCT:
            updated = Product(product.product_id, product.product_key, product.name, product_type_key=product.product_type_key,
                adapter_version=product.adapter_version, legacy_key=product.legacy_key, status=product.status, fields=fields,
                styles=product.styles, supplementary_facts=product.supplementary_facts, source_description=product.source_description,
                size_measurements=product.size_measurements)
        else:
            style = entity
            new_style = Style(style.style_id, style.style_key, name=style.name, status=style.status, fields=fields,
                variants=style.variants, shared_detail_media=style.shared_detail_media)
            updated = Product(product.product_id, product.product_key, product.name, product_type_key=product.product_type_key,
                adapter_version=product.adapter_version, legacy_key=product.legacy_key, status=product.status, fields=product.fields,
                styles=tuple(new_style if s.style_id == style.style_id else s for s in product.styles),
                supplementary_facts=product.supplementary_facts, source_description=product.source_description,
                size_measurements=product.size_measurements)
        idem = context.idempotency_key
        if not idem:
            raise InvalidArgumentError("idempotency key is required", details={"field": "idempotency_key", "reason": "required"})
        suffix = f"{command.product_key}:{command.target}:{command.style_id or ''}:{command.key}:{idem}"
        mutation_id = "product-facts-" + hashlib.sha256(suffix.encode()).hexdigest()[:32]
        stored = self.intents.get(mutation_id) if hasattr(self.intents, "get") else None
        if stored is not None:
            context = replace(context, request_id=stored.context.request_id)
        revision_id = hashlib.sha256((command.expected_revision_id + ":facts:" + suffix).encode()).hexdigest()
        snapshot = self.snapshots.make_snapshot(updated, revision_id)
        request = MutationRequest(mutation_id=mutation_id, operation=PRODUCT_FACTS_WRITE_OPERATION, context=context,
            snapshot=snapshot, revision_number=metadata.revision_number + 1, parent_revision_id=command.expected_revision_id,
            change_reason=command.change_reason, restored_from_revision_id=None)
        mutation = self.executor_factory(ProductFactsWritePrecondition(reader=self.reader, product_types=self.product_types,
            command=command, previous=old, proposed=value)).execute(request)
        return ProductFactsWriteResult(mutation, command.target, command.key, value.value)


__all__ = ["ProductFactsWriteCommand", "ProductFactsWriteService", "ProductFactsWriteResult", "ProductFactsWritePrecondition", "PRODUCT_FACTS_WRITE_OPERATION"]
