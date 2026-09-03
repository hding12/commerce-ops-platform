from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from walmart_ops.core.spec_lookup import get_spec, resolve_spec, SpecLookupError
from walmart_ops.runtime.spec_cache import SpecCache


class SpecLookupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-spec-test"
        self.environment = "sandbox"

        # Set up test secrets so ApiClient can init
        secrets_dir = self.temp_dir / "secrets" / self.store_key
        secrets_dir.mkdir(parents=True)
        (secrets_dir / "walmart-app.sandbox.json").write_text(
            json.dumps({
                "client_id": "test-cid",
                "client_secret": "test-csecret",
                "market": "cl",
                "environment": "sandbox",
            }),
            encoding="utf-8",
        )

    # Patch at the deepest dependency: get_token inside api_client,
    # so no real API call ever happens.
    @patch("walmart_ops.walmart.auth.get_token")
    def test_get_spec_fetches_and_caches(self, mock_get_token) -> None:
        mock_get_token.return_value = {
            "access_token": "dummy", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }

        with patch("walmart_ops.walmart.taxonomy.ApiClient.get") as mock_get:
            mock_get.return_value = {
                "productType": "shawl",
                "specVersion": "4.1",
                "properties": {"color": {"type": "string"}},
            }
            result = get_spec("shawl", "4.1", self.store_key, self.environment, str(self.temp_dir), live_probe=True)

        self.assertEqual(result["productType"], "shawl")
        self.assertEqual(result["specVersion"], "4.1")

        # Verify it was cached
        cache = SpecCache(self.store_key, environment=self.environment, workspace_dir=str(self.temp_dir))
        self.assertTrue(cache.spec_exists("shawl", "4.1"))

    @patch("walmart_ops.walmart.auth.get_token")
    def test_get_spec_uses_cache(self, mock_get_token) -> None:
        mock_get_token.return_value = {
            "access_token": "dummy", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }

        with patch("walmart_ops.walmart.taxonomy.ApiClient.get") as mock_get:
            mock_get.return_value = {"productType": "leggings", "specVersion": "4.2"}
            get_spec("leggings", "4.2", self.store_key, self.environment, str(self.temp_dir), live_probe=True)

        # Second call: should use cache, not API
        result = get_spec("leggings", "4.2", self.store_key, self.environment, str(self.temp_dir), live_probe=True)
        self.assertEqual(result["productType"], "leggings")
        self.assertEqual(mock_get.call_count, 1)

    @patch("walmart_ops.walmart.auth.get_token")
    def test_get_spec_force_refresh(self, mock_get_token) -> None:
        mock_get_token.return_value = {
            "access_token": "dummy", "token_type": "Bearer",
            "expires_at": 9999999999, "store_key": self.store_key,
        }

        with patch("walmart_ops.walmart.taxonomy.ApiClient.get") as mock_get:
            mock_get.return_value = {"productType": "hat", "specVersion": "1.0"}
            get_spec("hat", "1.0", self.store_key, self.environment, str(self.temp_dir))

            # Force refresh
            result = get_spec("hat", "1.0", self.store_key, self.environment, str(self.temp_dir), force_refresh=True, live_probe=True)

        self.assertEqual(result["productType"], "hat")
        # First call (no live_probe) skipped API; second call (force+live) called API once
        self.assertEqual(mock_get.call_count, 1)

    def test_get_spec_api_error(self) -> None:
        with patch("walmart_ops.walmart.auth.get_token") as mock_get_token:
            mock_get_token.return_value = {
                "access_token": "dummy", "token_type": "Bearer",
                "expires_at": 9999999999, "store_key": self.store_key,
            }
            with patch("walmart_ops.walmart.taxonomy.ApiClient.get") as mock_get:
                mock_get.side_effect = Exception("API timeout")
                with self.assertRaises(SpecLookupError) as ctx:
                    get_spec("unknown", "1.0", self.store_key, self.environment, str(self.temp_dir), live_probe=True)
        self.assertIn("API timeout", str(ctx.exception))

    def test_resolve_spec_no_cache(self) -> None:
        with self.assertRaises(SpecLookupError) as ctx:
            resolve_spec("ghost", self.store_key, self.environment, str(self.temp_dir))
        self.assertIn("No cached spec", str(ctx.exception))

    def test_resolve_spec_picks_latest_version(self) -> None:
        cache = SpecCache(self.store_key, environment=self.environment, workspace_dir=str(self.temp_dir))
        cache.write_spec("shawl", "4.1", {"productType": "shawl", "specVersion": "4.1"})
        cache.write_spec("shawl", "4.2", {"productType": "shawl", "specVersion": "4.2"})

        result = resolve_spec("shawl", self.store_key, self.environment, str(self.temp_dir))
        self.assertEqual(result["specVersion"], "4.2")

    def test_resolve_spec_numeric_version_order(self) -> None:
        """4.10 must be higher than 4.2 under numeric comparison."""
        cache = SpecCache(self.store_key, environment=self.environment, workspace_dir=str(self.temp_dir))
        cache.write_spec("shawl", "4.2", {"productType": "shawl", "specVersion": "4.2"})
        cache.write_spec("shawl", "4.10", {"productType": "shawl", "specVersion": "4.10"})

        result = resolve_spec("shawl", self.store_key, self.environment, str(self.temp_dir))
        # String sort would pick "4.2"; numeric must pick "4.10"
        self.assertEqual(result["specVersion"], "4.10")

    def test_resolve_spec_three_part_version(self) -> None:
        """Versions with 3 parts (e.g. 3.0.1) are also compared numerically."""
        cache = SpecCache(self.store_key, environment=self.environment, workspace_dir=str(self.temp_dir))
        cache.write_spec("complex", "3.0.1", {"specVersion": "3.0.1"})
        cache.write_spec("complex", "3.0.10", {"specVersion": "3.0.10"})

        result = resolve_spec("complex", self.store_key, self.environment, str(self.temp_dir))
        self.assertEqual(result["specVersion"], "3.0.10")


if __name__ == "__main__":
    unittest.main()
