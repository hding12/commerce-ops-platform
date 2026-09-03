"""Local validation for versioned Ripley product-import drafts."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


IMPORT_DRAFT_SCHEMA = "ripley-import-draft/v1"
VALIDATION_REPORT_SCHEMA = "ripley-import-validation-report/v1"


class ImportDraftError(ValueError):
    """Raised when an import draft cannot be parsed as the supported contract."""


def load_import_draft(path: str) -> dict[str, Any]:
    input_path = Path(path).expanduser().resolve()
    if not input_path.exists():
        raise ImportDraftError(f"Import draft not found: {input_path}")
    try:
        draft = json.loads(input_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ImportDraftError(f"Import draft is not valid JSON: {input_path}") from exc
    if not isinstance(draft, dict):
        raise ImportDraftError("Import draft root must be a JSON object.")
    if draft.get("schema_version") != IMPORT_DRAFT_SCHEMA:
        raise ImportDraftError(
            f"Unsupported import draft schema. Expected '{IMPORT_DRAFT_SCHEMA}'."
        )
    return draft


def validate_import_draft(
    *,
    draft: dict[str, Any],
    catalog_manifest: dict[str, Any],
    catalog_resources: dict[str, dict[str, Any]],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate a draft entirely locally against one catalog cache snapshot."""

    errors: list[dict[str, Any]] = []
    products = draft.get("products")
    if not isinstance(products, list) or not products:
        _add_error(errors, None, None, "products", "PRODUCTS_REQUIRED", "products must be a non-empty array.")
        products = []

    hierarchy_items = _list_resource(catalog_resources, "hierarchies", "hierarchies")
    attribute_items = _list_resource(catalog_resources, "attributes", "attributes")
    value_list_items = _list_resource(catalog_resources, "values_lists", "values_lists")
    hierarchy_codes = {str(item.get("code")) for item in hierarchy_items if item.get("code")}
    parent_codes = {str(item.get("parent_code")) for item in hierarchy_items if item.get("parent_code")}
    parent_by_code = {
        str(item.get("code")): str(item.get("parent_code"))
        for item in hierarchy_items
        if item.get("code")
    }
    leaf_codes = hierarchy_codes - parent_codes
    attributes_by_code = {
        str(item.get("code")): item for item in attribute_items if isinstance(item.get("code"), str)
    }
    values_by_list_code = {
        str(item.get("code")): item for item in value_list_items if isinstance(item.get("code"), str)
    }
    leaf_only = bool(
        catalog_resources.get("platform_configuration", {})
        .get("features", {})
        .get("catalog", {})
        .get("product_import_only_on_leaf")
    )

    seen_skus: set[str] = set()
    for index, product in enumerate(products):
        if not isinstance(product, dict):
            _add_error(errors, index, None, "product", "PRODUCT_OBJECT_REQUIRED", "Each products entry must be an object.")
            continue
        sku = product.get("sku_seller")
        sku_label = sku if isinstance(sku, str) else None
        if not _has_value(sku):
            _add_error(errors, index, sku_label, "sku_seller", "SKU_REQUIRED", "sku_seller is required.")
        elif not isinstance(sku, str):
            _add_error(errors, index, None, "sku_seller", "SKU_TEXT_REQUIRED", "sku_seller must be text.")
        else:
            if sku in seen_skus:
                _add_error(errors, index, sku, "sku_seller", "SKU_DUPLICATE", "sku_seller must be unique inside the draft.")
            seen_skus.add(sku)
            _validate_attribute_value(
                errors=errors,
                index=index,
                sku=sku,
                field="sku_seller",
                value=sku,
                attribute=attributes_by_code.get("sku_seller"),
                values_by_list_code=values_by_list_code,
            )

        category_code = product.get("category_code")
        if not _has_value(category_code):
            _add_error(errors, index, sku_label, "category_code", "CATEGORY_REQUIRED", "category_code is required.")
            category_code = None
        elif not isinstance(category_code, str):
            _add_error(errors, index, sku_label, "category_code", "CATEGORY_TEXT_REQUIRED", "category_code must be text.")
            category_code = None
        elif category_code not in hierarchy_codes:
            _add_error(errors, index, sku_label, "category_code", "CATEGORY_UNKNOWN", "category_code is not present in this catalog snapshot.")
        elif leaf_only and category_code not in leaf_codes:
            _add_error(errors, index, sku_label, "category_code", "CATEGORY_NOT_LEAF", "category_code must be a leaf category on this platform.")

        raw_attributes = product.get("attributes", {})
        if not isinstance(raw_attributes, dict):
            _add_error(errors, index, sku_label, "attributes", "ATTRIBUTES_OBJECT_REQUIRED", "attributes must be an object.")
            continue
        applicable = _applicable_attributes(
            attribute_items,
            _category_ancestry(category_code, parent_by_code),
        )
        for code, attribute in applicable.items():
            if code in {"categorias", "sku_seller"} or not attribute.get("required"):
                continue
            if not _has_value(raw_attributes.get(code)):
                _add_error(errors, index, sku_label, code, "ATTRIBUTE_REQUIRED", f"Required attribute '{code}' is missing.")

        for code, value in raw_attributes.items():
            if not isinstance(code, str):
                _add_error(errors, index, sku_label, "attributes", "ATTRIBUTE_CODE_TEXT_REQUIRED", "Attribute codes must be text.")
                continue
            attribute = applicable.get(code)
            if attribute is None:
                _add_error(errors, index, sku_label, code, "ATTRIBUTE_NOT_ALLOWED", "Attribute is not available for the selected category in this snapshot.")
                continue
            _validate_attribute_value(
                errors=errors,
                index=index,
                sku=sku_label,
                field=code,
                value=value,
                attribute=attribute,
                values_by_list_code=values_by_list_code,
            )

    validated_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return {
        "schema_version": VALIDATION_REPORT_SCHEMA,
        "validated_at": validated_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "catalog_snapshot": {
            "snapshot_id": catalog_manifest.get("snapshot_id"),
            "cached_at": catalog_manifest.get("cached_at"),
            "shop_id": catalog_manifest.get("shop_id"),
        },
        "summary": {
            "product_count": len(products),
            "error_count": len(errors),
            "warning_count": 0,
            "valid": not errors,
        },
        "errors": errors,
        "warnings": [],
    }


