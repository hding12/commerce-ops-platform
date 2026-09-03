from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from walmart_ops.core.feed_builder import (
    FeedBuilderError,
    MAX_WALMART_ITEM_IMAGES,
    _map_facts_to_attributes,
    build_feed_payload,
)
from walmart_ops.runtime.listing_draft_store import ListingDraftStore


class FeedBuilderUnitTest(unittest.TestCase):
    # ── _map_facts_to_attributes ───────────────────────────────────────

    def test_map_facts_skips_internal_keys(self) -> None:
        facts = {
            "sale_format": "unit",
            "units_per_pack": 1,
            "color": "black",
            "main_material": "acrylic",
            "gtin": "123",
        }
        attrs = _map_facts_to_attributes(facts)
        names = [a["name"] for a in attrs]
        self.assertIn("color", names)
        self.assertIn("main_material", names)
        self.assertNotIn("sale_format", names)
        self.assertNotIn("units_per_pack", names)
        self.assertNotIn("gtin", names)

    def test_map_facts_skips_none(self) -> None:
        attrs = _map_facts_to_attributes({"color": None, "size": "M"})
        self.assertEqual(len(attrs), 1)
        self.assertEqual(attrs[0]["name"], "size")

    def test_map_facts_empty(self) -> None:
        self.assertEqual(_map_facts_to_attributes({}), [])


class FeedBuilderIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-feed-test"
        self.draft = {
            "product_key": "shawl-test-001",
            "product_type": "shawl",
            "feed_type": "MP_ITEM_INTL",
            "category_path": "Home > Home Decor > Blankets & Throws",
            "projection": {
                "title": "Chal de acrílico negro",
                "short_description": "Chal de acrílico para mujer",
                "features": ["Algodón", "Elástico"],
                "description": "Chal suave y abrigador.",
            },
            "item_identifiers": {
                "sku": "shawl-test-001",
                "gtin": "1234567890123",
                "upc": None,
            },
            "media_references": [
                {"asset_key": "img-1", "source_path": "/tmp/hero.png", "is_hero": True},
            ],
            "channel_hints": {
                "price_target_hint": 19990,
            },
            "_raw_facts": {
                "color": "black",
                "main_material": "acrylic",
                "pattern": "geometric",
                "sale_format": "unit",
            },
            "spec": {
                "product_type": "shawl",
                "spec_version": "4.1",
            },
            "submission_readiness": {
                "price_ready": True,
                "category_spec_ready": True,
                "image_set_ready": True,
                "blocking_reasons": [],
            },
        }

    def _write_draft(self) -> None:
        store = ListingDraftStore(self.store_key, workspace_dir=str(self.temp_dir))
        store.write("shawl-test-001", self.draft)

    def test_build_feed_from_store(self) -> None:
        self._write_draft()
        payload = build_feed_payload("shawl-test-001", self.store_key, None, str(self.temp_dir))

        self.assertEqual(payload["feed_type"], "MP_ITEM_INTL")
        self.assertEqual(payload["source_draft_key"], "shawl-test-001")
        self.assertIn("built_at", payload)

        items = payload["items"]
        self.assertEqual(len(items), 1)
        item = items[0]

        self.assertEqual(item["sku"], "shawl-test-001")
        self.assertEqual(item["product_name"], "Chal de acrílico negro")
        self.assertEqual(item["long_description"], "Chal suave y abrigador.")
        self.assertEqual(item["key_features"], ["Algodón", "Elástico"])
        self.assertEqual(item["product_id"], "1234567890123")
        self.assertEqual(item["product_id_type"], "GTIN")
        self.assertEqual(item["category"]["path"], "Home > Home Decor > Blankets & Throws")
        self.assertEqual(item["price"]["amount"], 19990)
        self.assertEqual(item["price"]["currency"], "CLP")

    def test_build_feed_from_dict(self) -> None:
        payload = build_feed_payload("x", self.store_key, str(self.temp_dir), draft=self.draft)
        self.assertEqual(payload["items"][0]["sku"], "shawl-test-001")

    def test_build_feed_attributes_filtered(self) -> None:
        self._write_draft()
        payload = build_feed_payload("shawl-test-001", self.store_key, None, str(self.temp_dir))
        attrs = payload["items"][0]["attributes"]
        names = [a["name"] for a in attrs]
        self.assertIn("color", names)
        self.assertIn("main_material", names)
        self.assertNotIn("sale_format", names)

    def test_build_feed_images(self) -> None:
        self._write_draft()
        payload = build_feed_payload("shawl-test-001", self.store_key, None, str(self.temp_dir))
        images = payload["items"][0]["images"]
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0]["asset_key"], "img-1")

    def test_build_feed_missing_draft(self) -> None:
        with self.assertRaises(FeedBuilderError):
            build_feed_payload("nonexistent", self.store_key, str(self.temp_dir))

    def test_build_feed_empty_title_raises(self) -> None:
        bad_draft = dict(self.draft)
        bad_draft["projection"] = {"title": "", "features": []}
        with self.assertRaises(FeedBuilderError):
            build_feed_payload("x", self.store_key, str(self.temp_dir), draft=bad_draft)

    def test_build_feed_uses_upc_when_no_gtin(self) -> None:
        draft = dict(self.draft)
        draft["item_identifiers"] = {"sku": "s1", "gtin": None, "upc": "0987654321"}
        payload = build_feed_payload("x", self.store_key, str(self.temp_dir), draft=draft)
        item = payload["items"][0]
        self.assertEqual(item["product_id"], "0987654321")
        self.assertEqual(item["product_id_type"], "UPC")

    def test_build_feed_missing_price_blocks(self) -> None:
        draft = dict(self.draft)
        draft["channel_hints"] = {"price_target_hint": None}
        with self.assertRaises(FeedBuilderError) as ctx:
            build_feed_payload("x", self.store_key, str(self.temp_dir), draft=draft)
        self.assertIn("price amount", str(ctx.exception))

    def test_build_feed_missing_category_blocks(self) -> None:
        draft = dict(self.draft)
        draft["category_path"] = ""
        with self.assertRaises(FeedBuilderError) as ctx:
            build_feed_payload("x", self.store_key, str(self.temp_dir), draft=draft)
        self.assertIn("category_path", str(ctx.exception))

    def test_build_feed_missing_spec_blocks(self) -> None:
        draft = dict(self.draft)
        draft["spec"] = {"product_type": None, "spec_version": None}
        with self.assertRaises(FeedBuilderError) as ctx:
            build_feed_payload("x", self.store_key, str(self.temp_dir), draft=draft)
        self.assertIn("spec.product_type", str(ctx.exception))
        self.assertIn("spec.spec_version", str(ctx.exception))

    def test_build_feed_blocks_too_many_images(self) -> None:
        draft = dict(self.draft)
        draft["media_references"] = [
            {"asset_key": f"img-{i}", "source_path": f"/tmp/{i}.png", "is_hero": i == 0}
            for i in range(MAX_WALMART_ITEM_IMAGES + 1)
        ]
        with self.assertRaises(FeedBuilderError) as ctx:
            build_feed_payload("x", self.store_key, str(self.temp_dir), draft=draft)
        self.assertIn("Too many images", str(ctx.exception))

    def test_build_feed_requires_hero(self) -> None:
        draft = dict(self.draft)
        draft["media_references"] = [
            {"asset_key": "img-1", "source_path": "/tmp/a.png", "is_hero": False},
        ]
        with self.assertRaises(FeedBuilderError) as ctx:
            build_feed_payload("x", self.store_key, str(self.temp_dir), draft=draft)
        self.assertIn("hero image", str(ctx.exception))

    # ── Readiness-based gating tests ───────────────────────────────────

    def test_build_feed_fails_when_category_spec_not_ready(self) -> None:
        """build_feed_payload must reject drafts where category_spec_ready is False."""
        draft = dict(self.draft)
        draft["submission_readiness"] = {
            "price_ready": True,
            "category_spec_ready": False,
            "image_set_ready": True,
            "blocking_reasons": ["category/spec not confirmed"],
        }
        # Remove old blocker fields so we isolate the readiness check
        draft["category_path"] = "Home > Test"
        draft["spec"] = {"product_type": "TEST", "spec_version": "1.0"}
        with self.assertRaises(FeedBuilderError) as ctx:
            build_feed_payload("x", self.store_key, str(self.temp_dir), draft=draft)
        self.assertIn("category/spec", str(ctx.exception).lower())

    def test_build_feed_fails_when_price_not_ready(self) -> None:
        """build_feed_payload must reject drafts where price_ready is False
        even when category/spec and images are otherwise ready."""
        draft = dict(self.draft)
        draft["submission_readiness"] = {
            "price_ready": False,
            "category_spec_ready": True,
            "image_set_ready": True,
            "blocking_reasons": ["price missing"],
        }
        with self.assertRaises(FeedBuilderError) as ctx:
            build_feed_payload("x", self.store_key, str(self.temp_dir), draft=draft)
        self.assertIn("price", str(ctx.exception).lower())

    def test_build_feed_passes_when_all_ready(self) -> None:
        """build_feed_payload must pass when all three readiness flags are True."""
        draft = dict(self.draft)
        draft["submission_readiness"] = {
            "price_ready": True,
            "category_spec_ready": True,
            "image_set_ready": True,
            "blocking_reasons": [],
        }
        draft["image_selection_plan"] = {
            "status": "ready",
            "max_images": 20,
            "selected_asset_keys": ["img-1"],
            "dropped_asset_keys": [],
        }
        # This should not raise
        payload = build_feed_payload("x", self.store_key, str(self.temp_dir), draft=draft)
        self.assertIn("items", payload)

    def test_build_feed_fails_when_all_unresolved(self) -> None:
        """Must fail with specific messages when all readiness flags are False."""
        draft = dict(self.draft)
        draft["submission_readiness"] = {
            "price_ready": False,
            "category_spec_ready": False,
            "image_set_ready": False,
            "blocking_reasons": [],
        }
        with self.assertRaises(FeedBuilderError) as ctx:
            build_feed_payload("x", self.store_key, str(self.temp_dir), draft=draft)
        msg = str(ctx.exception).lower()
        # Should mention the first blocker (category/spec)
        self.assertIn("category/spec", msg)

    def test_build_feed_raw_contract_returns_json_transport(self) -> None:
        draft = dict(self.draft)
        draft["item_identifiers"] = {
            "sku": "shawl-test-001",
            "gtin": "00202651560180",
            "upc": None,
        }
        draft["walmart_raw_contract"] = {
            "orderable": {
                "countryOfOriginAssembly": ["CN - China"],
                "sellerWarrantyCondition": "Uso normal solamente.",
                "pricePerUnit": {
                    "pricePerUnitQuantity": 1,
                    "pricePerUnitUom": "un",
                },
                "shippingDimensionsHeight": {"measure": 10, "unit": "cm"},
                "mainImageUrl": "https://i.example.com/hero.png",
                "ShippingDimensionsWidth": {"measure": 20, "unit": "cm"},
                "warrantyText": "Garantía del vendedor de 6 meses.",
                "brand": "Sin marca",
                "ShippingDimensionsDepth": {"measure": 30, "unit": "cm"},
                "sellerWarranty": "Garantía del vendedor de 6 meses.",
                "ShippingWeight": 1,
                "productSecondaryImageURL": ["https://i.example.com/detail.png"],
                "sellerWarrantyPeriod": 6,
                "condition": "Nuevo",
                "manufacturer": "Sin marca",
            },
            "visible": {
                "branch": "Vestuario",
                "data": {
                    "color": ["Negro"],
                    "gender": "Mujer",
                    "material": ["Acrílico"],
                    "modelNumber": "shawl-test-001",
                },
            },
        }

        payload = build_feed_payload("x", self.store_key, str(self.temp_dir), draft=draft)
        self.assertEqual(payload["transport_format"], "json")
        item = payload["items"][0]
        self.assertIn("Orderable", item)
        self.assertIn("Visible", item)
        self.assertEqual(item["Orderable"]["productIdentifiers"]["productId"], "00202651560180")
        self.assertEqual(item["Orderable"]["price"], 19990)
        self.assertEqual(item["Visible"]["Vestuario"]["gender"], "Mujer")


if __name__ == "__main__":
    unittest.main()
