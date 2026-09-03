from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from walmart_ops.runtime.listing_draft_store import ListingDraftStore


class ListingDraftStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-draft-test"

    def test_write_and_read(self) -> None:
        store = ListingDraftStore(self.store_key, workspace_dir=str(self.temp_dir))
        draft = {"product_key": "shawl-1", "projection": {"title": "Chal Negro"}}
        store.write("shawl-1", draft)

        self.assertTrue(store.exists("shawl-1"))
        readback = store.read("shawl-1")
        self.assertEqual(readback["projection"]["title"], "Chal Negro")

    def test_read_missing_raises(self) -> None:
        store = ListingDraftStore(self.store_key, workspace_dir=str(self.temp_dir))
        with self.assertRaises(FileNotFoundError):
            store.read("nonexistent")

    def test_exists_false(self) -> None:
        store = ListingDraftStore(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertFalse(store.exists("missing"))

    def test_list_keys(self) -> None:
        store = ListingDraftStore(self.store_key, workspace_dir=str(self.temp_dir))
        store.write("a", {})
        store.write("b", {})
        store.write("c", {})

        keys = store.list_keys()
        self.assertEqual(keys, ["a", "b", "c"])

    def test_list_keys_empty(self) -> None:
        store = ListingDraftStore(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertEqual(store.list_keys(), [])


if __name__ == "__main__":
    unittest.main()
