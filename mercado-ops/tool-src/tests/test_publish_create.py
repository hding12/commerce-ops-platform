"""Tests for publish_create.py — pure functions only, no API calls."""
import json
import logging
from dataclasses import replace
from pathlib import Path

import pytest

from mercado_ops.core.publish_create import (
    PublishCreateError,
    PublishCreateRequest,
    _extract_size_chart_from_item_payload,
    _resolve_price,
    _preflight_validate,
    _build_payload,
    _normalize_picture_uploads,
    run_publish_create,
)


# ── _resolve_price ────────────────────────────────────────────────


class TestResolvePrice:
    def test_gold_pro_from_target_net(self):
        """target_net=20000, gold_pro → 25000 (20000/0.80, round up to 100)"""
        req = PublishCreateRequest(store_key="x", product_key="x", target_net=20000)
        assert _resolve_price(req) == 25000

    def test_gold_special_from_target_net(self):
        """target_net=20000, gold_special → 23900 (20000/0.84=23809.5 → round up)"""
        req = PublishCreateRequest(store_key="x", product_key="x",
                                   target_net=20000, listing_type="gold_special")
        assert _resolve_price(req) == 23900

    def test_explicit_price_overrides_target_net(self):
        """price=25000 is explicit, should bypass calculation entirely."""
        req = PublishCreateRequest(store_key="x", product_key="x",
                                   price=25000, target_net=20000)
        assert _resolve_price(req) == 25000

    def test_no_price_raises_error(self):
        """Neither --price nor --target-net provided."""
        req = PublishCreateRequest(store_key="x", product_key="x")
        with pytest.raises(PublishCreateError, match="--price or --target-net"):
            _resolve_price(req)


# ── _preflight_validate ───────────────────────────────────────────


class TestPreflightValidate:
    def test_empty_attr_cache(self):
        """No category-info available — should abort."""
        req = PublishCreateRequest(store_key="x", product_key="x")
        draft = {"facts": {}, "media_assets": []}
        result = _preflight_validate(req, draft, attr_cache=None)
        assert any("attribute_cache is empty" in e for e in result["errors"])

    def test_missing_brand(self):
        """Brand is required but not in facts."""
        req = PublishCreateRequest(store_key="x", product_key="x")
        attr_cache = {"attributes": {"required": [{"id": "BRAND"}, {"id": "MODEL"}]}}
        draft = {"facts": {"model": "Test"}, "media_assets": []}
        result = _preflight_validate(req, draft, attr_cache)
        assert any("BRAND" in e or "brand" in e.lower() for e in result["errors"])

    def test_missing_model(self):
        """Model is required but not in facts."""
        req = PublishCreateRequest(store_key="x", product_key="x")
        attr_cache = {"attributes": {"required": [{"id": "BRAND"}, {"id": "MODEL"}]}}
        draft = {"facts": {"brand": "Generic"}, "media_assets": []}
        result = _preflight_validate(req, draft, attr_cache)
        assert any("MODEL" in e or "model" in e.lower() for e in result["errors"])

    def test_all_good(self):
        """All required fields present."""
        req = PublishCreateRequest(store_key="x", product_key="x")
        attr_cache = {"attributes": {"required": [{"id": "BRAND"}, {"id": "MODEL"}]}}
        draft = {
            "facts": {"brand": "Generic", "model": "Test"},
            "media_assets": [{"variant_key": "rojo"}, {"variant_key": "negro"}],
        }
        result = _preflight_validate(req, draft, attr_cache)
        assert result["errors"] == []

    def test_no_variant_keys(self):
        """All media_assets have null variant_key — can't build variations."""
        req = PublishCreateRequest(store_key="x", product_key="x")
        attr_cache = {"attributes": {"required": [], "variation": [{"id": "COLOR"}]}}
        draft = {
            "facts": {"brand": "Generic", "model": "Test"},
            "media_assets": [{"variant_key": None}, {"variant_key": None}],
        }
        result = _preflight_validate(req, draft, attr_cache)
        assert any("No variants found" in e for e in result["errors"])


# ── _build_payload ────────────────────────────────────────────────


