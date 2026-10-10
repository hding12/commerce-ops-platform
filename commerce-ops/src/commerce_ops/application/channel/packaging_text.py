"""Deterministic buyer-facing labels for selected sales packages."""

from __future__ import annotations

import re

from commerce_ops.application.contracts.errors import InvalidStateError

_CANONICAL = re.compile(r"\bPack\s+de\s+(\d+)\s+unidades\b", re.IGNORECASE)
_OTHER_COUNT = re.compile(
    r"\b(?:pack|paquete|set)\s*(?:de\s*)?(\d+)\s*(?:unidades?|piezas?|uds?)\b",
    re.IGNORECASE,
)
_SINGLE_UNIT = re.compile(
    r"\b(?:unidad\s+su[eé]lta|una\s+sola\s+unidad|unidad\s+individual|"
    r"producto\s+individual|venta\s+unitaria|pieza\s+individual)\b",
    re.IGNORECASE,
)


def has_packaging_label(value: str) -> bool:
    """Whether text still claims an explicit multi-unit package presentation."""
    return _CANONICAL.search(value) is not None


def _label_error(field: str, reason: str, message: str) -> InvalidStateError:
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _normalize_package_mentions(value: str, units: int, *, field: str) -> str:
    expected = f"Pack de {units} unidades"

    def canonical(match: re.Match[str]) -> str:
        return expected

    normalized = _CANONICAL.sub(canonical, value)

    def normalize_other(match: re.Match[str]) -> str:
        if int(match.group(1)) != units:
            raise _label_error(
                field, "packaging_text_conflict",
                "text states a different package quantity; update it before publishing",
            )
        return expected

    normalized = _OTHER_COUNT.sub(normalize_other, normalized)
    if _SINGLE_UNIT.search(normalized):
        raise _label_error(
            field, "packaging_text_conflict",
            "text describes a single unit; update it before publishing a multi-unit package",
        )
    return normalized


def packaging_title(value: str, units: int, *, max_length: int = 60) -> str:
    """Append/repair the canonical package marker without truncating product facts."""
    title = _normalize_package_mentions(value, units, field="title").strip()
    marker = f"Pack de {units} unidades"
    if marker not in title:
        title = f"{title} | {marker}" if title else marker
    if len(title) > max_length:
        required = len(f" | {marker}")
        available = max_length - required
        raise _label_error(
            "title", "packaging_title_too_long",
            f"the package label needs {required} characters; shorten the title to at most {available} characters",
        )
    return title


def packaging_description(value: str, units: int, *, max_length: int) -> str:
    """Add a plain-text presentation line, correcting only the canonical marker."""
    text = _normalize_package_mentions(value, units, field="description").strip()
    marker = f"Presentación: Pack de {units} unidades."
    if f"Pack de {units} unidades" in text:
        return text
    result = f"{text}\n\n{marker}" if text else marker
    if len(result) > max_length:
        raise _label_error(
            "description", "packaging_description_too_long",
            "the package presentation label exceeds the channel description limit; shorten the description",
        )
    return result
