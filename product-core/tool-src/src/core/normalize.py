from __future__ import annotations

from typing import Any

from runtime.normalizer import normalize_value


FIELD_TO_DICTIONARY = {
    "sale_format": "sale_formats",
    "target_gender": "genders",
    "main_material": "materials",
    "secondary_material": "materials",
    "color": "colors",
    "pattern": "patterns",
    "shape": "shapes",
    "likely_product_form": "product_forms",
    "season_usage": "season_usages",
    "size_scheme_hint": "size_schemes",
    "thermal_hint": "thermal_hints",
}

FIELD_ALIASES = {
    "color_or_colors": "color",
    "colors": "color",
    "main_material_hint": "main_material",
}


def canonical_field_name(field_name: str) -> str:
    return FIELD_ALIASES.get(field_name, field_name)


def normalize_field_suggestions(field_suggestions: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    normalized: dict[str, dict[str, Any]] = {}
    for field_name, payload in field_suggestions.items():
        canonical_name = canonical_field_name(field_name)
        dictionary_name = FIELD_TO_DICTIONARY.get(canonical_name)
        raw_value = payload.get("value")
        if dictionary_name:
            result = normalize_value(dictionary_name, raw_value)
            normalized[canonical_name] = {
                **payload,
                "field_name": canonical_name,
                "raw_value": raw_value,
                "normalized_code": result.normalized_code,
                "normalization_status": result.normalization_status,
            }
        else:
            normalized[canonical_name] = {
                **payload,
                "field_name": canonical_name,
                "raw_value": raw_value,
                "normalized_code": raw_value,
                "normalization_status": "passthrough",
            }
    return normalized
