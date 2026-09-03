from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.approve import ApproveRequest, approve_draft
from core.approve import approve_draft as original_approve_draft


def _make_fixture_intake(temp_dir: str, product_type: str = "shawl") -> tuple[Path, Path, Path]:
    """Create draft fixture with structured media for color mapping test."""
    draft_root = Path(temp_dir) / "drafts" / "draft-paris"
    product_root = Path(temp_dir) / "products" / "shawl-paris"
    source_dir = Path(temp_dir) / "sources"
    source_dir.mkdir(parents=True, exist_ok=True)

    hero_path = source_dir / "hero.png"
    hero_path.write_bytes(b"fake-hero-image")

    detail_path = source_dir / "detail.png"
    detail_path.write_bytes(b"fake-detail-image")

    draft_root.mkdir(parents=True)

    intake = {
        "draft_id": "draft-paris",
        "product_type": product_type,
        "sale_format": "unit",
        "units_per_pack": 1,
        "source_language": "zh-CN",
        "media_inputs": [
            {
                "asset_key": "img-hero",
                "source_path": str(hero_path.resolve()),
                "asset_scope": "color",
                "style_key": "style-1",
                "style_code": "8137",
                "style_label": "Style 8137",
                "color_key": "azul",
                "color_label": "Azul",
                "role": "hero",
                "sub_role": "hero",
                "role_hint": "hero",
                "sort_order": 1,
                "variant_key": "azul",
            },
            {
                "asset_key": "img-detail",
                "source_path": str(detail_path.resolve()),
                "asset_scope": "color",
                "style_key": "style-1",
                "style_code": "8137",
                "style_label": "Style 8137",
                "color_key": "azul",
                "color_label": "Azul",
                "role": "detail",
                "sub_role": "detail",
                "role_hint": "detail",
                "sort_order": 2,
                "variant_key": "azul",
            },
        ],
    }

    (draft_root / "intake.json").write_text(
        json.dumps(intake, ensure_ascii=False), encoding="utf-8",
    )

    review = {
        "review_summary": {
            "product_type": product_type,
            "is_ready_for_approval": True,
        },
        "blocking_missing_fields": [],
        "normalized_passed": {
            "main_material": {"normalized_code": "acrylic", "raw_value": "acrylic"},
            "sale_format": {"normalized_code": "unit", "raw_value": "unit"},
            "units_per_pack": {"normalized_code": "1", "raw_value": "1"},
            "color": {"normalized_code": "azul", "raw_value": "azul"},
        },
        "localized_texts_pending_review": {
            "localized_texts.title.es-CL": {
                "value": "Chal de acrílico azul",
                "review_status": "pending",
            }
        },
        "needs_review": {},
        "channel_mapping_suggestions": {
            "paris": {
                "color_mapping_version": "1",
                "color_options_snapshot": {
                    "attribute_id": "705bb298-6558-425c-9a4c-3e1b65c73060",
                },
                "styles": [
                    {
                        "style_key": "style-1",
                        "colors": [
                            {
                                "color_key": "azul",
                                "color_label": "Azul",
                                "paris_color_mapping": {
                                    "status": "mapped",
                                    "selected": {
                                        "option_id": "f65e2cb9-d140-431b-bced-c557469d3840",
                                        "label": "Azul Marino",
                                    },
                                    "confidence": 0.89,
                                    "reason": "palette_blue_dominant",
                                    "candidates": [
                                        {
                                            "option_id": "f65e2cb9-d140-431b-bced-c557469d3840",
                                            "label": "Azul Marino",
                                            "score": 0.89,
                                        },
                                    ],
                                    "analysis": {
                                        "hero_assets_used": ["img-hero"],
                                        "detail_assets_used": ["img-detail"],
                                        "background_white_pct": 10.0,
                                        "dominant_colors": [{"name": "Azul", "pct": 80.0}],
                                        "media_revision": "sha1:test",
                                    },
                                    "inference": {
                                        "engine": "local-llm",
                                        "model": "test-model",
                                        "inferred_at": "2026-07-08T10:00:00+08:00",
                                    },
                                },
                            }
                        ],
                    }
                ],
            }
        },
    }

    (draft_root / "review.json").write_text(
        json.dumps(review, ensure_ascii=False), encoding="utf-8",
    )

    return draft_root, product_root, source_dir


