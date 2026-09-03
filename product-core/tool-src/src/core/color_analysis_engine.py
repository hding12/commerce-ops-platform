from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

from PIL import Image


logger = logging.getLogger(__name__)

# Color name mapping for quantized RGB values (approximate)
_RGB_COLOR_NAMES: dict[tuple[int, int, int], str] = {
    (255, 255, 255): "Blanco",
    (0, 0, 0): "Negro",
    (255, 0, 0): "Rojo",
    (0, 255, 0): "Verde",
    (0, 0, 255): "Azul",
    (255, 255, 0): "Amarillo",
    (255, 192, 203): "Rosado",
    (128, 0, 0): "Granate",
    (128, 128, 128): "Gris",
    (192, 192, 192): "Plateado",
    (128, 0, 128): "Morado",
    (255, 165, 0): "Naranjo",
    (165, 42, 42): "Café",
    (0, 128, 128): "Turquesa",
    (0, 255, 255): "Cian",
    (255, 105, 180): "Rosado",
    (173, 216, 230): "Celeste",
    (240, 230, 140): "Beige",
    (255, 228, 196): "Beige",
    (245, 245, 220): "Beige",
    (255, 250, 240): "Blanco",
    (250, 235, 215): "Beige",
    (245, 222, 179): "Beige",
}


def _quantize_color(r: int, g: int, b: int) -> tuple[int, int, int]:
    """Quantize RGB to the nearest named color."""
    best = (128, 128, 128)
    best_dist = float("inf")
    for color in _RGB_COLOR_NAMES:
        dr = r - color[0]
        dg = g - color[1]
        db = b - color[2]
        dist = dr * dr + dg * dg + db * db
        if dist < best_dist:
            best_dist = dist
            best = color
    return best


def _rgb_to_name(r: int, g: int, b: int) -> str:
    """Get approximate color name for an RGB value."""
    quantized = _quantize_color(r, g, b)
    return _RGB_COLOR_NAMES.get(quantized, "Otro")


def _is_white_or_near(r: int, g: int, b: int, threshold: int = 230) -> bool:
    """Check if a pixel is white or near-white."""
    return r > threshold and g > threshold and b > threshold


def _rgb_to_hsv(r: int, g: int, b: int) -> tuple[float, float, float]:
    """Convert RGB to HSV values (hue 0-360, saturation 0-100, value 0-255)."""
    r_norm = r / 255.0
    g_norm = g / 255.0
    b_norm = b / 255.0
    max_c = max(r_norm, g_norm, b_norm)
    min_c = min(r_norm, g_norm, b_norm)
    delta = max_c - min_c

    # Value
    v = max_c * 255.0

    # Saturation
    if max_c == 0:
        s = 0.0
    else:
        s = (delta / max_c) * 100.0

    # Hue
    if delta == 0:
        h = 0.0
    elif max_c == r_norm:
        h = 60.0 * (((g_norm - b_norm) / delta) % 6)
    elif max_c == g_norm:
        h = 60.0 * (((b_norm - r_norm) / delta) + 2)
    else:
        h = 60.0 * (((r_norm - g_norm) / delta) + 4)

    if h < 0:
        h += 360.0

    return (h, s, v)


