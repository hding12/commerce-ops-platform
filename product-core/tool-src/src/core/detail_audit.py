"""
detail_audit.py — Phase 3, Batch 5: Post-Generation Audit Module

A deterministic, code-level audit of generated detail content text quality.
Checks include English leakage, unsupported claims, repetition, SEO term
coverage, and FAQ query gaps.

This runs AFTER detail_copy generation and BEFORE review/approve.
Results are embedded in detail_debug for human review visibility.

Constraints:
  - Runtime only — no new product.json fields.
  - All checks are deterministic (no LLM).
  - Must not slow down the pipeline significantly.
"""

from __future__ import annotations

import re
from typing import Any

from core.detail_dedup import check_cross_block_repetition


# ── Channel conflict patterns (from channel_conflict_rules) ──


def _check_channel_conflicts(
    text: str,
    channel_conflict_rules: dict[str, Any],
    variant_strategy: str | None,
) -> list[dict[str, str]]:
    """Check for channel conflict violations in generated text.

    For example, when a product uses color_variants strategy, the text
    should not contain phrases like "备注款式" or "随机发送" that imply
    the buyer must message to choose a design.

    This is a deterministic, code-level enforcement.
    """
    findings: list[dict[str, str]] = []
    text_lower = text.lower()

    if not channel_conflict_rules:
        return findings

    # Check rules matching the variant strategy
    strategy_rules = channel_conflict_rules.get(variant_strategy or "", {})
    if not strategy_rules:
        # Also check for variant_rules keyed by "color_variants" etc.
        strategy_rules = channel_conflict_rules.get("color_variants", {})

    forbidden = strategy_rules.get("forbidden_phrases", [])
    for phrase in forbidden:
        if phrase.lower() in text_lower:
            findings.append({
                "text": phrase,
                "reason": f"channel conflict: {variant_strategy or 'unknown'} mode — phrase is forbidden",
            })

    # Check regex patterns
    patterns = strategy_rules.get("forbidden_phrase_patterns", [])
    for pattern in patterns:
        matches = re.finditer(pattern, text_lower)
        for match in matches:
            findings.append({
                "text": match.group(),
                "reason": f"channel conflict: {variant_strategy or 'unknown'} mode — pattern matched",
            })

    return findings


# English words that should NOT appear in es-CL product descriptions
_ENGLISH_LEAKAGE_PATTERNS: list[str] = [
    # Common English words that slip into es-CL descriptions
    r"\bfringes\b",
    r"\bwarm\b",
    r"\bsoft\b",
    r"\bwash\b",
    r"\bdry\b",
    r"\bcare\b",
    # "material", "color", "product", "feature", "size", "design" are also
    # valid Spanish words — only flag them when they appear as English-only
    # phrases; single-word matches cause false positives
    r"\bpattern\b",   # should be "patrón" or "estampado"
    r"\bshape\b",     # should be "forma"
    r"\bbrand\b",     # acceptable but flagged
    # Context-specific patterns
    r"\bperfect for\b",
    r"\bgreat for\b",
    r"\bideal for\b",  # should be "ideal para"
]

# Spanish-correct alternatives for English leakage patterns
_ENGLISH_TO_ES_SUGGESTIONS: dict[str, str] = {
    "fringes": "flecos",
    "warm": "cálido / abrigador",
    "soft": "suave",
    "wash": "lavar",
    "dry": "secar",
    "care": "cuidado",
    "material": "material",
    "color": "color",
    "pattern": "patrón / estampado",
    "shape": "forma",
    "size": "tamaño",
    "feature": "característica",
    "product": "producto",
    "design": "diseño",
    "brand": "marca",
    "perfect for": "perfecto para",
    "great for": "ideal para",
    "ideal for": "ideal para",
}

# Care-related hallucination patterns (when care facts are MISSING)
_CARE_HALLUCINATION_PATTERNS: list[str] = [
    r"lavar\s+(a\s+)?(mano|máquina)",
    r"agua\s+(tibia|fría|caliente)",
    r"detergente\s+(suave|líquido)",
    r"secar\s+(a\s+la\s+)?(sombra|aire)",
    r"no\s+(usar|utilizar)\s+blanqueador",
    r"planchar",
    r"no\s+planchar",
    r"lavar\s+por\s+separado",
    r"secadora",
    r"no\s+(retorcer|escurrir)",
]

# Care-missing specific forbidden phrases (from plan check)
_CARE_MISSING_FORBIDDEN = [
    "agua tibia",
    "detergente suave",
    "secar a la sombra",
    "lavar a mano",
    "lavar a máquina",
    "planchar",
    "no usar blanqueador",
    "secadora",
    "no planchar",
    "lavar por separado",
]


