from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from walmart_ops.core.environment_gate import EnvironmentGateError
from walmart_ops.core.feed_submit import submit_item_feed, FeedSubmitError
from walmart_ops.runtime.feed_state_store import FeedStateStore
from walmart_ops.runtime.listing_draft_store import ListingDraftStore


class FeedSubmitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-feed-submit-test"
        self.environment = "sandbox"

        # Set up test secrets so ApiClient can init
        secrets_dir = self.temp_dir / "secrets" / self.store_key
        secrets_dir.mkdir(parents=True)
        (secrets_dir / "walmart-app.sandbox.json").write_text(
            json.dumps({
                "client_id": "test-cid", "client_secret": "test-csecret",
                "market": "cl", "environment": "sandbox",
            }),
            encoding="utf-8",
        )
        # Production secrets for the production test
        (secrets_dir / "walmart-app.production.json").write_text(
            json.dumps({
                "client_id": "test-cid", "client_secret": "test-csecret",
                "market": "cl", "environment": "production",
            }),
            encoding="utf-8",
        )

        # Pre-populate listing drafts for both sandbox and production
        self.draft = {
            "product_key": "shawl-test",
            "product_type": "shawl",
            "feed_type": "MP_ITEM_INTL",
            "category_path": "Home > Blankets",
            "projection": {
                "title": "Chal Negro",
                "short_description": "Chal de acrílico",
                "features": ["Algodón"],
                "description": "Chal suave.",
            },
            "item_identifiers": {"sku": "shawl-test", "gtin": None, "upc": None},
            "media_references": [{"asset_key": "img-1", "source_path": "/a.png", "is_hero": True}],
            "_raw_facts": {"color": "black", "main_material": "acrylic"},
            "spec": {"product_type": "SHAWL", "spec_version": "4.2"},
            "channel_hints": {"price_target_hint": 19990},
            "submission_readiness": {
                "price_ready": True,
                "category_spec_ready": True,
                "image_set_ready": True,
                "blocking_reasons": [],
            },
            "image_selection_plan": {
                "status": "ready",
                "max_images": 20,
                "selected_asset_keys": ["img-1"],
                "dropped_asset_keys": [],
            },
        }
        # Sandbox draft
        store = ListingDraftStore(self.store_key, self.environment, str(self.temp_dir))
        store.write("shawl-test", self.draft)
        # Production draft (same content, different environment scope)
        prod_store = ListingDraftStore(self.store_key, "production", str(self.temp_dir))
        prod_store.write("shawl-test", self.draft)

    def test_submit_missing_draft_raises(self) -> None:
        with self.assertRaises(FeedSubmitError):
            submit_item_feed("nonexistent", self.store_key, self.environment, str(self.temp_dir))

    @patch("walmart_ops.walmart.auth.get_token")
    @patch("walmart_ops.walmart.feeds.http_post_multipart")
    def test_submit_success(self, mock_post, mock_token) -> None:
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {"feedId": "feed-12345"}
        mock_post.return_value.content = b'{"feedId":"feed-12345"}'

        state = submit_item_feed("shawl-test", self.store_key, self.environment, str(self.temp_dir))

        self.assertEqual(state["feed_id"], "feed-12345")
        self.assertEqual(state["status"], "submitted")
        self.assertEqual(state["product_key"], "shawl-test")

        # Verify persisted
        feed_store = FeedStateStore(self.store_key, self.environment, str(self.temp_dir))
        self.assertTrue(feed_store.exists("shawl-test"))
        self.assertIn("feed_xml_snippet", state)

    @patch("walmart_ops.walmart.auth.get_token")
    @patch("walmart_ops.walmart.feeds.http_post_json")
    def test_submit_success_raw_json_contract(self, mock_post, mock_token) -> None:
        draft = dict(self.draft)
        draft["item_identifiers"] = {
            "sku": "shawl-test",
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
                    "modelNumber": "shawl-test",
                },
            },
        }
        store = ListingDraftStore(self.store_key, self.environment, str(self.temp_dir))
        store.write("shawl-test", draft)

        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {"feedId": "feed-json-123"}
        mock_post.return_value.content = b'{"feedId":"feed-json-123"}'

        state = submit_item_feed("shawl-test", self.store_key, self.environment, str(self.temp_dir))

        self.assertEqual(state["feed_id"], "feed-json-123")
        self.assertIn("feed_json_snippet", state)
        self.assertNotIn("feed_xml_snippet", state)
        mock_post.assert_called_once()

    @patch("walmart_ops.walmart.auth.get_token")
    @patch("walmart_ops.walmart.feeds.http_post_multipart")
    def test_submit_api_error(self, mock_post, mock_token) -> None:
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        mock_post.return_value.status_code = 400
        mock_post.return_value.text = "Bad Request"

        with self.assertRaises(FeedSubmitError):
            submit_item_feed("shawl-test", self.store_key, self.environment, str(self.temp_dir))

    @patch("walmart_ops.walmart.auth.get_token")
    @patch("walmart_ops.walmart.feeds.http_post_multipart")
    def test_submit_missing_feed_id(self, mock_post, mock_token) -> None:
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {"status": "OK"}  # no feedId

        with self.assertRaises(FeedSubmitError):
            submit_item_feed("shawl-test", self.store_key, self.environment, str(self.temp_dir))

    # ── Explicit environment requirement tests ────────────────────────

    def test_submit_feed_without_environment_raises(self) -> None:
        """No --environment → FeedSubmitError with actionable message."""
        with self.assertRaises(FeedSubmitError) as cm:
            submit_item_feed("shawl-test", self.store_key, workspace_dir=str(self.temp_dir))
        msg = str(cm.exception)
        self.assertIn("requires an explicit --environment", msg)
        self.assertIn("--environment sandbox", msg)
        self.assertIn("--environment production --confirm-live-write", msg)

    # ── Production gate tests ──────────────────────────────────────────

    def test_production_without_confirm_raises(self) -> None:
        """Production environment without --confirm-live-write → EnvironmentGateError."""
        with self.assertRaises(EnvironmentGateError) as cm:
            submit_item_feed("shawl-test", self.store_key, "production", str(self.temp_dir))
        self.assertIn("--confirm-live-write", str(cm.exception))

    @patch("walmart_ops.walmart.auth.get_token")
    @patch("walmart_ops.walmart.feeds.http_post_multipart")
    def test_production_with_confirm_success(self, mock_post, mock_token) -> None:
        """Production with --confirm-live-write passes gate and reaches API."""
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {"feedId": "feed-production"}
        mock_post.return_value.content = b'{"feedId":"feed-production"}'

        state = submit_item_feed(
            "shawl-test", self.store_key, "production",
            str(self.temp_dir), confirm_live_write=True,
        )

        self.assertEqual(state["feed_id"], "feed-production")
        self.assertEqual(state["status"], "submitted")
        mock_post.assert_called_once()  # verify API was actually reached

    # ── Contract preflight tests ───────────────────────────────────────

    @patch("walmart_ops.walmart.feeds.http_post_multipart")
    @patch("walmart_ops.walmart.auth.get_token")
    def test_contract_failure_blocks_api_submit(self, mock_token, mock_post) -> None:
        """Contract preflight failure must NOT reach the API."""
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        # Produce invalid XML that will fail contract check
        import walmart_ops.core.feed_submit as fs
        orig_xml = fs.item_feed_xml
        fs.item_feed_xml = lambda items, feed_type="MP_ITEM_INTL": (
            "<MPItemFeed><MPItem><sku>x</sku></MPItem></MPItemFeed>"
        )
        try:
            with self.assertRaises(FeedSubmitError) as ctx:
                submit_item_feed(
                    "shawl-test", self.store_key, self.environment,
                    str(self.temp_dir),
                )
            self.assertIn("MPItemFeedHeader", str(ctx.exception))
            mock_post.assert_not_called()  # API never reached
        finally:
            fs.item_feed_xml = orig_xml


if __name__ == "__main__":
    unittest.main()
