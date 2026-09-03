"""Local LLM client (LM Studio / qwen3-vl-4b-instruct).

Provides vision-based classification for product-ingest pipeline:
  - classify region types (hero/detail/description)
  - identify product colors
"""
from __future__ import annotations

import base64
import json
import sys
import urllib.request
from io import BytesIO
from pathlib import Path
from typing import Any

API = "http://127.0.0.1:1234/v1/chat/completions"
MODEL = "qwen3-vl-4b-instruct"
TIMEOUT = 300
MAX_PX = 512  # resize longest side to this before sending to LLM

# Color normalization: LLM may return variants; map to canonical
COLOR_NORM: dict[str, str] = {
    "rosado": "Rosa", "rosas": "Rosa", "rosa": "Rosa",
    "azul": "Azul", "rojo": "Rojo",
    "negro": "Negro", "blanco": "Blanco", "gris": "Gris",
    "verde": "Verde", "amarillo": "Amarillo", "naranja": "Naranja",
    "morado": "Morado", "celeste": "Celeste", "beige": "Beige",
    "marron": "Marrón", "marrón": "Marrón",
    "turquesa": "Turquesa",
}


def _resize(path: Path, max_px: int = MAX_PX) -> bytes:
    """Resize image so longest side ≤ max_px, return PNG bytes."""
    from PIL import Image
    img = Image.open(path).convert("RGB")
    w, h = img.size
    if max(w, h) > max_px:
        scale = max_px / max(w, h)
        img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _img_b64(path: Path) -> str:
    data = _resize(path)
    return base64.b64encode(data).decode()


def _call(prompt: str, img_path: Path, max_tokens: int = 30) -> str | None:
    """Send image + prompt to local VL model. Returns response text or None."""
    try:
        b64 = _img_b64(img_path)
    except Exception as e:
        print(f"  [llm] _img_b64 error ({img_path.name}): {e}", flush=True)
        return None

    payload: dict[str, Any] = {
        "model": MODEL,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ],
        }],
        "temperature": 0.1,
        "max_tokens": max_tokens,
    }
    req = urllib.request.Request(
        API, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            result = json.loads(resp.read().decode())
            text: str = result["choices"][0]["message"]["content"].strip()
            return text
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:200]
        print(f"  [llm] HTTP {e.code} ({img_path.name}): {body}", flush=True)
        return None
    except urllib.error.URLError as e:
        print(f"  [llm] URL error ({img_path.name}): {e.reason}", flush=True)
        return None
    except json.JSONDecodeError as e:
        print(f"  [llm] JSON decode error ({img_path.name}): {e}", flush=True)
        return None
    except Exception as e:
        print(f"  [llm] unexpected error ({img_path.name}): {type(e).__name__}: {e}", flush=True)
        return None


def classify_region(img_path: Path) -> str | None:
    """Returns 'hero', 'detail', 'description', or None on failure."""
    text = _call(
        "Reply with EXACTLY one word: 'hero' (main product photo), "
        "'detail' (product detail/close-up), or 'description' (text panel).",
        img_path, max_tokens=10,
    )
    if text:
        text = text.strip(".,!?;:").lower()
        if text in ("hero", "detail", "description"):
            return text
    return None


def identify_color(img_path: Path) -> str | None:
    """Returns canonical Spanish color name or None.

    Post-processes LLM result with HSV-based refinement:
      - Azul with low saturation → Celeste (light blue)
      - Blue-hued product mislabeled as Rosa → corrected to Azul
    """
    text = _call(
        "What color is this product? Reply with ONE Spanish color word: "
        "Rojo, Azul, Verde, Rosa, Negro, Blanco, Gris, Amarillo, "
        "Naranja, Morado, Celeste, Beige, Marrón, Turquesa. Just the word.",
        img_path, max_tokens=10,
    )
    if text:
        text = text.strip(".,!?;:\"").split()[0]
        llm_color = COLOR_NORM.get(text.lower(), text.capitalize())
        return _refine_color(img_path, llm_color)
    return None


def _hsv_stats(path: Path) -> tuple[float, float, float] | None:
    """Return (median_hue, median_saturation, median_value) for non-transparent pixels."""
    from PIL import Image
    import colorsys, statistics

    try:
        img = Image.open(path).convert("RGBA")
    except Exception:
        return None
    hues, sats, vals = [], [], []
    for r, g, b, a in img.getdata():
        if a < 128:
            continue
        h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
        hues.append(h * 360)
        sats.append(s)
        vals.append(v)
    if not hues:
        return None
    return (statistics.median(hues), statistics.median(sats), statistics.median(vals))


def _refine_color(path: Path, llm_color: str) -> str:
    """Use HSV statistics to catch clear LLM cross-color errors.

    Does NOT rename shades (e.g. Azul→Celeste) — that's handled by
    Stage 4's HSV clustering. Only fixes cases where LLM returned a
    completely wrong color (e.g. blue product labeled as Rojo or Rosa).
    """
    stats = _hsv_stats(path)
    if stats is None:
        return llm_color
    h_med, s_med, v_med = stats

    # Rosa → Azul: dominant hue in blue range (LLM mislabeled a blue product)
    if llm_color == "Rosa" and 180 < h_med < 260 and s_med > 0.3:
        return "Azul"

    # Rojo → Azul: LLM calls a blue product "Rojo"
    if llm_color == "Rojo" and 180 < h_med < 260 and s_med > 0.3:
        return "Azul"

    # Rojo → Rosa: hue in pink range
    if llm_color == "Rojo" and (h_med > 300 or h_med < 30):
        return "Rosa"

    return llm_color


def describe_pattern(img_path: Path) -> str | None:
    """Returns a short Spanish description of the product's pattern/design.
    
    Free-form output, 2-4 words. Examples:
      'Estampado Gatito', 'Estampado Dinosaurio', 'Rayas Azules',
      'Liso', 'Dibujos Personajes', 'Flores Rosadas'
    Returns None on failure.
    """
    text = _call(
        "Describe this product's pattern in 2-4 Spanish words. "
        "Focus on the main motif: what animal, character, or design it shows. "
        "Be specific — say 'Gatito' not just 'animal'. "
        "If plain/solid color, say 'Liso'. Reply with ONLY the description.",
        img_path, max_tokens=20,
    )
    if text:
        return text.strip(".,!?;:\"'").strip()
    return None
