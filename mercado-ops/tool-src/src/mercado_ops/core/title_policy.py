"""Mercado Libre title policy — trim full title to Meli constraints.

This module is the Stage B of the two-stage title model (design/22-标题双层模型).
It receives title_full + title_debug from product-core and derives the
platform-specific title_platform for Meli publication.

NOT imported from product-core — this is an independent implementation
following the same contract, as required by the "不跨项目共享内部源码
模块替代文件契约" constraint.
"""

from __future__ import annotations

from typing import Any

# Meli-specific max length for Chile (MLC)
MELI_MAX_TITLE_LENGTH = 60

# Default priority order: lowest priority first (removed first)
# Must stay in sync with product-core's SLOT_PRIORITY_ASC.
_DEFAULT_SLOT_PRIORITY_ASC = ["Pt", "Q", "D", "Sz", "C", "M", "K", "T", "P"]

# Default protected slots (never removed)
_DEFAULT_PROTECTED_SLOTS = frozenset({"P", "T"})


def _resolve_policy(
    policy: dict[str, Any] | None,
) -> tuple[list[str], frozenset[str], dict[str, str]]:
    """Resolve trim policy from config or defaults.

    Args:
        policy: Optional dict from product type config (title_policy).
            Keys: slot_priority_asc (list[str]), protected_slots (list[str]),
            abbreviation_strategies (dict[str, str]).

    Returns:
        (priority_asc, protected_set, abbreviation_strategies)
    """
    if not policy:
        return (
            _DEFAULT_SLOT_PRIORITY_ASC[:],
            set(_DEFAULT_PROTECTED_SLOTS),
            {"M": "first_word_only"},  # Default: M abbreviation (backward compat)
        )

    priority = policy.get("slot_priority_asc", _DEFAULT_SLOT_PRIORITY_ASC)
    protected = policy.get("protected_slots", list(_DEFAULT_PROTECTED_SLOTS))
    abbrev = policy.get("abbreviation_strategies", {})
    if not isinstance(abbrev, dict):
        abbrev = {}
    return priority[:], set(protected), abbrev


def _capitalize_meli_title(text: str) -> str:
    """Apply title-case conventions for Meli titles.

    Same logic as product-core's _capitalize_title. First letter of each
    word capitalized, Spanish particles lowercase, all-uppercase preserved.
    """
    lowercase_particles = {"y", "de", "del", "en", "para", "por", "e"}
    words = text.split()
    result: list[str] = []
    for i, word in enumerate(words):
        if word.isupper() or (any(c.isupper() for c in word[1:]) and not word.islower()):
            result.append(word)
        elif i > 0 and word.lower() in lowercase_particles:
            result.append(word.lower())
        else:
            result.append(word.capitalize())
    return " ".join(result)


def _try_abbreviate_slot(
    filled_slots: dict[str, str],
    slot_id: str,
    strategy: str | None = "first_word_only",
) -> str | None:
    """Try abbreviating a slot value according to strategy.

    Args:
        filled_slots: Current slot dict (some slots may already be removed).
        slot_id: Which slot to abbreviate (e.g. "M", "C").
        strategy: Abbreviation strategy name.
            "first_word_only" — keep only the first word of multi-word values.
            None/unknown — no abbreviation attempted.

    Returns:
        Abridged title string (not capitalized), or None if abbreviation
        didn't help or wasn't applicable.
    """
    if strategy != "first_word_only":
        return None
    if slot_id not in filled_slots:
        return None
    full_val = filled_slots[slot_id]
    first_word = full_val.split()[0] if full_val.split() else full_val
    if first_word == full_val:
        return None  # Single word — can't abbreviate further
    temp = dict(filled_slots)
    temp[slot_id] = first_word
    title = " ".join(text for _, text in temp.items())
    if len(title) <= MELI_MAX_TITLE_LENGTH:
        return title
    return None


