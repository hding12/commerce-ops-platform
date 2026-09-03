from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from walmart_ops.core.bootstrap import bootstrap_state_dir


class BootstrapTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-bootstrap-test"

    def test_bootstrap_creates_directory_tree(self) -> None:
        result = bootstrap_state_dir(self.store_key, str(self.temp_dir))
        self.assertEqual(result["store_key"], self.store_key)

        state_root = self.temp_dir / "state" / self.store_key
        expected_dirs = [
            state_root,
            state_root / "listing-drafts",
            state_root / "feeds",
            state_root / "remote-items",
            state_root / "inventory-sync",
            state_root / "price-sync",
            state_root / "orders",
            state_root / "cursors",
            state_root / "reports",
        ]
        for d in expected_dirs:
            self.assertTrue(
                d.exists(),
                f"Expected directory does not exist: {d}",
            )

        readme_path = state_root / "README.md"
        self.assertTrue(readme_path.exists())

    def test_bootstrap_is_idempotent(self) -> None:
        bootstrap_state_dir(self.store_key, str(self.temp_dir))
        result = bootstrap_state_dir(self.store_key, str(self.temp_dir))
        self.assertEqual(result["store_key"], self.store_key)


if __name__ == "__main__":
    unittest.main()