class TestBuildPayload:
    def test_basic_payload(self, publish_draft, category_info, picture_uploads):
        """Standard payload: right category, title, listing-level pictures (1 per variant group)."""
        req = PublishCreateRequest(store_key="jingjing-mlc", product_key="test-001",
                                   listing_type="gold_pro")
        price = 25000
        payload = _build_payload(req, publish_draft, category_info, picture_uploads, price)

        assert payload["category_id"] == "MLC412051"
        assert "Poncho Nacional" in payload["title"]
        # All 10 picture_uploads have variant_key → listing-level fallback picks 1 per group
        # 5 variant groups: rojo, negro, negro_turquesa, azul, azul_marino
        assert len(payload["pictures"]) == 5
        assert payload["currency_id"] == "CLP"
        assert payload["listing_type_id"] == "gold_pro"

    def test_with_size_chart(self, publish_draft, category_info, picture_uploads):
        """Size chart present → payload includes SIZE_GRID_ID and SIZE_GRID_ROW_ID."""
        draft = dict(publish_draft)
        draft["size_chart"] = {"grid_id": "5682895", "rows": {"M": {"row_id": "5682895:1"}}}
        req = PublishCreateRequest(store_key="jingjing-mlc", product_key="test-001")
        price = 25000
        payload = _build_payload(req, draft, category_info, picture_uploads, price)

        grid_attr = [a for a in payload["attributes"] if a["id"] == "SIZE_GRID_ID"]
        assert len(grid_attr) == 1
        assert grid_attr[0]["value_name"] == "5682895"

        # Each variation should have SIZE_GRID_ROW_ID
        for var in payload["variations"]:
            row_attrs = [a for a in var.get("attributes", []) if a["id"] == "SIZE_GRID_ROW_ID"]
            assert len(row_attrs) == 1
            assert row_attrs[0]["value_name"] == "5682895:1"

    def test_color_exact_match_rojo(self, publish_draft, category_info, picture_uploads):
        """variant_key='rojo' → exact match with 'Rojo' COLOR → value_id=51993."""
        req = PublishCreateRequest(store_key="jingjing-mlc", product_key="test-001")
        price = 25000
        payload = _build_payload(req, publish_draft, category_info, picture_uploads, price)

        rojo_var = [v for v in payload["variations"] if "Rojo" in str(v["attribute_combinations"])]
        assert len(rojo_var) == 1
        color_combo = [c for c in rojo_var[0]["attribute_combinations"] if c["id"] == "COLOR"]
        assert color_combo[0]["value_name"] == "Rojo"
        assert color_combo[0]["value_id"] == "51993"

    def test_color_map_override(self, publish_draft, category_info, picture_uploads):
        """--color-map 'negro_turquesa=Turquesa' → overrides to Turquesa."""
        req = PublishCreateRequest(store_key="jingjing-mlc", product_key="test-001",
                                   color_map={"negro_turquesa": "Turquesa"})
        price = 25000
        payload = _build_payload(req, publish_draft, category_info, picture_uploads, price)

        turq_var = [v for v in payload["variations"] if "Turquesa" in str(v["attribute_combinations"])]
        assert len(turq_var) == 1
        color_combo = [c for c in turq_var[0]["attribute_combinations"] if c["id"] == "COLOR"]
        assert color_combo[0]["value_name"] == "Turquesa"
        assert color_combo[0]["value_id"] == "283160"

    def test_color_no_match_fallback(self, publish_draft, category_info, picture_uploads, caplog):
        """No match → fallback to capitalized variant_key, no value_id, warning logged."""
        # Create picture_uploads with an unknown variant_key
        uploads = [{"key": "uk-1", "variant_key": "unknown_color", "picture_id": "pid-uk", "url": "http://mlc/uk.jpg"}]
        req = PublishCreateRequest(store_key="jingjing-mlc", product_key="test-001")
        price = 25000
        with caplog.at_level(logging.WARNING):
            payload = _build_payload(req, publish_draft, category_info, uploads, price)

        assert len(payload["variations"]) == 1
        color_combo = [c for c in payload["variations"][0]["attribute_combinations"] if c["id"] == "COLOR"]
        assert color_combo[0]["value_name"] == "Unknown_color"
        assert "value_id" not in color_combo[0] or color_combo[0]["value_id"] == ""

        # Warning should mention re-run with --color-map
        assert "color-map" in caplog.text


