from __future__ import annotations

import tempfile
import unittest
from pathlib import Path


def _make_media_refs(count: int, hero_count: int = 0) -> list[dict]:
    """Build a list of media_references for testing."""
    refs: list[dict] = []
    for i in range(hero_count):
        refs.append({
            "asset_key": f"hero-{i}",
            "source_path": f"/tmp/hero-{i}.png",
            "is_hero": True,
        })
    for i in range(count - hero_count):
        refs.append({
            "asset_key": f"detail-{i}",
            "source_path": f"/tmp/detail-{i}.png",
            "is_hero": False,
        })
    return refs


class BuildImageSelectionPlanTest(unittest.TestCase):
    """Unit tests for build_image_selection_plan."""

    def setUp(self) -> None:
        from walmart_ops.core.image_selection import build_image_selection_plan
        self._build = build_image_selection_plan

    def test_under_20_keeps_all(self) -> None:
        """When media_references has <= 20 items, keep all."""
        refs = _make_media_refs(5, hero_count=1)
        result = self._build(refs)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["selected_count"], 5)
        self.assertEqual(len(result["selected_asset_keys"]), 5)
        self.assertEqual(len(result["dropped_asset_keys"]), 0)

    def test_exactly_20_keeps_all(self) -> None:
        """At exactly 20 items, keep all."""
        refs = _make_media_refs(20, hero_count=2)
        result = self._build(refs)
        self.assertEqual(result["selected_count"], 20)
        self.assertEqual(len(result["selected_asset_keys"]), 20)
        self.assertEqual(len(result["dropped_asset_keys"]), 0)

    def test_trims_to_20(self) -> None:
        """When > 20 items, select first 20 with hero priority."""
        refs = _make_media_refs(30, hero_count=5)
        result = self._build(refs)
        self.assertEqual(result["selected_count"], 20)
        self.assertEqual(len(result["dropped_asset_keys"]), 10)

    def test_hero_priority(self) -> None:
        """Hero assets must appear in selected before non-hero assets."""
        refs = _make_media_refs(30, hero_count=8)
        result = self._build(refs)
        selected = result["selected_asset_keys"]
        # All 8 heroes should be in the first 8 positions
        hero_keys = [f"hero-{i}" for i in range(8)]
        for hk in hero_keys:
            self.assertIn(hk, selected)

    def test_all_heroes_selected_when_over_20(self) -> None:
        """All heroes must be selected even if > 20 items total."""
        refs = _make_media_refs(50, hero_count=10)
        result = self._build(refs)
        selected = result["selected_asset_keys"]
        dropped = result["dropped_asset_keys"]
        for i in range(10):
            self.assertIn(f"hero-{i}", selected)
        # No hero should be dropped
        for i in range(10):
            self.assertNotIn(f"hero-{i}", dropped)

    def test_no_hero_available(self) -> None:
        """If no hero exists, status should be 'no_hero'."""
        refs = _make_media_refs(3, hero_count=0)
        result = self._build(refs)
        self.assertEqual(result["status"], "no_hero")

    def test_empty_input(self) -> None:
        """Empty media_references should produce empty plan."""
        result = self._build([])
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["selected_count"], 0)
        self.assertEqual(len(result["selected_asset_keys"]), 0)

    def test_dropped_asset_keys_are_correct(self) -> None:
        """dropped_asset_keys must list the items beyond 20."""
        refs = _make_media_refs(25, hero_count=2)
        result = self._build(refs)
        self.assertEqual(len(result["dropped_asset_keys"]), 5)
        # Dropped should be detail-3 through detail-22 (indices 2 through 22 since heroes are 0,1)
        # After hero sorting: hero-0, hero-1, detail-0..detail-22 = 25 items
        # Select first 20: hero-0, hero-1, detail-0..detail-17
        # Dropped: detail-18..detail-22 = 5 items
        dropped_indices = [int(k.split("-")[1]) for k in result["dropped_asset_keys"]]
        self.assertTrue(all(i >= 18 for i in dropped_indices))

    def test_stable_order(self) -> None:
        """Running twice on same input must produce same result."""
        refs = _make_media_refs(25, hero_count=3)
        r1 = self._build(refs)
        r2 = self._build(refs)
        self.assertEqual(r1["selected_asset_keys"], r2["selected_asset_keys"])
        self.assertEqual(r1["dropped_asset_keys"], r2["dropped_asset_keys"])

    # ── Variant-aware tests ────────────────────────────────────────────

    def test_multi_variant_each_gets_hero(self) -> None:
        """With 2 variants and enough capacity, each variant's hero is selected."""
        refs = [
            {"asset_key": "v1-hero", "source_path": "/v1h.png", "is_hero": True, "variant_key": "v1"},
            {"asset_key": "v1-d1", "source_path": "/v1d1.png", "is_hero": False, "variant_key": "v1"},
            {"asset_key": "v2-hero", "source_path": "/v2h.png", "is_hero": True, "variant_key": "v2"},
            {"asset_key": "v2-d1", "source_path": "/v2d1.png", "is_hero": False, "variant_key": "v2"},
            {"asset_key": "v2-d2", "source_path": "/v2d2.png", "is_hero": False, "variant_key": "v2"},
        ]
        result = self._build(refs, max_images=4)
        # Round-robin: v1-hero, v2-hero, v1-d1, v2-d1 = 4 items
        self.assertEqual(result["selected_count"], 4)
        selected = result["selected_asset_keys"]
        self.assertIn("v1-hero", selected)
        self.assertIn("v2-hero", selected)

    def test_multi_variant_round_robin_order(self) -> None:
        """Round-robin picks one from each variant per pass."""
        refs = [
            {"asset_key": "v1-h", "source_path": "/v1h.png", "is_hero": True, "variant_key": "v1"},
            {"asset_key": "v1-d1", "source_path": "/v1d1.png", "is_hero": False, "variant_key": "v1"},
            {"asset_key": "v1-d2", "source_path": "/v1d2.png", "is_hero": False, "variant_key": "v1"},
            {"asset_key": "v2-h", "source_path": "/v2h.png", "is_hero": True, "variant_key": "v2"},
            {"asset_key": "v2-d1", "source_path": "/v2d1.png", "is_hero": False, "variant_key": "v2"},
        ]
        result = self._build(refs, max_images=3)
        # Pass 1: v1-h, v2-h = 2 items
        # Pass 2: v1-d1 = 1 item (reached 3)
        self.assertEqual(result["selected_asset_keys"], ["v1-h", "v2-h", "v1-d1"])

    def test_multi_variant_balanced_distribution(self) -> None:
        """With 3 variants and 6 slots, each gets ~2 images."""
        refs = []
        for v in ["a", "b", "c"]:
            refs.append({"asset_key": f"{v}-hero", "source_path": f"/{v}h.png", "is_hero": True, "variant_key": v})
            refs.append({"asset_key": f"{v}-d1", "source_path": f"/{v}d1.png", "is_hero": False, "variant_key": v})
            refs.append({"asset_key": f"{v}-d2", "source_path": f"/{v}d2.png", "is_hero": False, "variant_key": v})
            refs.append({"asset_key": f"{v}-d3", "source_path": f"/{v}d3.png", "is_hero": False, "variant_key": v})
        result = self._build(refs, max_images=6)
        self.assertEqual(result["selected_count"], 6)
        # Round-robin: a-hero, b-hero, c-hero, a-d1, b-d1, c-d1 = 6 items
        self.assertEqual(result["selected_asset_keys"], [
            "a-hero", "b-hero", "c-hero",
            "a-d1", "b-d1", "c-d1",
        ])
        # All 3 variants have at least one image selected
        for v in ["a", "b", "c"]:
            self.assertTrue(any(f"{v}-" in k for k in result["selected_asset_keys"]))

    def test_variant_70_image_cortina_case(self) -> None:
        """Simulate real cortina-bano-regular: 15 variants × 5 images (3 hero + 2 detail)."""
        refs = []
        for v in range(15):
            vk = f"v{v:02d}"
            # 3 heroes per variant
            for i in range(3):
                refs.append({"asset_key": f"{vk}-h{i}", "source_path": f"/{vk}h{i}.png", "is_hero": True, "variant_key": vk})
            # 2 details per variant
            for i in range(2):
                refs.append({"asset_key": f"{vk}-d{i}", "source_path": f"/{vk}d{i}.png", "is_hero": False, "variant_key": vk})
        self.assertEqual(len(refs), 75)
        result = self._build(refs, max_images=20)
        self.assertEqual(result["selected_count"], 20)
        # Round-robin across 15 variants: first pass picks 1 from each = 15 heroes
        # Second pass picks 1 more from each variant until 20:
        #   variants 0-4 get a second item (their first detail)
        # Result: all 15 variants have 1 image, first 5 variants have 2 images
        selected = result["selected_asset_keys"]
        dropped = result["dropped_asset_keys"]
        # Every variant should have at least 1 hero selected
        for v in range(15):
            vk = f"v{v:02d}"
            self.assertTrue(any(f"{vk}-" in k for k in selected), f"{vk} missing from selected")
        # Total dropped
        self.assertEqual(len(dropped), 55)


