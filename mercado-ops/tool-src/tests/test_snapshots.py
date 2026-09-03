"""Tests for runtime/snapshots.py."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from mercado_ops.runtime.snapshots import (
    list_snapshots,
    prune_snapshots,
    read_snapshot,
    snapshot_path,
    write_snapshot,
)


def _make_snapshot(date_str: str) -> dict:
    return {"date": date_str, "orders": {"today": 1}}


class TestSnapshots(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)
        self.store = "test-store"

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_and_read_snapshot(self):
        write_snapshot(self.ws, self.store, _make_snapshot("2026-05-08"))
        result = read_snapshot(self.ws, self.store, "2026-05-08")
        self.assertIsNotNone(result)
        self.assertEqual(result["date"], "2026-05-08")

    def test_read_nonexistent_returns_none(self):
        result = read_snapshot(self.ws, self.store, "2099-01-01")
        self.assertIsNone(result)

    def test_overwrite_is_idempotent(self):
        s1 = _make_snapshot("2026-05-08")
        s1["orders"]["today"] = 1
        write_snapshot(self.ws, self.store, s1)
        s2 = _make_snapshot("2026-05-08")
        s2["orders"]["today"] = 2
        write_snapshot(self.ws, self.store, s2)
        result = read_snapshot(self.ws, self.store, "2026-05-08")
        self.assertEqual(result["orders"]["today"], 2)

    def test_list_snapshots_sorted_desc(self):
        for d in ["2026-05-07", "2026-05-08", "2026-05-06"]:
            write_snapshot(self.ws, self.store, _make_snapshot(d))
        dates = list_snapshots(self.ws, self.store)
        self.assertEqual(dates, ["2026-05-08", "2026-05-07", "2026-05-06"])

    def test_list_empty_dir(self):
        dates = list_snapshots(self.ws, self.store)
        self.assertEqual(dates, [])

    def test_prune_only_old_snapshots(self):
        now = datetime.now()
        for offset in [1, 10, 20, 30, 36, 40, 50]:
            d = (now - timedelta(days=offset)).strftime("%Y-%m-%d")
            write_snapshot(self.ws, self.store, _make_snapshot(d))
        deleted = prune_snapshots(self.ws, self.store, keep_days=35)
        self.assertEqual(deleted, 3)  # day 36, 40, 50
        remaining = list_snapshots(self.ws, self.store)
        self.assertEqual(len(remaining), 4)  # day 1, 10, 20, 30

    def test_prune_empty_dir(self):
        n = prune_snapshots(self.ws, self.store)
        self.assertEqual(n, 0)

    def test_snapshot_path_format(self):
        p = snapshot_path(Path("/tmp/ws"), "jingjing-mlc", "2026-05-08")
        self.assertEqual(
            p, Path("/tmp/ws/state/jingjing-mlc/insights/2026-05-08.json")
        )

    def test_file_content_is_valid_json(self):
        write_snapshot(self.ws, self.store, _make_snapshot("2026-05-08"))
        path = snapshot_path(self.ws, self.store, "2026-05-08")
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        self.assertEqual(data["date"], "2026-05-08")


if __name__ == "__main__":
    unittest.main()
