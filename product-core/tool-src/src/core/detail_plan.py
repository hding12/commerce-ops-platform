from __future__ import annotations

import os
from typing import Any

from core.detail_phrase_layer import build_localized_phrases


def _default_section_heading(section_id: str) -> str:
    headings = {
        "summary": "Resumen del Producto",
        "material_use": "Material y Uso",
        "size_spec": "Especificaciones de Tamaño",
        "care": "Cuidados y Mantenimiento",
        "scene": "Escenas de Uso",
        "set_content": "Contenido del Set",
        # Batch 2: fine-grained sections
        "material_texture_positioning": "Textura y Posicionamiento del Material",
        "season_layering_scene": "Uso por Temporada y Capas",
        "size_and_drape": "Tamaño y Caída",
        "visual_pattern_signal": "Señal Visual y Estampado",
        "material_and_water_use": "Material y Uso en Agua",
        "bathroom_fit_scene": "Ambiente y Ajuste en el Baño",
        "size_and_coverage": "Tamaño y Cobertura",
        "structure_feature": "Características Estructurales",
        "cotton_touch_and_absorbency": "Toque del Algodón y Absorción",
        "bath_use_scene": "Uso Diario en el Baño",
        "set_composition": "Composición del Set",
        "size_and_daily_use": "Tamaño y Uso Cotidiano",
    }
    return headings.get(section_id, section_id.replace("_", " ").title())


def _build_legacy_section_fact_map() -> dict[str, list[str]]:
    """Legacy global section→facts mapping for categories without adapter.

    This is the fallback path; new categories should define section_fact_map
    in their product type JSON instead.
    """
    return {
        "summary": ["main_material", "color", "pattern", "shape", "target_gender", "size_scheme_hint", "likely_product_form", "brand", "model", "units_per_pack"],
        "material_use": ["main_material", "pattern", "thermal_hint", "softness_hint", "absorbency_hint", "usage_hint", "season_usage", "design_feature"],
        "size_spec": ["size_scheme_hint", "shape", "width", "length", "size"],
        "care": ["care_instructions", "material"],
        "scene": ["season_usage", "likely_product_form", "usage_hint"],
        "set_content": ["units_per_pack", "quantity_hint", "size"],
        "material_texture_positioning": ["main_material", "thermal_hint", "softness_hint"],
        "season_layering_scene": ["season_usage", "likely_product_form", "target_gender"],
        "size_and_drape": ["size_scheme_hint", "shape", "with_fringes"],
        "visual_pattern_signal": ["pattern", "color", "shape"],
        "material_and_water_use": ["main_material", "design_feature", "pattern"],
        "bathroom_fit_scene": ["likely_product_form", "size_scheme_hint", "color"],
        "size_and_coverage": ["size_scheme_hint", "shape"],
        "structure_feature": ["design_feature", "main_material"],
        "cotton_touch_and_absorbency": ["main_material", "softness_hint", "absorbency_hint"],
        "bath_use_scene": ["likely_product_form", "color", "pattern"],
        "set_composition": ["units_per_pack", "brand", "model"],
        "size_and_daily_use": ["size_scheme_hint", "units_per_pack"],
    }


def _build_legacy_faq_intent_facts() -> dict[str, list[str]]:
    """Legacy global FAQ intent→facts mapping for categories without adapter.

    This is the fallback path; new categories should define faq_intent_fact_map
    in their product type JSON instead.
    """
    return {
        "usage": ["likely_product_form", "usage_hint", "season_usage"],
        "size": ["size_scheme_hint", "size", "width", "length", "shape"],
        "care": ["care_instructions", "main_material"],
        "material": ["main_material", "softness_hint", "absorbency_hint", "thermal_hint"],
        "quantity": ["units_per_pack", "quantity_hint"],
        "season_fit": ["season_usage", "likely_product_form", "target_gender"],
        "warmth_usage": ["thermal_hint", "main_material", "season_usage"],
        "size_and_drape": ["size_scheme_hint", "shape", "with_fringes"],
        "style_match": ["color", "pattern", "shape", "target_gender"],
        "bathroom_fit": ["likely_product_form", "size_scheme_hint", "color"],
        "water_use": ["main_material", "design_feature"],
        "size_fit": ["size_scheme_hint", "shape"],
        "minimal_style_match": ["color", "pattern"],
        "daily_bath_use": ["likely_product_form", "color", "size_scheme_hint"],
        "set_usage": ["units_per_pack", "brand", "model"],
        "touch_absorbency": ["main_material", "softness_hint", "absorbency_hint"],
        "washing_frequency": ["main_material", "care_instructions"],
    }


