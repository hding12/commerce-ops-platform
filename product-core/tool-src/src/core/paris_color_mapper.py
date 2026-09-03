from __future__ import annotations

import json
import logging
from typing import Any

from core.paris_color_registry import _strip_bracket_suffix


logger = logging.getLogger(__name__)


def coarse_filter_candidates(
    color_label: str,
    analysis: dict[str, Any],
    registry: dict[str, Any],
    max_candidates: int = 15,
) -> list[dict[str, Any]]:
    """Filter Paris color options to a manageable candidate set for LLM.

    Strategy:
    1. Extract color family from text label (primary)
    2. Extract color family from dominant palette colors (secondary)
    3. Return options matching either family

    Args:
        color_label: The product's color label (e.g. "azul", "rosado pastel")
        analysis: Color analysis result from analysis engine
        registry: Normalized Paris color options registry
        max_candidates: Maximum number of candidates to return (default 15)

    Returns:
        List of registry option dicts matching the inferred color family
    """
    options = registry.get("options", [])
    if not options:
        return []

    # Build family→token reverse lookup
    family_tokens: dict[str, set[str]] = {}
    for opt in options:
        family = opt.get("family", "other")
        if family not in family_tokens:
            family_tokens[family] = set()
        for token in opt.get("normalized_tokens", []):
            family_tokens[family].add(token)

    # Infer family from text label
    label_lower = color_label.lower()
    label_tokens = set(_strip_bracket_suffix(label_lower).split())

    text_families: set[str] = set()
    for family, tokens in family_tokens.items():
        if label_tokens & tokens:
            text_families.add(family)

    # Infer family from palette
    palette_families: set[str] = set()
    for color in analysis.get("foreground_palette", []):
        name_lower = color.get("name", "").lower()
        for family, tokens in family_tokens.items():
            if name_lower in tokens:
                palette_families.add(family)

    # Combine: text match first, palette match second
    primary_families = text_families or palette_families

    if not primary_families:
        # Fall back to most likely family based on HSV
        hsv = analysis.get("hsv_summary", {})
        hue = hsv.get("dominant_hue", 0)
        primary_families = _hue_to_family(hue)

    # Filter options
    candidates: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for opt in options:
        oid = opt.get("option_id", "")
        if oid in seen_ids:
            continue
        if opt.get("family") in primary_families:
            candidates.append(opt)
            seen_ids.add(oid)

    # Limit
    return candidates[:max_candidates]


def _hue_to_family(hue: float) -> set[str]:
    """Map dominant hue to color family. Fallback when text/palette doesn't match."""
    if hue < 30 or hue >= 330:
        return {"red", "pink"}
    elif hue < 60:
        return {"orange", "yellow"}
    elif hue < 90:
        return {"yellow", "green"}
    elif hue < 150:
        return {"green"}
    elif hue < 210:
        return {"blue", "green"}
    elif hue < 270:
        return {"blue", "purple"}
    elif hue < 330:
        return {"purple", "pink"}
    return {"red"}


def choose_paris_color_with_llm(
    product_type: str,
    style_label: str,
    color_label: str,
    analysis: dict[str, Any],
    candidates: list[dict[str, Any]],
    client: Any = None,
) -> dict[str, Any]:
    """Choose the best Paris color option from candidates.

    Uses LLM if client is provided, otherwise falls back to deterministic
    best-candidate selection.

    Args:
        product_type: Product type key
        style_label: Style label
        color_label: Product's color label
        analysis: Color analysis result
        candidates: Pre-filtered candidate options
        client: Optional LLM client (must have chat_json method)

    Returns:
        dict with keys: selected, candidates, confidence, reason, status
    """
    if not candidates:
        return {
            "selected": None,
            "candidates": [],
            "confidence": 0.0,
            "reason": "no_candidates_available",
            "status": "unmapped",
        }

    if client is not None:
        try:
            return _llm_decide(
                product_type, style_label, color_label,
                analysis, candidates, client,
            )
        except Exception as exc:
            logger.warning("LLM decision failed, falling back: %s", exc)

    # Deterministic fallback: score candidates by text match + palette match
    return _deterministic_decision(color_label, analysis, candidates)


