"""
detail_phrase_layer.py — Phase 3, Batch 1: Localized Phrase Layer

Runtime module that maps normalized fact values to es-CL controlled expression units.
This is a deterministic, dictionary-based layer — NO LLM involvement.

Purpose:
  - Prevent raw normalized fact values from entering the detail copy prompt directly.
  - Provide display/detail/seo variants per field value.
  - Enforce allowed_phrases / forbidden_phrases for soft_hint fields.
  - Classify each fact with a claim_strength (hard_fact / spec_hint / soft_hint / missing).
  - Gracefully degrade when a value has no mapping (use a safe fallback).

Constraints:
  - Runtime object only — never written to product.json.
  - Does NOT extend the facts schema.
  - All derivations are deterministic.
"""

from __future__ import annotations

from typing import Any


# ---------------------------------------------------------------------------
# Claim strength classification by field (constant across product types)
# ---------------------------------------------------------------------------
_HARD_FACT_FIELDS: frozenset[str] = frozenset({
    "main_material", "color", "pattern", "shape", "with_fringes",
    "target_gender", "brand", "model", "units_per_pack",
})

_SPEC_HINT_FIELDS: frozenset[str] = frozenset({
    "size_scheme_hint", "size",
})

_SOFT_HINT_FIELDS: frozenset[str] = frozenset({
    "season_usage", "thermal_hint", "softness_hint", "absorbency_hint",
    "usage_hint",
})

_MISSING_FIELDS: frozenset[str] = frozenset({
    "care_instructions", "care",
})

# Complete set of fields we track for phrase mapping
_TRACKED_FIELDS: frozenset[str] = (
    _HARD_FACT_FIELDS | _SPEC_HINT_FIELDS | _SOFT_HINT_FIELDS | _MISSING_FIELDS
)


def _classify_claim_strength(field: str) -> str:
    """Classify a field into one of 4 claim strength levels."""
    if field in _HARD_FACT_FIELDS:
        return "hard_fact"
    if field in _SPEC_HINT_FIELDS:
        return "spec_hint"
    if field in _SOFT_HINT_FIELDS:
        return "soft_hint"
    return "missing"


# ---------------------------------------------------------------------------
# es-CL display phrase lookup — derived from runtime dictionaries
# ---------------------------------------------------------------------------
# For fields backed by existing dictionaries (materials, product_forms, etc.),
# we look up the es-CL label. This module loads those dictionaries at call time.
# For fields without a dictionary, we provide a direct lookup table.

_ES_CL_DISPLAY: dict[str, dict[str, str]] = {
    # --- with_fringes (boolean) ---
    "with_fringes": {
        "true": "con flecos",
        "false": "sin flecos",
    },
    # --- shape ---
    "shape": {
        "rectangular": "rectangular",
        "square": "cuadrada",
        "round": "redonda",
        "oval": "ovalada",
    },
    # --- size_scheme_hint ---
    "size_scheme_hint": {
        "small": "tamaño pequeño",
        "medium": "tamaño mediano",
        "large": "tamaño grande",
        "m_to_xxl": "talla M a XXL",
        "onesize": "talla única",
        "standard": "tamaño estándar",
        "one_size_fits_most": "talla única",
    },
    # --- season_usage ---
    "season_usage": {
        "autumn_winter": "otoño e invierno",
        "spring_summer": "primavera y verano",
        "all_season": "todas las temporadas",
        "summer": "verano",
        "winter": "invierno",
        "autumn": "otoño",
        "spring": "primavera",
    },
    # --- pattern ---
    "pattern": {
        "geometric": "estampado geométrico",
        "floral": "estampado floral",
        "solid": "liso",
        "striped": "rayado",
        "polka_dot": "estampado de lunares",
        "animal_print": "estampado animal",
        "abstract": "estampado abstracto",
        "pattern": "estampado",
    },
    # --- thermal_hint ---
    "thermal_hint": {
        "true": "térmico",
        "false": "no térmico",
    },
    # --- softness_hint ---
    "softness_hint": {
        "true": "suave al tacto",
    },
    # --- absorbency_hint ---
    "absorbency_hint": {
        "true": "alta absorción",
    },
    # --- color ---
    "color": {},
    # --- target_gender ---
    "target_gender": {
        "male": "hombre",
        "female": "mujer",
        "unisex": "unisex",
        "girl": "niña",
        "boy": "niño",
        "baby": "bebé",
    },
    # --- usage_hint ---
    "usage_hint": {
        "daily": "uso diario",
        "outdoor": "uso exterior",
        "indoor": "uso interior",
        "travel": "para viajes",
    },
}

