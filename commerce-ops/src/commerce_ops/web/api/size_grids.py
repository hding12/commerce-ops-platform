"""HTTP DTOs and handlers for size-grid management; machine aliases reuse these routes."""
from __future__ import annotations

import json
from typing import Any, Literal, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, model_validator

from commerce_ops.application.contracts import Capability, ExecutionContext
from commerce_ops.web.deps import web_execution_context


@runtime_checkable
class SizeGridService(Protocol):
    def schema(self, context: ExecutionContext, account_key: str, category_id: str, template_attributes: dict[str, Any] | None = None) -> dict[str, Any]: ...
    def discover(self, context: ExecutionContext, account_key: str, category_id: str, *, grid_id: str | None = None, template_attributes: dict[str, Any] | None = None) -> dict[str, Any]: ...
    def get_grid(self, context: ExecutionContext, account_key: str, category_id: str, grid_id: str, template_attributes: dict[str, Any] | None = None, *, include_related_products: bool = False) -> dict[str, Any]: ...
    def create_draft(self, context: ExecutionContext, **kwargs: Any) -> dict[str, Any]: ...
    def get_draft(self, context: ExecutionContext, draft_id: str) -> dict[str, Any]: ...
    def patch_draft(self, context: ExecutionContext, draft_id: str, *, expected_version: int, changes: dict[str, Any]) -> dict[str, Any]: ...
    def preview(self, context: ExecutionContext, draft_id: str, *, expected_version: int) -> dict[str, Any]: ...
    def publish(self, context: ExecutionContext, draft_id: str, *, expected_version: int, preview_id: str) -> dict[str, Any]: ...
    def get_operation(self, context: ExecutionContext, operation_id: str) -> dict[str, Any]: ...
    def reconcile(self, context: ExecutionContext, operation_id: str, *, expected_version: int) -> dict[str, Any]: ...
    def managed(self, context: ExecutionContext, account_key: str, category_id: str) -> list[dict[str, Any]]: ...
    def import_managed(self, context: ExecutionContext, account_key: str, category_id: str, grid_id: str) -> dict[str, Any]: ...
    def set_enabled(self, context: ExecutionContext, account_key: str, grid_id: str, *, expected_version: int, enabled: bool) -> dict[str, Any]: ...
    def rename(self, context: ExecutionContext, account_key: str, category_id: str, grid_id: str, *, new_name: str, expected_remote_fingerprint: str) -> dict[str, Any]: ...
    def rename_managed(self, context: ExecutionContext, account_key: str, grid_id: str, *, new_name: str, expected_remote_fingerprint: str) -> dict[str, Any]: ...


class _StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=False)


class _SizeGridDraftBody(_StrictBody):
    channel_account_key: StrictStr = Field(min_length=1, max_length=128)
    category_id: StrictStr = Field(min_length=1, max_length=128)
    name: StrictStr = Field(min_length=1, max_length=200)
    template_attributes: dict[StrictStr, Any]
    rows: list[dict[StrictStr, Any]] = Field(min_length=1, max_length=200)
    measure_type: Literal["BODY_MEASURE", "CLOTHING_MEASURE"] | None = None

    @model_validator(mode="after")
    def validate_json_limits(self):
        _validate_draft_json(self.template_attributes, self.rows)
        return self


class _SizeGridDraftPatchBody(_StrictBody):
    expected_version: StrictInt = Field(ge=1)
    name: StrictStr | None = Field(default=None, min_length=1, max_length=200)
    template_attributes: dict[StrictStr, Any] | None = None
    rows: list[dict[StrictStr, Any]] | None = Field(default=None, min_length=1, max_length=200)
    measure_type: Literal["BODY_MEASURE", "CLOTHING_MEASURE"] | None = None

    @model_validator(mode="after")
    def has_change(self):
        if not any(key in self.model_fields_set for key in ("name", "template_attributes", "rows", "measure_type")):
            raise ValueError("at least one draft field must be provided")
        if any(key in self.model_fields_set and getattr(self, key) is None
               for key in ("name", "template_attributes", "rows")):
            raise ValueError("name, template_attributes, and rows cannot be null")
        _validate_draft_json(self.template_attributes, self.rows)
        return self


class _SizeGridVersionBody(_StrictBody):
    expected_version: StrictInt = Field(ge=1)


class _SizeGridPublishBody(_SizeGridVersionBody):
    preview_id: StrictStr = Field(min_length=1, max_length=200)


class _SizeGridManagedImportBody(_StrictBody):
    channel_account_key: StrictStr = Field(min_length=1, max_length=128)
    category_id: StrictStr = Field(min_length=1, max_length=128)
    grid_id: StrictStr = Field(min_length=1, max_length=128)