def _derive_semantic_clusters(
    profile: dict[str, Any],
    available_facts: set[str],
    normalized_facts: dict[str, Any],
) -> dict[str, str]:
    """Derive deterministic semantic clusters from existing normalized facts.

    Clusters are non-persistent intermediate values — they do NOT become
    product.json fields. They only serve as plan input enhancement.

    Each cluster definition in the profile maps a cluster name to a list of
    fact fields. The cluster value is derived by concatenating the values
    of available facts from that list, separated by underscores.
    """
    cluster_defs: dict[str, list[str]] = profile.get("semantic_clusters", {})
    if not cluster_defs:
        return {}

    clusters: dict[str, str] = {}
    for cluster_name, fact_fields in cluster_defs.items():
        parts: list[str] = []
        for field in fact_fields:
            if field in available_facts:
                payload = normalized_facts.get(field)
                if isinstance(payload, dict):
                    val = payload.get("normalized_code") or payload.get("value")
                else:
                    val = payload
                if val is not None:
                    parts.append(str(val).replace(" ", "_").lower())
        if parts:
            clusters[cluster_name] = "_".join(parts)

    return clusters


def _derive_seo_projection(
    profile: dict[str, Any],
    available_facts: set[str],
    normalized_facts: dict[str, Any],
    semantic_clusters: dict[str, str],
) -> dict[str, Any]:
    """Derive SEO projection rules from profile + available facts.

    Produces focus_term_pairs, long_tail_terms, meta_description_blocks, section_snippets.
    All derived values are deterministic and fact-grounded.
    """
    rules: dict[str, Any] = profile.get("seo_projection_rules", {})
    if not rules:
        return {}

    projection: dict[str, Any] = {}

    # focus_term_pairs: list of fact field pairs → joined term
    pairs = rules.get("focus_term_pairs", [])
    term_pairs: list[str] = []
    for pair in pairs:
        vals = []
        for field in pair:
            if field in available_facts:
                payload = normalized_facts.get(field)
                val = None
                if isinstance(payload, dict):
                    val = payload.get("normalized_code") or payload.get("value")
                else:
                    val = payload
                if val is not None:
                    vals.append(str(val).replace("_", " "))
        if len(vals) >= 2:
            term_pairs.append(" ".join(vals))
    if term_pairs:
        projection["focus_term_pairs"] = term_pairs

    # long_tail_terms: longer query-shaped term combinations from semantic_clusters
    long_tail: list[str] = []
    for cluster_name, cluster_val in semantic_clusters.items():
        parts = cluster_val.replace("_", " ")
        long_tail.append(parts)
    if long_tail:
        projection["long_tail_terms"] = long_tail

    # meta_description_blocks: pass through section IDs from config rules
    mdb = rules.get("meta_description_blocks", [])
    if mdb:
        projection["meta_description_blocks"] = list(mdb)

    # section_snippets: derived from meta_description_blocks (each block is a snippet source)
    if mdb:
        projection["section_snippets"] = list(mdb)

    return projection


