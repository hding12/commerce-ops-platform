"""Paris attribute resolution -- maps source_key to real Paris attribute UUIDs.

Uses the registry (or shared snapshot) to resolve semantic source keys
like "brand", "model", "main_material", "size" into actual Paris family
attribute UUIDs by exact name/code/label matching.

Supports family-specific attribute mappings for families with custom
attribute schemas (e.g., Limpieza uses "Material Supermercado" instead of
"Material principal"), falling back to the global mapping for families
without specific rules.

Usage:
    from paris_ops.runtime.paris_attribute_resolution import resolve_attribute_id

    attr_id = resolve_attribute_id("brand", family_attributes)
"""

# Global fallback mapping -- used for families without specific rules
PARIS_ATTRIBUTE_MAPPING: dict[str, list[str]] = {
    "brand": ["Marca", "brand", "BRAND"],
    "model": ["Modelo", "model", "MODEL"],
    "main_material": ["Material principal", "main_material", "MATERIAL_PRINCIPAL"],
    "size": ["Talla", "size", "SIZE"],
}

# Family-specific attribute mappings keyed by family_id.
# These override the global mapping when a family_id is provided.
# Each entry defines candidate names, attribute type, and optionally
# an option_value_map for option-type attributes (maps semantic values to option IDs).
FAMILY_ATTRIBUTE_MAPPING: dict[str, dict[str, dict]] = {
    "68a1b85e-eb07-11eb-8b78-0eee6dcb5895": {  # Limpieza
        "brand": {
            "candidates": ["Marca", "marca", "MARCA"],
            "type": "option",
            "option_value_map": {"generica": "66ee3cc8-2de9-11ed-bf2b-0a1ec9f7d167"},
        },
        "model": {
            "candidates": ["Modelo", "modelo", "MODELO"],
            "type": "text",
        },
        "main_material": {
            "candidates": ["Material Supermercado", "material supermercado", "MATERIAL_SUPERMERCADO"],
            "type": "text",
        },
    },
}


def resolve_attribute_id(
    source_key: str,
    family_attributes: list[dict],
    family_id: str | None = None,
) -> str:
    """Resolve a semantic source_key to a family attribute UUID using exact-name matching.

    Uses family-specific mapping if a family_id is provided and has a
    matching entry in FAMILY_ATTRIBUTE_MAPPING. Falls back to the global
    PARIS_ATTRIBUTE_MAPPING otherwise.

    Args:
        source_key: The semantic key (e.g. "brand", "model", "main_material", "size").
        family_attributes: List of family attribute dicts from the registry.
        family_id: Optional family UUID. If provided, family-specific mappings
            are tried first.

    Returns:
        The matching attribute's UUID string.

    Raises:
        ValueError: If no match or multiple matches are found.
    """
    # Check family-specific mapping first, fall back to global
    if family_id and family_id in FAMILY_ATTRIBUTE_MAPPING:
        family_map = FAMILY_ATTRIBUTE_MAPPING[family_id]
        candidates = family_map.get(source_key, {}).get("candidates", [])
    else:
        candidates = PARIS_ATTRIBUTE_MAPPING.get(source_key, [])

    if not candidates:
        raise ValueError(f"No Paris attribute mapping defined for source_key '{source_key}'")

    matched_ids: set[str] = set()
    for attr in family_attributes:
        name = (attr.get("name") or "").strip()
        code = (attr.get("code") or "").strip()
        label = (attr.get("label") or "").strip()
        attr_id = attr.get("id", "")
        for candidate in candidates:
            if name == candidate or code == candidate or label == candidate:
                if attr_id:
                    matched_ids.add(attr_id)

    matches = list(matched_ids)

    if len(matches) == 0:
        raise ValueError(
            f"source_key '{source_key}': no matching family attribute found. "
            f"Candidates searched: {candidates}"
        )
    if len(matches) > 1:
        raise ValueError(
            f"source_key '{source_key}': {len(matches)} matches ({matches}). "
            f"Define a more specific mapping."
        )
    return matches[0]


def get_attribute_recipe(
    source_key: str,
    family_id: str | None = None,
) -> dict | None:
    """Get the attribute recipe (type, option_value_map) for a given source_key.

    Args:
        source_key: The semantic key (e.g. "brand", "model").
        family_id: Optional family UUID for family-specific recipes.

    Returns:
        The attribute recipe dict, or None if not found.
    """
    if family_id and family_id in FAMILY_ATTRIBUTE_MAPPING:
        family_map = FAMILY_ATTRIBUTE_MAPPING[family_id]
        recipe = family_map.get(source_key)
        if recipe:
            return recipe
    return None