def _list_resource(resources: dict[str, dict[str, Any]], resource: str, key: str) -> list[dict[str, Any]]:
    payload = resources.get(resource, {})
    values = payload.get(key)
    return [item for item in values if isinstance(item, dict)] if isinstance(values, list) else []


def _applicable_attributes(
    attributes: Iterable[dict[str, Any]],
    category_ancestry: list[str],
) -> dict[str, dict[str, Any]]:
    applicable: dict[str, tuple[int, dict[str, Any]]] = {}
    scope_rank = {code: index for index, code in enumerate(category_ancestry)}
    for attribute in attributes:
        code = attribute.get("code")
        hierarchy_code = attribute.get("hierarchy_code")
        if not isinstance(code, str):
            continue
        rank = -1 if hierarchy_code in (None, "") else scope_rank.get(str(hierarchy_code))
        if rank is None:
            continue
        current = applicable.get(code)
        if current is None or rank >= current[0]:
            applicable[code] = (rank, attribute)
    return {code: item for code, (_, item) in applicable.items()}


def _category_ancestry(category_code: str | None, parent_by_code: dict[str, str]) -> list[str]:
    """Return root-to-leaf codes so ancestor-scoped attributes apply to descendants."""

    if not category_code or category_code not in parent_by_code:
        return []
    codes: list[str] = []
    current = category_code
    while current and current not in codes:
        codes.append(current)
        current = parent_by_code.get(current, "")
    codes.reverse()
    return codes


