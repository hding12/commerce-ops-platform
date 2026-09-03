from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from walmart_ops.core.feed_submit_global_pilot import (
    GlobalPilotFeedSubmitError,
    submit_item_feed_global_pilot,
)
from walmart_ops.runtime.feed_state_store import FeedStateStore
from walmart_ops.runtime.feed_state_store_global_pilot import (
    GlobalPilotFeedStateStore,
)
from walmart_ops.runtime.listing_draft_store import ListingDraftStore


class GlobalPilotFeedStateStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-global-pilot-store"
        self.environment = "production"

    def test_write_and_read_isolated_pilot_state(self) -> None:
        store = GlobalPilotFeedStateStore(
            self.store_key, self.environment, str(self.temp_dir)
        )
        state = store.new_submission(
            "shawl-acrylic-black-001", "MP_ITEM_INTL", "feed-global-001"
        )
        store.write("shawl-acrylic-black-001", state)

        self.assertTrue(store.exists("shawl-acrylic-black-001"))
        loaded = store.read("shawl-acrylic-black-001")
        self.assertEqual(loaded["feed_id"], "feed-global-001")
        self.assertEqual(loaded["submission_mode"], "global_pilot")


class GlobalPilotFeedSubmitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-global-pilot-submit"
        self.environment = "production"
        self.product_key = "shawl-acrylic-black-001"

        secrets_dir = self.temp_dir / "secrets" / self.store_key
        secrets_dir.mkdir(parents=True)
        (secrets_dir / "walmart-app.production.json").write_text(
            json.dumps(
                {
                    "client_id": "test-cid",
                    "client_secret": "test-csecret",
                    "market": "cl",
                    "environment": "production",
                }
            ),
            encoding="utf-8",
        )

        self.draft = {
            "product_key": self.product_key,
            "product_type": "shawl",
            "feed_type": "MP_ITEM_INTL",
            "category_path": "Clothing > Scarves & Wraps",
            "projection": {
                "title": "Chal Negro",
                "short_description": "Chal de acrílico",
                "features": ["Acrílico", "Geométrico"],
                "description": "Chal suave.",
            },
            "item_identifiers": {
                "sku": self.product_key,
                "gtin": "00202651560180",
                "upc": None,
            },
            "media_references": [
                {"asset_key": "img-1", "source_path": "/a.png", "is_hero": True}
            ],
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
            "walmart_raw_contract": {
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
                        "modelNumber": self.product_key,
                    },
                },
            },
        }
        ListingDraftStore(
            self.store_key, self.environment, str(self.temp_dir)
        ).write(self.product_key, self.draft)

    def test_submit_global_pilot_requires_production(self) -> None:
        with self.assertRaises(GlobalPilotFeedSubmitError) as cm:
            submit_item_feed_global_pilot(
                self.product_key,
                self.store_key,
                "sandbox",
                str(self.temp_dir),
                confirm_live_write=True,
            )
        self.assertIn("production only", str(cm.exception))

    def test_submit_global_pilot_requires_whitelisted_product(self) -> None:
        ListingDraftStore(
            self.store_key, self.environment, str(self.temp_dir)
        ).write("other-product", dict(self.draft, product_key="other-product"))
        with self.assertRaises(GlobalPilotFeedSubmitError) as cm:
            submit_item_feed_global_pilot(
                "other-product",
                self.store_key,
                self.environment,
                str(self.temp_dir),
                confirm_live_write=True,
            )
        self.assertIn("only supports", str(cm.exception))

    def test_submit_global_pilot_requires_raw_contract(self) -> None:
        draft = dict(self.draft)
        draft.pop("walmart_raw_contract", None)
        ListingDraftStore(
            self.store_key, self.environment, str(self.temp_dir)
        ).write(self.product_key, draft)
        with self.assertRaises(GlobalPilotFeedSubmitError) as cm:
            submit_item_feed_global_pilot(
                self.product_key,
                self.store_key,
                self.environment,
                str(self.temp_dir),
                confirm_live_write=True,
            )
        self.assertIn("walmart_raw_contract", str(cm.exception))

    @patch("walmart_ops.walmart.auth.get_token")
    @patch("walmart_ops.walmart.feeds.http_post_multipart")
    def test_submit_global_pilot_success_writes_isolated_state(
        self, mock_post, mock_token
    ) -> None:
        mock_token.return_value = {
            "access_token": "d",
            "token_type": "Bearer",
            "expires_at": 9999999999,
            "store_key": self.store_key,
        }
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {"feedId": "feed-global-123"}
        mock_post.return_value.content = b'{"feedId":"feed-global-123"}'

        state = submit_item_feed_global_pilot(
            self.product_key,
            self.store_key,
            self.environment,
            str(self.temp_dir),
            confirm_live_write=True,
        )

        self.assertEqual(state["feed_id"], "feed-global-123")
        self.assertEqual(state["submission_mode"], "global_pilot")
        self.assertIn("feed_json_snippet", state)
        self.assertEqual(state["transport_contract"], "multipart_json_file")

        pilot_store = GlobalPilotFeedStateStore(
            self.store_key, self.environment, str(self.temp_dir)
        )
        self.assertTrue(pilot_store.exists(self.product_key))

        legacy_store = FeedStateStore(
            self.store_key, self.environment, str(self.temp_dir)
        )
        self.assertFalse(legacy_store.exists(self.product_key))

        mock_post.assert_called_once()
        call_kwargs = mock_post.call_args.kwargs
        self.assertEqual(
            call_kwargs["fields"]["file"][0], "MP_ITEM_INTL.json"
        )
        self.assertEqual(
            call_kwargs["fields"]["file"][2], "application/json"
        )


if __name__ == "__main__":
    unittest.main()
