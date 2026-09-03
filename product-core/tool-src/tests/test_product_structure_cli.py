"""Tests for CLI subcommands: product structure rebuild and validate."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from cli.main import main


def _make_product(product_key: str, product_type: str = "shawl",
                  has_cs: bool = False) -> dict:
    """Build a minimal product dict."""
    product = {
        "product_key": product_key,
        "product_type": product_type,
        "version": 1,
        "status": "active",
        "sale_format": "unit",
        "units_per_pack": 1,
        "source_language": "zh-CN",
        "origin": {
            "draft_id": f"draft-{product_key}",
            "approved_by": "tester",
            "approved_at": "2026-07-03T18:00:00+00:00",
        },
        "localized_texts": {
            "title": {"es-CL": "Test product"},
        },
        "attributes": {},
        "variants": [],
        "media_assets": [],
    }
    if has_cs:
        product["catalog_structure"] = {
            "schema_version": "1",
            "category_key": product_type,
            "product_key": product_key,
            "mapping_status": "ready",
            "mapping_source": "test",
            "generated_at": "2026-07-03T18:00:00+00:00",
            "styles": [],
            "listing_level_asset_keys": [],
        }
    return product


def _write_product(product_root: Path, product: dict) -> Path:
    p = product_root / "product.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(product, ensure_ascii=False), encoding="utf-8")
    return p


class TestStructureRebuildSingle:
    """product-core product structure rebuild --product-key <key>"""

    def test_rebuild_single_product(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "products" / "test-1"
            product = _make_product("test-1")
            _write_product(product_root, product)

            with patch("runtime.product_store.product_json_path",
                       return_value=product_root / "product.json"), \
                 patch("runtime.product_store.write_product",
                       side_effect=lambda key, payload: (
                           _write_product(product_root, payload) or product_root / "product.json"
                       )), \
                 patch("runtime.paths.product_dir",
                       return_value=product_root):
                rc = main(["product", "structure", "rebuild", "--product-key", "test-1"])

            assert rc == 0
            # Verify catalog_structure was written
            saved = json.loads((product_root / "product.json").read_text(encoding="utf-8"))
            assert "catalog_structure" in saved
            assert saved["catalog_structure"]["product_key"] == "test-1"
            assert saved["catalog_structure"]["category_key"] == "shawl"

    def test_rebuild_single_with_media(self) -> None:
        """Rebuild with media_assets should produce styles."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "products" / "ms-1"
            product = _make_product("ms-1")
            product["media_assets"] = [
                {"asset_key": "a1", "source_path": "/tmp/style-1/red/hero.png",
                 "variant_key": "red", "sub_role": "hero"},
            ]
            _write_product(product_root, product)

            with patch("runtime.product_store.product_json_path",
                       return_value=product_root / "product.json"), \
                 patch("runtime.product_store.write_product",
                       side_effect=lambda key, payload: (
                           _write_product(product_root, payload) or product_root / "product.json"
                       )), \
                 patch("runtime.paths.product_dir",
                       return_value=product_root):
                rc = main(["product", "structure", "rebuild", "--product-key", "ms-1"])

            assert rc == 0
            saved = json.loads((product_root / "product.json").read_text(encoding="utf-8"))
            cs = saved["catalog_structure"]
            assert len(cs["styles"]) >= 1
            assert cs["mapping_status"] == "ready"


