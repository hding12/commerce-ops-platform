"""安装受限机器别名，并复用已装配的浏览器 APIRoute handler。"""
from __future__ import annotations

from typing import Annotated, Any, Union

from fastapi import FastAPI
from fastapi.routing import APIRoute
from pydantic import Field, TypeAdapter
from commerce_ops.application.contracts import ConfigurationError

from commerce_ops.application.system.machine_operations import (
    MACHINE_OPERATIONS,
    MachineOperation,
    with_route_contract,
)


def _path_alias(path: str) -> str | None:
    if not path.startswith("/api/v1/"):
        return None
    return "/machine/v1" + path[len("/api/v1"):]


def _merge_schemas(*schemas: dict[str, Any]) -> dict[str, Any]:
    definitions: dict[str, Any] = {}
    roots: list[dict[str, Any]] = []
    for schema in schemas:
        schema = dict(schema)
        definitions.update(schema.pop("$defs", {}))
        roots.append(schema)
    result: dict[str, Any] = roots[0] if len(roots) == 1 else {"oneOf": roots}
    if definitions:
        result["$defs"] = definitions
    return result


def _input_schema(operation: MachineOperation, route: Any) -> dict[str, Any] | None:
    module_globals = route.endpoint.__globals__
    if operation.name == "products.sales_packaging_save":
        common = {
            "packaging_id": {"type": ["string", "null"], "minLength": 1},
            "expected_version": {"type": "integer", "minimum": 0},
            "expected_product_revision_id": {"type": "string", "minLength": 1},
            "base_unit_confirmed": {"type": "boolean", "default": False},
        }
        uniform = {"type": "object", "additionalProperties": False, "properties": {
            **common,
            "kind": {"type": "string", "const": "uniform"},
            "units_per_sale": {"type": "integer", "minimum": 2, "maximum": 2147483647},
            "internal_skus": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "string", "minLength": 1}},
            "hero_version_id": {"type": ["string", "null"], "minLength": 1},
        }, "required": ["internal_skus", "hero_version_id", "expected_version", "expected_product_revision_id"]}
        fixed_bundle = {"type": "object", "additionalProperties": False, "properties": {
            **common,
            "kind": {"type": "string", "const": "fixed_bundle"},
            "name": {"type": "string", "minLength": 1},
            "components": {"type": "array", "minItems": 1, "items": {
                "type": "object", "additionalProperties": False,
                "properties": {"internal_sku": {"type": "string", "minLength": 1},
                               "quantity": {"type": "integer", "minimum": 1, "maximum": 2147483647}},
                "required": ["internal_sku", "quantity"],
            }},
            "hero_sha256": {"type": ["string", "null"], "pattern": "^[0-9a-f]{64}$"},
            "detail_sha256s": {"type": "array", "uniqueItems": True, "items": {"type": "string", "pattern": "^[0-9a-f]{64}$"}},
        }, "required": ["kind", "name", "components", "hero_sha256", "detail_sha256s", "expected_version", "expected_product_revision_id"]}
        return {"oneOf": [uniform, fixed_bundle]}
    if operation.name == "products.sales_packaging_active":
        return {"type": "object", "additionalProperties": False, "properties": {
            "active": {"type": "boolean"},
            "expected_version": {"type": "integer", "minimum": 0},
            "expected_product_revision_id": {"type": "string", "minLength": 1},
            "base_unit_confirmed": {"type": "boolean", "default": False},
        }, "required": ["active", "expected_version", "expected_product_revision_id"]}
    if operation.name == "intake.create":
        return {"type": "object", "additionalProperties": False, "properties": {
            "description": {"type": "string"},
            "files": {"type": "array", "items": {"type": "string", "format": "binary"}},
        }, "required": [], "x-form-validation": "description or at least one file"}
    if operation.name == "media.gallery_upload":
        return {"type": "object", "additionalProperties": False, "properties": {
            "file": {"type": "string", "format": "binary"},
        }, "required": ["file"], "x-form-validation": "exactly one file; no other fields"}
    if operation.name == "products.management_archive":
        return {"type": "object", "additionalProperties": False, "properties": {
            "expected_revision_id": {"type": "string", "minLength": 1},
            "action": {"type": "string", "const": "archive"},
            "change_reason": {"type": "string", "minLength": 1},
        }, "required": ["expected_revision_id", "action", "change_reason"]}
    if operation.name == "products.source_description_update":
        return {"type": "object", "additionalProperties": False, "properties": {
            "expected_revision_id": {"type": "string", "minLength": 1},
            "source_description": {"type": ["string", "null"]},
            "change_reason": {"type": "string", "minLength": 1},
        }, "required": ["expected_revision_id", "source_description", "change_reason"]}
    if operation.name == "products.facts_update":
        from commerce_ops.application.intake.generic_adapter import GENERIC_FACT_PRIMARY_FIELDS
        common = {
            "expected_revision_id": {"type": "string", "minLength": 1},
            "key": {"type": "string", "enum": [row[0] for row in GENERIC_FACT_PRIMARY_FIELDS]},
            "state": {"type": "string", "const": "value"},
            "value": {"type": "object", "additionalProperties": False,
                "properties": {"value": {"type": "string", "minLength": 1},
                               "locale": {"type": "string", "const": "es-CL"}},
                "required": ["value", "locale"]},
            "change_reason": {"type": "string", "minLength": 1},
        }
        return {"oneOf": [
            {"type": "object", "additionalProperties": False,
             "properties": {**common, "target": {"const": "product", "type": "string"}},
             "required": [*common, "target"]},
            {"type": "object", "additionalProperties": False,
             "properties": {**common, "target": {"const": "style", "type": "string"},
                            "style_id": {"type": "string", "minLength": 1}},
             "required": [*common, "target", "style_id"]},
        ]}
    if operation.name == "products.variant_dimensions_update":
        return {"type": "object", "additionalProperties": False, "properties": {
            "expected_revision_id": {"type": "string", "minLength": 1},
            "dimensions": {"type": "object", "additionalProperties": False, "minProperties": 1,
                "properties": {"color": {"type": ["string", "null"], "minLength": 1},
                               "size": {"type": ["string", "null"], "minLength": 1}}},
            "change_reason": {"type": "string", "minLength": 1},
        }, "required": ["expected_revision_id", "dimensions", "change_reason"]}
    if operation.name == "products.text_fields_update":
        return {"type": "object", "additionalProperties": False, "properties": {
            "expected_revision_id": {"type": "string", "minLength": 1},
            "field_key": {"type": "string", "minLength": 1},
            "value": {"type": "string", "minLength": 1},
            "change_reason": {"type": "string", "minLength": 1},
        }, "required": ["expected_revision_id", "field_key", "value", "change_reason"]}
    if operation.name == "intake.review":
        string = {"type": "string"}
        action_specs = {
            "create_manual_proposal": ({
                "name_es": string, "product_key_candidate": string, "style_name": string,
                "variant_name": string, "product_type_key": string,
            }, ["name_es", "product_key_candidate", "style_name", "variant_name", "product_type_key"]),
            "edit_field": ({
                "field_key": string, "value_json": string,
                "scope": {"type": "string", "enum": ["product", "style", "variant"]},
                "style_id": string, "variant_id": string,
            }, ["field_key", "value_json", "scope"]),
            "edit_variant_color": ({"variant_id": string, "current": {"anyOf": [
                {"type": "null"}, {"type": "object", "additionalProperties": False,
                 "properties": {"code": string, "label_es": string}, "required": ["code", "label_es"]},
            ]}}, ["variant_id", "current"]),
            "edit_variant_size": ({"variant_id": string, "current": {"anyOf": [
                {"type": "null"}, {"type": "object", "additionalProperties": False,
                 "properties": {"code": string, "label_es": string}, "required": ["code", "label_es"]},
            ]}}, ["variant_id", "current"]),
            "assign_media": ({"media_id": string, "variant_id": string, "role": string},
                             ["media_id", "variant_id", "role"]),
            "assign_detail_media_batch": ({"media_id": string, "variant_ids": {
                "type": "array", "minItems": 1, "items": string,
            }}, ["media_id", "variant_ids"]),
        }
        variants = []
        for action, (properties, required) in action_specs.items():
            variants.append({
                "type": "object", "additionalProperties": False,
                "properties": {
                    "expected_version": {"type": "integer", "minimum": 0},
                    "action": {"type": "string", "const": action},
                    "params": {"type": "object", "additionalProperties": False,
                               "properties": properties, "required": required},
                }, "required": ["expected_version", "action", "params"],
            })
        return {"oneOf": variants}
    # Product structure handlers read JSON through Request, so FastAPI has no
    # body_field to introspect. Explicitly registered structure operations
    # receive their existing strict request contracts here.
    if operation.name in {"products.configure_sizes", "products.structure_create"}:
        adapter = module_globals.get("_SizeConfigurationBody" if operation.name == "products.configure_sizes" else "_StructureBody")
        schema = getattr(adapter, "model_json_schema", None)
        return schema() if callable(schema) else None
    if route.body_field is None:
        return None
    adapters: dict[str, tuple[str, ...]] = {
        "channel.family_append_preview": ("Preview",),
        "channel.family_append_confirm": ("Confirm",),
        "channel.family_append_reconcile": ("Empty",),
        "channel.hero_preview": ("Preview",),
        "channel.hero_confirm": ("Confirm",),
        "channel.hero_reconcile": ("Empty",),
        "channel.prices": ("_PRICE_ADAPTER",),
        "channel.ai_suggestions": ("_AI_ADAPTER",),
        "channel.ai_attribute_evidence": ("_ATTRIBUTE_EVIDENCE_ADAPTER",),
        "channel.ai_optional_attributes": ("_OPTIONAL_ATTRIBUTES_ADAPTER",),
        "channel.plans": ("_DRAFT_ADAPTER", "_CLONE_ADAPTER"),
        "channel.plan_patch": ("_DRAFT_ADAPTER",),
        "channel.plan_actions": ("_PLAN_ACTION_ADAPTER",),
        "channel.media_actions": ("_MEDIA_ACTION_ADAPTER",),
        "channel.submission_actions": ("_SUBMISSION_ACTION_ADAPTER",),
        "channel.size_grid_drafts": ("_SizeGridDraftBody",),
        "channel.size_grid_draft_patch": ("_SizeGridDraftPatchBody",),
        "channel.size_grid_preview": ("_SizeGridVersionBody",),
        "channel.size_grid_publish": ("_SizeGridPublishBody",),
        "channel.size_grid_reconcile": ("_SizeGridVersionBody",),
        "channel.size_grid_managed_import": ("_SizeGridManagedImportBody",),
        "channel.size_grid_managed_set_enabled": ("_SizeGridManagedEnabledBody",),
            "channel.size_grid_rename": ("_SizeGridRenameBody",),
            "channel.external_listing_association_preview": ("_PreviewBody",),
            "channel.external_listing_association_confirm": ("_ConfirmBody",),
        "channel.content_read": ("_Read",),
        "channel.content_preview": ("_Preview",),
        "channel.content_confirm": ("_Confirm",),
        "channel.content_reconcile": ("_Body",),
        "channel.stock_read": ("_Read",),
        "channel.stock_preview": ("_Preview",),
        "channel.stock_confirm": ("_Confirm",),
        "channel.stock_reconcile": ("_Body",),
        "channel.paris_content_preview": ("_Preview",),
        "channel.paris_content_confirm": ("_Confirm",),
        "channel.paris_content_reconcile": ("_Empty",),
        "inventory.closed_release_preview": ("_Preview",),
        "inventory.closed_release_confirm": ("_Confirm",),
        "inventory.reallocations": ("_REALLOC_ADAPTER",),
        "inventory.distribution_preview": ("_DistributionPreviewBody",),
        "inventory.distribution_confirm": ("_DistributionEmptyBody",),
        "inventory.distribution_reconcile": ("_DistributionEmptyBody",),
        "intake.review": ("_ReviewBody",),
        "intake.validate": ("_ExpectedVersionBody",),
        "intake.apply": ("_ApplyBody",),
        "media.hero_actions": ("_ACTION_ADAPTER",),
    }
    selected = adapters.get(operation.name)
    if selected:
        schemas = []
        for key in selected:
            adapter = module_globals.get(key)
            schema = getattr(adapter, "json_schema", None)
            if callable(schema):
                schemas.append(schema())
                continue
            model_schema = getattr(adapter, "model_json_schema", None)
            if callable(model_schema):
                schemas.append(model_schema())
                continue
            try:
                schemas.append(TypeAdapter(adapter).json_schema())
            except (TypeError, ValueError):
                return None
        return _merge_schemas(*schemas)
    if operation.name == "inventory.actions":
        try:
            return TypeAdapter(Annotated[
                Union[module_globals["_ReceiveBody"], module_globals["_IssueBody"], module_globals["_StocktakeBody"],
                      module_globals["_RecordCostBody"]],
                Field(discriminator="action"),
            ]).json_schema()
        except (KeyError, TypeError, ValueError):
            return None
    if route.body_field is not None:
        try:
            body_type = getattr(route.body_field, "type_", None) or getattr(route.body_field, "outer_type_", None)
            return TypeAdapter(body_type).json_schema() if body_type is not None else None
        except (TypeError, ValueError):
            return None
    return None


