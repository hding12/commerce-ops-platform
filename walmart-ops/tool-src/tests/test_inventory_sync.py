from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from walmart_ops.core.environment_gate import EnvironmentGateError
from walmart_ops.core.inventory_sync import sync_inventory, InventorySyncError
from walmart_ops.runtime.paths import inventory_sync_dir


class InventorySyncTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-inv-test"
        self.environment = "sandbox"
        self.sku = "sku-test-001"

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
    def test_sync_inventory_success(self, mock_token) -> None:
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.inventory.ApiClient.get") as mock_get, \
             patch("walmart_ops.walmart.inventory.ApiClient.put") as mock_put:
            mock_get.return_value = {"sku": self.sku, "quantity": {"amount": 10}}
            mock_put.return_value = {"sku": self.sku, "status": "OK"}

            evidence = sync_inventory(self.sku, 10, self.store_key, self.environment, str(self.temp_dir))

        self.assertEqual(evidence["status"], "updated")
        self.assertEqual(evidence["sku"], self.sku)
        self.assertEqual(evidence["requested_quantity"], 10)
        self.assertIn("pre_update_readback", evidence)
        self.assertIn("post_update_readback", evidence)
        self.assertIn("api_response", evidence)

        # Verify persisted to env-scoped path
        ev_path = inventory_sync_dir(self.store_key, self.environment, str(self.temp_dir)) / f"{self.sku}.json"
        self.assertTrue(ev_path.exists())

    @patch("walmart_ops.walmart.auth.get_token")
    def test_sync_inventory_api_error(self, mock_token) -> None:
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.inventory.ApiClient.get") as mock_get, \
             patch("walmart_ops.walmart.inventory.ApiClient.put") as mock_put:
            mock_get.return_value = {"sku": self.sku}
            mock_put.side_effect = Exception("API error")

            with self.assertRaises(InventorySyncError):
                sync_inventory(self.sku, 10, self.store_key, self.environment, str(self.temp_dir))

    @patch("walmart_ops.walmart.auth.get_token")
    def test_sync_inventory_env_scoped_path(self, mock_token) -> None:
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.inventory.ApiClient.get") as mock_get, \
             patch("walmart_ops.walmart.inventory.ApiClient.put") as mock_put:
            mock_get.return_value = {"sku": self.sku}
            mock_put.return_value = {"sku": self.sku}

            sync_inventory(self.sku, 5, self.store_key, self.environment, str(self.temp_dir))

        expected = inventory_sync_dir(self.store_key, self.environment, str(self.temp_dir)) / f"{self.sku}.json"
        self.assertTrue(expected.exists())
        self.assertIn("sandbox", str(expected))

    @patch("walmart_ops.walmart.auth.get_token")
    def test_sync_inventory_env_isolation(self, mock_token) -> None:
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.inventory.ApiClient.get") as mock_get, \
             patch("walmart_ops.walmart.inventory.ApiClient.put") as mock_put:
            mock_get.return_value = {"sku": self.sku}
            mock_put.return_value = {"sku": self.sku}
            # Write to sandbox
            sync_inventory(self.sku, 5, self.store_key, "sandbox", str(self.temp_dir))

        # Production path should not exist
        prod_path = inventory_sync_dir(self.store_key, "production", str(self.temp_dir)) / f"{self.sku}.json"
        sandbox_path = inventory_sync_dir(self.store_key, "sandbox", str(self.temp_dir)) / f"{self.sku}.json"
        self.assertTrue(sandbox_path.exists())
        self.assertFalse(prod_path.exists())


    # ── Production gate tests ──────────────────────────────────────────

    def test_inventory_production_without_confirm_raises(self) -> None:
        """Production without confirm → EnvironmentGateError."""
        with self.assertRaises(EnvironmentGateError) as cm:
            sync_inventory(self.sku, 10, self.store_key, "production", str(self.temp_dir))
        self.assertIn("--confirm-live-write", str(cm.exception))

    @patch("walmart_ops.walmart.auth.get_token")
    def test_inventory_production_with_confirm_success(self, mock_token) -> None:
        """Production with confirm passes gate and reaches API."""
        mock_token.return_value = {
            "access_token": "d", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }
        with patch("walmart_ops.walmart.inventory.ApiClient.get") as mock_get, \
             patch("walmart_ops.walmart.inventory.ApiClient.put") as mock_put:
            mock_get.return_value = {"sku": self.sku, "quantity": {"amount": 10}}
            mock_put.return_value = {"sku": self.sku, "status": "OK"}

            evidence = sync_inventory(self.sku, 10, self.store_key, "production", str(self.temp_dir), confirm_live_write=True)

        self.assertEqual(evidence["status"], "updated")
        mock_put.assert_called_once()


if __name__ == "__main__":
    unittest.main()
