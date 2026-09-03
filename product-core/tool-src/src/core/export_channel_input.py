from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from core.catalog_structure import CatalogStructureError, require_valid_catalog_structure
from runtime.export_store import write_channel_export
from runtime.product_store import product_json_path, read_product
from runtime.config_loader import load_product_type


class ExportChannelInputError(Exception):
    """Raised when channel input export fails."""


@dataclass
class ExportChannelInputRequest:
    channel: str
    product_key: str
    price: float | None = None


_VALID_CHANNELS = {"mercado-libre", "walmart-cl", "paris", "ripley-cl"}

_MERCADO_LIBRE_CATEGORY_HINTS = {
    "shawl": "Vestuario y Calzado > Accesorios de Moda > Bufandas y Pañuelos > Bufandas, Chalinas y Pañuelos",
    "leggings": "Vestuario y Calzado > Calzas",
}

# 渠道特有固定属性：与类目绑定的固定值，不需商品层理解其含义
_MERCADO_LIBRE_FIXED_ATTRIBUTES: dict[str, dict[str, list[dict[str, str]]]] = {
    "toalla-y-toallon": {
        "MLC417930": [
            {"id": "TOWEL_TYPE", "value_name": "Toalla y toallon"},
        ],
    },
}

# Walmart Chile 类目路径提示（walmart-cl channel）
_WALMART_CL_CATEGORY_HINTS = {
    "shawl": "Chile > Home > Home Decor > Throw Pillows & Blankets > Blankets & Throws",
    "leggings": "Chile > Clothing > Women's Clothing > Leggings",
}

# Paris: internal semantics facts that MUST NOT be emitted as attributes
_INTERNAL_SEMANTICS_KEYS: set[str] = {
    "usage_hint",
    "size_scheme_hint",
    "likely_product_form",
}

# Paris: store-agnostic mapping from product_type fact keys to attribute definitions.
# Attributes with a known real UUID (like color) are configured with an actual id.
# Attributes that need registry resolution at build time (brand, model, main_material, size)
# use source_key instead — their id is None and they go in the unresolved lists.
_PRODUCT_TYPE_TO_PARIS_ATTRS: dict[str, dict[str, Any]] = {
    "cleaning-wipes": {
        "attributes": {
            "brand": {"source_key": "brand", "type": "text"},
            "model": {"source_key": "model", "type": "text"},
            "main_material": {"source_key": "main_material", "type": "text"},
        },
        "variant_schemas": {
            "color": {"attribute_id": "705bb298-6558-425c-9a4c-3e1b65c73060"},
        },
    },
    "shawl": {
        "attributes": {
            "brand": {"source_key": "brand", "type": "text"},
            "model": {"source_key": "model", "type": "text"},
            "main_material": {"source_key": "main_material", "type": "text"},
            "color": {"id": "705bb298-6558-425c-9a4c-3e1b65c73060", "type": "option"},
        },
        "variant_schemas": {
            "color": {"attribute_id": "705bb298-6558-425c-9a4c-3e1b65c73060"},
            "size": {"source_key": "size"},
        },
    },
    "toalla-y-toallon": {
        "attributes": {
            "brand": {"source_key": "brand", "type": "text"},
            "model": {"source_key": "model", "type": "text"},
            "main_material": {"source_key": "main_material", "type": "text"},
            "color": {"id": "705bb298-6558-425c-9a4c-3e1b65c73060", "type": "option"},
        },
        "variant_schemas": {
            "color": {"attribute_id": "705bb298-6558-425c-9a4c-3e1b65c73060"},
            "size": {"source_key": "size"},
        },
    },
    "women_briefs": {
        "attributes": {
            "brand": {"source_key": "brand", "type": "text"},
            "model": {"source_key": "model", "type": "text"},
            "main_material": {"source_key": "main_material", "type": "text"},
            "color": {"id": "705bb298-6558-425c-9a4c-3e1b65c73060", "type": "option"},
        },
        "variant_schemas": {
            "color": {"attribute_id": "705bb298-6558-425c-9a4c-3e1b65c73060"},
            "size": {"source_key": "size"},
        },
    },
}


