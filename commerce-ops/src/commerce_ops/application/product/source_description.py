"""Product source-description use case.

The field is an internal, multilingual source note.  Reads are served from the
active Product Revision and edits create a normal immutable Revision through the
shared ``MutationExecutor``.  This module deliberately has no AI or channel
imports, so the note cannot accidentally become prompt or payload content.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from typing import Any, Protocol, runtime_checkable

from core.v2 import Product, product_from_json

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

SOURCE_DESCRIPTION_OPERATION = "product.source-description.update"
SOURCE_DESCRIPTION_MAX = 200_000


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _clean_source_description(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid("source_description", "invalid_type", "source_description must be a string or null")
    value = value.strip()
    if not value:
        return None
    if len(value) > SOURCE_DESCRIPTION_MAX:
        raise _invalid("source_description", "too_long", "source_description is too long")
    if any((ord(char) < 0x20 or ord(char) == 0x7F) and char not in "\t\n\r" for char in value):
        raise _invalid("source_description", "control_characters", "source_description contains invalid control characters")
    return value


@dataclass(frozen=True, slots=True, repr=False)
class SourceDescriptionCommand:
    product_key: str
    expected_revision_id: str
    source_description: str | None
    change_reason: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "product_key", clean_required_token(self.product_key, field="product_key"))
        object.__setattr__(self, "expected_revision_id", clean_required_token(self.expected_revision_id, field="expected_revision_id"))
        object.__setattr__(self, "source_description", _clean_source_description(self.source_description))
        try:
            reason = clean_free_text(self.change_reason, field="change_reason")
        except InvalidArgumentError:
            raise
        if reason is None:
            raise _invalid("change_reason", "required", "change_reason is required")
        object.__setattr__(self, "change_reason", reason)

    def __repr__(self) -> str:
        return "SourceDescriptionCommand(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class SourceDescriptionView:
    product_key: str
    revision_id: str
    source_description: str | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "product_key", clean_required_token(self.product_key, field="product_key"))
        object.__setattr__(self, "revision_id", clean_required_token(self.revision_id, field="revision_id"))
        object.__setattr__(self, "source_description", _clean_source_description(self.source_description))

    def to_public(self) -> dict[str, object]:
        return {
            "revision_id": self.revision_id,
            "source_description": self.source_description,
        }

    def __repr__(self) -> str:
        return "SourceDescriptionView(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class SourceDescriptionResult:
    mutation: MutationResult
    source_description: str | None

    def to_public(self) -> dict[str, object]:
        return {
            "revision_id": self.mutation.revision_id,
            "source_description": self.source_description,
            "replayed": self.mutation.replayed,
        }

    def __repr__(self) -> str:
        return "SourceDescriptionResult(<redacted>)"


@runtime_checkable
class ProductSourceDescriptionReader(Protocol):
    def get(self, product_key: str, revision_id: str) -> Product | None: ...


@runtime_checkable
class SourceDescriptionExecutorFactory(Protocol):
    def __call__(self, precondition_checker: MutationPreconditionChecker) -> MutationExecutor: ...


class SourceDescriptionPrecondition:
    """Locked precondition: only the expected Product revision may be edited."""

    def __init__(self, *, reader: ProductSourceDescriptionReader, expected_revision_id: str,
                 expected_value: str | None) -> None:
        self._reader = reader
        self._expected_revision_id = expected_revision_id
        self._expected_value = expected_value

    def check(self, request: MutationRequest, latest: RevisionMetadata | None) -> None:
        if request.operation != SOURCE_DESCRIPTION_OPERATION:
            raise ConflictError("the source description mutation operation is invalid",
                                details={"field": "operation", "reason": "source_description_scope_violation"})
        if latest is None or latest.revision_id != self._expected_revision_id:
            raise ConflictError("the product revision changed before saving the source description",
                                details={"field": "expected_revision_id", "reason": "revision_conflict"})
        product = self._reader.get(request.snapshot.product_key, self._expected_revision_id)
        if not isinstance(product, Product):
            raise NotFoundError("the requested product does not exist", details={"reason": "product_missing"})
        if request.snapshot.product_key != product.product_key:
            raise ConflictError("the source description snapshot targets another product",
                                details={"field": "product_key", "reason": "source_description_scope_violation"})
        if request.snapshot.media_manifest_sha256 != latest.media_manifest_sha256:
            raise ConflictError("the source description snapshot changed media",
                                details={"field": "media_manifest", "reason": "source_description_scope_violation"})
        if product.source_description != self._expected_value:
            raise ConflictError("the source description changed before saving",
                                details={"field": "source_description", "reason": "source_description_conflict"})
        # The generic executor protects the revision chain, but this use case
        # also freezes the mutation's exact scope: decode the proposed Product
        # while holding the write lock and require it to equal the current
        # Product with only source_description replaced.  This prevents a
        # forged caller or accidental future caller from changing Style,
        # Variant, SKU, media, or any other Product fact through this endpoint.
        try:
            proposed = product_from_json(request.snapshot.product_json.decode("utf-8"))
        except Exception:
            raise InvalidStateError("the source description snapshot is invalid",
                                    details={"reason": "source_description_snapshot_invalid"}) from None
        expected = Product(
            product.product_id, product.product_key, product.name,
            product_type_key=product.product_type_key,
            adapter_version=product.adapter_version,
            legacy_key=product.legacy_key, status=product.status,
            fields=product.fields, styles=product.styles,
            supplementary_facts=product.supplementary_facts,
            source_description=proposed.source_description,
            size_measurements=product.size_measurements,
        )
        if proposed != expected:
            raise ConflictError("source description update changed product facts",
                                details={"field": "source_description", "reason": "source_description_scope_violation"})


class SourceDescriptionService:
    def __init__(self, *, product_reader: ProductSourceDescriptionReader,
                 revision_metadata: RevisionMetadataRepository,
                 snapshot_repository: RevisionSnapshotRepository,
                 executor_factory: SourceDescriptionExecutorFactory,
                 intent_repository: Any) -> None:
        if not isinstance(product_reader, ProductSourceDescriptionReader):
            raise _invalid("product_reader", "dependency_invalid", "product_reader is not configured")
        if not isinstance(revision_metadata, RevisionMetadataRepository):
            raise _invalid("revision_metadata", "dependency_invalid", "revision_metadata is not configured")
        if not isinstance(snapshot_repository, RevisionSnapshotRepository):
            raise _invalid("snapshot_repository", "dependency_invalid", "snapshot_repository is not configured")
        if not callable(executor_factory):
            raise _invalid("executor_factory", "dependency_invalid", "executor_factory is not configured")
        self._reader = product_reader
        self._metadata = revision_metadata
        self._snapshots = snapshot_repository
        self._executor_factory = executor_factory
        self._intents = intent_repository

    @staticmethod
    def _require_read(context: ExecutionContext) -> None:
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.READ):
            raise PermissionDeniedError("read capability is required", details={"reason": "read_required"})

    def get(self, product_key: str, context: ExecutionContext) -> SourceDescriptionView:
        self._require_read(context)
        key = clean_required_token(product_key, field="product_key")
        metadata = self._metadata.latest(key)
        if metadata is None:
            raise NotFoundError("the requested product does not exist", details={"reason": "product_missing"})
        product = self._reader.get(key, metadata.revision_id)
        if not isinstance(product, Product):
            raise NotFoundError("the requested product does not exist", details={"reason": "revision_missing"})
        return SourceDescriptionView(key, metadata.revision_id, product.source_description)

    def update(self, command: SourceDescriptionCommand, context: ExecutionContext) -> SourceDescriptionResult:
        _, updated, request, checker, factory = self.prepare_edit(command, context)
        result = factory(checker).execute(request)
        return SourceDescriptionResult(result, updated.source_description)

    def prepare_edit(self, command, context):
        if not isinstance(command, SourceDescriptionCommand):
            raise _invalid("command", "invalid_type", "command must be a SourceDescriptionCommand")
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError("product.write capability is required", details={"reason": "product_write_required"})
        metadata = self._metadata.get(command.expected_revision_id)
        if metadata is None or metadata.product_key != command.product_key:
            raise ConflictError("the expected revision does not belong to this product",
                                details={"field": "expected_revision_id", "reason": "revision_conflict"})
        product = self._reader.get(command.product_key, command.expected_revision_id)
        if not isinstance(product, Product):
            raise NotFoundError("the requested product does not exist", details={"reason": "revision_missing"})
        updated = Product(product.product_id, product.product_key, product.name,
                          product_type_key=product.product_type_key,
                          adapter_version=product.adapter_version,
                          legacy_key=product.legacy_key, status=product.status,
                          fields=product.fields, styles=product.styles,
                          supplementary_facts=product.supplementary_facts,
                          source_description=command.source_description,
                          size_measurements=product.size_measurements)
        idem = context.idempotency_key
        if not idem:
            raise _invalid("idempotency_key", "required", "an idempotency key is required")
        mutation_id = "source-description-" + hashlib.sha256(
            f"{command.product_key}:{idem}".encode("utf-8")).hexdigest()[:32]
        stored = self._intents.get(mutation_id) if hasattr(self._intents, "get") else None
        if stored is not None:
            context = replace(context, request_id=stored.context.request_id)
        revision_id = hashlib.sha256(
            (command.expected_revision_id + ":source-description:" + idem).encode("utf-8")
        ).hexdigest()
        snapshot = self._snapshots.make_snapshot(updated, revision_id)  # type: ignore[attr-defined]
        request = MutationRequest(
            mutation_id=mutation_id, operation=SOURCE_DESCRIPTION_OPERATION,
            context=context, snapshot=snapshot,
            revision_number=metadata.revision_number + 1,
            parent_revision_id=command.expected_revision_id,
            change_reason=command.change_reason,
            restored_from_revision_id=None,
        )
        checker = SourceDescriptionPrecondition(reader=self._reader, expected_revision_id=command.expected_revision_id,
                                                expected_value=product.source_description)
        return product, updated, request, checker, self._executor_factory


__all__ = [
    "SOURCE_DESCRIPTION_OPERATION", "SourceDescriptionCommand",
    "SourceDescriptionView", "SourceDescriptionResult",
    "SourceDescriptionPrecondition", "SourceDescriptionService",
]