def analyze_image_palette(path: Path, n_colors: int = 8) -> dict[str, Any]:
    """Analyze a single image and return structured color signals.

    Returns:
        dict with keys:
        - quantized_palette: list of {name, pct}
        - foreground_palette: list of {name, pct} (non-white pixels only)
        - background_white_pct: percentage of white-ish pixels
        - hsv_summary: {dominant_hue, mean_saturation, mean_value}
    """
    img = Image.open(str(path)).convert("RGB")
    pixels = list(img.getdata())
    total = len(pixels)

    if total == 0:
        return {
            "quantized_palette": [],
            "foreground_palette": [],
            "background_white_pct": 0.0,
            "hsv_summary": {"dominant_hue": 0.0, "mean_saturation": 0.0, "mean_value": 0.0},
        }

    # Count quantized colors
    color_counts: dict[tuple[int, int, int], int] = {}
    white_count = 0
    h_sum = 0.0
    s_sum = 0.0
    v_sum = 0.0
    h_count = 0

    for r, g, b in pixels:
        quantized = _quantize_color(r, g, b)
        color_counts[quantized] = color_counts.get(quantized, 0) + 1
        if _is_white_or_near(r, g, b):
            white_count += 1

        h, s, v = _rgb_to_hsv(r, g, b)
        h_sum += h
        s_sum += s
        v_sum += v
        h_count += 1

    # Build quantized palette
    sorted_colors = sorted(color_counts.items(), key=lambda x: -x[1])
    quantized_palette: list[dict[str, Any]] = []
    for color, count in sorted_colors[:n_colors]:
        name = _RGB_COLOR_NAMES.get(color, "Otro")
        quantized_palette.append({
            "name": name,
            "pct": round(count / total * 100, 1),
        })

    # Foreground palette (exclude white-ish pixels)
    fg_counts: dict[str, int] = {}
    for r, g, b in pixels:
        if not _is_white_or_near(r, g, b):
            name = _rgb_to_name(r, g, b)
            fg_counts[name] = fg_counts.get(name, 0) + 1

    total_fg = sum(fg_counts.values())
    foreground_palette: list[dict[str, Any]] = []
    if total_fg > 0:
        sorted_fg = sorted(fg_counts.items(), key=lambda x: -x[1])
        for name, count in sorted_fg[:n_colors]:
            foreground_palette.append({
                "name": name,
                "pct": round(count / total_fg * 100, 1),
            })

    # White percentage
    background_white_pct = round(white_count / total * 100, 1)

    # HSV summary
    hsv_summary = {
        "dominant_hue": round(h_sum / h_count, 1) if h_count > 0 else 0.0,
        "mean_saturation": round(s_sum / h_count, 1) if h_count > 0 else 0.0,
        "mean_value": round(v_sum / h_count, 1) if h_count > 0 else 0.0,
    }

    return {
        "quantized_palette": quantized_palette,
        "foreground_palette": foreground_palette,
        "background_white_pct": background_white_pct,
        "hsv_summary": hsv_summary,
    }


def compute_media_revision(hero_paths: list[Path], detail_paths: list[Path]) -> str:
    """Compute a deterministic revision hash for a set of media files.

    Uses: sha1(path:mtime_ns:size) per file, then sha1 of concatenation.
    """
    hashes: list[str] = []
    for p in hero_paths + detail_paths:
        if p.exists():
            stat = p.stat()
            raw = f"{p.resolve()}:{stat.st_mtime_ns}:{stat.st_size}"
            h = hashlib.sha1(raw.encode()).hexdigest()
            hashes.append(h)
    combined = "".join(hashes)
    return f"sha1:{hashlib.sha1(combined.encode()).hexdigest()}"


