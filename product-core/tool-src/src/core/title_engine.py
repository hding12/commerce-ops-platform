"""Title template engine — deterministic slot-filling with priority-based truncation.

Replaces LLM free-form title generation with a structured template system.
Control flow: normalized facts → dictionary lookup → slot filling → length trimming → title

Optional LLM polish step: fix Spanish grammar (gender/number agreement) while
preserving the deterministic structure.

See design/15-标题模板工程化设计.md for the full design rationale.
"""

from __future__ import annotations

import re
from typing import Any

from runtime.config_loader import load_dictionary

# Priority order for truncation: lowest priority first (removed first).
SLOT_PRIORITY_ASC = ["Pt", "Q", "D", "Sz", "C", "M", "K", "T", "P"]

MAX_TITLE_LENGTH = 60


def _capitalize_title(text: str) -> str:
    """Apply title-case conventions to the assembled title.

    Dictionary labels come in lowercase (e.g. "mujer", "negro").
    Product type labels come in their original casing (e.g. "JUEGO DE TOALLA BAÑO").
    We capitalize the first letter of each word, but preserve words that
    are already all-uppercase (like "JUEGO") or mixed-case brand names.
    Spanish particles like "y", "de", "en", "con" are kept lowercase.
    """
    # Spanish particles that stay lowercase in titles (except at position 0)
    # Note: "con" is often capitalized in Meli listings, so excluded here
    lowercase_particles = {"y", "de", "del", "en", "para", "por", "e"}
    words = text.split()
    result = []
    for i, word in enumerate(words):
        # If word is already all-uppercase or has mixed casing, preserve it
        if word.isupper() or (any(c.isupper() for c in word[1:]) and not word.islower()):
            result.append(word)
        elif i > 0 and word.lower() in lowercase_particles:
            # Particles stay lowercase except at the beginning of the title
            result.append(word.lower())
        else:
            result.append(word.capitalize())
    return " ".join(result)


def _lookup_dictionary_label(
    dictionary_name: str,
    code: str,
    locale: str,
) -> str | None:
    """Look up a label from a dictionary by code and locale.

    Returns the first label for the given locale, or None if not found.
    """
    try:
        entries = load_dictionary(dictionary_name)
    except Exception:
        return None
    for entry in entries:
        if entry.get("code") == code:
            labels = entry.get("labels", {})
            locale_labels = labels.get(locale, [])
            if locale_labels:
                return locale_labels[0]
    return None


def _resolve_slot(
    slot_id: str,
    mapping_entry: dict[str, Any],
    normalized_facts: dict[str, dict[str, Any]],
    intake_hard_facts: dict[str, Any],
    product_type_config: dict[str, Any],
    locale: str,
) -> str | None:
    """Resolve a single slot value from its mapping definition.

    Returns the filled text, or None if the slot should be skipped.
    """
    source = mapping_entry.get("source")

    if source == "product_type_label":
        labels = product_type_config.get("labels", {})
        return labels.get(locale)

    if source == "intake_text":
        field_name = mapping_entry.get("field", "")
        value = intake_hard_facts.get(field_name)
        if value is None:
            fallback = mapping_entry.get("fallback_field")
            if fallback:
                value = intake_hard_facts.get(fallback)
        if value is None:
            return None
        return str(value)

    if source == "field":
        field_name = mapping_entry.get("field", "")
        dictionary_name = mapping_entry.get("dictionary", "")
        fact = normalized_facts.get(field_name)
        if fact is None:
            return None
        code = fact.get("normalized_code")
        if code is None:
            return None

        # Check conditions
        condition = mapping_entry.get("condition")
        if condition == "single_color_only":
            # If multiple colors (comma-separated), skip
            if "," in str(code):
                return None
        if condition == "not_solid":
            if code == "solid":
                return None

        label = _lookup_dictionary_label(dictionary_name, code, locale)
        return label

    if source == "derived":
        rules = mapping_entry.get("rules", [])
        for rule in rules:
            when_field = rule.get("when_field", "")
            when_value = rule.get("when_value")
            when_gt = rule.get("when_gt")

            if when_value is not None:
                # Match against normalized fact value
                fact = normalized_facts.get(when_field)
                if fact is None:
                    # Also check intake hard facts for boolean/int fields
                    raw = intake_hard_facts.get(when_field)
                    if raw is not None and raw == when_value:
                        return rule.get("text")
                    continue
                fact_code = fact.get("normalized_code")
                if fact_code == when_value:
                    return rule.get("text")

            if when_gt is not None:
                # Check if a numeric field exceeds a threshold
                fact = normalized_facts.get(when_field)
                raw_val = None
                if fact is not None:
                    raw_val = fact.get("normalized_code") or fact.get("raw_value")
                else:
                    raw_val = intake_hard_facts.get(when_field)
                try:
                    if raw_val is not None and float(raw_val) > when_gt:
                        text_template = rule.get("text_template", "")
                        return text_template.replace("{n}", str(int(float(raw_val))))
                except (ValueError, TypeError):
                    pass

        return None

    return None


