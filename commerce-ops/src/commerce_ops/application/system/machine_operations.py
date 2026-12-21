"""共享机器操作注册表；无 Web/CLI 依赖，描述受限别名与输入边界。"""
from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from commerce_ops.application.contracts import Capability

MACHINE_PREFIX = "/machine/v1"
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}\Z")
_PARAM = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_EXTERNAL_LISTING_DETAIL = re.compile(
    r"/machine/v1/channel/listings/([A-Za-z0-9][A-Za-z0-9._-]{0,199})/external:([A-Za-z0-9][A-Za-z0-9._-]{0,199})\Z"
)


def _resolve_schema_ref(schema: dict[str, Any], reference: object) -> Any:
    if not isinstance(reference, str) or not reference.startswith("#/"):
        return None
    value: Any = schema
    for segment in reference[2:].split("/"):
        segment = segment.replace("~1", "/").replace("~0", "~")
        if not isinstance(value, dict) or segment not in value:
            return None
        value = value[segment]
    return value


def _action_values(schema: dict[str, Any], node: Any, seen: frozenset[str] = frozenset()) -> set[str] | None:
    if not isinstance(node, dict):
        return None
    ref = node.get("$ref")
    if isinstance(ref, str):
        if ref in seen:
            return None
        resolved = _resolve_schema_ref(schema, ref)
        return _action_values(schema, resolved, seen | {ref})
    properties = node.get("properties")
    action = properties.get("action") if isinstance(properties, dict) else None
    if isinstance(action, dict):
        if isinstance(action.get("const"), str):
            return {action["const"]}
        if isinstance(action.get("enum"), list) and all(isinstance(item, str) for item in action["enum"]):
            return set(action["enum"])
    found: set[str] = set()
    for keyword in ("allOf", "oneOf", "anyOf"):
        variants = node.get(keyword)
        if isinstance(variants, list):
            for variant in variants:
                values = _action_values(schema, variant, seen)
                if values is not None:
                    found.update(values)
    return found or None


def _schema_refs(node: Any) -> set[str]:
    refs: set[str] = set()
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/"):
            refs.add(ref)
        for value in node.values():
            refs.update(_schema_refs(value))
    elif isinstance(node, list):
        for value in node:
            refs.update(_schema_refs(value))
    return refs


def _filter_action_schema(schema: dict[str, Any], allowed_values: set[str]) -> dict[str, Any]:
    result = deepcopy(schema)
    properties = result.get("properties", {})
    action = properties.get("action") if isinstance(properties, dict) else None
    recognized = False
    if isinstance(action, dict):
        if isinstance(action.get("enum"), list):
            action["enum"] = [value for value in action["enum"] if value in allowed_values]
            recognized = True
        elif action.get("type") == "string":
            action["enum"] = sorted(allowed_values)
            recognized = True

    discriminator = result.get("discriminator")
    mapping = discriminator.get("mapping") if isinstance(discriminator, dict) else None
    if isinstance(mapping, dict):
        discriminator["mapping"] = {key: value for key, value in mapping.items() if key in allowed_values}
        recognized = True

    for keyword in ("oneOf", "anyOf"):
        variants = result.get(keyword)
        if not isinstance(variants, list):
            continue
        action_variants = [variant for variant in variants if _action_values(result, variant) is not None]
        if not action_variants:
            continue
        recognized = True
        result[keyword] = [
            variant for variant in variants
            if (_action_values(result, variant) is None
                or bool(_action_values(result, variant) & allowed_values))
        ]

    if recognized and isinstance(result.get("$defs"), dict):
        definitions = result["$defs"]
        pending = list(_schema_refs({key: value for key, value in result.items() if key != "$defs"}))
        retained: set[str] = set()
        while pending:
            reference = pending.pop()
            prefix = "#/$defs/"
            if not reference.startswith(prefix):
                continue
            name = reference[len(prefix):].split("/", 1)[0].replace("~1", "/").replace("~0", "~")
            if name not in definitions or name in retained:
                continue
            retained.add(name)
            pending.extend(_schema_refs(definitions[name]))
        result["$defs"] = {name: value for name, value in definitions.items() if name in retained}
    return result


@dataclass(frozen=True, slots=True)
class BodyActionRule:
    field: str
    allowed_values: tuple[str, ...]
    extra_scopes: frozenset[str] = frozenset()
    extra_capabilities: frozenset[Capability] = frozenset()
    require_truthy: bool = False


