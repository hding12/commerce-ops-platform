"""Tests for product_patch: controlled partial updates for approved products.

Covers:
  1. Title patch → product.json update, version bump, patch log, last_patched_*
  2. Detail patch → pdp_summary update
  3. Attribute patch → pattern.value, preserves sibling keys
  4. Forbidden fields → rejection with ProductPatchError
  5. Dry-run → diff output, no writes
  6. JSON validation → invalid JSON for composite fields fails
  7. Export consistency → patched field reflected in export
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.product_patch import (
    ProductPatchError,
    ProductPatchRequest,
    ProductPatchResult,
    patch_product,
)
from core.export_channel_input import (
    export_channel_input,
    ExportChannelInputRequest,
)


def _make_product(
    overrides: dict | None = None,
) -> dict:
    """Build a standard test product dict."""
    product = {
        "product_key": "cubre-wc-1",
        "version": 3,
        "status": "active",
        "product_type": "cubre_wc",
        "sale_format": "pack",
        "units_per_pack": 3,
        "origin": {
            "draft_id": "draft-001",
            "approved_by": "reviewer-a",
            "approved_at": "2026-05-26T10:00:00-04:00",
        },
        "localized_texts": {
            "title": {
                "es-CL": "Cubre WC Poliéster",
                "zh-CN": "马桶垫三件套",
            },
            "short_description": {
                "es-CL": "Cubre WC de poliéster",
            },
        },
        "detail_content": {
            "es-CL": {
                "pdp_summary": "Cubre WC suave y absorbente",
                "feature_bullets": [
                    "Material: Poliéster",
                    "Fácil de lavar",
                ],
                "sections": [
                    {"id": "material", "heading": "Material", "body": "100% poliéster"},
                ],
                "faq": [
                    {"q": "¿Se lava?", "a": "Sí, a máquina"},
                ],
            },
        },
        "attributes": {
            "main_material": {"value": "polyester", "raw_value": "poliéster"},
            "color_or_colors": {"value": "Azul", "raw_value": "Azul"},
            "pattern": {"value": "zigzag", "raw_value": "zigzag"},
            "model": {"value": "", "raw_value": ""},
            "size_scheme_hint": {"value": "", "raw_value": ""},
        },
        "variants": [],
        "media_assets": [],
        "catalog_structure": {
            "schema_version": "1",
            "category_key": "cubre_wc",
            "product_key": "cubre-wc-1",
            "mapping_status": "ready",
            "mapping_source": "test",
            "generated_at": "2026-07-03T18:00:00+00:00",
            "styles": [],
            "listing_level_asset_keys": [],
        },
    }
    if overrides:
        product.update(overrides)
    return product


def _write_product_json(path: Path, product: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(product, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _read_product_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class ProductPatchTitleTest(unittest.TestCase):
    """Test 1: Title patch → product.json update, version bump, log, last_patched_*."""

    def test_title_patch_updates_product_and_log(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            patches_dir = Path(temp_dir) / "products" / "cubre-wc-1" / "patches"
            product_data = _make_product()
            _write_product_json(prod_path, product_data)

            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.product_store.write_product",
                side_effect=lambda key, payload: (
                    _write_product_json(prod_path, payload) or prod_path
                ),
            ), patch(
                "runtime.paths.product_dir",
                return_value=prod_path.parent,
            ):
                result = patch_product(ProductPatchRequest(
                    product_key="cubre-wc-1",
                    patched_by="ops-review",
                    set_fields={
                        "localized_texts.title.es-CL": "Cubre WC Poliéster Nuevo Modelo",
                    },
                ))

            # Verify result
            self.assertEqual(result.product_key, "cubre-wc-1")
            self.assertEqual(result.version_before, 3)
            self.assertEqual(result.version_after, 4)
            self.assertFalse(result.dry_run)
            self.assertIsNotNone(result.patch_log_path)
            self.assertEqual(len(result.patched_fields), 1)
            self.assertEqual(
                result.patched_fields[0]["path"],
                "localized_texts.title.es-CL",
            )

            # Verify product.json updated
            updated = _read_product_json(prod_path)
            self.assertEqual(
                updated["localized_texts"]["title"]["es-CL"],
                "Cubre WC Poliéster Nuevo Modelo",
            )
            self.assertEqual(updated["version"], 4)
            self.assertEqual(updated["last_patched_by"], "ops-review")
            self.assertIn("last_patched_at", updated)

            # Verify origin preserved
            self.assertEqual(
                updated["origin"]["approved_by"],
                "reviewer-a",
            )
            self.assertEqual(
                updated["origin"]["approved_at"],
                "2026-05-26T10:00:00-04:00",
            )

            # Verify patch log written
            log_files = sorted(patches_dir.iterdir()) if patches_dir.exists() else []
            self.assertEqual(len(log_files), 1)
            log_entry = json.loads(log_files[0].read_text(encoding="utf-8"))
            self.assertEqual(log_entry["product_key"], "cubre-wc-1")
            self.assertEqual(log_entry["patched_by"], "ops-review")
            self.assertEqual(len(log_entry["changes"]), 1)
            self.assertEqual(
                log_entry["changes"][0]["path"],
                "localized_texts.title.es-CL",
            )
            self.assertEqual(
                log_entry["changes"][0]["old_value"],
                "Cubre WC Poliéster",
            )
            self.assertEqual(
                log_entry["changes"][0]["new_value"],
                "Cubre WC Poliéster Nuevo Modelo",
            )


class ProductPatchDetailTest(unittest.TestCase):
    """Test 2: Detail patch → pdp_summary update."""

    def test_detail_pdp_summary_patch(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = _make_product()
            _write_product_json(prod_path, product_data)

            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.product_store.write_product",
                side_effect=lambda key, payload: (
                    _write_product_json(prod_path, payload) or prod_path
                ),
            ), patch(
                "runtime.paths.product_dir",
                return_value=prod_path.parent,
            ):
                result = patch_product(ProductPatchRequest(
                    product_key="cubre-wc-1",
                    patched_by="ops-review",
                    set_fields={
                        "detail_content.es-CL.pdp_summary": (
                            "Cubre WC suave, absorbente y fácil de lavar"
                        ),
                    },
                ))

            updated = _read_product_json(prod_path)
            self.assertEqual(
                updated["detail_content"]["es-CL"]["pdp_summary"],
                "Cubre WC suave, absorbente y fácil de lavar",
            )
            self.assertEqual(updated["version"], 4)
            self.assertEqual(len(result.patched_fields), 1)


class ProductPatchAttributeTest(unittest.TestCase):
    """Test 3: Attribute patch → only value field, sibling keys preserved."""

    def test_attribute_value_preserves_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = _make_product()
            _write_product_json(prod_path, product_data)

            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.product_store.write_product",
                side_effect=lambda key, payload: (
                    _write_product_json(prod_path, payload) or prod_path
                ),
            ), patch(
                "runtime.paths.product_dir",
                return_value=prod_path.parent,
            ):
                result = patch_product(ProductPatchRequest(
                    product_key="cubre-wc-1",
                    patched_by="ops-review",
                    set_fields={
                        "attributes.pattern.value": "flores",
                    },
                ))

            updated = _read_product_json(prod_path)
            # value changed
            self.assertEqual(updated["attributes"]["pattern"]["value"], "flores")
            # raw_value auto-synced to match value
            self.assertEqual(
                updated["attributes"]["pattern"]["raw_value"],
                "flores",
            )
            # Other attributes untouched
            self.assertEqual(
                updated["attributes"]["main_material"]["value"],
                "polyester",
            )
            self.assertEqual(len(result.patched_fields), 1)


class ProductPatchForbiddenTest(unittest.TestCase):
    """Test 4: Forbidden fields are rejected."""

    def _assert_forbidden(self, path: str) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = _make_product()
            _write_product_json(prod_path, product_data)

            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.product_store.read_product",
                return_value=product_data,
            ):
                with self.assertRaises(ProductPatchError):
                    patch_product(ProductPatchRequest(
                        product_key="cubre-wc-1",
                        patched_by="ops-review",
                        set_fields={path: "test"},
                    ))

    def test_reject_product_key(self) -> None:
        self._assert_forbidden("product_key")

    def test_reject_media_assets(self) -> None:
        self._assert_forbidden("media_assets")

    def test_reject_variants(self) -> None:
        self._assert_forbidden("variants")

    def test_reject_origin(self) -> None:
        self._assert_forbidden("origin")

    def test_reject_catalog_structure(self) -> None:
        self._assert_forbidden("catalog_structure")

    def test_reject_catalog_structure_mapping_status(self) -> None:
        self._assert_forbidden("catalog_structure.mapping_status")

    def test_reject_origin_approved_by(self) -> None:
        self._assert_forbidden("origin.approved_by")

    def test_reject_version(self) -> None:
        self._assert_forbidden("version")

    def test_reject_status(self) -> None:
        self._assert_forbidden("status")

    def test_reject_undefined_attribute(self) -> None:
        """attributes.new_field.value must be rejected (field doesn't exist)."""
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = _make_product()
            _write_product_json(prod_path, product_data)

            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.product_store.read_product",
                return_value=product_data,
            ):
                with self.assertRaises(ProductPatchError) as ctx:
                    patch_product(ProductPatchRequest(
                        product_key="cubre-wc-1",
                        patched_by="ops-review",
                        set_fields={"attributes.new_field.value": "abc"},
                    ))
                self.assertIn("new_field", str(ctx.exception))
                self.assertIn("not declared", str(ctx.exception))

    def test_reject_undefined_detail_block(self) -> None:
        """detail_content.es-CL.arbitrary must be rejected (not in allowed blocks)."""
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = _make_product()
            _write_product_json(prod_path, product_data)

            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.product_store.read_product",
                return_value=product_data,
            ):
                with self.assertRaises(ProductPatchError) as ctx:
                    patch_product(ProductPatchRequest(
                        product_key="cubre-wc-1",
                        patched_by="ops-review",
                        set_fields={"detail_content.es-CL.arbitrary": "oops"},
                    ))
                self.assertIn("arbitrary", str(ctx.exception))
                self.assertIn("allowed set", str(ctx.exception))