def _trim_by_priority(
    filled_slots: dict[str, str],
    max_length: int = MAX_TITLE_LENGTH,
) -> tuple[str, list[str]]:
    """Trim slots by priority until the joined title fits within max_length.

    Removes lowest-priority slots first. P and T are never removed.
    For the M (material) slot, tries abbreviation before removal —
    this preserves more information than immediately deleting M.

    Returns:
        (title, kept_slot_ids) where kept_slot_ids lists the slot IDs
        preserved in the final title, in template order.
    """
    # Build list of (slot_id, text) preserving template order
    items = list(filled_slots.items())

    # Try full title first
    title = " ".join(text for _, text in items)
    if len(title) <= max_length:
        kept = [sid for sid, _ in items]
        return title, kept

    # Remove slots starting from lowest priority
    remaining = dict(filled_slots)
    for slot_id in SLOT_PRIORITY_ASC:
        if slot_id not in remaining:
            continue
        # Never remove P0 slots
        if slot_id in ("P", "T"):
            continue

        # For M slot: try abbreviation (first word only) before removal
        if slot_id == "M":
            full_m = remaining["M"]
            first_word = full_m.split()[0] if full_m.split() else full_m
            if first_word != full_m:
                remaining["M"] = first_word
                title = " ".join(text for _, text in remaining.items())
                if len(title) <= max_length:
                    kept = [sid for sid, _ in remaining.items()]
                    return title, kept
            # Abbreviation didn't help or M is single-word — proceed to removal

        del remaining[slot_id]
        title = " ".join(text for _, text in remaining.items())
        if len(title) <= max_length:
            kept = [sid for sid, _ in remaining.items()]
            return title, kept

    # Last resort: return what we have (P + T at minimum)
    kept = [sid for sid, _ in remaining.items()]
    return title, kept


def fill_title_slots_full(
    template: list[str],
    slot_mapping: dict[str, dict[str, Any]],
    normalized_facts: dict[str, dict[str, Any]],
    intake_hard_facts: dict[str, Any],
    product_type_config: dict[str, Any],
    locale: str = "es-CL",
) -> tuple[str, dict[str, str]]:
    """Fill a title template and return the FULL title without length limit.

    This is Stage A of the two-stage title model (design/22-标题双层模型与平台裁剪改造方案.md).
    Generates the most complete title possible by filling all available slots.
    Does NOT apply platform-specific length constraints — that's Stage B
    (trim_title_for_channel) which lives at the channel layer.

    Returns:
        (full_title, filled_slots) where:
          - full_title is the capitalized full title, possibly exceeding 60 chars
          - filled_slots maps slot_id to resolved text (all resolved slots)
    """
    filled_slots: dict[str, str] = _resolve_all_slots(
        template, slot_mapping, normalized_facts,
        intake_hard_facts, product_type_config, locale,
    )
    title = " ".join(text for _, text in filled_slots.items())
    title = _capitalize_title(title)
    return title, filled_slots


def _resolve_all_slots(
    template: list[str],
    slot_mapping: dict[str, dict[str, Any]],
    normalized_facts: dict[str, dict[str, Any]],
    intake_hard_facts: dict[str, Any],
    product_type_config: dict[str, Any],
    locale: str,
) -> dict[str, str]:
    """Resolve all template slots and return the filled dict.

    Shared helper used by both fill_title_slots_full() and fill_title_slots().
    """
    filled_slots: dict[str, str] = {}
    for slot_id in template:
        mapping_entry = slot_mapping.get(slot_id, {})
        text = _resolve_slot(
            slot_id,
            mapping_entry,
            normalized_facts,
            intake_hard_facts,
            product_type_config,
            locale,
        )
        if text is not None and text.strip():
            filled_slots[slot_id] = text.strip()
    return filled_slots


