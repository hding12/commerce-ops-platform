"""Legacy helper: build channel-input JSON from product-ingest run output.
Reads batch output directory, maps images to variant_keys, writes channel-input JSON.
"""

from __future__ import annotations
import json
from pathlib import Path

# ── Config ──
BATCH_OUTPUT = Path("workspace/runs/batch-20260517-210010/output")
OUTPUT_PATH = Path("workspace/channel-inputs/girls-briefs-flat.json")

VARIANT_NOTE = "★ Anota colores. Sin nota al azar."

# Pattern descriptions for 7 styles (from batch-20260517-210010)
STYLE_PATTERNS: dict[str, str] = {
    "style-1": "Estampado Cerezas y Estrella",
    "style-2": "Estampado Gatito Corazones",
    "style-3": "Estampado Gatito Lunares",
    "style-4": "Estampado Dragón Fruta",
    "style-5": "Estampado Gatito Flores",
    "style-6": "Estampado Gatito Lazo",
    "style-7": "Estampado Gatito Corazón",
}

# SIZE grid rows (from MLM-PANTIES domain)
SIZE_ROWS = ["2-4", "4-6", "6-8", "8-10"]


def build() -> dict:
    out_dir = BATCH_OUTPUT.resolve()
    if not out_dir.exists():
        raise FileNotFoundError(f"Batch output not found: {out_dir}")

    media_assets: list[dict] = []
    variant_keys: set[str] = set()
    asset_idx = 0

    for style_dir in sorted(out_dir.iterdir()):
        if not style_dir.is_dir() or not style_dir.name.startswith("style-"):
            continue
        sname = style_dir.name
        pattern = STYLE_PATTERNS.get(sname, sname)
        vk = f"{pattern} {VARIANT_NOTE}"
        variant_keys.add(vk)

        for color_dir in sorted(style_dir.iterdir()):
            if not color_dir.is_dir():
                continue

            # Hero image only per variant
            heroes = sorted(color_dir.glob("hero.*"))
            for h in heroes:
                asset_idx += 1
                media_assets.append({
                    "asset_key": f"img-{asset_idx}",
                    "source_path": str(h.resolve()),
                    "variant_key": vk,
                    "sub_role": "hero",
                })

    # Facts — use | as separator (not ,) since variant_keys contain commas
    all_colors_desc = " | ".join(
        f"{pat} {VARIANT_NOTE}"
        for pat in STYLE_PATTERNS.values()
    )

    channel_input = {
        "channel": "mercado-libre",
        "product_key": "girls-briefs-flat",
        "product_type": "girls_briefs",
        "localized_texts": {
            "title": {
                "zh-CN": "女童棉质平角内裤三件装",
                "es-CL": "Calzón Short Niña Algodón Pack de 3",
            },
            "short_description": {
                "zh-CN": "纯棉女童平角内裤，多种颜色可选。",
                "es-CL": "Pack de 3 calzones short niña de algodón, múltiples colores.",
            },
        },
        "facts": {
            "sale_format": "pack",
            "units_per_pack": 3,
            "main_material": "cotton",
            "brand": "Genérica",
            "model": "Calzón Short Niña",
            "season_usage": "autumn_winter",
            "size_scheme_hint": "m_to_xxl",
            "likely_product_form": "girls_briefs",
            "color": all_colors_desc,
            "pattern": "pattern",
        },
        "media_assets": media_assets,
        "variant_candidates": [
            {
                "dimension": "COLOR",
                "values": [{"id": k} for k in sorted(variant_keys)],
            },
            {
                "dimension": "SIZE",
                "values": [{"id": s} for s in SIZE_ROWS],
            },
        ],
        "channel_hints": {
            "category_path_hint": "calzones",
            "attributes": {
                "size_chart_grid_id": 5704083,
                "waist_circumference_unit": "cm",
                "hip_circumference_unit": "cm",
            },
        },
    }

    return channel_input


if __name__ == "__main__":
    result = build()
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    total_media = len(result["media_assets"])
    total_colors = len(result["variant_candidates"][0]["values"])
    total_styles = len(STYLE_PATTERNS)
    print(f"✅ Channel input: {OUTPUT_PATH}")
    print(f"   Styles: {total_styles}")
    print(f"   COLOR variants: {total_colors}")
    print(f"   Media assets: {total_media}")
