"""
detail_dedup.py — Phase 3, Batch 3: Cross-block Dedup Checker

A deterministic, rule-based checker that detects repetitive phrases
across detail content blocks (summary, sections, FAQ).

Purpose:
  - Detect high-frequency phrase repetition (same phrase appearing in 3+ blocks)
  - Allow necessary keyword coverage (brand name, material, etc. can repeat)
  - Flag mechanical repetition that makes content feel templated
  - Report findings for post-generation audit

Constraints:
  - Runtime object only — never written to product.json.
  - All checks are deterministic (no LLM).
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any


# Thresholds for repetition detection
_MIN_PHRASE_LENGTH = 4          # Minimum word count for a phrase to be flagged
_MIN_REPEAT_COUNT = 3           # Minimum number of blocks a phrase appears in
_MAX_KEYWORD_ALLOWED = 5        # "Keywords" (brand, material) can repeat up to this count
_KEYWORD_FACTS = frozenset({
    "main_material", "brand", "color", "pattern", "shape",
    "likely_product_form", "target_gender",
})


def _extract_phrases(text: str) -> list[str]:
    """Extract meaningful phrases (2+ words, 4+ chars) from text.

    Returns a list of normalized (lowercase) phrases found in the text.
    """
    if not text:
        return []

    text_lower = text.lower()
    # Remove punctuation
    text_clean = re.sub(r'[¿?¡!.,;:()\[\]""''-]', " ", text_lower)
    words = text_clean.split()

    phrases = []
    # 2-gram phrases
    for i in range(len(words) - 1):
        phrase = f"{words[i]} {words[i+1]}".strip()
        if len(phrase) >= _MIN_PHRASE_LENGTH and not phrase.startswith("_"):
            phrases.append(phrase)

    # 3-gram phrases
    for i in range(len(words) - 2):
        phrase = f"{words[i]} {words[i+1]} {words[i+2]}".strip()
        if len(phrase) >= _MIN_PHRASE_LENGTH and not phrase.startswith("_"):
            phrases.append(phrase)

    return phrases


def _is_keyword_fact(phrase: str, fact_values: list[str]) -> bool:
    """Check if a phrase is a known fact value (keyword) that can repeat."""
    for fv in fact_values:
        if fv and fv.lower() in phrase:
            return True
    return False


def check_cross_block_repetition(
    detail_content: dict[str, Any],
    plan: dict[str, Any],
    fact_values: list[str] | None = None,
) -> dict[str, Any]:
    """Check for cross-block repetition in the generated detail content.

    Args:
        detail_content: The generated detail_content dict (es-CL locale).
            Expected keys: pdp_summary, feature_bullets, sections, faq, seo, geo.
        plan: The plan dict, for block_responsibility_map context.
        fact_values: Optional list of known fact values to exempt from dedup alerts.

    Returns:
        A dict with findings:
            - repeated_phrases: list of {phrase, count, blocks} items
            - overall_status: "ok" | "warn"
            - summary: Human-readable summary.
    """
    locale = "es-CL"
    content = detail_content.get(locale, detail_content)
    if not content:
        return {"repeated_phrases": [], "overall_status": "ok", "summary": "No detail content to check"}

    fact_values = fact_values or []

    # Collect text from each block
    blocks: dict[str, str] = {}

    # summary
    summary = content.get("pdp_summary", "")
    if summary:
        blocks["summary"] = summary

    # feature_bullets
    bullets = content.get("feature_bullets", [])
    if isinstance(bullets, list):
        blocks["feature_bullets"] = " ".join(str(b) for b in bullets)

    # sections
    for section in content.get("sections", []):
        sec_id = section.get("id", "unknown_section")
        body = section.get("body", "")
        if body:
            blocks[sec_id] = body

    # faq
    for i, faq_item in enumerate(content.get("faq", [])):
        q = faq_item.get("q", "")
        a = faq_item.get("a", "")
        intent = faq_item.get("intent", f"faq_{i}")
        if q:
            blocks[f"faq_q_{intent}"] = q
        if a:
            blocks[f"faq_a_{intent}"] = a

    # seo
    seo = content.get("seo", {})
    if isinstance(seo, dict):
        md = seo.get("meta_description", "")
        if md:
            blocks["seo_meta_description"] = md

    # geo
    geo = content.get("geo", {})
    if isinstance(geo, dict):
        ans = geo.get("answer_summary", "")
        if ans:
            blocks["geo_answer_summary"] = ans

    if len(blocks) < 2:
        return {"repeated_phrases": [], "overall_status": "ok", "summary": "Not enough blocks to check repetition"}

    # Extract phrases per block
    block_phrases: dict[str, set[str]] = {}
    for block_name, text in blocks.items():
        block_phrases[block_name] = set(_extract_phrases(text))

    # Find phrases that appear in multiple blocks
    phrase_block_count: Counter = Counter()
    for block_name, phrases in block_phrases.items():
        for phrase in phrases:
            phrase_block_count[phrase] += 1

    # Filter: phrases appearing in >= MIN_REPEAT_COUNT blocks
    repeated: list[dict[str, Any]] = []
    for phrase, count in phrase_block_count.most_common():
        if count >= _MIN_REPEAT_COUNT:
            # Check if this is a keyword fact (allow more repetition)
            is_keyword = _is_keyword_fact(phrase, fact_values)
            if is_keyword and count <= _MAX_KEYWORD_ALLOWED:
                continue

            # Find which blocks contain this phrase
            present_in = [
                bn for bn, phrases in block_phrases.items()
                if phrase in phrases
            ]

            repeated.append({
                "phrase": phrase,
                "count": count,
                "blocks": present_in,
                "is_keyword": is_keyword,
            })

    # Determine overall status
    status = "warn" if len(repeated) >= 1 else "ok"

    # Summary
    if repeated:
        top_phrases = [r["phrase"] for r in repeated[:3]]
        summary = (
            f"Found {len(repeated)} repeated phrases across {len(blocks)} blocks. "
            f"Top: {', '.join(top_phrases)}"
        )
    else:
        summary = "No excessive cross-block repetition detected."

    return {
        "repeated_phrases": repeated,
        "overall_status": status,
        "summary": summary,
    }
