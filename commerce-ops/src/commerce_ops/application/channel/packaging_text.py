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
    """Validate explicit quantity claims without rewriting reviewed text."""
    for match in _OTHER_COUNT.finditer(value):
        if int(match.group(1)) != units:
            raise _label_error(field, "packaging_text_conflict",
                               "text states a different package quantity; update it before publishing")
    if _SINGLE_UNIT.search(value):
        raise _label_error(field, "packaging_text_conflict",
                           "text describes a single unit; update it before publishing a multi-unit package")
    return value


def packaging_title(value: str, units: int, *, max_length: int = 60) -> str:
    """Keep the seller's text; package wording is an optional UI suggestion."""
    title = _normalize_package_mentions(value, units, field="title")
    if len(title) > max_length:
        raise _label_error("title", "packaging_title_too_long",
                           f"title exceeds {max_length} characters; shorten the title")
    return title


def packaging_description(value: str, units: int, *, max_length: int) -> str:
    """Keep the seller's description without appending presentation copy."""
    text = _normalize_package_mentions(value, units, field="description")
    if len(text) > max_length:
        raise _label_error("description", "packaging_description_too_long",
                           "description exceeds the channel limit; shorten the description")
    return text
