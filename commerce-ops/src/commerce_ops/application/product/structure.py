"""正式商品结构追加 Use Case（Style + 首个 Variant，或已有 Style 的 Variant）。

本模块只负责应用层合同、身份校验和构造不可变 Product；持久化仍经
``MutationExecutor``/structure UoW，绝不直接操作 SQLite 或 product 文件。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any, Protocol, runtime_checkable

from core.v2 import ItemStatus, MediaRef, Product, SkuBasis, SkuRef, Style, Variant, VariantDims, FieldValue, FieldState, FormalText, FieldScope, normalize_display_name, product_from_json

from ..contracts import (
    Capability, ExecutionContext, InvalidArgumentError, InvalidStateError, PermissionDeniedError, ConflictError,
    NotFoundError, RevisionMetadata, RevisionMetadataRepository, RevisionSnapshotRepository,
)
from ..contracts.dto import as_public
from ..contracts._tokens import clean_free_text, clean_required_token
from ..mutation.contracts import MutationRequest, MutationResult
from ..mutation.executor import MutationExecutor
from .catalog import ProductRevisionReader
from .sku import (
    SkuAllocationRequest, SkuAllocationResult, SkuGenerationBasis, SkuRegistryPort,
    SkuVariantRequest, build_internal_sku,
)
from .size_identity import canonical_size_identity

STRUCTURE_OPERATION = "product.structure.add"
STRUCTURE_CONFIGURATION_OPERATION = "product.structure.configure"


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


@dataclass(frozen=True, slots=True)
class ArchiveVariantCommand:
    """归档单个正式 Variant；历史 SKU、库存与媒体事实保持不变。"""

    product_key: str
    expected_revision_id: str
    variant_id: str
    change_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ArchiveVariantResult:
    mutation: MutationResult
    variant_id: str

    def to_public(self) -> dict[str, Any]:
        return {
            "revision_id": self.mutation.revision_id,
            "variant_id": self.variant_id,
            "status": "archived",
            "replayed": self.mutation.replayed,
        }


@dataclass(frozen=True, slots=True)
class SizeVariantsCommand:
    """按已有 Variant 批量追加新的 size 组合。"""

    product_key: str
    expected_revision_id: str
    source_variant_ids: tuple[str, ...]
    sizes: tuple[str, ...]
    hero_version_id: str | None = None


@dataclass(frozen=True, slots=True)
class SizeVariantAssignment:
    source_variant_id: str
    variant_id: str
    variant_key: str
    internal_sku: str
    size: str


@dataclass(frozen=True, slots=True)
class SizeVariantsResult:
    mutation: MutationResult | None
    assignments: tuple[SizeVariantAssignment, ...]
    hero_version_id: str | None = None
    no_op: bool = False
    revision_id: str | None = None

    def to_public(self) -> dict[str, Any]:
        return {
            "revision_id": self.mutation.revision_id if self.mutation else self.revision_id,
            "assignments": [
                {
                    "source_variant_id": item.source_variant_id,
                    "variant_id": item.variant_id,
                    "internal_sku": item.internal_sku,
                    "size": item.size,
                }
                for item in self.assignments
            ],
            "hero_version_id": self.hero_version_id,
            "replayed": bool(self.mutation and self.mutation.replayed),
            "no_op": self.no_op,
        }


@dataclass(frozen=True, slots=True)
class SizeConfigurationCommand:
    product_key: str
    expected_revision_id: str
    source_variant_ids: tuple[str, ...]
    sizes: tuple[str, ...]
    hero_version_id: str
    source_colors: dict[str, str] | None = None
    retire_variant_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SizeConfigurationResult:
    mutation: MutationResult | None
    assignments: tuple[SizeVariantAssignment, ...]
    hero_version_id: str | None
    created_count: int
    reused_count: int
    retired_count: int
    no_op: bool = False
    revision_id: str | None = None

    def to_public(self) -> dict[str, Any]:
        return {
            "revision_id": self.mutation.revision_id if self.mutation else self.revision_id,
            "assignments": [{"source_variant_id": item.source_variant_id,
                             "variant_id": item.variant_id,
                             "internal_sku": item.internal_sku,
                             "size": item.size} for item in self.assignments],
            "hero_version_id": self.hero_version_id,
            "replayed": bool(self.mutation and self.mutation.replayed),
            "created_count": self.created_count,
            "reused_count": self.reused_count,
            "retired_count": self.retired_count,
            "no_op": self.no_op,
        }


@runtime_checkable
class StructureExecutorFactory(Protocol):
    def __call__(self, request: SkuAllocationRequest | None, *,
                 operation: str = STRUCTURE_OPERATION,
                 retire_variant_ids: tuple[str, ...] = ()) -> MutationExecutor: ...


@runtime_checkable
class GalleryReferenceChecker(Protocol):
    def exists(self, product_key: str, sha256: str) -> bool: ...


@runtime_checkable
class StructureHeroCoverage(Protocol):
    """主图覆盖适配器；媒体事务保持在 media application 边界。"""

    def prepare(
        self, *, product_key: str, hero_version_id: str,
        source_variant_ids: tuple[str, ...], product: Product,
        context: ExecutionContext,
    ) -> object: ...

    def apply(
        self, *, product_key: str, hero_version_id: str,
        source_variant_ids: tuple[str, ...], new_variant_ids: tuple[str, ...],
        context: ExecutionContext, prepared: object,
        new_variant_source_ids: tuple[str, ...] | None = None,
        active_variant_ids: tuple[str, ...] | None = None,
    ) -> str: ...


@runtime_checkable
class StructureArchiveGuard(Protocol):
    def check(self, *, product_key: str, variant_ids: tuple[str, ...],
              assignments: tuple[Any, ...], context: ExecutionContext) -> None: ...


class StructureMutationUnitOfWorkAdapter:
    """把增量 structure UoW 映射为既有 MutationExecutor 合同。

    每次请求创建一个实例，避免把 SKU request 放在共享执行器状态中。
    """
    def __init__(self, unit_of_work: Any, sku_request: SkuAllocationRequest | None) -> None:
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
    normalized = (canonical_size_identity(value)
                  if dimension == "size" else normalize_display_name(value))
    for assignment in assignments:
        old = getattr(assignment.basis, fact)
        if old is None:
            continue
        old_identity = (canonical_size_identity(old)
                        if dimension == "size" else normalize_display_name(old))
        if old_identity == normalized:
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
        hero_coverage: StructureHeroCoverage | None = None,
        archive_guard: StructureArchiveGuard | None = None,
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
        self._hero_coverage = hero_coverage
        self._archive_guard = archive_guard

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

    def find_sku(self, sku: str, context: ExecutionContext) -> tuple[str, str] | None:
        self._require_read(context)
        assignment = self._sku.get_by_internal_sku(sku)
        return (assignment.product_key, assignment.variant_id) if assignment else None

    def facts(self, product_key: str, context: ExecutionContext) -> dict[str, Any]:
        """读取当前正式 Product/Style/Variant 事实；不公开来源备注或历史。"""
        self._require_read(context)
        key = clean_required_token(product_key, field="product_key")
        metadata = self._metadata.latest(key)
        if metadata is None:
            raise NotFoundError("the requested product does not exist", details={"reason": "product_missing"})
        product = self._reader.get(key, metadata.revision_id)
        if not isinstance(product, Product):
            raise InvalidStateError("the product revision is unavailable", details={"reason": "revision_missing"})

        def field_values(fields: Any) -> dict[str, Any]:
            # FieldValue is the canonical public contract. Serialize each value
            # explicitly rather than exposing the Product model wholesale.
            return {field_key: as_public(value) for field_key, value in fields.items()}

        return {
            "revision_id": metadata.revision_id,
            "product": {
                "product_id": product.product_id,
                "product_key": product.product_key,
                "name": product.name.value,
                "status": product.status.value,
                "product_type_key": product.product_type_key,
                "adapter_version": product.adapter_version,
                "fields": field_values(product.fields),
                "supplementary_facts": as_public(product.supplementary_facts),
                "size_measurements": as_public(product.size_measurements),
            },
            "styles": [
                {
                    "style_id": style.style_id,
                    "style_key": style.style_key,
                    "name": style.name.value,
                    "status": style.status.value,
                    "fields": field_values(style.fields),
                    "variants": [
                        {
                            "variant_id": variant.variant_id,
                            "variant_key": variant.variant_key,
                            "name": variant.name.value if variant.name is not None else None,
                            "status": variant.status.value,
                            "dimensions": {
                                "color": variant.dimensions.color,
                                "size": variant.dimensions.size,
                            },
                            "fields": field_values(variant.fields),
                        }
                        for variant in style.variants
                    ],
                }
                for style in product.styles
            ],
        }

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
        normalized_dims = VariantDims(color=color,size=canonical_size_identity(size))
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
        if target is not None and any(
            v.dimensions.color == color
            and canonical_size_identity(v.dimensions.size) == canonical_size_identity(size)
            for v in target.variants
        ):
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
                                variants=tuple(target.variants) + (variant,), shared_detail_media=target.shared_detail_media)
            styles = tuple(replacement if item.style_key == target.style_key else item for item in product.styles)
        updated = replace(product, styles=styles)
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

    def expand_sizes(self, command: SizeVariantsCommand, context: ExecutionContext) -> SizeVariantsResult:
        """以单次结构 Mutation 为多个 source×size 追加正式 Variant/SKU。"""
        return self._expand_sizes(command, context)

    def archive_variant(self, command: ArchiveVariantCommand, context: ExecutionContext) -> ArchiveVariantResult:
        """归档一个活动变体，沿用结构配置 Mutation 的 CAS、幂等与归档守卫。"""
        self._require_write(context)
        if not isinstance(command, ArchiveVariantCommand):
            raise _invalid("command", "invalid_type", "command must be an ArchiveVariantCommand")
        self._gate.require_write_allowed(context, STRUCTURE_CONFIGURATION_OPERATION)
        if not context.idempotency_key:
            raise _invalid("idempotency_key", "required", "an idempotency key is required")
        product_key = clean_required_token(command.product_key, field="product_key")
        expected = clean_required_token(command.expected_revision_id, field="expected_revision_id")
        variant_id = clean_required_token(command.variant_id, field="variant_id")
        reason = clean_free_text(command.change_reason, field="change_reason")
        if reason is None:
            raise _invalid("change_reason", "required", "archive reason is required")

        metadata = self._metadata.get(expected)
        if metadata is None:
            raise NotFoundError("the requested product does not exist", details={"reason": "product_missing"})
        if metadata.product_key != product_key:
            raise _invalid("expected_revision_id", "revision_conflict", "revision does not belong to product")
        product = self._reader.get(product_key, expected)
        if not isinstance(product, Product):
            raise NotFoundError("the requested product does not exist", details={"reason": "product_missing"})
        if product.status.value == "archived":
            raise InvalidStateError("restore the archived product before archiving a variant", details={"reason": "archived"})
        allocation = self._sku.get_product_allocation(product_key)
        if allocation is None:
            raise InvalidStateError("the product has no sku allocation", details={"reason": "sku_allocation_missing"})

        found: tuple[Any, Variant] | None = next(
            ((style, variant) for style in product.styles for variant in style.variants if variant.variant_id == variant_id),
            None,
        )
        if found is None:
            raise NotFoundError("the variant does not exist", details={"field": "variant_id", "reason": "variant_missing"})
        style, variant = found
        if style.status is not ItemStatus.ACTIVE:
            raise InvalidStateError("the variant's style is archived", details={"field": "variant_id", "reason": "archived"})
        if variant.status is not ItemStatus.ACTIVE:
            raise InvalidStateError("the variant is already archived", details={"field": "variant_id", "reason": "variant_inactive"})
        active_count = sum(
            1 for item in product.styles if item.status is ItemStatus.ACTIVE
            for item_variant in item.variants if item_variant.status is ItemStatus.ACTIVE
        )
        if active_count <= 1:
            raise InvalidStateError("at least one active variant must remain", details={"field": "variant_id", "reason": "last_active_variant"})
        if not any(item.variant_id == variant_id for item in allocation.assignments):
            raise InvalidStateError("the variant has no sku allocation", details={"field": "variant_id", "reason": "sku_allocation_missing"})

        from core.v2.errors import InvalidStateError as CoreInvalidStateError
        try:
            updated = product.archive_variant(variant.variant_key)
        except CoreInvalidStateError as exc:
            # The domain method owns the per-style active-variant invariant.
            # Translate its safe public error into the Application error contract.
            if hasattr(exc, "details"):
                raise InvalidStateError(str(exc), details=dict(exc.details)) from None
            raise
        revision_id = hashlib.sha256((expected + ":archive-variant:" + context.idempotency_key).encode()).hexdigest()
        snapshot = self._snapshots.make_snapshot(updated, revision_id) if hasattr(self._snapshots, "make_snapshot") else None
        if snapshot is None:
            raise InvalidStateError("the snapshot adapter is not configured", details={"reason": "snapshot_writer_missing"})
        mutation_id = "structure-archive-" + hashlib.sha256((product_key + ":" + context.idempotency_key).encode()).hexdigest()[:24]
        stored_intent = self._intents.get(mutation_id)
        if stored_intent is not None:
            context = replace(context, request_id=stored_intent.context.request_id)
        request = MutationRequest(
            mutation_id=mutation_id,
            operation=STRUCTURE_CONFIGURATION_OPERATION,
            context=context,
            snapshot=snapshot,
            revision_number=metadata.revision_number + 1,
            parent_revision_id=expected,
            change_reason=reason,
            restored_from_revision_id=None,
        )
        result = self._executor_factory(
            None,
            operation=STRUCTURE_CONFIGURATION_OPERATION,
            retire_variant_ids=(variant_id,),
        ).execute(request)
        return ArchiveVariantResult(result, variant_id)

    def configure_sizes(self, command: SizeConfigurationCommand, context: ExecutionContext) -> SizeConfigurationResult:
        self._require_write(context)
        if not isinstance(command, SizeConfigurationCommand):
            raise _invalid("command", "invalid_type", "command must be a SizeConfigurationCommand")
        self._gate.require_write_allowed(context, STRUCTURE_OPERATION)
        if not context.idempotency_key:
            raise _invalid("idempotency_key", "required", "an idempotency key is required")
        product_key = clean_required_token(command.product_key, field="product_key")
        expected = clean_required_token(command.expected_revision_id, field="expected_revision_id")
        source_ids = tuple(clean_required_token(item, field="source_variant_ids") for item in command.source_variant_ids)
        if not source_ids:
            raise _invalid("source_variant_ids", "required", "at least one source variant is required")
        if len(set(source_ids)) != len(source_ids):
            raise _invalid("source_variant_ids", "duplicate", "source variants must be unique")
        normalized_sizes: list[str] = []
        for raw in command.sizes:
            if not isinstance(raw, str) or not raw.strip():
                raise _invalid("sizes", "invalid_value", "sizes must be non-empty strings")
            try:
                normalized = canonical_size_identity(raw)
            except Exception:
                raise _invalid("sizes", "invalid_value", "sizes contain an invalid dimension") from None
            if normalized is not None and normalized not in normalized_sizes:
                normalized_sizes.append(normalized)
        if not normalized_sizes:
            raise _invalid("sizes", "required", "at least one size is required")
        if len(source_ids) * len(normalized_sizes) > 200:
            raise _invalid("sizes", "too_many", "the size configuration is limited to 200 variants")
        hero_id = clean_required_token(command.hero_version_id, field="hero_version_id")
        raw_colors = command.source_colors or {}
        if not isinstance(raw_colors, dict):
            raise _invalid("source_colors", "invalid_type", "source_colors must be an object")
        colors: dict[str, str] = {}
        for raw_id, raw_color in raw_colors.items():
            source_id = clean_required_token(raw_id, field="source_colors")
            if not isinstance(raw_color, str) or not raw_color.strip():
                raise _invalid("source_colors", "invalid_value", "source colors must be non-empty strings")
            try:
                color = VariantDims(color=raw_color).color
            except Exception:
                raise _invalid("source_colors", "invalid_value", "source colors contain an invalid dimension") from None
            if color is None:
                raise _invalid("source_colors", "invalid_value", "source colors must be non-empty strings")
            colors[source_id] = color
        retire_ids = tuple(clean_required_token(item, field="retire_variant_ids") for item in command.retire_variant_ids)
        if len(set(retire_ids)) != len(retire_ids):
            raise _invalid("retire_variant_ids", "duplicate", "retire variants must be unique")

        metadata = self._metadata.get(expected)
        if metadata is None:
            raise NotFoundError("the requested product does not exist", details={"reason": "product_missing"})
        if metadata.product_key != product_key:
            raise _invalid("expected_revision_id", "revision_conflict", "revision does not belong to product")
        mutation_id_hint = "structure-configure-" + hashlib.sha256((product_key + ":" + (context.idempotency_key or "")).encode()).hexdigest()[:24]
        product = self._reader.get(product_key, expected)
        if not isinstance(product, Product):
            raise NotFoundError("the requested product does not exist", details={"reason": "product_missing"})
        if product.status.value == "archived":
            raise InvalidStateError("restore the archived product before configuring sizes", details={"field": "product_key", "reason": "archived"})
        allocation = self._sku.get_product_allocation(product_key)
        if allocation is None:
            raise InvalidStateError("the product has no sku allocation", details={"reason": "sku_allocation_missing"})

        variants_by_id = {v.variant_id: (style, v) for style in product.styles for v in style.variants}
        assignment_by_id = {item.variant_id: item for item in allocation.assignments}
        sources: list[tuple[str, Any, Any, Any]] = []
        for source_id in source_ids:
            found = variants_by_id.get(source_id)
            if found is None:
                raise NotFoundError("the source variant does not exist", details={"field": "source_variant_ids", "reason": "variant_missing"})
            style, source = found
            if style.status is not ItemStatus.ACTIVE or source.status is not ItemStatus.ACTIVE:
                raise InvalidStateError("the source variant is not active", details={"field": "source_variant_ids", "reason": "variant_inactive"})
            source_assignment = assignment_by_id.get(source_id)
            if source_assignment is None:
                raise InvalidStateError("the source variant has no sku allocation", details={"field": "source_variant_ids", "reason": "sku_allocation_missing"})
            if source_id in colors and source.dimensions.color is not None:
                raise _invalid("source_colors", "immutable_color", "source color can only fill an empty source color")
            sources.append((source_id, style, source, source_assignment))

        unknown_color_ids = set(colors) - set(source_ids)
        if unknown_color_ids:
            raise _invalid("source_colors", "unknown_source", "source_colors contains an unknown source")

        existing_dimensions: dict[tuple[str, str | None, str | None], list[Any]] = {}
        for style, variant in variants_by_id.values():
            existing_dimensions.setdefault(
                (style.style_id, variant.dimensions.color,
                 canonical_size_identity(variant.dimensions.size)), []
            ).append(variant)
        existing_keys = {v.variant_key for _, v in variants_by_id.values()}
        existing_names = {(style.style_id, normalize_display_name(_variant_name(v)))
                          for style, v in variants_by_id.values()}
        generated: list[tuple[str, Any, Any, SkuGenerationBasis]] = []
        generated_ids: set[str] = set()
        generated_identity: set[tuple[str, str | None, str]] = set()
        generated_names: set[tuple[str, str]] = set()
        basis_holders: list[Any] = list(allocation.assignments)
        assignments_spec: list[tuple[str, Any, Any, bool]] = []
        for source_id, style, source, source_assignment in sources:
            target_color = source.dimensions.color if source.dimensions.color is not None else colors.get(source_id)
            for size in normalized_sizes:
                identity = (style.style_id, target_color, canonical_size_identity(size))
                candidates = existing_dimensions.get(identity, ())
                current = source if (
                    source.dimensions.color == identity[1]
                    and canonical_size_identity(source.dimensions.size) == identity[2]
                ) else None
                if current is None and len(candidates) == 1:
                    current = candidates[0]
                if current is not None:
                    if current.status is not ItemStatus.ACTIVE:
                        raise ConflictError("a target variant is archived", details={"field": "sizes", "reason": "archived_identity"})
                    current_assignment = assignment_by_id.get(current.variant_id)
                    if current_assignment is None:
                        raise InvalidStateError("the target variant has no sku allocation", details={"reason": "sku_allocation_missing"})
                    assignments_spec.append((source_id, current, current_assignment, False))
                    continue
                if len(candidates) > 1:
                    raise ConflictError(
                        "multiple equivalent existing SKUs match the target; select an existing SKU explicitly",
                        details={"field": "sizes", "reason": "ambiguous_identity"},
                    )
                if identity in generated_identity:
                    raise ConflictError("a target identity is duplicated", details={"field": "sizes", "reason": "duplicate_identity"})
                source_name = _display_text(source.name) or _variant_name(source)
                name = f"{source_name} · {target_color} · {size}" if source.dimensions.color is None and target_color else f"{source_name} · {size}"
                name_key = normalize_display_name(name)
                if (style.style_id, name_key) in existing_names or (style.style_id, name_key) in generated_names:
                    raise ConflictError("the generated variant name already exists", details={"field": "sizes", "reason": "duplicate_variant_name"})
                variant_key = _new_key("variant", product_key, f"{style.style_key}:{target_color}:{size}", existing_keys)
                existing_keys.add(variant_key)
                variant_id = "variant-" + hashlib.sha256((product_key + ":" + variant_key).encode()).hexdigest()[:16]
                source_basis = source_assignment.basis
                basis = SkuGenerationBasis(
                    style_key=source_basis.style_key, color=target_color, size=size,
                    style_code=source_basis.style_code, color_code=_code(target_color, "color", tuple(basis_holders)),
                    size_code=_code(size, "size", tuple(basis_holders)),
                )
                basis_holders.append(SimpleNamespace(basis=basis))
                variant = Variant(
                    variant_id, variant_key, legacy_key=False, name=name, status=ItemStatus.ACTIVE,
                    dimensions=VariantDims(color=target_color, size=size), fields=dict(source.fields),
                    sku=SkuRef(build_internal_sku(allocation.category_code, allocation.product_number, basis),
                               SkuBasis(style_key=style.style_key, color=target_color, size=size)),
                    detail_media_refs=tuple(source.detail_media_refs),
                )
                generated.append((source_id, style, variant, basis))
                generated_identity.add(identity)
                generated_names.add((style.style_id, name_key))
                generated_ids.add(variant_id)

        target_identities = {(style.style_id, (source.dimensions.color if source.dimensions.color is not None else colors.get(source_id)), canonical_size_identity(size))
                             for source_id, style, source, _ in sources for size in normalized_sizes}
        source_target_keys = [(style.style_id, source.dimensions.color if source.dimensions.color is not None else colors.get(source_id))
                              for source_id, style, source, _ in sources]
        if len(source_target_keys) != len(set(source_target_keys)):
            raise _invalid("source_variant_ids", "duplicate_target_source", "sources must have distinct style and color targets")
        explicit_retire_set = set(retire_ids)
        retire_set = set(retire_ids)
        for source_id, style, source, _ in sources:
            if source.dimensions.size is None:
                retire_set.add(source_id)
        for retire_id in retire_set:
            found = variants_by_id.get(retire_id)
            if found is None:
                raise NotFoundError("the variant to retire does not exist", details={"field": "retire_variant_ids", "reason": "variant_missing"})
            retire_style, retire_variant = found
            if retire_variant.status is not ItemStatus.ACTIVE:
                raise InvalidStateError("the variant to retire is not active", details={"field": "retire_variant_ids", "reason": "variant_inactive"})
            matching_source = next((item for item in sources if item[1].style_id == retire_style.style_id and item[2].dimensions.color == retire_variant.dimensions.color), None)
            if retire_id in explicit_retire_set:
                target_identity = (retire_style.style_id, retire_variant.dimensions.color, canonical_size_identity(retire_variant.dimensions.size))
                if matching_source is None or retire_variant.dimensions.size is None or target_identity in target_identities:
                    raise _invalid("retire_variant_ids", "invalid_target", "the variant is not an eligible replaced target")
                source_id, source_style, source_variant, _ = matching_source
                target_color = source_variant.dimensions.color if source_variant.dimensions.color is not None else colors.get(source_id)
                fill_color_legacy = source_variant.dimensions.color is None and retire_variant.dimensions.color is None and target_color is not None
                if canonical_size_identity(retire_variant.dimensions.size) in normalized_sizes and not fill_color_legacy:
                    raise _invalid("retire_variant_ids", "invalid_target", "the variant is not an eligible replaced target")
            elif matching_source is None or retire_variant.dimensions.size is not None:
                raise InvalidStateError("the source variant is not an unsized source", details={"field": "source_variant_ids", "reason": "invalid_source"})

        definition = self._product_types.get(product.product_type_key, product.adapter_version)
        if definition is None:
            raise InvalidStateError("the product type is not registered", details={"reason": "product_type_missing"})
        grouped: dict[str, list[Any]] = {style.style_id: [] for style in product.styles}
        for _, style, variant, _ in generated:
            grouped[style.style_id].append(variant)
        new_styles = tuple(
            replace(style, variants=tuple(
                replace(v, status=ItemStatus.ARCHIVED) if v.variant_id in retire_set else v
                for v in style.variants
            ) + tuple(grouped[style.style_id]))
            for style in product.styles
        )
        updated = replace(product, styles=new_styles)
        for _, style, variant, _ in generated:
            self._validate_addition(updated, definition, style.style_id, variant)
        prepared = None
        if not generated and not retire_set:
            if self._intents.get(mutation_id_hint) is not None:
                raise ConflictError("idempotency key already belongs to a different mutation", details={"reason": "duplicate_mutation_id"})
            latest = self._metadata.latest(product_key)
            if latest is None or latest.revision_id != expected:
                raise ConflictError("product changed before size configuration", details={"reason": "revision_conflict"})
            current_assignments = tuple(
                SizeVariantAssignment(source_id, current.variant_id, current.variant_key,
                                      assignment.internal_sku, current.dimensions.size or "")
                for source_id, current, assignment, _ in assignments_spec
            )
            return SizeConfigurationResult(None, current_assignments, hero_id, 0, len(current_assignments), 0,
                                          True, expected)

        if self._hero_coverage is None or not isinstance(self._hero_coverage, StructureHeroCoverage):
            raise InvalidStateError("hero coverage is not configured", details={"reason": "required_dependencies_missing"})
        prepared = self._hero_coverage.prepare(product_key=product_key, hero_version_id=hero_id,
            source_variant_ids=source_ids, product=product, context=context)

        revision_id = hashlib.sha256((expected + ":configure-sizes:" + (context.idempotency_key or "")).encode()).hexdigest()
        snapshot = self._snapshots.make_snapshot(updated, revision_id) if hasattr(self._snapshots, "make_snapshot") else None
        if snapshot is None:
            raise InvalidStateError("the snapshot adapter is not configured", details={"reason": "snapshot_writer_missing"})
        fingerprint = hashlib.sha256(repr((source_ids, tuple(normalized_sizes), tuple(sorted(colors.items())), tuple(sorted(retire_set)), hero_id)).encode()).hexdigest()
        mutation_id = mutation_id_hint
        stored_intent = self._intents.get(mutation_id)
        if stored_intent is not None:
            context = replace(context, request_id=stored_intent.context.request_id)
        operation = STRUCTURE_OPERATION if generated else STRUCTURE_CONFIGURATION_OPERATION
        request = MutationRequest(mutation_id=mutation_id, operation=operation, context=context, snapshot=snapshot,
            revision_number=metadata.revision_number + 1, parent_revision_id=expected,
            change_reason=f"configure sizes {fingerprint}", restored_from_revision_id=None)
        sku_request = SkuAllocationRequest(
            product_id=product.product_id, product_key=product_key, product_type_key=allocation.product_type_key,
            category_code=allocation.category_code, product_legacy_key=allocation.product_legacy_key,
            variants=tuple(SkuVariantRequest(variant_id=v.variant_id, variant_key=v.variant_key, basis=basis)
                           for _, _, v, basis in generated),
        ) if generated else None
        result = self._executor_factory(sku_request, operation=operation, retire_variant_ids=tuple(sorted(retire_set))).execute(request)
        current = self._sku.get_product_allocation(product_key)
        if current is None:
            raise InvalidStateError("size configuration sku allocation is missing", details={"reason": "allocation_result_missing"})
        by_id = {item.variant_id: item for item in current.assignments}
        assignments = tuple(SizeVariantAssignment(source_id, variant.variant_id, variant.variant_key,
                           by_id[variant.variant_id].internal_sku, variant.dimensions.size or "")
                           for source_id, variant, _, _ in assignments_spec) + tuple(
            SizeVariantAssignment(source_id, variant.variant_id, variant.variant_key,
                                  by_id[variant.variant_id].internal_sku, variant.dimensions.size or "")
            for source_id, _, variant, _ in generated
        )
        final_hero_id = hero_id
        if generated or retire_set:
            try:
                final_hero_id = self._hero_coverage.apply(
                    product_key=product_key, hero_version_id=hero_id, source_variant_ids=source_ids,
                    new_variant_ids=tuple(v.variant_id for _, _, v, _ in generated),
                    new_variant_source_ids=tuple(source_id for source_id, _, _, _ in generated),
                    active_variant_ids=tuple(v.variant_id for st in updated.styles if st.status is ItemStatus.ACTIVE
                                             for v in st.variants if v.status is ItemStatus.ACTIVE),
                    context=context, prepared=prepared,
                )
            except Exception as exc:
                raise InvalidStateError("size configuration was saved but hero coverage is incomplete; retry the same request",
                    details={"reason": "hero_coverage_incomplete"}) from exc
        return SizeConfigurationResult(result, assignments, final_hero_id, len(generated), len(assignments_spec), len(retire_set), False)

    def _expand_sizes(self, command: SizeVariantsCommand, context: ExecutionContext) -> SizeVariantsResult:
        self._require_write(context)
        if not isinstance(command, SizeVariantsCommand):
            raise _invalid("command", "invalid_type", "command must be a SizeVariantsCommand")
        self._gate.require_write_allowed(context, STRUCTURE_OPERATION)
        if not context.idempotency_key:
            raise _invalid("idempotency_key", "required", "an idempotency key is required")
        product_key = clean_required_token(command.product_key, field="product_key")
        expected = clean_required_token(command.expected_revision_id, field="expected_revision_id")
        source_ids = tuple(command.source_variant_ids)
        if not source_ids:
            raise _invalid("source_variant_ids", "required", "at least one source variant is required")
        if len(set(source_ids)) != len(source_ids):
            raise _invalid("source_variant_ids", "duplicate", "source variants must be unique")
        cleaned_sources = tuple(clean_required_token(item, field="source_variant_ids") for item in source_ids)
        if len(set(cleaned_sources)) != len(cleaned_sources):
            raise _invalid("source_variant_ids", "duplicate", "source variants must be unique")
        raw_sizes = tuple(command.sizes)
        if not raw_sizes:
            raise _invalid("sizes", "required", "at least one size is required")
        normalized_sizes: list[str] = []
        for raw in raw_sizes:
            if not isinstance(raw, str) or not raw.strip():
                raise _invalid("sizes", "invalid_value", "sizes must be non-empty strings")
            try:
                normalized = canonical_size_identity(raw)
            except Exception:
                raise _invalid("sizes", "invalid_value", "sizes contain an invalid dimension") from None
            assert normalized is not None
            if normalized not in normalized_sizes:
                normalized_sizes.append(normalized)
        if not normalized_sizes:
            raise _invalid("sizes", "required", "at least one size is required")
        if len(cleaned_sources) * len(normalized_sizes) > 200:
            raise _invalid("sizes", "too_many", "the size expansion is limited to 200 variants")
        hero_id = command.hero_version_id
        if not isinstance(hero_id, str) or not hero_id.strip():
            raise _invalid("hero_version_id", "required", "a hero version is required")
        hero_id = clean_required_token(hero_id, field="hero_version_id")

        metadata = self._metadata.get(expected)
        if metadata is None:
            raise NotFoundError("the requested product does not exist", details={"reason": "product_missing"})
        if metadata.product_key != product_key:
            raise _invalid("expected_revision_id", "revision_conflict", "revision does not belong to product")
        product = self._reader.get(product_key, expected)
        if not isinstance(product, Product):
            raise NotFoundError("the requested product does not exist", details={"reason": "product_missing"})
        if product.status.value == "archived":
            raise InvalidStateError("restore the archived product before adding variants", details={"field": "product_key", "reason": "archived"})
        allocation = self._sku.get_product_allocation(product_key)
        if allocation is None:
            raise InvalidStateError("the product has no sku allocation", details={"reason": "sku_allocation_missing"})
        styles_by_id = {style.style_id: style for style in product.styles}
        variants_by_id = {
            variant.variant_id: (style, variant)
            for style in product.styles for variant in style.variants
        }
        existing_ids = set(variants_by_id)
        existing_keys = {variant.variant_key for _, variant in variants_by_id.values()}
        assignment_by_id = {item.variant_id: item for item in allocation.assignments}
        sources: list[tuple[str, Any, Any, Any]] = []
        for source_id in cleaned_sources:
            found = variants_by_id.get(source_id)
            if found is None:
                raise NotFoundError("the source variant does not exist", details={"field": "source_variant_ids", "reason": "variant_missing"})
            style, source = found
            if style.status is not ItemStatus.ACTIVE or source.status is not ItemStatus.ACTIVE:
                raise InvalidStateError("the source variant is not active", details={"field": "source_variant_ids", "reason": "variant_inactive"})
            source_assignment = assignment_by_id.get(source_id)
            if source_assignment is None:
                raise InvalidStateError("the source variant has no sku allocation", details={"field": "source_variant_ids", "reason": "sku_allocation_missing"})
            sources.append((source_id, style, source, source_assignment))

        target_source_keys = [(style.style_id, source.dimensions.color)
                              for _, style, source, _ in sources]
        if len(target_source_keys) != len(set(target_source_keys)):
            raise _invalid(
                "source_variant_ids", "duplicate_target_source",
                "sources must have distinct style and color targets",
            )

        existing_dimensions: dict[tuple[str, str | None, str | None], list[Any]] = {}
        for style, variant in variants_by_id.values():
            existing_dimensions.setdefault(
                (style.style_id, variant.dimensions.color,
                 canonical_size_identity(variant.dimensions.size)), []
            ).append(variant)
        existing_names = {
            (style.style_id, normalize_display_name(_variant_name(variant)))
            for style, variant in variants_by_id.values()
        }
        generated_identity: set[tuple[str, str | None, str]] = set()
        generated_names: set[tuple[str, str]] = set()
        generated: list[tuple[str, Any, Any, SkuGenerationBasis]] = []
        basis_holders: list[Any] = list(allocation.assignments)
        assignments_spec: list[tuple[str, Any, Any, bool]] = []
        assignment_plan: list[tuple[str, Any, Any | None]] = []
        for source_id, style, source, source_assignment in sources:
            for size in normalized_sizes:
                identity = (style.style_id, source.dimensions.color,
                            canonical_size_identity(size))
                candidates = existing_dimensions.get(identity, ())
                current = source if (
                    source.dimensions.color == identity[1]
                    and canonical_size_identity(source.dimensions.size) == identity[2]
                ) else None
                if current is None and len(candidates) == 1:
                    current = candidates[0]
                if current is not None:
                    if current.status is not ItemStatus.ACTIVE:
                        raise ConflictError("a target variant is archived", details={"field": "sizes", "reason": "archived_identity"})
                    current_assignment = assignment_by_id.get(current.variant_id)
                    if current_assignment is None:
                        raise InvalidStateError("the target variant has no sku allocation", details={"reason": "sku_allocation_missing"})
                    assignments_spec.append((source_id, current, current_assignment, False))
                    assignment_plan.append((source_id, current, current_assignment))
                    continue
                if len(candidates) > 1:
                    raise ConflictError(
                        "multiple equivalent existing SKUs match the target; select an existing SKU explicitly",
                        details={"field": "sizes", "reason": "ambiguous_identity"},
                    )
                if identity in generated_identity:
                    raise ConflictError("a variant with the requested style, color and size already exists", details={"field": "sizes", "reason": "duplicate_identity"})
                # Legacy products may have no explicit Variant.name.  In that
                # case use the already authoritative dimension/key projection;
                # never invent a product fact or copy a sibling's name.
                source_name = _display_text(source.name) or _variant_name(source)
                name = f"{source_name} · {size}"
                name_key = normalize_display_name(name)
                if (style.style_id, name_key) in existing_names or (style.style_id, name_key) in generated_names:
                    raise ConflictError("the generated variant name already exists", details={"field": "sizes", "reason": "duplicate_variant_name"})
                variant_key = _new_key("variant", product_key, f"{style.style_key}:{source.dimensions.color}:{size}", existing_keys)
                existing_keys.add(variant_key)
                variant_id = "variant-" + hashlib.sha256((product_key + ":" + variant_key).encode()).hexdigest()[:16]
                source_basis = source_assignment.basis
                basis = SkuGenerationBasis(
                    style_key=source_basis.style_key,
                    color=source.dimensions.color,
                    size=size,
                    style_code=source_basis.style_code,
                    color_code=_code(source.dimensions.color, "color", tuple(basis_holders)),
                    size_code=_code(size, "size", tuple(basis_holders)),
                )
                basis_holders.append(SimpleNamespace(basis=basis))
                variant = Variant(
                    variant_id, variant_key, legacy_key=False, name=name,
                    status=ItemStatus.ACTIVE,
                    dimensions=VariantDims(color=source.dimensions.color, size=size),
                    fields=dict(source.fields), sku=SkuRef(
                        build_internal_sku(allocation.category_code, allocation.product_number, basis),
                        SkuBasis(style_key=style.style_key, color=source.dimensions.color, size=size),
                    ), detail_media_refs=tuple(source.detail_media_refs),
                )
                generated.append((source_id, style, variant, basis))
                generated_identity.add(identity)
                generated_names.add((style.style_id, name_key))
                assignment_plan.append((source_id, variant, None))

        definition = self._product_types.get(product.product_type_key, product.adapter_version)
        if definition is None:
            raise InvalidStateError("the product type is not registered", details={"reason": "product_type_missing"})
        grouped: dict[str, list[Any]] = {style_id: [] for style_id in styles_by_id}
        for _, style, variant, _ in generated:
            grouped[style.style_id].append(variant)
        new_styles = tuple(
            replace(style, variants=tuple(style.variants) + tuple(grouped[style.style_id]))
            for style in product.styles
        )
        updated = replace(product, styles=new_styles)
        for _, style, variant, _ in generated:
            self._validate_addition(updated, definition, style.style_id, variant)

        if not generated:
            mutation_id = "structure-size-" + hashlib.sha256(
                (product_key + ":" + (context.idempotency_key or "")).encode()
            ).hexdigest()[:24]
            if self._intents.get(mutation_id) is not None:
                raise ConflictError(
                    "idempotency key already belongs to a different mutation",
                    details={"reason": "duplicate_mutation_id"},
                )
            latest = self._metadata.latest(product_key)
            if latest is None or latest.revision_id != expected:
                raise ConflictError("product changed before size expansion", details={"reason": "revision_conflict"})
            current_assignments = tuple(
                SizeVariantAssignment(source_id, current.variant_id, current.variant_key,
                                      assignment.internal_sku, current.dimensions.size or "")
                for source_id, current, assignment in assignment_plan
            )
            return SizeVariantsResult(None, current_assignments, hero_id, True, expected)

        if self._hero_coverage is None or not isinstance(self._hero_coverage, StructureHeroCoverage):
            raise InvalidStateError("hero coverage is not configured", details={"reason": "required_dependencies_missing"})
        prepared = self._hero_coverage.prepare(
            product_key=product_key, hero_version_id=hero_id,
            source_variant_ids=cleaned_sources, product=product, context=context,
        )

        revision_id = hashlib.sha256((expected + ":size-variants:" + (context.idempotency_key or "")).encode()).hexdigest()
        snapshot = self._snapshots.make_snapshot(updated, revision_id) if hasattr(self._snapshots, "make_snapshot") else None
        if snapshot is None:
            raise InvalidStateError("the snapshot adapter is not configured", details={"reason": "snapshot_writer_missing"})
        mutation_id = "structure-size-" + hashlib.sha256((product_key + ":" + (context.idempotency_key or "")).encode()).hexdigest()[:24]
        stored_intent = self._intents.get(mutation_id)
        if stored_intent is not None:
            context = replace(context, request_id=stored_intent.context.request_id)
        request = MutationRequest(
            mutation_id=mutation_id, operation=STRUCTURE_OPERATION, context=context,
            snapshot=snapshot, revision_number=metadata.revision_number + 1,
            parent_revision_id=expected,
            change_reason=f"size variant expansion for hero {hero_id}",
            restored_from_revision_id=None,
        )
        sku_request = SkuAllocationRequest(
            product_id=product.product_id, product_key=product_key,
            product_type_key=allocation.product_type_key, category_code=allocation.category_code,
            product_legacy_key=allocation.product_legacy_key,
            variants=tuple(SkuVariantRequest(variant_id=variant.variant_id,
                                              variant_key=variant.variant_key,
                                              basis=basis)
                           for _, _, variant, basis in generated),
        )
        result = self._executor_factory(sku_request).execute(request)
        current = self._sku.get_product_allocation(product_key)
        if current is None:
            raise InvalidStateError("size variant sku allocation is missing", details={"reason": "allocation_result_missing"})
        by_id = {item.variant_id: item for item in current.assignments}
        assignments = tuple(
            SizeVariantAssignment(source_id, variant.variant_id, variant.variant_key,
                                  (assignment.internal_sku if assignment is not None
                                   else by_id[variant.variant_id].internal_sku),
                                  variant.dimensions.size or "")
            for source_id, variant, assignment in assignment_plan
        )
        try:
            final_hero_id = self._hero_coverage.apply(
                product_key=product_key, hero_version_id=hero_id,
                source_variant_ids=cleaned_sources,
                new_variant_ids=tuple(item.variant_id for _, _, item, _ in generated),
                context=context, prepared=prepared,
            )
        except Exception as exc:
            raise InvalidStateError(
                "size variants were saved but hero coverage is incomplete; retry the same request",
                details={"reason": "hero_coverage_incomplete"},
            ) from exc
        return SizeVariantsResult(result, assignments, final_hero_id)

    def _validate_addition(self, product, definition, style_id, variant):
        from core.product_types.validator import ProductValidator, ProductMediaEvidence, HeroImageEvidence, ImageEvidence
        if len(product.styles) > 1 and not definition.uniqueness.multiple_styles_allowed:
            raise _invalid("kind", "multiple_styles_not_allowed", "product type only allows one style")
        style = next(s for s in product.styles if s.style_id == style_id)
        # Existing revisions are immutable; validate the new branch against the
        # current type without forcing unrelated historical media to be replaced.
        if not variant.detail_media_refs:
            raise InvalidStateError(
                "the new variant must have at least one detail media reference",
                details={"field": "detail_media_refs", "reason": "detail_media_missing"},
            )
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


__all__ = ["STRUCTURE_OPERATION", "STRUCTURE_CONFIGURATION_OPERATION", "StructureCreateCommand", "StructureCreateResult",
           "ArchiveVariantCommand", "ArchiveVariantResult",
           "SizeVariantsCommand", "SizeVariantAssignment", "SizeVariantsResult", "SizeConfigurationCommand", "SizeConfigurationResult",
           "StructureHeroCoverage", "StructureArchiveGuard", "ProductStructureService", "normalize_display_name"]


class ProductStructurePrecondition:
    def __init__(self, products, service, sku_request, *, operation=STRUCTURE_OPERATION,
                 retire_variant_ids=(), archive_guard=None):
        self.products, self.service, self.sku_request = products, service, sku_request
        self.operation = operation
        self.retire_variant_ids = frozenset(retire_variant_ids)
        self.archive_guard = archive_guard

    def check(self, request, latest):
        if request.operation != self.operation or latest is None or latest.revision_id != request.parent_revision_id:
            raise ConflictError("product changed before structure edit", details={"reason":"revision_conflict"})
        original = self.products.get(latest.product_key,latest.revision_id)
        updated = product_from_json(request.snapshot.product_json.decode("utf-8"))
        new_ids = {v.variant_id for v in self.sku_request.variants} if self.sku_request is not None else set()
        old_ids = {v.variant_id for s in original.styles for v in s.variants}
        additions = [(s,v) for s in updated.styles for v in s.variants if v.variant_id not in old_ids]
        if len(additions) != len(new_ids) or {v.variant_id for _,v in additions} != new_ids:
            raise InvalidStateError("structure addition mismatch",details={"reason":"structure_content_drift"})
        updated_by_id = {v.variant_id: v for s in updated.styles for v in s.variants}
        original_by_id = {v.variant_id: v for s in original.styles for v in s.variants}
        if set(updated_by_id) != set(original_by_id) | new_ids:
            raise InvalidStateError("structure edit must preserve existing facts",details={"reason":"structure_content_drift"})
        old_style_ids = {s.style_id for s in original.styles}
        restored_styles = []
        for style in updated.styles:
            if style.style_id not in old_style_ids:
                continue
            restored_variants = []
            for variant in style.variants:
                if variant.variant_id in new_ids:
                    continue
                old = original_by_id.get(variant.variant_id)
                if old is None:
                    raise InvalidStateError("structure edit must preserve existing facts", details={"reason": "structure_content_drift"})
                if variant.variant_id in self.retire_variant_ids and variant.status is ItemStatus.ARCHIVED and old.status is ItemStatus.ACTIVE:
                    variant = replace(variant, status=old.status)
                restored_variants.append(variant)
            restored_styles.append(replace(style, variants=tuple(restored_variants)))
        restored = replace(updated, styles=tuple(restored_styles))
        if restored != original:
            raise InvalidStateError("structure edit must preserve existing facts",details={"reason":"structure_content_drift"})
        planned_by_id = {item.variant_id: item for item in self.sku_request.variants} if self.sku_request is not None else {}
        allocation = self.service._sku.get_product_allocation(original.product_key)
        if allocation is None:
            raise InvalidStateError("structure sku allocation missing", details={"reason": "structure_content_drift"})
        if self.sku_request is not None:
            for style, variant in additions:
                planned = planned_by_id.get(variant.variant_id)
                if planned is None or variant.variant_key != planned.variant_key or variant.sku is None or variant.sku.internal_sku != build_internal_sku(allocation.category_code, allocation.product_number, planned.basis):
                    raise InvalidStateError("structure sku mismatch",details={"reason":"structure_content_drift"})
                definition = self.service._product_types.require(updated.product_type_key,updated.adapter_version)
                self.service._validate_addition(updated,definition,style.style_id,variant)
        if self.retire_variant_ids:
            for variant_id in self.retire_variant_ids:
                current = updated_by_id.get(variant_id)
                if current is None or current.status is not ItemStatus.ARCHIVED:
                    raise InvalidStateError("retired variant status mismatch", details={"reason": "structure_content_drift"})
            if self.archive_guard is None or not isinstance(self.archive_guard, StructureArchiveGuard):
                raise InvalidStateError("structure archive guard is not configured", details={"reason": "required_dependencies_missing"})
            assignments = tuple(item for item in allocation.assignments if item.variant_id in self.retire_variant_ids)
            if {item.variant_id for item in assignments} != self.retire_variant_ids:
                raise InvalidStateError("structure sku allocation missing", details={"reason": "structure_content_drift"})
            self.archive_guard.check(product_key=original.product_key, variant_ids=tuple(sorted(self.retire_variant_ids)),
                                     assignments=assignments, context=request.context)
