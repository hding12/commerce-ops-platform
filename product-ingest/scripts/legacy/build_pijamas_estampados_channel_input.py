"""Legacy helper: build channel-input JSON for merged pajamas listing from run output.
Compound COLOR names:
5 COLORS × 2 FABRIC_DESIGN = 10 variants.
Compound color names: "Trenza Azul", "Trenza Beige", ..., "Osito Azul", ...
FABRIC_DESIGN = "Estampado" (listing-level, shared).
"""
from __future__ import annotations
import json
from pathlib import Path

BATCH_OUTPUT = Path("workspace/runs/batch-20260522-153920/output")
OUTPUT_PATH = Path("workspace/channel-inputs/pijamas-mujer-polar-estampados.json")

STYLE_PATTERNS: dict[str, str] = {
    "style-1": "Trenza",
    "style-2": "Osito",
}

COLOR_NAMES = ["Azul", "Beige", "Gris", "Morado", "Rosa"]


def build() -> dict:
    out_dir = BATCH_OUTPUT.resolve()
    if not out_dir.exists():
        raise FileNotFoundError(f"Batch output not found: {out_dir}")

    media_assets: list[dict] = []
    variant_keys: list[str] = []
    asset_idx = 0

    for style_dir in sorted(out_dir.iterdir()):
        if not style_dir.is_dir() or not style_dir.name.startswith("style-"):
            continue
        sname = style_dir.name
        pattern = STYLE_PATTERNS.get(sname, sname)

        for color_dir in sorted(style_dir.iterdir()):
            if not color_dir.is_dir():
                continue
            color = color_dir.name
            # Compound color name: "Trenza Azul", "Osito Azul", etc.
            vk = f"{pattern} {color}"
            variant_keys.append(vk)

            for img_file in sorted(color_dir.iterdir()):
                if img_file.is_file() and img_file.suffix.lower() in (".png", ".jpg", ".jpeg"):
                    asset_idx += 1
                    role = "hero" if img_file.stem == "hero" else "detail"
                    media_assets.append({
                        "asset_key": f"img-{asset_idx}",
                        "source_path": str(img_file.resolve()),
                        "variant_key": vk,
                        "sub_role": role,
                    })

    color_desc = ", ".join(variant_keys)

    channel_input = {
        "channel": "mercado-libre",
        "product_key": "pijamas-mujer-polar-estampados",
        "product_type": "pijamas_mujer_polar",
        "localized_texts": {
            "title": {
                "zh-CN": "女士摇粒绒睡衣套装 — 麻花辫 / 小熊印花",
                "es-CL": "Conjunto Pijama Polar Mujer Otoño Invierno",
            },
            "short_description": {
                "zh-CN": "女士双面绒睡衣套装，麻花辫印花和小熊印花两种款式，5色可选。",
                "es-CL": "Conjunto pijama polar para mujer, diseños Trenza y Osito, 5 colores disponibles.",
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
            "color": color_desc,
            "pattern": "pattern",
        },
        "media_assets": media_assets,
        "variant_candidates": [
            {
                "dimension": "COLOR",
                "values": [{"id": vk} for vk in variant_keys],
            },
        ],
        "channel_hints": {
            "category_path_hint": "pijamas",
            "attributes": {
                "size_value": "Único",
                "size_chart_grid_id": 5749985,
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
    total_vars = len(result["variant_candidates"][0]["values"])
    print(f"✅ Channel input: {OUTPUT_PATH}")
    print(f"   Variants: {total_vars}")
    print(f"   Media assets: {total_media}")
    print(f"   Color names: {color_desc}")
