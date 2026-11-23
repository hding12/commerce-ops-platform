"""Machine-accessible, full-context Paris listing content maintenance."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from commerce_ops.application.contracts import Capability, ExecutionContext, PermissionDeniedError, Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, InvalidStateError, NotFoundError
from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.submissions import SubmissionOperation, SubmissionStatus

SCHEMA = "paris.content_update.v1"
_MAX_VARIANTS = 100
_MAX_CHANGES = 100
_FREE_TEXT = {"string", "text", "textarea", "richtext", "rich_text"}
_VARIANT_STATUS = {"enabled": "Enabled", "disabled": "Disabled"}
_SAFE_ERROR_TOKEN = re.compile(r"[A-Za-z0-9_.-]{1,80}")


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _normalize_variant_status(value: Any) -> str | None:
    return _VARIANT_STATUS.get(value.casefold()) if isinstance(value, str) else None


def _classified_read_error(exc: Exception) -> InvalidStateError | None:
    channel_error = getattr(exc, "channel_error", None)
    if channel_error is None:
        return None
    kind = getattr(channel_error, "kind", None)
    kind = getattr(kind, "value", kind)
    code = getattr(channel_error, "code", None)
    kind = kind if isinstance(kind, str) and _SAFE_ERROR_TOKEN.fullmatch(kind) else "unknown"
    code = code if isinstance(code, str) and _SAFE_ERROR_TOKEN.fullmatch(code) else "classified_channel_failure"
    return InvalidStateError("Paris remote content could not be read", details={
        "reason": "channel_read_failed", "channel_kind": kind, "channel_code": code,
    })


def _admin(ctx: object) -> ExecutionContext:
    if not isinstance(ctx, ExecutionContext) or not ctx.has_capability(Capability.ADMIN):
        raise PermissionDeniedError("Paris listing content requires Admin access", details={"reason": "admin_required"})
    return ctx


def _clone_json(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))


def _bff_update_document(template: dict[str, Any], public_document: dict[str, Any], current_product: dict[str, Any], changes: dict[str, Any], schemas: dict[str, Any]) -> dict[str, Any]:
    """Apply only proven free-text changes to the preserved BFF context."""
    result = _clone_json(template)
    product, edited = result.get("product"), public_document.get("product")
    if not isinstance(product, dict) or not isinstance(edited, dict):
        raise InvalidStateError("Paris BFF product context cannot be preserved", details={"reason": "bff_context_invalid"})
    if any(product.get(key) != edited.get(key) for key in ("sellerSku", "familyId", "category")):
        raise InvalidStateError("Paris BFF product identity changed", details={"reason": "bff_identity_changed"})
    if "title" in changes:
        if product.get("name") != current_product.get("name"):
            raise InvalidStateError("Paris BFF title differs from the Public view", details={"reason": "bff_context_mismatch"})
        product["name"] = edited["name"]
    variant_edits = changes.get("variants", [])
    targets: list[tuple[str, str, str, str]] = []
    for attribute_id in changes.get("product_attributes", {}):
        targets.append(("product", "", attribute_id, "product"))
    for variant in variant_edits:
        for attribute_id in variant["attributes"]:
            targets.append(("variant", variant["variant_id"], attribute_id, "variant"))
    public_attrs = {"product": {item["id"]: item for item in edited.get("attributes", [])}}
    current_attrs = {"product": {item["id"]: item for item in current_product.get("attributes", []) if isinstance(item, dict)}}
    current_variants = current_product.get("variants")
    edited_variant_rows = public_document.get("variants")
    if not isinstance(current_variants, list) or not isinstance(edited_variant_rows, list) or len(current_variants) != len(edited_variant_rows):
        raise InvalidStateError("Paris BFF variant identities changed", details={"reason": "bff_identity_changed"})
    edited_variants = {}
    for before_variant, edited_variant in zip(current_variants, edited_variant_rows, strict=True):
        if (not isinstance(before_variant, dict) or not isinstance(edited_variant, dict)
                or not isinstance(before_variant.get("id"), str)
                or before_variant.get("skuSeller") != edited_variant.get("skuSeller")):
            raise InvalidStateError("Paris BFF variant identities changed", details={"reason": "bff_identity_changed"})
        edited_variants[before_variant["id"]] = edited_variant
    source_variants = {item["id"]: item for item in result.get("variants", [])}
    if len(source_variants) != len(result.get("variants", [])) or set(source_variants) != set(edited_variants):
        raise InvalidStateError("Paris BFF variant identities changed", details={"reason": "bff_identity_changed"})
    for variant_id, item in edited_variants.items():
        if source_variants[variant_id].get("skuSeller") != item.get("skuSeller"):
            raise InvalidStateError("Paris BFF variant seller identity changed", details={"reason": "bff_identity_changed"})
        public_attrs[variant_id] = {attr["id"]: attr for attr in item.get("attributes", [])}
        current_remote = next((remote for remote in current_product.get("variants", []) if isinstance(remote, dict) and remote.get("id") == variant_id), None)
        if current_remote is None:
            raise InvalidStateError("Paris Public variant context is incomplete", details={"reason": "bff_context_mismatch"})
        current_attrs[variant_id] = {attr["id"]: attr for attr in current_remote.get("attributes", []) if isinstance(attr, dict)}
    source_attrs = {"product": product.get("attributes")}
    source_attrs.update({variant_id: variant.get("attributes") for variant_id, variant in source_variants.items()})
    schema_scopes = {scope: {item.get("id"): item for item in values if isinstance(item, dict)}
                     for scope, values in schemas.items() if isinstance(values, list)}
    for scope, variant_id, attribute_id, schema_scope in targets:
        schema = schema_scopes.get(schema_scope, {}).get(attribute_id)
        if not isinstance(schema, dict) or not isinstance(schema.get("type"), str) or schema["type"].casefold() not in _FREE_TEXT:
            raise InvalidStateError("Paris BFF enum attribute update is not yet supported", details={"reason": "bff_enum_update_unsupported"})
        source_list = source_attrs.get(variant_id if scope == "variant" else "product")
        if not isinstance(source_list, list):
            raise InvalidStateError("Paris BFF attributes cannot be preserved", details={"reason": "bff_attribute_invalid"})
        matched = [item for item in source_list if isinstance(item, dict) and item.get("id") == attribute_id]
        target = public_attrs.get(variant_id if scope == "variant" else "product", {}).get(attribute_id)
        before = current_attrs.get(variant_id if scope == "variant" else "product", {}).get(attribute_id)
        if len(matched) != 1 or not isinstance(matched[0].get("value"), str) or not isinstance(target, dict) or not isinstance(target.get("value"), str):
            raise InvalidStateError("Paris BFF text attribute shape is unsupported", details={"reason": "bff_attribute_invalid"})
        if not isinstance(before, dict) or before.get("value") != matched[0]["value"]:
            raise InvalidStateError("Paris BFF text attribute differs from the Public view", details={"reason": "bff_context_mismatch"})
        if "optionId" in matched[0] or "optionName" in matched[0]:
            raise InvalidStateError("Paris BFF text attribute carries enum fields", details={"reason": "bff_attribute_shape_unsupported"})
        matched[0]["value"] = target["value"]
    return result


def _patch(snapshot: dict[str, Any], changes: dict[str, Any] | None = None, *, require_changes: bool = True) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Map current GET facts to the documented full PATCH DTO and apply typed edits."""
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("product"), dict):
        raise InvalidStateError("Paris listing snapshot is incomplete", details={"reason": "snapshot_invalid"})
    product = snapshot["product"]
    schemas = snapshot.get("schema")
    if not isinstance(schemas, dict) or not isinstance(schemas.get("product"), list) or not isinstance(schemas.get("variant"), list):
        raise InvalidStateError("Paris edit schema is incomplete", details={"reason": "schema_incomplete"})
    attrs = product.get("attributes")
    variants = product.get("variants")
    family = product.get("family")
    category = product.get("category")
    family_id = family.get("id") if isinstance(family, dict) else None
    category_id = category.get("id") if isinstance(category, dict) else None
    if (not isinstance(product.get("name"), str) or not product["name"] or not isinstance(product.get("sellerSku"), str)
            or not product["sellerSku"] or not isinstance(family_id, str) or not family_id or not isinstance(category_id, str)
            or not category_id or not isinstance(attrs, list) or not isinstance(variants, list) or not variants or len(variants) > _MAX_VARIANTS):
        raise InvalidStateError("Paris full product context cannot be preserved", details={"reason": "snapshot_incomplete"})
    if any(not isinstance(item, dict) for item in attrs) or any(not isinstance(item, dict) for item in variants):
        raise InvalidStateError("Paris product facts are malformed", details={"reason": "snapshot_invalid"})

    product_schema = {item.get("id"): item for item in schemas["product"] if isinstance(item, dict) and isinstance(item.get("id"), str)}
    variant_schema = {item.get("id"): item for item in schemas["variant"] if isinstance(item, dict) and isinstance(item.get("id"), str)}
    product_attrs: list[dict[str, str]] = []
    before_after: list[dict[str, Any]] = []
    seen_product: set[str] = set()
    changes = {} if changes is None else changes
    if not isinstance(changes, dict) or set(changes) - {"title", "product_attributes", "variants"}:
        raise InvalidArgumentError("unknown content change field", details={"reason": "changes_invalid"})
    if "title" in changes and changes["title"] is None:
        raise InvalidArgumentError("title cannot be cleared", details={"reason": "title_invalid"})
    product_changes = changes.get("product_attributes", {})
    if not isinstance(product_changes, dict) or len(product_changes) > _MAX_CHANGES:
        raise InvalidArgumentError("product attribute changes are invalid", details={"reason": "changes_invalid"})
    for attr in attrs:
        aid, value = attr.get("id"), attr.get("value")
        if not isinstance(aid, str) or not isinstance(value, str) or aid in seen_product:
            raise InvalidStateError("Paris product attributes cannot be preserved", details={"reason": "attribute_invalid"})
        seen_product.add(aid)
        current_value = _preserved_value(aid, value, attr.get("optionId"), product_schema)
        next_value = current_value
        if aid in product_changes:
            next_value = _typed_value(aid, product_changes[aid], product_schema)
            if next_value != current_value:
                before_after.append({"scope": "product", "attribute_id": aid, "before": current_value, "after": next_value})
        product_attrs.append({"id": aid, "value": next_value})
    if set(product_changes) - seen_product:
        raise InvalidArgumentError("unknown product attribute", details={"reason": "attribute_unknown"})

    variant_changes = changes.get("variants", [])
    if not isinstance(variant_changes, list) or len(variant_changes) > _MAX_VARIANTS:
        raise InvalidArgumentError("variant changes are invalid", details={"reason": "variants_invalid"})
    remote_by_id: dict[str, dict[str, Any]] = {}
    for variant in variants:
        vid = variant.get("id")
        if not isinstance(vid, str) or not vid or vid in remote_by_id:
            raise InvalidStateError("Paris variant identities cannot be verified", details={"reason": "variant_identity_invalid"})
        remote_by_id[vid] = variant
    seen_variants: set[str] = set()
    normalized_variant_changes: dict[str, dict[str, Any]] = {}
    for update in variant_changes:
        if not isinstance(update, dict) or set(update) != {"variant_id", "attributes"}:
            raise InvalidArgumentError("variant change fields are invalid", details={"reason": "variants_invalid"})
        vid, attr_updates = update["variant_id"], update["attributes"]
        if not isinstance(vid, str) or vid not in remote_by_id or vid in seen_variants or not isinstance(attr_updates, dict) or not attr_updates:
            raise InvalidArgumentError("variant identity or attributes are invalid", details={"reason": "variants_invalid"})
        if len(attr_updates) > _MAX_CHANGES:
            raise InvalidArgumentError("too many variant attribute changes", details={"reason": "changes_limit"})
        seen_variants.add(vid)
        normalized_variant_changes[vid] = attr_updates

    patch_variants: list[dict[str, Any]] = []
    for variant in variants:
        sku = variant.get("skuSeller")
        variant_attrs, medias = variant.get("attributes"), variant.get("medias")
        if not isinstance(sku, str) or not sku or not isinstance(variant_attrs, list) or not isinstance(medias, list):
            raise InvalidStateError("Paris variant context cannot be preserved", details={"reason": "variant_context_incomplete"})
        vid = variant["id"]
        updates = normalized_variant_changes.get(vid, {})
        available = {item.get("id"): item for item in variant_attrs if isinstance(item, dict) and isinstance(item.get("id"), str)}
        if len(available) != len(variant_attrs):
            raise InvalidStateError("Paris variant attributes cannot be preserved", details={"reason": "variant_attribute_invalid"})
        if set(updates) - set(available):
            raise InvalidArgumentError("unknown variant attribute", details={"reason": "attribute_unknown"})
        copied_attrs: list[dict[str, str]] = []
        for attr in variant_attrs:
            aid, value = attr.get("id"), attr.get("value")
            if not isinstance(aid, str) or not isinstance(value, str):
                raise InvalidStateError("Paris variant attributes cannot be preserved", details={"reason": "variant_attribute_invalid"})
            current_value = _preserved_value(aid, value, attr.get("optionId"), variant_schema)
            next_value = _typed_value(aid, updates[aid], variant_schema) if aid in updates else current_value
            if aid in updates and next_value != current_value:
                before_after.append({"scope": "variant", "variant_id": vid, "attribute_id": aid, "before": current_value, "after": next_value})
            copied_attrs.append({"id": aid, "value": next_value})
        copied_medias = []
        for media in medias:
            if (not isinstance(media, dict) or isinstance(media.get("position"), bool) or not isinstance(media.get("position"), int)
                    or not isinstance(media.get("src"), str) or not media["src"]):
                raise InvalidStateError("Paris variant media cannot be preserved", details={"reason": "media_invalid"})
            item = {"position": media["position"], "src": media["src"]}
            if "name" in media:
                if not isinstance(media["name"], str):
                    raise InvalidStateError("Paris media name cannot be preserved", details={"reason": "media_invalid"})
                item["name"] = media["name"]
            copied_medias.append(item)
        copied = {"skuSeller": sku, "attributes": copied_attrs, "medias": copied_medias}
        status = variant.get("status")
        if status is not None:
            normalized_status = _normalize_variant_status(status)
            if normalized_status is None:
                raise InvalidStateError("Paris variant status is unsupported", details={"reason": "variant_status_invalid"})
            copied["status"] = normalized_status.upper() if snapshot.get("public_contract") == "v2" else normalized_status
        patch_variants.append(copied)

    title = product.get("name")
    if "title" in changes:
        title = changes["title"]
        if not isinstance(title, str) or not title.strip() or title != title.strip() or len(title) > 1000:
            raise InvalidArgumentError("title must be a non-blank string", details={"field": "title", "reason": "title_invalid"})
        if title != product["name"]:
            before_after.append({"scope": "product", "field": "title", "before": product["name"], "after": title})
    if require_changes and not before_after:
        raise InvalidArgumentError("at least one content change is required", details={"reason": "changes_empty"})
    document = {"product": {"name": title, "sellerSku": product["sellerSku"], "familyId": family_id,
                            "attributes": product_attrs, "category": category_id}, "variants": patch_variants}
    return document, before_after


