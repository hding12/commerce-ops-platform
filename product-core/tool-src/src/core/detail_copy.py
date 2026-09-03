from __future__ import annotations

import json
from typing import Any


class DetailCopyError(Exception):
    """Raised when detail copy generation or validation fails."""


def build_detail_copy_prompt(
    product_type: str,
    product_type_config: dict[str, Any],
    normalized_facts: dict[str, Any],
    detail_plan: dict[str, Any],
) -> str:
    """Build the LLM prompt for detail page copy generation.

    The prompt constrains the LLM to use only provided facts as source_facts
    and to follow the section plan structure exactly.
    """
    profile = product_type_config.get("detail_page_profile", {})
    plan = detail_plan

    # Build normalized_facts text for the prompt
    available_facts: dict[str, str] = {}
    for key, payload in normalized_facts.items():
        if isinstance(payload, dict):
            code = payload.get("normalized_code") or payload.get("value")
            status = payload.get("normalization_status")
            if status in ("mapped", "passthrough", None) and code is not None:
                available_facts[key] = str(code)
        elif isinstance(payload, (str, int, float, bool)):
            available_facts[key] = str(payload)

    # Build section plan text
    sections_text = ""
    for section in plan.get("sections", []):
        facts_list = ", ".join(section.get("supporting_facts", []))
        sections_text += (
            f"- {section['id']} ({section['heading']}): "
            f"solo puede usar estos hechos: [{facts_list}]\n"
        )

    # Build FAQ plan text
    faq_text = ""
    for faq_item in plan.get("faq", []):
        facts_list = ", ".join(faq_item.get("supporting_facts", []))
        faq_text += (
            f"- intent={faq_item['intent']}: "
            f"solo puede usar estos hechos: [{facts_list}]\n"
        )

    # Build SEO/GEO hints
    seo_hint = ""
    seo_plan = plan.get("seo")
    if seo_plan:
        fields = ", ".join(seo_plan.get("focus_fields", []))
        seo_hint = f"SEO: enfocar en [{fields}]\n"

    geo_hint = ""
    geo_plan = plan.get("geo")
    if geo_plan:
        fields = ", ".join(geo_plan.get("focus_fields", []))
        geo_hint = f"GEO: enfocar en [{fields}]\n"

    tone_rules = profile.get("tone_rules", [])
    keyword_hints = profile.get("keyword_hints", [])
    forbidden_claims = profile.get("forbidden_claims", [])
    section_order = profile.get("section_order", [])

    # --- Localized phrases (Phase 3, Batch 1) ---
    localized_phrases: dict[str, Any] = plan.get("localized_phrases", {})
    if localized_phrases:
        # Build phrases context: display variants for hard_facts
        hard_facts_context: list[str] = []
        soft_hint_context: list[str] = []
        missing_facts_context: list[str] = []

        for field, entry in localized_phrases.items():
            strength = entry.get("claim_strength", "missing")
            if field.startswith("_"):
                # Internal marker fields (e.g. _care_missing)
                if entry.get("missing_facts"):
                    missing_facts_context.append(
                        f"- {field.lstrip('_')}: NO hay facts de cuidado disponibles. "
                        "NO escribas instrucciones específicas de lavado/secado."
                    )
                    if entry.get("forbidden_phrases"):
                        missing_facts_context.append(
                            f"  Frases prohibidas para {field.lstrip('_')}: "
                            + ", ".join(entry["forbidden_phrases"])
                        )
                continue

            display = entry.get("display", "")
            if strength == "hard_fact":
                hard_facts_context.append(f"{field}: {display}")
            elif strength in ("soft_hint", "spec_hint"):
                soft_hint_context.append(f"{field}: {display}")
                if entry.get("allowed_phrases"):
                    soft_hint_context.append(
                        f"  Frases permitidas para {field}: "
                        + ", ".join(entry["allowed_phrases"])
                    )
                if entry.get("forbidden_phrases"):
                    soft_hint_context.append(
                        f"  Frases prohibidas para {field}: "
                        + ", ".join(entry["forbidden_phrases"])
                    )

        phrases_section = "--- Expresiones localizadas (es-CL) ---\n"
        if hard_facts_context:
            phrases_section += (
                "Hechos duros (usa exactamente estas expresiones):\n  "
                + "\n  ".join(hard_facts_context) + "\n\n"
            )
        if soft_hint_context:
            phrases_section += (
                "Indicaciones suaves (usa SOLO frases permitidas, evita las prohibidas):\n  "
                + "\n  ".join(soft_hint_context) + "\n\n"
            )
        if missing_facts_context:
            phrases_section += (
                "Hechos faltantes (NO inventes detalles):\n  "
                + "\n  ".join(missing_facts_context) + "\n\n"
            )
    else:
        phrases_section = ""

    # --- Buyer question patterns (Phase 3, Batch 4) ---
    buyer_question_patterns: dict[str, Any] = plan.get("profile_fields", {}).get("buyer_question_patterns", {})
    buyer_q_hints = ""
    if buyer_question_patterns:
        q_lines = []
        for intent, patterns in buyer_question_patterns.items():
            for p in patterns:
                q_lines.append(
                    f"- intent={intent}: \"{p['pattern']}\" (basado en fact: {p['trigger_fact']})"
                )
        if q_lines:
            buyer_q_hints = (
                "--- Patrones de preguntas reales de compradores ---\n"
                "Genera FAQ con preguntas similares a estas (no copies exactamente, usa el intent como guía):\n"
                + "\n".join(q_lines) + "\n\n"
            )

    tone_text = "; ".join(tone_rules) if tone_rules else "factual"
    keywords_text = ", ".join(keyword_hints) if keyword_hints else ""
    forbidden_text = ", ".join(forbidden_claims) if forbidden_claims else "ninguna"

    return (
        "Eres un asistente de redacción de páginas de detalle de productos en español.\n"
        "Solo debes generar contenido basado en los hechos proporcionados.\n"
        "NO inventes atributos, certificaciones, efectos médicos o declaraciones no verificadas.\n"
        "Cada bloque debe tener source_facts que enumeren los hechos utilizados.\n"
        "Salida solo JSON, sin explicación.\n\n"
        f"Producto: {product_type}\n"
        f"Tono: {tone_text}\n"
        f"Palabras clave sugeridas: {keywords_text}\n"
        f"Afirmaciones prohibidas: {forbidden_text}\n\n"
        f"Hechos normalizados:\n{json.dumps(available_facts, ensure_ascii=False, indent=2)}\n\n"
        f"{phrases_section}"
        f"{buyer_q_hints}"
        f"--- Plan de secciones ---\n{sections_text}\n"
        f"--- Plan de FAQ ---\n{faq_text}\n"
        f"{seo_hint}"
        f"{geo_hint}"
        f"Orden de secciones: {', '.join(section_order)}\n\n"
        "Debes generar la siguiente estructura JSON exacta:\n"
        "{\n"
        '  "locale": "es-CL",\n'
        '  "pdp_summary": "Resumen corto (1-2 frases) del producto basado en hechos.",\n'
        '  "feature_bullets": ["Punto 1", "Punto 2", "Punto 3"],\n'
        '  "sections": [\n'
        '    {\n'
        '      "id": "material_texture_positioning",\n'
        '      "heading": "Título de la sección",\n'
        '      "body": "Texto del párrafo...",\n'
        '      "source_facts": ["fact1", "fact2"]\n'
        '    }\n'
        "  ],\n"
        '  "faq": [\n'
        '    {\n'
        '      "q": "¿Pregunta?",\n'
        '      "a": "Respuesta factual...",\n'
        '      "intent": "season_fit",\n'
        '      "source_facts": ["fact1"]\n'
        '    }\n'
        "  ],\n"
        '  "seo": {\n'
        '    "meta_description": "Resumen para SEO...",\n'
        '    "focus_terms": ["término1", "término2"],\n'
        '    "canonical_topic": "tema principal"\n'
        '  },\n'
        '  "geo": {\n'
        '    "answer_summary": "Respuesta directa y citable...",\n'
        '    "citation_facts": [\n'
        '      {"statement": "Hecho resumido...", "source_facts": ["fact1"]}\n'
        '    ]\n'
        '  }\n'
        "}\n"
    )