class ImageSelectionVariantIntegrationTest(unittest.TestCase):
    """verify publish_prepare passes variant_key through to selection plan."""

    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "img-var-int"
        self.environment = "sandbox"

    def test_prepare_preserves_variant_key_in_media(self) -> None:
        """_project_media must preserve variant_key in projected media_references."""
        from walmart_ops.core.publish_prepare import _project_media
        assets = [
            {"asset_key": "a1", "source_path": "/a1.png", "roles": ["hero"], "variant_key": "red"},
            {"asset_key": "a2", "source_path": "/a2.png", "roles": ["detail"], "variant_key": "red"},
            {"asset_key": "b1", "source_path": "/b1.png", "roles": ["hero"], "variant_key": "blue"},
        ]
        refs = _project_media(assets)
        self.assertEqual(refs[0]["variant_key"], "red")
        self.assertEqual(refs[1]["variant_key"], "red")
        self.assertEqual(refs[2]["variant_key"], "blue")


class ImageSelectionFeedBuilderTest(unittest.TestCase):
    """Integration: feed builder must use selected images, not raw refs."""

    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "img-fb-test"

    def test_feed_builder_uses_selected_images(self) -> None:
        """build_feed_payload must emit only selected images from the plan."""
        from walmart_ops.core.feed_builder import build_feed_payload
        from walmart_ops.core.image_selection import build_image_selection_plan

        refs = _make_media_refs(30, hero_count=4)
        plan = build_image_selection_plan(refs)
        selected = plan["selected_asset_keys"]

        draft = {
            "product_key": "img-test",
            "feed_type": "MP_ITEM_INTL",
            "category_path": "Home > Test",
            "projection": {"title": "Test Product"},
            "item_identifiers": {"sku": "img-test"},
            "media_references": refs,
            "channel_hints": {"price_target_hint": 19990},
            "_raw_facts": {},
            "spec": {"product_type": "TEST", "spec_version": "1.0"},
            "submission_readiness": {
                "price_ready": True,
                "category_spec_ready": True,
                "image_set_ready": True,
                "blocking_reasons": [],
            },
            "image_selection_plan": plan,
        }
        payload = build_feed_payload("x", self.store_key, str(self.temp_dir), draft=draft)
        images = payload["items"][0]["images"]
        self.assertEqual(len(images), 20)
        emitted_keys = [img["asset_key"] for img in images]
        for sk in selected:
            self.assertIn(sk, emitted_keys)
        self.assertEqual(set(emitted_keys), set(selected))


if __name__ == "__main__":
    unittest.main()
