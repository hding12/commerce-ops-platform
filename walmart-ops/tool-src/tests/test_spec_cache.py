from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from walmart_ops.runtime.spec_cache import SpecCache


class SpecCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-cache-test"

    def test_taxonomy_write_and_read(self) -> None:
        cache = SpecCache(self.store_key, workspace_dir=str(self.temp_dir))
        taxonomy = {"name": "ROOT", "subcategories": [{"name": "Clothing", "categoryId": "123"}]}
        cache.write_taxonomy(taxonomy)

        self.assertTrue(cache.taxonomy_exists())
        readback = cache.read_taxonomy()
        self.assertEqual(readback["subcategories"][0]["name"], "Clothing")

    def test_taxonomy_not_exists(self) -> None:
        cache = SpecCache(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertFalse(cache.taxonomy_exists())
        with self.assertRaises(FileNotFoundError):
            cache.read_taxonomy()

    def test_spec_write_and_read(self) -> None:
        cache = SpecCache(self.store_key, workspace_dir=str(self.temp_dir))
        spec = {"productType": "test", "properties": {"color": {"type": "string"}}}
        cache.write_spec("test-product", "4.1", spec)

        self.assertTrue(cache.spec_exists("test-product", "4.1"))
        readback = cache.read_spec("test-product", "4.1")
        self.assertEqual(readback["productType"], "test")

    def test_spec_not_exists(self) -> None:
        cache = SpecCache(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertFalse(cache.spec_exists("unknown", "1.0"))
        with self.assertRaises(FileNotFoundError):
            cache.read_spec("unknown", "1.0")

    def test_cached_product_types_empty(self) -> None:
        cache = SpecCache(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertEqual(cache.cached_product_types(), [])

    def test_cached_product_types_lists_entries(self) -> None:
        cache = SpecCache(self.store_key, workspace_dir=str(self.temp_dir))
        cache.write_spec("shawl", "4.1", {"dummy": True})
        cache.write_spec("leggings", "4.2", {"dummy": True})

        entries = cache.cached_product_types()
        self.assertEqual(len(entries), 2)
        self.assertIn({"product_type": "shawl", "spec_version": "4.1"}, entries)
        self.assertIn({"product_type": "leggings", "spec_version": "4.2"}, entries)

    def test_spec_cache_file_location(self) -> None:
        """Verify spec cache files land in expected workspace paths."""
        cache = SpecCache(self.store_key, workspace_dir=str(self.temp_dir))
        cache.write_spec("product-x", "3.0", {})

        expected = self.temp_dir / "state" / self.store_key / "spec-cache" / "specs" / "product-x-v3.0.json"
        self.assertTrue(expected.exists())

    def test_taxonomy_cache_file_location(self) -> None:
        cache = SpecCache(self.store_key, workspace_dir=str(self.temp_dir))
        cache.write_taxonomy({"name": "ROOT"})

        expected = self.temp_dir / "state" / self.store_key / "spec-cache" / "taxonomy.json"
        self.assertTrue(expected.exists())

    def test_spec_cache_env_isolation(self) -> None:
        """Prod and sandbox spec caches must not share paths."""
        sandbox = SpecCache(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        prod = SpecCache(self.store_key, environment="production", workspace_dir=str(self.temp_dir))

        sandbox.write_spec("shawl", "4.1", {"env": "sandbox"})
        prod.write_spec("shawl", "4.1", {"env": "production"})

        sandbox_read = sandbox.read_spec("shawl", "4.1")
        prod_read = prod.read_spec("shawl", "4.1")
        self.assertEqual(sandbox_read["env"], "sandbox")
        self.assertEqual(prod_read["env"], "production")
        self.assertNotEqual(sandbox_read, prod_read)

    def test_taxonomy_cache_env_isolation(self) -> None:
        sandbox = SpecCache(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        prod = SpecCache(self.store_key, environment="production", workspace_dir=str(self.temp_dir))

        sandbox.write_taxonomy({"env": "sandbox"})
        prod.write_taxonomy({"env": "production"})

        self.assertEqual(sandbox.read_taxonomy()["env"], "sandbox")
        self.assertEqual(prod.read_taxonomy()["env"], "production")

    def test_spec_cache_env_scoped_dir(self) -> None:
        """With environment, spec cache uses env-scoped directory."""
        cache = SpecCache(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        cache.write_spec("x", "1.0", {})

        # Should be under spec-cache/sandbox/specs/, not spec-cache/specs/
        expected = self.temp_dir / "state" / self.store_key / "spec-cache" / "sandbox" / "specs" / "x-v1.0.json"
        self.assertTrue(expected.exists())


if __name__ == "__main__":
    unittest.main()
