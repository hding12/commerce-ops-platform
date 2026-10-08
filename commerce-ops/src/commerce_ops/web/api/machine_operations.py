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
    # Product structure handlers read JSON through Request, so FastAPI has no
    # body_field to introspect. Only the explicitly registered configure-sizes
    # operation receives its strict request contract here.
    if operation.name == "products.configure_sizes":
        adapter = module_globals.get("_SizeConfigurationBody")
        schema = getattr(adapter, "model_json_schema", None)
        return schema() if callable(schema) else None
    if route.body_field is None:
        return None
    adapters: dict[str, tuple[str, ...]] = {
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
        "inventory.reallocations": ("_REALLOC_ADAPTER",),
        "inventory.distribution_preview": ("_DistributionPreviewBody",),
        "inventory.distribution_confirm": ("_DistributionEmptyBody",),
        "inventory.distribution_reconcile": ("_DistributionEmptyBody",),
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
        # record_cost is intentionally excluded from the machine contract.
        try:
            return TypeAdapter(Annotated[
                Union[module_globals["_ReceiveBody"], module_globals["_IssueBody"], module_globals["_StocktakeBody"]],
                Field(discriminator="action"),
            ]).json_schema()
        except (KeyError, TypeError, ValueError):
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