class ProductPatchDryRunTest(unittest.TestCase):
    """Test 5: Dry-run outputs diff, does not modify product."""

    def test_dry_run_shows_diff_no_write(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = _make_product()
            _write_product_json(prod_path, product_data)
            original_content = prod_path.read_text(encoding="utf-8")

            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.product_store.read_product",
                return_value=product_data,
            ), patch(
                "runtime.product_store.write_product",
            ) as mock_write, patch(
                "runtime.paths.product_dir",
            ) as mock_product_dir:
                result = patch_product(ProductPatchRequest(
                    product_key="cubre-wc-1",
                    patched_by="ops-review",
                    set_fields={
                        "localized_texts.title.es-CL": "Nuevo Título",
                    },
                    dry_run=True,
                ))

            # Diff returned
            self.assertTrue(result.dry_run)
            self.assertEqual(len(result.patched_fields), 1)
            self.assertEqual(
                result.patched_fields[0]["old_value"],
                "Cubre WC Poliéster",
            )
            self.assertEqual(
                result.patched_fields[0]["new_value"],
                "Nuevo Título",
            )
            self.assertEqual(result.version_before, 3)
            self.assertEqual(result.version_after, 3)  # no bump
            self.assertIsNone(result.patch_log_path)

            # No writes occurred
            mock_write.assert_not_called()
            mock_product_dir.assert_not_called()
            self.assertEqual(
                prod_path.read_text(encoding="utf-8"),
                original_content,
            )