def _llm_decide(
    product_type: str,
    style_label: str,
    color_label: str,
    analysis: dict[str, Any],
    candidates: list[dict[str, Any]],
    client: Any,
) -> dict[str, Any]:
    """Use LLM to select the best candidate."""
    candidate_lines = []
    for i, c in enumerate(candidates):
        label = c.get("label", "")
        oid = c.get("option_id", "")
        family = c.get("family", "")
        shade = c.get("shade", "")
        candidate_lines.append(f"  [{i}] id={oid} label={label} family={family} shade={shade}")

    prompt_lines = [
        "你是一个Paris颜色映射助手。请从候选颜色中选择最匹配的商品颜色。",
        f"商品类型: {product_type}",
        f"款式名称: {style_label}",
        f"商品颜色标签: {color_label}",
        f"背景白色占比: {analysis.get('background_white_pct', 0)}%",
        f"主色调HSV: {analysis.get('hsv_summary', {})}",
        "前景主色占比:",
    ]
    for c in analysis.get("foreground_palette", []):
        prompt_lines.append(f"  {c['name']}: {c['pct']}%")

    prompt_lines.append("\n候选颜色:")
    prompt_lines.extend(candidate_lines)

    prompt_lines.append(
        "\n请输出严格JSON格式，不要解释:\n"
        '{\n'
        '  "selected_option_id": "...",\n'
        '  "confidence": 0.88,\n'
        '  "reason": "...",\n'
        '  "candidate_scores": [{"option_id": "...", "score": 0.88}]\n'
        '}'
    )

    prompt = "\n".join(prompt_lines)

    result = client.chat_json(
        messages=[
            {"role": "system", "content": "你是一个颜色映射助手，只输出严格JSON。"},
            {"role": "user", "content": prompt},
        ],
    )

    selected_id = result.get("selected_option_id", "")
    confidence = result.get("confidence", 0.0)
    reason = result.get("reason", "llm_decision")
    candidate_scores = result.get("candidate_scores", [])

    # Find selected option
    selected = None
    for c in candidates:
        if c["option_id"] == selected_id:
            selected = {
                "option_id": c["option_id"],
                "label": c["label"],
            }
            break

    # Build scored candidates
    scored_candidates = []
    for cs in candidate_scores:
        for c in candidates:
            if c["option_id"] == cs.get("option_id"):
                scored_candidates.append({
                    "option_id": c["option_id"],
                    "label": c["label"],
                    "score": cs.get("score", 0.0),
                })

    if not scored_candidates:
        # Fall back to all candidates with default scores
        scored_candidates = [
            {"option_id": c["option_id"], "label": c["label"], "score": 0.0}
            for c in candidates
        ]

    status = _determine_status(confidence)

    return {
        "selected": selected or {"option_id": candidates[0]["option_id"],
                                  "label": candidates[0]["label"]},
        "candidates": scored_candidates,
        "confidence": confidence,
        "reason": reason,
        "status": status,
    }