class TestSizeChartRecovery:
    def test_extract_size_chart_from_item_payload(self):
        item = {
            "attributes": [
                {"id": "SIZE_GRID_ID", "value_name": "5682895"},
            ],
            "variations": [
                {
                    "attribute_combinations": [
                        {"id": "COLOR", "value_name": "Rojo"},
                        {"id": "SIZE", "value_name": "M"},
                    ],
                    "attributes": [
                        {"id": "SIZE_GRID_ROW_ID", "value_name": "5682895:1"},
                    ],
                }
            ],
        }

        assert _extract_size_chart_from_item_payload(item) == {
            "grid_id": "5682895",
            "rows": {"M": {"row_id": "5682895:1"}},
        }

    def test_run_publish_create_recovers_size_chart_from_history(
        self,
        monkeypatch,
        tmp_path: Path,
        publish_draft,
        category_info,
        picture_uploads,
    ):
        workspace = tmp_path / "workspace"
        draft_path = workspace / "state" / "jingjing-mlc" / "publish-drafts" / "test-001.json"
        draft_path.parent.mkdir(parents=True, exist_ok=True)
        draft = dict(publish_draft)
        draft["size_chart"] = None
        draft["attribute_cache"] = category_info
        draft_path.write_text(json.dumps(draft, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        history_path = workspace / "state" / "jingjing-mlc" / "listing-tests" / "poncho" / "create-response.json"
        history_path.parent.mkdir(parents=True, exist_ok=True)
        history_path.write_text(
            json.dumps(
                {
                    "id": "MLC1956503687",
                    "attributes": [{"id": "SIZE_GRID_ID", "value_name": "5682895"}],
                    "variations": [
                        {
                            "attribute_combinations": [
                                {"id": "COLOR", "value_name": "Rojo"},
                                {"id": "SIZE", "value_name": "M"},
                            ],
                            "attributes": [
                                {"id": "SIZE_GRID_ROW_ID", "value_name": "5682895:1"},
                            ],
                        }
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )

        monkeypatch.setattr(
            "mercado_ops.core.publish_create._preflight_validate",
            lambda request, draft, attr_cache: {"errors": [], "warnings": []},
        )
        monkeypatch.setattr(
            "mercado_ops.core.publish_create._resolve_price",
            lambda request: 25000,
        )
        monkeypatch.setattr(
            "mercado_ops.core.publish_create._build_payload",
            lambda request, draft, attr_cache, picture_uploads, price: {
                "_captured_size_chart": draft.get("size_chart")
            },
        )
        monkeypatch.setattr(
            "mercado_ops.core.publish_create._execute_api",
            lambda request, payload, ws_dir: {"id": "MLC1956503687", "_method": "PUT"},
        )
        monkeypatch.setattr(
            "mercado_ops.core.publish_create._verify_creation",
            lambda result, ws_dir, store_key: {"warnings": []},
        )
        monkeypatch.setattr(
            "mercado_ops.core.publish_create._post_setup",
            lambda request, item_id, ws_dir: {"paused": False, "description_added": False},
        )

        result = run_publish_create(
            PublishCreateRequest(
                store_key="jingjing-mlc",
                product_key="test-001",
                amend=True,
                item_id="MLC1956503687",
                workspace_dir=str(workspace),
            )
        )

        saved = json.loads(draft_path.read_text(encoding="utf-8"))
        assert saved["size_chart"] == {"grid_id": "5682895", "rows": {"M": {"row_id": "5682895:1"}}}
        assert result["item_id"] == "MLC1956503687"

    def test_amend_picture_format(self, publish_draft, category_info, picture_uploads):
        """Amend mode → pictures use 'id' format, not 'source'."""
        req = PublishCreateRequest(store_key="jingjing-mlc", product_key="test-001", amend=True, item_id="MLC123")
        price = 25000
        payload = _build_payload(req, publish_draft, category_info, picture_uploads, price)

        for pic in payload["pictures"]:
            assert "source" not in pic
            assert "id" in pic

    def test_non_modifiable_filtered(self, publish_draft, category_info, picture_uploads):
        """Attributes marked non_modifiable are removed from payload."""
        req = PublishCreateRequest(store_key="jingjing-mlc", product_key="test-001")
        price = 25000
        payload = _build_payload(req, publish_draft, category_info, picture_uploads, price)

        attr_ids = {a["id"] for a in payload["attributes"]}
        assert "IS_EMERGING_BRAND" not in attr_ids
        assert "WITH_VIRTUAL_TRY_ON" not in attr_ids

    def test_variation_picture_ids(self, publish_draft, category_info, picture_uploads):
        """Each variation has picture_ids matching its variant_key."""
        req = PublishCreateRequest(store_key="jingjing-mlc", product_key="test-001")
        price = 25000
        payload = _build_payload(req, publish_draft, category_info, picture_uploads, price)

        for var in payload["variations"]:
            assert len(var["picture_ids"]) == 2  # hero + detail
            assert var["available_quantity"] == 5  # default stock
            assert var["price"] == 25000

    # ── Hero-first tests ───────────────────────────────────────────

    def test_variation_picture_ids_hero_first(self, publish_draft, category_info):
        """Same variant uploads [detail, detail, hero] → picture_ids[0] must be hero."""
        uploads = [
            {"key": "img-1", "variant_key": "rojo", "sub_role": "detail", "picture_id": "pid-rojo-d1", "url": "http://mlc/rojo-d1.jpg"},
            {"key": "img-2", "variant_key": "rojo", "sub_role": "detail", "picture_id": "pid-rojo-d2", "url": "http://mlc/rojo-d2.jpg"},
            {"key": "img-3", "variant_key": "rojo", "sub_role": "hero", "picture_id": "pid-rojo-h",  "url": "http://mlc/rojo-h.jpg"},
            {"key": "img-4", "variant_key": "negro", "sub_role": "hero", "picture_id": "pid-negro-h", "url": "http://mlc/negro-h.jpg"},
            {"key": "img-5", "variant_key": "negro", "sub_role": "detail", "picture_id": "pid-negro-d", "url": "http://mlc/negro-d.jpg"},
        ]
        req = PublishCreateRequest(store_key="jingjing-mlc", product_key="test-001")
        price = 25000
        payload = _build_payload(req, publish_draft, category_info, uploads, price)

        # rojo: hero is img-3 → must be first
        rojo_var = [v for v in payload["variations"] if "Rojo" in str(v["attribute_combinations"])]
        assert len(rojo_var) == 1
        assert rojo_var[0]["picture_ids"][0] == "pid-rojo-h"

        # negro: hero is img-4 → must be first
        negro_var = [v for v in payload["variations"] if "Negro" in str(v["attribute_combinations"])]
        assert len(negro_var) == 1
        assert negro_var[0]["picture_ids"][0] == "pid-negro-h"

        # Both variations: hero first, detail second
        assert rojo_var[0]["picture_ids"] == ["pid-rojo-h", "pid-rojo-d1", "pid-rojo-d2"]
        assert negro_var[0]["picture_ids"] == ["pid-negro-h", "pid-negro-d"]

    def test_listing_representative_hero_first(self, publish_draft, category_info):
        """No listing-level images → each variant group rep must be hero, not first-by-encounter.
        Also: variant group order must be stable (insertion order, not set iteration).
        """
        uploads = [
            {"key": "img-1", "variant_key": "rojo",   "sub_role": "detail", "picture_id": "pid-rojo-d", "url": "http://mlc/rojo-d.jpg"},
            {"key": "img-2", "variant_key": "rojo",   "sub_role": "hero",   "picture_id": "pid-rojo-h", "url": "http://mlc/rojo-h.jpg"},
            {"key": "img-3", "variant_key": "negro",  "sub_role": "detail", "picture_id": "pid-negro-d", "url": "http://mlc/negro-d.jpg"},
            {"key": "img-4", "variant_key": "negro",  "sub_role": "hero",   "picture_id": "pid-negro-h", "url": "http://mlc/negro-h.jpg"},
        ]
        req = PublishCreateRequest(store_key="jingjing-mlc", product_key="test-001")
        price = 25000
        payload = _build_payload(req, publish_draft, category_info, uploads, price)

        # pictues in "source" format (not amend mode)
        rep_sources = [p["source"] for p in payload["pictures"]]
        assert "http://mlc/rojo-h.jpg" in rep_sources, f"rojo rep should be hero, got {rep_sources}"
        assert "http://mlc/negro-h.jpg" in rep_sources, f"negro rep should be hero, got {rep_sources}"
        # Detail images should NOT be representatives
        assert "http://mlc/rojo-d.jpg" not in rep_sources
        assert "http://mlc/negro-d.jpg" not in rep_sources
        # Variant group order must be stable: rojo (first encountered) before negro
        assert rep_sources == ["http://mlc/rojo-h.jpg", "http://mlc/negro-h.jpg"], (
            f"expected [rojo, negro], got {rep_sources}"
        )

    def test_old_picture_uploads_self_heal(self, publish_draft, category_info):
        """picture_uploads without sub_role, but draft.media_assets has sub_role → self-heal."""
        # picture_uploads without sub_role (old draft style)
        raw_uploads = [
            {"key": "img-1", "variant_key": "rojo",  "picture_id": "pid-rojo-1", "url": "http://mlc/r1.jpg"},
            {"key": "img-2", "variant_key": "rojo",  "picture_id": "pid-rojo-2", "url": "http://mlc/r2.jpg"},
            {"key": "img-3", "variant_key": "negro", "picture_id": "pid-negro-1", "url": "http://mlc/n1.jpg"},
            {"key": "img-4", "variant_key": "negro", "picture_id": "pid-negro-2", "url": "http://mlc/n2.jpg"},
        ]
        # Run through normalize (simulating _upload_images)
        norm_uploads, _ = _normalize_picture_uploads(publish_draft, raw_uploads)

        # sub_role should be backfilled from draft.media_assets
        rojo_entries = [u for u in norm_uploads if u["variant_key"] == "rojo"]
        assert rojo_entries[0]["sub_role"] == "hero", "img-1 should get sub_role=hero from media_assets"
        assert rojo_entries[1]["sub_role"] == "detail", "img-2 should get sub_role=detail from media_assets"

        # Build payload with normalized uploads
        req = PublishCreateRequest(store_key="jingjing-mlc", product_key="test-001")
        price = 25000
        payload = _build_payload(req, publish_draft, category_info, norm_uploads, price)

        # Hero should be first in variations
        rojo_var = [v for v in payload["variations"] if "Rojo" in str(v["attribute_combinations"])]
        assert len(rojo_var) == 1
        assert rojo_var[0]["picture_ids"][0] == "pid-rojo-1"  # img-1 has hero after normalization

        # Listing rep should be hero
        rep_sources = [p["source"] for p in payload["pictures"]]
        assert "http://mlc/r1.jpg" in rep_sources

    def test_no_hero_graceful_degradation(self, publish_draft, category_info, caplog):
        """Variant with only detail images → no crash, stable sort, warning."""
        uploads = [
            {"key": "img-a", "variant_key": "rojo",  "sub_role": "detail", "picture_id": "pid-rojo-d1", "url": "http://mlc/r1.jpg"},
            {"key": "img-b", "variant_key": "rojo",  "sub_role": "detail", "picture_id": "pid-rojo-d2", "url": "http://mlc/r2.jpg"},
            {"key": "img-c", "variant_key": "negro", "sub_role": "hero",   "picture_id": "pid-negro-h", "url": "http://mlc/n1.jpg"},
        ]
        req = PublishCreateRequest(store_key="jingjing-mlc", product_key="test-001")
        price = 25000
        with caplog.at_level(logging.WARNING):
            payload = _build_payload(req, publish_draft, category_info, uploads, price)

        # Should not crash
        assert len(payload["variations"]) == 2

        # rojo: no hero → warning logged
        assert "no hero image" in caplog.text
        assert "rojo" in caplog.text

        # rojo: stable sort by key (img-a before img-b)
        rojo_var = [v for v in payload["variations"] if "Rojo" in str(v["attribute_combinations"])]
        assert rojo_var[0]["picture_ids"] == ["pid-rojo-d1", "pid-rojo-d2"]

        # negro: has hero → warning not for it
        negro_var = [v for v in payload["variations"] if "Negro" in str(v["attribute_combinations"])]
        assert negro_var[0]["picture_ids"][0] == "pid-negro-h"
