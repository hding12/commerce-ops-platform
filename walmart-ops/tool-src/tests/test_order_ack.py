from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from walmart_ops.core.environment_gate import EnvironmentGateError
from walmart_ops.core.order_ack import acknowledge, OrderAckError
from walmart_ops.runtime.paths import orders_dir


class OrderAckTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-ack-test"
        self.environment = "sandbox"
        self.po_id = "PO-TEST-001"

        # Test secrets for ApiClient
        secrets_dir = self.temp_dir / "secrets" / self.store_key
        secrets_dir.mkdir(parents=True)
        (secrets_dir / "walmart-app.sandbox.json").write_text(
            json.dumps({
                "client_id": "cid", "client_secret": "csecret",
                "market": "cl", "environment": "sandbox",
            }),
        )
        (secrets_dir / "walmart-app.production.json").write_text(
            json.dumps({
                "client_id": "cid", "client_secret": "csecret",
                "market": "cl", "environment": "production",
            }),
        )

    @patch("walmart_ops.walmart.auth.get_token")
    def test_acknowledge_success(self, mock_token) -> None:
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.orders.ApiClient.post") as mock_post:
            mock_post.return_value = {"purchaseOrderId": self.po_id, "status": "Acknowledged"}

            evidence = acknowledge(self.po_id, self.store_key, self.environment, str(self.temp_dir))

        self.assertEqual(evidence["status"], "acknowledged")
        self.assertEqual(evidence["purchase_order_id"], self.po_id)

        # Verify persisted
        ack_path = orders_dir(self.store_key, self.environment, str(self.temp_dir)) / "acks" / f"{self.po_id}.json"
        self.assertTrue(ack_path.exists())

    @patch("walmart_ops.walmart.auth.get_token")
    def test_acknowledge_api_error(self, mock_token) -> None:
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.orders.ApiClient.post") as mock_post:
            mock_post.side_effect = Exception("API error")
            with self.assertRaises(OrderAckError):
                acknowledge(self.po_id, self.store_key, self.environment, str(self.temp_dir))

    @patch("walmart_ops.walmart.auth.get_token")
    def test_acknowledge_env_scoped_evidence_path(self, mock_token) -> None:
        """Ack evidence must land in env-scoped path orders/<env>/acks/."""
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.orders.ApiClient.post") as mock_post:
            mock_post.return_value = {"status": "Acknowledged"}
            acknowledge(self.po_id, self.store_key, self.environment, str(self.temp_dir))

        expected = orders_dir(self.store_key, self.environment, str(self.temp_dir)) / "acks" / f"{self.po_id}.json"
        self.assertTrue(expected.exists())
        self.assertIn("sandbox", str(expected))

    @patch("walmart_ops.walmart.auth.get_token")
    def test_acknowledge_env_isolation(self, mock_token) -> None:
        """Ack in sandbox must not create evidence in production path."""
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.orders.ApiClient.post") as mock_post:
            mock_post.return_value = {"status": "Acknowledged"}
            acknowledge(self.po_id, self.store_key, "sandbox", str(self.temp_dir))

        sandbox_path = orders_dir(self.store_key, "sandbox", str(self.temp_dir)) / "acks" / f"{self.po_id}.json"
        prod_path = orders_dir(self.store_key, "production", str(self.temp_dir)) / "acks" / f"{self.po_id}.json"
        self.assertTrue(sandbox_path.exists())
        self.assertFalse(prod_path.exists())


    # ── Production gate tests ──────────────────────────────────────────

    def test_ack_production_without_confirm_raises(self) -> None:
        """Production without confirm → EnvironmentGateError."""
        with self.assertRaises(EnvironmentGateError) as cm:
            acknowledge(self.po_id, self.store_key, "production", str(self.temp_dir))
        self.assertIn("--confirm-live-write", str(cm.exception))

    @patch("walmart_ops.walmart.auth.get_token")
    def test_ack_production_with_confirm_success(self, mock_token) -> None:
        """Production with confirm passes gate and reaches API."""
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.orders.ApiClient.post") as mock_post:
            mock_post.return_value = {"purchaseOrderId": self.po_id, "status": "Acknowledged"}

            evidence = acknowledge(self.po_id, self.store_key, "production", str(self.temp_dir), confirm_live_write=True)

        self.assertEqual(evidence["status"], "acknowledged")
        mock_post.assert_called_once()


if __name__ == "__main__":
    unittest.main()