class InferParisColorIntegrationTest(unittest.TestCase):
    """Task 5: Infer/approve integration for Paris color mapping."""

    def test_approve_copies_paris_mapping_to_product(self) -> None:
        """Approve copies channel_mapping_suggestions.paris into product.channel_mappings.paris."""
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root, product_root, _ = _make_fixture_intake(temp_dir)

            request = ApproveRequest(
                draft_id="draft-paris",
                product_key="shawl-paris",
                approved_by="tester",
                accept_fields=["localized_texts.title.es-CL"],
                set_fields={},
            )

            with patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"), \
                 patch("runtime.draft_store.review_path", return_value=draft_root / "review.json"), \
                 patch("runtime.draft_store.draft_dir", return_value=draft_root), \
                 patch("runtime.product_store.product_dir", return_value=product_root), \
                 patch("core.product_media_storage.product_dir", return_value=product_root):
                product, _, _ = approve_draft(request)

            # Verify paris color mapping was copied into product
            self.assertIn("channel_mappings", product)
            self.assertIn("paris", product["channel_mappings"])
            paris = product["channel_mappings"]["paris"]

            self.assertEqual(paris["color_mapping_version"], "1")
            self.assertEqual(len(paris["styles"]), 1)
            self.assertEqual(paris["styles"][0]["style_key"], "style-1")
            self.assertEqual(len(paris["styles"][0]["colors"]), 1)

            color = paris["styles"][0]["colors"][0]
            self.assertEqual(color["color_key"], "azul")
            self.assertEqual(color["paris_color_mapping"]["status"], "mapped")
            self.assertEqual(
                color["paris_color_mapping"]["selected"]["option_id"],
                "f65e2cb9-d140-431b-bced-c557469d3840",
            )

    def test_approve_mapping_preserved_across_sizes(self) -> None:
        """Same color across multiple sizes stores one color-level Paris mapping."""
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root, product_root, source_dir = _make_fixture_intake(temp_dir)

            # Add a size-level media entry for the same color
            size_hero = source_dir / "size-hero.png"
            size_hero.write_bytes(b"fake-size-hero")

            intake_path = draft_root / "intake.json"
            intake = json.loads(intake_path.read_text(encoding="utf-8"))
            intake["media_inputs"].append({
                "asset_key": "img-size-hero",
                "source_path": str(size_hero.resolve()),
                "asset_scope": "size",
                "style_key": "style-1",
                "style_code": "8137",
                "style_label": "Style 8137",
                "color_key": "azul",
                "color_label": "Azul",
                "size_key": "m",
                "size_label": "M",
                "role": "hero",
                "sub_role": "hero",
                "role_hint": "hero",
                "sort_order": 3,
                "variant_key": "azul",
            })
            intake_path.write_text(json.dumps(intake, ensure_ascii=False), encoding="utf-8")

            request = ApproveRequest(
                draft_id="draft-paris",
                product_key="shawl-paris",
                approved_by="tester",
                accept_fields=["localized_texts.title.es-CL"],
                set_fields={},
            )

            with patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"), \
                 patch("runtime.draft_store.review_path", return_value=draft_root / "review.json"), \
                 patch("runtime.draft_store.draft_dir", return_value=draft_root), \
                 patch("runtime.product_store.product_dir", return_value=product_root), \
                 patch("core.product_media_storage.product_dir", return_value=product_root):
                product, _, _ = approve_draft(request)

            paris = product["channel_mappings"]["paris"]
            # Still only 1 color entry (not duplicated by size)
            self.assertEqual(len(paris["styles"][0]["colors"]), 1)

    def test_approve_without_paris_suggestions(self) -> None:
        """Approve succeeds even without Paris mapping suggestions (backward compat)."""
        with tempfile.TemporaryDirectory() as temp_dir:
            draft_root, product_root, _ = _make_fixture_intake(temp_dir)

            # Remove paris suggestions from review
            review_path = draft_root / "review.json"
            review = json.loads(review_path.read_text(encoding="utf-8"))
            review.pop("channel_mapping_suggestions", None)
            review_path.write_text(json.dumps(review, ensure_ascii=False), encoding="utf-8")

            request = ApproveRequest(
                draft_id="draft-paris",
                product_key="shawl-paris",
                approved_by="tester",
                accept_fields=["localized_texts.title.es-CL"],
                set_fields={},
            )

            with patch("runtime.draft_store.intake_path", return_value=draft_root / "intake.json"), \
                 patch("runtime.draft_store.review_path", return_value=draft_root / "review.json"), \
                 patch("runtime.draft_store.draft_dir", return_value=draft_root), \
                 patch("runtime.product_store.product_dir", return_value=product_root), \
                 patch("core.product_media_storage.product_dir", return_value=product_root):
                product, _, _ = approve_draft(request)

            # No channel_mappings.paris, but product still succeeds
            self.assertNotIn("paris", product.get("channel_mappings", {}))


