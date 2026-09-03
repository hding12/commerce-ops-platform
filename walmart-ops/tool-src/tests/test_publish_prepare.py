from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from walmart_ops.core.publish_prepare import (
    PublishPrepareError,
    _deduce_feed_type,
    _project_title,
    _project_short_description,
    _project_features,
    _project_description,
    _project_media,
    _check_text_constraints,
    prepare_listing_draft,
)
from walmart_ops.runtime.listing_draft_store import ListingDraftStore


class PublishPrepareUnitTest(unittest.TestCase):
    # ── _deduce_feed_type ──────────────────────────────────────────────

    def test_deduce_feed_type_default(self) -> None:
        self.assertEqual(_deduce_feed_type({}), "MP_ITEM_INTL")

    # ── _project_title ─────────────────────────────────────────────────

    def test_project_title_es_cl(self) -> None:
        texts = {"title": {"es-CL": "Chal de acrílico negro", "zh-CN": "黑色披肩"}}
        self.assertEqual(_project_title(texts), "Chal de acrílico negro")

    def test_project_title_fallback(self) -> None:
        texts = {"title": {"zh-CN": "黑色披肩"}}
        self.assertEqual(_project_title(texts), "黑色披肩")

    def test_project_title_empty(self) -> None:
        self.assertEqual(_project_title({}), "")

    def test_project_title_uses_title_full(self) -> None:
        texts = {"title_full": {"es-CL": "Chal de acrílico negro largo con flecos"}}
        self.assertEqual(_project_title(texts), "Chal de acrílico negro largo con flecos")

    # ── _project_short_description ─────────────────────────────────────

    def test_project_short_description(self) -> None:
        texts = {"short_description": {"es-CL": "Chal de acrílico para mujer"}}
        self.assertEqual(_project_short_description(texts), "Chal de acrílico para mujer")

    def test_project_short_description_empty(self) -> None:
        self.assertEqual(_project_short_description({}), "")

    # ── _project_features ──────────────────────────────────────────────

    def test_project_features_from_detail(self) -> None:
        detail = {"es-CL": {"feature_bullets": ["Algodón", "Elástico", "Cómodo"]}}
        texts = {}
        self.assertEqual(_project_features(detail, texts), ["Algodón", "Elástico", "Cómodo"])

    def test_project_features_fallback_to_sd(self) -> None:
        detail = {}
        texts = {"short_description": {"es-CL": "Hecho de algodón. Elástico. Cómodo."}}
        features = _project_features(detail, texts)
        self.assertIn("Hecho de algodón", features)

    def test_project_features_empty(self) -> None:
        self.assertEqual(_project_features({}, {}), [])

    def test_project_features_limits_to_10(self) -> None:
        detail = {"es-CL": {"feature_bullets": [f"F{i}" for i in range(15)]}}
        features = _project_features(detail, {})
        self.assertEqual(len(features), 10)

    # ── _project_description ───────────────────────────────────────────

    def test_project_description_from_pdp(self) -> None:
        detail = {"es-CL": {"pdp_summary": "Chal suave y abrigador para mujer."}}
        self.assertEqual(_project_description(detail, {}), "Chal suave y abrigador para mujer.")

    def test_project_description_fallback(self) -> None:
        texts = {"short_description": {"es-CL": "Chal básico."}}
        self.assertEqual(_project_description({}, texts), "Chal básico.")

    # ── _project_media ─────────────────────────────────────────────────

    def test_project_media(self) -> None:
        assets = [
            {"asset_key": "img-1", "source_path": "/a.png", "roles": ["hero"]},
            {"asset_key": "img-2", "source_path": "/b.png", "roles": ["detail"]},
        ]
        result = _project_media(assets)
        self.assertEqual(len(result), 2)
        self.assertTrue(result[0]["is_hero"])
        self.assertFalse(result[1]["is_hero"])

    def test_project_media_empty(self) -> None:
        self.assertEqual(_project_media([]), [])

    def test_project_media_sub_role_hero(self) -> None:
        """sub_role='hero' must be recognised as is_hero even when roles is empty."""
        assets = [
            {"asset_key": "img-1", "source_path": "/a.png", "roles": [], "sub_role": "hero"},
            {"asset_key": "img-2", "source_path": "/b.png", "roles": ["detail"], "sub_role": "detail"},
        ]
        result = _project_media(assets)
        self.assertTrue(result[0]["is_hero"])
        self.assertFalse(result[1]["is_hero"])

    # ── _check_text_constraints ────────────────────────────────────────

    def test_text_constraints_passes(self) -> None:
        warnings = _check_text_constraints(
            title="Chal Negro",
            features=["Feature 1"],
            description="Descripción corta.",
            short_description="Chal de acrílico.",
        )
        errors = [w for w in warnings if w["severity"] == "error"]
        self.assertEqual(errors, [])

    def test_text_constraints_missing_title(self) -> None:
        warnings = _check_text_constraints("", ["F1"], "Desc", "Short")
        errors = [w for w in warnings if w["severity"] == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("Title", errors[0]["message"])

    def test_text_constraints_title_too_long(self) -> None:
        warnings = _check_text_constraints("A" * 201, ["F1"], "Desc", "Short")
        self.assertTrue(any("200 chars" in w["message"] for w in warnings))

    def test_text_constraints_no_features(self) -> None:
        warnings = _check_text_constraints("Title", [], "Desc", "Short")
        self.assertTrue(any("No key features" in w["message"] for w in warnings))


class PublishPrepareIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-prep-test"
        self.input_dir = self.temp_dir / "inputs"
        self.input_dir.mkdir(parents=True)
        self.channel_input = {
            "channel": "walmart-cl",
            "product_key": "shawl-test-001",
            "product_type": "shawl",
            "localized_texts": {
                "title": {"es-CL": "Chal de acrílico negro para mujer con patrón geométrico"},
                "short_description": {"es-CL": "Chal hecho de acrílico, con forma rectangular y patrón geométrico."},
            },
            "facts": {
                "sale_format": "unit",
                "units_per_pack": 1,
                "main_material": "acrylic",
                "color": "black",
                "pattern": "geometric",
            },
            "media_assets": [
                {"asset_key": "img-1", "source_path": "/tmp/hero.png", "roles": [], "sub_role": "hero"},
            ],
            "channel_hints": {
                "category_path_hint": "Home > Home Decor > Blankets & Throws",
            },
            "variant_candidates": [],
        }

    def _write_input(self, name: str = "shawl-test-001.json") -> Path:
        path = self.input_dir / name
        path.write_text(json.dumps(self.channel_input, ensure_ascii=False), encoding="utf-8")
        return path

    def test_prepare_creates_draft(self) -> None:
        path = self._write_input()
        draft = prepare_listing_draft(str(path), self.store_key, workspace_dir=str(self.temp_dir))

        self.assertEqual(draft["product_key"], "shawl-test-001")
        self.assertEqual(draft["state"], "drafted")
        self.assertEqual(draft["projection"]["title"], "Chal de acrílico negro para mujer con patrón geométrico")
        self.assertEqual(draft["feed_type"], "MP_ITEM_INTL")
        self.assertIn("source_channel_input", draft)
        self.assertIn("created_at", draft)

        # Verify persisted
        store = ListingDraftStore(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertTrue(store.exists("shawl-test-001"))

    def test_prepare_includes_warnings(self) -> None:
        ci = dict(self.channel_input)
        ci["localized_texts"] = {"title": {"es-CL": ""}, "short_description": {"es-CL": ""}}
        path = self.input_dir / "bad.json"
        path.write_text(json.dumps(ci, ensure_ascii=False), encoding="utf-8")

        draft = prepare_listing_draft(str(path), self.store_key, workspace_dir=str(self.temp_dir))
        warnings = draft["validation_warnings"]
        self.assertTrue(any(w["field"] == "title" for w in warnings))
        self.assertTrue(any(w["field"] == "features" for w in warnings))

    def test_prepare_rejects_missing_file(self) -> None:
        with self.assertRaises(PublishPrepareError):
            prepare_listing_draft("/nonexistent/input.json", self.store_key, workspace_dir=str(self.temp_dir))

    def test_prepare_rejects_mercado_libre_channel(self) -> None:
        """Mercado Libre channel-input must be rejected — walmart-cl only."""
        ci = dict(self.channel_input)
        ci["channel"] = "mercado-libre"
        path = self.input_dir / "ml.json"
        path.write_text(json.dumps(ci, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(PublishPrepareError):
            prepare_listing_draft(str(path), self.store_key, workspace_dir=str(self.temp_dir))

    def test_prepare_rejects_wrong_channel(self) -> None:
        ci = dict(self.channel_input)
        ci["channel"] = "amazon"
        path = self.input_dir / "amazon.json"
        path.write_text(json.dumps(ci, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(PublishPrepareError):
            prepare_listing_draft(str(path), self.store_key, workspace_dir=str(self.temp_dir))

    def test_prepare_includes_raw_facts(self) -> None:
        path = self._write_input()
        draft = prepare_listing_draft(str(path), self.store_key, workspace_dir=str(self.temp_dir))
        self.assertIn("_raw_facts", draft)
        self.assertEqual(draft["_raw_facts"]["main_material"], "acrylic")

    def test_prepare_projects_media(self) -> None:
        path = self._write_input()
        draft = prepare_listing_draft(str(path), self.store_key, workspace_dir=str(self.temp_dir))
        media = draft["media_references"]
        self.assertEqual(len(media), 1)
        self.assertEqual(media[0]["asset_key"], "img-1")
        self.assertTrue(media[0]["is_hero"])

    # ── Readiness contract tests ───────────────────────────────────────

    def test_prepare_includes_submission_readiness(self) -> None:
        """Prepared draft must have a submission_readiness block."""
        path = self._write_input()
        draft = prepare_listing_draft(str(path), self.store_key, workspace_dir=str(self.temp_dir))
        self.assertIn("submission_readiness", draft)
        sr = draft["submission_readiness"]
        self.assertIn("price_ready", sr)
        self.assertIn("category_spec_ready", sr)
        self.assertIn("image_set_ready", sr)
        self.assertIn("blocking_reasons", sr)

    def test_prepare_includes_category_spec_candidates(self) -> None:
        """Prepared draft must have a category_spec_candidates block."""
        path = self._write_input()
        draft = prepare_listing_draft(str(path), self.store_key, workspace_dir=str(self.temp_dir))
        self.assertIn("category_spec_candidates", draft)
        csc = draft["category_spec_candidates"]
        self.assertIn("status", csc)
        self.assertIn("query_basis", csc)
        self.assertIn("candidates", csc)
        self.assertIn("confirmed", csc)

    def test_prepare_includes_image_selection_plan(self) -> None:
        """Prepared draft must have an image_selection_plan block."""
        path = self._write_input()
        draft = prepare_listing_draft(str(path), self.store_key, workspace_dir=str(self.temp_dir))
        self.assertIn("image_selection_plan", draft)
        isp = draft["image_selection_plan"]
        self.assertIn("status", isp)
        self.assertIn("max_images", isp)
        self.assertIn("selected_asset_keys", isp)
        self.assertIn("dropped_asset_keys", isp)

    # ── Price readiness tests ─────────────────────────────────────────

    def test_prepare_price_ready_false_when_no_price_hint(self) -> None:
        """Price should be not ready when channel input has no price_target_hint."""
        path = self._write_input()
        draft = prepare_listing_draft(str(path), self.store_key, workspace_dir=str(self.temp_dir))
        sr = draft["submission_readiness"]
        self.assertFalse(sr["price_ready"])

    def test_prepare_price_ready_true_when_price_hint_present(self) -> None:
        """Price should be ready when channel input has a valid price_target_hint."""
        ci = dict(self.channel_input)
        ci["channel_hints"] = {
            "category_path_hint": "Home > Test",
            "price_target_hint": 19990,
        }
        path = self.input_dir / "with_price.json"
        import json
        path.write_text(json.dumps(ci, ensure_ascii=False), encoding="utf-8")
        draft = prepare_listing_draft(str(path), self.store_key, workspace_dir=str(self.temp_dir))
        sr = draft["submission_readiness"]
        self.assertTrue(sr["price_ready"])

    # ── Environment-scoped chain ────────────────────────────────────────

    def test_prepare_with_env_scopes_draft(self) -> None:
        """Prepare with environment writes to env-scoped listing-drafts path."""
        path = self._write_input()
        draft = prepare_listing_draft(str(path), self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        self.assertEqual(draft["state"], "drafted")

        # Verify draft is readable by env-scoped ListingDraftStore
        from walmart_ops.runtime.listing_draft_store import ListingDraftStore
        store = ListingDraftStore(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        self.assertTrue(store.exists("shawl-test-001"))

    def test_prepare_env_draft_readable_by_build_feed_preflight(self) -> None:
        """prepare → build-feed now fails fast when draft is not submit-ready."""
        path = self._write_input()
        prepare_listing_draft(str(path), self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))

        from walmart_ops.core.feed_builder import build_feed_payload, FeedBuilderError
        with self.assertRaises(FeedBuilderError) as ctx:
            build_feed_payload("shawl-test-001", self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        self.assertIn("not submit-ready", str(ctx.exception))
        self.assertIn("category/spec", str(ctx.exception).lower())

    def test_prepare_env_not_found_from_wrong_env(self) -> None:
        """Draft written to sandbox must not be readable from production."""
        path = self._write_input()
        prepare_listing_draft(str(path), self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))

        from walmart_ops.core.feed_builder import build_feed_payload, FeedBuilderError
        with self.assertRaises(FeedBuilderError):
            build_feed_payload("shawl-test-001", self.store_key, environment="production", workspace_dir=str(self.temp_dir))


if __name__ == "__main__":
    unittest.main()