def _typed_value(attribute_id: str, value: Any, schemas: dict[str, dict[str, Any]]) -> str:
    item = schemas.get(attribute_id)
    if not isinstance(item, dict) or item.get("editable") is not True:
        raise InvalidArgumentError("attribute is not editable", details={"attribute_id": attribute_id, "reason": "attribute_not_editable"})
    if not isinstance(value, dict) or len(value) != 1:
        raise InvalidArgumentError("attribute value must contain exactly one typed value", details={"attribute_id": attribute_id, "reason": "attribute_value_invalid"})
    kind, selected = next(iter(value.items()))
    attr_type = item.get("type")
    if kind == "text" and isinstance(selected, str) and selected.strip() and selected == selected.strip() and isinstance(attr_type, str) and attr_type.casefold() in _FREE_TEXT:
        max_length = item.get("max_length")
        if isinstance(max_length, int) and not isinstance(max_length, bool) and max_length > 0 and len(selected) > max_length:
            raise InvalidArgumentError("attribute text exceeds its schema limit", details={"attribute_id": attribute_id, "reason": "value_too_long"})
        return selected
    options = item.get("options")
    if kind == "option_id" and isinstance(selected, str) and selected and isinstance(options, list) and any(isinstance(option, dict) and option.get("id") == selected for option in options):
        return selected
    raise InvalidArgumentError("attribute value does not match the current schema", details={"attribute_id": attribute_id, "reason": "attribute_value_invalid"})