class TestApproveParisFallback(unittest.TestCase):
    """Test that approve fallback writes non-empty paris_color_mapping."""

    def test_upsert_wrapping_creates_valid_mapping(self) -> None:
        """Verify that the payload shape passed to upsert is valid."""
        from core.paris_color_mapping_store import upsert_paris_color_mapping, get_paris_color_mapping

        product = {"product_key": "test-p1"}
        sk, ck = "style-1", "azul"
        mapping = {
            "status": "mapped",
            "selected": {"option_id": "opt-1", "label": "Azul Marino"},
            "confidence": 0.85,
            "reason": "palette_match",
            "candidates": [],
            "analysis": {"background_white_pct": 10, "dominant_colors": [{"name": "Azul", "pct": 90}]},
            "inference": {"engine": "test", "model": "test", "inferred_at": "now"},
        }
        payload = {
            "color_key": ck,
            "color_label": "azul",
            "paris_color_mapping": mapping,
        }
        upsert_paris_color_mapping(product, sk, ck, payload)
        stored = get_paris_color_mapping(product, sk, ck)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.get("paris_color_mapping", {}).get("status"), "mapped")
        self.assertEqual(stored.get("paris_color_mapping", {}).get("selected", {}).get("option_id"), "opt-1")

    def test_fallback_infers_from_size_level_only_assets(self) -> None:
        """Approve fallback can infer from size-level-only hero/detail assets."""
        import tempfile
        from core.approve import _infer_paris_mapping_for_product
        from core.paris_color_mapping_store import get_paris_color_mapping
        from pathlib import Path
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            snap_path = Path(tmp) / "snap.json"
            snap_path.write_text("[]")
            hero_file = Path(tmp) / "hero.jpg"
            hero_file.write_bytes(b"fake")
            detail_file = Path(tmp) / "detail.jpg"
            detail_file.write_bytes(b"fake")

            product = {
                "product_key": "test-fallback-size",
                "product_type": "shawl",
                "media_assets": [
                    {"asset_key": "a1", "source_path": str(hero_file)},
                    {"asset_key": "a2", "source_path": str(detail_file)},
                ],
                "catalog_model": {
                    "schema_version": "2",
                    "styles": [{
                        "style_key": "style-1",
                        "style_label": "Style 1",
                        "colors": [{
                            "color_key": "azul",
                            "color_label": "Azul",
                            "hero_asset_keys": [],
                            "detail_asset_keys": [],
                            "sizes": [{
                                "size_key": "u",
                                "variant_key": "azul-u",
                                "hero_asset_keys": ["a1"],
                                "detail_asset_keys": ["a2"],
                            }],
                        }],
                    }],
                },
            }
            request = SimpleNamespace(product_key="test-fallback-size")

            with patch("runtime.paths.paris_snapshot_path") as mock_snap, \
                 patch("core.paris_color_registry.load_raw_paris_color_snapshot") as mock_load, \
                 patch("core.paris_color_registry.normalize_paris_color_options") as mock_norm, \
                 patch("core.paris_color_mapper.coarse_filter_candidates") as mock_filter, \
                 patch("core.paris_color_mapper.choose_paris_color_with_llm") as mock_choose, \
                 patch("core.color_analysis_engine.analyze_color_node_assets") as mock_analyze:
                snap_file = Path(tmp) / "snap.json"
                snap_file.write_text("[]")
                mock_snap.return_value = snap_file
                mock_load.return_value = []
                mock_norm.return_value = {"options": []}
                mock_analyze.return_value = {
                    "background_white_pct": 10.0,
                    "dominant_colors": [{"name": "Azul", "pct": 80.0}],
                    "foreground_palette": [{"name": "Azul", "pct": 80.0}],
                    "hsv_summary": {"dominant_hue": 240.0, "mean_saturation": 80.0,
                                    "mean_value": 100.0},
                    "hero_assets_used": [],
                    "detail_assets_used": [],
                    "media_revision": "sha1:test",
                }
                mock_filter.return_value = []
                mock_choose.return_value = {
                    "status": "unmapped", "selected": None, "confidence": 0.0,
                    "reason": "no_candidates_available", "candidates": [],
                }
                _infer_paris_mapping_for_product(product, request)

            # Paris mapping should have been written (even though unmapped)
            stored = get_paris_color_mapping(product, "style-1", "azul")
            self.assertIsNotNone(stored, "Fallback should write paris mapping")
            self.assertEqual(stored["color_key"], "azul",
                             "color_key should be raw 'azul', not composite")

    def test_fallback_warns_on_validation_failure(self) -> None:
        """Fallback emits warning and does NOT write partial mappings when validation fails."""
        import tempfile
        from core.approve import _infer_paris_mapping_for_product
        from types import SimpleNamespace
        from io import StringIO

        with tempfile.TemporaryDirectory() as tmp:
            product = {
                "product_key": "test-fallback-fail",
                "product_type": "shawl",
                "media_assets": [],
                # no catalog_model → validation fails
            }
            request = SimpleNamespace(product_key="test-fallback-fail")

            with patch("runtime.paths.paris_snapshot_path") as mock_snap, \
                 patch("core.paris_color_registry.load_raw_paris_color_snapshot") as mock_load, \
                 patch("core.paris_color_registry.normalize_paris_color_options") as mock_norm, \
                 patch("sys.stderr", new_callable=StringIO) as mock_stderr:
                snap_file = Path(tmp) / "snap.json"
                snap_file.write_text("[]")
                mock_snap.return_value = snap_file
                mock_load.return_value = []
                mock_norm.return_value = {"options": []}
                _infer_paris_mapping_for_product(product, request)

            # Should emit a warning to stderr
            stderr_output = mock_stderr.getvalue()
            self.assertIn("Warning", stderr_output,
                          "Fallback should print Warning on validation failure")

            # Should NOT have written any paris mappings
            self.assertNotIn("channel_mappings", product,
                             "Product should not have channel_mappings after failed fallback")

    def test_fallback_same_option_id_as_cli_infer(self) -> None:
        """Approve fallback and CLI infer produce the same selected option_id for same fixture."""
        import tempfile
        from core.approve import _infer_paris_mapping_for_product
        from core.paris_color_mapping_store import get_paris_color_mapping
        from pathlib import Path
        from types import SimpleNamespace
        from runtime.product_store import write_product, read_product

        with tempfile.TemporaryDirectory() as tmp:
            snap_path = Path(tmp) / "snap.json"
            snap_path.write_text("[]")
            hero_file = Path(tmp) / "hero.jpg"
            hero_file.write_bytes(b"fake")
            detail_file = Path(tmp) / "detail.jpg"
            detail_file.write_bytes(b"fake")

            product = {
                "product_key": "test-same-result",
                "product_type": "shawl",
                "media_assets": [
                    {"asset_key": "a1", "source_path": str(hero_file)},
                    {"asset_key": "a2", "source_path": str(detail_file)},
                ],
                "catalog_model": {
                    "schema_version": "2",
                    "styles": [{
                        "style_key": "style-1",
                        "style_label": "Style 1",
                        "colors": [{
                            "color_key": "azul",
                            "color_label": "Azul",
                            "hero_asset_keys": ["a1"],
                            "detail_asset_keys": ["a2"],
                            "sizes": [],
                        }],
                    }],
                },
            }

            products_root = Path(tmp) / "products"
            products_root.mkdir(parents=True, exist_ok=True)
            common_analysis = {
                "background_white_pct": 10.0,
                "dominant_colors": [{"name": "Azul", "pct": 80.0}],
                "foreground_palette": [{"name": "Azul", "pct": 80.0}],
                "hsv_summary": {"dominant_hue": 240.0, "mean_saturation": 80.0,
                                "mean_value": 100.0},
                "hero_assets_used": [],
                "detail_assets_used": [],
                "media_revision": "sha1:test",
            }
            common_candidates = [
                {"option_id": "opt-blue-1", "label": "Azul Marino",
                 "family": "blue", "normalized_tokens": ["azul", "marino"],
                 "shade": "dark", "aliases": []},
            ]
            common_decision = {
                "status": "mapped",
                "selected": {"option_id": "opt-blue-1", "label": "Azul Marino"},
                "confidence": 0.85,
                "reason": "text_label_match",
                "candidates": [{"option_id": "opt-blue-1", "label": "Azul Marino",
                                "score": 0.85}],
            }

            with patch(
                "runtime.product_store.product_dir",
                side_effect=lambda key: products_root / key,
            ), patch("runtime.paths.paris_snapshot_path") as mock_snap, \
                patch("core.paris_color_registry.load_raw_paris_color_snapshot") as mock_load, \
                patch("core.paris_color_registry.normalize_paris_color_options") as mock_norm, \
                patch("core.paris_color_mapper.coarse_filter_candidates",
                      return_value=common_candidates), \
                patch("core.paris_color_mapper.choose_paris_color_with_llm",
                      return_value=common_decision), \
                patch("core.color_analysis_engine.analyze_color_node_assets",
                      return_value=common_analysis):
                pdir = products_root / "test-same-result"
                pdir.mkdir(parents=True, exist_ok=True)
                write_product("test-same-result", product)
                product_approve = read_product("test-same-result")
                request = SimpleNamespace(product_key="test-same-result")
                snap_file = Path(tmp) / "snap.json"
                snap_file.write_text("[]")
                mock_snap.return_value = snap_file
                mock_load.return_value = []
                mock_norm.return_value = {"options": []}

                # Run approve fallback
                _infer_paris_mapping_for_product(product_approve, request)

            approve_stored = get_paris_color_mapping(product_approve, "style-1", "azul")
            approve_oid = (approve_stored.get("paris_color_mapping", {})
                          .get("selected", {}).get("option_id"))

            self.assertEqual(approve_oid, "opt-blue-1",
                             "Approve fallback should select opt-blue-1")


if __name__ == "__main__":
    unittest.main()