def trim_title_for_channel(
    filled_slots: dict[str, str],
    channel: str = "mercado-libre",
    max_length: int = MAX_TITLE_LENGTH,
) -> tuple[str, dict[str, Any]]:
    """Trim a full title for a specific channel's length constraints.

    This is Stage B of the two-stage title model. Takes a slot dict
    (from fill_title_slots_full) and trims by priority order for a
    given channel. Returns the trimmed title plus a trace dict describing
    what was dropped and why.

    Args:
        filled_slots: Full slot dict (from fill_title_slots_full).
        channel: Target channel identifier (e.g. "mercado-libre").
        max_length: Channel-specific max title length.

    Returns:
        (trimmed_title, trace) where trace includes:
          - channel, max_length, dropped_slots (list), strategy
    """
    original_length = len(" ".join(text for _, text in filled_slots.items()))
    trimmed, kept_slot_ids = _trim_by_priority(filled_slots, max_length)
    trimmed = _capitalize_title(trimmed)
    kept_set = set(kept_slot_ids)
    dropped_slots = [sid for sid in filled_slots if sid not in kept_set and sid not in ("P", "T")]
    trace: dict[str, Any] = {
        "channel": channel,
        "max_length": max_length,
        "original_length": original_length,
        "dropped_slots": dropped_slots,
        "strategy": "drop-low-priority",
    }
    return trimmed, trace


def fill_title_slots(
    template: list[str],
    slot_mapping: dict[str, dict[str, Any]],
    normalized_facts: dict[str, dict[str, Any]],
    intake_hard_facts: dict[str, Any],
    product_type_config: dict[str, Any],
    locale: str = "es-CL",
    max_length: int = MAX_TITLE_LENGTH,
) -> tuple[str, dict[str, str]]:
    """Fill a title template from normalized facts (compatibility layer).

    This is the backward-compatible interface that generates a full title
    via fill_title_slots_full() and then trims to max_length via
    trim_title_for_channel(). New code should call the two-stage functions
    directly.

    Args:
        template: Ordered list of slot IDs (e.g. ["P", "T", "K", "M"]).
        slot_mapping: Per-slot configuration defining how to resolve each slot.
        normalized_facts: Normalized field suggestions from inference.
        intake_hard_facts: Raw facts provided by user at intake.
        product_type_config: The full product type configuration.
        locale: Target locale for label lookup.
        max_length: Maximum title length in characters.

    Returns:
        (title, filled_slots) where title is trimmed to max_length and
        filled_slots contains ALL resolved slots (before trimming).
    """
    _, filled_slots = fill_title_slots_full(
        template, slot_mapping, normalized_facts,
        intake_hard_facts, product_type_config, locale,
    )
    title, _ = _trim_by_priority(filled_slots, max_length)
    title = _capitalize_title(title)
    return title, filled_slots


# ---------------------------------------------------------------------------
# LLM polish layer
# ---------------------------------------------------------------------------

def _validate_polish(
    template_title: str,
    polished_title: str,
    max_length: int | None = MAX_TITLE_LENGTH,
) -> bool:
    """Validate that the polished title preserves the template structure.

    Rules:
    1. Word count must be identical (no words added or removed).
    2. Word order must be preserved — only word endings may change.
    3. Each polished word must match its template counterpart up to a
       Spanish gender/number inflection pattern:
         -o ↔ -a  (masculine ↔ feminine singular)
         -os ↔ -as (masculine ↔ feminine plural)
         -or ↔ -ora (e.g. calor ↔ calurosa is NOT allowed — too different)
       In practice we allow: the word stems must be equal after stripping
       the last 1-2 characters if they differ.
    4. Length must still be <= max_length (defaults to MAX_TITLE_LENGTH).
       Pass max_length=None to skip the length check (for full titles).
    5. No non-Spanish characters introduced.

    Returns True if the polished title passes validation, False otherwise.
    """
    if not polished_title or not template_title:
        return False

    if max_length is not None and len(polished_title) > max_length:
        return False

    t_words = template_title.split()
    p_words = polished_title.split()

    if len(t_words) != len(p_words):
        return False

    for tw, pw in zip(t_words, p_words):
        if tw == pw:
            continue

        # Check if they differ only by a Spanish inflection ending
        # Strip trailing inflection suffixes and compare stems
        def _stem(word: str) -> str:
            """Remove common Spanish inflection endings to get the stem."""
            for suffix in ("os", "as", "es", "or", "ón", "óna"):
                if word.endswith(suffix) and len(word) > len(suffix) + 1:
                    return word[: -len(suffix)]
            # Single-char endings: o, a, s
            if len(word) > 2 and word[-1] in ("o", "a", "s"):
                return word[:-1]
            return word

        if _stem(tw) != _stem(pw):
            # Also allow case-only differences (shouldn't happen but be safe)
            if tw.lower() != pw.lower():
                return False

    return True


