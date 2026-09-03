from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any


_PARIS_ATTRIBUTE_ID = "705bb298-6558-425c-9a4c-3e1b65c73060"

# Shade inference helpers
_SHADE_KEYWORDS: dict[str, list[str]] = {
    "light": ["claro", "pastel", "brillante", "fluor", "perla"],
    "dark": ["oscuro", "marino", "intenso", "fuerte", "mate"],
    "medium": ["natural", "metalico", "espejado", "degradado"],
}

_FAMILY_KEYWORDS: dict[str, list[str]] = {
    "black": ["negro", "ebano", "obsidiana", "carbon"],
    "blue": ["azul", "celeste", "turquesa", "calipso"],
    "brown": ["cafe", "marron", "canela", "caramelo", "cognac", "nogal", "miel", "havana", "camel"],
    "gold": ["dorado", "oro", "gold", "bronce", "cobre"],
    "gray": ["gris", "ceniza", "grafito", "marengo", "perla", "plateado", "plata", "niquel"],
    "green": ["verde", "olivo", "menta", "pistacho", "esmeralda", "militar"],
    "orange": ["naranjo", "naranja", "salmon", "damasco"],
    "pink": ["rosado", "rosa", "fucsia", "coral", "nude", "palo rosa", "rose"],
    "purple": ["morado", "purpura", "lavanda", "lila", "malva", "uva", "berenjena", "magenta"],
    "red": ["rojo", "carmesi", "granate", "guinda", "burdeo", "ladrillo", "caoba", "terracota"],
    "white": ["blanco", "marfil", "crema", "beige", "champana", "lino", "natural"],
    "yellow": ["amarillo", "mostaza"],
}


def _strip_bracket_suffix(label: str) -> str:
    """Remove trailing [ number ] suffix like 'Azul [ 400 ]' -> 'Azul'."""
    return re.sub(r"\s*\[\s*\d+\s*\]\s*$", "", label).strip()


def _label_to_tokens(label: str) -> list[str]:
    """Split label into lowercased tokens, stripping bracket suffix first."""
    cleaned = _strip_bracket_suffix(label)
    cleaned = re.sub(r"[/,]", " ", cleaned)
    return [t.lower() for t in cleaned.split() if t.strip()]


def _infer_family(tokens: list[str], alias_rules: dict[str, list[str]]) -> str:
    """Infer color family from tokens using alias rules."""
    # Build reverse lookup: token -> family
    token_to_family: dict[str, str] = {}
    for family, keywords in _FAMILY_KEYWORDS.items():
        for kw in keywords:
            token_to_family[kw] = family

    for token in tokens:
        if token in token_to_family:
            return token_to_family[token]
    # Also check alias_rules
    for family, aliases in alias_rules.items():
        for token in tokens:
            if token in [a.lower() for a in aliases]:
                return family
    return "other"


def _infer_shade(tokens: list[str]) -> str:
    """Infer shade from tokens."""
    for shade, keywords in _SHADE_KEYWORDS.items():
        for token in tokens:
            if token in keywords:
                return shade
    return "base"


def _infer_aliases(tokens: list[str], alias_rules: dict[str, list[str]]) -> list[str]:
    """Find aliases that match the tokens."""
    result: list[str] = []
    family = _infer_family(tokens, alias_rules)
    if family in alias_rules:
        for alias in alias_rules[family]:
            if alias not in tokens:
                result.append(alias)
    return result[:5]


def load_raw_paris_color_snapshot(path: Path) -> list[dict[str, Any]]:
    """Load the raw Paris color options snapshot from a JSON file.

    Supports both {results: [...]} and direct array formats.
    Returns list of dicts with keys 'option_id' and 'label'.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and "results" in data:
        items = data["results"]
    elif isinstance(data, list):
        items = data
    else:
        raise ValueError(f"Unsupported snapshot format at {path}")

    result: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        result.append({
            "option_id": str(item.get("id", "")),
            "label": str(item.get("name", "")),
        })
    return result


def normalize_paris_color_options(
    raw_options: list[dict[str, Any]],
    alias_rules: dict[str, list[str]],
) -> dict[str, Any]:
    """Normalize raw Paris color options into a structured registry.

    Args:
        raw_options: List of dicts with 'option_id' and 'label'.
        alias_rules: Dict mapping family names to lists of alias tokens.

    Returns:
        Registry dict with structure:
        {
            "attribute_id": "...",
            "options": [
                {
                    "option_id": "...",
                    "label": "...",
                    "normalized_tokens": [...],
                    "family": "...",
                    "shade": "...",
                    "aliases": [...],
                }
            ]
        }
    """
    options: list[dict[str, Any]] = []
    for raw in raw_options:
        label = raw.get("label", "")
        tokens = _label_to_tokens(label)
        family = _infer_family(tokens, alias_rules)
        shade = _infer_shade(tokens)
        aliases = _infer_aliases(tokens, alias_rules)

        options.append({
            "option_id": raw.get("option_id", ""),
            "label": label,
            "normalized_tokens": tokens,
            "family": family,
            "shade": shade,
            "aliases": aliases,
        })

    return {
        "attribute_id": _PARIS_ATTRIBUTE_ID,
        "options": options,
    }


def export_registry_json(registry: dict[str, Any]) -> dict[str, Any]:
    """Export registry to a JSON-serializable dict with metadata."""
    return {
        "attribute_id": registry["attribute_id"],
        "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "option_count": len(registry["options"]),
        "options": registry["options"],
    }


def export_registry_csv(registry: dict[str, Any]) -> str:
    """Export registry to CSV text."""
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["option_id", "label", "family", "shade", "normalized_tokens", "aliases"])
    for opt in registry["options"]:
        writer.writerow([
            opt["option_id"],
            opt["label"],
            opt["family"],
            opt["shade"],
            " ".join(opt["normalized_tokens"]),
            ";".join(opt["aliases"]),
        ])
    return output.getvalue()


def compute_snapshot_hash(path: Path) -> str:
    """Compute SHA1 hash of snapshot file: sha1(path:mtime:size)."""
    stat = path.stat()
    raw = f"{path}:{stat.st_mtime_ns}:{stat.st_size}"
    return f"sha1:{hashlib.sha1(raw.encode()).hexdigest()}"