class ProductPatchJsonValidationTest(unittest.TestCase):
    """Test 6: Composite fields require valid JSON."""

    def test_invalid_json_for_feature_bullets_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = _make_product()
            _write_product_json(prod_path, product_data)

            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.product_store.read_product",
                return_value=product_data,
            ):
                with self.assertRaises(ProductPatchError) as ctx:
                    patch_product(ProductPatchRequest(
                        product_key="cubre-wc-1",
                        patched_by="ops-review",
                        set_fields={
                            "detail_content.es-CL.feature_bullets": "not valid json",
                        },
                    ))
                self.assertIn("JSON", str(ctx.exception))

    def test_valid_json_for_feature_bullets_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = _make_product()
            _write_product_json(prod_path, product_data)

            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.product_store.write_product",
                side_effect=lambda key, payload: (
                    _write_product_json(prod_path, payload) or prod_path
                ),
            ), patch(
                "runtime.paths.product_dir",
                return_value=prod_path.parent,
            ):
                result = patch_product(ProductPatchRequest(
                    product_key="cubre-wc-1",
                    patched_by="ops-review",
                    set_fields={
                        "detail_content.es-CL.feature_bullets": json.dumps(
                            ["Nuevo bullet 1", "Nuevo bullet 2"]
                        ),
                    },
                ))

            updated = _read_product_json(prod_path)
            self.assertEqual(
                updated["detail_content"]["es-CL"]["feature_bullets"],
                ["Nuevo bullet 1", "Nuevo bullet 2"],
            )
            self.assertEqual(updated["version"], 4)

    def test_valid_json_for_sections_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = _make_product()
            _write_product_json(prod_path, product_data)

            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.product_store.write_product",
                side_effect=lambda key, payload: (
                    _write_product_json(prod_path, payload) or prod_path
                ),
            ), patch(
                "runtime.paths.product_dir",
                return_value=prod_path.parent,
            ):
                result = patch_product(ProductPatchRequest(
                    product_key="cubre-wc-1",
                    patched_by="ops-review",
                    set_fields={
                        "detail_content.es-CL.sections": json.dumps([
                            {"id": "new", "heading": "Nuevo", "body": "Contenido nuevo"},
                        ]),
                    },
                ))

            updated = _read_product_json(prod_path)
            self.assertEqual(len(updated["detail_content"]["es-CL"]["sections"]), 1)
            self.assertEqual(
                updated["detail_content"]["es-CL"]["sections"][0]["heading"],
                "Nuevo",
            )

    def test_invalid_json_for_faq_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = _make_product()
            _write_product_json(prod_path, product_data)

            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.product_store.read_product",
                return_value=product_data,
            ):
                with self.assertRaises(ProductPatchError) as ctx:
                    patch_product(ProductPatchRequest(
                        product_key="cubre-wc-1",
                        patched_by="ops-review",
                        set_fields={
                            "detail_content.es-CL.faq": "{bad json",
                        },
                    ))
                self.assertIn("JSON", str(ctx.exception))


