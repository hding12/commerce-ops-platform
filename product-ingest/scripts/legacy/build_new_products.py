"""Legacy helper: build channel-input JSON for hats and gloves from run outputs."""
from __future__ import annotations
import json
from pathlib import Path

CONFIGS = [
    {
        "name": "kids-hats-001",
        "batch": "batch-20260515-113753",
        "category_hint": "gorros",
        "title_es": "Pasamontaña de Niña y Niño Imitación Cashmere",
        "title_zh": "儿童仿羊绒蒙面帽",
        "desc_es": "Pasamontaña imitación cashmere para niña y niño. Suave y abrigador. Anota el color en la compra. Sin nota, se envía al azar.",
        "desc_zh": "儿童仿羊绒蒙面帽，柔软保暖。下单备注颜色，不备注随机发。",
        "model": "Pasamontaña Niño",
        "target_net": 3000,
        "facts": {"main_material": "acrylic", "brand": "Genérica"},
        "patterns": {"style-1": "Pasamontaña de Niña y Niño"},
    },
    {
        "name": "kids-gloves-001",
        "batch": "batch-20260515-113523",
        "category_hint": "guantes",
        "title_es": "Guantes de Niña y Niño",
        "title_zh": "儿童手套",
        "desc_es": "Guantes para niña y niño. Anota el color en la compra. Sin nota, se envía al azar.",
        "desc_zh": "儿童手套。下单备注颜色，不备注随机发。",
        "model": "Guantes Niño",
        "target_net": 2000,
        "facts": {"main_material": "acrylic", "brand": "Genérica"},
        "patterns": {"style-1": "Guantes de Niña y Niño"},
    },
]


def build(config: dict) -> dict:
    out_dir = Path(__file__).resolve().parents[2] / "workspace" / "runs" / config["batch"] / "output"
    if not out_dir.exists():
        raise FileNotFoundError(f"Batch output not found: {out_dir}")

    media_assets = []
    asset_idx = 0
    variant_note = "★ Anota colores. Sin nota al azar."

    for style_dir in sorted(out_dir.iterdir()):
        if not style_dir.is_dir():
            continue
        sname = style_dir.name
        pattern = config["patterns"].get(sname, sname)
        vk = f"{pattern} {variant_note}"

        for color_dir in sorted(style_dir.iterdir()):
            if not color_dir.is_dir():
                continue
            color = color_dir.name
            for h in sorted(color_dir.glob("hero.*")):
                asset_idx += 1
                media_assets.append({
                    "asset_key": f"img-{asset_idx}",
                    "source_path": str(h.resolve()),
                    "variant_key": vk,
                    "sub_role": "hero",
                })
            for d in sorted(color_dir.glob("detail*.*")):
                asset_idx += 1
                media_assets.append({
                    "asset_key": f"img-{asset_idx}",
                    "source_path": str(d.resolve()),
                    "variant_key": vk,
                    "sub_role": "detail",
                })

    color_values = sorted({ma["variant_key"] for ma in media_assets})

    return {
        "channel": "mercado-libre",
        "product_key": config["name"],
        "product_type": "general",
        "localized_texts": {
            "title": {"zh-CN": config["title_zh"], "es-CL": config["title_es"]},
            "short_description": {
                "zh-CN": config["desc_zh"],
                "es-CL": config["desc_es"],
            },
        },
        "facts": {
            "sale_format": "unit",
            "units_per_pack": 1,
            **config["facts"],
            "model": config["model"],
            "color": " | ".join(color_values),
            "pattern": "pattern",
        },
        "media_assets": media_assets,
        "variant_candidates": [
            {
                "dimension": "COLOR",
                "values": [{"id": k} for k in color_values],
            },
        ],
        "channel_hints": {"category_path_hint": config["category_hint"]},
    }


if __name__ == "__main__":
    for cfg in CONFIGS:
        result = build(cfg)
        path = Path("workspace/channel-inputs") / f"{cfg['name']}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        colors = len(result["variant_candidates"][0]["values"])
        ma = len(result["media_assets"])
        print(f"  {cfg['name']}: {colors} colors, {ma} media assets → {path}")
