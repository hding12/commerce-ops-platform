"""受控 Product 管理：编辑、归档、恢复与重新启用。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from typing import Any, Callable, Protocol, runtime_checkable

from core.product_types import (
    FieldType,
    ProductMediaEvidence,
    ProductTypeRegistry,
    ProductValidator,
    TextConstraint,
)
from core.v2 import (
    FieldScope,
    FieldState,
    FieldValue,
    FormalText,
    Product,
    ProductStatus,
    product_from_json,
)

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

PRODUCT_MANAGEMENT_OPERATION = "product.management.update"
_UNSET = object()


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


@dataclass(frozen=True, slots=True, repr=False)
class ProductManagementCommand:
    product_key: str
    expected_revision_id: str
    action: str
    change_reason: str
    name: str | None = None
    description: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "product_key", clean_required_token(self.product_key, field="product_key"))
        object.__setattr__(self, "expected_revision_id", clean_required_token(self.expected_revision_id, field="expected_revision_id"))
        if not isinstance(self.action, str):
            raise _invalid("action", "invalid_type", "action must be text")
        if self.action not in {"archive", "restore", "resume", "edit"}:
            raise _invalid("action", "unsupported", "the product management action is not supported")
        reason = clean_free_text(self.change_reason, field="change_reason")
        if reason is None:
            raise _invalid("change_reason", "required", "change_reason is required")
        object.__setattr__(self, "change_reason", reason)
        if self.action == "edit":
            if self.name is None and self.description is None:
                raise _invalid("edit", "empty", "at least one editable field is required")
            if self.name is not None:
                if not isinstance(self.name, str):
                    raise _invalid("name", "invalid_type", "name must be text")
                try:
                    object.__setattr__(self, "name", FormalText(self.name).value)
                except InvalidArgumentError as exc:
                    raise _invalid("name", "invalid_value", "name must be valid es-CL text") from exc
            if self.description is not None:
                if not isinstance(self.description, str):
                    raise _invalid("description", "invalid_type", "description must be text")
                try:
                    object.__setattr__(self, "description", FormalText(self.description).value)
                except InvalidArgumentError as exc:
                    raise _invalid("description", "invalid_value", "description must be valid es-CL text") from exc
        elif self.name is not None or self.description is not None:
            raise _invalid("edit", "fields_not_allowed", "editable fields are only accepted for edit")

    def __repr__(self) -> str:
        return "ProductManagementCommand(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class ProductManagementView:
    product_key: str
    revision_id: str
    status: str
    name: str
    description: str | None
    editable_fields: tuple[str, ...]
    actions: tuple[str, ...]
    blockers: tuple[dict[str, str], ...]

    def to_public(self) -> dict[str, object]:
        return {
            "product_key": self.product_key,
            "revision_id": self.revision_id,
            "status": self.status,
            "name": self.name,
            "description": self.description,
            "editable_fields": list(self.editable_fields),
            "actions": list(self.actions),
            "blockers": [dict(item) for item in self.blockers],
        }

    def __repr__(self) -> str:
        return "ProductManagementView(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class ProductManagementResult:
    mutation: MutationResult
    product_key: str
    status: str
    name: str
    description: str | None

    def to_public(self) -> dict[str, object]:
        return {
            "product_key": self.product_key,
            "revision_id": self.mutation.revision_id,
            "status": self.status,
            "name": self.name,
            "description": self.description,
            "replayed": self.mutation.replayed,
        }

    def __repr__(self) -> str:
        return "ProductManagementResult(<redacted>)"


@runtime_checkable
class ProductManagementReader(Protocol):
    def get(self, product_key: str, revision_id: str) -> Product | None: ...


@runtime_checkable
class ProductManagementExecutorFactory(Protocol):
    def __call__(self, precondition_checker: MutationPreconditionChecker) -> MutationExecutor: ...


@runtime_checkable
class ProductReferenceReader(Protocol):
    def list_accounts(self) -> object: ...
    def list_plans_for_account(self, channel_account_key: str) -> object: ...
    def list_listings_for_account(self, channel_account_key: str) -> object: ...


@runtime_checkable
class ProductManagementReferenceQuery(Protocol):
    """Narrow read port for product scoped channel history references."""

    def list_product_references(self, product_key: str) -> object: ...


@runtime_checkable
class ProductAllocationReader(Protocol):
    def get_allocations(self, internal_sku: str) -> object: ...


@runtime_checkable
class ProductSkuAllocationReader(Protocol):
    def get_product_allocation(self, product_key: str) -> object: ...


@runtime_checkable
class ProductMediaEvidenceFactory(Protocol):
    def __call__(self, product: Product) -> ProductMediaEvidence: ...


def _description(product: Product) -> str | None:
    value = product.fields.get("descripcion_factual")
    if not isinstance(value, FieldValue) or value.state is not FieldState.VALUE:
        return None
    return value.value.value if isinstance(value.value, FormalText) else None


def _replace_product(
    product: Product,
    *,
    status: ProductStatus | None = None,
    name: str | None = None,
    descripcion_factual: str | None | object = _UNSET,
) -> Product:
    fields = dict(product.fields)
    if descripcion_factual is not _UNSET:
        if descripcion_factual is None or descripcion_factual == "":
            fields["descripcion_factual"] = FieldValue(FieldState.UNSET)
        else:
            fields["descripcion_factual"] = FieldValue(FieldState.VALUE, value=FormalText(descripcion_factual))
    return Product(
        product.product_id,
        product.product_key,
        name if name is not None else product.name,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version,
        legacy_key=product.legacy_key,
        status=status if status is not None else product.status,
        fields=fields,
        styles=product.styles,
        supplementary_facts=product.supplementary_facts,
        source_description=product.source_description,
        size_measurements=product.size_measurements,
    )


def _description_field(product: Product, product_types: ProductTypeRegistry) -> Any | None:
    definition = product_types.get(product.product_type_key, product.adapter_version)
    if definition is None:
        return None
    return next(
        (
            field
            for field in definition.fields
            if field.field_key == "descripcion_factual"
            and field.field_type is FieldType.TEXT
            and isinstance(field.constraints, TextConstraint)
            and any(policy.scope is FieldScope.PRODUCT for policy in field.scope_policies)
        ),
        None,
    )


def _has_description_field(product: Product, product_types: ProductTypeRegistry) -> bool:
    return _description_field(product, product_types) is not None


class ProductManagementPrecondition:
    """持锁复核当前 revision、变更范围与归档/重新启用前置。"""

    def __init__(
        self,
        *,
        reader: ProductManagementReader,
        expected_revision_id: str,
        action: str,
        product_types: ProductTypeRegistry,
        media_evidence: ProductMediaEvidenceFactory,
        reference_blockers: Callable[[Product], tuple[dict[str, str], ...]],
    ) -> None:
        self._reader = reader
        self._revision_id = expected_revision_id
        self._action = action
        self._product_types = product_types
        self._media_evidence = media_evidence
        self._reference_blockers = reference_blockers

    def check(self, request: MutationRequest, latest: RevisionMetadata | None) -> None:
        if request.operation != PRODUCT_MANAGEMENT_OPERATION:
            raise ConflictError("the product management operation is invalid", details={"reason": "operation_scope_violation"})
        if latest is None or latest.revision_id != self._revision_id:
            raise ConflictError("the product revision changed before saving", details={"field": "expected_revision_id", "reason": "revision_conflict"})
        current = self._reader.get(latest.product_key, self._revision_id)
        if not isinstance(current, Product) or current.product_key != request.snapshot.product_key:
            raise NotFoundError("the requested product does not exist", details={"reason": "product_missing"})
        if request.snapshot.media_manifest_sha256 != latest.media_manifest_sha256:
            raise ConflictError("the product management snapshot changed media", details={"reason": "management_scope_violation"})
        try:
            proposed = product_from_json(request.snapshot.product_json.decode("utf-8"))
        except Exception:
            raise InvalidStateError("the product management snapshot is invalid", details={"reason": "management_snapshot_invalid"}) from None
        if proposed.product_key != current.product_key or proposed.product_id != current.product_id:
            raise ConflictError("the product management snapshot targets another product", details={"reason": "management_scope_violation"})
        if self._action == "archive":
            expected = _replace_product(current, status=proposed.status)
            if proposed.status not in (ProductStatus.ARCHIVED,):
                raise ConflictError("archive mutation has an invalid status", details={"reason": "management_scope_violation"})
            if current.status not in (ProductStatus.ACTIVE, ProductStatus.STOPPED):
                raise InvalidStateError("only active or stopped products can be archived", details={"field": "status", "reason": "archive_status_not_allowed"})
            blockers = self._reference_blockers(current)
            if blockers:
                raise InvalidStateError("the product still has channel references or allocation exposure", details={"field": "product_key", "reason": "product_references_present"})
            if proposed != expected:
                raise ConflictError("archive mutation changed product facts", details={"reason": "management_scope_violation"})
        elif self._action == "restore":
            expected = _replace_product(current, status=ProductStatus.STOPPED)
            if current.status is not ProductStatus.ARCHIVED or proposed != expected:
                raise InvalidStateError("only archived products can be restored without resuming", details={"field": "status", "reason": "restore_status_not_allowed"})
        elif self._action == "resume":
            expected = _replace_product(current, status=ProductStatus.ACTIVE)
            if current.status is not ProductStatus.STOPPED or proposed != expected:
                raise InvalidStateError("only stopped products can be resumed", details={"field": "status", "reason": "resume_status_not_allowed"})
            self._validate_resume(proposed)
        elif self._action == "edit":
            if current.status is ProductStatus.ARCHIVED:
                raise InvalidStateError("restore the archived product before editing", details={"field": "status", "reason": "archived"})
            if (
                proposed.product_type_key != current.product_type_key
                or proposed.adapter_version != current.adapter_version
                or proposed.legacy_key != current.legacy_key
            ):
                raise ConflictError("product edit changed protected identity fields", details={"reason": "management_scope_violation"})
            # The command is the only source of allowed edits; compare with a
            # safe product reconstructed from current state below in service.
            if (proposed.status is not current.status or proposed.styles != current.styles
                    or proposed.source_description != current.source_description
                    or proposed.supplementary_facts != current.supplementary_facts
                    or proposed.size_measurements != current.size_measurements):
                raise ConflictError("product edit changed protected product facts", details={"reason": "management_scope_violation"})
            if set(proposed.fields) != set(current.fields) and not (set(proposed.fields) - set(current.fields) == {"descripcion_factual"}):
                raise ConflictError("product edit changed protected fields", details={"reason": "management_scope_violation"})
            for key in set(current.fields) | set(proposed.fields):
                if key != "descripcion_factual" and proposed.fields.get(key) != current.fields.get(key):
                    raise ConflictError("product edit changed a protected field", details={"field": key, "reason": "management_scope_violation"})
            if not _has_description_field(current, self._product_types):
                if proposed.fields.get("descripcion_factual") != current.fields.get("descripcion_factual"):
                    raise InvalidArgumentError("descripcion_factual is not an editable field for this product type", details={"field": "descripcion_factual", "reason": "field_not_registered"})
            elif proposed.fields.get("descripcion_factual") != current.fields.get("descripcion_factual"):
                field_definition = _description_field(current, self._product_types)
                changed = proposed.fields.get("descripcion_factual")
                if field_definition is None or not isinstance(field_definition.constraints, TextConstraint):
                    raise InvalidStateError("the description field constraint is unavailable", details={"field": "descripcion_factual", "reason": "field_constraint_unavailable"})
                if not isinstance(changed, FieldValue) or changed.state is not FieldState.VALUE:
                    raise InvalidArgumentError("description must be a registered text value", details={"field": "description", "reason": "invalid_state"})
                value = changed.value
                if not isinstance(value, FormalText) or len(value.value) > field_definition.constraints.max_length:
                    raise InvalidArgumentError("description exceeds the registered text limit", details={"field": "description", "reason": "max_length"})
            if proposed.name == current.name and proposed.fields == current.fields:
                raise InvalidArgumentError("the edit does not change any field", details={"reason": "no_changes"})
        else:  # pragma: no cover - guarded by command parser
            raise InvalidArgumentError("the product management action is not supported", details={"field": "action", "reason": "unsupported"})

    def _validate_resume(self, product: Product) -> None:
        definition = self._product_types.get(product.product_type_key, product.adapter_version)
        if definition is None:
            raise InvalidStateError("the product type definition is unavailable", details={"field": "product_type_key", "reason": "product_type_definition_missing"})
        result = ProductValidator().validate(product, definition, self._media_evidence(product))
        if not result.ok:
            codes = tuple(sorted({issue.code for issue in result.issues}))
            raise InvalidStateError("the product does not satisfy active validation requirements", details={"field": "product", "reason": "resume_validation_failed", "issue_codes": codes})


class ProductManagementService:
    def __init__(
        self,
        *,
        product_reader: ProductManagementReader,
        revision_metadata: RevisionMetadataRepository,
        snapshot_repository: RevisionSnapshotRepository,
        executor_factory: ProductManagementExecutorFactory,
        intent_repository: Any,
        product_types: ProductTypeRegistry,
        reference_reader: ProductReferenceReader,
        allocation_reader: ProductAllocationReader,
        sku_allocation_reader: ProductSkuAllocationReader,
        media_evidence_factory: ProductMediaEvidenceFactory,
        binding_archive_proof: Callable[[str], dict[str, object] | None] | None = None,
        binding_target: Callable[[str], str] | None = None,
        product_reference_query: ProductManagementReferenceQuery | None = None,
    ) -> None:
        if not isinstance(product_reader, ProductManagementReader):
            raise _invalid("product_reader", "dependency_invalid", "product reader is invalid")
        if not isinstance(revision_metadata, RevisionMetadataRepository):
            raise _invalid("revision_metadata", "dependency_invalid", "revision metadata is invalid")
        if not isinstance(snapshot_repository, RevisionSnapshotRepository):
            raise _invalid("snapshot_repository", "dependency_invalid", "snapshot repository is invalid")
        if not callable(executor_factory):
            raise _invalid("executor_factory", "dependency_invalid", "executor factory is invalid")
        if type(product_types) is not ProductTypeRegistry:
            raise _invalid("product_types", "dependency_invalid", "product type registry is invalid")
        if product_reference_query is not None and not isinstance(product_reference_query, ProductManagementReferenceQuery):
            raise _invalid("product_reference_query", "dependency_invalid", "product reference query is invalid")
        self._reader = product_reader
        self._metadata = revision_metadata
        self._snapshots = snapshot_repository
        self._executor_factory = executor_factory
        self._intents = intent_repository
        self._product_types = product_types
        self._references = reference_reader
        self._allocations = allocation_reader
        self._sku_allocations = sku_allocation_reader
        self._media_evidence = media_evidence_factory
        self._binding_target = binding_target
        self._binding_archive_proof = binding_archive_proof
        self._product_reference_query = product_reference_query

    @staticmethod
    def _require_read(context: ExecutionContext) -> None:
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.READ):
            raise PermissionDeniedError("read capability is required", details={"reason": "read_required"})

    def _latest_product(self, product_key: object, context: ExecutionContext) -> tuple[RevisionMetadata, Product]:
        self._require_read(context)
        key = clean_required_token(product_key, field="product_key")
        metadata = self._metadata.latest(key)
        if metadata is None:
            raise NotFoundError("the requested product does not exist", details={"reason": "product_missing"})
        product = self._reader.get(key, metadata.revision_id)
        if not isinstance(product, Product) or product.product_key != key:
            raise NotFoundError("the requested product does not exist", details={"reason": "revision_missing"})
        return metadata, product

    def merged_target(self, product_key: object, context: ExecutionContext) -> str | None:
        _, product = self._latest_product(product_key, context)
        if self._binding_target is None:
            return None
        target = self._binding_target(product.product_key)
        if not isinstance(target, str) or not target:
            raise InvalidStateError("merged product target is unavailable", details={"reason": "binding_target_invalid"})
        return None if target == product.product_key else clean_required_token(target, field="target_product_key")

    def _reference_blockers(self, product: Product) -> tuple[dict[str, str], ...]:
        blockers: list[dict[str, str]] = []
        proof = self._binding_archive_proof(product.product_key) if self._binding_archive_proof else None
        covered_plans: set[str] = set()
        covered_listings: set[str] = set()
        if proof is not None:
            if (not isinstance(proof, dict) or proof.get("product_key") != product.product_key
                    or not isinstance(proof.get("target_product_key"), str)
                    or not proof["target_product_key"] or proof["target_product_key"] == product.product_key):
                raise InvalidStateError("binding archive proof is invalid", details={"reason": "binding_archive_proof_invalid"})
            for field in ("covered_plan_ids", "covered_listing_keys"):
                values = proof.get(field)
                if not isinstance(values, (tuple, list)) or not values or any(not isinstance(value, str) or not value for value in values):
                    raise InvalidStateError("binding archive proof is incomplete", details={"reason": "binding_archive_proof_invalid"})
            covered_plans = set(proof["covered_plan_ids"])
            covered_listings = set(proof["covered_listing_keys"])
        from collections.abc import Mapping, Sequence

        if self._product_reference_query is not None:
            references = self._product_reference_query.list_product_references(product.product_key)
            if not isinstance(references, Mapping) or set(references) != {"plans", "listings"}:
                raise InvalidStateError("channel references are unavailable", details={"reason": "reference_store_invalid"})
            for kind, id_field, covered, blocker_code in (
                ("plans", "plan_id", covered_plans, "channel_plan_exists"),
                ("listings", "listing_key", covered_listings, "channel_listing_exists"),
            ):
                rows = references[kind]
                if isinstance(rows, (str, bytes)) or not isinstance(rows, Sequence):
                    raise InvalidStateError("channel references are unavailable", details={"reason": "reference_store_invalid"})
                seen_ids: set[tuple[str, str]] = set()
                for row in rows:
                    if (not isinstance(row, Mapping) or row.get("product_key") != product.product_key
                            or not isinstance(row.get("channel_account_key"), str) or not row["channel_account_key"]
                            or not isinstance(row.get(id_field), str) or not row[id_field]
                            or (row["channel_account_key"], row[id_field]) in seen_ids):
                        raise InvalidStateError("channel references are unavailable", details={"reason": "reference_store_invalid"})
                    seen_ids.add((row["channel_account_key"], row[id_field]))
                    if row[id_field] not in covered:
                        blockers.append({"code": blocker_code, "message": "暂不支持移除有关联渠道历史的商品"})
                        break
        else:
            # Compatibility fallback for older/test reference readers.
            accounts = self._references.list_accounts()
            if isinstance(accounts, (str, bytes)) or not isinstance(accounts, Sequence):
                raise InvalidStateError("channel references are unavailable", details={"reason": "reference_store_invalid"})
            for account in accounts:
                account_key = getattr(account, "channel_account_key", None)
                if not isinstance(account_key, str):
                    raise InvalidStateError("channel references are unavailable", details={"reason": "reference_store_invalid"})
                plans = self._references.list_plans_for_account(account_key)
                listings = self._references.list_listings_for_account(account_key)
                if (isinstance(plans, (str, bytes)) or not isinstance(plans, Sequence)
                        or isinstance(listings, (str, bytes)) or not isinstance(listings, Sequence)):
                    raise InvalidStateError("channel references are unavailable", details={"reason": "reference_store_invalid"})
                if any(getattr(plan, "product_key", None) == product.product_key
                       and getattr(plan, "plan_id", None) not in covered_plans for plan in plans):
                    blockers.append({"code": "channel_plan_exists", "message": "暂不支持移除有关联渠道历史的商品"})
                if any(getattr(listing, "product_key", None) == product.product_key
                       and getattr(listing, "listing_key", None) not in covered_listings for listing in listings):
                    blockers.append({"code": "channel_listing_exists", "message": "暂不支持移除有关联渠道历史的商品"})
        association_reader = getattr(self._references, "list_external_listing_associations_for_product", None)
        if callable(association_reader):
            associations = association_reader(product.product_key)
            if isinstance(associations, (str, bytes)) or not isinstance(associations, Sequence):
                raise InvalidStateError("channel references are unavailable", details={"reason": "reference_store_invalid"})
            if any(not isinstance(row, dict) or row.get("product_key") != product.product_key for row in associations):
                raise InvalidStateError("channel references are unavailable", details={"reason": "reference_store_invalid"})
            if associations:
                blockers.append({"code": "channel_listing_exists", "message": "暂不支持移除有关联渠道历史的商品"})
        allocation = self._sku_allocations.get_product_allocation(product.product_key)
        if (
            allocation is None
            or getattr(allocation, "product_key", None) != product.product_key
            or getattr(allocation, "product_id", None) != product.product_id
        ):
            raise InvalidStateError("product SKU assignments are unavailable", details={"reason": "sku_assignments_unavailable"})
        all_variants = tuple(variant for style in product.styles for variant in style.variants)
        variant_ids = {variant.variant_id for variant in all_variants}
        active_variant_ids = {
            variant.variant_id
            for style in product.styles
            if style.status.value == "active"
            for variant in style.variants
            if variant.status.value == "active"
        }
        assignments = getattr(allocation, "assignments", None)
        if isinstance(assignments, (str, bytes)) or not isinstance(assignments, Sequence) or not assignments:
            raise InvalidStateError("product SKU assignments are unavailable", details={"reason": "sku_assignments_invalid"})
        skus: set[str] = set()
        assigned_variant_ids: set[str] = set()
        for assignment in assignments:
            variant_id = getattr(assignment, "variant_id", None)
            sku = getattr(assignment, "internal_sku", None)
            if (
                getattr(assignment, "product_key", None) != product.product_key
                or not isinstance(variant_id, str)
                or variant_id not in variant_ids
                or not isinstance(sku, str)
                or not sku
                or sku in skus
                or variant_id in assigned_variant_ids
            ):
                raise InvalidStateError("product SKU assignments are inconsistent", details={"reason": "sku_assignments_invalid"})
            skus.add(sku)
            assigned_variant_ids.add(variant_id)
        if not active_variant_ids.issubset(assigned_variant_ids):
            raise InvalidStateError("active product variants are missing SKU assignments", details={"reason": "sku_assignments_incomplete"})
        for sku in skus:
            allocations = self._allocations.get_allocations(sku)
            if isinstance(allocations, (str, bytes)) or not isinstance(allocations, Sequence):
                raise InvalidStateError("channel allocations are unavailable", details={"reason": "allocation_store_invalid"})
            for row in allocations:
                confirmed = getattr(row, "confirmed_quantity", None)
                unknown = getattr(row, "unknown_exposure_quantity", None)
                if type(confirmed) is not int or confirmed < 0 or type(unknown) is not int or unknown < 0:
                    raise InvalidStateError("channel allocation quantities are invalid", details={"reason": "allocation_store_invalid"})
                if confirmed > 0 or unknown > 0:
                    blockers.append({"code": "channel_allocation_exists", "message": "存在已确认或结果未知的渠道库存占用"})
                    break
            if any(item["code"] == "channel_allocation_exists" for item in blockers):
                break
        # Stable deduplication keeps the public view deterministic.
        return tuple({"code": code, "message": message} for code, message in sorted({(item["code"], item["message"]) for item in blockers}))

    def get(self, product_key: object, context: ExecutionContext) -> ProductManagementView:
        metadata, product = self._latest_product(product_key, context)
        blockers = self._reference_blockers(product)
        editable_fields = ("name", "description") if _has_description_field(product, self._product_types) else ("name",)
        can_resume = product.status is ProductStatus.STOPPED
        resume_blockers: tuple[dict[str, str], ...] = ()
        if can_resume:
            try:
                definition = self._product_types.get(product.product_type_key, product.adapter_version)
                if definition is None:
                    raise InvalidStateError("definition unavailable", details={"reason": "product_type_definition_missing"})
                candidate = product.transition_status(ProductStatus.ACTIVE)
                result = ProductValidator().validate(candidate, definition, self._media_evidence(candidate))
                resume_blockers = tuple(
                    {"field": issue.field, "code": issue.code, "message": issue.message}
                    for issue in result.issues
                )
            except Exception:
                resume_blockers = ({"code": "resume_validation_unavailable", "message": "无法确认商品满足启用要求"},)
        actions = {
            "edit": product.status is not ProductStatus.ARCHIVED,
            "archive": product.status in (ProductStatus.ACTIVE, ProductStatus.STOPPED) and not blockers,
            "restore": product.status is ProductStatus.ARCHIVED,
            "resume": can_resume and not resume_blockers,
        }
        return ProductManagementView(
            product_key=product.product_key,
            revision_id=metadata.revision_id,
            status=product.status.value,
            name=product.name.value,
            description=_description(product),
            editable_fields=editable_fields,
            actions=tuple(key for key, enabled in actions.items() if enabled),
            blockers=blockers + resume_blockers,
        )

    def update(self, command: ProductManagementCommand, context: ExecutionContext) -> ProductManagementResult:
        _, updated, request, checker, factory = self.prepare_edit(command, context)
        mutation = factory(checker).execute(request)
        return ProductManagementResult(mutation, updated.product_key, updated.status.value, updated.name.value, _description(updated))

    def prepare_edit(self, command, context):
        if not isinstance(command, ProductManagementCommand):
            raise _invalid("command", "invalid_type", "command must be a ProductManagementCommand")
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError("product.write capability is required", details={"reason": "product_write_required"})
        metadata = self._metadata.get(command.expected_revision_id)
        if metadata is None or metadata.product_key != command.product_key:
            raise ConflictError("the expected revision does not belong to this product", details={"field": "expected_revision_id", "reason": "revision_conflict"})
        current = self._reader.get(command.product_key, command.expected_revision_id)
        if not isinstance(current, Product):
            raise NotFoundError("the requested product does not exist", details={"reason": "revision_missing"})
        if command.action == "archive":
            if current.status is ProductStatus.ACTIVE:
                updated = current.transition_status(ProductStatus.STOPPING).transition_status(ProductStatus.STOPPED).transition_status(ProductStatus.ARCHIVED)
            elif current.status is ProductStatus.STOPPED:
                updated = current.transition_status(ProductStatus.ARCHIVED)
            else:
                raise InvalidStateError("only active or stopped products can be archived", details={"field": "status", "reason": "archive_status_not_allowed"})
        elif command.action == "restore":
            if current.status is not ProductStatus.ARCHIVED:
                raise InvalidStateError("only archived products can be restored", details={"field": "status", "reason": "restore_status_not_allowed"})
            updated = current.transition_status(ProductStatus.STOPPED)
        elif command.action == "resume":
            if current.status is not ProductStatus.STOPPED:
                raise InvalidStateError("only stopped products can be resumed", details={"field": "status", "reason": "resume_status_not_allowed"})
            updated = current.transition_status(ProductStatus.ACTIVE)
            definition = self._product_types.get(updated.product_type_key, updated.adapter_version)
            if definition is None:
                raise InvalidStateError("the product type definition is unavailable", details={"field": "product_type_key", "reason": "product_type_definition_missing"})
            result = ProductValidator().validate(updated, definition, self._media_evidence(updated))
            if not result.ok:
                codes = tuple(sorted({issue.code for issue in result.issues}))
                raise InvalidStateError("the product does not satisfy active validation requirements", details={"field": "product", "reason": "resume_validation_failed", "issue_codes": codes})
        else:
            if command.name is not None and command.description is not None:
                updated = _replace_product(current, name=command.name, descripcion_factual=command.description)
            elif command.name is not None:
                updated = _replace_product(current, name=command.name)
            else:
                if not _has_description_field(current, self._product_types):
                    raise InvalidArgumentError("descripcion_factual is not an editable field for this product type", details={"field": "descripcion_factual", "reason": "field_not_registered"})
                updated = _replace_product(current, descripcion_factual=command.description)
        idem = context.idempotency_key
        if not idem:
            raise _invalid("idempotency_key", "required", "an idempotency key is required")
        mutation_id = "product-management-" + hashlib.sha256(f"{command.product_key}:{command.action}:{idem}".encode("utf-8")).hexdigest()[:32]
        stored = self._intents.get(mutation_id) if hasattr(self._intents, "get") else None
        if stored is not None:
            context = replace(context, request_id=stored.context.request_id)
        revision_id = hashlib.sha256((command.expected_revision_id + ":product-management:" + command.action + ":" + idem).encode("utf-8")).hexdigest()
        snapshot = self._snapshots.make_snapshot(updated, revision_id)  # type: ignore[attr-defined]
        request = MutationRequest(
            mutation_id=mutation_id,
            operation=PRODUCT_MANAGEMENT_OPERATION,
            context=context,
            snapshot=snapshot,
            revision_number=metadata.revision_number + 1,
            parent_revision_id=command.expected_revision_id,
            change_reason=command.change_reason,
            restored_from_revision_id=None,
        )
        precondition = ProductManagementPrecondition(
            reader=self._reader,
            expected_revision_id=command.expected_revision_id,
            action=command.action,
            product_types=self._product_types,
            media_evidence=self._media_evidence,
            reference_blockers=self._reference_blockers,
        )
        return current, updated, request, precondition, self._executor_factory


__all__ = [
    "PRODUCT_MANAGEMENT_OPERATION",
    "ProductManagementCommand",
    "ProductManagementView",
    "ProductManagementResult",
    "ProductManagementPrecondition",
    "ProductManagementService",
]
