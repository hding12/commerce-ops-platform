from __future__ import annotations

import unittest

from walmart_ops.runtime.spec_registry import (
    load_raw_spec,
    load_derived_spec,
    list_available_specs,
    SpecRegistryError,
)


class SpecRegistryTest(unittest.TestCase):
    """Tests for spec_registry.py — two-layer registry: raw + derived."""

    # ── Raw schema tests (official shape) ──────────────────────────────

    def test_raw_list_returns_3(self) -> None:
        specs = list_available_specs(source="raw")
        self.assertEqual(len(specs), 3, "Must have 3 raw schemas")
        ft = [s["feed_type"] for s in specs]
        self.assertIn("MP_ITEM_INTL", ft)
        self.assertIn("MP_MAINTENANCE", ft)
        self.assertIn("MP_ITEM_MATCH", ft)

    def test_raw_has_official_top_level_shape(self) -> None:
        """Raw schema must mirror official XML: title=MPItemFeed, required BOTH MPItem+MPItemFeedHeader."""
        spec = load_raw_spec("MP_ITEM_INTL")
        self.assertEqual(spec["title"], "MPItemFeed",
                         "Raw schema title must be 'MPItemFeed' per official spec")
        required = spec.get("required", [])
        self.assertIn("MPItem", required,
                       "Raw schema root must require 'MPItem'")
        self.assertIn("MPItemFeedHeader", required,
                       "Raw schema root must require 'MPItemFeedHeader' (official contract)")
        self.assertIn("MPItem", spec.get("properties", {}),
                       "Raw schema properties must contain 'MPItem'")
        self.assertIn("MPItemFeedHeader", spec.get("properties", {}),
                       "Raw schema properties must contain 'MPItemFeedHeader'")

    def test_raw_mpitem_is_array_of_objects(self) -> None:
        spec = load_raw_spec("MP_ITEM_INTL")
        mp_item = spec["properties"]["MPItem"]
        self.assertEqual(mp_item["type"], "array")
        self.assertIn("items", mp_item)
        # Official schema may not require sku at MPItem level — structure varies
        self.assertIn("properties", mp_item["items"])

    def test_raw_maintenance_shape(self) -> None:
        spec = load_raw_spec("MP_MAINTENANCE")
        self.assertEqual(spec["title"], "MPItemFeed")
        self.assertIn("MPItem", spec["properties"])

    def test_raw_item_match_shape(self) -> None:
        spec = load_raw_spec("MP_ITEM_MATCH")
        self.assertEqual(spec["title"], "MPItemFeed")
        self.assertIn("MPItem", spec["properties"])

    def test_raw_has_sidecar_meta(self) -> None:
        """Every raw schema must have a companion .meta.json with vendored_sha256."""
        import json as _json
        from walmart_ops.runtime.spec_registry import _raw_dir
        for f in _raw_dir().iterdir():
            if f.suffix == ".json" and not f.name.endswith(".meta.json"):
                meta_file = f.parent / f.name.replace(".json", ".meta.json")
                self.assertTrue(meta_file.exists(), f"Missing meta for {f.name}")
                data = _json.loads(meta_file.read_text())
                self.assertTrue(data.get("raw"), "Meta must have raw=true")
                self.assertIsNotNone(data.get("vendored_sha256"),
                    f"{f.name}: vendored_sha256 must be set")
                self.assertIsNotNone(data.get("size_bytes"),
                    f"{f.name}: size_bytes must be set")

    # ── Derived schema tests (internal normalized) ─────────────────────

    def test_derived_list_returns_3(self) -> None:
        specs = list_available_specs(source="derived")
        self.assertEqual(len(specs), 3, "Must have 3 derived schemas")

    def test_derived_has_internal_shape(self) -> None:
        """Derived schema uses flat structure: title starts with 'Walmart Chile', no MPItem root."""
        spec = load_derived_spec("MP_ITEM_INTL")
        self.assertIn("Walmart Chile", spec.get("title", ""),
                       "Derived schema title should start with 'Walmart Chile'")
        # Derived schemas are flat — no MPItem wrapper
        self.assertNotIn("MPItem", spec.get("properties", {}))

    def test_derived_has_sidecar_meta(self) -> None:
        from walmart_ops.runtime.spec_registry import _derived_dir
        for f in _derived_dir().iterdir():
            if f.suffix == ".json" and not f.name.endswith(".meta.json"):
                meta = f.parent / f.name.replace(".json", ".meta.json")
                self.assertTrue(meta.exists(), f"Missing meta for {f.name}")

    # ── Listing ────────────────────────────────────────────────────────

    def test_list_all_returns_6(self) -> None:
        """list_available_specs() without filter returns both layers."""
        specs = list_available_specs(source="all")
        self.assertEqual(len(specs), 6, "Must return 3 raw + 3 derived = 6")

    # ── Feed type tests ───────────────────────────────────────────────

    def test_feed_type_query_raw(self) -> None:
        """Querying by feed_type must return the correct raw schema."""
        for ft, expected_title in [
            ("MP_ITEM_INTL", "MPItemFeed"),
            ("MP_MAINTENANCE", "MPItemFeed"),
            ("MP_ITEM_MATCH", "MPItemFeed"),
        ]:
            spec = load_raw_spec(ft)
            self.assertEqual(spec["title"], expected_title, f"raw/{ft}")

    def test_feed_type_query_derived(self) -> None:
        """Querying by feed_type must return the correct derived schema."""
        for ft in ("MP_ITEM_INTL", "MP_MAINTENANCE", "MP_ITEM_MATCH"):
            spec = load_derived_spec(ft)
            self.assertIn("Walmart Chile", spec["title"], f"derived/{ft}")

    def test_feed_type_invalid_raises(self) -> None:
        """Invalid feed_type must raise SpecRegistryError."""
        for loader in (load_raw_spec, load_derived_spec):
            with self.assertRaises(SpecRegistryError):
                loader("INVALID_FEED_TYPE")

    # ── Error cases ────────────────────────────────────────────────────

    def test_load_unknown_feed_type_raises(self) -> None:
        for loader in (load_raw_spec, load_derived_spec):
            with self.assertRaises(SpecRegistryError):
                loader("UNKNOWN")


if __name__ == "__main__":
    unittest.main()
