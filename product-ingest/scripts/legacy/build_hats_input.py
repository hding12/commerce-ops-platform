"""Legacy helper: build channel-input for gorros (hats) from run output."""
from __future__ import annotations
import json
from pathlib import Path

BATCH_OUTPUT = Path("workspace/runs/batch-20260515-113753/output")
OUTPUT_PATH = Path("workspace/channel-inputs/kids-hats-001.json")

def build() -> dict:
    out_dir = BATCH_OUTPUT.resolve()
    media_assets = []
    asset_idx = 0
    vk = "PASAMONTAÑA DE NIÑA Y NIÑO ★ Anota colores. Sin nota al azar."

    for style_dir in sorted(out_dir.iterdir()):
        if not style_dir.is_dir() or not style_dir.name.startswith("style-"):
            continue
        for color_dir in sorted(style_dir.iterdir()):
            if not color_dir.is_dir():
                continue
            heroes = sorted(color_dir.glob("hero.*"))
            for h in heroes:
                asset_idx += 1
                media_assets.append({
                    "asset_key": f"img-{asset_idx}",
                    "source_path": str(h.resolve()),
                    "variant_key": vk,
                    "sub_role": "hero",
                })
            details = sorted(color_dir.glob("detail*.*"))
            for d in details:
                asset_idx += 1
                media_assets.append({
                    "asset_key": f"img-{asset_idx}",
                    "source_path": str(d.resolve()),
                    "variant_key": vk,
                    "sub_role": "detail",
                })

    return {
        "channel": "mercado-libre",
        "product_key": "kids-hats-001",
        "product_type": "kids_hats",
        "localized_texts": {
            "title": {
                "zh-CN": "儿童仿羊绒蒙面帽",
                "es-CL": "Pasamontaña de Niña y Niño Imitación Cashmere",
            },
            "short_description": {
                "zh-CN": "儿童仿羊绒蒙面帽，柔软保暖。",
                "es-CL": "Pasamontaña imitación cashmere para niña y niño. Suave y abrigador.",
            },
        },
        "facts": {
            "sale_format": "unit",
            "units_per_pack": 1,
            "main_material": "acrylic",
            "brand": "Genérica",
            "model": "Pasamontaña Niño",
            "likely_product_form": "kids_hats",
            "color": "Amarillo, Beige, Blanco ★ Anota colores. Sin nota al azar.",
            "pattern": "pattern",
        },
        "media_assets": media_assets,
        "variant_candidates": [
            {
                "dimension": "COLOR",
                "values": [{"id": vk}],
            },
        ],
        "channel_hints": {
            "category_path_hint": "gorros",
        },
    }

if __name__ == "__main__":
    result = build()
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    ma = len(result["media_assets"])
    print(f"Channel input: {OUTPUT_PATH}")
    print(f"Media assets: {ma}")