@dataclass(frozen=True, slots=True)
class MachineOperation:
    name: str
    method: str
    path: str
    source_route_name: str
    required_scopes: frozenset[str]
    required_capability: Capability
    path_params: tuple[str, ...]
    allowed_query_fields: tuple[str, ...] = ()
    input_schema: dict[str, Any] | None = None
    body_actions: tuple[BodyActionRule, ...] = ()
    description: str = ""
    effect: str = "local_read"
    response_kind: str = "json"
    content_types: tuple[str, ...] = ()
    request_content_types: tuple[str, ...] = ()

    @property
    def scope(self) -> str:
        """兼容轻量消费者的单 scope 别名；混合动作使用 required_scopes。"""
        return next(iter(sorted(self.required_scopes)))

    @property
    def capability(self) -> Capability:
        return self.required_capability

    def scope_for_body(self, body: object) -> tuple[frozenset[str], frozenset[Capability]] | None:
        if not self.body_actions:
            return self.required_scopes, frozenset({self.required_capability})
        if not isinstance(body, dict):
            return None
        matched_field = False
        for rule in self.body_actions:
            if rule.field not in body:
                continue
            matched_field = True
            value = body[rule.field]
            if rule.require_truthy and not value:
                continue
            if rule.allowed_values and (not isinstance(value, str) or value not in rule.allowed_values):
                continue
            return (self.required_scopes | rule.extra_scopes,
                    frozenset({self.required_capability}) | rule.extra_capabilities)
        # A missing action discriminator is rejected for mixed-action endpoints.
        if matched_field or any(rule.allowed_values for rule in self.body_actions):
            return None
        return self.required_scopes, frozenset({self.required_capability})

    def to_public(
        self, *, available_scopes: frozenset[str] | None = None,
        capabilities: frozenset[Capability] | None = None,
    ) -> dict[str, Any]:
        def allowed(scopes: frozenset[str], caps: frozenset[Capability]) -> bool:
            return ((available_scopes is None or scopes <= available_scopes)
                    and (capabilities is None or caps <= capabilities))

        base_caps = frozenset({self.required_capability})
        base_available = allowed(self.required_scopes, base_caps)
        action_items = []
        available_action_values: set[str] = set()
        for rule in self.body_actions:
            action_scopes = self.required_scopes | rule.extra_scopes
            action_caps = base_caps | rule.extra_capabilities
            action_available = allowed(action_scopes, action_caps)
            if action_available:
                available_action_values.update(rule.allowed_values)
            action_items.append({
                "field": rule.field,
                "values": list(rule.allowed_values),
                "present": rule.require_truthy or not rule.allowed_values,
                "required_scopes": sorted(action_scopes),
                "required_capabilities": sorted(cap.value for cap in action_caps),
                "available": action_available,
            })
        public_schema = self.input_schema if base_available else None
        clone_rule_available = any(
            rule.field == "clone_of_plan_id"
            and allowed(
                self.required_scopes | rule.extra_scopes,
                base_caps | rule.extra_capabilities,
            )
            for rule in self.body_actions
        )
        if public_schema is not None and self.name == "channel.plans" and not clone_rule_available:
            public_schema = deepcopy(public_schema)
            definitions = public_schema.get("$defs", {})
            variants = public_schema.get("oneOf", [])
            variants = [
                variant for variant in variants
                if "ClonePlanBody" not in str(variant.get("$ref", ""))
                and "ClonePlanBody" not in str(variant.get("title", ""))
            ]
            if variants:
                public_schema["oneOf"] = variants
            if isinstance(definitions, dict):
                public_schema["$defs"] = {key: value for key, value in definitions.items()
                                           if "ClonePlanBody" not in key}
        elif public_schema is not None and self.body_actions:
            public_schema = _filter_action_schema(public_schema, available_action_values)
        return {
            "name": self.name,
            "method": self.method,
            "path": self.path,
            "source_route_name": self.source_route_name,
            "path_params": list(self.path_params),
            "query_fields": list(self.allowed_query_fields),
            "input_schema": public_schema,
            "scope": self.scope,
            "required_scopes": sorted(self.required_scopes),
            "capability": self.required_capability.value,
            "effect": self.effect,
            "response_kind": self.response_kind,
            "content_types": list(self.content_types),
            "request_content_types": list(self.request_content_types),
            "body_actions": action_items,
        }