def _validate_attribute_value(
    *,
    errors: list[dict[str, Any]],
    index: int,
    sku: str | None,
    field: str,
    value: Any,
    attribute: dict[str, Any] | None,
    values_by_list_code: dict[str, dict[str, Any]],
) -> None:
    if attribute is None or not _has_value(value):
        return
    values = value if isinstance(value, list) else [value]
    for item in values:
        if not isinstance(item, str):
            _add_error(errors, index, sku, field, "ATTRIBUTE_TEXT_REQUIRED", "Attribute values must be text or an array of text values.")
            continue
        _validate_text_rules(errors, index, sku, field, item, attribute.get("validations"))
        _validate_allowed_values(errors, index, sku, field, item, attribute, values_by_list_code)


def _validate_text_rules(
    errors: list[dict[str, Any]],
    index: int,
    sku: str | None,
    field: str,
    value: str,
    validations: Any,
) -> None:
    if not isinstance(validations, str):
        return
    max_length = _integer_rule(validations, "MAX_LENGTH")
    if max_length is not None and len(value) > max_length:
        _add_error(errors, index, sku, field, "MAX_LENGTH", f"Value exceeds maximum length {max_length}.")
    min_length = _integer_rule(validations, "MIN_LENGTH")
    if min_length is not None and len(value) < min_length:
        _add_error(errors, index, sku, field, "MIN_LENGTH", f"Value is shorter than minimum length {min_length}.")
    regexp = _string_rule(validations, "REGEXP")
    if regexp:
        try:
            matches = re.fullmatch(regexp, value) is not None
        except re.error:
            matches = True
        if not matches:
            _add_error(errors, index, sku, field, "REGEXP", "Value does not match the platform validation pattern.")
    forbidden_words = _forbidden_words_rule(validations)
    value_normalized = value.casefold()
    for word in forbidden_words:
        if word.casefold() in value_normalized:
            _add_error(errors, index, sku, field, "FORBIDDEN_WORD", "Value contains a platform-forbidden word or token.")
            break


def _integer_rule(validations: str, name: str) -> int | None:
    match = re.search(rf"(?:^|,){re.escape(name)}\|(\d+)", validations)
    return int(match.group(1)) if match else None


def _string_rule(validations: str, name: str) -> str | None:
    match = re.search(rf"(?:^|,){re.escape(name)}\|(.+?)(?=,(?:[A-Z_]+)\||$)", validations)
    return match.group(1) if match else None


def _forbidden_words_rule(validations: str) -> list[str]:
    marker = "FORBIDDEN_WORDS|\""
    if marker not in validations:
        return []
    words_text = validations.split(marker, 1)[1]
    if '"' in words_text:
        words_text = words_text.rsplit('"', 1)[0]
    return [word.strip() for word in words_text.split(",") if word.strip()]


def _validate_allowed_values(
    errors: list[dict[str, Any]],
    index: int,
    sku: str | None,
    field: str,
    value: str,
    attribute: dict[str, Any],
    values_by_list_code: dict[str, dict[str, Any]],
) -> None:
    allowed_codes: set[str] = set()
    direct_values = attribute.get("values")
    if isinstance(direct_values, list):
        allowed_codes.update(str(item.get("code")) for item in direct_values if isinstance(item, dict) and item.get("code"))
    values_list_code = attribute.get("values_list")
    if isinstance(values_list_code, str):
        values_list = values_by_list_code.get(values_list_code, {})
        listed_values = values_list.get("values") if isinstance(values_list, dict) else []
        if isinstance(listed_values, list):
            allowed_codes.update(str(item.get("code")) for item in listed_values if isinstance(item, dict) and item.get("code"))
    if allowed_codes and value not in allowed_codes:
        _add_error(errors, index, sku, field, "VALUE_NOT_ALLOWED", "Value is not present in the platform values list.")


def _has_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return bool(value)
    return True


def _add_error(
    errors: list[dict[str, Any]],
    product_index: int | None,
    sku_seller: str | None,
    field: str,
    code: str,
    message: str,
) -> None:
    errors.append(
        {
            "product_index": product_index,
            "sku_seller": sku_seller,
            "field": field,
            "code": code,
            "message": message,
        }
    )