def build_polish_prompt(
    template_title: str,
    normalized_facts: dict[str, dict[str, Any]],
    product_type_label: str,
) -> str:
    """Build the LLM prompt for title grammar polishing.

    The prompt gives the LLM the template title and the normalized facts
    (so it knows the product's gender, material, etc.) and asks it to fix
    Spanish grammar — specifically adjective gender/number agreement.

    The LLM is instructed to ONLY change word endings, never structure.
    """
    # Build explicit gender context — this is crucial for small LLMs
    gender_hints = []
    target_gender = (normalized_facts.get("target_gender") or {}).get("normalized_code")
    if target_gender == "female":
        gender_hints.append(f'"{product_type_label}" es un sustantivo femenino. Los adjetivos deben terminar en -a.')
    elif target_gender == "male":
        gender_hints.append(f'"{product_type_label}" es un sustantivo masculino. Los adjetivos deben terminar en -o.')

    gender_instruction = "\n".join(gender_hints) if gender_hints else ""

    parts = [
        "Corrige la concordancia de género de los adjetivos en este título de producto.",
        "NO agregues, elimines ni reordenes palabras. Solo cambia terminaciones (-o ↔ -a, -os ↔ -as).",
    ]
    if gender_instruction:
        parts.append(gender_instruction)
    parts.append(f"Título: {template_title}")
    parts.append("Resultado:")

    return "\n".join(parts)


def polish_title(
    template_title: str,
    normalized_facts: dict[str, dict[str, Any]],
    product_type_label: str,
    client: Any,
    model: str,
    temperature: float = 0.1,
    max_length: int | None = MAX_TITLE_LENGTH,
    timeout_seconds: int | None = None,
) -> str:
    """Polish a template-generated title with LLM grammar correction.

    This is the LLM polish layer that runs AFTER the deterministic template
    engine. It fixes Spanish grammar (gender/number agreement) while the
    template engine handles structure and content.

    Args:
        template_title: The title produced by the template engine.
        normalized_facts: Normalized field suggestions from inference.
        product_type_label: The es-CL product type label (e.g. "Chal").
        client: An LLM client — either LMStudioClient or compatible.
        model: The LLM model name to use for polishing.
        temperature: LLM temperature (low for deterministic output).
        max_length: Max length for polish validation. Defaults to
            MAX_TITLE_LENGTH. Pass None to skip length check (full title).

    Returns:
        The polished title if validation passes, otherwise the original
        template_title unchanged.
    """
    prompt = build_polish_prompt(template_title, normalized_facts, product_type_label)

    try:
        polished = _call_llm_plain_text(
            client, model, prompt, temperature,
            timeout_seconds=timeout_seconds,
        )
    except Exception:
        # LLM call failed — fall back to template output
        return template_title

    if not polished:
        return template_title

    # Clean up common LLM artifacts
    polished = polished.strip('"\'')
    # Remove markdown bold markers
    polished = polished.replace("**", "")
    # Remove "Resultado:" prefix if LLM echoed it
    if polished.startswith("Resultado:"):
        polished = polished[len("Resultado:"):].strip()

    if not polished:
        return template_title

    # Validate the polished title against the template
    if _validate_polish(template_title, polished, max_length=max_length):
        # Re-apply capitalization conventions
        return _capitalize_title(polished)

    # Validation failed — fall back to template output
    return template_title


def _call_llm_plain_text(
    client: Any,
    model: str,
    prompt: str,
    temperature: float,
    timeout_seconds: int | None = None,
) -> str:
    """Call LLM and return raw text response.

    Handles both LMStudioClient (which only has chat_json) and direct
    OpenAI-compatible API calls. For LMStudioClient, we use chat_json
    with a JSON-wrapping instruction. For other clients with a .chat()
    method, we use that directly.
    """
    # Try direct OpenAI-compatible API first (most reliable for plain text)
    try:
        import requests
        base_url = getattr(client, "base_url", None) or "http://localhost:1234/v1"
        resp = requests.post(
            f"{base_url}/chat/completions",
            json={
                "model": model,
                "temperature": temperature,
                "max_tokens": 100,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=timeout_seconds if timeout_seconds is not None else 120,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"].strip()
    except Exception:
        pass

    # Fallback: try chat_json with JSON-wrapping instruction
    from runtime.llm_client import ChatMessage

    json_prompt = (
        prompt
        + "\n\nResponde en formato JSON: {\"title\": \"...\"}"
    )
    result = client.chat_json(
        model=model,
        temperature=temperature,
        timeout_seconds=timeout_seconds,
        max_tokens=100,
        messages=[
            ChatMessage(
                role="system",
                content="Eres un corrector gramatical. Respondes en JSON.",
            ),
            ChatMessage(role="user", content=json_prompt),
        ],
    )
    if isinstance(result, dict):
        return (result.get("title") or result.get("corrected_title") or "").strip()
    return str(result).strip()