def _op(name: str, method: str, path: str, source: str, scope: str,
        capability: Capability, *, actions: tuple[BodyActionRule, ...] = (),
        additional_scopes: tuple[str, ...] = (),
        effect: str = "local_read", response_kind: str = "json",
        content_types: tuple[str, ...] = (),
        request_content_types: tuple[str, ...] = (),
        query_fields: tuple[str, ...] = ()) -> MachineOperation:
    return MachineOperation(name, method, MACHINE_PREFIX + path, source, frozenset({scope, *additional_scopes}),
                            capability, tuple(_PARAM.findall(path)), allowed_query_fields=query_fields,
                            body_actions=actions, effect=effect,
                            response_kind=response_kind, content_types=content_types,
                            request_content_types=request_content_types)


MACHINE_OPERATIONS: tuple[MachineOperation, ...] = (
    _op("channel.hero_shops", "GET", "/channel/hero-updates/products/{product_key}/shops", "channel_hero_shops", "channel.hero.read", Capability.READ, query_fields=('hero_version_id',)),
    _op("channel.hero_usage", "GET", "/channel/hero-updates/products/{product_key}/usage", "channel_hero_usage", "channel.hero.read", Capability.READ),
    _op("channel.hero_preview", "POST", "/channel/hero-updates/products/{product_key}/preview", "channel_hero_preview", "channel.hero.draft", Capability.CHANNEL_PUBLISH, effect="draft_write"),
    _op("channel.hero_plan", "GET", "/channel/hero-updates/products/{product_key}/plans/{plan_id}", "channel_hero_plan", "channel.hero.read", Capability.READ),
    _op("channel.hero_confirm", "POST", "/channel/hero-updates/products/{product_key}/plans/{plan_id}/confirm", "channel_hero_confirm", "channel.hero.execute", Capability.CHANNEL_PUBLISH, effect="external_write"),
    _op("channel.hero_reconcile", "POST", "/channel/hero-updates/products/{product_key}/plans/{plan_id}/reconcile", "channel_hero_reconcile", "channel.hero.execute", Capability.CHANNEL_PUBLISH, effect="external_read"),
    _op("sales.accounts", "GET", "/sales/accounts", "sales_accounts", "sales.read", Capability.PRODUCT_WRITE),
    _op("sales.orders", "GET", "/sales/orders", "sales_orders", "sales.read", Capability.PRODUCT_WRITE,
        query_fields=("account_key", "date_from", "date_to", "date_field", "statuses", "payment_status", "logistic_type", "bucket", "search", "page", "page_size")),
    _op("sales.shipments", "GET", "/sales/shipments", "sales_shipments", "sales.read", Capability.PRODUCT_WRITE,
        query_fields=("account_key", "date_from", "date_to", "date_field", "statuses", "logistic_type", "bucket", "search", "page", "page_size")),
    _op("sales.order_detail", "GET", "/sales/orders/{order_id}", "sales_order_detail", "sales.read", Capability.PRODUCT_WRITE,
        query_fields=("account_key",)),
    _op("sales.export", "GET", "/sales/export", "sales_export", "sales.export", Capability.PRODUCT_WRITE,
        query_fields=("account_key", "kind", "date_from", "date_to", "date_field", "statuses", "payment_status", "logistic_type", "bucket", "search"),
        response_kind="binary", content_types=("text/csv",)),
    _op("channel.overview", "GET", "/channel/overview", "channel:overview", "channel.sync", Capability.CHANNEL_SYNC),
    _op("channel.account", "GET", "/channel/accounts/{channel_account_key}", "channel:account", "channel.read", Capability.READ),
    _op("channel.listing", "GET", "/channel/listings/{channel_account_key}/{listing_key}", "channel:listing", "channel.sync", Capability.CHANNEL_SYNC, effect="external_read"),
    _op("channel.product_listings", "GET", "/channel/products/{product_key}/listings", "channel:product_listings", "channel.read", Capability.READ),
    _op("channel.external_listing_association_preview", "POST", "/channel/products/{product_key}/external-listing-associations/preview", "channel:external_listing_association_preview", "channel.link.read", Capability.ADMIN, effect="external_read"),
    _op("channel.external_listing_association_confirm", "POST", "/channel/products/{product_key}/external-listing-associations/confirm", "channel:external_listing_association_confirm", "channel.link.write", Capability.ADMIN, effect="business_write"),
    _op("channel.family_append_preview", "POST", "/channel/family-appends/accounts/{account_key}/preview", "channel_family_append_preview", "channel.family_append.draft", Capability.ADMIN, effect="draft_write"),
    _op("channel.family_append_get", "GET", "/channel/family-appends/accounts/{account_key}/plans/{plan_id}", "channel_family_append_get", "channel.family_append.read", Capability.ADMIN),
    _op("channel.family_append_confirm", "POST", "/channel/family-appends/accounts/{account_key}/plans/{plan_id}/confirm", "channel_family_append_confirm", "channel.family_append.execute", Capability.ADMIN, effect="external_write"),
    _op("channel.family_append_reconcile", "POST", "/channel/family-appends/accounts/{account_key}/plans/{plan_id}/reconcile", "channel_family_append_reconcile", "channel.family_append.execute", Capability.ADMIN, effect="external_read"),
    _op("channel.content_accounts", "GET", "/channel/content/accounts", "channel_content_accounts", "channel.content.read", Capability.READ),
    _op("channel.content_catalog", "GET", "/channel/content/accounts/{account_key}/catalog", "channel_content_catalog", "channel.content.read", Capability.READ, effect="external_read", query_fields=("product_key", "cursor")),
    _op("channel.content_read", "POST", "/channel/content/accounts/{account_key}/read", "channel_content_read", "channel.content.read", Capability.READ, effect="external_read"),
    _op("channel.content_preview", "POST", "/channel/content/accounts/{account_key}/preview", "channel_content_preview", "channel.content.draft", Capability.PRODUCT_WRITE, effect="draft_write"),
    _op("channel.content_plans", "GET", "/channel/content/accounts/{account_key}/plans", "channel_content_plans", "channel.content.read", Capability.READ),
    _op("channel.content_plan", "GET", "/channel/content/accounts/{account_key}/plans/{plan_id}", "channel_content_plan", "channel.content.read", Capability.READ),
    _op("channel.content_confirm", "POST", "/channel/content/accounts/{account_key}/plans/{plan_id}/confirm", "channel_content_confirm", "channel.content.execute", Capability.CHANNEL_PUBLISH, effect="external_write"),
    _op("channel.content_reconcile", "POST", "/channel/content/accounts/{account_key}/plans/{plan_id}/reconcile", "channel_content_reconcile", "channel.content.execute", Capability.CHANNEL_PUBLISH, effect="external_read"),
    _op("channel.stock_catalog", "GET", "/channel/inventory/accounts/{account_key}/catalog", "channel_inventory_catalog", "channel.stock.read", Capability.READ),
    _op("channel.stock_read", "POST", "/channel/inventory/accounts/{account_key}/read", "channel_inventory_read", "channel.stock.read", Capability.READ, effect="external_read"),
    _op("channel.stock_preview", "POST", "/channel/inventory/accounts/{account_key}/preview", "channel_inventory_preview", "channel.stock.draft", Capability.PRODUCT_WRITE, additional_scopes=("channel.stock.read",), effect="draft_write"),
    _op("channel.stock_plans", "GET", "/channel/inventory/accounts/{account_key}/plans", "channel_inventory_history", "channel.stock.read", Capability.READ),
    _op("channel.stock_plan", "GET", "/channel/inventory/accounts/{account_key}/plans/{plan_id}", "channel_inventory_plan", "channel.stock.read", Capability.READ),
    _op("channel.stock_confirm", "POST", "/channel/inventory/accounts/{account_key}/plans/{plan_id}/confirm", "channel_inventory_confirm", "channel.stock.execute", Capability.CHANNEL_PUBLISH, additional_scopes=("channel.stock.read",), effect="external_write"),
    _op("channel.stock_reconcile", "POST", "/channel/inventory/accounts/{account_key}/plans/{plan_id}/reconcile", "channel_inventory_reconcile", "channel.stock.execute", Capability.CHANNEL_PUBLISH, additional_scopes=("channel.stock.read",), effect="external_read"),
    _op("channel.paris_content_read", "GET", "/channel/paris-content/accounts/{account_key}/listings/{listing_key}", "channel_paris_content_read", "channel.paris_content.read", Capability.ADMIN, effect="external_read"),
    _op("channel.paris_content_preview", "POST", "/channel/paris-content/accounts/{account_key}/listings/{listing_key}/previews", "channel_paris_content_preview", "channel.paris_content.draft", Capability.ADMIN, effect="draft_write"),
    _op("channel.paris_content_plan", "GET", "/channel/paris-content/accounts/{account_key}/plans/{plan_id}", "channel_paris_content_plan", "channel.paris_content.read", Capability.ADMIN),
    _op("channel.paris_content_confirm", "POST", "/channel/paris-content/accounts/{account_key}/plans/{plan_id}/confirm", "channel_paris_content_confirm", "channel.paris_content.execute", Capability.ADMIN, effect="external_write"),
    _op("channel.paris_content_reconcile", "POST", "/channel/paris-content/accounts/{account_key}/plans/{plan_id}/reconcile", "channel_paris_content_reconcile", "channel.paris_content.execute", Capability.ADMIN, effect="external_read"),
    _op("channel.catalog_publications", "GET", "/channel/catalog-publications", "channel:catalog_publications", "channel.read", Capability.READ),
    _op("channel.prices", "POST", "/channel/prices", "channel:prices", "channel.price", Capability.PRICING_WRITE, effect="business_write"),
    _op("channel.category_search", "GET", "/channel/categories/search", "channel:category_search", "channel.sync", Capability.CHANNEL_SYNC, effect="external_read", query_fields=("channel_account_key", "q")),
    _op("channel.category_attributes", "GET", "/channel/categories/{category_id}/attributes", "channel:category_attributes", "channel.sync", Capability.CHANNEL_SYNC, effect="external_read", query_fields=("channel_account_key",)),
    _op("channel.paris_family_categories", "GET", "/channel/paris/families/{family_id}/categories", "channel:paris_family_categories", "channel.sync", Capability.CHANNEL_SYNC, effect="external_read", query_fields=("channel_account_key",)),
    _op("channel.paris_variant_attributes", "GET", "/channel/paris/families/{family_id}/variant-attributes", "channel:paris_variant_attributes", "channel.sync", Capability.CHANNEL_SYNC, effect="external_read", query_fields=("channel_account_key",)),
    _op("channel.paris_pricing_options", "GET", "/channel/paris/pricing-options", "channel:paris_pricing_options", "channel.sync", Capability.CHANNEL_SYNC, effect="external_read", query_fields=("channel_account_key", "category_id")),
    _op("channel.size_grids", "GET", "/channel/categories/{category_id}/size-grids", "channel:size_grids", "channel.sync", Capability.CHANNEL_SYNC, effect="external_read", query_fields=("channel_account_key", "gender", "grid_id")),
    _op("channel.size_grid_schema", "GET", "/channel/size-grids/schema", "channel:size_grid_schema", "size_grid.read", Capability.READ,
        effect="external_read", query_fields=("channel_account_key", "category_id", "template_attributes")),
    _op("channel.size_grid_search", "GET", "/channel/size-grids/search", "channel:size_grid_search", "size_grid.read", Capability.READ,
        effect="external_read", query_fields=("channel_account_key", "category_id", "grid_id", "template_attributes")),
    _op("channel.size_grid", "GET", "/channel/size-grids/grids/{grid_id}", "channel:size_grid", "size_grid.read", Capability.READ,
        effect="external_read", query_fields=("channel_account_key", "category_id", "template_attributes")),
    _op("channel.size_grid_drafts", "POST", "/channel/size-grids/drafts", "channel:size_grid_drafts", "size_grid.draft", Capability.PRODUCT_WRITE, effect="draft_write"),
    _op("channel.size_grid_draft", "GET", "/channel/size-grids/drafts/{draft_id}", "channel:size_grid_draft", "size_grid.read", Capability.READ),
    _op("channel.size_grid_draft_patch", "PATCH", "/channel/size-grids/drafts/{draft_id}", "channel:size_grid_draft_patch", "size_grid.draft", Capability.PRODUCT_WRITE, effect="draft_write"),
    _op("channel.size_grid_preview", "POST", "/channel/size-grids/drafts/{draft_id}/preview", "channel:size_grid_preview", "size_grid.draft", Capability.PRODUCT_WRITE, effect="draft_write"),
    _op("channel.size_grid_publish", "POST", "/channel/size-grids/drafts/{draft_id}/publish", "channel:size_grid_publish", "size_grid.publish", Capability.CHANNEL_PUBLISH, effect="external_write"),
    _op("channel.size_grid_operation", "GET", "/channel/size-grids/operations/{operation_id}", "channel:size_grid_operation", "size_grid.read", Capability.READ),
    _op("channel.size_grid_reconcile", "POST", "/channel/size-grids/operations/{operation_id}/reconcile", "channel:size_grid_reconcile", "size_grid.publish", Capability.CHANNEL_PUBLISH, effect="external_read"),
    _op("channel.size_grid_managed", "GET", "/channel/size-grids/managed", "channel:size_grid_managed", "size_grid.read", Capability.READ,
        query_fields=("channel_account_key", "category_id")),
    _op("channel.size_grid_managed_import", "POST", "/channel/size-grids/managed", "channel:size_grid_managed_import", "size_grid.draft", Capability.PRODUCT_WRITE, effect="local_write"),
    _op("channel.size_grid_managed_set_enabled", "PATCH", "/channel/size-grids/managed/{grid_id}", "channel:size_grid_managed_set_enabled", "size_grid.draft", Capability.PRODUCT_WRITE, effect="local_write"),
    _op("channel.size_grid_rename", "POST", "/channel/size-grids/grids/{grid_id}/rename", "channel:size_grid_rename", "size_grid.publish", Capability.CHANNEL_PUBLISH, effect="external_write"),
    _op("channel.ai_suggestions", "POST", "/channel/ai/suggestions", "channel:ai_suggestions", "channel.ai", Capability.AI_INVOKE, effect="synchronous_ai"),
    _op("channel.ai_attribute_evidence", "POST", "/channel/ai/attribute-evidence-preview", "channel:ai_attribute_evidence", "channel.ai", Capability.AI_INVOKE, effect="synchronous_ai"),
    _op("channel.ai_optional_attributes", "POST", "/channel/ai/optional-attributes", "channel:ai_optional_attributes", "channel.ai", Capability.AI_INVOKE, effect="synchronous_ai"),
    _op("channel.plan", "GET", "/channel/plans/{plan_id}", "channel:plan", "channel.read", Capability.READ),
    _op("channel.plans", "POST", "/channel/plans", "channel:plans", "channel.draft", Capability.PRODUCT_WRITE,
        effect="draft_write",
        actions=(BodyActionRule("clone_of_plan_id", (), frozenset({"channel.publish"}), frozenset({Capability.CHANNEL_PUBLISH}), True),)),
    _op("channel.plan_patch", "PATCH", "/channel/plans/{plan_id}", "channel:plan_patch", "channel.draft", Capability.PRODUCT_WRITE, effect="draft_write"),
    _op("channel.plan_actions", "POST", "/channel/plans/{plan_id}/actions", "channel:plan_actions", "channel.publish", Capability.CHANNEL_PUBLISH, effect="confirm_or_cancel_queue_job"),
    _op("channel.media_actions", "POST", "/channel/plans/{plan_id}/media/actions", "channel:media_actions", "channel.publish", Capability.CHANNEL_PUBLISH, effect="external_media_write"),
    _op("channel.submission_actions", "POST", "/channel/submissions/{submission_id}/actions", "channel:submission_actions", "channel.sync", Capability.CHANNEL_SYNC,
        effect="external_submission_action",
        actions=(BodyActionRule("action", ("reconcile",),),
                 BodyActionRule("action", ("cancel", "requeue", "resubmit"), frozenset({"channel.publish"}), frozenset({Capability.CHANNEL_PUBLISH})))),
    _op("channel.job", "GET", "/channel/jobs/{job_id}", "channel:job", "channel.read", Capability.READ),
    _op("inventory.closed_release_preview", "POST", "/channel/accounts/{account_key}/closed-listing-releases/preview", "closed_listing_release_preview", "inventory.closed_release", Capability.ADMIN, effect="external_read"),
    _op("inventory.closed_release_confirm", "POST", "/channel/accounts/{account_key}/closed-listing-releases/confirm", "closed_listing_release_confirm", "inventory.closed_release", Capability.ADMIN, effect="local_write"),
    _op("inventory.workspace", "GET", "/products/{product_key}/inventory-workspace", "inventory:workspace", "inventory.read", Capability.READ),
    _op("inventory.sku_movements", "GET", "/products/{product_key}/inventory/skus/{internal_sku}/movements", "inventory:sku_movements", "inventory.read", Capability.READ, query_fields=("limit",)),
    _op("inventory.actions", "POST", "/products/{product_key}/inventory/actions", "inventory:actions", "inventory.write", Capability.PRODUCT_WRITE,
        actions=(BodyActionRule("action", ("receive", "issue", "stocktake")),
                 BodyActionRule("action", ("record_cost",), frozenset({"inventory.cost.write"}),
                                frozenset({Capability.PRICING_WRITE})),), effect="inventory_write"),
    _op("inventory.reallocations", "POST", "/products/{product_key}/inventory/reallocations", "inventory:reallocations", "inventory.allocate", Capability.PRODUCT_WRITE, effect="allocation_write"),
    MachineOperation("inventory.channels", "GET", "/machine/v1/products/{product_key}/inventory/channels", "inventory:channels",
                     frozenset({"inventory.read", "channel.read", "channel.sync"}), Capability.READ, ("product_key",), effect="external_read"),
    MachineOperation("inventory.distribution_preview", "POST", "/machine/v1/products/{product_key}/inventory/distributions/preview", "inventory:distribution_preview",
                     frozenset({"inventory.allocate", "inventory.read", "channel.read", "channel.sync"}), Capability.PRODUCT_WRITE, ("product_key",), effect="allocation_draft"),
    MachineOperation("inventory.distribution_get", "GET", "/machine/v1/products/{product_key}/inventory/distributions/{distribution_id}", "inventory:distribution_get",
                     frozenset({"inventory.read", "channel.read"}), Capability.READ, ("product_key", "distribution_id")),
    MachineOperation("inventory.distribution_confirm", "POST", "/machine/v1/products/{product_key}/inventory/distributions/{distribution_id}/confirm", "inventory:distribution_confirm",
                     frozenset({"inventory.sync", "inventory.read", "channel.read", "channel.sync"}), Capability.CHANNEL_PUBLISH, ("product_key", "distribution_id"), effect="external_inventory_queue"),
    MachineOperation("inventory.distribution_reconcile", "POST", "/machine/v1/products/{product_key}/inventory/distributions/{distribution_id}/reconcile", "inventory:distribution_reconcile",
                     frozenset({"inventory.sync", "inventory.read", "channel.read", "channel.sync"}), Capability.CHANNEL_PUBLISH, ("product_key", "distribution_id"), effect="inventory_reconcile_queue"),
    _op("media.workspace", "GET", "/products/{product_key}/media-workspace", "media-workspace:query", "channel.read", Capability.READ),
    _op("media.gallery_list", "GET", "/products/{product_key}/gallery", "gallery:list", "channel.read", Capability.READ),
    _op("media.gallery_read", "GET", "/products/{product_key}/gallery/{sha256}", "gallery:read", "channel.read", Capability.READ,
        response_kind="binary", content_types=("image/jpeg", "image/png", "image/webp")),
    _op("media.gallery_upload", "POST", "/products/{product_key}/gallery", "gallery:upload", "product.media.write", Capability.PRODUCT_WRITE,
        effect="local_write", request_content_types=("multipart/form-data",)),
    _op("media.hero_list", "GET", "/products/{product_key}/hero-versions", "hero:list", "channel.read", Capability.READ),
    _op("media.hero_get", "GET", "/products/{product_key}/hero-versions/{hero_version_id}", "hero:get", "channel.read", Capability.READ),
    _op("products.structure_options", "GET", "/products/{product_key}/structure/options", "product-structure:options", "product.structure.read", Capability.READ),
    _op("products.facts", "GET", "/products/{product_key}/structure/facts", "product-structure:facts", "product.facts.read", Capability.READ),
    _op("products.configure_sizes", "POST", "/products/{product_key}/structure/configure-sizes", "product-structure:configure_sizes", "product.sizes.write", Capability.PRODUCT_WRITE,
        effect="business_write"),
    _op("products.sales_packagings", "GET", "/products/{product_key}/sales-packagings", "sales-packaging:list", "product.packaging.read", Capability.READ),
    _op("products.sales_packaging_save", "PUT", "/products/{product_key}/sales-packagings", "sales-packaging:save", "product.packaging.write", Capability.PRODUCT_WRITE, effect="business_write"),
    _op("products.sales_packaging_active", "PATCH", "/products/{product_key}/sales-packagings/{packaging_id}/active", "sales-packaging:set_active", "product.packaging.write", Capability.PRODUCT_WRITE, effect="business_write"),
    _op("products.structure_create", "POST", "/products/{product_key}/structure", "product-structure:create", "product.structure.write", Capability.PRODUCT_WRITE,
        effect="business_write"),
    _op("products.source_description", "GET", "/products/{product_key}/source-description", "product-source-description:get", "product.source.read", Capability.READ),
    _op("products.source_description_update", "POST", "/products/{product_key}/source-description", "product-source-description:update", "product.source.write", Capability.ADMIN, effect="business_write"),
    _op("products.facts_update", "POST", "/products/{product_key}/structure/facts", "product-facts:write", "product.facts.write", Capability.ADMIN, effect="business_write"),
    _op("products.variant_dimensions_update", "POST", "/products/{product_key}/variants/{variant_id}/dimensions", "product-variant-dimensions:update", "product.dimensions.write", Capability.ADMIN, effect="business_write"),
    _op("products.text_fields_update", "POST", "/products/{product_key}/text-fields", "product-text-fields:update", "product.text.write", Capability.ADMIN, effect="business_write"),
    _op("products.management_get", "GET", "/products/{product_key}/management", "product-management:get", "product.archive", Capability.READ),
    _op("products.management_archive", "POST", "/products/{product_key}/management", "product-management:update", "product.archive", Capability.PRODUCT_WRITE,
        actions=(BodyActionRule("action", ("archive",)),), effect="business_write"),
    _op("media.hero_actions", "POST", "/products/{product_key}/hero-versions/actions", "hero_mutation:actions", "product.media.write", Capability.PRODUCT_WRITE,
        actions=(BodyActionRule("action", ("create_draft", "set_binding", "promote")),), effect="business_write"),
    _op("intake.create", "POST", "/intake/sessions", "intake:create_session", "intake.write", Capability.PRODUCT_WRITE,
        effect="local_write", request_content_types=("multipart/form-data",)),
    _op("intake.get", "GET", "/intake/sessions/{session_id}", "intake:get_session", "intake.read", Capability.READ),
    _op("intake.media_read", "GET", "/intake/sessions/{session_id}/media/{media_id}", "intake:media", "intake.read", Capability.READ,
        response_kind="binary", content_types=("image/jpeg", "image/png", "image/webp")),
    _op("intake.review", "POST", "/intake/sessions/{session_id}/review/actions", "intake:review_action", "intake.write", Capability.PRODUCT_WRITE,
        actions=(BodyActionRule("action", ("create_manual_proposal", "edit_field", "edit_variant_color", "edit_variant_size",
                                            "assign_media", "assign_detail_media_batch")),), effect="local_write"),
    _op("intake.validate", "POST", "/intake/sessions/{session_id}/validate", "intake:validate", "intake.write", Capability.PRODUCT_WRITE, effect="local_write"),
    _op("intake.apply", "POST", "/intake/sessions/{session_id}/apply", "intake:apply", "intake.write", Capability.PRODUCT_WRITE, effect="business_write"),
    _op("products.catalog", "GET", "/products/catalog", "catalog_list", "channel.read", Capability.READ),
)