class TestStructureRebuildAll:
    """product-core product structure rebuild --all"""

    def test_rebuild_all_products(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            prod1_root = Path(temp_dir) / "products" / "p1"
            prod2_root = Path(temp_dir) / "products" / "p2"
            _write_product(prod1_root, _make_product("p1"))
            _write_product(prod2_root, _make_product("p2"))

            def product_dir(key: str) -> Path:
                return Path(temp_dir) / "products" / key

            def product_json_path(key: str) -> Path:
                return product_dir(key) / "product.json"

            def write_product(key: str, payload: dict) -> Path:
                return _write_product(product_dir(key), payload)

            with patch("runtime.product_store.list_products",
                       return_value=["p1", "p2"], create=True), \
                 patch("runtime.product_store.product_json_path",
                       side_effect=product_json_path), \
                 patch("runtime.product_store.write_product",
                       side_effect=write_product), \
                 patch("runtime.paths.product_dir",
                       side_effect=product_dir):
                rc = main(["product", "structure", "rebuild", "--all"])

            assert rc == 0
            # Both products should have catalog_structure now
            for pkey in ("p1", "p2"):
                saved = json.loads(product_json_path(pkey).read_text(encoding="utf-8"))
                assert "catalog_structure" in saved

    def test_rebuild_all_empty(self) -> None:
        """--all with no products should exit 0."""
        with patch("runtime.product_store.list_products",
                   return_value=[], create=True):
            rc = main(["product", "structure", "rebuild", "--all"])
        assert rc == 0

    def test_rebuild_neither_key_nor_all(self) -> None:
        """No --product-key and no --all should exit 2."""
        rc = main(["product", "structure", "rebuild"])
        assert rc == 2


class TestStructureValidate:
    """product-core product structure validate --product-key <key>"""

    def test_validate_valid_product(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "products" / "valid-1"
            product = _make_product("valid-1", has_cs=True)
            _write_product(product_root, product)

            with patch("runtime.product_store.product_json_path",
                       return_value=product_root / "product.json"):
                rc = main(["product", "structure", "validate", "--product-key", "valid-1"])

            assert rc == 0  # ready

    def test_validate_ready_status(self) -> None:
        """ready mapping_status returns 0."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "products" / "r1"
            product = _make_product("r1", has_cs=True)
            product["catalog_structure"]["mapping_status"] = "ready"
            _write_product(product_root, product)

            with patch("runtime.product_store.product_json_path",
                       return_value=product_root / "product.json"):
                rc = main(["product", "structure", "validate", "--product-key", "r1"])

            assert rc == 0

    def test_validate_degraded_status(self) -> None:
        """degraded mapping_status returns 0."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "products" / "d1"
            product = _make_product("d1", has_cs=True)
            product["catalog_structure"]["mapping_status"] = "degraded"
            _write_product(product_root, product)

            with patch("runtime.product_store.product_json_path",
                       return_value=product_root / "product.json"):
                rc = main(["product", "structure", "validate", "--product-key", "d1"])

            assert rc == 0

    def test_validate_missing_structure(self) -> None:
        """Missing catalog_structure returns 2."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "products" / "bad-1"
            product = _make_product("bad-1", has_cs=False)
            _write_product(product_root, product)

            with patch("runtime.product_store.product_json_path",
                       return_value=product_root / "product.json"):
                rc = main(["product", "structure", "validate", "--product-key", "bad-1"])

            assert rc == 2  # invalid

    def test_validate_invalid_structure(self) -> None:
        """Invalid catalog_structure (e.g. wrong category_key) returns 2."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "products" / "bad-2"
            product = _make_product("bad-2", has_cs=True)
            product["catalog_structure"]["category_key"] = "wrong"
            _write_product(product_root, product)

            with patch("runtime.product_store.product_json_path",
                       return_value=product_root / "product.json"):
                rc = main(["product", "structure", "validate", "--product-key", "bad-2"])

            assert rc == 2

    def test_validate_relative_media_source_path_is_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "products" / "bad-3"
            product = _make_product("bad-3", has_cs=True)
            product["media_assets"] = [
                {
                    "asset_key": "a1",
                    "source_path": "product-core/workspace/state/products/bad-3/media/a.png",
                    "variant_key": "v1",
                    "sub_role": "hero",
                }
            ]
            product["catalog_structure"]["styles"] = [{
                "style_key": "style-1",
                "style_label": "Style 1",
                "sort_order": 1,
                "variants": [{
                    "variant_key": "v1",
                    "variant_label": "V1",
                    "hero_asset_keys": ["a1"],
                    "detail_asset_keys": [],
                    "sort_order": 1,
                }],
            }]
            _write_product(product_root, product)

            with patch("runtime.product_store.product_json_path",
                       return_value=product_root / "product.json"):
                rc = main(["product", "structure", "validate", "--product-key", "bad-3"])

            assert rc == 2


class TestProductMediaNormalize:
    def test_normalize_single_product(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            source = temp / "library" / "hero.png"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"hero")

            product_root = temp / "products" / "poncho-1"
            product = _make_product("poncho-1", product_type="poncho", has_cs=True)
            product["media_assets"] = [
                {
                    "asset_key": "a1",
                    "source_path": str(source),
                    "variant_key": "Rojo",
                    "sub_role": "hero",
                }
            ]
            _write_product(product_root, product)

            with patch("runtime.product_store.product_json_path",
                       return_value=product_root / "product.json"), \
                 patch("runtime.product_store.write_product",
                       side_effect=lambda key, payload: (
                           _write_product(product_root, payload) or product_root / "product.json"
                       )), \
                 patch("core.product_media_storage.product_dir",
                       return_value=product_root):
                rc = main(["product", "media", "normalize", "--product-key", "poncho-1"])

            assert rc == 0
            saved = json.loads((product_root / "product.json").read_text(encoding="utf-8"))
            assert saved["media_assets"][0]["source_path"] == str(
                (product_root / "media" / "style-1" / "rojo" / "hero.png").resolve()
            )

    def test_normalize_requires_scope(self) -> None:
        rc = main(["product", "media", "normalize"])
        assert rc == 2
