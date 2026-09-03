"""Integration tests for meli/api_client.py.

Tests verify real Meli API connectivity. setUp will try to auto-refresh
token if expired, and fail the test class if unreachable.
"""
from __future__ import annotations

import unittest

from mercado_ops.meli.api_client import MeliApiError, meli_get
from tests.integration_helpers import get_workspace, verify_connectivity


class TestApiClientIntegration(unittest.TestCase):
    """Real API tests that verify the client works against live Meli."""

    @classmethod
    def setUpClass(cls):
        cls.ws = get_workspace()
        cls.store = "jingjing-mlc"
        # Verify connectivity before any test runs.
        # If token is expired, auto-refresh happens here.
        # If refresh fails, all tests in this class fail with a clear message.
        try:
            verify_connectivity(cls.store)
        except FileNotFoundError as e:
            raise unittest.SkipTest(f"Token file missing: {e}") from e
        except Exception as e:
            raise RuntimeError(
                f"Cannot connect to Meli API for store '{cls.store}'. "
                f"Token refresh failed: {e}. Fix the credentials before running integration tests."
            ) from e

    def test_get_users_me_returns_dict(self):
        """GET /users/me returns a dict with expected fields."""
        result = meli_get("/users/me", self.ws, self.store)
        self.assertIsInstance(result, dict)
        self.assertIn("id", result)
        self.assertIn("nickname", result)
        self.assertIn("site_id", result)

    def test_get_users_me_has_user_id(self):
        """Response contains the user's numeric id."""
        result = meli_get("/users/me", self.ws, self.store)
        self.assertIsInstance(result["id"], int)

    def test_get_users_me_has_seller_reputation(self):
        """Response contains seller_reputation section."""
        result = meli_get("/users/me", self.ws, self.store)
        self.assertIn("seller_reputation", result)

    def test_get_invalid_path_raises_error(self):
        """A non-existent endpoint raises MeliApiError."""
        with self.assertRaises(MeliApiError):
            meli_get("/nonexistent/endpoint/12345", self.ws, self.store)

    def test_get_items_search(self):
        """GET /users/{id}/items/search returns results list."""
        user = meli_get("/users/me", self.ws, self.store)
        user_id = user["id"]
        result = meli_get(f"/users/{user_id}/items/search?limit=5", self.ws, self.store)
        self.assertIsInstance(result, dict)
        self.assertIn("results", result)

    def test_get_orders_search(self):
        """GET /orders/search returns results list."""
        user = meli_get("/users/me", self.ws, self.store)
        user_id = user["id"]
        result = meli_get(f"/orders/search?seller={user_id}", self.ws, self.store)
        self.assertIsInstance(result, dict)
        self.assertIn("results", result)

    def test_get_item_visits(self):
        """GET /users/{id}/items_visits returns structured response."""
        user = meli_get("/users/me", self.ws, self.store)
        user_id = user["id"]
        result = meli_get(
            f"/users/{user_id}/items_visits?date_from=2026-05-01&date_to=2026-05-08",
            self.ws,
            self.store,
        )
        self.assertIsInstance(result, dict)


if __name__ == "__main__":
    unittest.main()