def _derive_geo_projection(
    profile: dict[str, Any],
    available_facts: set[str],
    normalized_facts: dict[str, Any],
) -> dict[str, Any]:
    """Derive GEO projection rules from profile + available facts.

    Produces answer_source_blocks, quote_fact_pairs, citation_statements.
    All derived values are deterministic and fact-grounded.
    """
    rules: dict[str, Any] = profile.get("geo_projection_rules", {})
    if not rules:
        return {}

    projection: dict[str, Any] = {}

    # quote_fact_pairs: fact field pairs → fact-pair strings
    pairs = rules.get("quote_fact_pairs", [])
    quotes: list[str] = []
    for pair in pairs:
        vals = []
        for field in pair:
            if field in available_facts:
                payload = normalized_facts.get(field)
                val = None
                if isinstance(payload, dict):
                    val = payload.get("normalized_code") or payload.get("value")
                else:
                    val = payload
                if val is not None:
                    vals.append(str(val).replace("_", " "))
        if len(vals) >= 2:
            quotes.append(" + ".join(vals))
    if quotes:
        projection["quote_fact_pairs"] = quotes

    # answer_source_blocks: pass through section IDs from config rules
    asb = rules.get("answer_source_blocks", [])
    if asb:
        projection["answer_source_blocks"] = list(asb)
        projection["citation_statements"] = list(asb)

    return projection


def _resolve_dict_paths(product_type_config: dict[str, Any]) -> dict[str, str]:
    """Resolve file paths to runtime dictionaries for phrase layer lookups.

    Returns a dict mapping field names to absolute dictionary JSON paths.
    """
    # Determine the base directory of runtime/dictionaries/
    # Use the src root to find dictionaries directory
    _src_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _dict_dir = os.path.join(_src_root, "runtime", "dictionaries")

    paths: dict[str, str] = {}
    _dict_file_map: dict[str, str] = {
        "main_material": "materials.json",
        "likely_product_form": "product_forms.json",
        "target_gender": "genders.json",
        "pattern": "patterns.json",
        "shape": "shapes.json",
        "color": "colors.json",
        "season_usage": "season_usages.json",
        "thermal_hint": "thermal_hints.json",
        "size_scheme_hint": "size_schemes.json",
    }
    for field, filename in _dict_file_map.items():
        full_path = os.path.join(_dict_dir, filename)
        if os.path.exists(full_path):
            paths[field] = full_path
    return paths


