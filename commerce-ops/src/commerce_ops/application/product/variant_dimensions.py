"""Narrow mutation for correcting an existing variant's color and/or size."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from core.v2 import ItemStatus, Product, ProductStatus, VariantDims, product_from_json
from core.v2.errors import InvalidArgumentError as CoreInvalidArgumentError, ValidationFailedError as CoreValidationFailedError
from core.v2.media_identity import media_group_id
from ..contracts import (Capability, ConflictError, ExecutionContext, InvalidArgumentError,
    InvalidStateError, NotFoundError, PermissionDeniedError, RevisionMetadataRepository,
    RevisionSnapshotRepository)
from ..contracts._tokens import clean_free_text, clean_required_token
from ..mutation.contracts import MutationRequest, MutationResult
from ..mutation.executor import MutationExecutor, MutationPreconditionChecker

OPERATION = "product.variant-dimensions.update"

def _invalid(field: str, reason: str, message: str):
    return InvalidArgumentError(message, details={"field": field, "reason": reason})

@dataclass(frozen=True, slots=True, repr=False)
class VariantDimensionsCommand:
    product_key: str
    variant_id: str
    expected_revision_id: str
    dimensions: dict[str, str | None]
    change_reason: str
    def __post_init__(self):
        for key in ("product_key", "variant_id", "expected_revision_id"):
            object.__setattr__(self, key, clean_required_token(getattr(self, key), field=key))
        if type(self.dimensions) is not dict or not self.dimensions or set(self.dimensions) - {"color", "size"}:
            raise _invalid("dimensions", "invalid_fields", "dimensions must contain color and/or size")
        dims = {}
        for key, value in self.dimensions.items():
            if value is not None and type(value) is not str:
                raise _invalid(f"dimensions.{key}", "invalid_type", "dimension must be text or null")
            dims[key] = value
        object.__setattr__(self, "dimensions", MappingProxyType(dims))
        reason = clean_free_text(self.change_reason, field="change_reason")
        if reason is None: raise _invalid("change_reason", "required", "change_reason is required")
        object.__setattr__(self, "change_reason", reason)
    def __repr__(self): return "VariantDimensionsCommand(<redacted>)"

@dataclass(frozen=True, slots=True)
class VariantDimensionsResult:
    mutation: MutationResult
    variant_id: str
    color: str | None
    size: str | None
    def to_public(self):
        return {"revision_id": self.mutation.revision_id, "variant_id": self.variant_id,
                "dimensions": {"color": self.color, "size": self.size}, "replayed": self.mutation.replayed}

@runtime_checkable
class Reader(Protocol):
    def get(self, product_key: str, revision_id: str) -> Product | None: ...

@runtime_checkable
class HeroReader(Protocol):
    def list(self, product_key: str): ...

def _check_media_regroup(product, style, old, new, hero_repository):
    old_group,new_group=media_group_id(style.style_id,old),media_group_id(style.style_id,new)
    if old_group == new_group:
        return
    groups={old_group,new_group}
    # Style projects the effective shared list onto each Variant. Carry that
    # immutable ordered list into the corrected colour; the original group and
    # all its other members stay untouched. Never overwrite a destination list.
    destination = style.shared_detail_media.get(new_group)
    neighbours = tuple(v for v in style.variants
        if v.variant_id != old.variant_id and v.status is ItemStatus.ACTIVE
        and media_group_id(style.style_id, v) == new_group)
    if ((destination is not None and destination != old.detail_media_refs)
            or any(v.detail_media_refs != old.detail_media_refs for v in neighbours)):
        raise ConflictError("target colour group has different detail images",
            details={"reason":"shared_media_target_conflict"})
    for hero in hero_repository.list(product.product_key):
        if any(getattr(binding,"media_group_id",None) in groups for binding in getattr(hero,"group_bindings",())):
            raise ConflictError("color change requires hero media regrouping",details={"reason":"shared_media_regroup_required"})

class Precondition:
    def __init__(self, reader, revision_id, variant_id, expected, proposed, hero_repository):
        self.reader,self.revision_id,self.variant_id,self.expected,self.proposed,self.hero_repository=reader,revision_id,variant_id,expected,proposed,hero_repository
    def check(self, request: MutationRequest, latest):
        if request.operation != OPERATION: raise ConflictError("invalid dimensions mutation", details={"reason":"dimensions_scope_violation"})
        if latest is None or latest.revision_id != self.revision_id: raise ConflictError("Product revision changed", details={"field":"expected_revision_id","reason":"revision_conflict"})
        current=self.reader.get(request.snapshot.product_key,self.revision_id)
        if not isinstance(current,Product): raise NotFoundError("Product does not exist",details={"reason":"revision_missing"})
        if current.status is ProductStatus.ARCHIVED: raise InvalidStateError("restore archived Product before editing",details={"reason":"archived"})
        found=[v for s in current.styles for v in s.variants if v.variant_id==self.variant_id]
        if len(found)!=1 or found[0] != self.expected: raise ConflictError("variant changed before save",details={"field":"variant_id","reason":"variant_conflict"})
        owner=next(s for s in current.styles if any(v.variant_id==self.variant_id for v in s.variants))
        _check_media_regroup(current,owner,found[0],replace(found[0],dimensions=self.proposed.dimensions),self.hero_repository)
        try: proposed=product_from_json(request.snapshot.product_json.decode())
        except Exception: raise InvalidStateError("invalid Product snapshot",details={"reason":"snapshot_invalid"}) from None
        # Rebuild the permitted value from the lock-time persisted variant so
        # callers cannot smuggle SKU/name/status changes through the snapshot.
        changed_variant=replace(found[0],dimensions=self.proposed.dimensions)
        styles=[]
        for style in current.styles:
            variants=tuple(changed_variant if v.variant_id==self.variant_id else v for v in style.variants)
            styles.append(replace(style,variants=variants))
        expected=Product(current.product_id,current.product_key,current.name,product_type_key=current.product_type_key,
            adapter_version=current.adapter_version,legacy_key=current.legacy_key,status=current.status,fields=current.fields,
            styles=tuple(styles),supplementary_facts=current.supplementary_facts,source_description=current.source_description,
            size_measurements=current.size_measurements)
        if proposed != expected or request.snapshot.media_manifest_sha256 != latest.media_manifest_sha256:
            raise ConflictError("dimensions update changed data outside its scope",details={"reason":"dimensions_scope_violation"})

class VariantDimensionsService:
    def __init__(self, *, product_reader, revision_metadata, snapshot_repository, executor_factory, intent_repository, hero_repository):
        if (not isinstance(product_reader, Reader)
                or not isinstance(revision_metadata, RevisionMetadataRepository)
                or not isinstance(snapshot_repository, RevisionSnapshotRepository)
                or not callable(executor_factory)
                or not isinstance(hero_repository, HeroReader)):
            raise _invalid("dependencies", "dependency_invalid", "dimensions dependencies are not configured")
        self.reader,self.metadata,self.snapshots,self.executor_factory,self.intents,self.heroes=product_reader,revision_metadata,snapshot_repository,executor_factory,intent_repository,hero_repository
    def update(self, command: VariantDimensionsCommand, context: ExecutionContext):
        _, _, request, checker, factory = self.prepare_edit(command, context)
        result = factory(checker).execute(request)
        return VariantDimensionsResult(result, command.variant_id, checker.proposed.dimensions.color, checker.proposed.dimensions.size)

    def prepare_edit(self, command, context):
        if not isinstance(command,VariantDimensionsCommand): raise _invalid("command","invalid_type","invalid command")
        if not isinstance(context,ExecutionContext) or not context.has_capability(Capability.PRODUCT_WRITE): raise PermissionDeniedError("product.write required",details={"reason":"product_write_required"})
        md=self.metadata.get(command.expected_revision_id)
        if md is None or md.product_key != command.product_key: raise ConflictError("revision mismatch",details={"reason":"revision_conflict"})
        product=self.reader.get(command.product_key,command.expected_revision_id)
        if not isinstance(product,Product): raise NotFoundError("Product does not exist",details={"reason":"revision_missing"})
        matches=[(s,v) for s in product.styles for v in s.variants if v.variant_id==command.variant_id]
        if len(matches)!=1: raise NotFoundError("variant does not exist",details={"reason":"variant_missing"})
        style,old=matches[0]
        if style.status is not ItemStatus.ACTIVE or old.status is not ItemStatus.ACTIVE: raise InvalidStateError("only active variants can be changed",details={"reason":"variant_inactive"})
        try:
            dimensions=VariantDims(color=command.dimensions.get("color",old.dimensions.color),size=command.dimensions.get("size",old.dimensions.size))
        except CoreInvalidArgumentError as exc:
            raise _invalid(str(exc.details.get("field","dimensions")),str(exc.details.get("reason","invalid_value")),"invalid variant dimensions") from None
        if any(v.variant_id!=old.variant_id and v.status is ItemStatus.ACTIVE and (v.dimensions.color,v.dimensions.size)==(dimensions.color,dimensions.size) for v in style.variants):
            raise ConflictError("active variant with these dimensions already exists",details={"reason":"variant_identity_conflict"})
        updated=replace(old,dimensions=dimensions)
        idem=context.idempotency_key
        if not idem: raise _invalid("idempotency_key","required","idempotency key required")
        mutation_id="variant-dimensions-"+hashlib.sha256(f"{command.product_key}:{command.variant_id}:{idem}".encode()).hexdigest()[:32]
        stored=self.intents.get(mutation_id) if hasattr(self.intents,"get") else None
        if stored is None:
            _check_media_regroup(product,style,old,updated,self.heroes)
        if stored is not None: context=replace(context,request_id=stored.context.request_id)
        rid=hashlib.sha256((command.expected_revision_id+":"+OPERATION+":"+command.variant_id+":"+idem).encode()).hexdigest()
        styles=tuple(replace(s,variants=tuple(updated if v.variant_id==old.variant_id else v for v in s.variants)) for s in product.styles)
        try:
            changed=Product(product.product_id,product.product_key,product.name,product_type_key=product.product_type_key,adapter_version=product.adapter_version,legacy_key=product.legacy_key,status=product.status,fields=product.fields,styles=styles,supplementary_facts=product.supplementary_facts,source_description=product.source_description,size_measurements=product.size_measurements)
        except CoreValidationFailedError as exc:
            raise _invalid("dimensions","domain_rule_violation","variant dimensions violate Product domain rules") from None
        try: snapshot=self.snapshots.make_snapshot(changed,rid)
        except (CoreInvalidArgumentError,CoreValidationFailedError): raise _invalid("dimensions","domain_rule_violation","variant dimensions violate Product domain rules") from None
        req=MutationRequest(mutation_id=mutation_id,operation=OPERATION,context=context,snapshot=snapshot,revision_number=md.revision_number+1,parent_revision_id=command.expected_revision_id,change_reason=command.change_reason,restored_from_revision_id=None)
        checker = Precondition(self.reader, command.expected_revision_id, old.variant_id, old, updated, self.heroes)
        return product, changed, req, checker, self.executor_factory