# ---------------------------------------------------------------------------
# Soft-hint allowed phrases (es-CL) — what the LLM IS allowed to write
# ---------------------------------------------------------------------------
_ALLOWED_PHRASES: dict[str, dict[str, list[str]]] = {
    "thermal_hint": {
        "true": [
            "para días frescos",
            "sensación abrigadora",
            "complemento para temporada fría",
            "ideal para climas fríos",
        ],
    },
    "season_usage": {
        "autumn_winter": [
            "ideal para otoño e invierno",
            "perfecto para la temporada de frío",
        ],
    },
    "size_scheme_hint": {
        "onesize": [
            "talla única",
            "medidas aproximadas",
        ],
        "standard": [
            "medidas estándar",
            "tamaño regular",
        ],
    },
}

# ---------------------------------------------------------------------------
# Soft-hint forbidden phrases (es-CL) — what the LLM is NOT allowed to write
# ---------------------------------------------------------------------------
_FORBIDDEN_PHRASES: dict[str, dict[str, list[str]]] = {
    "thermal_hint": {
        "true": [
            "aislamiento térmico",
            "protección contra frío extremo",
            "retiene el calor",
            "calefacción",
            "calienta",
        ],
    },
    "season_usage": {
        "autumn_winter": [
            "soporta temperaturas bajo cero",
            "protección contra heladas",
        ],
    },
    "size_scheme_hint": {
        # For size hints, exact numbers are forbidden when we only have a hint
        "*": [
            "cm exactos",
            "medidas precisas",
        ],
    },
    "care": {
        "*": [
            "agua tibia",
            "detergente suave",
            "secar a la sombra",
            "lavar a máquina",
            "planchar",
            "no usar blanqueador",
            "lavar a mano",
        ],
    },
}


def _lookup_es_cl_from_dict(
    field: str,
    value: str,
    dict_path: str | None,
) -> str | None:
    """Look up es-CL display phrase from a runtime dictionary JSON file.

    Args:
        field: The fact field name (e.g. 'main_material').
        value: The value to look up (e.g. 'acrylic').
        dict_path: Optional absolute path to the dictionary JSON file.

    Returns:
        The es-CL display phrase, or None if not found.
    """
    if not dict_path or not value:
        return None

    import json
    import os

    if not os.path.exists(dict_path):
        return None

    with open(dict_path, encoding="utf-8") as f:
        try:
            entries: list[dict[str, Any]] = json.load(f)
        except (json.JSONDecodeError, TypeError):
            return None

    # Each entry: {"code": "...", "labels": {"es-CL": [...]}, ...}
    for entry in entries:
        if entry.get("code") == value:
            labels = entry.get("labels", {})
            es_labels = labels.get("es-CL", [])
            if es_labels:
                return es_labels[0]

    return None


def _lookup_display(
    field: str,
    value: str,
    dict_paths: dict[str, str],
) -> str | None:
    """Look up display phrase for a field+value pair.

    Priority: 1. direct lookup table → 2. runtime dictionary → 3. fallback None.
    """
    # 1. Check direct lookup table
    field_lookup = _ES_CL_DISPLAY.get(field, {})
    if value in field_lookup:
        return field_lookup[value]

    # 2. Check runtime dictionary (for fields like main_material, likely_product_form)
    dict_path = dict_paths.get(field)
    if dict_path:
        result = _lookup_es_cl_from_dict(field, value, dict_path)
        if result:
            return result

    return None