class ProductPatchExportConsistencyTest(unittest.TestCase):
    """Test 7: After patch, export channel-input reflects new values."""

    def test_export_shows_patched_title(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_root = Path(temp_dir) / "state" / "products" / "cubre-wc-1"
            export_root = Path(temp_dir) / "exports" / "mercado-libre"
            prod_path = prod_root / "product.json"
            product_data = _make_product()
            _write_product_json(prod_path, product_data)

            # Step 1: Patch the title
            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.product_store.write_product",
                side_effect=lambda key, payload: (
                    _write_product_json(prod_path, payload) or prod_path
                ),
            ), patch(
                "runtime.paths.product_dir",
                return_value=prod_path.parent,
            ):
                patch_product(ProductPatchRequest(
                    product_key="cubre-wc-1",
                    patched_by="ops-review",
                    set_fields={
                        "localized_texts.title.es-CL": "Cubre WC Editado",
                    },
                ))

            # Step 2: Export channel input
            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=export_root / "cubre-wc-1.json",
            ):
                exported, _ = export_channel_input(ExportChannelInputRequest(
                    channel="mercado-libre",
                    product_key="cubre-wc-1",
                ))

            # Verify export reflects patched value
            self.assertEqual(
                exported["localized_texts"]["title"]["es-CL"],
                "Cubre WC Editado",
            )
            # Verify version bump reflected in product on disk (export is stateless)
            product_after = _read_product_json(prod_path)
            self.assertEqual(product_after["version"], 4)
            self.assertEqual(
                product_after["localized_texts"]["title"]["es-CL"],
                "Cubre WC Editado",
            )