def _deterministic_decision(
    color_label: str,
    analysis: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    """Deterministic fallback: score candidates by label and palette match."""
    label_lower = color_label.lower()
    label_tokens = set(_strip_bracket_suffix(label_lower).split())

    # Palette tokens
    palette_names = {c.get("name", "").lower() for c in analysis.get("foreground_palette", [])}

    scored: list[tuple[float, dict[str, Any], str]] = []

    for c in candidates:
        score = 0.0
        c_tokens = set(c.get("normalized_tokens", []))
        label = c.get("label", "")

        # Text token overlap
        overlap = label_tokens & c_tokens
        score += len(overlap) * 0.3

        # Palette name overlap (check if any palette name is in candidate tokens)
        palette_overlap = palette_names & c_tokens
        score += len(palette_overlap) * 0.2

        # Shade match bonus
        shade = c.get("shade", "base")
        if shade != "base":
            score += 0.1

        scored.append((score, c, label))

    scored.sort(key=lambda x: -x[0])

    if not scored:
        return {
            "selected": None,
            "candidates": [],
            "confidence": 0.0,
            "reason": "no_candidates",
            "status": "unmapped",
        }

    best_score = scored[0][0]
    best_option = scored[0][1]

    # Check closeness: if second best is within 0.1, low confidence
    second_best_score = scored[1][0] if len(scored) > 1 else -1
    is_close = (best_score - second_best_score) < 0.15

    # Normalize confidence to 0-1 range
    max_possible = max(len(label_tokens) * 0.3 + 0.2, 0.5)
    confidence = min(best_score / max_possible, 0.95) if max_possible > 0 else 0.5

    if is_close and confidence < 0.7:
        confidence = max(confidence, 0.3)

    reason_parts = []
    if best_score > 0:
        reason_parts.append("text_label_match")
    if analysis.get("foreground_palette"):
        reason_parts.append("palette_match")
    reason = "+".join(reason_parts) if reason_parts else "deterministic_fallback"

    status = _determine_status(confidence, is_close)

    scored_candidates = [
        {"option_id": c["option_id"], "label": c["label"],
         "score": round(s / max(1, max_possible), 2)}
        for s, c, _ in scored
    ]

    return {
        "selected": {
            "option_id": best_option["option_id"],
            "label": best_option["label"],
        },
        "candidates": scored_candidates,
        "confidence": round(confidence, 2),
        "reason": reason,
        "status": status,
    }


def _determine_status(confidence: float, is_close: bool = False) -> str:
    """Determine mapping status from confidence level."""
    if confidence >= 0.8:
        return "mapped"
    elif confidence >= 0.7 and not is_close:
        return "mapped"
    elif confidence >= 0.3:
        return "needs_review"
    else:
        return "unmapped"


def paris_color_mapping_for_node(
    product: dict[str, Any],
    style_key: str,
    color_key: str,
    color_label: str,
    registry: dict[str, Any],
    product_root: Path | None = None,
) -> dict[str, Any] | None:
    """Full pipeline: analyze media -> coarse filter -> choose -> package result."""
    from core.color_analysis_engine import analyze_color_node_assets
    from datetime import datetime
    from pathlib import Path

    media_assets = product.get("media_assets", [])
    style_assets = [a for a in media_assets
                    if a.get("style_key") == style_key and a.get("color_key") == color_key]
    if not style_assets:
        return None

    hero_paths: list[Path] = []
    detail_paths: list[Path] = []
    for a in style_assets:
        sp = a.get("source_path", "")
        if not sp:
            continue
        if a.get("sub_role") == "hero" and a.get("asset_scope") in ("size", "color"):
            hero_paths.append(Path(sp).resolve())
        elif a.get("sub_role") == "detail" and a.get("asset_scope") in ("size", "color"):
            detail_paths.append(Path(sp).resolve())

    if not hero_paths:
        return None

    try:
        analysis = analyze_color_node_assets(hero_paths, detail_paths)
    except Exception:
        return None

    candidates = coarse_filter_candidates(color_label, analysis, registry)
    if not candidates:
        return {
            "status": "unmapped", "selected": None, "confidence": 0.0,
            "reason": "no_candidates_found", "candidates": [],
            "analysis": analysis,
            "inference": {"engine": "deterministic", "model": "rule-based", "inferred_at": "now"},
        }

    try:
        from runtime.llm_client import LMStudioClient
        client = LMStudioClient()
        decision = choose_paris_color_with_llm(
            product.get("product_type", ""), "",
            color_label, analysis, candidates, client=client,
        )
    except Exception:
        decision = _deterministic_decision(color_label, analysis, candidates)

    selected_id = decision.get("selected", {}).get("option_id")
    selected = next((c for c in candidates if c.get("option_id") == selected_id), None)
    if not selected and candidates:
        selected = candidates[0]
        selected_id = selected.get("option_id")

    confidence = decision.get("confidence", 0.5)
    is_close = (len(candidates) > 1 and
                abs(candidates[0].get("score", 0) - candidates[1].get("score", 0)) < 0.1)

    return {
        "status": _determine_status(confidence, is_close),
        "selected": {"option_id": selected_id, "label": selected.get("label", "")} if selected else None,
        "confidence": confidence,
        "reason": decision.get("reason", "rule_based_match"),
        "candidates": [{"option_id": c["option_id"], "label": c["label"], "score": c.get("score", 0)}
                       for c in candidates[:5]],
        "analysis": analysis,
        "inference": {
            "engine": "deterministic", "model": "rule-based",
            "inferred_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        },
    }
