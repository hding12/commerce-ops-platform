from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from walmart_ops.runtime.store_state import read_json, write_json, json_exists


class StoreStateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())

    def test_write_and_read_json(self) -> None:
        path = self.temp_dir / "test.json"
        payload = {"key": "value", "number": 42, "nested": {"a": 1}}
        write_json(path, payload)

        self.assertTrue(path.exists())
        decoded = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(decoded, payload)

    def test_read_json(self) -> None:
        path = self.temp_dir / "read-test.json"
        path.write_text('{"hello": "world"}', encoding="utf-8")
        data = read_json(path)
        self.assertEqual(data, {"hello": "world"})

    def test_read_json_empty_file(self) -> None:
        path = self.temp_dir / "empty.json"
        path.write_text("", encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            read_json(path)

    def test_json_exists_true(self) -> None:
        path = self.temp_dir / "exists.json"
        path.write_text("{}", encoding="utf-8")
        self.assertTrue(json_exists(path))

    def test_json_exists_missing(self) -> None:
        path = self.temp_dir / "missing.json"
        self.assertFalse(json_exists(path))

    def test_json_exists_empty(self) -> None:
        path = self.temp_dir / "empty.json"
        path.write_text("", encoding="utf-8")
        self.assertFalse(json_exists(path))

    def test_write_json_creates_parent_dirs(self) -> None:
        path = self.temp_dir / "a" / "b" / "deep.json"
        write_json(path, {"depth": 3})
        self.assertTrue(path.exists())

    def test_write_json_ensure_ascii_false(self) -> None:
        path = self.temp_dir / "unicode.json"
        write_json(path, {"es-CL": "Chal de acrílico"})
        content = path.read_text(encoding="utf-8")
        self.assertIn("Chal de acrílico", content)


if __name__ == "__main__":
    unittest.main()
