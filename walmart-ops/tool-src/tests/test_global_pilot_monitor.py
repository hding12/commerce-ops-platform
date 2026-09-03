from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from walmart_ops.core.feed_monitor_global_pilot import (
    GlobalPilotFeedMonitorError,
    monitor_feed_global_pilot,
)
from walmart_ops.runtime.feed_state_store import FeedStateStore
from walmart_ops.runtime.feed_state_store_global_pilot import (
    GlobalPilotFeedStateStore,
)
from walmart_ops.walmart.feeds import get_feed_status_global


class GlobalPilotFeedMonitorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-global-pilot-monitor"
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

        pilot_store = GlobalPilotFeedStateStore(
            self.store_key, self.environment, str(self.temp_dir)
        )
        state = pilot_store.new_submission(
            self.product_key, "MP_ITEM_INTL", "feed-global-001"
        )
        pilot_store.write(self.product_key, state)

    def test_missing_pilot_state_raises(self) -> None:
        with self.assertRaises(GlobalPilotFeedMonitorError):
            monitor_feed_global_pilot(
                "missing-product",
                self.store_key,
                self.environment,
                str(self.temp_dir),
            )

    @patch("walmart_ops.core.feed_monitor_global_pilot.get_feed_status_global")
    def test_monitor_persists_latest_status_response(self, mock_status) -> None:
        mock_status.return_value = {
            "feedId": "feed-global-001",
            "feedStatus": "INPROGRESS",
            "itemsReceived": 0,
            "itemsProcessing": 0,
        }

        state = monitor_feed_global_pilot(
            self.product_key,
            self.store_key,
            self.environment,
            str(self.temp_dir),
        )

        self.assertEqual(state["status"], "INPROGRESS")
        self.assertEqual(state["latest_status_response"]["feedStatus"], "INPROGRESS")
        self.assertEqual(state["final_diagnostic_outcome"], "in_progress")

    @patch("walmart_ops.core.feed_monitor_global_pilot.get_feed_error_summary_global")
    @patch("walmart_ops.core.feed_monitor_global_pilot.get_feed_status_global")
    def test_monitor_terminal_error_persists_error_summary(
        self, mock_status, mock_summary
    ) -> None:
        mock_status.return_value = {
            "feedId": "feed-global-001",
            "feedStatus": "ERROR",
            "itemsReceived": 0,
            "itemsProcessing": 0,
        }
        mock_summary.return_value = {"errors": [], "payload": {"totalResults": 0}}

        state = monitor_feed_global_pilot(
            self.product_key,
            self.store_key,
            self.environment,
            str(self.temp_dir),
        )

        self.assertEqual(state["status"], "ERROR")
        self.assertIn("latest_error_summary_response", state)
        self.assertEqual(
            state["final_diagnostic_outcome"],
            "terminal_error_before_item_ingestion",
        )

    @patch("walmart_ops.core.feed_monitor_global_pilot.get_feed_status_global")
    def test_monitor_does_not_touch_legacy_feed_state(self, mock_status) -> None:
        mock_status.return_value = {
            "feedId": "feed-global-001",
            "feedStatus": "RECEIVED",
            "itemsReceived": 1,
            "itemsProcessing": 0,
        }
        legacy_store = FeedStateStore(
            self.store_key, self.environment, str(self.temp_dir)
        )
        legacy_store.write(self.product_key, {"status": "legacy-unchanged"})

        monitor_feed_global_pilot(
            self.product_key,
            self.store_key,
            self.environment,
            str(self.temp_dir),
        )

        legacy = legacy_store.read(self.product_key)
        self.assertEqual(legacy["status"], "legacy-unchanged")


class GlobalPilotFeedStatusApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-global-pilot-status"
        self.environment = "production"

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

    @patch("walmart_ops.walmart.feeds.http_get")
    @patch("walmart_ops.walmart.feeds.build_global_marketplace_api_headers")
    def test_get_feed_status_global_direct_path_sets_include_details(
        self, mock_headers, mock_get
    ) -> None:
        mock_headers.return_value = {"Authorization": "Basic x"}
        mock_get.return_value.status_code = 200
        mock_get.return_value.content = b"{}"
        mock_get.return_value.json.return_value = {}

        get_feed_status_global(
            "feed-global-001",
            self.store_key,
            self.environment,
            str(self.temp_dir),
        )

        self.assertEqual(mock_get.call_count, 1)
        call_kwargs = mock_get.call_args.kwargs
        self.assertEqual(call_kwargs["params"], {"includeDetails": "true"})

    @patch("walmart_ops.walmart.feeds.http_get")
    @patch("walmart_ops.walmart.feeds.build_global_marketplace_api_headers")
    def test_get_feed_status_global_fallback_keeps_include_details(
        self, mock_headers, mock_get
    ) -> None:
        mock_headers.return_value = {"Authorization": "Basic x"}

        first = unittest.mock.Mock()
        first.status_code = 404
        first.content = b""
        first.text = ""

        second = unittest.mock.Mock()
        second.status_code = 200
        second.content = b"{}"
        second.json.return_value = {}

        mock_get.side_effect = [first, second]

        get_feed_status_global(
            "feed-global-001",
            self.store_key,
            self.environment,
            str(self.temp_dir),
        )

        self.assertEqual(mock_get.call_count, 2)
        fallback_kwargs = mock_get.call_args.kwargs
        self.assertEqual(
            fallback_kwargs["params"],
            {"feedId": "feed-global-001", "includeDetails": "true"},
        )


if __name__ == "__main__":
    unittest.main()