class ProductPatchLocalizedTextsCreateTest(unittest.TestCase):
    """Test localized_texts group auto-creation when missing from product.

    Covers:
      1. Empty localized_texts → can create title
      2. Empty localized_texts → can create short_description
      3. Non-whitelist group rejected with instructive error
    """

    def _empty_ltexts_product(self) -> dict:
        return _make_product({
            "localized_texts": {},
        })

    def test_create_title_from_empty_localized_texts(self) -> None:
        """Empty localized_texts → title group created on patch."""
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = self._empty_ltexts_product()
            _write_product_json(prod_path, product_data)

            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.product_store.write_product",
                side_effect=lambda key, payload: (
                    _write_product_json(prod_path, payload) or prod_path
                ),
            ), patch(
                "runtime.paths.product_dir",
                return_value=prod_path.parent,
            ):
                result = patch_product(ProductPatchRequest(
                    product_key="cubre-wc-1",
                    patched_by="ops-review",
                    set_fields={
                        "localized_texts.title.es-CL": "Cubre WC Creado",
                    },
                ))

            updated = _read_product_json(prod_path)
            self.assertIn("title", updated["localized_texts"])
            self.assertEqual(
                updated["localized_texts"]["title"]["es-CL"],
                "Cubre WC Creado",
            )
            self.assertEqual(updated["version"], 4)
            self.assertEqual(len(result.patched_fields), 1)
            self.assertEqual(
                result.patched_fields[0]["path"],
                "localized_texts.title.es-CL",
            )

    def test_create_short_description_from_empty_localized_texts(self) -> None:
        """Empty localized_texts → short_description group created on patch."""
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = self._empty_ltexts_product()
            _write_product_json(prod_path, product_data)

            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.product_store.write_product",
                side_effect=lambda key, payload: (
                    _write_product_json(prod_path, payload) or prod_path
                ),
            ), patch(
                "runtime.paths.product_dir",
                return_value=prod_path.parent,
            ):
                result = patch_product(ProductPatchRequest(
                    product_key="cubre-wc-1",
                    patched_by="ops-review",
                    set_fields={
                        "localized_texts.short_description.es-CL": "Descripción corta creada",
                    },
                ))

            updated = _read_product_json(prod_path)
            self.assertIn("short_description", updated["localized_texts"])
            self.assertEqual(
                updated["localized_texts"]["short_description"]["es-CL"],
                "Descripción corta creada",
            )
            self.assertEqual(len(result.patched_fields), 1)

    def test_reject_non_whitelist_localized_texts_group(self) -> None:
        """Non-creatable group → rejected with instructive error."""
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = self._empty_ltexts_product()
            _write_product_json(prod_path, product_data)

            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.product_store.read_product",
                return_value=product_data,
            ):
                with self.assertRaises(ProductPatchError) as ctx:
                    patch_product(ProductPatchRequest(
                        product_key="cubre-wc-1",
                        patched_by="ops-review",
                        set_fields={
                            "localized_texts.marketing_banner.es-CL": "injected",
                        },
                    ))
                msg = str(ctx.exception)
                self.assertIn("marketing_banner", msg)
                self.assertIn("whitelist", msg)

    def test_existing_group_still_works(self) -> None:
        """Patch an existing localized_texts group — no regression."""
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = _make_product()  # has title already
            _write_product_json(prod_path, product_data)

            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.product_store.write_product",
                side_effect=lambda key, payload: (
                    _write_product_json(prod_path, payload) or prod_path
                ),
            ), patch(
                "runtime.paths.product_dir",
                return_value=prod_path.parent,
            ):
                result = patch_product(ProductPatchRequest(
                    product_key="cubre-wc-1",
                    patched_by="ops-review",
                    set_fields={
                        "localized_texts.title.zh-CN": "新标题",
                    },
                ))

            updated = _read_product_json(prod_path)
            self.assertEqual(
                updated["localized_texts"]["title"]["zh-CN"],
                "新标题",
            )
            # Existing locale preserved
            self.assertEqual(
                updated["localized_texts"]["title"]["es-CL"],
                "Cubre WC Poliéster",
            )
            self.assertEqual(len(result.patched_fields), 1)

    def test_export_shows_patched_title_from_empty_localized_texts(self) -> None:
        """Patch title into empty localized_texts → export reflects new value."""
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_root = Path(temp_dir) / "state" / "products" / "cubre-wc-1"
            export_root = Path(temp_dir) / "exports" / "mercado-libre"
            prod_path = prod_root / "product.json"
            product_data = self._empty_ltexts_product()
            _write_product_json(prod_path, product_data)

            # Step 1: Patch title
            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.product_store.write_product",
                side_effect=lambda key, payload: (
                    _write_product_json(prod_path, payload) or prod_path
                ),
            ), patch(
                "runtime.paths.product_dir",
                return_value=prod_path.parent,
            ):
                patch_product(ProductPatchRequest(
                    product_key="cubre-wc-1",
                    patched_by="ops-review",
                    set_fields={
                        "localized_texts.title.es-CL": "Cubre WC Desde Cero",
                    },
                ))

            # Step 2: Export
            with patch(
                "runtime.product_store.product_json_path",
                return_value=prod_path,
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=export_root / "cubre-wc-1.json",
            ):
                exported, _ = export_channel_input(ExportChannelInputRequest(
                    channel="mercado-libre",
                    product_key="cubre-wc-1",
                ))

            self.assertEqual(
                exported["localized_texts"]["title"]["es-CL"],
                "Cubre WC Desde Cero",
            )