class _SizeGridManagedEnabledBody(_StrictBody):
    channel_account_key: StrictStr = Field(min_length=1, max_length=128)
    expected_version: StrictInt = Field(ge=1)
    enabled: StrictBool


class _SizeGridRenameBody(_StrictBody):
    channel_account_key: StrictStr = Field(min_length=1, max_length=128)
    expected_remote_fingerprint: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    new_name: StrictStr = Field(min_length=1, max_length=60)


def _validate_draft_json(template_attributes: dict[str, Any] | None,
                         rows: list[dict[str, Any]] | None) -> None:
    for field, value in (("template_attributes", template_attributes), ("rows", rows)):
        if value is None:
            continue
        if field == "template_attributes" and len(value) > 64:
            raise ValueError("template_attributes has too many fields")
        def inspect(item: Any, depth: int = 0) -> None:
            if depth > 12:
                raise ValueError(f"{field} nesting is too deep")
            if item is None or isinstance(item, (str, bool, int)):
                return
            if isinstance(item, float):
                if item != item or item in {float("inf"), float("-inf")}:
                    raise ValueError(f"{field} contains a non-finite number")
                return
            if isinstance(item, list):
                if len(item) > 200:
                    raise ValueError(f"{field} list is too large")
                for child in item:
                    inspect(child, depth + 1)
                return
            if isinstance(item, dict):
                if len(item) > 128:
                    raise ValueError(f"{field} object is too large")
                for key, child in item.items():
                    if not isinstance(key, str):
                        raise ValueError(f"{field} keys must be strings")
                    inspect(child, depth + 1)
                return
            raise ValueError(f"{field} must contain JSON values")
        inspect(value)
    encoded = json.dumps({"template_attributes": template_attributes, "rows": rows},
                         ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > 512_000:
        raise ValueError("size-grid draft body is too large")


def _template_attributes(raw: str | None) -> dict[str, Any]:
    if raw is None or raw == "":
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        from commerce_ops.application.contracts.errors import InvalidArgumentError
        raise InvalidArgumentError("template_attributes must be a JSON object", details={"field": "template_attributes", "reason": "invalid_json"}) from None
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        from commerce_ops.application.contracts.errors import InvalidArgumentError
        raise InvalidArgumentError("template_attributes must be a JSON object", details={"field": "template_attributes", "reason": "invalid_type"})
    try:
        _validate_draft_json(value, [])
    except ValueError:
        from commerce_ops.application.contracts.errors import InvalidArgumentError
        raise InvalidArgumentError("template_attributes is invalid", details={"field": "template_attributes", "reason": "invalid_json_value"}) from None
    return value


def _operation_public(value: dict[str, Any]) -> dict[str, Any]:
    status = value.get("status")
    next_action = "reconcile" if status in {"pending", "unknown"} else "view" if status == "succeeded" else "edit_and_preview"
    return {key: value.get(key) for key in ("id", "operation_id", "kind", "channel_account_key", "category_id",
            "grid_id", "draft_id", "status", "version", "grid", "error", "created_at", "updated_at")} | {"next_action": next_action}


def create_size_grids_router(service: SizeGridService) -> APIRouter:
    if not isinstance(service, SizeGridService):
        raise TypeError("size-grid service must satisfy SizeGridService")
    router = APIRouter(prefix="/api/v1/channel/size-grids", tags=["channel-size-grids"])

    @router.get("/schema", name="channel:size_grid_schema")
    def schema(channel_account_key: str, category_id: str,
               template_attributes: str | None = Query(default=None),
               context: ExecutionContext = Depends(web_execution_context)):
        return {"schema": service.schema(context, channel_account_key, category_id, _template_attributes(template_attributes))}

    @router.get("/search", name="channel:size_grid_search")
    def search(channel_account_key: str, category_id: str, grid_id: str | None = None,
               template_attributes: str | None = Query(default=None),
               context: ExecutionContext = Depends(web_execution_context)):
        result = service.discover(context, channel_account_key, category_id, grid_id=grid_id,
                                  template_attributes=_template_attributes(template_attributes))
        managed = {row["grid_id"]: row for row in service.managed(context, channel_account_key, category_id)}
        grids = []
        for raw in result["grids"]:
            grid = dict(raw)
            local = managed.get(grid.get("grid_id"))
            grid["managed"] = local is not None
            grid["enabled"] = local["enabled"] if local else True
            grid["version"] = local["version"] if local else None
            grid["remote_fingerprint"] = local["remote_fingerprint"] if local else None
            grids.append(grid)
        return {**result, "grids": grids}

    @router.get("/grids/{grid_id}", name="channel:size_grid")
    def get_grid(request: Request, grid_id: str, channel_account_key: str, category_id: str,
                 template_attributes: str | None = Query(default=None),
                 context: ExecutionContext = Depends(web_execution_context)):
        attributes = _template_attributes(template_attributes)
        machine_scopes = getattr(request.state, "machine_scopes", None)
        if machine_scopes is None:
            include_related_products = (context.has_capability(Capability.READ)
                                        and context.has_capability(Capability.CHANNEL_SYNC))
        else:
            include_related_products = {"size_grid.read", "catalog.read", "channel.read"} <= set(machine_scopes)
        grid = service.get_grid(context, channel_account_key, category_id, grid_id, attributes,
                                include_related_products=include_related_products)
        return {"grid": {**grid, "template_attributes": attributes,
                          "related_products_visible": include_related_products}}

    @router.post("/drafts", name="channel:size_grid_drafts")
    def create_draft(body: _SizeGridDraftBody, context: ExecutionContext = Depends(web_execution_context)):
        draft = service.create_draft(context, account_key=body.channel_account_key, category_id=body.category_id,
            name=body.name, template_attributes=body.template_attributes, rows=body.rows, measure_type=body.measure_type)
        return {"draft": draft}

    @router.get("/drafts/{draft_id}", name="channel:size_grid_draft")
    def get_draft(draft_id: str, context: ExecutionContext = Depends(web_execution_context)):
        return {"draft": service.get_draft(context, draft_id)}

    @router.patch("/drafts/{draft_id}", name="channel:size_grid_draft_patch")
    def patch_draft(draft_id: str, body: _SizeGridDraftPatchBody,
                    context: ExecutionContext = Depends(web_execution_context)):
        changes = {key: getattr(body, key) for key in ("name", "template_attributes", "rows", "measure_type")
                   if key in body.model_fields_set}
        return {"draft": service.patch_draft(context, draft_id, expected_version=body.expected_version, changes=changes)}

    @router.post("/drafts/{draft_id}/preview", name="channel:size_grid_preview")
    def preview(draft_id: str, body: _SizeGridVersionBody,
                context: ExecutionContext = Depends(web_execution_context)):
        return service.preview(context, draft_id, expected_version=body.expected_version)

    @router.post("/drafts/{draft_id}/publish", name="channel:size_grid_publish")
    def publish(draft_id: str, body: _SizeGridPublishBody,
                context: ExecutionContext = Depends(web_execution_context)):
        return {"operation": _operation_public(service.publish(context, draft_id,
            expected_version=body.expected_version, preview_id=body.preview_id))}

    @router.get("/operations/{operation_id}", name="channel:size_grid_operation")
    def get_operation(operation_id: str, context: ExecutionContext = Depends(web_execution_context)):
        return {"operation": _operation_public(service.get_operation(context, operation_id))}

    @router.post("/operations/{operation_id}/reconcile", name="channel:size_grid_reconcile")
    def reconcile(operation_id: str, body: _SizeGridVersionBody,
                  context: ExecutionContext = Depends(web_execution_context)):
        return {"operation": _operation_public(service.reconcile(context, operation_id,
            expected_version=body.expected_version))}

    @router.get("/managed", name="channel:size_grid_managed")
    def managed(channel_account_key: str, category_id: str,
                context: ExecutionContext = Depends(web_execution_context)):
        return {"items": service.managed(context, channel_account_key, category_id)}

    @router.post("/managed", name="channel:size_grid_managed_import")
    def import_managed(body: _SizeGridManagedImportBody,
                       context: ExecutionContext = Depends(web_execution_context)):
        return {"item": service.import_managed(context, body.channel_account_key, body.category_id, body.grid_id)}

    @router.patch("/managed/{grid_id}", name="channel:size_grid_managed_set_enabled")
    def set_enabled(grid_id: str, body: _SizeGridManagedEnabledBody,
                    context: ExecutionContext = Depends(web_execution_context)):
        return {"item": service.set_enabled(context, body.channel_account_key, grid_id,
            expected_version=body.expected_version, enabled=body.enabled)}

    @router.post("/grids/{grid_id}/rename", name="channel:size_grid_rename")
    def rename(grid_id: str, body: _SizeGridRenameBody,
               context: ExecutionContext = Depends(web_execution_context)):
        return {"operation": _operation_public(service.rename_managed(context, body.channel_account_key, grid_id,
            new_name=body.new_name, expected_remote_fingerprint=body.expected_remote_fingerprint))}

    return router


__all__ = ["SizeGridService", "create_size_grids_router"]
