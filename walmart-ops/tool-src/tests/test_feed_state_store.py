from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from walmart_ops.runtime.feed_state_store import FeedStateStore


class FeedStateStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-feed-store-test"

    def test_write_and_read(self) -> None:
        store = FeedStateStore(self.store_key, workspace_dir=str(self.temp_dir))
        state = FeedStateStore.new_submission("shawl-1", "MP_ITEM_INTL", "feed-abc")
        store.write("shawl-1", state)

        self.assertTrue(store.exists("shawl-1"))
        readback = store.read("shawl-1")
        self.assertEqual(readback["feed_id"], "feed-abc")
        self.assertEqual(readback["status"], "submitted")

    def test_read_missing_raises(self) -> None:
        store = FeedStateStore(self.store_key, workspace_dir=str(self.temp_dir))
        with self.assertRaises(FileNotFoundError):
            store.read("nonexistent")

    def test_list_keys(self) -> None:
        store = FeedStateStore(self.store_key, workspace_dir=str(self.temp_dir))
        store.write("a", {})
        store.write("b", {})
        self.assertEqual(store.list_keys(), ["a", "b"])

    def test_list_keys_empty(self) -> None:
        store = FeedStateStore(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertEqual(store.list_keys(), [])

    def test_new_submission_defaults(self) -> None:
        state = FeedStateStore.new_submission("p1", "MP_MAINTENANCE")
        self.assertEqual(state["product_key"], "p1")
        self.assertEqual(state["feed_type"], "MP_MAINTENANCE")
        self.assertIsNone(state["feed_id"])
        self.assertEqual(state["status"], "draft")
        self.assertEqual(state["errors"], [])

    def test_new_submission_with_feed_id(self) -> None:
        state = FeedStateStore.new_submission("p1", "MP_ITEM_INTL", "feed-xyz")
        self.assertEqual(state["feed_id"], "feed-xyz")
        self.assertEqual(state["status"], "submitted")

    # ── Environment isolation ──────────────────────────────────────────

    def test_feed_state_env_isolation(self) -> None:
        """Prod and sandbox feed states must not share paths."""
        sandbox = FeedStateStore(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        prod = FeedStateStore(self.store_key, environment="production", workspace_dir=str(self.temp_dir))

        sandbox.write("p1", FeedStateStore.new_submission("p1", "MP_ITEM_INTL", "feed-sbx"))
        prod.write("p1", FeedStateStore.new_submission("p1", "MP_ITEM_INTL", "feed-prd"))

        self.assertEqual(sandbox.read("p1")["feed_id"], "feed-sbx")
        self.assertEqual(prod.read("p1")["feed_id"], "feed-prd")

    def test_feed_state_env_scoped_path(self) -> None:
        """With environment, feed state uses env-scoped directory."""
        store = FeedStateStore(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        store.write("test-item", FeedStateStore.new_submission("test-item", "MP_ITEM_INTL"))

        expected = self.temp_dir / "state" / self.store_key / "feeds" / "sandbox" / "test-item.json"
        self.assertTrue(expected.exists())

    def test_listing_draft_env_isolation(self) -> None:
        """Prod and sandbox listing drafts must not share paths."""
        from walmart_ops.runtime.listing_draft_store import ListingDraftStore
        sandbox = ListingDraftStore(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        prod = ListingDraftStore(self.store_key, environment="production", workspace_dir=str(self.temp_dir))

        sandbox.write("p1", {"env": "sandbox"})
        prod.write("p1", {"env": "production"})

        self.assertEqual(sandbox.read("p1")["env"], "sandbox")
        self.assertEqual(prod.read("p1")["env"], "production")

    def test_listing_draft_env_scoped_path(self) -> None:
        from walmart_ops.runtime.listing_draft_store import ListingDraftStore
        store = ListingDraftStore(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        store.write("test-item", {})

        expected = self.temp_dir / "state" / self.store_key / "listing-drafts" / "sandbox" / "test-item.json"
        self.assertTrue(expected.exists())


if __name__ == "__main__":
    unittest.main()