def _preserved_value(attribute_id: str, value: str, option_id: Any, schemas: dict[str, dict[str, Any]]) -> str:
    selected = option_id if isinstance(option_id, str) and option_id else value
    schema = schemas.get(attribute_id)
    if not isinstance(schema, dict):
        return selected
    options = schema.get("options")
    attr_type = schema.get("type")
    is_list = isinstance(attr_type, str) and attr_type.casefold() == "list"
    if is_list:
        if not isinstance(options, list) or not options:
            raise InvalidStateError("Paris LIST option schema is unavailable", details={"attribute_id": attribute_id, "reason": "remote_option_identity_missing"})
        if not any(isinstance(item, dict) and item.get("id") == selected for item in options):
            raise InvalidStateError("Paris LIST value is not a current option identity", details={"attribute_id": attribute_id, "reason": "remote_option_identity_missing"})
    return selected


class ParisContentService:
    def __init__(self, *, accounts, query, gateway, store, write_gate, clock=None):
        self._accounts, self._query, self._gateway, self._store = accounts, query, gateway, store
        self._gate = write_gate
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _read_remote_content(self, account, listing):
        try:
            snapshot = self._gateway.paris_content_update_read_public(account, listing)
            if snapshot.get("transport", "public") != "public":
                raise InvalidStateError("Paris public content transport is unavailable")
            return {**snapshot, "transport": "public", "public_contract": "v2"}
        except Exception as exc:
            mapped = _classified_read_error(exc)
            if mapped is None:
                raise
            raise mapped from exc

    def read(self, ctx, account_key: str, listing_key: str) -> dict[str, Any]:
        context = _admin(ctx); account = self._account(context, account_key); listing = self._listing(context, account_key, listing_key)
        self._require_published_source(context, listing)
        snapshot = self._read_remote_content(account, listing)
        binding_fp = self._assert_binding(listing, snapshot)
        _patch(snapshot, require_changes=False)
        raw = snapshot["product"]
        schemas = snapshot["schema"]
        return {"account_key": account_key, "listing_key": listing_key, "transport": snapshot.get("transport", "public"),
                "remote_fingerprint": _digest(raw), "schema_fingerprint": _digest(schemas),
                "observed_at": self._clock().astimezone(timezone.utc).isoformat(),
                "title": raw["name"], "attributes": self._read_attributes(raw.get("attributes"), schemas.get("product", [])),
                "variants": self._read_variants(raw.get("variants"), schemas.get("variant", []))}

    @staticmethod
    def _require_category_cli(ctx):
        context = _admin(ctx)
        if context.source is not Source.CLI:
            raise PermissionDeniedError("Category repair requires the Admin CLI")

    def inspect_category_repair(self, ctx, account_key, listing_key, *, target_category_id):
        self._require_category_cli(ctx)
        account = self._account(ctx, account_key)
        listing = self._listing(ctx, account_key, listing_key)
        self._require_published_source(ctx, listing)
        snapshot = self._read_remote_content(account, listing)
        self._assert_binding(listing, snapshot)
        document, diff, category = self._category_document(ctx, account, listing, snapshot, target_category_id)
        return {'remote_fingerprint': _digest(snapshot['product']), 'schema_fingerprint': _digest(snapshot['schema']),
                'diff': diff, 'category_repair': category, 'variant_count': len(document['variants'])}

    def preview_category_repair(self, ctx, account_key, listing_key, *, target_category_id,
                                expected_remote_fingerprint, expected_schema_fingerprint, reason):
        self._require_category_cli(ctx)
        if not isinstance(target_category_id, str) or not target_category_id.strip() or len(target_category_id) > 200:
            raise InvalidArgumentError("A target category is required")
        return self._preview(ctx, account_key, listing_key,
            expected_remote_fingerprint=expected_remote_fingerprint,
            expected_schema_fingerprint=expected_schema_fingerprint, reason=reason,
            changes={}, category_target=target_category_id)

    def _category_document(self, ctx, account, listing, snapshot, target):
        self._require_category_cli(ctx)
        raw = snapshot['product']
        family = raw['family']['id']
        plan = self._query.get_plan(ctx, listing.created_from_plan_id)
        classification = plan.content.paris_classification
        if (snapshot.get('public_contract') != 'v2' or raw.get('statusApproval') != 'rejected'
                or plan.status.value != 'confirmed' or classification is None
                or classification.family_id != family
                or plan.channel_account_key != listing.channel_account_key
                or plan.product_key != listing.product_key or plan.source_revision_id != listing.source_revision_id
                or {m.seller_sku or m.internal_sku for m in plan.members}
                   != {m.effective_seller_sku for m in listing.members}):
            raise InvalidStateError("Category repair requires an unchanged same-family rejected publish")
        tree = self._gateway.get_category_tree(account, family)
        matches = [c for c in tree.categories if c.category_id == target and c.is_selectable is True]
        if tree.family_id != family or len(matches) != 1 or target == raw['category']['id']:
            raise InvalidStateError("Target must be a different selectable category in the current family")
        document, _ = _patch(snapshot, require_changes=False)
        before = document['product']['category']
        document['product']['category'] = target
        evidence = {'family_id': family, 'target': matches[0].to_public()}
        return document, [{'scope':'product', 'field':'category', 'before':before, 'after':target}], evidence

    def preview_ppum(self, ctx, account_key, listing_key, *, expected_remote_fingerprint,
                     expected_schema_fingerprint, reason):
        self._require_ppum_cli(ctx)
        return self._preview(ctx, account_key, listing_key,
            expected_remote_fingerprint=expected_remote_fingerprint,
            expected_schema_fingerprint=expected_schema_fingerprint, reason=reason,
            changes={}, ppum_repair=True)

    @staticmethod
    def _require_ppum_cli(ctx):
        context = _admin(ctx)
        if context.source is not Source.CLI:
            raise PermissionDeniedError("PPUM repair requires the Admin CLI")

    def _ppum_document(self, ctx, listing, snapshot):
        from .paris_ppum import missing_ppum
        plan = self._query.get_plan(ctx, listing.created_from_plan_id)
        if (plan.status.value != 'confirmed' or plan.channel.value != 'paris'
                or plan.channel_account_key != listing.channel_account_key
                or plan.product_key != listing.product_key
                or plan.source_revision_id != listing.source_revision_id
                or not plan.members
                or any(m.units_per_sale != 1 or m.packaging_kind != 'uniform' for m in plan.members)
                or {m.seller_sku or m.internal_sku for m in plan.members}
                   != {m.effective_seller_sku for m in listing.members}):
            raise InvalidStateError("PPUM repair requires an unchanged frozen single-unit plan")
        document, _ = _patch(snapshot, require_changes=False)
        additions = missing_ppum(snapshot, 1)
        document['product']['attributes'].extend(additions)
        return document, [{'scope': 'product', 'attribute_id': a['id'], 'before': None,
                           'after': a['value']} for a in additions]

    def preview(self, ctx, account_key: str, listing_key: str, *, expected_remote_fingerprint: str,
                expected_schema_fingerprint: str, reason: str, changes: dict[str, Any]) -> dict[str, Any]:
        return self._preview(ctx, account_key, listing_key,
            expected_remote_fingerprint=expected_remote_fingerprint,
            expected_schema_fingerprint=expected_schema_fingerprint, reason=reason, changes=changes)

    def _preview(self, ctx, account_key: str, listing_key: str, *, expected_remote_fingerprint: str,
                expected_schema_fingerprint: str, reason: str, changes: dict[str, Any], ppum_repair: bool = False, category_target: str | None = None) -> dict[str, Any]:
        context = _admin(ctx); self._validate_reason(reason)
        if ppum_repair:
            self._require_ppum_cli(context)
        if category_target is not None:
            self._require_category_cli(context)
        if not context.idempotency_key:
            raise InvalidArgumentError("idempotency key is required", details={"reason": "idempotency_key_required"})
        if not re.fullmatch(r"[0-9a-f]{64}", str(expected_remote_fingerprint)) or not re.fullmatch(r"[0-9a-f]{64}", str(expected_schema_fingerprint)):
            raise InvalidArgumentError("current remote and schema fingerprints are required", details={"reason": "fingerprint_invalid"})
        self._gate.require_write_allowed(context, "channel.write")
        account = self._account(context, account_key); listing = self._listing(context, account_key, listing_key)
        self._require_published_source(context, listing)
        if listing.channel.value != "paris" or not isinstance(listing.external_listing_id, str):
            raise InvalidStateError("a mapped Paris listing is required", details={"reason": "listing_not_supported"})
        snapshot = self._read_remote_content(account, listing)
        binding_fp = self._assert_binding(listing, snapshot)
        remote_fp, schema_fp = _digest(snapshot["product"]), _digest(snapshot["schema"])
        if remote_fp != expected_remote_fingerprint or schema_fp != expected_schema_fingerprint:
            raise ConflictError("Paris listing or edit schema changed; read again before preview", details={"reason": "snapshot_stale"})
        category_repair = None
        if category_target is not None:
            document, diff, category_repair = self._category_document(context, account, listing, snapshot, category_target)
        else:
            document, diff = self._ppum_document(context, listing, snapshot) if ppum_repair else _patch(snapshot, changes)
        request_changes = {**changes, **({'category_repair': category_repair} if category_repair else {})}
        transport = snapshot.get("transport", "public")
        bff_document = None
        bff_fingerprint = None
        if transport == "bff":
            if not isinstance(snapshot.get("bff_document"), dict) or not isinstance(snapshot.get("bff_fingerprint"), str):
                raise InvalidStateError("Paris BFF content context is incomplete", details={"reason": "bff_context_invalid"})
            bff_document = _bff_update_document(snapshot["bff_document"], document, snapshot["product"], changes, snapshot["schema"])
            bff_fingerprint = snapshot["bff_fingerprint"]
        elif transport != "public":
            raise InvalidStateError("Paris content transport is unsupported", details={"reason": "transport_invalid"})
        now = self._clock().astimezone(timezone.utc)
        plan_id = hashlib.sha256(f"paris-content\n{account_key}\n{listing_key}\n{context.idempotency_key}".encode()).hexdigest()[:32]
        row_id = hashlib.sha256(f"{plan_id}\n{remote_fp}\n{schema_fp}".encode()).hexdigest()[:32]
        internal = {"schema": "paris-content-update-plan.v1", "plan_id": plan_id, "account_key": account_key,
                    "status": "PREVIEW", "version": 1, "created_at": now.isoformat(),
                    "expires_at": (now + timedelta(minutes=15)).isoformat(), "reason": reason.strip(),
                    "rows": [{"row_id": row_id, "item_id": listing.external_listing_id, "listing_key": listing_key,
                              "field": "content", "content_identity": f"paris-description:{listing.external_listing_id}",
                              "before": [{key: value for key, value in item.items() if key != "after"} for item in diff],
                              "after": [{key: value for key, value in item.items() if key != "before"} for item in diff],
                              "diff": diff, "fingerprint": remote_fp,
                              "schema_fingerprint": schema_fp, "changes": changes,
                              "transport": transport, "bff_fingerprint": bff_fingerprint,
                              "public_contract": snapshot.get("public_contract"),
                              "binding_fingerprint": binding_fp,
                              "proposal_fingerprint": _digest({"remote": remote_fp, "schema": schema_fp, "changes": request_changes}),
                              "patch_document": document, "bff_patch_document": bff_document,
                              "ppum_repair": ppum_repair, "category_repair": category_repair,
                              "remote_snapshot": ({"product": snapshot["product"], "transport": "bff",
                                                   "bff_document": bff_document} if transport == "bff" else
                                                  {"product": snapshot["product"], "transport": "public", "public_contract": "v2"}
                                                  if snapshot.get("public_contract") == "v2" else snapshot["product"]),
                              "status": "READY", "affected_item_ids": [listing.external_listing_id]}]}
        request_fp = _digest({"account_key": account_key, "listing_key": listing_key, "reason": reason.strip(),
                              "remote": remote_fp, "schema": schema_fp, "changes": request_changes})
        saved = self._store.save_preview(context, internal, fingerprint=request_fp, write_gate=self._gate)
        return _public_plan(saved)

    def get(self, ctx, account_key: str, plan_id: str) -> dict[str, Any]:
        context = _admin(ctx); self._account(context, account_key)
        plan = self._plan(account_key, plan_id)
        for row in plan["rows"]:
            listing = self._listing(context, account_key, row["listing_key"])
            if listing.external_listing_id != row["item_id"]:
                raise NotFoundError("Paris content plan was not found", details={"reason": "plan_not_found"})
            if _local_binding_fingerprint(listing) != row.get("binding_fingerprint"):
                plan["local_binding_state"] = "changed"
        return _public_plan(plan)

    def confirm(self, ctx, account_key: str, plan_id: str, *, expected_version: int) -> dict[str, Any]:
        context = _admin(ctx)
        if not context.idempotency_key:
            raise InvalidArgumentError("idempotency key is required", details={"reason": "idempotency_key_required"})
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
            raise InvalidArgumentError("expected version must be a positive integer", details={"reason": "version_invalid"})
        plan = self._plan(account_key, plan_id); self._account(context, account_key)
        if any(row.get("ppum_repair") for row in plan["rows"]):
            self._require_ppum_cli(context)
        if any(row.get("category_repair") for row in plan["rows"]):
            self._require_category_cli(context)
        with self._store.execution_guard(plan_id):
            fp = _digest({"account_key": account_key, "plan_id": plan_id, "expected_version": expected_version})
            self._gate.require_write_allowed(context, "channel.write")
            plan = self._store.confirm_plan(context, plan_id, expected_version=expected_version, fingerprint=fp,
                now=self._clock().astimezone(timezone.utc).isoformat(), write_gate=self._gate)
            if plan.pop("_confirm_replay", False): return _public_plan(plan)
            claim = self._store.claim_next(context, plan_id, write_gate=self._gate)
            if claim is None: return _public_plan(self._plan(account_key, plan_id))
            row = claim["row"]
            try:
                account = self._account(context, account_key); listing = self._listing(context, account_key, row["listing_key"])
                self._require_published_source(context, listing)
                if listing.external_listing_id != row["item_id"]:
                    self._finish(context, plan_id, row, "STALE", "本地 listing 绑定已变化。", None, True)
                    return _public_plan(self._plan(account_key, plan_id))
                if row.get("transport") == "bff":
                    live = self._gateway.paris_content_update_read(account, listing)
                elif row.get("public_contract") == "v2":
                    live = self._read_remote_content(account, listing)
                else:
                    live = self._gateway.paris_content_update_read_public(account, listing)
                binding_fp = self._assert_binding(listing, live)
                if binding_fp != row.get("binding_fingerprint"):
                    self._finish(context, plan_id, row, "STALE", "本地 SKU 与远端变体映射已变化。", None, True)
                    return _public_plan(self._plan(account_key, plan_id))
                if _digest(live["product"]) != row["fingerprint"] or _digest(live["schema"]) != row["schema_fingerprint"]:
                    self._finish(context, plan_id, row, "STALE", "渠道商品或可编辑 schema 已变化，请重新读取并预览。", None, True)
                    return _public_plan(self._plan(account_key, plan_id))
                if row.get('category_repair'):
                    fresh_doc, _, category = self._category_document(context, account, listing, live,
                        row['category_repair']['target']['category_id'])
                    if category != row['category_repair']:
                        raise ConflictError("The selected category changed after preview")
                else:
                    fresh_doc, _ = (self._ppum_document(context, listing, live) if row.get("ppum_repair")
                                    else _patch(live, row["changes"]))
                if fresh_doc != row["patch_document"]:
                    self._finish(context, plan_id, row, "STALE", "渠道完整更新文档与预览不一致。", None, True)
                    return _public_plan(self._plan(account_key, plan_id))
                if row.get("transport") == "bff":
                    if (live.get("transport") != "bff" or live.get("bff_fingerprint") != row.get("bff_fingerprint")
                            or _bff_update_document(live.get("bff_document"), fresh_doc, live["product"], row["changes"], live["schema"]) != row.get("bff_patch_document")):
                        self._finish(context, plan_id, row, "STALE", "BFF 完整上下文已变化，请重新读取并预览。", None, True)
                        return _public_plan(self._plan(account_key, plan_id))
            except Exception as exc:
                code = _reason(exc)
                self._finish(context, plan_id, row, "BLOCKED", f"发送前复核失败 ({code or 'preflight_failed'})。", _safe_diagnostic(exc), True)
                return _public_plan(self._plan(account_key, plan_id))
            try:
                self._gate.require_write_allowed(context, "channel.write")
                if row.get("transport") == "bff":
                    self._gateway.paris_content_update_write(account, listing, row["bff_patch_document"], row["bff_fingerprint"])
                else:
                    self._gateway.description_update_write(account, listing, row["patch_document"], row["fingerprint"])
            except Exception as exc:
                if _reason(exc) in {"description_snapshot_stale", "content_bff_snapshot_stale"}:
                    self._finish(context, plan_id, row, "STALE", "远端商品在执行前发生变化，请重新预览。", None, True)
                else:
                    self._finish(context, plan_id, row, "UNKNOWN", "Paris 写入结果未知，只能只读对账。", _safe_diagnostic(exc), False)
                return _public_plan(self._plan(account_key, plan_id))
            try:
                observed = self._gateway.paris_content_update_verify(account, listing, row["patch_document"], row["remote_snapshot"])
            except Exception as exc:
                observed = _readback_failure(exc)
            matches = isinstance(observed, dict) and observed.get("matches") is True
            self._finish(context, plan_id, row, "SUCCEEDED" if matches else "UNKNOWN",
                         None if matches else "写后只读回读未确认完整内容。", observed, matches)
            return _public_plan(self._plan(account_key, plan_id))

    def reconcile(self, ctx, account_key: str, plan_id: str) -> dict[str, Any]:
        context = _admin(ctx); plan = self._plan(account_key, plan_id)
        self._gate.require_write_allowed(context, "channel.write")
        with self._store.execution_guard(plan_id):
            plan = self._plan(account_key, plan_id)
            account = self._account(context, account_key)
            if plan["status"] == "PREVIEW":
                return _public_plan(plan)
            for row in plan["rows"]:
                if row["status"] not in {"SENDING", "UNKNOWN", "READY"}: continue
                # A separate manual recovery owns its own readback state; the original
                # UNKNOWN row and lock must remain untouched and cannot be inferred successful.
                if row["status"] == "UNKNOWN" and isinstance(plan.get("manual_recovery"), dict):
                    continue
                try:
                    listing = self._listing(context, account_key, row["listing_key"])
                    self._require_published_source(context, listing)
                    if listing.external_listing_id != row["item_id"] or _local_binding_fingerprint(listing) != row.get("binding_fingerprint"):
                        # Keep UNKNOWN/SENDING locked when local identity no longer proves which remote object this plan targeted.
                        if row["status"] in {"UNKNOWN", "SENDING"}:
                            continue
                        self._finish(context, plan_id, row, "STALE", "本地 listing 绑定已变化。", None, True, reconcile=True)
                        continue
                    if row["status"] == "READY":
                        self._finish(context, plan_id, row, "STALE", "确认流程中断，未发送内容；请重新预览。", None, True, reconcile=True)
                        continue
                    observed = self._gateway.paris_content_update_verify(account, listing, row["patch_document"], row["remote_snapshot"])
                    matches = isinstance(observed, dict) and observed.get("matches") is True
                except Exception as exc:
                    observed, matches = _readback_failure(exc), False
                self._finish(context, plan_id, row, "SUCCEEDED" if matches else "UNKNOWN",
                             None if matches else "只读对账仍未确认内容修改。", observed, matches, reconcile=True)
            return _public_plan(self._plan(account_key, plan_id))

    def _finish(self, ctx, plan_id, row, status, reason, observed, release, reconcile=False):
        return self._store.finish_row(ctx, plan_id, row["row_id"], status=status, reason=reason,
            observed=observed, now=self._clock().astimezone(timezone.utc).isoformat(), release_lock=release,
            reconcile=reconcile, write_gate=self._gate)

    def _plan(self, account_key, plan_id):
        plan = self._store.get_plan(plan_id)
        if plan is None or plan.get("account_key") != account_key or plan.get("schema") != "paris-content-update-plan.v1":
            raise NotFoundError("Paris content plan was not found", details={"reason": "plan_not_found"})
        return plan

    def _account(self, ctx, key):
        account = self._accounts.get_account(ctx, key)
        if account is None or getattr(getattr(account, "channel", None), "value", None) != "paris" or getattr(getattr(account, "status", None), "value", getattr(account, "status", None)) != "enabled":
            raise NotFoundError("Paris channel account was not found", details={"reason": "account_not_found"})
        return account

    def _listing(self, ctx, account_key, listing_key):
        listing = self._query.get_listing(ctx, account_key, listing_key)
        if listing is None or listing.channel.value != "paris" or listing.channel_account_key != account_key or listing.listing_key != listing_key:
            raise NotFoundError("Paris listing was not found", details={"reason": "listing_not_found"})
        return listing

    def _require_published_source(self, ctx, listing):
        submissions = self._query.list_submissions_for_listing(ctx, listing.channel_account_key, listing.listing_key)
        sources = [item for item in submissions if item.channel is Channel.PARIS and item.operation is SubmissionOperation.PUBLISH and item.plan_id == listing.created_from_plan_id]
        if len(sources) != 1:
            raise InvalidStateError("a unique successful Paris publish source is required", details={"reason": "source_publish_missing_or_ambiguous"})
        source = sources[0]
        if source.status is not SubmissionStatus.SUCCEEDED or not source.attempts or source.attempts[-1].outcome.value != "succeeded" or source.resubmits_submission_id is not None:
            raise InvalidStateError("the Paris publish source is not successful", details={"reason": "source_publish_not_successful"})
        jobs = self._query.list_jobs_for_submission(ctx, source.submission_id)
        if not jobs or any(job.status.value != "succeeded" for job in jobs):
            raise InvalidStateError("the Paris publish source has unsettled jobs", details={"reason": "source_publish_jobs_unsettled"})

    @staticmethod
    def _assert_binding(listing, snapshot):
        product = snapshot.get("product") if isinstance(snapshot, dict) else None
        remote = product.get("variants") if isinstance(product, dict) else None
        if not isinstance(remote, list) or not remote or len(remote) > _MAX_VARIANTS:
            raise InvalidStateError("Paris variant binding is incomplete", details={"reason": "variant_binding_invalid"})
        expected: dict[str, str] = {}
        for member in listing.members:
            variant_id = member.external_variant_id
            seller_sku = member.effective_seller_sku
            if not isinstance(variant_id, str) or not isinstance(seller_sku, str) or variant_id in expected:
                raise InvalidStateError("local Paris variant mapping is incomplete", details={"reason": "variant_binding_invalid"})
            expected[variant_id] = seller_sku
        actual: dict[str, str] = {}
        for variant in remote:
            if not isinstance(variant, dict) or not isinstance(variant.get("id"), str) or not isinstance(variant.get("skuSeller"), str) or variant["id"] in actual:
                raise InvalidStateError("remote Paris variant identity is incomplete", details={"reason": "variant_binding_invalid"})
            actual[variant["id"]] = variant["skuSeller"]
        if actual != expected:
            raise InvalidStateError("Paris listing variants do not exactly match the local mapping", details={"reason": "variant_binding_mismatch"})
        return _local_binding_fingerprint(listing)

    @staticmethod
    def _validate_reason(reason):
        if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 500:
            raise InvalidArgumentError("a reason is required", details={"reason": "reason_invalid"})

    @staticmethod
    def _read_attributes(attrs, schema):
        fields = {item.get("id"): item for item in schema if isinstance(item, dict)}
        return [{"id": item.get("id"), "value": item.get("value"), "option_id": item.get("optionId"),
                 "label": fields.get(item.get("id"), {}).get("name"), "type": fields.get(item.get("id"), {}).get("type"),
                 "options": fields.get(item.get("id"), {}).get("options", []), "editable": fields.get(item.get("id"), {}).get("editable", False),
                 "max_length": fields.get(item.get("id"), {}).get("max_length"),
                 "reason": fields.get(item.get("id"), {}).get("reason") or (None if item.get("id") in fields else "attribute_not_in_current_schema")} for item in attrs]

    @classmethod
    def _read_variants(cls, variants, schema):
        output = []
        for item in variants:
            result = {"id": item.get("id"), "sku_seller": item.get("skuSeller"),
                      "attributes": cls._read_attributes(item.get("attributes", []), schema),
                      "medias": [{"position": media.get("position"), "src": media.get("src"),
                                  **({"name": media["name"]} if "name" in media else {})}
                                 for media in item.get("medias", [])]}
            status = item.get("status")
            if status is not None:
                result["status"] = _normalize_variant_status(status)
            output.append(result)
        return output


