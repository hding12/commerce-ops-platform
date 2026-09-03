from __future__ import annotations

from typing import Any


def check_category_readiness(
    product_type: str,
    product_type_config: dict[str, Any],
) -> dict[str, Any]:
    """Check a category's adapter completeness and return a readiness report.

    The report includes:
    - A per-check boolean map (completeness_checks)
    - An overall readiness_decision (L0/L1/L2/L3)
    - The original configured readiness_level vs effective_readiness_level
    - Specific findings for each check

    Readiness levels:
    - L3: All contracts fulfilled (section + FAQ + channel + phrase/claim + SEO/GEO)
    - L2: Section + FAQ + channel + phrase/claim fulfilled (no SEO/GEO contract)
    - L1: Basic adapter present but incomplete
    - L0: No adapter or severely incomplete
    """
    checks: dict[str, bool] = {}
    findings: list[str] = []
    profile = product_type_config.get("detail_page_profile", {})
    configured_level: str = product_type_config.get("readiness_level", "L0")
    has_adapter = bool(product_type_config.get("section_fact_map"))
    has_faq_adapter = bool(product_type_config.get("faq_intent_fact_map"))
    has_channel_rules = "channel_conflict_rules" in product_type_config

    # ── 1. Section mapping completeness ──
    section_fact_map: dict[str, list[str]] = product_type_config.get("section_fact_map", {})
    required_sections: list[str] = profile.get("required_sections", [])
    optional_sections: list[str] = profile.get("optional_sections", [])

    mapped_required = set(section_fact_map.keys())
    unmapped_required = [s for s in required_sections if s not in mapped_required]
    unmapped_optional = [s for s in optional_sections if s not in mapped_required]
    empty_mapped_required = [s for s in required_sections if s in mapped_required and not section_fact_map[s]]
    empty_mapped_optional = [s for s in optional_sections if s in mapped_required and not section_fact_map[s]]

    sections_ok = True
    if unmapped_required:
        findings.append(f"Required sections missing from section_fact_map: {unmapped_required}")
        sections_ok = False
    if empty_mapped_required:
        findings.append(f"Required sections have empty fact lists: {empty_mapped_required}")
        sections_ok = False
    if unmapped_optional:
        findings.append(f"Optional sections missing from section_fact_map: {unmapped_optional}")
        # Optional missing is not fatal but worth noting
    if not sections_ok:
        findings.append(f"Missing/unmapped required sections: {len(unmapped_required) + len(empty_mapped_required)}")
    checks["required_sections_all_mapped"] = sections_ok and len(unmapped_required) == 0 and len(empty_mapped_required) == 0

    # ── 2. FAQ intent mapping completeness ──
    faq_intent_fact_map: dict[str, list[str]] = product_type_config.get("faq_intent_fact_map", {})
    faq_intents: list[str] = profile.get("faq_intents", [])
    mapped_faq = set(faq_intent_fact_map.keys())
    unmapped_faq = [intent for intent in faq_intents if intent not in mapped_faq]
    empty_mapped_faq = [intent for intent in faq_intents if intent in mapped_faq and not faq_intent_fact_map[intent]]

    faq_ok = True
    if unmapped_faq:
        findings.append(f"FAQ intents missing from faq_intent_fact_map: {unmapped_faq}")
        faq_ok = False
    if empty_mapped_faq:
        findings.append(f"FAQ intents have empty fact lists: {empty_mapped_faq}")
        faq_ok = False
    checks["faq_intents_all_mapped"] = faq_ok and len(unmapped_faq) == 0 and len(empty_mapped_faq) == 0

    # ── 3. Channel conflict rules ──
    channel_conflict_rules: dict[str, Any] = product_type_config.get("channel_conflict_rules", {})
    variant_strategy = product_type_config.get("default_variant_strategy", "single_item")
    channel_rules_ok = True
    if variant_strategy == "color_variants" and not channel_conflict_rules:
        findings.append(
            f"color_variants strategy but channel_conflict_rules is empty or missing"
        )
        channel_rules_ok = False
    elif variant_strategy == "color_variants":
        cr = channel_conflict_rules.get("color_variants", {})
        if not cr.get("forbidden_phrases") and not cr.get("forbidden_phrase_patterns"):
            findings.append(
                "color_variants strategy but channel_conflict_rules has no forbidden_phrases/patterns"
            )
            channel_rules_ok = False
    checks["channel_conflict_rules_exist"] = channel_rules_ok

    # ── 4. Phrase/claim policy coverage ──
    field_policies = product_type_config.get("field_policies", {})
    forbidden_claims = profile.get("forbidden_claims", [])

    policy_ok = True
    if has_adapter:
        # Collect all supporting facts referenced by sections + FAQ intents
        all_section_facts: set[str] = set()
        for sec_id, fact_list in section_fact_map.items():
            all_section_facts.update(fact_list)
        all_faq_facts: set[str] = set()
        for intent_id, fact_list in faq_intent_fact_map.items():
            all_faq_facts.update(fact_list)
        all_referenced_facts = all_section_facts | all_faq_facts

        # Check: field_policies should cover most referenced facts
        covered_by_policy = set(field_policies.keys()) & all_referenced_facts
        uncovered_facts = all_referenced_facts - covered_by_policy
        must_cover = {"main_material", "sale_format", "season_usage", "thermal_hint", "size_scheme_hint", "likely_product_form"}
        missing_must_cover = must_cover & uncovered_facts

        if not field_policies:
            findings.append("No field_policies defined at all")
            policy_ok = False
        elif uncovered_facts:
            # Check: critical fields must have a policy
            # These are fields where the LLM could over-claim or misrepresent
            # if not constrained. Deterministic fields (color, pattern, brand, model)
            # are exact values and don't need policy entries.
            missing_must_cover = must_cover & uncovered_facts
            if missing_must_cover:
                findings.append(
                    f"Critical fields uncovered by field_policies: {sorted(missing_must_cover)}"
                )
                policy_ok = False
            # Check: care instructions need a policy if referenced
            care_refs = {f for f in all_referenced_facts if "care" in f.lower()}
            care_uncovered = care_refs - covered_by_policy
            if care_uncovered:
                findings.append(
                    f"Care-related fields lack policy coverage: {sorted(care_uncovered)}"
                )
                policy_ok = False
    else:
        # Legacy categories: check general policy presence only
        if not field_policies:
            findings.append("No field_policies defined at all")
            policy_ok = False

    if not forbidden_claims:
        findings.append("No forbidden_claims defined")
        policy_ok = False
    elif len(forbidden_claims) < 2:
        findings.append(
            f"forbidden_claims has only {len(forbidden_claims)} entries — "
            f"may miss category-relevant risk claims: {forbidden_claims}"
        )
        policy_ok = False

    checks["phrase_claim_policy_covered"] = policy_ok

    # ── 5. SEO/GEO contract ──
    seo_rules = profile.get("seo_projection_rules", {})
    geo_rules = profile.get("geo_projection_rules", {})
    seo_geo_ok = bool(seo_rules) and bool(geo_rules)
    if not seo_rules:
        findings.append("No seo_projection_rules defined")
    if not geo_rules:
        findings.append("No geo_projection_rules defined")
    checks["seo_geo_contract_exists"] = seo_geo_ok

    # ── Determine effective readiness ──
    if all([
        checks["required_sections_all_mapped"],
        checks["faq_intents_all_mapped"],
        checks["channel_conflict_rules_exist"],
        checks["phrase_claim_policy_covered"],
        checks["seo_geo_contract_exists"],
    ]):
        effective_level = "L3"
    elif all([
        checks["required_sections_all_mapped"],
        checks["faq_intents_all_mapped"],
        checks["channel_conflict_rules_exist"],
        checks["phrase_claim_policy_covered"],
    ]):
        effective_level = "L2"
    elif checks["required_sections_all_mapped"] and checks["faq_intents_all_mapped"]:
        effective_level = "L1"
    else:
        effective_level = "L0"

    # Apply downgrade if configured level exceeds effective level
    level_order = ["L0", "L1", "L2", "L3"]
    configured_idx = level_order.index(configured_level) if configured_level in level_order else 0
    effective_idx = level_order.index(effective_level) if effective_level in level_order else 0
    if configured_idx > effective_idx:
        effective_level = level_order[effective_idx]
        downgrade_reason = (
            f"Configured {configured_level} exceeds effective readiness {effective_level} "
            f"— downgraded to {effective_level}"
        )
        findings.append(downgrade_reason)
    else:
        downgrade_reason = ""

    return {
        "product_type": product_type,
        "configured_readiness_level": configured_level,
        "effective_readiness_level": effective_level,
        "downgraded": configured_idx > effective_idx,
        "downgrade_reason": downgrade_reason,
        "has_adapter": has_adapter,
        "has_faq_adapter": has_faq_adapter,
        "has_channel_rules": has_channel_rules,
        "completeness_checks": checks,
        "findings": findings,
    }
