"""Integration tests for meli/insights_fetcher.py.

setUp will try to auto-refresh token if expired. Fails hard if unreachable.
"""
from __future__ import annotations

import json
import unittest

from tests.integration_helpers import get_workspace, verify_connectivity


class TestFetcherIntegration(unittest.TestCase):
    """Tests that fetch_snapshot works end-to-end against real Meli APIs."""

    @classmethod
    def setUpClass(cls):
        cls.ws = get_workspace()
        cls.store = "jingjing-mlc"
        try:
            verify_connectivity(cls.store)
        except FileNotFoundError as e:
            raise unittest.SkipTest(f"Token file missing: {e}") from e
        except Exception as e:
            raise RuntimeError(
                f"Cannot connect to Meli API for store '{cls.store}'. "
                f"Token refresh failed: {e}."
            ) from e

    def test_fetch_snapshot_returns_dict(self):
        """Fetch returns a dict with expected top-level keys."""
        from mercado_ops.meli.insights_fetcher import fetch_snapshot

        snapshot = fetch_snapshot(self.ws, self.store)

        self.assertIsInstance(snapshot, dict)
        self.assertIn("date", snapshot)
        self.assertIn("fetched_at", snapshot)
        self.assertIn("orders", snapshot)
        self.assertIn("questions", snapshot)
        self.assertIn("reputation", snapshot)
        self.assertIn("items", snapshot)

    def test_fetch_snapshot_orders_structure(self):
        """orders has today and today_amount_clp fields."""
        from mercado_ops.meli.insights_fetcher import fetch_snapshot

        snapshot = fetch_snapshot(self.ws, self.store)
        orders = snapshot["orders"]
        self.assertIn("today", orders)
        self.assertIn("today_amount_clp", orders)
        self.assertIsInstance(orders["today"], int)
        self.assertIsInstance(orders["today_amount_clp"], int)

    def test_fetch_snapshot_questions_structure(self):
        """questions has unanswered field."""
        from mercado_ops.meli.insights_fetcher import fetch_snapshot

        snapshot = fetch_snapshot(self.ws, self.store)
        self.assertIn("unanswered", snapshot["questions"])
        self.assertIsInstance(snapshot["questions"]["unanswered"], int)

    def test_fetch_snapshot_reputation_structure(self):
        """reputation has level and rate fields."""
        from mercado_ops.meli.insights_fetcher import fetch_snapshot

        snapshot = fetch_snapshot(self.ws, self.store)
        rep = snapshot["reputation"]
        self.assertIn("level", rep)
        self.assertIn("claims_rate", rep)
        self.assertIn("delayed_handling_rate", rep)
        self.assertIn("cancellations_rate", rep)

    def test_fetch_snapshot_items_structure(self):
        """items is a dict keyed by MLC IDs with title/status/qty/price/visits."""
        from mercado_ops.meli.insights_fetcher import fetch_snapshot

        snapshot = fetch_snapshot(self.ws, self.store)
        items = snapshot["items"]
        self.assertIsInstance(items, dict)
        for item_id, item in items.items():
            self.assertIsInstance(item_id, str)
            self.assertIn("title", item)
            self.assertIn("status", item)
            self.assertIn("available_qty", item)
            self.assertIn("price_clp", item)
            self.assertIn("visits", item)

    def test_fetch_snapshot_can_be_written_to_disk(self):
        """Fetched data can be serialized to JSON and read back."""
        from mercado_ops.meli.insights_fetcher import fetch_snapshot

        snapshot = fetch_snapshot(self.ws, self.store)
        json_str = json.dumps(snapshot, ensure_ascii=False)
        parsed = json.loads(json_str)
        self.assertEqual(parsed["date"], snapshot["date"])


if __name__ == "__main__":
    unittest.main()
