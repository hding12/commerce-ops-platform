"""正式商品 Style/Variant 结构追加 API。"""
from __future__ import annotations

from typing import Any, Literal, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError

from commerce_ops.application.contracts import ExecutionContext, InvalidArgumentError, Role
from commerce_ops.application.product.query import ordinary_product
from commerce_ops.application.product.structure import (
    ProductStructureService, ArchiveVariantCommand, SizeVariantsCommand, SizeConfigurationCommand, StructureCreateCommand,
)
from ..deps import web_execution_context


class _StructureBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision_id: str = Field(min_length=1)
    kind: Literal["style", "variant"]
    style_id: str | None = None
    style_key: str | None = None
    name_es: str | None = None
    variant_name_es: str | None = None
    dimensions: dict[str, str | None] = Field(default_factory=dict)
    fields: dict[str, Any] = Field(default_factory=dict)
    media_sha256: list[str] = Field(default_factory=list)
    change_reason: str | None = None


class _SizeVariantsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision_id: StrictStr = Field(min_length=1)
    source_variant_ids: list[StrictStr] = Field(min_length=1, max_length=200)
    sizes: list[StrictStr] = Field(min_length=1, max_length=200)
    hero_version_id: StrictStr = Field(min_length=1)


class _SizeConfigurationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision_id: StrictStr = Field(min_length=1)
    source_variant_ids: list[StrictStr] = Field(min_length=1, max_length=200)
    sizes: list[StrictStr] = Field(min_length=1, max_length=200)
    hero_version_id: StrictStr = Field(min_length=1)
    source_colors: dict[StrictStr, StrictStr] = Field(default_factory=dict)
    retire_variant_ids: list[StrictStr] = Field(default_factory=list, max_length=200)


class _ArchiveVariantBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision_id: StrictStr = Field(min_length=1)
    variant_id: StrictStr = Field(min_length=1)
    change_reason: StrictStr = Field(min_length=1)


@runtime_checkable
class ProductStructureApiService(Protocol):
    def options(self, product_key: str, context: ExecutionContext) -> dict[str, Any]: ...
    def create(self, command: StructureCreateCommand, context: ExecutionContext) -> Any: ...
    def expand_sizes(self, command: SizeVariantsCommand, context: ExecutionContext) -> Any: ...
    def configure_sizes(self, command: SizeConfigurationCommand, context: ExecutionContext) -> Any: ...
    def archive_variant(self, command: ArchiveVariantCommand, context: ExecutionContext) -> Any: ...


def _parse(body: dict[str, Any]) -> StructureCreateCommand:
    try:
        parsed = _StructureBody.model_validate(body)
    except ValidationError as exc:
        first = exc.errors(include_url=False)[0] if exc.errors(include_url=False) else {}
        loc = first.get("loc") or ("payload",)
        field = str(loc[-1])
        reason = "missing" if first.get("type") == "missing" else "request_invalid"
        raise InvalidArgumentError("invalid structure payload", details={"field": field, "reason": reason}) from None
    return StructureCreateCommand(
        product_key="", expected_revision_id=parsed.expected_revision_id, kind=parsed.kind,
        style_id=parsed.style_id, style_key=parsed.style_key, name_es=parsed.name_es,
        variant_name_es=parsed.variant_name_es, dimensions=parsed.dimensions,
        fields=parsed.fields, media_sha256=tuple(parsed.media_sha256), change_reason=parsed.change_reason,
    )


def _parse_size_variants(body: dict[str, Any]) -> SizeVariantsCommand:
    try:
        parsed = _SizeVariantsBody.model_validate(body)
    except ValidationError as exc:
        first = exc.errors(include_url=False)[0] if exc.errors(include_url=False) else {}
        loc = first.get("loc") or ("payload",)
        field = str(loc[-1])
        reason = "missing" if first.get("type") == "missing" else "request_invalid"
        raise InvalidArgumentError("invalid size variants payload", details={"field": field, "reason": reason}) from None
    return SizeVariantsCommand(
        product_key="", expected_revision_id=parsed.expected_revision_id,
        source_variant_ids=tuple(parsed.source_variant_ids), sizes=tuple(parsed.sizes),
        hero_version_id=parsed.hero_version_id,
    )


def _parse_size_configuration(body: dict[str, Any]) -> SizeConfigurationCommand:
    try:
        parsed = _SizeConfigurationBody.model_validate(body)
    except ValidationError as exc:
        first = exc.errors(include_url=False)[0] if exc.errors(include_url=False) else {}
        loc = first.get("loc") or ("payload",)
        field = str(loc[-1])
        reason = "missing" if first.get("type") == "missing" else "request_invalid"
        raise InvalidArgumentError("invalid size configuration payload", details={"field": field, "reason": reason}) from None
    return SizeConfigurationCommand(
        product_key="", expected_revision_id=parsed.expected_revision_id,
        source_variant_ids=tuple(parsed.source_variant_ids), sizes=tuple(parsed.sizes),
        hero_version_id=parsed.hero_version_id, source_colors=dict(parsed.source_colors),
        retire_variant_ids=tuple(parsed.retire_variant_ids),
    )