def _matches(template: str, path: str) -> bool:
    names: list[str] = []
    pieces: list[str] = []
    position = 0
    for match in _PARAM.finditer(template):
        pieces.append(re.escape(template[position:match.start()]))
        pieces.append(r"([^/]+)")
        names.append(match.group(1))
        position = match.end()
    pieces.append(re.escape(template[position:]))
    found = re.fullmatch("".join(pieces), path)
    return bool(found and all(_TOKEN.fullmatch(value) for value in found.groups()))


def match_machine_operation(
    method: str, path: str, operations: tuple[MachineOperation, ...] = MACHINE_OPERATIONS,
) -> MachineOperation | None:
    method = method.upper()
    for operation in operations:
        external_association_detail = (
            operation.name == "channel.listing"
            and method == "GET"
            and _EXTERNAL_LISTING_DETAIL.fullmatch(path) is not None
        )
        if operation.method == method and (
            operation.path == path or _matches(operation.path, path) or external_association_detail
        ):
            return operation
    return None


def get_machine_operation(method: str, path: str) -> MachineOperation | None:
    return match_machine_operation(method, path)


def with_route_contract(
    operation: MachineOperation, *, allowed_query_fields: tuple[str, ...],
    input_schema: dict[str, Any] | None,
) -> MachineOperation:
    from dataclasses import replace
    return replace(operation, allowed_query_fields=allowed_query_fields, input_schema=input_schema)


__all__ = ["BodyActionRule", "MachineOperation", "MACHINE_OPERATIONS", "get_machine_operation", "match_machine_operation", "with_route_contract"]


PRODUCT_QUERY_OPERATIONS = tuple(
    _op("products." + action, "GET", "/product-query/" + action, "product-query:" + action,
        "product.read", Capability.READ, query_fields=fields,
        response_kind="binary" if action == "preview" else "json",
        content_types=("image/webp",) if action == "preview" else ())
    for action, fields in (
        ("search", ("q", "sku", "status", "category_id", "limit", "offset")),
        ("details", ("keys", "period", "include")),
        ("preview", ("product_key", "sha256")),
    )
)