def _check_english_leakage(text: str) -> list[dict[str, str]]:
    """Check for English words/phrases in the generated es-CL text.

    Returns list of {text, suggestion} for each finding.
    """
    findings: list[dict[str, str]] = []
    text_lower = text.lower()

    for pattern in _ENGLISH_LEAKAGE_PATTERNS:
        matches = re.finditer(pattern, text_lower)
        for match in matches:
            matched_text = match.group()
            suggestion = _ENGLISH_TO_ES_SUGGESTIONS.get(matched_text.strip(), "")
            # Avoid duplicates
            if not any(f["text"] == matched_text for f in findings):
                findings.append({
                    "text": matched_text,
                    "suggestion": suggestion or "revisar traducción",
                })

    return findings


def _check_unsupported_claims(text: str, localized_phrases: dict[str, Any]) -> list[dict[str, str]]:
    """Check for unsupported claims in the generated text.

    Looks for phrases that violate phrase-layer constraints.
    This is a deterministic check using forbidden_phrases from the plan.

    Also checks for care hallucinations when care facts are missing.
    """
    findings: list[dict[str, str]] = []
    text_lower = text.lower()

    # Check phrase-layer forbidden phrases
    for field, entry in localized_phrases.items():
        forbidden = entry.get("forbidden_phrases", [])
        for phrase in forbidden:
            if phrase.lower() in text_lower:
                findings.append({
                    "text": phrase,
                    "reason": f"forbidden by phrase layer for field '{field}'",
                })

    # Check care hallucinations
    _care_missing_entry = localized_phrases.get("_care_missing", {})
    if _care_missing_entry.get("missing_facts"):
        for pattern in _CARE_HALLUCINATION_PATTERNS:
            matches = re.finditer(pattern, text_lower)
            for match in matches:
                findings.append({
                    "text": match.group(),
                    "reason": "care fact missing — no specific care instructions allowed",
                })

    return findings


def _check_seo_missing_terms(
    text: str,
    keyword_hints: list[str],
    plan_seo_projection: dict[str, Any],
) -> list[str]:
    """Check which SEO terms/keywords are missing from the generated text.

    Returns list of terms that should appear but don't.
    """
    text_lower = text.lower()
    missing: list[str] = []

    # Check keyword hints
    for term in keyword_hints:
        if term.lower() not in text_lower:
            missing.append(term)

    # Check SEO projection focus term pairs
    focus_pairs: list[str] = (
        (plan_seo_projection or {}).get("focus_term_pairs", [])
    )
    for pair in focus_pairs:
        if pair.lower() not in text_lower:
            # Check if individual words are present
            words = pair.lower().split()
            if not all(w in text_lower for w in words):
                missing.append(f"(focus_pair) {pair}")

    return missing


def _check_faq_query_gaps(
    faq_items: list[dict[str, Any]],
    question_patterns: dict[str, Any],
    localized_phrases: dict[str, Any],
) -> list[str]:
    """Check for gaps between expected buyer questions and generated FAQ.

    Returns list of expected questions that are not covered.
    """
    if not question_patterns:
        return []

    # Collect all generated FAQ questions
    generated_questions: list[str] = []
    for item in faq_items:
        q = item.get("q", "").lower()
        if q:
            generated_questions.append(q)

    # Collect all generated FAQ intents
    generated_intents: set[str] = set()
    for item in faq_items:
        intent = item.get("intent", "")
        if intent:
            generated_intents.add(intent)

    gaps: list[str] = []

    # Check each expected intent and question pattern
    for intent, patterns in question_patterns.items():
        if intent not in generated_intents:
            # Check if there are supporting facts for this intent
            # (If no facts, skip — correct to not generate)
            continue

        expected_questions: list[str] = []
        for p in patterns:
            pattern_text = p.get("pattern", "")
            # Remove {value} placeholders for matching
            clean_pattern = re.sub(r"\{[^}]+\}", "", pattern_text).strip().lower()
            if clean_pattern:
                expected_questions.append(clean_pattern)

        # Check if any generated question covers this intent
        intent_covered = False
        for gen_q in generated_questions:
            for expected_q in expected_questions:
                # Check if expected terms appear in generated question
                expected_terms = expected_q.replace("?", "").strip().split()
                if expected_terms and all(
                    term in gen_q or gen_q in expected_q
                    for term in expected_terms
                ):
                    intent_covered = True
                    break
            if intent_covered:
                break

        if not intent_covered and expected_questions:
            gaps.append(f"intent={intent}: expected question pattern missing")

    return gaps