def build_detail_plan(
    product_type: str,
    normalized_facts: dict[str, Any],
    product_type_config: dict[str, Any],
) -> dict[str, Any]:
    """Build a deterministic detail page plan from normalized facts and profile config.

    The plan includes section/FAQ/SEO/GEO skeletons (no generated text yet).
    This is the output of the planning layer — the copy layer fills text later.
    """
    profile = product_type_config.get("detail_page_profile", {})
    if not profile:
        return {"profile": None, "sections": [], "faq": [], "seo": None, "geo": None}

    version = profile.get("version", "v1")
    required_sections = profile.get("required_sections", [])
    optional_sections = profile.get("optional_sections", [])
    faq_intents = profile.get("faq_intents", [])
    seo_focus_fields = profile.get("seo_focus_fields", [])
    geo_focus_fields = profile.get("geo_focus_fields", [])
    forbidden_claims = profile.get("forbidden_claims", [])
    section_order = profile.get("section_order", [])
    tone_rules = profile.get("tone_rules", [])
    keyword_hints = profile.get("keyword_hints", [])
    block_priority_desc = profile.get("block_priority_desc", [])
    must_keep_blocks = profile.get("must_keep_blocks", [])
    compressible_blocks = profile.get("compressible_blocks", [])
    forbidden_drop_facts = profile.get("forbidden_drop_facts", [])
    channel_projection_order = profile.get("channel_projection_order", [])

    # Determine which facts are available
    available_facts: set[str] = set()
    for key, payload in normalized_facts.items():
        status = payload.get("normalization_status") if isinstance(payload, dict) else None
        if status in ("mapped", "passthrough", None):
            available_facts.add(key)
        # Also handle bare values
        if isinstance(payload, (str, int, float, bool)):
            available_facts.add(key)

    # --- Semantic cluster derivation (Batch 1, non-persistent) ---
    semantic_clusters = _derive_semantic_clusters(profile, available_facts, normalized_facts)

    # --- Localized phrase layer (Phase 3, Batch 1: non-persistent runtime) ---
    _dict_paths: dict[str, str] = _resolve_dict_paths(product_type_config)
    localized_phrases = build_localized_phrases(
        available_facts, normalized_facts, product_type, product_type_config,
        dict_paths=_dict_paths,
    )

    # --- Fact permission map (Phase 3, Batch 2: derived from phrase layer) ---
    fact_permission_map: dict[str, Any] = {}
    for field, entry in localized_phrases.items():
        field_clean = field.lstrip("_")
        fact_permission_map[field_clean] = {
            "level": entry.get("claim_strength", "missing"),
        }
        if entry.get("forbidden_phrases"):
            fact_permission_map[field_clean]["has_forbidden_phrases"] = True

    # --- SEO / GEO projection derivation (Batch 4) ---
    seo_projection = _derive_seo_projection(profile, available_facts, normalized_facts, semantic_clusters)
    geo_projection = _derive_geo_projection(profile, available_facts, normalized_facts)

    used_facts: set[str] = set()
    missing_facts: list[str] = []
    blocked_claims: list[str] = []
    sections_skeleton: list[dict[str, Any]] = []
    plan_mode: str = "adapter-first"

    # --- Resolve section fact map: adapter-first, legacy fallback ---
    adapter_section_map: dict[str, list[str]] | None = product_type_config.get("section_fact_map")
    if adapter_section_map:
        _section_fact_map = adapter_section_map
        plan_mode = "adapter-first"
    else:
        _section_fact_map = _build_legacy_section_fact_map()
        plan_mode = "legacy-fallback"

    # --- Resolve FAQ intent fact map: adapter-first, legacy fallback ---
    adapter_faq_map: dict[str, list[str]] | None = product_type_config.get("faq_intent_fact_map")
    if adapter_faq_map:
        _faq_intent_fact_map = adapter_faq_map
    else:
        _faq_intent_fact_map = _build_legacy_faq_intent_facts()
        # If section map was adapter-first but FAQ was not, mark mixed mode
        if plan_mode == "adapter-first":
            plan_mode = "mixed-adapter-faq-legacy"

    # --- Build section plan ---
    # Sections are determined by required_sections + optional_sections
    # Each section must list its source facts (what facts it will reference)

    # Required sections — mark missing if insufficient facts
    for section_id in required_sections:
        needed_facts = _section_fact_map.get(section_id, [])
        available_needed = [f for f in needed_facts if f in available_facts]
        if not available_needed:
            missing_facts.append(f"section_{section_id}_no_supporting_facts")
        else:
            used_facts.update(available_needed)
        sections_skeleton.append({
            "id": section_id,
            "heading": _default_section_heading(section_id),
            "status": "required",
            "supporting_facts": available_needed,
        })

    # Optional sections — only include when their supporting facts are available
    for section_id in optional_sections:
        needed_facts = _section_fact_map.get(section_id, [])
        available_needed = [f for f in needed_facts if f in available_facts]
        if available_needed:
            used_facts.update(available_needed)
            sections_skeleton.append({
                "id": section_id,
                "heading": _default_section_heading(section_id),
                "status": "optional_included",
                "supporting_facts": available_needed,
            })

    # Sort sections according to section_order, keeping only those that appear
    ordered_sections: list[dict[str, Any]] = []
    skeleton_by_id = {s["id"]: s for s in sections_skeleton}
    for sec_id in section_order:
        if sec_id in skeleton_by_id:
            ordered_sections.append(skeleton_by_id[sec_id])
    # Append any sections not in section_order (as fallback)
    for s in sections_skeleton:
        if s["id"] not in section_order:
            ordered_sections.append(s)

    faq_skeleton: list[dict[str, Any]] = []
    for intent in faq_intents:
        needed_facts = _faq_intent_fact_map.get(intent, [])
        available_needed = [f for f in needed_facts if f in available_facts]
        if available_needed:
            used_facts.update(available_needed)
            faq_skeleton.append({
                "intent": intent,
                "status": "planned",
                "supporting_facts": available_needed,
            })

    # --- Build SEO skeleton ---
    seo_skeleton: dict[str, Any] | None = None
    if seo_focus_fields:
        available_seo = [f for f in seo_focus_fields if f in available_facts]
        if available_seo:
            used_facts.update(available_seo)
            seo_skeleton = {
                "focus_fields": available_seo,
                "status": "planned",
            }

    # --- Build GEO skeleton ---
    geo_skeleton: dict[str, Any] | None = None
    if geo_focus_fields:
        available_geo = [f for f in geo_focus_fields if f in available_facts]
        if available_geo:
            used_facts.update(available_geo)
            geo_skeleton = {
                "focus_fields": available_geo,
                "status": "planned",
            }

    # --- Check forbidden claims ---
    for claim in forbidden_claims:
        # If any fact value matches a forbidden claim pattern, add to blocked_claims
        for key, payload in normalized_facts.items():
            value = None
            if isinstance(payload, dict):
                value = payload.get("normalized_code") or payload.get("value")
            elif isinstance(payload, str):
                value = payload
            if value is not None and claim in str(value).lower():
                blocked_claims.append(f"{key}={value} (forbidden: {claim})")

    # --- Build detail_debug-style trace ---
    section_trace = [
        {
            "section_id": s["id"],
            "source_facts": s["supporting_facts"],
        }
        for s in ordered_sections
    ]

    # --- Resolve channel conflict rules ---
    # channel_conflict_rules can live either at the top level of the
    # product_type_config (new style) or inside detail_page_profile (legacy embed)
    channel_conflict_rules: dict[str, Any] = product_type_config.get("channel_conflict_rules", {})
    if not channel_conflict_rules:
        channel_conflict_rules = profile.get("channel_conflict_rules", {})

    # --- Runtime derived objects (non-persistent) ---
    # These are computed from available facts + profile at plan time
    # and used by copy/audit layers. They do NOT become product.json fields.
    variant_strategy = product_type_config.get("default_variant_strategy", "single_item")
    available_variants: list[str] = []
    if variant_strategy == "color_variants":
        if "color" in available_facts:
            available_variants.append("color")
    available_variants = sorted(available_variants)

    variant_selection_mode: str = "auto"
    if variant_strategy == "color_variants":
        variant_selection_mode = "color_variant"
    elif variant_strategy == "single_item":
        variant_selection_mode = "single_item"

    bundle_components: list[str] = []
    if "units_per_pack" in available_facts:
        bundle_components.append("units_per_pack")
    if "usage_hint" in available_facts:
        bundle_components.append("usage_hint")
    if "size_scheme_hint" in available_facts:
        bundle_components.append("size_scheme_hint")

    plan = {
        "profile": version,
        "plan_mode": plan_mode,
        "channel_conflict_rules": channel_conflict_rules,
        "profile_fields": {
            "block_priority_desc": block_priority_desc,
            "must_keep_blocks": must_keep_blocks,
            "compressible_blocks": compressible_blocks,
            "forbidden_drop_facts": forbidden_drop_facts,
            "forbidden_claims": forbidden_claims,
            "channel_projection_order": channel_projection_order,
            "tone_rules": tone_rules,
            "keyword_hints": keyword_hints,
            "block_responsibility_map": profile.get("block_responsibility_map", {}),
            "buyer_question_patterns": profile.get("buyer_question_patterns", {}),
            "default_variant_strategy": product_type_config.get("default_variant_strategy", "single_item"),
        },
        "semantic_clusters": semantic_clusters,
        "seo_projection": seo_projection,
        "geo_projection": geo_projection,
        "localized_phrases": localized_phrases,
        "fact_permission_map": fact_permission_map,
        "runtime_derived": {
            "available_variants": available_variants,
            "variant_selection_mode": variant_selection_mode,
            "bundle_components": bundle_components,
        },
        "sections": ordered_sections,
        "faq": faq_skeleton,
        "seo": seo_skeleton,
        "geo": geo_skeleton,
        "used_facts": sorted(used_facts),
        "missing_facts": sorted(missing_facts),
        "blocked_claims": sorted(set(blocked_claims)),
        "section_trace": section_trace,
    }
    return plan