def trim_for_mercado_libre(
    title_full: str,
    title_debug: dict[str, Any] | None = None,
    policy: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Derive a Meli-compliant title_platform from title_full.

    Args:
        title_full: The complete title from product-core
            (localized_texts.title_full.es-CL).
        title_debug: The title_debug dict from product-core, containing
            filled_slots and template. When provided, the trim preserves
            slot structure. When None, falls back to simple truncation.
        policy: Optional title_policy config from product type definition.
            Keys: slot_priority_asc (list[str]), protected_slots (list[str]),
            abbreviation_strategies (dict[str, str]).
            When None, uses built-in defaults.

    Returns:
        (title_platform, title_trim_trace) where title_platform is
        guaranteed <= 60 chars and title_trim_trace records what was
        dropped and why.
    """
    slot_priority_asc, protected_slots, abbrev_strategies = _resolve_policy(policy)
    original_length = len(title_full)

    # Simple case: already fits
    if original_length <= MELI_MAX_TITLE_LENGTH:
        return title_full, {
            "channel": "mercado-libre",
            "max_length": MELI_MAX_TITLE_LENGTH,
            "original_length": original_length,
            "dropped_slots": [],
            "strategy": "no-trim-needed",
        }

    # If title_debug has filled_slots, use slot-based trimming
    filled_slots: dict[str, str] | None = None
    if title_debug:
        es_cl = title_debug.get("es-CL", {})
        fs = es_cl.get("filled_slots")
        if fs and isinstance(fs, dict):
            filled_slots = dict(fs)

    if filled_slots:
        # Slot-based trim: drop lowest-priority slots first
        remaining = dict(filled_slots)

        for slot_id in slot_priority_asc:
            if slot_id not in remaining:
                continue
            if slot_id in protected_slots:
                continue

            # Try abbreviation (config-driven) before removal
            abbrev_strategy = abbrev_strategies.get(slot_id)
            if abbrev_strategy:
                abridged = _try_abbreviate_slot(remaining, slot_id, abbrev_strategy)
                if abridged is not None:
                    trimmed_title = _capitalize_meli_title(abridged)
                    dropped = [
                        sid for sid in filled_slots
                        if sid not in remaining
                    ]
                    return trimmed_title, {
                        "channel": "mercado-libre",
                        "max_length": MELI_MAX_TITLE_LENGTH,
                        "original_length": original_length,
                        "dropped_slots": dropped,
                        "strategy": "abbreviate-slot",
                    }

            del remaining[slot_id]
            title = " ".join(text for _, text in remaining.items())
            if len(title) <= MELI_MAX_TITLE_LENGTH:
                trimmed_title = _capitalize_meli_title(title)
                kept_set = set(remaining.keys())
                dropped = [
                    sid for sid in filled_slots
                    if sid not in kept_set and sid not in protected_slots
                ]
                return trimmed_title, {
                    "channel": "mercado-libre",
                    "max_length": MELI_MAX_TITLE_LENGTH,
                    "original_length": original_length,
                    "dropped_slots": dropped,
                    "strategy": "drop-low-priority",
                }

        # Fallback: last resort — P + T only
        fallback_parts = []
        for sid in slot_priority_asc:
            if sid in protected_slots and sid in remaining:
                fallback_parts.append(remaining[sid])
        fallback_title = " ".join(fallback_parts)
        fallback_title = _capitalize_meli_title(fallback_title)
        # Cap at 60
        if len(fallback_title) > MELI_MAX_TITLE_LENGTH:
            fallback_title = fallback_title[:MELI_MAX_TITLE_LENGTH].rsplit(" ", 1)[0]
        dropped = [sid for sid in filled_slots if sid not in protected_slots]
        return fallback_title, {
            "channel": "mercado-libre",
            "max_length": MELI_MAX_TITLE_LENGTH,
            "original_length": original_length,
            "dropped_slots": dropped,
            "strategy": "fallback-protected-only",
        }

    # No slot info — simple length truncation
    if len(title_full) > MELI_MAX_TITLE_LENGTH:
        truncated = title_full[:MELI_MAX_TITLE_LENGTH].rsplit(" ", 1)[0]
    else:
        truncated = title_full

    return truncated, {
        "channel": "mercado-libre",
        "max_length": MELI_MAX_TITLE_LENGTH,
        "original_length": original_length,
        "dropped_slots": [],
        "strategy": "truncate-char",
    }
