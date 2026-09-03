from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from walmart_ops.core.feed_monitor import monitor_feed, FeedMonitorError
from walmart_ops.runtime.feed_state_store import FeedStateStore


class FeedMonitorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-monitor-test"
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

        # Pre-populate feed state
        self.feed_state = FeedStateStore.new_submission("shawl-1", "MP_ITEM_INTL", "feed-001")
        self.feed_state["submitted_at"] = "2026-05-26T10:00:00+00:00"
        store = FeedStateStore(self.store_key, self.environment, str(self.temp_dir))
        store.write("shawl-1", self.feed_state)

    def test_monitor_missing_state_raises(self) -> None:
        with self.assertRaises(FeedMonitorError):
            monitor_feed("nonexistent", self.store_key, self.environment, str(self.temp_dir))

    def test_monitor_state_without_feed_id_raises(self) -> None:
        bad_state = {"product_key": "x", "status": "draft", "feed_id": None}
        store = FeedStateStore(self.store_key, self.environment, str(self.temp_dir))
        store.write("bad", bad_state)
        with self.assertRaises(FeedMonitorError):
            monitor_feed("bad", self.store_key, self.environment, str(self.temp_dir))

    @patch("walmart_ops.walmart.auth.get_token")
    @patch("walmart_ops.walmart.feeds.ApiClient.get")
    def test_monitor_feed_status_update(self, mock_get, mock_token) -> None:
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        mock_get.return_value = {
            "status": "OK",
            "payload": {"totalResults": 1, "results": {"feed": [{"feedStatus": "PROCESSED"}]}},
        }

        state = monitor_feed("shawl-1", self.store_key, self.environment, str(self.temp_dir))

        self.assertEqual(state["status"], "PROCESSED")
        self.assertEqual(
            state["feed_status_response"]["payload"]["results"]["feed"][0]["feedStatus"],
            "PROCESSED",
        )
        # Status check appended
        checks = state["status_checks"]
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0]["feed_status"], "PROCESSED")

    @patch("walmart_ops.walmart.auth.get_token")
    @patch("walmart_ops.walmart.feeds.ApiClient.get")
    def test_monitor_item_status_on_processed(self, mock_get, mock_token) -> None:
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }

        # First call: feed status. Second call: item status.
        mock_get.side_effect = [
            {
                "status": "OK",
                "payload": {"totalResults": 1, "results": {"feed": [{"feedStatus": "PROCESSED"}]}},
            },
            {"sku": "shawl-1", "publishedStatus": "PUBLISHED"},
        ]

        state = monitor_feed("shawl-1", self.store_key, self.environment, str(self.temp_dir))

        self.assertEqual(state["status"], "PROCESSED")
        self.assertEqual(state["item_status"], "PUBLISHED")

    @patch("walmart_ops.walmart.auth.get_token")
    @patch("walmart_ops.walmart.feeds.ApiClient.get")
    def test_monitor_in_progress_no_item_check(self, mock_get, mock_token) -> None:
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        mock_get.return_value = {
                "status": "OK",
                "payload": {"totalResults": 1, "results": {"feed": [{"feedStatus": "INPROGRESS"}]}},
            }

        state = monitor_feed("shawl-1", self.store_key, self.environment, str(self.temp_dir))

        self.assertEqual(state["status"], "INPROGRESS")
        # Item status should NOT be queried yet
        self.assertIsNone(state.get("item_status"))

    @patch("walmart_ops.walmart.auth.get_token")
    @patch("walmart_ops.walmart.feeds.ApiClient.get")
    def test_monitor_persists_after_poll(self, mock_get, mock_token) -> None:
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        mock_get.return_value = {
                "status": "OK",
                "payload": {"totalResults": 1, "results": {"feed": [{"feedStatus": "RECEIVED"}]}},
            }

        monitor_feed("shawl-1", self.store_key, self.environment, str(self.temp_dir))

        # Verify persistence
        store = FeedStateStore(self.store_key, self.environment, str(self.temp_dir))
        persisted = store.read("shawl-1")
        self.assertEqual(persisted["status"], "RECEIVED")

    @patch("walmart_ops.walmart.auth.get_token")
    @patch("walmart_ops.walmart.feeds.ApiClient.get")
    def test_monitor_wrong_env_does_not_find(self, mock_get, mock_token) -> None:
        """Monitor in wrong environment must not read state from another env."""
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }

        # feed state written under sandbox
        from walmart_ops.core.feed_monitor import FeedMonitorError
        with self.assertRaises(FeedMonitorError) as ctx:
            monitor_feed("shawl-1", self.store_key, "production", str(self.temp_dir))
        self.assertIn("No feed state", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