def _public_plan(plan):
    result = {key: value for key, value in plan.items() if not key.startswith("_")}
    result["rows"] = [{key: value for key, value in row.items() if key not in {"remote_snapshot", "patch_document", "bff_patch_document", "bff_fingerprint", "changes"}} for row in plan.get("rows", [])]
    recovery = result.get("manual_recovery")
    if isinstance(recovery, dict):
        result["manual_recovery"] = {key: value for key, value in recovery.items() if key not in {"patch_document", "bff_patch_document", "remote_snapshot"}}
    return result


def _local_binding_fingerprint(listing):
    expected: dict[str, str] = {}
    for member in listing.members:
        variant_id = member.external_variant_id
        seller_sku = member.effective_seller_sku
        if not isinstance(variant_id, str) or not isinstance(seller_sku, str) or variant_id in expected:
            raise InvalidStateError("local Paris variant mapping is incomplete", details={"reason": "variant_binding_invalid"})
        expected[variant_id] = seller_sku
    members = [member.to_public() for member in listing.members]
    return _digest({"account_key": listing.channel_account_key, "listing_key": listing.listing_key,
                    "external_listing_id": listing.external_listing_id,
                    "members": sorted(members, key=lambda item: item["member_key"])})


def _reason(exc):
    for item in (exc, getattr(exc, "channel_error", None), getattr(exc, "details", None)):
        if isinstance(item, Mapping):
            value = item.get("reason") or item.get("code")
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", value): return value
        else:
            value = getattr(item, "code", None) or getattr(item, "reason", None)
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", value): return value
    return None


def _readback_failure(exc):
    return {"matches": False, "read_error": _safe_diagnostic(exc) or {"code": _reason(exc) or "read_failed"}}


def _safe_diagnostic(exc):
    error = getattr(exc, "channel_error", None)
    to_public = getattr(error, "to_public", None)
    if not callable(to_public): to_public = getattr(exc, "to_public", None)
    if callable(to_public):
        try:
            result = to_public()
            if isinstance(result, dict): return result
        except Exception: pass
    return None


__all__ = ["ParisContentService", "SCHEMA"]
