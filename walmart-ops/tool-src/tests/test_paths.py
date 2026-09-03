from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from walmart_ops.runtime.paths import (
    tool_src_root,
    workspace_root,
    store_secrets_dir,
    app_secret_path,
    store_state_dir,
    token_cache_path,
    listing_drafts_dir,
    feeds_dir,
    remote_items_dir,
    inventory_sync_dir,
    price_sync_dir,
    orders_dir,
    order_cursor_path,
    reports_dir,
    feeds_global_pilot_dir,
)


class PathsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-test-001"

    def test_tool_src_root(self) -> None:
        root = tool_src_root()
        self.assertTrue(root.name == "tool-src", f"Expected 'tool-src', got '{root.name}'")

    def test_workspace_root_default(self) -> None:
        ws = workspace_root()
        self.assertEqual(ws.name, "workspace")
        self.assertEqual(ws.parent.name, tool_src_root().parent.name)

    def test_workspace_root_custom(self) -> None:
        custom = str(self.temp_dir / "my-workspace")
        ws = workspace_root(custom)
        self.assertEqual(str(ws), str(Path(custom).resolve()))

    def test_store_secrets_dir(self) -> None:
        path = store_secrets_dir(self.store_key, str(self.temp_dir))
        self.assertTrue(str(path).endswith(f"secrets/{self.store_key}"))

    def test_app_secret_path_default(self) -> None:
        path = app_secret_path(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertEqual(path.name, "walmart-app.json")

    def test_app_secret_path_env_specific(self) -> None:
        """With environment, prefers env-specific file."""
        secrets_dir = store_secrets_dir(self.store_key, str(self.temp_dir))
        secrets_dir.mkdir(parents=True)
        # Create env-specific file
        (secrets_dir / "walmart-app.sandbox.json").write_text("{}", encoding="utf-8")

        path = app_secret_path(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        self.assertEqual(path.name, "walmart-app.sandbox.json")

    def test_app_secret_path_env_fallback(self) -> None:
        """With environment but no env-specific file, falls back to generic."""
        secrets_dir = store_secrets_dir(self.store_key, str(self.temp_dir))
        secrets_dir.mkdir(parents=True)
        # Only generic file exists
        (secrets_dir / "walmart-app.json").write_text("{}", encoding="utf-8")

        path = app_secret_path(self.store_key, environment="production", workspace_dir=str(self.temp_dir))
        self.assertEqual(path.name, "walmart-app.json")

    def test_app_secret_path_env_missing_fallback(self) -> None:
        """No secret files at all — returns generic path (caller handles FileNotFoundError)."""
        path = app_secret_path(self.store_key, environment="production", workspace_dir=str(self.temp_dir))
        self.assertEqual(path.name, "walmart-app.json")

    def test_store_state_dir(self) -> None:
        path = store_state_dir(self.store_key, str(self.temp_dir))
        self.assertTrue(str(path).endswith(f"state/{self.store_key}"))

    def test_token_cache_path_default(self) -> None:
        path = token_cache_path(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertEqual(path.name, "walmart-token.json")

    def test_token_cache_path_environment_scoped(self) -> None:
        """Token cache is environment-scoped to isolate prod/sandbox."""
        sandbox_path = token_cache_path(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        prod_path = token_cache_path(self.store_key, environment="production", workspace_dir=str(self.temp_dir))
        self.assertEqual(sandbox_path.name, "walmart-token.sandbox.json")
        self.assertEqual(prod_path.name, "walmart-token.production.json")
        self.assertNotEqual(sandbox_path, prod_path)

    def test_listing_drafts_dir(self) -> None:
        path = listing_drafts_dir(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertTrue(str(path).endswith(f"state/{self.store_key}/listing-drafts"))

    def test_feeds_dir(self) -> None:
        path = feeds_dir(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertTrue(str(path).endswith(f"state/{self.store_key}/feeds"))

    def test_feeds_global_pilot_dir(self) -> None:
        path = feeds_global_pilot_dir(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertTrue(str(path).endswith(f"state/{self.store_key}/feeds-global-pilot"))

    def test_feeds_global_pilot_dir_environment_scoped(self) -> None:
        path = feeds_global_pilot_dir(
            self.store_key, environment="production", workspace_dir=str(self.temp_dir)
        )
        self.assertTrue(
            str(path).endswith(
                f"state/{self.store_key}/feeds-global-pilot/production"
            )
        )

    def test_remote_items_dir(self) -> None:
        path = remote_items_dir(self.store_key, str(self.temp_dir))
        self.assertTrue(str(path).endswith(f"state/{self.store_key}/remote-items"))

    def test_inventory_sync_dir(self) -> None:
        path = inventory_sync_dir(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertTrue(str(path).endswith(f"state/{self.store_key}/inventory-sync"))

    def test_price_sync_dir(self) -> None:
        path = price_sync_dir(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertTrue(str(path).endswith(f"state/{self.store_key}/price-sync"))

    def test_orders_dir(self) -> None:
        path = orders_dir(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertTrue(str(path).endswith(f"state/{self.store_key}/orders"))

    def test_order_cursor_path(self) -> None:
        path = order_cursor_path(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertEqual(path.name, "orders.json")
        self.assertTrue(str(path).endswith(f"state/{self.store_key}/cursors/orders.json"))

    def test_reports_dir(self) -> None:
        path = reports_dir(self.store_key, str(self.temp_dir))
        self.assertTrue(str(path).endswith(f"state/{self.store_key}/reports"))

    # ── spec cache paths ──────────────────────────────────────────────────

    def test_spec_cache_dir_default(self) -> None:
        from walmart_ops.runtime.paths import spec_cache_dir
        path = spec_cache_dir(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertTrue(str(path).endswith(f"state/{self.store_key}/spec-cache"))

    def test_spec_cache_dir_env_scoped(self) -> None:
        from walmart_ops.runtime.paths import spec_cache_dir
        path = spec_cache_dir(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        self.assertTrue(str(path).endswith(f"state/{self.store_key}/spec-cache/sandbox"))

    def test_taxonomy_cache_path_env_scoped(self) -> None:
        from walmart_ops.runtime.paths import taxonomy_cache_path
        no_env = taxonomy_cache_path(self.store_key, workspace_dir=str(self.temp_dir))
        with_env = taxonomy_cache_path(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        self.assertEqual(no_env.name, "taxonomy.json")
        self.assertIn("spec-cache/taxonomy.json", str(no_env))
        self.assertIn("spec-cache/sandbox/taxonomy.json", str(with_env))

    def test_spec_doc_cache_path_env_scoped(self) -> None:
        from walmart_ops.runtime.paths import spec_doc_cache_path
        no_env = spec_doc_cache_path("shawl", "4.1", self.store_key, workspace_dir=str(self.temp_dir))
        with_env = spec_doc_cache_path("shawl", "4.1", self.store_key, environment="production", workspace_dir=str(self.temp_dir))
        self.assertIn("spec-cache/specs/shawl-v4.1.json", str(no_env))
        self.assertIn("spec-cache/production/specs/shawl-v4.1.json", str(with_env))


if __name__ == "__main__":
    unittest.main()
