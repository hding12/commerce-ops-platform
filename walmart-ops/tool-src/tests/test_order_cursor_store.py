from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from walmart_ops.runtime.order_cursor_store import OrderCursorStore


class OrderCursorStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-cursor-test"
        self.environment = "sandbox"

    def test_read_empty(self) -> None:
        store = OrderCursorStore(self.store_key, self.environment, str(self.temp_dir))
        self.assertEqual(store.read(), {})

    def test_write_and_read(self) -> None:
        store = OrderCursorStore(self.store_key, self.environment, str(self.temp_dir))
        store.write({"last_pull_at": "2026-05-26T10:00:00+00:00"})
        self.assertEqual(store.last_pull_at(), "2026-05-26T10:00:00+00:00")

    def test_update_last_pull(self) -> None:
        store = OrderCursorStore(self.store_key, self.environment, str(self.temp_dir))
        store.update_last_pull("2026-05-27T00:00:00+00:00")
        self.assertEqual(store.last_pull_at(), "2026-05-27T00:00:00+00:00")

    def test_env_isolation(self) -> None:
        sandbox = OrderCursorStore(self.store_key, "sandbox", str(self.temp_dir))
        prod = OrderCursorStore(self.store_key, "production", str(self.temp_dir))

        sandbox.update_last_pull("2026-05-26T10:00:00+00:00")
        prod.update_last_pull("2026-05-27T00:00:00+00:00")

        self.assertEqual(sandbox.last_pull_at(), "2026-05-26T10:00:00+00:00")
        self.assertEqual(prod.last_pull_at(), "2026-05-27T00:00:00+00:00")
        self.assertNotEqual(
            sandbox.last_pull_at(), prod.last_pull_at()
        )

    def test_env_scoped_path(self) -> None:
        store = OrderCursorStore(self.store_key, "sandbox", str(self.temp_dir))
        store.update_last_pull("2026-01-01T00:00:00+00:00")

        expected = self.temp_dir / "state" / self.store_key / "cursors" / "orders.sandbox.json"
        self.assertTrue(expected.exists())


if __name__ == "__main__":
    unittest.main()
