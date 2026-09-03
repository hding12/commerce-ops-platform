"""Compile product-core channel input into a local Ripley import draft."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ripley_ops.core.import_validation import IMPORT_DRAFT_SCHEMA


class PublishPrepareError(ValueError):
    """Raised when product-core channel input cannot be compiled safely."""


@dataclass(frozen=True)
class PrepareOverrides:
    category_code: str | None = None
    sku_seller: str | None = None
    brand_code: str | None = None
    image_url: str | None = None
    attributes: dict[str, str] = field(default_factory=dict)


def load_product_core_channel_input(path: str) -> dict[str, Any]:
    input_path = Path(path).expanduser().resolve()
    if not input_path.exists():
        raise PublishPrepareError(f"Channel input not found: {input_path}")
    try:
        payload = json.loads(input_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PublishPrepareError(f"Channel input is not valid JSON: {input_path}") from exc
    if not isinstance(payload, dict):
        raise PublishPrepareError("Channel input root must be a JSON object.")
    if payload.get("channel") != "ripley-cl":
        raise PublishPrepareError("Channel input must declare channel='ripley-cl'.")
    if not isinstance(payload.get("product_key"), str) or not payload["product_key"].strip():
        raise PublishPrepareError("Channel input must contain a non-empty product_key.")
    return payload


def parse_attribute_overrides(raw_values: list[str]) -> dict[str, str]:
    attributes: dict[str, str] = {}
    for raw in raw_values:
        if "=" not in raw:
            raise PublishPrepareError(f"Invalid --attribute format: {raw}. Expected CODE=VALUE.")
        code, value = raw.split("=", 1)
        code = code.strip()
        value = value.strip()
        if not code or not value:
            raise PublishPrepareError(f"Invalid --attribute format: {raw}. Expected CODE=VALUE.")
        attributes[code] = value
    return attributes


def compile_import_draft(
    channel_input: dict[str, Any],
    *,
    overrides: PrepareOverrides | None = None,
) -> dict[str, Any]:
    """Compile a draft without guessing category, brand code, or media URL."""

    if channel_input.get("channel") != "ripley-cl":
        raise PublishPrepareError("Channel input must declare channel='ripley-cl'.")
    product_key = channel_input.get("product_key")
    if not isinstance(product_key, str) or not product_key.strip():
        raise PublishPrepareError("Channel input must contain a non-empty product_key.")

    overrides = overrides or PrepareOverrides()
    mapping = _ripley_mapping(channel_input)
    mapped_attributes = mapping.get("attributes", {})
    if not isinstance(mapped_attributes, dict):
        raise PublishPrepareError("channel_mappings.ripley.attributes must be an object when provided.")

    attributes: dict[str, Any] = {}
    title = _localized_text(channel_input, "title_full") or _localized_text(channel_input, "title")
    if title:
        attributes["Titulo"] = title
    description = _description(channel_input)
    if description:
        attributes["Descripcion"] = description
    attributes.update(mapped_attributes)
    if overrides.brand_code is not None:
        attributes["Marca"] = overrides.brand_code
    if overrides.image_url is not None:
        attributes["imagen1"] = overrides.image_url
    attributes.update(overrides.attributes)

    category_code = _select_string(
        overrides.category_code,
        mapping.get("category_code"),
        field="category_code",
    )
    sku_seller = _select_string(
        overrides.sku_seller,
        mapping.get("sku_seller"),
        product_key,
        field="sku_seller",
    )
    return {
        "schema_version": IMPORT_DRAFT_SCHEMA,
        "products": [
            {
                "sku_seller": sku_seller or "",
                "category_code": category_code or "",
                "attributes": attributes,
            }
        ],
        "source": {
            "channel": "ripley-cl",
            "product_key": product_key,
            "product_core_exported_at": channel_input.get("exported_at"),
            "product_core_source_path": channel_input.get("source_product_path"),
        },
    }


def _ripley_mapping(channel_input: dict[str, Any]) -> dict[str, Any]:
    channel_mappings = channel_input.get("channel_mappings", {})
    if channel_mappings is None:
        return {}
    if not isinstance(channel_mappings, dict):
        raise PublishPrepareError("channel_mappings must be an object when provided.")
    mapping = channel_mappings.get("ripley", {})
    if mapping is None:
        return {}
    if not isinstance(mapping, dict):
        raise PublishPrepareError("channel_mappings.ripley must be an object when provided.")
    return mapping


def _select_string(*values: Any, field: str) -> str | None:
    for value in values:
        if value is None:
            continue
        if not isinstance(value, str):
            raise PublishPrepareError(f"{field} must be text when provided.")
        return value
    return None


def _localized_text(channel_input: dict[str, Any], field: str) -> str | None:
    localized_texts = channel_input.get("localized_texts", {})
    if not isinstance(localized_texts, dict):
        return None
    translations = localized_texts.get(field, {})
    if not isinstance(translations, dict):
        return None
    value = translations.get("es-CL")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _description(channel_input: dict[str, Any]) -> str | None:
    detail_content = channel_input.get("detail_content", {})
    localized_detail = detail_content.get("es-CL") if isinstance(detail_content, dict) else None
    if isinstance(localized_detail, dict):
        parts: list[str] = []
        summary = localized_detail.get("pdp_summary")
        if isinstance(summary, str) and summary.strip():
            parts.append(summary.strip())
        bullets = localized_detail.get("feature_bullets")
        if isinstance(bullets, list):
            parts.extend(f"- {item.strip()}" for item in bullets if isinstance(item, str) and item.strip())
        sections = localized_detail.get("sections")
        if isinstance(sections, list):
            parts.extend(
                item["body"].strip()
                for item in sections
                if isinstance(item, dict) and isinstance(item.get("body"), str) and item["body"].strip()
            )
        if parts:
            return "\n".join(parts)
    return _localized_text(channel_input, "short_description")