def validate_detail_copy_result(result: dict[str, Any], detail_plan: dict[str, Any]) -> dict[str, Any]:
    """Validate the LLM output structure and source_facts grounding.

    Returns the validated result (or raises DetailCopyError).

    Checks:
    - All required top-level fields exist
    - Every section id must be in the plan's section list (no wild sections)
    - Every FAQ intent must be in the plan's FAQ intent list (no wild intents)
    - Every required section from the plan must appear in the output
    - Each section's source_facts only references facts from the plan
    - Each FAQ item's source_facts only references facts from the plan
    - Each citation's source_facts only references facts from the plan
    - No forbidden claims appear in the generated text
    """
    profile_fields = detail_plan.get("profile_fields", {})
    forbidden_claims: list[str] = profile_fields.get("forbidden_claims", [])

    locale = result.get("locale", "es-CL")

    # Validate top-level fields
    for field in ("pdp_summary", "feature_bullets", "sections", "faq", "seo", "geo"):
        if field not in result:
            raise DetailCopyError(f"Missing required field in detail copy result: {field}")

    # Validate feature_bullets is a list
    if not isinstance(result["feature_bullets"], list):
        raise DetailCopyError("feature_bullets must be a list")

    # --- Build plan-level structure metadata ---
    # section_id → set of allowed facts
    section_allowed_facts: dict[str, set[str]] = {}
    plan_section_ids: set[str] = set()
    plan_required_section_ids: set[str] = set()
    for section in detail_plan.get("sections", []):
        sec_id = section.get("id")
        if sec_id:
            section_allowed_facts[sec_id] = set(section.get("supporting_facts", []))
            plan_section_ids.add(sec_id)
            if section.get("status") == "required":
                plan_required_section_ids.add(sec_id)

    # Some section IDs in the plan map to top-level fields already validated
    # (summary → pdp_summary). Exclude them from the required section check
    # since the top-level field check at line 146 already ensures they exist.
    _TOP_LEVEL_SECTION_IDS: set[str] = {"summary"}

    # FAQ intent → set of allowed facts
    faq_allowed_facts: dict[str, set[str]] = {}
    plan_faq_intents: set[str] = set()
    for faq_item in detail_plan.get("faq", []):
        intent = faq_item.get("intent")
        if intent:
            faq_allowed_facts[intent] = set(faq_item.get("supporting_facts", []))
            plan_faq_intents.add(intent)

    # All facts used anywhere in the plan (for citation checks)
    all_plan_facts: set[str] = set(detail_plan.get("used_facts", []))

    # --- Structural check + grounding: each section ---
    output_section_ids: set[str] = set()
    for section in result.get("sections", []):
        for field in ("id", "heading", "body", "source_facts"):
            if field not in section:
                raise DetailCopyError(f"Section missing field '{field}': {section.get('id', 'unknown')}")
        if not isinstance(section["source_facts"], list):
            raise DetailCopyError(f"source_facts must be a list in section: {section['id']}")

        sec_id = section["id"]

        # STRUCTURAL CONTRACT: unknown section_id → reject
        if sec_id not in plan_section_ids and sec_id not in _TOP_LEVEL_SECTION_IDS:
            raise DetailCopyError(
                f"Unknown section id='{sec_id}' — not in the plan's section list. "
                f"Plan sections: {sorted(plan_section_ids)}"
            )

        output_section_ids.add(sec_id)

        # GROUNDING: source_facts must be within plan's allowed set
        allowed = section_allowed_facts.get(sec_id)
        if allowed is not None:
            extra = [f for f in section["source_facts"] if f not in allowed]
            if extra:
                raise DetailCopyError(
                    f"Section '{sec_id}' has source_facts not in plan's allowed set: {extra}. "
                    f"Allowed: {sorted(allowed)}"
                )

    # --- STRUCTURAL CONTRACT: missing required sections → reject ---
    missing_required = (plan_required_section_ids - output_section_ids) - _TOP_LEVEL_SECTION_IDS
    if missing_required:
        raise DetailCopyError(
            f"Required section(s) missing from output: {sorted(missing_required)}"
        )

    # --- Structural check + grounding: each FAQ item ---
    for faq_item in result.get("faq", []):
        for field in ("q", "a", "intent", "source_facts"):
            if field not in faq_item:
                raise DetailCopyError(f"FAQ item missing field '{field}': {faq_item.get('intent', 'unknown')}")
        if not isinstance(faq_item["source_facts"], list):
            raise DetailCopyError(f"source_facts must be a list in FAQ: {faq_item['intent']}")

        intent = faq_item["intent"]

        # STRUCTURAL CONTRACT: unknown faq.intent → reject
        if intent not in plan_faq_intents:
            raise DetailCopyError(
                f"Unknown FAQ intent='{intent}' — not in the plan's FAQ intent list. "
                f"Plan FAQ intents: {sorted(plan_faq_intents)}"
            )

        # GROUNDING: source_facts must be within plan's allowed set
        allowed = faq_allowed_facts.get(intent)
        if allowed is not None:
            extra = [f for f in faq_item["source_facts"] if f not in allowed]
            if extra:
                raise DetailCopyError(
                    f"FAQ intent='{intent}' has source_facts not in plan's allowed set: {extra}. "
                    f"Allowed: {sorted(allowed)}"
                )

    # --- Validate SEO ---
    seo = result.get("seo", {})
    for field in ("meta_description", "focus_terms", "canonical_topic"):
        if field not in seo:
            raise DetailCopyError(f"SEO missing field: {field}")

    # --- Validate GEO ---
    geo = result.get("geo", {})
    for field in ("answer_summary", "citation_facts"):
        if field not in geo:
            raise DetailCopyError(f"GEO missing field: {field}")
    for citation in geo.get("citation_facts", []):
        for field in ("statement", "source_facts"):
            if field not in citation:
                raise DetailCopyError(f"Citation missing field '{field}': {citation}")
        if not isinstance(citation.get("source_facts", []), list):
            raise DetailCopyError("citation source_facts must be a list")

        # Grounding: citation source_facts must be within plan's used facts
        extra = [f for f in citation["source_facts"] if f not in all_plan_facts]
        if extra:
            raise DetailCopyError(
                f"Citation has source_facts not in plan's used_facts: {extra}. "
                f"All plan facts: {sorted(all_plan_facts)}"
            )

    # --- Forbidden claims scan (code-level enforcement) ---
    if forbidden_claims:
        full_text = str(result)
        found: list[str] = []
        for claim in forbidden_claims:
            if claim.lower() in full_text.lower():
                found.append(claim)
        if found:
            raise DetailCopyError(
                f"Forbidden claims detected in output: {found}. "
                f"Claims: {forbidden_claims}"
            )

    # --- Claim strength / phrase layer validation (Phase 3, Batch 2) ---
    # Scan the generated text for forbidden phrases from localized_phrases
    localized_phrases: dict[str, Any] = detail_plan.get("localized_phrases", {})
    if localized_phrases:
        full_text = str(result).lower()
        phrase_violations: list[str] = []

        # Collect all forbidden phrases from the plan
        for field, entry in localized_phrases.items():
            if field.startswith("_"):
                continue  # Skip internal markers
            forbidden = entry.get("forbidden_phrases", [])
            strength = entry.get("claim_strength", "")
            for phrase in forbidden:
                if phrase.lower() in full_text:
                    phrase_violations.append(
                        f"'{phrase}' (field={field}, claim_strength={strength})"
                    )

        if phrase_violations:
            raise DetailCopyError(
                f"Forbidden phrases detected in output: {phrase_violations}"
            )

    # Wrap in locale structure
    wrapped: dict[str, Any] = {
        locale: result,
    }
    return wrapped


