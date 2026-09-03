from __future__ import annotations

import unittest
from typing import Any

from core.paris_color_mapping_store import (
    upsert_paris_color_mapping,
    get_paris_color_mapping,
    mark_stale_if_revision_changed,
)


def _make_minimal_product(styles: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    product: dict[str, Any] = {
        "product_key": "test-1",
        "channel_mappings": {},
    }
    if styles:
        product["channel_mappings"]["paris"] = {
            "color_mapping_version": "1",
            "color_options_snapshot": {},
            "styles": styles,
        }
    return product


def _make_mapping_payload(**overrides: Any) -> dict[str, Any]:
    base = {
        "color_key": "azul",
        "color_label": "azul",
        "paris_color_mapping": {
            "status": "mapped",
            "selected": {"option_id": "blue-1", "label": "Azul Marino"},
            "confidence": 0.89,
            "reason": "palette_match",
            "candidates": [
                {"option_id": "blue-1", "label": "Azul Marino", "score": 0.89},
            ],
            "analysis": {
                "hero_assets_used": ["a1"],
                "detail_assets_used": [],
                "background_white_pct": 10.0,
                "dominant_colors": [{"name": "Azul", "pct": 80.0}],
                "media_revision": "sha1:v1",
            },
            "inference": {
                "engine": "local-llm",
                "model": "test-model",
                "inferred_at": "2026-07-08T10:00:00+08:00",
            },
        },
    }
    base.update(overrides)
    return base


class ParisColorMappingStoreTest(unittest.TestCase):
    """Task 4: Paris color mapping persistence at style->color level."""

    def test_upsert_first_mapping(self) -> None:
        """Writing first mapping creates channel_mappings.paris.styles structure."""
        product = _make_minimal_product()
        payload = _make_mapping_payload()

        result = upsert_paris_color_mapping(product, "style-1", "azul", payload)

        self.assertIn("channel_mappings", result)
        self.assertIn("paris", result["channel_mappings"])
        paris = result["channel_mappings"]["paris"]
        self.assertEqual(paris["color_mapping_version"], "1")
        self.assertEqual(len(paris["styles"]), 1)
        self.assertEqual(paris["styles"][0]["style_key"], "style-1")
        self.assertEqual(len(paris["styles"][0]["colors"]), 1)
        self.assertEqual(
            paris["styles"][0]["colors"][0]["paris_color_mapping"]["status"],
            "mapped",
        )

    def test_upsert_updates_existing_entry(self) -> None:
        """Writing to same style_key + color_key updates in place."""
        product = _make_minimal_product()
        payload1 = _make_mapping_payload(color_key="azul")
        product = upsert_paris_color_mapping(product, "style-1", "azul", payload1)

        payload2 = _make_mapping_payload(
            color_key="azul",
            paris_color_mapping={
                "status": "needs_review",
                "selected": {"option_id": "blue-2", "label": "Azul [ 400 ]"},
                "confidence": 0.55,
                "reason": "updated",
                "candidates": [],
                "analysis": {"media_revision": "sha1:v2"},
                "inference": {"engine": "local-llm", "model": "test-model",
                              "inferred_at": "2026-07-08T11:00:00+08:00"},
            },
        )
        result = upsert_paris_color_mapping(product, "style-1", "azul", payload2)

        paris = result["channel_mappings"]["paris"]
        color_node = paris["styles"][0]["colors"][0]
        self.assertEqual(color_node["paris_color_mapping"]["status"], "needs_review")
        self.assertEqual(len(paris["styles"][0]["colors"]), 1)  # still 1 entry

    def test_multiple_colors_same_style(self) -> None:
        """Multiple colors under same style are stored as separate entries."""
        product = _make_minimal_product()
        product = upsert_paris_color_mapping(
            product, "style-1", "azul", _make_mapping_payload(color_key="azul"))
        product = upsert_paris_color_mapping(
            product, "style-1", "rojo", _make_mapping_payload(color_key="rojo"))

        paris = product["channel_mappings"]["paris"]
        self.assertEqual(len(paris["styles"][0]["colors"]), 2)

    def test_multiple_styles(self) -> None:
        """Multiple styles each have their own color array."""
        product = _make_minimal_product()
        product = upsert_paris_color_mapping(
            product, "style-1", "azul", _make_mapping_payload(color_key="azul"))
        product = upsert_paris_color_mapping(
            product, "style-2", "rojo", _make_mapping_payload(color_key="rojo"))

        paris = product["channel_mappings"]["paris"]
        self.assertEqual(len(paris["styles"]), 2)

    def test_get_mapping_returns_none_when_missing(self) -> None:
        """get_paris_color_mapping returns None for non-existent mapping."""
        product = _make_minimal_product()
        result = get_paris_color_mapping(product, "style-1", "azul")
        self.assertIsNone(result)

    def test_get_mapping_finds_existing(self) -> None:
        """get_paris_color_mapping returns the correct mapping."""
        product = _make_minimal_product()
        payload = _make_mapping_payload()
        product = upsert_paris_color_mapping(product, "style-1", "azul", payload)
        result = get_paris_color_mapping(product, "style-1", "azul")
        self.assertIsNotNone(result)
        self.assertEqual(result["paris_color_mapping"]["status"], "mapped")

    def test_mark_stale_when_revision_changed(self) -> None:
        """mark_stale_if_revision_changed sets status to stale when revision differs."""
        existing = {
            "status": "mapped",
            "analysis": {"media_revision": "sha1:v1"},
            "selected": {"option_id": "blue-1", "label": "Azul Marino"},
        }
        result = mark_stale_if_revision_changed(existing, "sha1:v2")
        self.assertEqual(result["status"], "stale")
        # Selected preserved
        self.assertEqual(result["selected"]["option_id"], "blue-1")

    def test_mark_stale_no_change_when_same(self) -> None:
        """mark_stale_if_revision_changed keeps status when revision matches."""
        existing = {
            "status": "mapped",
            "analysis": {"media_revision": "sha1:v1"},
        }
        result = mark_stale_if_revision_changed(existing, "sha1:v1")
        self.assertEqual(result["status"], "mapped")

    def test_color_key_contract_raw_not_composite(self) -> None:
        """color_key in stored mapping equals the raw catalog_model color_key."""
        product = _make_minimal_product()
        payload = _make_mapping_payload(
            color_key="azul",
            paris_color_mapping={
                "status": "mapped",
                "selected": {"option_id": "blue-1", "label": "Azul Marino"},
                "confidence": 0.85,
                "reason": "test",
                "candidates": [],
                "analysis": {"media_revision": "sha1:v1"},
                "inference": {"engine": "test", "model": "test",
                              "inferred_at": "now"},
            },
        )
        upsert_paris_color_mapping(product, "style-1", "azul", payload)
        stored = get_paris_color_mapping(product, "style-1", "azul")
        self.assertIsNotNone(stored)
        # The color_key stored must be the raw "azul", not "style-1--azul"
        self.assertEqual(stored["color_key"], "azul")
        # Verify it's NOT composite
        self.assertNotIn("--", stored["color_key"],
                         "color_key must NOT contain composite style--color separator")


if __name__ == "__main__":
    unittest.main()