def aggregate_color_signals(
    signals: list[dict[str, Any]],
    hero_weight: float = 0.7,
    detail_weight: float = 0.3,
    white_reduction_threshold: float = 50.0,
) -> dict[str, Any]:
    """Aggregate multiple image analysis signals with weighted merging.

    If any hero signal has background_white_pct > white_reduction_threshold,
    hero weight is reduced proportionally.

    Args:
        signals: List of analysis results from analyze_image_palette.
        hero_weight: Base weight for hero images (first N signals).
        detail_weight: Total weight for detail images.
        white_reduction_threshold: Above this white pct, hero weight is reduced.
    """
    if not signals:
        return {
            "background_white_pct": 0.0,
            "dominant_colors": [],
            "foreground_palette": [],
            "hsv_summary": {"dominant_hue": 0.0, "mean_saturation": 0.0, "mean_value": 0.0},
            "hero_assets_used": [],
            "detail_assets_used": [],
        }

    # For now, treat first signal as hero, rest as detail
    # In practice, the caller should label hero vs detail
    hero_signals = [signals[0]] if signals else []
    detail_signals = signals[1:] if len(signals) > 1 else []

    # Adjust hero weight if background is very white
    effective_hero_weight = hero_weight
    for s in hero_signals:
        white_pct = s.get("background_white_pct", 0)
        if white_pct > white_reduction_threshold:
            reduction = min(0.5, (white_pct - white_reduction_threshold) / 100.0)
            effective_hero_weight = hero_weight * (1.0 - reduction)
            break

    # Weighted average of dominant colors
    all_colors: dict[str, float] = {}
    for s in hero_signals:
        weight = effective_hero_weight / max(len(hero_signals), 1)
        for c in s.get("foreground_palette", []):
            all_colors[c["name"]] = all_colors.get(c["name"], 0) + c["pct"] * weight

    for s in detail_signals:
        w = detail_weight / max(len(detail_signals), 1)
        for c in s.get("foreground_palette", []):
            all_colors[c["name"]] = all_colors.get(c["name"], 0) + c["pct"] * w

    sorted_colors = sorted(all_colors.items(), key=lambda x: -x[1])
    dominant_colors = [{"name": name, "pct": round(pct, 1)} for name, pct in sorted_colors[:5]]

    # Weighted average background white
    total_weight = 0.0
    bg_sum = 0.0
    for s in hero_signals:
        w = effective_hero_weight / max(len(hero_signals), 1)
        bg_sum += s.get("background_white_pct", 0) * w
        total_weight += w
    for s in detail_signals:
        w = detail_weight / max(len(detail_signals), 1)
        bg_sum += s.get("background_white_pct", 0) * w
        total_weight += w
    avg_bg = round(bg_sum / total_weight, 1) if total_weight > 0 else 0.0

    # Weighted average HSV
    h_sum = 0.0
    s_sum = 0.0
    v_sum = 0.0
    for s in hero_signals:
        hsv = s.get("hsv_summary", {})
        w = effective_hero_weight / max(len(hero_signals), 1)
        h_sum += hsv.get("dominant_hue", 0) * w
        s_sum += hsv.get("mean_saturation", 0) * w
        v_sum += hsv.get("mean_value", 0) * w
    for s in detail_signals:
        hsv = s.get("hsv_summary", {})
        w = detail_weight / max(len(detail_signals), 1)
        h_sum += hsv.get("dominant_hue", 0) * w
        s_sum += hsv.get("mean_saturation", 0) * w
        v_sum += hsv.get("mean_value", 0) * w

    # Foreground palette from aggregated dominant
    foreground_palette = [{"name": name, "pct": round(pct, 1)}
                          for name, pct in sorted_colors[:5]]

    hero_assets_used = [f"hero-{i}" for i in range(len(hero_signals))]
    detail_assets_used = [f"detail-{i}" for i in range(len(detail_signals))]

    return {
        "background_white_pct": avg_bg,
        "dominant_colors": dominant_colors,
        "foreground_palette": foreground_palette,
        "hsv_summary": {
            "dominant_hue": round(h_sum, 1),
            "mean_saturation": round(s_sum, 1),
            "mean_value": round(v_sum, 1),
        },
        "hero_assets_used": hero_assets_used,
        "detail_assets_used": detail_assets_used,
    }


def analyze_color_node_assets(
    hero_paths: list[Path],
    detail_paths: list[Path],
    hero_weight: float = 0.7,
    detail_weight: float = 0.3,
) -> dict[str, Any]:
    """Run full color analysis for a style->color node.

    Analyzes hero images (weighted heavily) and detail images,
    computes media_revision, and returns structured result.
    """
    signals: list[dict[str, Any]] = []

    for p in hero_paths:
        if p.exists():
            signals.append(analyze_image_palette(p))

    for p in detail_paths:
        if p.exists():
            signals.append(analyze_image_palette(p))

    if not signals:
        return {
            "background_white_pct": 0.0,
            "dominant_colors": [],
            "foreground_palette": [],
            "hsv_summary": {"dominant_hue": 0.0, "mean_saturation": 0.0, "mean_value": 0.0},
            "hero_assets_used": [],
            "detail_assets_used": [],
            "media_revision": "sha1:empty",
        }

    # Segregate hero (first len(hero_paths)) and detail
    hero_signals = signals[:len(hero_paths)]
    detail_signals = signals[len(hero_paths):]

    aggregated = aggregate_color_signals(
        signals,
        hero_weight=hero_weight,
        detail_weight=detail_weight,
    )

    aggregated["media_revision"] = compute_media_revision(hero_paths, detail_paths)
    aggregated["hero_assets_used"] = [str(p) for p in hero_paths if p.exists()]
    aggregated["detail_assets_used"] = [str(p) for p in detail_paths if p.exists()]

    return aggregated