class ProductPatchCreateAttributeTest(unittest.TestCase):
    """Test creating attributes from schema-declared fields in product_type config.

    Covers:
      1. brand attribute created from allowed_text_fields
      2. model attribute created from allowed_text_fields
      3. Undeclared field (foo) still rejected
      4. Raw_value also created alongside value
    """

    def _make_product_without_brand(self) -> dict:
        """cubre_wc product without brand/model in attributes."""
        return _make_product({
            "attributes": {
                "main_material": {"value": "polyester", "raw_value": "poliéster"},
                "color_or_colors": {"value": "Azul", "raw_value": "Azul"},
                "pattern": {"value": "zigzag", "raw_value": "zigzag"},
                "size_scheme_hint": {"value": "", "raw_value": ""},
            },
        })

    def test_create_brand_attribute_from_schema(self) -> None:
        """Brand is in cubre_wc allowed_text_fields — allow creation."""
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = self._make_product_without_brand()
            _write_product_json(prod_path, product_data)

            with (
                patch("runtime.product_store.product_json_path", return_value=prod_path),
                patch(
                    "runtime.product_store.write_product",
                    side_effect=lambda key, payload: (
                        _write_product_json(prod_path, payload) or prod_path
                    ),
                ),
                patch("runtime.paths.product_dir", return_value=prod_path.parent),
                patch("core.product_patch.load_product_type", return_value={
                    "allowed_text_fields": ["sale_format", "brand", "model", "main_material"],
                    "allowed_image_fields": ["color", "pattern"],
                }),
            ):
                result = patch_product(ProductPatchRequest(
                    product_key="cubre-wc-1",
                    patched_by="ops-review",
                    set_fields={
                        "attributes.brand.value": "Genérica",
                    },
                ))

            updated = _read_product_json(prod_path)
            # Brand attribute was created
            self.assertIn("brand", updated["attributes"])
            self.assertEqual(updated["attributes"]["brand"]["value"], "Genérica")
            self.assertEqual(updated["attributes"]["brand"]["raw_value"], "Genérica")
            self.assertEqual(updated["version"], 4)
            self.assertEqual(len(result.patched_fields), 1)

    def test_create_model_attribute_from_schema(self) -> None:
        """Model is in cubre_wc allowed_text_fields — allow creation."""
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = self._make_product_without_brand()
            _write_product_json(prod_path, product_data)

            with (
                patch("runtime.product_store.product_json_path", return_value=prod_path),
                patch(
                    "runtime.product_store.write_product",
                    side_effect=lambda key, payload: (
                        _write_product_json(prod_path, payload) or prod_path
                    ),
                ),
                patch("runtime.paths.product_dir", return_value=prod_path.parent),
                patch("core.product_patch.load_product_type", return_value={
                    "allowed_text_fields": ["sale_format", "brand", "model", "main_material"],
                    "allowed_image_fields": ["color", "pattern"],
                }),
            ):
                result = patch_product(ProductPatchRequest(
                    product_key="cubre-wc-1",
                    patched_by="ops-review",
                    set_fields={
                        "attributes.model.value": "Classic Fit",
                    },
                ))

            updated = _read_product_json(prod_path)
            self.assertIn("model", updated["attributes"])
            self.assertEqual(updated["attributes"]["model"]["value"], "Classic Fit")
            self.assertEqual(updated["attributes"]["model"]["raw_value"], "Classic Fit")

    def test_image_field_attribute_creation_from_schema(self) -> None:
        """Color (allowed_image_fields) can also be created."""
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = _make_product({
                "attributes": {
                    "main_material": {"value": "polyester", "raw_value": "poliéster"},
                },
            })
            _write_product_json(prod_path, product_data)

            with (
                patch("runtime.product_store.product_json_path", return_value=prod_path),
                patch(
                    "runtime.product_store.write_product",
                    side_effect=lambda key, payload: (
                        _write_product_json(prod_path, payload) or prod_path
                    ),
                ),
                patch("runtime.paths.product_dir", return_value=prod_path.parent),
                patch("core.product_patch.load_product_type", return_value={
                    "allowed_text_fields": ["sale_format", "brand", "model", "main_material"],
                    "allowed_image_fields": ["color", "pattern"],
                }),
            ):
                result = patch_product(ProductPatchRequest(
                    product_key="cubre-wc-1",
                    patched_by="ops-review",
                    set_fields={
                        "attributes.color.value": "Azul",
                    },
                ))

            updated = _read_product_json(prod_path)
            self.assertIn("color", updated["attributes"])
            self.assertEqual(updated["attributes"]["color"]["value"], "Azul")
            self.assertEqual(updated["attributes"]["color"]["raw_value"], "Azul")
            self.assertEqual(updated["version"], 4)

    def test_reject_undeclared_attribute_creation(self) -> None:
        """Field 'foo' not in allowed_text_fields or allowed_image_fields → reject."""
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = self._make_product_without_brand()
            _write_product_json(prod_path, product_data)

            with (
                patch("runtime.product_store.product_json_path", return_value=prod_path),
                patch("runtime.product_store.read_product", return_value=product_data),
                patch("core.product_patch.load_product_type", return_value={
                    "allowed_text_fields": ["sale_format", "brand", "model", "main_material"],
                    "allowed_image_fields": ["color", "pattern"],
                }),
            ):
                with self.assertRaises(ProductPatchError) as ctx:
                    patch_product(ProductPatchRequest(
                        product_key="cubre-wc-1",
                        patched_by="ops-review",
                        set_fields={"attributes.foo.value": "bar"},
                    ))
                msg = str(ctx.exception)
                self.assertIn("foo", msg)
                self.assertIn("not declared", msg)

    def test_existing_attribute_still_patchable(self) -> None:
        """Existing attributes continue to work (no regression on _validate_field_exists)."""
        with tempfile.TemporaryDirectory() as temp_dir:
            prod_path = Path(temp_dir) / "products" / "cubre-wc-1" / "product.json"
            product_data = _make_product()  # has pattern already
            _write_product_json(prod_path, product_data)

            with (
                patch("runtime.product_store.product_json_path", return_value=prod_path),
                patch(
                    "runtime.product_store.write_product",
                    side_effect=lambda key, payload: (
                        _write_product_json(prod_path, payload) or prod_path
                    ),
                ),
                patch("runtime.paths.product_dir", return_value=prod_path.parent),
            ):
                result = patch_product(ProductPatchRequest(
                    product_key="cubre-wc-1",
                    patched_by="ops-review",
                    set_fields={
                        "attributes.pattern.value": "flores",
                    },
                ))

            updated = _read_product_json(prod_path)
            self.assertEqual(updated["attributes"]["pattern"]["value"], "flores")
            self.assertEqual(len(result.patched_fields), 1)