def create_machine_operations_router(app: FastAPI) -> tuple[MachineOperation, ...]:
    routes: dict[tuple[str, str], Any] = {}
    for registered in tuple(app.routes):
        if isinstance(registered, APIRoute):
            contexts = (registered,)
        else:
            contexts_factory = getattr(registered, "effective_route_contexts", None)
            if not callable(contexts_factory):
                continue
            contexts = tuple(contexts_factory())
        for route in contexts:
            name = getattr(route, "name", None)
            if not name:
                continue
            for method in getattr(route, "methods", None) or ():
                routes[(name, method)] = route

    mounted: list[MachineOperation] = []
    for operation in MACHINE_OPERATIONS:
        source = routes.get((operation.source_route_name, operation.method))
        source_with_name = [route for (name, _method), route in routes.items()
                            if name == operation.source_route_name]
        if source is None:
            if source_with_name:
                raise ConfigurationError(
                    "machine operation method does not match its source route",
                    details={"field": operation.name, "reason": "machine_route_contract_mismatch"},
                )
            continue
        if _path_alias(source.path) != operation.path:
            raise ConfigurationError(
                "machine operation path does not match its source route",
                details={"field": operation.name, "reason": "machine_route_contract_mismatch"},
            )
        query_fields = tuple(sorted(
            field.alias for field in source.dependant.query_params
            if isinstance(field.alias, str)
        ))
        if query_fields != tuple(sorted(operation.allowed_query_fields)):
            raise ConfigurationError(
                "machine operation query fields do not match its source route",
                details={"field": operation.name, "reason": "machine_route_contract_mismatch"},
            )
        operation = with_route_contract(
            operation, allowed_query_fields=query_fields,
            input_schema=_input_schema(operation, source),
        )
        app.add_api_route(
            operation.path,
            source.endpoint,
            methods=[operation.method],
            name=f"machine.{operation.name}",
            response_model=source.response_model,
            status_code=source.status_code,
            response_class=source.response_class,
            dependencies=source.dependencies,
            responses=source.responses,
            include_in_schema=False,
        )
        mounted.append(operation)
    return tuple(mounted)


__all__ = ["create_machine_operations_router"]