def assemble_detail_debug(
    product_type_config: dict[str, Any],
    detail_plan: dict[str, Any],
    detail_content: dict[str, Any],
    normalized_facts: dict[str, Any],
    audit_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble the detail_debug diagnostic structure from plan and generated content.

    detail_debug includes profile, used_facts, missing_facts, blocked_claims, section_trace,
    and optionally the post-generation audit report (Phase 3, Batch 5).
    """
    profile = detail_plan.get("profile", "")
    plan_mode = detail_plan.get("plan_mode", "unknown")
    readiness_report = detail_plan.get("readiness_report")
    used_facts = detail_plan.get("used_facts", [])
    missing_facts = detail_plan.get("missing_facts", [])
    blocked_claims = detail_plan.get("blocked_claims", [])
    section_trace = detail_plan.get("section_trace", [])

    debug: dict[str, Any] = {
        "es-CL": {
            "profile": profile,
            "plan_mode": plan_mode,
            "used_facts": sorted(used_facts),
            "missing_facts": sorted(missing_facts),
            "blocked_claims": sorted(blocked_claims),
            "section_trace": section_trace,
        }
    }

    # Include readiness report if available (adapter-first gate check)
    if readiness_report is not None:
        debug["es-CL"]["readiness_report"] = {
            "configured_readiness_level": readiness_report.get("configured_readiness_level", "L0"),
            "effective_readiness_level": readiness_report.get("effective_readiness_level", "L0"),
            "downgraded": readiness_report.get("downgraded", False),
            "downgrade_reason": readiness_report.get("downgrade_reason", ""),
        }

    # Include post-generation audit report if available (Phase 3, Batch 5)
    if audit_report:
        debug["es-CL"]["audit_report"] = {
            "overall_status": audit_report.get("overall_status", "ok"),
            "english_leakage": audit_report.get("english_leakage", []),
            "unsupported_claims": audit_report.get("unsupported_claims", []),
            "repetition_findings": audit_report.get("repetition_findings", []),
            "repetition_summary": audit_report.get("repetition_summary", ""),
            "seo_missing_terms": audit_report.get("seo_missing_terms", []),
            "faq_query_gaps": audit_report.get("faq_query_gaps", []),
            "channel_conflict_findings": audit_report.get("channel_conflict_findings", []),
        }

    return debug


# ---------------------------------------------------------------------------
# Phase 3: Pack-specific prompt builders
# ---------------------------------------------------------------------------

def _available_facts_text(normalized_facts: dict[str, Any]) -> dict[str, str]:
    """Extract flat {key: value} from normalized_facts for prompt use."""
    result: dict[str, str] = {}
    for key, payload in normalized_facts.items():
        if isinstance(payload, dict):
            code = payload.get("normalized_code") or payload.get("value")
            status = payload.get("normalization_status")
            if status in ("mapped", "passthrough", None) and code is not None:
                result[key] = str(code)
        elif isinstance(payload, (str, int, float, bool)):
            result[key] = str(payload)
    return result


def _compact_facts_block(facts_dict: dict[str, str], allowed_keys: list[str]) -> str:
    """Build compact 'fact: value' lines from allowed keys only."""
    lines: list[str] = []
    for k in allowed_keys:
        if k in facts_dict:
            lines.append(f"  {k}: {facts_dict[k]}")
    return "\n".join(lines)


def _channel_conflict_hint(detail_plan: dict[str, Any]) -> str:
    """Build channel conflict hints for prompt injection.

    Returns an empty string if no channel rules are relevant.
    """
    channel_rules: dict[str, Any] = detail_plan.get("channel_conflict_rules", {})
    plan_mode: str = detail_plan.get("plan_mode", "legacy-fallback")
    if not channel_rules:
        return ""

    hints: list[str] = []
    for strategy_name, strategy_rules in channel_rules.items():
        forbidden = strategy_rules.get("forbidden_phrases", [])
        if forbidden:
            hints.append(
                f"ADVERTENCIA: Este producto usa estrategia '{strategy_name}'. "
                f"NO generes estas frases: {', '.join(forbidden)}"
            )
        bundle_priority = strategy_rules.get("bundle_facts_priority", [])
        if bundle_priority:
            hints.append(
                f"Para descripción del conjunto, prioriza usar estos hechos: "
                f"{', '.join(bundle_priority)}"
            )

    if not hints:
        return ""
    return "\n\n" + "\n".join(hints) + "\n"


def build_summary_pack_prompt(
    product_type: str,
    product_type_config: dict[str, Any],
    normalized_facts: dict[str, Any],
    detail_plan: dict[str, Any],
) -> str:
    """Prompt for summary_pack: pdp_summary + feature_bullets only."""
    facts = _available_facts_text(normalized_facts)
    profile = product_type_config.get("detail_page_profile", {})
    plan = detail_plan

    summary_facts = plan.get("profile_fields", {}).get("summary_facts", [])
    if not summary_facts:
        summary_facts = ["main_material", "color", "pattern", "brand", "model", "size_scheme_hint",
                         "likely_product_form", "units_per_pack", "sale_format"]

    return (
        f"Eres un asistente de redacción de resúmenes de producto, solo JSON.\n\n"
        f"Producto: {product_type}\n\n"
        f"Hechos disponibles:\n{_compact_facts_block(facts, summary_facts)}\n\n"
        f"Genera un JSON con:\n"
        f'  {{"pdp_summary": "texto de 2-3 oraciones",\n'
        f'   "feature_bullets": ["bullet1", "bullet2"]}}\n\n"'
        f"Instrucciones:\n"
        f"- Usa SOLO los hechos listados arriba como source_facts\n"
        f"- No inventes hechos\n"
        f"- pdp_summary: máximo 3 oraciones, en español de Chile\n"
        f"- feature_bullets: 3-5 viñetas destacando características clave\n"
        f"- Responde solo con JSON, sin markdown, sin etiquetas ```"
        f"{_channel_conflict_hint(detail_plan)}"
    )


def build_sections_pack_prompt(
    product_type: str,
    product_type_config: dict[str, Any],
    normalized_facts: dict[str, Any],
    detail_plan: dict[str, Any],
) -> str:
    """Prompt for sections_pack: sections[] only."""
    facts = _available_facts_text(normalized_facts)
    profile = product_type_config.get("detail_page_profile", {})
    plan = detail_plan

    # Build section plan
    sections_text = ""
    for sec in plan.get("sections", []):
        f_list = ", ".join(sec.get("supporting_facts", []))
        sections_text += f"  - {sec['id']} ({sec.get('heading', sec['id'])}): facts=[{f_list}]\n"

    forbidden = profile.get("forbidden_claims", [])
    tone = profile.get("tone_rules", [])
    section_order = profile.get("section_order", [])
    optional_ids = {s.get("id") for s in plan.get("sections", []) if s.get("status") == "optional"}
    required_ids = {s.get("id") for s in plan.get("sections", []) if s.get("status") == "required"}

    return (
        f"Eres un asistente de redacción de secciones de detalle de producto, solo JSON.\n\n"
        f"Producto: {product_type}\n\n"
        f"Hechos disponibles:\n{_compact_facts_block(facts, set().union(*[s.get('supporting_facts', []) for s in plan.get('sections', [])]))}\n\n"
        f"Estructura de secciones:\n{sections_text}\n"
        f"Orden sugerido: {section_order}\n"
        f"Secciones requeridas (obligatorio): {sorted(required_ids)}\n"
        f"Secciones opcionales (incluir si hay facts suficientes): {sorted(optional_ids)}\n"
        f"Claim prohibidas: {forbidden}\n"
        f"Tono: {tone}\n\n"
        f"Genera un JSON con:\n"
        f'  {{"sections": [\n'
        f'    {{"id": "section_id", "heading": "Título", "body": "Texto...",\n'
        f'     "source_facts": ["fact_key_1", "fact_key_2"]}}\n'
        f"  ]}}\n\n"
        f"Instrucciones:\n"
        f"- Cada section.source_facts DEBE ser subconjunto de los facts permitidos para ese section_id\n"
        f"- No inventes secciones fuera del plan\n"
        f"- Si no hay facts para una sección opcional, omítela\n"
        f"- Responde solo con JSON"
        f"{_channel_conflict_hint(detail_plan)}"
    )


def build_faq_pack_prompt(
    product_type: str,
    product_type_config: dict[str, Any],
    normalized_facts: dict[str, Any],
    detail_plan: dict[str, Any],
) -> str:
    """Prompt for faq_pack: faq[] only."""
    facts = _available_facts_text(normalized_facts)
    plan = detail_plan

    faq_text = ""
    for faq_item in plan.get("faq", []):
        f_list = ", ".join(faq_item.get("supporting_facts", []))
        faq_text += f"  - intent={faq_item['intent']}: facts=[{f_list}]\n"

    faq_used_facts = set().union(*[set(f.get("supporting_facts", [])) for f in plan.get("faq", [])])

    return (
        f"Eres un asistente de preguntas frecuentes de producto, solo JSON.\n\n"
        f"Producto: {product_type}\n\n"
        f"Hechos disponibles:\n{_compact_facts_block(facts, faq_used_facts)}\n\n"
        f"Preguntas a generar:\n{faq_text}\n\n"
        f"Genera un JSON con:\n"
        f'  {{"faq": [\n'
        f'    {{"intent": "intent_id", "q": "¿Pregunta?", "a": "Respuesta.",\n'
        f'     "source_facts": ["fact_key"]}}\n'
        f"  ]}}\n\n"
        f"Instrucciones:\n"
        f"- Cada faq[].intent DEBE coincidir exactamente con uno listado arriba\n"
        f"- Cada faq[].source_facts DEBE ser subconjunto de los facts permitidos para ese intent\n"
        f"- No inventes intents nuevos\n"
        f"- Responde solo con JSON"
    )


def build_search_pack_prompt(
    product_type: str,
    product_type_config: dict[str, Any],
    normalized_facts: dict[str, Any],
    detail_plan: dict[str, Any],
) -> str:
    """Prompt for search_pack: seo + geo projection only."""
    facts = _available_facts_text(normalized_facts)
    plan = detail_plan
    seo_plan = plan.get("seo", {})
    geo_plan = plan.get("geo", {})

    return (
        f"Eres un asistente de optimización SEO/GEO de producto, solo JSON.\n\n"
        f"Producto: {product_type}\n\n"
        f"Hechos disponibles:\n{_compact_facts_block(facts, list(facts.keys()))}\n\n"
        f"SEO projection:\n"
        f"  focus_term_pairs: {seo_plan.get('focus_term_pairs', [])}\n"
        f"  meta_description_blocks: {seo_plan.get('meta_description_blocks', [])}\n\n"
        f"GEO projection:\n"
        f"  answer_source_blocks: {geo_plan.get('answer_source_blocks', [])}\n"
        f"  quote_fact_pairs: {geo_plan.get('quote_fact_pairs', [])}\n\n"
        f"Genera un JSON con:\n"
        f'  {{"seo": {{"focus_term_pairs": [...], "long_tail_terms": [...],\n'
        f'           "meta_description_blocks": [...], "section_snippets": [...]}},\n'
        f'   "geo": {{"quote_fact_pairs": [...], "answer_source_blocks": [...],\n'
        f'           "citation_statements": [...]}}}}\n\n'
        f"Instrucciones:\n"
        f"- focus_term_pairs: pares de términos clave basados en los hechos\n"
        f"- long_tail_terms: 3-5 términos de cola larga\n"
        f"- meta_description_blocks: descripciones cortas para cada bloque\n"
        f"- section_snippets: fragmentos de 1-2 oraciones por sección\n"
        f"- quote_fact_pairs: pares de cita + hecho\n"
        f"- answer_source_blocks: respuestas concisas\n"
        f"- citation_statements: afirmaciones con referencia a facts\n"
        f"- Responde solo con JSON"
    )


# ---------------------------------------------------------------------------
# Phase 3: Pack-specific validators
# ---------------------------------------------------------------------------

def validate_summary_pack_result(
    result: dict[str, Any],
    plan: dict[str, Any],
) -> dict[str, Any]:
    """Validate summary_pack output. Returns filtered result or raises."""
    out: dict[str, Any] = {}
    pdp = result.get("pdp_summary")
    if not pdp or not isinstance(pdp, str) or len(pdp.strip()) < 10:
        raise DetailCopyError("summary_pack: pdp_summary missing or too short")
    out["pdp_summary"] = pdp.strip()

    bullets = result.get("feature_bullets", [])
    if not isinstance(bullets, list):
        raise DetailCopyError("summary_pack: feature_bullets must be a list")
    out["feature_bullets"] = [b.strip() for b in bullets if isinstance(b, str) and b.strip()]
    return out


def validate_sections_pack_result(
    result: dict[str, Any],
    plan: dict[str, Any],
) -> list[dict[str, Any]]:
    """Validate sections_pack output. Returns validated sections list."""
    raw_sections = result.get("sections", [])
    if not isinstance(raw_sections, list):
        raise DetailCopyError("sections_pack: sections must be a list")

    plan_section_ids = {s["id"] for s in plan.get("sections", [])}
    required_ids = {s["id"] for s in plan.get("sections", []) if s.get("status") == "required"}

    validated: list[dict[str, Any]] = []
    found_ids: set[str] = set()

    for sec in raw_sections:
        sid = sec.get("id", "")
        if not sid:
            continue
        if sid not in plan_section_ids:
            raise DetailCopyError(
                f"sections_pack: unknown section id='{sid}' — "
                f"plan sections: {sorted(plan_section_ids)}"
            )
        body = sec.get("body", "")
        if not body or not isinstance(body, str) or len(body.strip()) < 10:
            raise DetailCopyError(f"sections_pack: section '{sid}' body missing or too short")
        sf = sec.get("source_facts", [])
        if not isinstance(sf, list):
            sf = []
        found_ids.add(sid)
        validated.append({
            "id": sid,
            "heading": sec.get("heading", sid),
            "body": body.strip(),
            "source_facts": sf,
        })

    missing_required = required_ids - found_ids
    if missing_required:
        raise DetailCopyError(
            f"sections_pack: required section(s) missing: {sorted(missing_required)}"
        )

    if not validated:
        raise DetailCopyError("sections_pack: no valid sections generated")

    return validated


def validate_faq_pack_result(
    result: dict[str, Any],
    plan: dict[str, Any],
) -> list[dict[str, Any]]:
    """Validate faq_pack output. Returns validated FAQ items list."""
    raw_faq = result.get("faq", [])
    if not isinstance(raw_faq, list):
        raise DetailCopyError("faq_pack: faq must be a list")

    plan_intents = {f["intent"] for f in plan.get("faq", [])}

    validated: list[dict[str, Any]] = []
    for item in raw_faq:
        intent = item.get("intent", "")
        q = item.get("q", "")
        a = item.get("a", "")
        if not intent or not q or not a:
            continue
        if intent not in plan_intents:
            raise DetailCopyError(
                f"faq_pack: unknown intent='{intent}' — "
                f"plan intents: {sorted(plan_intents)}"
            )
        sf = item.get("source_facts", [])
        if not isinstance(sf, list):
            sf = []
        validated.append({
            "intent": intent,
            "q": q.strip(),
            "a": a.strip(),
            "source_facts": sf,
        })

    return validated


def validate_search_pack_result(
    result: dict[str, Any],
    plan: dict[str, Any],
) -> dict[str, Any]:
    """Validate search_pack output. Returns filtered seo + geo dict."""
    out: dict[str, Any] = {}
    seo = result.get("seo", {})
    geo = result.get("geo", {})

    if seo:
        out["seo"] = {
            "focus_term_pairs": seo.get("focus_term_pairs", []),
            "long_tail_terms": seo.get("long_tail_terms", []),
            "meta_description_blocks": seo.get("meta_description_blocks", []),
            "section_snippets": seo.get("section_snippets", []),
        }
    if geo:
        out["geo"] = {
            "quote_fact_pairs": geo.get("quote_fact_pairs", []),
            "answer_source_blocks": geo.get("answer_source_blocks", []),
            "citation_statements": geo.get("citation_statements", []),
        }
    return out


# ---------------------------------------------------------------------------
# Phase 3: Assemble full detail_content from pack results
# ---------------------------------------------------------------------------

def assemble_detail_content_from_packs(
    summary_result: dict[str, Any] | None,
    sections: list[dict[str, Any]] | None,
    faq: list[dict[str, Any]] | None,
    search_result: dict[str, Any] | None,
) -> dict[str, Any]:
    """Merge validated pack results into a single detail_content dict."""
    content: dict[str, Any] = {}
    if summary_result:
        content.update(summary_result)
    if sections:
        content["sections"] = sections
    if faq:
        content["faq"] = faq
    if search_result:
        content.update(search_result)
    return content