def _get_seo_phrase(display: str, field: str, value: str) -> str | None:
    """Derive SEO phrase from display value.

    For most fields, the SEO phrase is the same as the display phrase.
    Some fields get a composite SEO variant.
    """
    _SEO_OVERRIDES: dict[str, dict[str, str]] = {
        "target_gender": {
            "female": "mujer",
            "male": "hombre",
            "girl": "niña",
            "boy": "niño",
        },
    }
    overrides = _SEO_OVERRIDES.get(field, {})
    if value in overrides:
        return overrides[value]
    return display


def build_localized_phrases(
    available_facts: set[str],
    normalized_facts: dict[str, Any],
    product_type: str,
    product_type_config: dict[str, Any],
    dict_paths: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build localized fact phrases for all tracked fields.

    Args:
        available_facts: Set of fact field names that are available.
        normalized_facts: Dict of fact field -> value/dict.
        product_type: Product type name (e.g. 'shawl', 'cortina_bano').
        product_type_config: Product type config dict (for profile overrides).
        dict_paths: Optional dict mapping field -> path to dictionary JSON.

    Returns:
        A dict mapping field name -> phrase entry with:
            - display: Primary display phrase (es-CL)
            - detail: Optional longer detail phrase (falls back to display)
            - seo: SEO-optimized phrase
            - claim_strength: hard_fact / spec_hint / soft_hint / missing
            - allowed_phrases: Optional list of allowed phrases (soft_hint only)
            - forbidden_phrases: Optional list of forbidden phrases (soft_hint/missing)
    """
    result: dict[str, Any] = {}
    profile = product_type_config.get("detail_page_profile", {})

    # Import dictionary paths from runtime config
    _dict_paths = dict_paths or {}

    # For each tracked field that is available, derive its phrase entry
    for field in sorted(available_facts & _TRACKED_FIELDS):
        payload = normalized_facts.get(field)
        if payload is None:
            continue

        # Extract normalized value
        value: str | None = None
        if isinstance(payload, dict):
            # Use explicit None check instead of 'or' to avoid falsy-value bugs
            raw = payload.get("normalized_code")
            if raw is None:
                raw = payload.get("value")
            value = str(raw) if raw is not None else None
        elif isinstance(payload, (str, int, float, bool)):
            value = str(payload)
        if value is None:
            continue

        value_lower = value.lower()

        # Determine claim strength
        strength = _classify_claim_strength(field)

        # Build phrase entry
        entry: dict[str, Any] = {
            "claim_strength": strength,
        }

        # Display phrase
        display = _lookup_display(field, value_lower, _dict_paths)
        if display:
            entry["display"] = display
        else:
            # Fallback: use the value itself as display (for color, etc.)
            entry["display"] = value_lower.replace("_", " ").capitalize()

        # Detail phrase (same as display for most fields)
        entry["detail"] = entry["display"]

        # SEO phrase
        seo = _get_seo_phrase(entry["display"], field, value_lower)
        if seo:
            entry["seo"] = seo

        # Allowed phrases (for soft_hint fields)
        allowed = _ALLOWED_PHRASES.get(field, {}).get(value_lower)
        if allowed:
            entry["allowed_phrases"] = list(allowed)
        elif strength == "soft_hint":
            # For soft hints without specific allowed phrases, use the display
            entry["allowed_phrases"] = [entry["display"]]

        # Forbidden phrases (for soft_hint fields)
        forbidden = _FORBIDDEN_PHRASES.get(field, {}).get(value_lower)
        if forbidden:
            entry["forbidden_phrases"] = list(forbidden)

        # Glob forbidden patterns for this field
        global_forbidden = _FORBIDDEN_PHRASES.get(field, {}).get("*")
        if global_forbidden:
            existing = entry.get("forbidden_phrases", [])
            entry["forbidden_phrases"] = existing + list(global_forbidden)

        result[field] = entry

    # Handle MISSING fields (care)
    if "care" not in available_facts and "care_instructions" not in available_facts:
        care_entry: dict[str, Any] = {
            "claim_strength": "missing",
            "display": None,
            "missing_facts": True,
        }
        # Add global care forbidden phrases
        care_forbidden = _FORBIDDEN_PHRASES.get("care", {}).get("*")
        if care_forbidden:
            care_entry["forbidden_phrases"] = list(care_forbidden)
        result["_care_missing"] = care_entry

    return result
