from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from walmart_ops.core.order_pull import pull, OrderPullError
from walmart_ops.runtime.paths import orders_dir


class OrderPullTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-order-pull-test"
        self.environment = "sandbox"

        # Test secrets for ApiClient
        secrets_dir = self.temp_dir / "secrets" / self.store_key
        secrets_dir.mkdir(parents=True)
        (secrets_dir / "walmart-app.sandbox.json").write_text(
            json.dumps({
                "client_id": "cid", "client_secret": "csecret",
                "market": "cl", "environment": "sandbox",
            }),
        )

    @patch("walmart_ops.walmart.auth.get_token")
    def test_pull_success(self, mock_token) -> None:
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.orders.ApiClient.get") as mock_get:
            mock_get.return_value = {
                "orders": [
                    {"purchaseOrderId": "PO-001", "status": "Created"},
                    {"purchaseOrderId": "PO-002", "status": "Created"},
                ]
            }
            orders = pull(self.store_key, self.environment, str(self.temp_dir), limit=10)

        self.assertEqual(len(orders), 2)
        self.assertEqual(orders[0]["purchaseOrderId"], "PO-001")

        # Verify persisted
        po_path = orders_dir(self.store_key, self.environment, str(self.temp_dir)) / "PO-001.json"
        self.assertTrue(po_path.exists())

    @patch("walmart_ops.walmart.auth.get_token")
    def test_pull_api_error(self, mock_token) -> None:
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.orders.ApiClient.get") as mock_get:
            mock_get.side_effect = Exception("API error")
            with self.assertRaises(OrderPullError):
                pull(self.store_key, self.environment, str(self.temp_dir))

    @patch("walmart_ops.walmart.auth.get_token")
    def test_pull_updates_cursor(self, mock_token) -> None:
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.orders.ApiClient.get") as mock_get:
            mock_get.return_value = {"orders": []}
            pull(self.store_key, self.environment, str(self.temp_dir))

        from walmart_ops.runtime.order_cursor_store import OrderCursorStore
        cursor = OrderCursorStore(self.store_key, self.environment, str(self.temp_dir))
        self.assertIsNotNone(cursor.last_pull_at())

    @patch("walmart_ops.walmart.auth.get_token")
    def test_pull_uses_fixed_created_end_date(self, mock_token) -> None:
        """Cursor window: created_end_date must be fixed before API call
        and equal to the post-pull cursor value, to prevent order loss."""
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.orders.ApiClient.get") as mock_get:
            mock_get.return_value = {"orders": [{"purchaseOrderId": "PO-001"}]}
            pull(self.store_key, self.environment, str(self.temp_dir))

            # Verify the API was called with created_end_date
            call_kwargs = mock_get.call_args[1]
            params = call_kwargs.get("params", {})
            self.assertIn("createdEndDate", params,
                          "pull_orders must be called with createdEndDate to close the window")

        # Verify cursor matches the fixed window, not a later timestamp
        from walmart_ops.runtime.order_cursor_store import OrderCursorStore
        cursor_val = OrderCursorStore(self.store_key, self.environment, str(self.temp_dir)).last_pull_at()

        # The cursor should equal the createdEndDate that was passed
        self.assertEqual(cursor_val, params.get("createdEndDate"),
                         "Cursor must equal the createdEndDate, not a new datetime.now()")

    @patch("walmart_ops.walmart.auth.get_token")
    def test_pull_env_scoped_orders_path(self, mock_token) -> None:
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.orders.ApiClient.get") as mock_get:
            mock_get.return_value = {
                "orders": [{"purchaseOrderId": "PO-ENV"}]
            }
            pull(self.store_key, self.environment, str(self.temp_dir))

        expected = orders_dir(self.store_key, self.environment, str(self.temp_dir)) / "PO-ENV.json"
        self.assertTrue(expected.exists())
        self.assertIn("sandbox", str(expected))


if __name__ == "__main__":
    unittest.main()
