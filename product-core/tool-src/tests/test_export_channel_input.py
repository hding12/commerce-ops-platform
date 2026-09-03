from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.export_channel_input import (
    ExportChannelInputError,
    ExportChannelInputRequest,
    export_channel_input,
)


def _make_cs(product_key: str, product_type: str) -> dict:
    """Minimal valid catalog_structure for test payloads."""
    return {
        "schema_version": "1",
        "category_key": product_type,
        "product_key": product_key,
        "mapping_status": "ready",
        "mapping_source": "test",
        "generated_at": "2026-07-03T18:00:00+00:00",
        "styles": [],
        "listing_level_asset_keys": [],
    }


def _write_local_media(product_root: Path, name: str = "hero.png") -> str:
    path = product_root / "media" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fake-image")
    return str(path.resolve())


class ExportChannelInputTest(unittest.TestCase):
    def test_export_mercado_libre_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "shawl-1"
            export_root = Path(temp_dir) / "exports" / "mercado-libre"
            product_root.mkdir(parents=True)
            media_source = _write_local_media(product_root)
            payload = {
                "product_key": "shawl-1",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {
                    "title": {"es-CL": "Chal negro"},
                    "short_description": {"es-CL": "Chal de acrílico"},
                },
                "attributes": {
                    "main_material": {"value": "acrylic", "raw_value": "acrylic"},
                    "color": {"value": "black", "raw_value": "black"},
                    "raw_user_description": {
                        "value": "原始描述",
                        "raw_value": "原始描述",
                    },
                },
                "variants": [],
                "media_assets": [
                    {
                        "asset_key": "img-1",
                        "source_path": media_source,
                        "roles": ["hero"],
                    }
                ],
                "catalog_structure": _make_cs("shawl-1", "shawl"),
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=export_root / "shawl-1.json",
            ), patch(
                "core.catalog_structure.product_dir",
                return_value=product_root,
            ):
                exported, path = export_channel_input(
                    ExportChannelInputRequest(
                        channel="mercado-libre",
                        product_key="shawl-1",
                    )
                )

            self.assertEqual(exported["channel"], "mercado-libre")
            self.assertEqual(exported["facts"]["main_material"], "acrylic")
            self.assertNotIn("raw_user_description", exported["facts"])
            self.assertEqual(
                exported["channel_hints"]["category_path_hint"],
                "Vestuario y Calzado > Accesorios de Moda > Bufandas y Pañuelos > Bufandas, Chalinas y Pañuelos",
            )
            self.assertTrue(Path(path).exists())

    def test_export_rejects_unsupported_channel(self) -> None:
        with self.assertRaises(ExportChannelInputError):
            export_channel_input(
                ExportChannelInputRequest(channel="amazon", product_key="x")
            )

    def test_export_ripley_cl_preserves_explicit_channel_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "shawl-ripley"
            export_root = Path(temp_dir) / "exports" / "ripley-cl"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "shawl-ripley",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {
                    "title": {"es-CL": "Chal negro"},
                    "short_description": {"es-CL": "Chal de acrílico"},
                },
                "attributes": {},
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("shawl-ripley", "shawl"),
                "channel_mappings": {
                    "ripley": {
                        "category_code": "R060205020000",
                        "sku_seller": "LONGSEE-001",
                        "attributes": {"Marca": "LONGSEE", "imagen1": "https://cdn.example/hero.jpg"},
                    }
                },
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=export_root / "shawl-ripley.json",
            ), patch(
                "core.catalog_structure.product_dir",
                return_value=product_root,
            ):
                exported, path = export_channel_input(
                    ExportChannelInputRequest(channel="ripley-cl", product_key="shawl-ripley", price=12990)
                )

            self.assertEqual(exported["channel"], "ripley-cl")
            self.assertEqual(exported["channel_hints"]["locale"], "es_CL")
            self.assertEqual(exported["channel_hints"]["currency"], "CLP")
            self.assertEqual(exported["channel_hints"]["price"], 12990)
            self.assertEqual(exported["channel_mappings"]["ripley"]["sku_seller"], "LONGSEE-001")
            self.assertTrue(Path(path).exists())

    def test_export_includes_title_debug(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "towel-1"
            export_root = Path(temp_dir) / "exports" / "mercado-libre"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "towel-1",
                "product_type": "toalla-y-toallon",
                "sale_format": "unit",
                "units_per_pack": 2,
                "localized_texts": {
                    "title": {"es-CL": "Toalla Baño Algodón (2 Piezas)"},
                    "title_full": {"es-CL": "Toalla Baño Algodón (2 Piezas)"},
                    "short_description": {"es-CL": "Toalla de baño"},
                },
                "title_debug": {
                    "es-CL": {
                        "template": ["P", "M", "Q"],
                        "filled_slots": {"P": "Toalla Baño", "M": "Algodón", "Q": "(2 Piezas)"},
                        "polish_applied": False,
                        "polish_fallback_reason": None,
                    }
                },
                "attributes": {},
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("towel-1", "toalla-y-toallon"),
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=export_root / "towel-1.json",
            ):
                exported, _ = export_channel_input(
                    ExportChannelInputRequest(
                        channel="mercado-libre",
                        product_key="towel-1",
                    )
                )

            self.assertIn("title_debug", exported)
            self.assertEqual(
                exported["title_debug"]["es-CL"]["template"],
                ["P", "M", "Q"],
            )
            self.assertEqual(
                exported["title_debug"]["es-CL"]["filled_slots"]["P"],
                "Toalla Baño",
            )
            self.assertFalse(exported["title_debug"]["es-CL"]["polish_applied"])

    def test_export_includes_title_full_and_title_debug(self) -> None:
        """Contract: export channel-input always contains localized_texts.title_full and title_debug when present in product."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "pajamas-export"
            export_root = Path(temp_dir) / "exports" / "mercado-libre"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "pajamas-export",
                "product_type": "pajamas",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {
                    "title": {"es-CL": "Pijama Mujer (compat)"},
                    "title_full": {"es-CL": "Conjunto Pijama Mujer Polar Estampado Negra Único Térmica Otoño Invierno"},
                    "short_description": {"es-CL": "Pijama de polar"},
                },
                "title_debug": {
                    "es-CL": {
                        "template": ["P", "T", "M", "C", "Sz", "K", "S"],
                        "filled_slots": {"P": "Conjunto Pijama", "T": "Mujer"},
                    }
                },
                "attributes": {"main_material": {"value": "polar"}},
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("pajamas-export", "pajamas"),
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=export_root / "pajamas-export.json",
            ):
                exported, _ = export_channel_input(
                    ExportChannelInputRequest(
                        channel="mercado-libre",
                        product_key="pajamas-export",
                    )
                )

            # contractual fields
            self.assertIn("localized_texts", exported)
            self.assertIn("title_full", exported["localized_texts"])
            self.assertEqual(
                exported["localized_texts"]["title_full"]["es-CL"],
                "Conjunto Pijama Mujer Polar Estampado Negra Único Térmica Otoño Invierno",
            )
            self.assertIn("title_debug", exported)
            self.assertEqual(
                exported["title_debug"]["es-CL"]["template"],
                ["P", "T", "M", "C", "Sz", "K", "S"],
            )
            # backward-compat title still present
            self.assertIn("title", exported["localized_texts"])
            self.assertEqual(exported["localized_texts"]["title"]["es-CL"], "Pijama Mujer (compat)")

    def test_export_includes_catalog_structure(self) -> None:
        """Exported payload must include catalog_structure."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "cs-1"
            export_root = Path(temp_dir) / "exports" / "mercado-libre"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "cs-1",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {
                    "title": {"es-CL": "Chal"},
                },
                "attributes": {},
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("cs-1", "shawl"),
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=export_root / "cs-1.json",
            ):
                exported, _ = export_channel_input(
                    ExportChannelInputRequest(
                        channel="mercado-libre",
                        product_key="cs-1",
                    )
                )

            self.assertIn("catalog_structure", exported)
            self.assertEqual(
                exported["catalog_structure"]["category_key"],
                "shawl",
            )
            self.assertEqual(
                exported["catalog_structure"]["product_key"],
                "cs-1",
            )

    def test_export_rejects_missing_catalog_structure(self) -> None:
        """Export must fail when product lacks catalog_structure."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "bad-cs"
            export_root = Path(temp_dir) / "exports" / "mercado-libre"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "bad-cs",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {
                    "title": {"es-CL": "Chal"},
                },
                "attributes": {},
                "variants": [],
                "media_assets": [],
                # no catalog_structure
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=export_root / "bad-cs.json",
            ):
                with self.assertRaises(ExportChannelInputError):
                    export_channel_input(
                        ExportChannelInputRequest(
                            channel="mercado-libre",
                            product_key="bad-cs",
                        )
                    )


# ── Paris export tests ────────────────────────────────────────────────


class ParisExportTest(unittest.TestCase):
    """Tests for Paris channel export."""

    def _make_paris_channel_mappings(self) -> dict:
        return {
            "paris": {
                "classification": {
                    "family_id": "fam-shawl-uuid",
                    "category_id": "cat-shawl-uuid",
                    "family_name": "Accesorios vestuario",
                    "category_name": "Shawls",
                    "source": "operator",
                },
                "color_mapping_version": "1",
                "styles": [
                    {
                        "style_key": "style-1",
                        "colors": [
                            {
                                "color_key": "azul",
                                "color_label": "azul",
                                "paris_color_mapping": {
                                    "status": "mapped",
                                    "selected": {"option_id": "opt_blue_001", "label": "Azul Marino"},
                                    "confidence": 0.89,
                                },
                            }
                        ],
                    }
                ],
            }
        }

    def test_export_paris_payload(self) -> None:
        """Paris export must include all required fields."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "paris-product-1"
            export_root = Path(temp_dir) / "exports" / "paris"
            product_root.mkdir(parents=True)
            media_source = _write_local_media(product_root)
            payload = {
                "product_key": "paris-product-1",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {
                    "title": {"es-CL": "Chal Paris"},
                    "short_description": {"es-CL": "Chal para Paris"},
                },
                "attributes": {
                    "main_material": {"value": "acrylic", "raw_value": "acrylic"},
                },
                "variants": [],
                "media_assets": [
                    {
                        "asset_key": "img-1",
                        "source_path": media_source,
                        "roles": ["hero"],
                    }
                ],
                "catalog_structure": _make_cs("paris-product-1", "shawl"),
                "catalog_model": {
                    "schema_version": "2",
                    "styles": [
                        {
                            "style_key": "style-1",
                            "colors": [
                                {
                                    "color_key": "azul",
                                    "color_label": "Azul",
                                    "sizes": [],
                                }
                            ],
                        }
                    ],
                },
                "channel_mappings": self._make_paris_channel_mappings(),
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=export_root / "paris-product-1.json",
            ), patch(
                "core.catalog_structure.product_dir",
                return_value=product_root,
            ):
                exported, path = export_channel_input(
                    ExportChannelInputRequest(
                        channel="paris",
                        product_key="paris-product-1",
                    )
                )

            # Contract: channel
            self.assertEqual(exported["channel"], "paris")

            # Required fields for Paris
            self.assertEqual(exported["product_key"], "paris-product-1")
            self.assertEqual(exported["product_type"], "shawl")
            self.assertIn("catalog_model", exported)
            self.assertIn("catalog_structure", exported)
            self.assertIn("localized_texts", exported)
            self.assertIn("detail_content", exported)
            self.assertIn("media_assets", exported)
            self.assertIn("channel_mappings", exported)
            self.assertIn("paris", exported["channel_mappings"])
            self.assertIn("facts", exported)
            self.assertIn("source_product_path", exported)
            self.assertIn("exported_at", exported)

            # channel_mappings.paris structure
            paris_mapping = exported["channel_mappings"]["paris"]
            self.assertIn("styles", paris_mapping)
            self.assertEqual(len(paris_mapping["styles"]), 1)
            self.assertEqual(paris_mapping["styles"][0]["style_key"], "style-1")
            self.assertIn("colors", paris_mapping["styles"][0])
            self.assertEqual(
                paris_mapping["styles"][0]["colors"][0]["color_key"],
                "azul",
            )

            # Facts should be present
            self.assertEqual(exported["facts"]["main_material"], "acrylic")

            self.assertTrue(Path(path).exists())

    def test_export_paris_fails_without_channel_mappings_paris(self) -> None:
        """Paris export must fail when channel_mappings.paris is missing."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "paris-no-cm"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "paris-no-cm",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {"title": {"es-CL": "No CM"}},
                "attributes": {},
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("paris-no-cm", "shawl"),
                # no channel_mappings at all
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=Path(temp_dir) / "exports" / "paris" / "paris-no-cm.json",
            ):
                with self.assertRaises(ExportChannelInputError) as ctx:
                    export_channel_input(
                        ExportChannelInputRequest(
                            channel="paris",
                            product_key="paris-no-cm",
                        )
                    )
                self.assertIn("channel_mappings", str(ctx.exception))

    def test_export_paris_fails_without_paris_key(self) -> None:
        """Paris export must fail when channel_mappings exists but lacks 'paris' key."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "paris-no-key"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "paris-no-key",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {"title": {"es-CL": "No Paris Key"}},
                "attributes": {},
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("paris-no-key", "shawl"),
                "channel_mappings": {
                    "mercado-libre": {}  # paris key missing
                },
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=Path(temp_dir) / "exports" / "paris" / "paris-no-key.json",
            ):
                with self.assertRaises(ExportChannelInputError) as ctx:
                    export_channel_input(
                        ExportChannelInputRequest(
                            channel="paris",
                            product_key="paris-no-key",
                        )
                    )
                self.assertIn("channel_mappings.paris", str(ctx.exception))

    def test_export_paris_fails_with_empty_styles(self) -> None:
        """Paris export must fail when channel_mappings.paris.styles is empty."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "paris-empty-styles"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "paris-empty-styles",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {"title": {"es-CL": "Empty Styles"}},
                "attributes": {},
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("paris-empty-styles", "shawl"),
                "channel_mappings": {
                    "paris": {
                        "color_mapping_version": "1",
                        "styles": [],  # empty styles
                    }
                },
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=Path(temp_dir) / "exports" / "paris" / "paris-empty-styles.json",
            ):
                with self.assertRaises(ExportChannelInputError) as ctx:
                    export_channel_input(
                        ExportChannelInputRequest(
                            channel="paris",
                            product_key="paris-empty-styles",
                        )
                    )
                self.assertIn("styles", str(ctx.exception))

    def test_export_paris_fails_on_missing_option_id(self) -> None:
        """Paris export must fail when a color mapping lacks selected.option_id."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "paris-no-optid"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "paris-no-optid",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {"title": {"es-CL": "No OptId"}},
                "attributes": {},
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("paris-no-optid", "shawl"),
                "channel_mappings": {
                    "paris": {
                        "color_mapping_version": "1",
                        "styles": [
                            {
                                "style_key": "style-1",
                                "colors": [
                                    {
                                        "color_key": "rojo",
                                        "color_label": "Rojo",
                                        "paris_color_mapping": {
                                            "status": "unmapped",
                                            "selected": {"option_id": "", "label": ""},
                                            "confidence": 0.0,
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                },
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=Path(temp_dir) / "exports" / "paris" / "paris-no-optid.json",
            ):
                with self.assertRaises(ExportChannelInputError) as ctx:
                    export_channel_input(
                        ExportChannelInputRequest(
                            channel="paris",
                            product_key="paris-no-optid",
                        )
                    )
                self.assertIn("option_id", str(ctx.exception))
                self.assertIn("rojo", str(ctx.exception))

    def test_export_paris_fails_on_missing_option_id_key(self) -> None:
        """Paris export must fail when paris_color_mapping.selected lacks option_id key entirely."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "paris-no-optid-key"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "paris-no-optid-key",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {"title": {"es-CL": "No OptId Key"}},
                "attributes": {},
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("paris-no-optid-key", "shawl"),
                "channel_mappings": {
                    "paris": {
                        "color_mapping_version": "1",
                        "styles": [
                            {
                                "style_key": "style-1",
                                "colors": [
                                    {
                                        "color_key": "verde",
                                        "color_label": "Verde",
                                        "paris_color_mapping": {
                                            "status": "unmapped",
                                            "selected": {},  # no option_id
                                            "confidence": 0.0,
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                },
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=Path(temp_dir) / "exports" / "paris" / "paris-no-optid-key.json",
            ):
                with self.assertRaises(ExportChannelInputError) as ctx:
                    export_channel_input(
                        ExportChannelInputRequest(
                            channel="paris",
                            product_key="paris-no-optid-key",
                        )
                    )
                self.assertIn("option_id", str(ctx.exception))


    def test_export_paris_fails_on_catalog_model_alignment_mismatch(self) -> None:
        """Paris export must fail when catalog_model has colors not in channel_mappings."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "paris-mismatch"
            export_root = Path(temp_dir) / "exports" / "paris"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "paris-mismatch",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {"title": {"es-CL": "Mismatch"}},
                "attributes": {},
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("paris-mismatch", "shawl"),
                "catalog_model": {
                    "schema_version": "2",
                    "styles": [
                        {
                            "style_key": "style-1",
                            "colors": [
                                {
                                    "color_key": "azul",
                                    "color_label": "Azul",
                                    "sizes": [],
                                },
                                {
                                    "color_key": "rojo",
                                    "color_label": "Rojo",
                                    "sizes": [],
                                },
                            ],
                        }
                    ],
                },
                "channel_mappings": {
                    "paris": {
                        "classification": {
                            "family_id": "fam-shawl-uuid",
                            "category_id": "cat-shawl-uuid",
                            "family_name": "Accesorios vestuario",
                            "category_name": "Shawls",
                            "source": "operator",
                        },
                        "color_mapping_version": "1",
                        "styles": [
                            {
                                "style_key": "style-1",
                                "colors": [
                                    {
                                        "color_key": "azul",
                                        "color_label": "azul",
                                        "paris_color_mapping": {
                                            "status": "mapped",
                                            "selected": {"option_id": "opt_blue_001", "label": "Azul Marino"},
                                            "confidence": 0.89,
                                        },
                                    }
                                    # rojo is missing from channel_mappings
                                ],
                            }
                        ],
                    }
                },
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=Path(temp_dir) / "exports" / "paris" / "paris-mismatch.json",
            ):
                with self.assertRaises(ExportChannelInputError) as ctx:
                    export_channel_input(
                        ExportChannelInputRequest(
                            channel="paris",
                            product_key="paris-mismatch",
                        )
                    )
                self.assertIn("catalog_model", str(ctx.exception).lower())
                self.assertIn("rojo", str(ctx.exception))
                self.assertIn("not mapped", str(ctx.exception).lower())

    def test_export_paris_fails_without_classification(self) -> None:
        """Paris export must fail when channel_mappings.paris.classification is missing."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "paris-no-class"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "paris-no-class",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {"title": {"es-CL": "No Class"}},
                "attributes": {},
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("paris-no-class", "shawl"),
                "channel_mappings": {
                    "paris": {
                        "color_mapping_version": "1",
                        "styles": [
                            {
                                "style_key": "style-1",
                                "colors": [
                                    {
                                        "color_key": "azul",
                                        "color_label": "azul",
                                        "paris_color_mapping": {
                                            "status": "mapped",
                                            "selected": {"option_id": "opt_blue_001", "label": "Azul Marino"},
                                            "confidence": 0.89,
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                },
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=Path(temp_dir) / "exports" / "paris" / "paris-no-class.json",
            ):
                with self.assertRaises(ExportChannelInputError) as ctx:
                    export_channel_input(
                        ExportChannelInputRequest(
                            channel="paris",
                            product_key="paris-no-class",
                        )
                    )
                self.assertIn("classification", str(ctx.exception))

    def test_export_paris_fails_without_classification_family_id(self) -> None:
        """Paris export must fail when classification is missing family_id."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "paris-no-fam"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "paris-no-fam",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {"title": {"es-CL": "No FamId"}},
                "attributes": {},
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("paris-no-fam", "shawl"),
                "channel_mappings": {
                    "paris": {
                        "classification": {
                            "family_id": "",
                            "category_id": "cat-shawl-uuid",
                            "family_name": "Accesorios vestuario",
                            "category_name": "Shawls",
                            "source": "operator",
                        },
                        "color_mapping_version": "1",
                        "styles": [
                            {
                                "style_key": "style-1",
                                "colors": [
                                    {
                                        "color_key": "azul",
                                        "color_label": "azul",
                                        "paris_color_mapping": {
                                            "status": "mapped",
                                            "selected": {"option_id": "opt_blue_001", "label": "Azul Marino"},
                                            "confidence": 0.89,
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                },
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=Path(temp_dir) / "exports" / "paris" / "paris-no-fam.json",
            ):
                with self.assertRaises(ExportChannelInputError) as ctx:
                    export_channel_input(
                        ExportChannelInputRequest(
                            channel="paris",
                            product_key="paris-no-fam",
                        )
                    )
                self.assertIn("family_id", str(ctx.exception))

    def test_export_paris_fails_without_classification_category_id(self) -> None:
        """Paris export must fail when classification is missing category_id."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "paris-no-cat"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "paris-no-cat",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {"title": {"es-CL": "No CatId"}},
                "attributes": {},
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("paris-no-cat", "shawl"),
                "channel_mappings": {
                    "paris": {
                        "classification": {
                            "family_id": "fam-shawl-uuid",
                            "category_id": "",
                            "family_name": "Accesorios vestuario",
                            "category_name": "",
                            "source": "operator",
                        },
                        "color_mapping_version": "1",
                        "styles": [
                            {
                                "style_key": "style-1",
                                "colors": [
                                    {
                                        "color_key": "azul",
                                        "color_label": "azul",
                                        "paris_color_mapping": {
                                            "status": "mapped",
                                            "selected": {"option_id": "opt_blue_001", "label": "Azul Marino"},
                                            "confidence": 0.89,
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                },
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=Path(temp_dir) / "exports" / "paris" / "paris-no-cat.json",
            ):
                with self.assertRaises(ExportChannelInputError) as ctx:
                    export_channel_input(
                        ExportChannelInputRequest(
                            channel="paris",
                            product_key="paris-no-cat",
                        )
                    )
                self.assertIn("category_id", str(ctx.exception))

    def test_export_paris_includes_compiled_attributes_block(self) -> None:
        """Paris export must include paris_compiled_attributes with correct structure."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "paris-compiled"
            export_root = Path(temp_dir) / "exports" / "paris"
            product_root.mkdir(parents=True)
            media_source = _write_local_media(product_root)
            payload = {
                "product_key": "paris-compiled",
                "product_type": "cleaning-wipes",
                "sale_format": "unit",
                "units_per_pack": 80,
                "localized_texts": {
                    "title": {"es-CL": "Toallitas Limpiadoras"},
                    "short_description": {"es-CL": "Toallitas de cocina"},
                },
                "attributes": {
                    "brand": {"value": "Genérica"},
                    "model": {"value": "80pcs"},
                    "main_material": {"value": "nonwoven"},
                    "color": {"value": "white"},
                    "usage_hint": {"value": "cocina"},
                    "size_scheme_hint": {"value": "one_size"},
                    "likely_product_form": {"value": "wipes"},
                },
                "variants": [],
                "media_assets": [
                    {
                        "asset_key": "img-1",
                        "source_path": media_source,
                        "roles": ["hero"],
                    }
                ],
                "catalog_structure": _make_cs("paris-compiled", "cleaning-wipes"),
                "catalog_model": {
                    "schema_version": "2",
                    "styles": [
                        {
                            "style_key": "style-1",
                            "colors": [
                                {
                                    "color_key": "Blanco",
                                    "color_label": "Blanco",
                                    "sizes": [],
                                }
                            ],
                        }
                    ],
                },
                "channel_mappings": {
                    "paris": {
                        "classification": {
                            "family_id": "fam-wipes-uuid",
                            "category_id": "cat-wipes-uuid",
                        },
                        "color_mapping_version": "1",
                        "styles": [
                            {
                                "style_key": "style-1",
                                "colors": [
                                    {
                                        "color_key": "Blanco",
                                        "color_label": "Blanco",
                                        "paris_color_mapping": {
                                            "status": "mapped",
                                            "selected": {
                                                "option_id": "opt_white_001",
                                                "label": "Blanco",
                                            },
                                            "confidence": 0.95,
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                },
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=export_root / "paris-compiled.json",
            ), patch(
                "core.catalog_structure.product_dir",
                return_value=product_root,
            ):
                exported, _ = export_channel_input(
                    ExportChannelInputRequest(
                        channel="paris",
                        product_key="paris-compiled",
                    )
                )

            # Verify paris_compiled_attributes block exists
            cm_paris = exported["channel_mappings"]["paris"]
            self.assertIn("paris_compiled_attributes", cm_paris)
            compiled = cm_paris["paris_compiled_attributes"]

            # Structure
            self.assertIn("product_attributes", compiled)
            self.assertIn("variant_attribute_schemas", compiled)
            self.assertIn("unresolved_product_attributes", compiled)
            self.assertIn("unresolved_variant_attribute_schemas", compiled)
            self.assertIn("compiled_at", compiled)
            self.assertIn("compiler", compiled)
            self.assertEqual(
                compiled["compiler"],
                "product-core export channel-input --channel paris",
            )

            # product_attributes is empty (color is variant-only, others unresolved)
            self.assertEqual(len(compiled["product_attributes"]), 0)
            # variant_attribute_schemas still includes color
            schemas = compiled["variant_attribute_schemas"]

            # unresolved_product_attributes: brand, model, main_material
            unresolved_attrs = compiled["unresolved_product_attributes"]
            source_keys = {a["source_key"] for a in unresolved_attrs}
            self.assertIn("brand", source_keys)
            self.assertIn("model", source_keys)
            self.assertIn("main_material", source_keys)
            for attr in unresolved_attrs:
                self.assertIn("source_key", attr)
                self.assertIn("value", attr)
                self.assertIn("type", attr)
                self.assertNotIn("id", attr)

            # variant_attribute_schemas: only color (real UUID) goes here
            self.assertEqual(len(compiled["variant_attribute_schemas"]), 1)
            self.assertEqual(compiled["variant_attribute_schemas"][0]["axis"], "color")
            self.assertEqual(compiled["variant_attribute_schemas"][0]["attribute_id"], "705bb298-6558-425c-9a4c-3e1b65c73060")

            # unresolved_variant_attribute_schemas: empty (no size axis for cleaning-wipes)
            self.assertEqual(len(compiled["unresolved_variant_attribute_schemas"]), 0)

    def test_export_paris_compiled_block_excludes_internal_semantics(self) -> None:
        """Internal semantics facts (usage_hint, size_scheme_hint, likely_product_form) must NOT appear."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "paris-semantics"
            export_root = Path(temp_dir) / "exports" / "paris"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "paris-semantics",
                "product_type": "cleaning-wipes",
                "sale_format": "unit",
                "units_per_pack": 80,
                "localized_texts": {"title": {"es-CL": "Test"}},
                "attributes": {
                    "brand": {"value": "TestBrand"},
                    "usage_hint": {"value": "for cleaning"},
                    "size_scheme_hint": {"value": "one_size"},
                    "likely_product_form": {"value": "wipes"},
                },
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("paris-semantics", "cleaning-wipes"),
                "catalog_model": {
                    "schema_version": "2",
                    "styles": [
                        {
                            "style_key": "style-1",
                            "colors": [
                                {
                                    "color_key": "Blanco",
                                    "color_label": "Blanco",
                                    "sizes": [],
                                }
                            ],
                        }
                    ],
                },
                "channel_mappings": {
                    "paris": {
                        "classification": {
                            "family_id": "fam-wipes-uuid",
                            "category_id": "cat-wipes-uuid",
                        },
                        "color_mapping_version": "1",
                        "styles": [
                            {
                                "style_key": "style-1",
                                "colors": [
                                    {
                                        "color_key": "Blanco",
                                        "color_label": "Blanco",
                                        "paris_color_mapping": {
                                            "status": "mapped",
                                            "selected": {
                                                "option_id": "opt_white_001",
                                                "label": "Blanco",
                                            },
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                },
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=export_root / "paris-semantics.json",
            ), patch(
                "core.catalog_structure.product_dir",
                return_value=product_root,
            ):
                exported, _ = export_channel_input(
                    ExportChannelInputRequest(
                        channel="paris",
                        product_key="paris-semantics",
                    )
                )

            compiled = exported["channel_mappings"]["paris"]["paris_compiled_attributes"]

            # Brand should appear in unresolved_product_attributes (not product_attributes)
            unresolved_attrs = compiled["unresolved_product_attributes"]
            unresolved_source_keys = {a["source_key"] for a in unresolved_attrs}
            self.assertIn("brand", unresolved_source_keys)

            # Internal semantics must NOT appear anywhere in the compiled block
            for list_key in ["product_attributes", "unresolved_product_attributes"]:
                for attr in compiled.get(list_key, []):
                    self.assertNotIn("usage_hint", str(attr.get("source_key", attr.get("id", ""))))
                    self.assertNotIn("size_scheme_hint", str(attr.get("source_key", attr.get("id", ""))))
                    self.assertNotIn("likely_product_form", str(attr.get("source_key", attr.get("id", ""))))
                    self.assertNotIn("product_form", str(attr.get("source_key", attr.get("id", ""))))

    def test_export_paris_fails_without_product_type_mapping(self) -> None:
        """Paris export must fail when product_type has no Paris attribute mapping."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "paris-unmapped"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "paris-unmapped",
                "product_type": "unknown-product-type",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {"title": {"es-CL": "Unknown"}},
                "attributes": {},
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("paris-unmapped", "unknown-product-type"),
                "channel_mappings": {
                    "paris": {
                        "classification": {
                            "family_id": "fam-unknown",
                            "category_id": "cat-unknown",
                        },
                        "color_mapping_version": "1",
                        "styles": [
                            {
                                "style_key": "style-1",
                                "colors": [
                                    {
                                        "color_key": "azul",
                                        "color_label": "azul",
                                        "paris_color_mapping": {
                                            "status": "mapped",
                                            "selected": {
                                                "option_id": "opt_blue_001",
                                                "label": "Azul",
                                            },
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                },
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=Path(temp_dir) / "exports" / "paris" / "paris-unmapped.json",
            ):
                with self.assertRaises(ExportChannelInputError) as ctx:
                    export_channel_input(
                        ExportChannelInputRequest(
                            channel="paris",
                            product_key="paris-unmapped",
                        )
                    )
                self.assertIn("no Paris attribute mapping", str(ctx.exception))
                self.assertIn("unknown-product-type", str(ctx.exception))

    def test_export_paris_includes_price_in_channel_hints(self) -> None:
        """Paris export must include price in channel_hints when ExportChannelInputRequest.price is set."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "paris-priced"
            export_root = Path(temp_dir) / "exports" / "paris"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "paris-priced",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {"title": {"es-CL": "Chal con precio"}},
                "attributes": {},
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("paris-priced", "shawl"),
                "catalog_model": {
                    "schema_version": "2",
                    "styles": [
                        {
                            "style_key": "style-1",
                            "colors": [
                                {
                                    "color_key": "azul",
                                    "color_label": "Azul",
                                    "sizes": [],
                                }
                            ],
                        }
                    ],
                },
                "channel_mappings": {
                    "paris": {
                        "classification": {
                            "family_id": "fam-shawl-uuid",
                            "category_id": "cat-shawl-uuid",
                        },
                        "color_mapping_version": "1",
                        "styles": [
                            {
                                "style_key": "style-1",
                                "colors": [
                                    {
                                        "color_key": "azul",
                                        "color_label": "azul",
                                        "paris_color_mapping": {
                                            "status": "mapped",
                                            "selected": {"option_id": "opt_blue_001", "label": "Azul Marino"},
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                },
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=export_root / "paris-priced.json",
            ), patch(
                "core.catalog_structure.product_dir",
                return_value=product_root,
            ):
                exported, _ = export_channel_input(
                    ExportChannelInputRequest(
                        channel="paris",
                        product_key="paris-priced",
                        price=12990,
                    )
                )

            hints = exported.get("channel_hints", {})
            self.assertIn("price", hints)
            self.assertEqual(hints["price"], 12990)


if __name__ == "__main__":
    unittest.main()


# ── Walmart Chile export tests ──────────────────────────────────────────

class WalmartClExportTest(unittest.TestCase):
    def test_export_walmart_cl_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "shawl-1"
            export_root = Path(temp_dir) / "exports" / "walmart-cl"
            product_root.mkdir(parents=True)
            media_source = _write_local_media(product_root)
            payload = {
                "product_key": "shawl-1",
                "product_type": "shawl",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {
                    "title": {"es-CL": "Chal negro", "zh-CN": "黑色披肩"},
                    "short_description": {"es-CL": "Chal de acrílico"},
                },
                "attributes": {
                    "main_material": {"value": "acrylic", "raw_value": "acrylic"},
                    "color": {"value": "black", "raw_value": "black"},
                },
                "variants": [],
                "media_assets": [
                    {
                        "asset_key": "img-1",
                        "source_path": media_source,
                        "roles": ["hero"],
                    }
                ],
                "catalog_structure": _make_cs("shawl-1", "shawl"),
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=export_root / "shawl-1.json",
            ), patch(
                "core.catalog_structure.product_dir",
                return_value=product_root,
            ):
                exported, path = export_channel_input(
                    ExportChannelInputRequest(
                        channel="walmart-cl",
                        product_key="shawl-1",
                    )
                )

            # Contract: standard fields present
            self.assertEqual(exported["channel"], "walmart-cl")
            self.assertEqual(exported["product_key"], "shawl-1")
            self.assertEqual(exported["product_type"], "shawl")
            self.assertIn("localized_texts", exported)
            self.assertIn("facts", exported)
            self.assertIn("media_assets", exported)
            self.assertIn("variant_candidates", exported)
            self.assertIn("channel_hints", exported)
            self.assertIn("exported_at", exported)

            # Contract: walmart-cl channel hints
            hints = exported["channel_hints"]
            self.assertIn("category_path_hint", hints)
            self.assertIn("Blankets & Throws", hints["category_path_hint"])

            self.assertTrue(Path(path).exists())

    def test_export_walmart_cl_fields_preserved(self) -> None:
        """Verify all standard channel-input fields survive the walmart-cl export."""
        with tempfile.TemporaryDirectory() as temp_dir:
            product_root = Path(temp_dir) / "state" / "products" / "leggings-1"
            export_root = Path(temp_dir) / "exports" / "walmart-cl"
            product_root.mkdir(parents=True)
            payload = {
                "product_key": "leggings-1",
                "product_type": "leggings",
                "sale_format": "unit",
                "units_per_pack": 1,
                "localized_texts": {
                    "title": {"es-CL": "Leggings Mujer"},
                    "short_description": {"es-CL": "Leggings de algodón"},
                },
                "title_debug": {
                    "es-CL": {"template": ["P", "T"], "filled_slots": {"P": "Leggings", "T": "Mujer"}},
                },
                "detail_content": {
                    "es-CL": {
                        "pdp_summary": "Leggings cómodos",
                        "feature_bullets": ["Algodón", "Elástico"],
                    }
                },
                "detail_debug": {
                    "es-CL": {"profile": "leggings", "used_facts": ["color"]},
                },
                "attributes": {
                    "main_material": {"value": "cotton"},
                    "color": {"value": "black"},
                },
                "variants": [],
                "media_assets": [],
                "catalog_structure": _make_cs("leggings-1", "leggings"),
            }
            (product_root / "product.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with patch(
                "runtime.product_store.product_json_path",
                return_value=product_root / "product.json",
            ), patch(
                "runtime.export_store.channel_export_path",
                return_value=export_root / "leggings-1.json",
            ):
                exported, _ = export_channel_input(
                    ExportChannelInputRequest(
                        channel="walmart-cl",
                        product_key="leggings-1",
                    )
                )

            # Contract: walmart-cl category hint
            self.assertEqual(
                exported["channel_hints"]["category_path_hint"],
                "Chile > Clothing > Women's Clothing > Leggings",
            )
            # Fields present
            self.assertIn("localized_texts", exported)
            self.assertIn("title_debug", exported)
            self.assertIn("detail_content", exported)
            self.assertIn("detail_debug", exported)
            self.assertEqual(
                exported["localized_texts"]["title"]["es-CL"],
                "Leggings Mujer",
            )