def run_detail_audit(
    detail_content: dict[str, Any],
    detail_plan: dict[str, Any],
    normalized_facts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run all post-generation audits on the detail content.

    Args:
        detail_content: The generated detail_content dict (wrapped by locale or bare).
        detail_plan: The plan dict from build_detail_plan.
        normalized_facts: Optional normalized facts for context.

    Returns:
        A detail_audit_report dict with findings across 5 check categories.
    """
    locale = "es-CL"
    content = detail_content.get(locale, detail_content)

    if not content:
        return {
            "english_leakage": [],
            "unsupported_claims": [],
            "repetition_findings": [],
            "seo_missing_terms": [],
            "faq_query_gaps": [],
            "overall_status": "ok",
        }

    # Collect all text into one string
    all_text_parts: list[str] = []
    summary = content.get("pdp_summary", "")
    if summary:
        all_text_parts.append(summary)

    bullets = content.get("feature_bullets", [])
    if isinstance(bullets, list):
        all_text_parts.extend(str(b) for b in bullets)

    for section in content.get("sections", []):
        body = section.get("body", "")
        if body:
            all_text_parts.append(body)

    for faq_item in content.get("faq", []):
        q = faq_item.get("q", "")
        a = faq_item.get("a", "")
        if q:
            all_text_parts.append(q)
        if a:
            all_text_parts.append(a)

    seo = content.get("seo", {})
    if isinstance(seo, dict):
        md = seo.get("meta_description", "")
        if md:
            all_text_parts.append(md)

    geo = content.get("geo", {})
    if isinstance(geo, dict):
        ans = geo.get("answer_summary", "")
        if ans:
            all_text_parts.append(ans)

    full_text = " ".join(all_text_parts)

    # Collect context from plan
    localized_phrases: dict[str, Any] = detail_plan.get("localized_phrases", {})
    keyword_hints: list[str] = detail_plan.get("profile_fields", {}).get("keyword_hints", [])
    seo_projection: dict[str, Any] = detail_plan.get("seo_projection", {})
    question_patterns: dict[str, Any] = (
        detail_plan.get("profile_fields", {}).get("buyer_question_patterns", {})
    )
    fact_values: list[str] = []
    if normalized_facts:
        for key, payload in normalized_facts.items():
            if isinstance(payload, dict):
                val = payload.get("normalized_code") or payload.get("value")
            elif isinstance(payload, (str, int, float, bool)):
                val = str(payload)
            else:
                continue
            if val:
                fact_values.append(str(val))

    # Collect channel conflict info
    channel_conflict_rules: dict[str, Any] = detail_plan.get("channel_conflict_rules", {})
    # Determine variant strategy from the plan or product_type_config
    profile_fields: dict[str, Any] = detail_plan.get("profile_fields", {})
    variant_strategy: str | None = profile_fields.get("default_variant_strategy")

    # 1. English leakage check
    english_leakage = _check_english_leakage(full_text)

    # 2. Unsupported claims check
    unsupported_claims = _check_unsupported_claims(full_text, localized_phrases)

    # 3. Cross-block repetition check
    repetition_result = check_cross_block_repetition(
        detail_content, detail_plan, fact_values
    )

    # 4. SEO missing terms
    seo_missing_terms = _check_seo_missing_terms(
        full_text, keyword_hints, seo_projection
    )

    # 5. FAQ query gaps
    faq_items = content.get("faq", [])
    faq_query_gaps = _check_faq_query_gaps(
        faq_items, question_patterns, localized_phrases
    )

    # 6. Channel conflict check
    channel_conflict_findings = _check_channel_conflicts(
        full_text, channel_conflict_rules, variant_strategy
    )

    # Determine overall status
    all_issues = (
        len(english_leakage)
        + len(unsupported_claims)
        + len(repetition_result.get("repeated_phrases", []))
        + len(seo_missing_terms)
        + len(faq_query_gaps)
        + len(channel_conflict_findings)
    )

    if all_issues == 0:
        overall_status = "ok"
    elif all_issues <= 2:
        overall_status = "info"
    else:
        overall_status = "warn"

    return {
        "english_leakage": english_leakage,
        "unsupported_claims": unsupported_claims,
        "repetition_findings": repetition_result.get("repeated_phrases", []),
        "repetition_summary": repetition_result.get("summary", ""),
        "seo_missing_terms": seo_missing_terms,
        "faq_query_gaps": faq_query_gaps,
        "channel_conflict_findings": channel_conflict_findings,
        "overall_status": overall_status,
    }
