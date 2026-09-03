"""Legacy helper: build channel-input JSON for pijamas-mujer-polar from run output."""
from __future__ import annotations
import json
from pathlib import Path

# ── Config ──
BATCH_OUTPUT = Path("workspace/runs/batch-20260518-113821/output")
OUTPUT_PATH = Path("workspace/channel-inputs/pijamas-mujer-polar.json")

def build() -> dict:
    out_dir = BATCH_OUTPUT.resolve()
    if not out_dir.exists():
        raise FileNotFoundError(f"Batch output not found: {out_dir}")

    media_assets: list[dict] = []
    asset_idx = 0
    color_values: list[dict] = []

    for style_dir in sorted(out_dir.iterdir()):
        if not style_dir.is_dir() or not style_dir.name.startswith("style-"):
            continue

        for color_dir in sorted(style_dir.iterdir()):
            if not color_dir.is_dir():
                continue

            color_name = color_dir.name  # Azul, Rosa, etc.
            # Use color name as id (matched against Meli color_lookup in publish_create)
            color_values.append({"id": color_name})

            # All PNGs in this color dir
            for img in sorted(color_dir.glob("*.png")):
                asset_idx += 1
                # First image = hero, rest = detail
                role = "hero" if img.stem == "hero" else "detail"
                media_assets.append({
                    "asset_key": f"img-{asset_idx}",
                    "source_path": str(img.resolve()),
                    "variant_key": color_name,
                    "sub_role": role,
                })

    # All colors in one string for facts.color
    visible_colors = ", ".join(sorted(
        cname for cname in ("Azul", "Rosa", "Morado", "Gris", "Beige")
    ))

    channel_input = {
        "channel": "mercado-libre",
        "product_key": "pijamas-mujer-polar",
        "product_type": "pijamas-mujer-polar",
        "localized_texts": {
            "title": {
                "zh-CN": "女款摇粒绒睡衣套装",
                "es-CL": "Conjunto Pijama Polar Mujer Otoño Invierno",
            },
            "short_description": {
                "zh-CN": "女款双面绒（Polar）睡衣套装，包含上衣和裤子，5色可选。均码身高155-170cm。",
                "es-CL": "Conjunto de pijama polar para mujer, incluye polera y pantalón. 5 colores disponibles. Talla única 155-170 cm.",
            },
        },
        "facts": {
            "sale_format": "pack",
            "units_per_pack": 1,
            "main_material": "polar",
            "brand": "Generica",
            "model": "Pijama Polar",
            "target_gender": "female",
            "season_usage": "autumn_winter",
            "size_scheme_hint": "one_size",
            "likely_product_form": "pijamas",
            "color": visible_colors,
            "pattern": "solid",
        },
        "media_assets": media_assets,
        "variant_candidates": [
            {
                "dimension": "COLOR",
                "values": color_values,
            },
        ],
        "channel_hints": {
            "category_path_hint": "pijamas",
            "category_id": "MLC158385",
            "attributes": {
                "gender_id": 339665,
                "season_id": 994284,
                "size_value": "Único",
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
    print(f"✅ Channel input: {OUTPUT_PATH}")
    print(f"   COLOR variants: {total_colors}")
    print(f"   Media assets: {total_media}")
    print(f"   Title es-CL: {result['localized_texts']['title']['es-CL']}")