def _build_paris_attributes(product: dict[str, Any]) -> dict[str, Any]:
    """Build the Paris compiled attributes block from product facts + product_type mapping.

    Returns a dict with:
      product_attributes: list of {id, value, type} for RESOLVED attributes (those with a real UUID)
      variant_attribute_schemas: list of {axis, attribute_id} for resolved variant schemas
      unresolved_product_attributes: list of {source_key, value, type} for attributes needing registry resolution
      unresolved_variant_attribute_schemas: list of {axis, source_key} for variant axes needing resolution
      compiled_at: ISO timestamp
      compiler: tool identifier string

    Internal semantics facts (usage_hint, size_scheme_hint, likely_product_form) are
    NEVER emitted in this block — they are not Paris attributes.
    """
    product_type = product["product_type"]
    product_key = product["product_key"]
    mapping = _PRODUCT_TYPE_TO_PARIS_ATTRS.get(product_type)
    if mapping is None:
        raise ExportChannelInputError(
            f"Cannot export {product_key} to Paris: "
            f"product_type '{product_type}' has no Paris attribute mapping configured. "
            f"Add an entry to _PRODUCT_TYPE_TO_PARIS_ATTRS in export_channel_input.py "
            f"with attribute definitions for this product type."
        )

    attrs_config = mapping["attributes"]
    facts = _build_facts(product)

    product_attributes: list[dict[str, Any]] = []
    unresolved_product_attributes: list[dict[str, Any]] = []
    for key, value in facts.items():
        # Skip sale_format / units_per_pack — these are structural, not attributes
        if key in ("sale_format", "units_per_pack"):
            continue
        # Skip internal semantics — these are NOT Paris attributes
        if key in _INTERNAL_SEMANTICS_KEYS:
            continue
        if key in attrs_config:
            attr_def = attrs_config[key]
            entry = {
                "value": str(value) if not isinstance(value, str) else value,
                "type": attr_def["type"],
            }
            if "id" in attr_def and attr_def["id"] is not None:
                # Has a real UUID — resolved
                entry["id"] = attr_def["id"]
                product_attributes.append(entry)
            elif "source_key" in attr_def:
                # Needs registry resolution
                entry["source_key"] = attr_def["source_key"]
                unresolved_product_attributes.append(entry)

    variant_attribute_schemas: list[dict[str, Any]] = []
    unresolved_variant_attribute_schemas: list[dict[str, Any]] = []
    for axis, schema_def in mapping.get("variant_schemas", {}).items():
        if "attribute_id" in schema_def and schema_def["attribute_id"] is not None:
            variant_attribute_schemas.append({
                "axis": axis,
                "attribute_id": schema_def["attribute_id"],
            })
        elif "source_key" in schema_def:
            unresolved_variant_attribute_schemas.append({
                "axis": axis,
                "source_key": schema_def["source_key"],
            })

    now = datetime.now().astimezone().isoformat(timespec="seconds")
    return {
        "product_attributes": product_attributes,
        "variant_attribute_schemas": variant_attribute_schemas,
        "unresolved_product_attributes": unresolved_product_attributes,
        "unresolved_variant_attribute_schemas": unresolved_variant_attribute_schemas,
        "compiled_at": now,
        "compiler": "product-core export channel-input --channel paris",
    }


def _build_channel_hints(product: dict[str, Any], channel: str, price: float | None = None) -> dict[str, Any]:
    product_type = product["product_type"]
    hints: dict[str, Any] = {}

    if channel == "mercado-libre":
        if product_type in _MERCADO_LIBRE_CATEGORY_HINTS:
            hints["category_path_hint"] = _MERCADO_LIBRE_CATEGORY_HINTS[product_type]
        fixed = _MERCADO_LIBRE_FIXED_ATTRIBUTES.get(product_type, {})
        if fixed:
            hints["fixed_attributes"] = fixed
    elif channel == "walmart-cl":
        if product_type in _WALMART_CL_CATEGORY_HINTS:
            hints["category_path_hint"] = _WALMART_CL_CATEGORY_HINTS[product_type]
        if price is not None:
            hints["price"] = price
    elif channel == "paris":
        if price is not None:
            hints["price"] = price
    elif channel == "ripley-cl":
        hints["locale"] = "es_CL"
        hints["currency"] = "CLP"
        if price is not None:
            hints["price"] = price

    # Include title_policy from product type config (channel-agnostic)
    try:
        pt_config = load_product_type(product_type)
        title_policy = pt_config.get("title_policy")
        if title_policy:
            hints["title_policy"] = title_policy
    except Exception:
        pass

    return hints


def _build_facts(product: dict[str, Any]) -> dict[str, Any]:
    facts: dict[str, Any] = {
        "sale_format": product["sale_format"],
        "units_per_pack": product["units_per_pack"],
    }
    for key, payload in product.get("attributes", {}).items():
        if key == "raw_user_description":
            continue
        facts[key] = payload.get("value")
    return facts


def _build_media_assets(product: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "asset_key": item.get("asset_key") or item["key"],
            "source_path": item["source_path"],
            "roles": item.get("roles", []),
            "variant_key": item.get("variant_key"),
            "sub_role": item.get("sub_role"),
        }
        for item in product.get("media_assets", [])
    ]


