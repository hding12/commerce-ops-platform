"""正式商品结构追加 Use Case（Style + 首个 Variant，或已有 Style 的 Variant）。

本模块只负责应用层合同、身份校验和构造不可变 Product；持久化仍经
``MutationExecutor``/structure UoW，绝不直接操作 SQLite 或 product 文件。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from typing import Any, Protocol, runtime_checkable

from core.v2 import ItemStatus, MediaRef, Product, SkuBasis, SkuRef, Style, Variant, VariantDims, FieldValue, FieldState, FormalText, FieldScope, normalize_display_name, product_from_json

from ..contracts import (
    Capability, ExecutionContext, InvalidArgumentError, InvalidStateError, PermissionDeniedError, ConflictError,
    NotFoundError, RevisionMetadata, RevisionMetadataRepository, RevisionSnapshotRepository,
)
from ..contracts._tokens import clean_required_token
from ..mutation.contracts import MutationRequest, MutationResult
from ..mutation.executor import MutationExecutor
from .catalog import ProductRevisionReader
from .sku import (
    SkuAllocationRequest, SkuAllocationResult, SkuGenerationBasis, SkuRegistryPort,
    SkuVariantRequest, build_internal_sku,
)

STRUCTURE_OPERATION = "product.structure.add"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    return InvalidArgumentError(message, details={"field": field, "reason": reason})



def _display_text(value: object) -> str:
    return "" if value is None else str(getattr(value, "value", value))


def _variant_name(variant):
    return _display_text(variant.name) or " · ".join(filter(None,(variant.dimensions.color,variant.dimensions.size))) or variant.variant_key


def _typed_field_value(raw, definition) -> FieldValue:
    from decimal import Decimal, InvalidOperation
    from core.v2.values import DecimalValue, EnumValue, MultiEnumValue, IdentifierValue, MeasurementValue, RangeValue, DurationValue
    def decimal_text(value):
        # Browser numeric controls send decimal text. Never silently import a
        # binary float into authoritative product measurements.
        if not isinstance(value, str):
            raise ValueError()
        return DecimalValue(Decimal(value))

    kind = definition.field_type.value
    try:
        if kind == "text":
            value = FormalText(raw)
        elif kind == "integer":
            if isinstance(raw,bool) or not re.fullmatch(r"-?[0-9]+",str(raw)):
                raise ValueError()
            value = int(raw)
        elif kind == "boolean":
            if not (type(raw) is bool or isinstance(raw,str) and raw in ("true","false")):
                raise ValueError()
            value = raw in ("true",True)
        elif kind == "decimal":
            value = decimal_text(raw)
        elif kind == "enum":
            choice = next(c for c in definition.constraints.options if c.code == raw)
            value = EnumValue(choice.code,choice.label_es)
        elif kind == "multi_enum":
            if not isinstance(raw,list):
                raise ValueError()
            choices = {c.code:c for c in definition.constraints.options}
            value = MultiEnumValue(tuple(EnumValue(code,choices[code].label_es) for code in raw))
        elif kind == "identifier":
            value = IdentifierValue(raw)
        elif kind in {"measurement","duration","range"}:
            if not isinstance(raw,dict):
                raise ValueError()
            unit = raw.get("unit")
            if kind == "range":
                value = RangeValue(decimal_text(raw["minimum"]),decimal_text(raw["maximum"]),unit)
            else:
                cls = MeasurementValue if kind == "measurement" else DurationValue
                value = cls(decimal_text(raw["amount"]),unit)
        else:
            raise ValueError()
        return FieldValue(FieldState.VALUE, value=value)
    except (ValueError, TypeError, KeyError, StopIteration, InvalidOperation):
        raise _invalid(definition.field_key,"invalid_value","invalid field value") from None


@dataclass(frozen=True, slots=True)
class StructureCreateCommand:
    product_key: str
    expected_revision_id: str
    kind: str
    style_id: str | None = None
    style_key: str | None = None
    name_es: str | None = None
    variant_name_es: str | None = None
    dimensions: dict[str, str | None] | None = None
    fields: dict[str, Any] | None = None
    media_sha256: tuple[str, ...] = ()
    change_reason: str | None = None


@dataclass(frozen=True, slots=True)
class StructureCreateResult:
    mutation: MutationResult
    allocation: SkuAllocationResult
    style_id: str
    style_key: str
    variant_id: str
    variant_key: str

    def to_public(self) -> dict[str, Any]:
        return {
            "revision_id": self.mutation.revision_id,
            "mutation_id": self.mutation.mutation_id,
            "replayed": self.mutation.replayed,
            "style_id": self.style_id,
            "style_key": self.style_key,
            "variant_id": self.variant_id,
            "variant_key": self.variant_key,
            "internal_sku": self.allocation.assignments[0].internal_sku,
        }


@runtime_checkable
class StructureExecutorFactory(Protocol):
    def __call__(self, request: SkuAllocationRequest) -> MutationExecutor: ...


@runtime_checkable
class GalleryReferenceChecker(Protocol):
    def exists(self, product_key: str, sha256: str) -> bool: ...


class StructureMutationUnitOfWorkAdapter:
    """把增量 structure UoW 映射为既有 MutationExecutor 合同。

    每次请求创建一个实例，避免把 SKU request 放在共享执行器状态中。
    """
    def __init__(self, unit_of_work: Any, sku_request: SkuAllocationRequest) -> None:
        self._uow = unit_of_work
        self._sku_request = sku_request
        self.last_allocation: SkuAllocationResult | None = None

    def create_pending(self, intent: Any, journal: Any, artifact: Any) -> Any:
        return self._uow.create_structure_pending(intent, journal, artifact, self._sku_request)

    def finalize_success(self, metadata: Any, audit_event: Any, completed_at: Any) -> Any:
        journal, allocation = self._uow.finalize_structure_success(metadata, audit_event, completed_at)
        self.last_allocation = allocation
        return journal


def _code(value: str | None, dimension: str, assignments) -> str | None:
    if value is None or dimension == "style" and value == "default":
        return None
    fact = "style_key" if dimension == "style" else dimension
    code = dimension + "_code"
    normalized = normalize_display_name(value)
    for assignment in assignments:
        old = getattr(assignment.basis, fact)
        if old is not None and normalize_display_name(old) == normalized:
            return getattr(assignment.basis, code)
    used = {getattr(item.basis, code) for item in assignments}
    for salt in range(1000):
        candidate = hashlib.sha256(f"{dimension}:{normalized}:{salt}".encode()).hexdigest()[:5].upper()
        if candidate not in used:
            return candidate
    raise _invalid("dimensions", "code_exhausted", "cannot allocate a unique feature code")


def _new_key(prefix: str, product_key: str, value: str, existing: set[str]) -> str:
    base = f"{prefix}-{hashlib.sha256((product_key + ':' + value).encode()).hexdigest()[:12]}"
    key = base
    index = 2
    while key in existing:
        key = f"{base}-{index}"
        index += 1
    return key


class ProductStructureService:
    """通过现有 Mutation 基础设施追加正式 Style/Variant。"""

    def __init__(
        self,
        *,
        product_reader: ProductRevisionReader,
        revision_metadata: RevisionMetadataRepository,
        snapshot_repository: RevisionSnapshotRepository,
        sku_registry: SkuRegistryPort,
        executor_factory: StructureExecutorFactory,
        gallery: Any,
        product_types: Any,
        maintenance_gate: Any,
        intent_repository: Any,
    ) -> None:
        self._reader = product_reader
        self._metadata = revision_metadata
        self._snapshots = snapshot_repository
        self._sku = sku_registry
        self._executor_factory = executor_factory
        self._gallery = gallery
        self._product_types = product_types
        self._gate = maintenance_gate
        self._intents = intent_repository

    def options(self, product_key: str, context: ExecutionContext) -> dict[str, Any]:
        self._require_read(context)
        key = clean_required_token(product_key, field="product_key")
        metadata = self._metadata.latest(key)
        if metadata is None:
            raise NotFoundError("the requested product does not exist", details={"reason": "product_missing"})
        product = self._reader.get(key, metadata.revision_id)
        if not isinstance(product, Product):
            raise InvalidStateError("the product revision is unavailable", details={"reason": "revision_missing"})
        styles = []
        for style in product.styles:
            styles.append({
                "style_id": style.style_id, "style_key": style.style_key,
                "name": _display_text(style.name), "status": style.status.value,
                "variants": [{
                    "name": _variant_name(variant),
                    "variant_key": variant.variant_key, "variant_id": variant.variant_id,
                    "status": variant.status.value, "color": variant.dimensions.color,
                    "size": variant.dimensions.size,
                } for variant in style.variants],
            })
        definition = self._product_types.require(product.product_type_key, product.adapter_version)
        dimensions = [{"key": key, "usage": getattr(definition.dimension_policy,key).value,
                       "required": getattr(definition.dimension_policy,key).value == "required",
                       "options": list(dict.fromkeys(getattr(v.dimensions,key) for st in product.styles for v in st.variants if getattr(v.dimensions,key)))}
                      for key in ("color", "size")]
        fields = []
        for item in definition.fields:
            for policy in item.scope_policies:
                if policy.scope is FieldScope.PRODUCT:
                    continue
                choices = getattr(item.constraints,"options", ())
                fields.append({"key":policy.scope.value + ":" + item.field_key,
                    "scope":policy.scope.value,"label":item.label_zh,"type":item.field_type.value,
                    "units":list(getattr(item.constraints,"allowed_units",())),"unit":getattr(item.constraints,"unit_code",None),
                    "required":policy.required and FieldState.INHERIT not in policy.allowed_states,
                    "options":[{"value":c.code,"label":c.label_es.value} for c in choices],
                    "hint":"留空沿用上一级资料。" if FieldState.INHERIT in policy.allowed_states else item.explanation_zh})
        return {"revision_id": metadata.revision_id, "styles": styles,
                "dimensions": dimensions, "fields": fields}

    def create(self, command: StructureCreateCommand, context: ExecutionContext) -> StructureCreateResult:
        from core.v2.errors import InvalidArgumentError as CoreInvalid, ValidationFailedError as CoreValidation
        try:
            return self._create(command, context)
        except CoreValidation as exc:
            issue = exc.issues[0] if exc.issues else None
            raise _invalid(getattr(issue,"field","structure"),getattr(issue,"code","invalid_value"),"invalid product structure") from None
        except CoreInvalid as exc:
            raise _invalid(getattr(exc,"field","structure"),getattr(exc,"details",{}).get("reason","invalid_value"),"invalid product structure") from None

    def _create(self, command: StructureCreateCommand, context: ExecutionContext) -> StructureCreateResult:
        self._require_write(context)
        if not isinstance(command, StructureCreateCommand):
            raise _invalid("command", "invalid_type", "command must be a StructureCreateCommand")
        self._gate.require_write_allowed(context, STRUCTURE_OPERATION)
        if not context.idempotency_key:
            raise _invalid("idempotency_key", "required", "an idempotency key is required")
        product_key = clean_required_token(command.product_key, field="product_key")
        expected = clean_required_token(command.expected_revision_id, field="expected_revision_id")
        if command.kind not in {"style", "variant"}:
            raise _invalid("kind", "invalid_value", "kind must be style or variant")
        metadata = self._metadata.get(expected)
        if metadata is None:
            raise NotFoundError("the requested product does not exist", details={"reason": "product_missing"})
        if metadata.product_key != product_key:
            raise _invalid("expected_revision_id", "revision_conflict", "revision does not belong to product")
        product = self._reader.get(product_key, expected)
        if not isinstance(product, Product):
            raise NotFoundError("the requested product does not exist", details={"reason": "product_missing"})
        if self._product_types is None or self._gallery is None:
            raise InvalidStateError("structure dependencies are not configured", details={"reason": "required_dependencies_missing"})
        allocation = self._sku.get_product_allocation(product_key)
        if allocation is None:
            raise InvalidStateError("the product has no sku allocation", details={"reason": "sku_allocation_missing"})
        dims = command.dimensions or {}
        if not isinstance(dims, dict) or set(dims) - {"color", "size"}:
            raise _invalid("dimensions", "invalid_value", "unknown dimension")
        color, size = dims.get("color"), dims.get("size")
        for field, value in (("color", color), ("size", size)):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise _invalid(field, "invalid_value", f"{field} must be a non-empty string or null")
        normalized_dims = VariantDims(color=color,size=size)
        color,size = normalized_dims.color,normalized_dims.size
        target = next((item for item in product.styles if item.style_id == command.style_id or item.style_key == command.style_key), None)
        if command.kind == "variant" and target is None:
            raise _invalid("style_id", "unknown_style", "the requested style does not exist")
        if command.kind == "style" and target is not None:
            raise _invalid("name_es", "duplicate_style", "a style with this identity already exists")
        if product.status.value == "archived" or target is not None and target.status is not ItemStatus.ACTIVE:
            raise _invalid("style_id", "archived", "restore archived product or style before adding variants")
        variant_display_name = command.variant_name_es if command.kind == "style" else command.name_es
        if not isinstance(variant_display_name, str) or not variant_display_name.strip() or len(variant_display_name.strip()) > 120:
            raise _invalid("variant_name_es" if command.kind == "style" else "name_es", "required", "variant name is required")
        variant_norm = normalize_display_name(variant_display_name)
        if target is not None and any(variant_norm == normalize_display_name(_variant_name(v)) for v in target.variants):
            raise _invalid("variant_name_es", "duplicate_variant_name", "variant name already exists")
        if command.kind == "style":
            name = command.name_es
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
                raise _invalid("name_es", "required", "style name is required")
            normalized = normalize_display_name(name)
            if any(normalized == normalize_display_name(_display_text(item.name)) for item in product.styles):
                raise _invalid("name_es", "duplicate_style_name", "style name already exists")
            style_key = command.style_key or _new_key("style", product_key, name, {item.style_key for item in product.styles})
            style_id = "style-" + hashlib.sha256((product_key + ':' + style_key).encode()).hexdigest()[:16]
        else:
            assert target is not None
            name = _display_text(target.name)
            style_key, style_id = target.style_key, target.style_id
        definition = self._product_types.get(product.product_type_key, product.adapter_version)
        if definition is None:
            raise InvalidStateError("the product type is not registered", details={"reason": "product_type_missing"})
        raw_fields = command.fields or {}
        if not isinstance(raw_fields, dict):
            raise _invalid("fields", "invalid_type", "fields must be an object")
        style_fields = dict(target.fields) if target is not None else {}
        variant_fields = {}
        known_fields = set()
        for field_definition in definition.fields:
            for policy in field_definition.scope_policies:
                if policy.scope is FieldScope.PRODUCT:
                    continue
                key = policy.scope.value + ":" + field_definition.field_key
                if policy.scope is FieldScope.STYLE and target is not None:
                    continue
                known_fields.add(key)
                destination = style_fields if policy.scope is FieldScope.STYLE else variant_fields
                raw = raw_fields.get(key)
                if raw is not None and raw != "":
                    destination[field_definition.field_key] = _typed_field_value(raw, field_definition)
                elif FieldState.INHERIT in policy.allowed_states:
                    destination[field_definition.field_key] = FieldValue(FieldState.INHERIT)
                elif policy.required:
                    raise _invalid(key, "required", "a required fact is missing")
        if set(raw_fields) - known_fields:
            raise _invalid("fields", "unknown_field", "unknown field or scope")
        existing_variant_keys = {variant.variant_key for item in product.styles for variant in item.variants}
        variant_key = _new_key("variant", product_key, f"{style_key}:{color}:{size}", existing_variant_keys)
        if style_key == "DEFAULT" and color is None and size is None and "DEFAULT" not in existing_variant_keys:
            variant_key = "DEFAULT"
        variant_id = "variant-" + hashlib.sha256((product_key + ':' + variant_key).encode()).hexdigest()[:16]
        if target is not None and any(v.dimensions.color == color and v.dimensions.size == size for v in target.variants):
            raise _invalid("dimensions", "duplicate_identity", "the style already has this color and size")
        old_ids = {v.variant_id for st in product.styles for v in st.variants}
        previous_assignments = tuple(a for a in allocation.assignments if a.variant_id in old_ids)
        target_ids = {v.variant_id for v in target.variants} if target else set()
        existing_style_basis = next((a.basis for a in previous_assignments if a.variant_id in target_ids), None)
        sku_style_key = existing_style_basis.style_key if existing_style_basis else ("default" if style_key == "DEFAULT" else style_key)
        basis = SkuGenerationBasis(style_key=sku_style_key, color=color, size=size,
                                    style_code=_code(sku_style_key, "style", previous_assignments),
                                    color_code=_code(color, "color", previous_assignments), size_code=_code(size, "size", previous_assignments))
        internal_sku = build_internal_sku(allocation.category_code, allocation.product_number, basis)
        sku_ref = SkuRef(internal_sku, SkuBasis(style_key=style_key, color=color, size=size))
        if not command.media_sha256:
            raise _invalid("media_sha256", "required", "at least one gallery media reference is required")
        refs = tuple(MediaRef(item) for item in command.media_sha256)
        for item in command.media_sha256:
            if self._gallery.get(product_key, item) is None:
                raise InvalidStateError("the selected media is not in the product gallery", details={"reason": "media_reference_missing"})
        variant_kwargs: dict[str, Any] = dict(legacy_key=False, status=ItemStatus.ACTIVE,
                                               dimensions=VariantDims(color=color, size=size), fields=variant_fields, sku=sku_ref,
                                               detail_media_refs=refs)
        variant_kwargs["name"] = variant_display_name
        variant = Variant(variant_id, variant_key, **variant_kwargs)
        if command.kind == "style":
            new_style = Style(style_id, style_key, name=name, fields=style_fields, variants=(variant,))
            styles = tuple(product.styles) + (new_style,)
        else:
            assert target is not None
            replacement = Style(target.style_id, target.style_key, name=target.name,
                                status=target.status, fields=target.fields,
                                variants=tuple(target.variants) + (variant,))
            styles = tuple(replacement if item.style_key == target.style_key else item for item in product.styles)
        updated = Product(product.product_id, product.product_key, product.name,
                          product_type_key=product.product_type_key, adapter_version=product.adapter_version,
                          legacy_key=product.legacy_key, status=product.status, fields=product.fields,
                          styles=styles, supplementary_facts=product.supplementary_facts)
        self._validate_addition(updated, definition, style_id, variant)
        revision_id = hashlib.sha256((expected + ':' + (context.idempotency_key or context.request_id or variant_id)).encode()).hexdigest()
        snapshot = self._snapshots.make_snapshot(updated, revision_id) if hasattr(self._snapshots, "make_snapshot") else None
        if snapshot is None:
            raise InvalidStateError("the snapshot adapter is not configured", details={"reason": "snapshot_writer_missing"})
        mutation_id = "structure-" + hashlib.sha256((product_key + ':' + context.idempotency_key).encode()).hexdigest()[:24]
        stored_intent = self._intents.get(mutation_id)
        if stored_intent is not None:
            # HTTP retries receive a new edge request ID. Keep the first audit
            # request ID while the executor compares every other intent field.
            context = replace(context,request_id=stored_intent.context.request_id)
        request = MutationRequest(
            mutation_id=mutation_id,
            operation=STRUCTURE_OPERATION, context=context, snapshot=snapshot,
            revision_number=metadata.revision_number + 1, parent_revision_id=expected,
            change_reason=command.change_reason, restored_from_revision_id=None,
        )
        # Product type correction deliberately keeps the historical allocation's
        # type/category namespace and number.  The current Product type remains
        # authoritative for structure validation; old SKU identity is never rebuilt.
        sku_request = SkuAllocationRequest(product_id=product.product_id, product_key=product_key,
                                           product_type_key=allocation.product_type_key, category_code=allocation.category_code,
                                           product_legacy_key=allocation.product_legacy_key,
                                           variants=(SkuVariantRequest(variant_id=variant_id, variant_key=variant_key, basis=basis),))
        executor = self._executor_factory(sku_request)
        result = executor.execute(request)
        assignment = self._sku.get_by_variant(product_key, variant_key)
        if assignment is None:
            raise InvalidStateError("structure sku allocation is missing", details={"reason":"allocation_result_missing"})
        allocation_result = replace(allocation, assignments=(assignment,))
        return StructureCreateResult(result, allocation_result, style_id, style_key, variant_id, variant_key)

    def _validate_addition(self, product, definition, style_id, variant):
        from core.product_types.validator import ProductValidator, ProductMediaEvidence, HeroImageEvidence, ImageEvidence
        if len(product.styles) > 1 and not definition.uniqueness.multiple_styles_allowed:
            raise _invalid("kind", "multiple_styles_not_allowed", "product type only allows one style")
        style = next(s for s in product.styles if s.style_id == style_id)
        # Existing revisions are immutable; validate the new branch against the
        # current type without forcing unrelated historical media to be replaced.
        subset = replace(product, legacy_key=True, styles=(replace(style, variants=(variant,)),))
        images = []
        for ref in variant.detail_media_refs:
            fact = self._gallery.get(product.product_key, ref.sha256)
            images.append(ImageEvidence(variant.variant_id, ref.sha256, fact.image_format, fact.width, fact.height))
        evidence = ProductMediaEvidence(hero_images=(HeroImageEvidence(variant.variant_id,variant.detail_media_refs[0].sha256),),images=tuple(images))
        result = ProductValidator().validate(subset, definition, evidence)
        if not result.ok:
            raise _invalid(result.issues[0].field, result.issues[0].code, "new variant does not meet product type requirements")

    @staticmethod
    def _require_read(context: ExecutionContext) -> None:
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.READ):
            raise PermissionDeniedError("read capability is required", details={"reason": "read_required"})

    @staticmethod
    def _require_write(context: ExecutionContext) -> None:
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError("product.write capability is required", details={"reason": "product_write_required"})


__all__ = ["STRUCTURE_OPERATION", "StructureCreateCommand", "StructureCreateResult", "ProductStructureService", "normalize_display_name"]


class ProductStructurePrecondition:
    def __init__(self, products, service, sku_request):
        self.products, self.service, self.sku_request = products, service, sku_request

    def check(self, request, latest):
        if request.operation != STRUCTURE_OPERATION or latest is None or latest.revision_id != request.parent_revision_id:
            raise ConflictError("product changed before structure edit", details={"reason":"revision_conflict"})
        original = self.products.get(latest.product_key,latest.revision_id)
        updated = product_from_json(request.snapshot.product_json.decode("utf-8"))
        new_ids = {v.variant_id for v in self.sku_request.variants}
        old_ids = {v.variant_id for s in original.styles for v in s.variants}
        additions = [(s,v) for s in updated.styles for v in s.variants if v.variant_id not in old_ids]
        if len(additions) != 1 or {v.variant_id for _,v in additions} != new_ids:
            raise InvalidStateError("structure addition mismatch",details={"reason":"structure_content_drift"})
        old_style_ids = {s.style_id for s in original.styles}
        restored = replace(updated,styles=tuple(replace(s,variants=tuple(v for v in s.variants if v.variant_id not in new_ids)) for s in updated.styles if s.style_id in old_style_ids))
        if restored != original:
            raise InvalidStateError("structure edit must preserve existing facts",details={"reason":"structure_content_drift"})
        style, variant = additions[0]
        planned = self.sku_request.variants[0]
        allocation = self.service._sku.get_product_allocation(original.product_key)
        if variant.variant_key != planned.variant_key or variant.sku is None or variant.sku.internal_sku != build_internal_sku(allocation.category_code,allocation.product_number,planned.basis):
            raise InvalidStateError("structure sku mismatch",details={"reason":"structure_content_drift"})
        definition = self.service._product_types.require(updated.product_type_key,updated.adapter_version)
        self.service._validate_addition(updated,definition,style.style_id,variant)