def _parse_archive_variant(body: dict[str, Any]) -> ArchiveVariantCommand:
    try:
        parsed = _ArchiveVariantBody.model_validate(body)
    except ValidationError as exc:
        first = exc.errors(include_url=False)[0] if exc.errors(include_url=False) else {}
        loc = first.get("loc") or ("payload",)
        field = str(loc[-1])
        reason = "missing" if first.get("type") == "missing" else "request_invalid"
        raise InvalidArgumentError("invalid archive variant payload", details={"field": field, "reason": reason}) from None
    return ArchiveVariantCommand(
        product_key="", expected_revision_id=parsed.expected_revision_id,
        variant_id=parsed.variant_id, change_reason=parsed.change_reason,
    )


def create_product_structure_router(service: ProductStructureApiService) -> APIRouter:
    if not isinstance(service, ProductStructureApiService):
        raise TypeError("service must implement ProductStructureApiService")
    router = APIRouter(prefix="/api/v1/products/{product_key}/structure", tags=["product-structure"])

    @router.get("/options", name="product-structure:options")
    async def options(product_key: str, ctx: ExecutionContext = Depends(web_execution_context)) -> dict[str, Any]:
        return {"data": await run_in_threadpool(service.options, product_key, ctx)}

    facts = getattr(service, "facts", None)
    if callable(facts):
        @router.get("/facts", name="product-structure:facts")
        async def get_facts(product_key: str, request: Request, ctx: ExecutionContext = Depends(web_execution_context)) -> dict[str, Any]:
            data = await run_in_threadpool(facts, product_key, ctx)
            if getattr(request.state, "machine_scopes", None) is not None and request.state.role != Role.ADMIN:
                data = {**data, "product": ordinary_product(data["product"])}
            return {"data": data}

    @router.post("", name="product-structure:create")
    async def create(
        product_key: str,
        request: Request,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception as exc:
            raise InvalidArgumentError("invalid structure payload", details={"field": "payload", "reason": "invalid_json"}) from None
        if not isinstance(body, dict):
            raise InvalidArgumentError("structure payload must be an object", details={"field": "payload", "reason": "invalid_type"})
        command = _parse(body)
        command = StructureCreateCommand(
            product_key=product_key, expected_revision_id=command.expected_revision_id,
            kind=command.kind, style_id=command.style_id, style_key=command.style_key,
            name_es=command.name_es, variant_name_es=command.variant_name_es,
            dimensions=command.dimensions, fields=command.fields,
            media_sha256=command.media_sha256, change_reason=command.change_reason,
        )
        result = await run_in_threadpool(service.create, command, ctx)
        public = result.to_public() if hasattr(result, "to_public") else result
        return {"data": public}

    @router.post("/size-variants")
    async def expand_sizes(
        product_key: str,
        request: Request,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            raise InvalidArgumentError("invalid size variants payload", details={"field": "payload", "reason": "invalid_json"}) from None
        if not isinstance(body, dict):
            raise InvalidArgumentError("size variants payload must be an object", details={"field": "payload", "reason": "invalid_type"})
        command = _parse_size_variants(body)
        command = SizeVariantsCommand(
            product_key=product_key, expected_revision_id=command.expected_revision_id,
            source_variant_ids=command.source_variant_ids, sizes=command.sizes,
            hero_version_id=command.hero_version_id,
        )
        result = await run_in_threadpool(service.expand_sizes, command, ctx)
        public = result.to_public() if hasattr(result, "to_public") else result
        return {"data": public}

    @router.post("/configure-sizes", name="product-structure:configure_sizes")
    async def configure_sizes(
        product_key: str,
        request: Request,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            raise InvalidArgumentError("invalid size configuration payload", details={"field": "payload", "reason": "invalid_json"}) from None
        if not isinstance(body, dict):
            raise InvalidArgumentError("size configuration payload must be an object", details={"field": "payload", "reason": "invalid_type"})
        command = _parse_size_configuration(body)
        command = SizeConfigurationCommand(
            product_key=product_key, expected_revision_id=command.expected_revision_id,
            source_variant_ids=command.source_variant_ids, sizes=command.sizes,
            hero_version_id=command.hero_version_id, source_colors=command.source_colors,
            retire_variant_ids=command.retire_variant_ids,
        )
        result = await run_in_threadpool(service.configure_sizes, command, ctx)
        public = result.to_public() if hasattr(result, "to_public") else result
        return {"data": public}

    @router.post("/archive-variant")
    async def archive_variant(
        product_key: str,
        request: Request,
        ctx: ExecutionContext = Depends(web_execution_context),
    ) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            raise InvalidArgumentError("invalid archive variant payload", details={"field": "payload", "reason": "invalid_json"}) from None
        if not isinstance(body, dict):
            raise InvalidArgumentError("archive variant payload must be an object", details={"field": "payload", "reason": "invalid_type"})
        command = _parse_archive_variant(body)
        command = ArchiveVariantCommand(
            product_key=product_key, expected_revision_id=command.expected_revision_id,
            variant_id=command.variant_id, change_reason=command.change_reason,
        )
        result = await run_in_threadpool(service.archive_variant, command, ctx)
        public = result.to_public() if hasattr(result, "to_public") else result
        return {"data": public}

    return router


__all__ = ["ProductStructureApiService", "create_product_structure_router"]
