from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from core.product_media_storage import (
    materialize_product_media,
    normalize_product_media_storage,
)


def test_materialize_product_media_copies_into_product_media_dir() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        source = Path(temp_dir) / "source" / "hero.png"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"hero")
        product_root = Path(temp_dir) / "products" / "poncho-1"

        with patch("core.product_media_storage.product_dir", return_value=product_root):
            assets = materialize_product_media(
                "poncho-1",
                [
                    {
                        "asset_key": "img-1",
                        "source_path": str(source),
                        "variant_key": "Rojo",
                        "sub_role": "hero",
                        "role_hint": "hero",
                    }
                ],
            )

        assert assets[0]["style_key"] == "style-1"
        assert assets[0]["origin_source_path"] == str(source.resolve())
        assert assets[0]["source_path"] == str(
            (product_root / "media" / "style-1" / "rojo" / "hero.png").resolve()
        )
        assert Path(assets[0]["source_path"]).read_bytes() == b"hero"


def test_materialize_product_media_recovers_stale_local_product_path() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        product_root = Path(temp_dir) / "products" / "panuelo-1"
        existing = product_root / "media" / "style-1" / "baile-cueca-hero.jpg"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"hero")

        with patch("core.product_media_storage.product_dir", return_value=product_root):
            assets = materialize_product_media(
                "panuelo-1",
                [
                    {
                        "asset_key": "img-1",
                        "source_path": "product-core/workspace/state/products/panuelo-1/media/baile-cueca-hero.jpg",
                        "variant_key": "baile-cueca",
                        "sub_role": "hero",
                        "role_hint": "hero",
                    }
                ],
            )

        assert assets[0]["source_path"] == str(
            (product_root / "media" / "style-1" / "baile-cueca" / "hero.jpg").resolve()
        )
        assert Path(assets[0]["source_path"]).read_bytes() == b"hero"


def test_normalize_product_media_storage_rewrites_existing_product() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp = Path(temp_dir)
        source = temp / "library" / "main.jpeg"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"hero")

        product_root = temp / "products" / "poncho-1"
        product_root.mkdir(parents=True)
        product_json = product_root / "product.json"
        product_json.write_text(
            json.dumps(
                {
                    "product_key": "poncho-1",
                    "product_type": "poncho",
                    "media_assets": [
                        {
                            "asset_key": "img-1",
                            "source_path": str(source),
                            "variant_key": "Rojo",
                            "sub_role": "hero",
                        }
                    ],
                    "catalog_structure": {
                        "schema_version": "1",
                        "category_key": "poncho",
                        "product_key": "poncho-1",
                        "mapping_status": "degraded",
                        "mapping_source": "test",
                        "generated_at": "2026-07-06T00:00:00+00:00",
                        "styles": [],
                        "listing_level_asset_keys": [],
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        with patch("runtime.product_store.product_json_path", return_value=product_json), patch(
            "core.product_media_storage.product_dir",
            return_value=product_root,
        ):
            product = normalize_product_media_storage("poncho-1")

        normalized = product["media_assets"][0]
        assert normalized["source_path"] == str(
            (product_root / "media" / "style-1" / "rojo" / "hero.jpeg").resolve()
        )
        assert normalized["origin_source_path"] == str(source.resolve())
        saved = json.loads(product_json.read_text(encoding="utf-8"))
        assert saved["media_assets"][0]["source_path"] == normalized["source_path"]


def test_materialize_product_media_preserves_structured_fields() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        source = Path(temp_dir) / "source" / "hero.png"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"hero")
        product_root = Path(temp_dir) / "products" / "briefs-1"

        with patch("core.product_media_storage.product_dir", return_value=product_root):
            assets = materialize_product_media(
                "briefs-1",
                [{
                    "asset_key": "img-1",
                    "source_path": str(source),
                    "asset_scope": "color",
                    "style_key": "style-1",
                    "style_code": "8137",
                    "style_label": "Style 8137",
                    "color_key": "azul",
                    "color_label": "Azul",
                    "role": "hero",
                    "sort_order": 1,
                    "variant_key": "azul",
                    "sub_role": "hero",
                }],
            )

        out = assets[0]
        assert out["asset_scope"] == "color"
        assert out["style_code"] == "8137"
        assert out["color_key"] == "azul"
        assert out["sort_order"] == 1
        # Legacy compat preserved
        assert out["variant_key"] == "azul"


def test_materialize_product_media_keeps_legacy_variant_key_compatibility() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        source = Path(temp_dir) / "source" / "a.png"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"img")
        product_root = Path(temp_dir) / "products" / "p2"

        with patch("core.product_media_storage.product_dir", return_value=product_root):
            assets = materialize_product_media(
                "p2",
                [{"asset_key": "img-1", "source_path": str(source), "variant_key": "negro", "sub_role": "hero"}],
            )
        assert assets[0]["variant_key"] == "negro"