def export_channel_input(
    request: ExportChannelInputRequest,
) -> tuple[dict[str, Any], str]:
    if request.channel not in _VALID_CHANNELS:
        raise ExportChannelInputError(f"Unsupported channel: {request.channel}")

    product = read_product(request.product_key)
    source_path = product_json_path(request.product_key)

    # Require valid catalog structure before export
    try:
        require_valid_catalog_structure(product)
    except CatalogStructureError as exc:
        raise ExportChannelInputError(
            f"Cannot export {request.product_key}: {exc}"
        ) from exc

    # ── Paris-specific validation ─────────────────────────────────
    if request.channel == "paris":
        cm = product.get("channel_mappings")
        if not cm:
            raise ExportChannelInputError(
                f"Cannot export {request.product_key} to Paris: "
                "channel_mappings missing from product"
            )
        paris_mapping = cm.get("paris")
        if not paris_mapping:
            raise ExportChannelInputError(
                f"Cannot export {request.product_key} to Paris: "
                "channel_mappings.paris missing"
            )
        styles = paris_mapping.get("styles", [])
        if not styles:
            raise ExportChannelInputError(
                f"Cannot export {request.product_key} to Paris: "
                "channel_mappings.paris.styles is empty"
            )
        for style_entry in styles:
            if not style_entry.get("style_key"):
                raise ExportChannelInputError(
                    f"Cannot export {request.product_key} to Paris: "
                    "a style entry in channel_mappings.paris.styles is missing 'style_key'"
                )
            colors = style_entry.get("colors", [])
            if not colors:
                raise ExportChannelInputError(
                    f"Cannot export {request.product_key} to Paris: "
                    f"style '{style_entry.get('style_key', '?')}' has no colors"
                )
            for color_entry in colors:
                pm = color_entry.get("paris_color_mapping", {})
                selected = pm.get("selected", {})
                option_id = selected.get("option_id", "")
                if not option_id or not isinstance(option_id, str):
                    color_key = color_entry.get("color_key", "?")
                    raise ExportChannelInputError(
                        f"Cannot export {request.product_key} to Paris: "
                        f"color '{color_key}' in style "
                        f"'{style_entry.get('style_key', '?')}' "
                        "has no paris_color_mapping.selected.option_id — "
                        "complete the color mapping first"
                    )

    # ── catalog_model alignment validation ────────────────────────
    if request.channel == "paris":
        # Require channel_mappings.paris.classification with family_id and category_id
        classification = paris_mapping.get("classification", {})
        missing_classification_fields: list[str] = []
        if not classification:
            missing_classification_fields.append("classification (family_id + category_id)")
        else:
            if not classification.get("family_id"):
                missing_classification_fields.append("classification.family_id")
            if not classification.get("category_id"):
                missing_classification_fields.append("classification.category_id")
        if missing_classification_fields:
            raise ExportChannelInputError(
                f"Cannot export {request.product_key} to Paris: "
                f"channel_mappings.paris.classification missing or incomplete — "
                f"require: {', '.join(missing_classification_fields)}"
            )

        catalog_model = product.get("catalog_model", {})
        cm_styles = catalog_model.get("styles", [])
        if cm_styles:
            # Build set of (style_key, color_key) from channel_mappings
            mapped_pairs: set[tuple[str, str]] = set()
            for ms in paris_mapping.get("styles", []):
                sk = ms.get("style_key", "")
                for mc in ms.get("colors", []):
                    ck = mc.get("color_key", "")
                    if sk and ck:
                        mapped_pairs.add((sk, ck))

            # Collect color keys in catalog_model but NOT in channel_mappings
            missing_colors: list[str] = []
            for model_style in cm_styles:
                model_sk = model_style.get("style_key", "")
                for model_color in model_style.get("colors", []):
                    model_ck = model_color.get("color_key", "")
                    if model_sk and model_ck:
                        if (model_sk, model_ck) not in mapped_pairs:
                            missing_colors.append(
                                f"style='{model_sk}' color_key='{model_ck}'"
                            )

            if missing_colors:
                raise ExportChannelInputError(
                    f"Cannot export {request.product_key} to Paris: "
                    "catalog_model has colors not mapped in "
                    "channel_mappings.paris.styles[].colors[].color_key — "
                    f"missing: {', '.join(missing_colors)}"
                )

    payload = {
        "channel": request.channel,
        "product_key": product["product_key"],
        "product_type": product["product_type"],
        "catalog_model": product.get("catalog_model", {}),
        "catalog_structure": product.get("catalog_structure", {}),
        "source_product_path": str(source_path),
        "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "localized_texts": product.get("localized_texts", {}),
        "title_debug": product.get("title_debug", {}),
        "detail_content": product.get("detail_content", {}),
        "detail_debug": product.get("detail_debug", {}),
        "facts": _build_facts(product),
        "media_assets": _build_media_assets(product),
        "variant_candidates": product.get("variants", []),
        "channel_hints": _build_channel_hints(product, request.channel, request.price),
    }

    # Always include channel_mappings in Paris export
    if request.channel == "paris":
        # Build pre-compiled attributes block from facts + product_type mapping
        paris_compiled = _build_paris_attributes(product)
        # Deep copy so we don't mutate the original product data
        cm_copy = copy.deepcopy(product.get("channel_mappings", {}))
        cm_copy.setdefault("paris", {})["paris_compiled_attributes"] = paris_compiled
        payload["channel_mappings"] = cm_copy
    elif product.get("channel_mappings"):
        payload["channel_mappings"] = product["channel_mappings"]
    path = write_channel_export(request.channel, request.product_key, payload)
    return payload, str(path)
