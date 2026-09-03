from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from walmart_ops.core.category_search import _flatten_taxonomy


class FlattenTaxonomyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.maxDiff = None

    def test_flatten_single_node(self) -> None:
        node = {
            "name": "ROOT",
            "categoryId": "",
            "subcategories": [],
        }
        flat = _flatten_taxonomy(node)
        # ROOT node itself appears (no subcategories)
        self.assertEqual(len(flat), 1)
        self.assertEqual(flat[0]["name"], "ROOT")

    def test_flatten_simple_tree(self) -> None:
        node = {
            "name": "ROOT",
            "categoryId": "",
            "subcategories": [
                {
                    "name": "Clothing",
                    "categoryId": "cat-1",
                    "productType": "APPAREL",
                    "specVersion": "4.1",
                    "subcategories": [
                        {
                            "name": "Shirts",
                            "categoryId": "cat-1-1",
                            "productType": "SHIRT",
                            "specVersion": "4.2",
                            "subcategories": [],
                        }
                    ],
                },
                {
                    "name": "Home",
                    "categoryId": "cat-2",
                    "subcategories": [],
                },
            ],
        }
        flat = _flatten_taxonomy(node)
        self.assertEqual(len(flat), 4)  # ROOT + Clothing + Shirts + Home

        # Clothing entry
        clothing = flat[1]
        self.assertEqual(clothing["name"], "Clothing")
        self.assertEqual(clothing["category_id"], "cat-1")
        self.assertEqual(clothing["path"], "ROOT > Clothing")
        self.assertEqual(clothing["product_type"], "APPAREL")
        self.assertEqual(clothing["spec_version"], "4.1")

        # Shirts entry (nested)
        shirts = flat[2]
        self.assertEqual(shirts["name"], "Shirts")
        self.assertEqual(shirts["category_id"], "cat-1-1")
        self.assertEqual(shirts["path"], "ROOT > Clothing > Shirts")
        self.assertEqual(shirts["product_type"], "SHIRT")

        # Home entry (flat second child)
        home = flat[3]
        self.assertEqual(home["name"], "Home")
        self.assertEqual(home["path"], "ROOT > Home")

    def test_flatten_deeply_nested(self) -> None:
        node = {
            "name": "R",
            "categoryId": "",
            "subcategories": [
                {
                    "name": "A",
                    "categoryId": "a",
                    "subcategories": [
                        {
                            "name": "B",
                            "categoryId": "b",
                            "subcategories": [
                                {
                                    "name": "C",
                                    "categoryId": "c",
                                    "productType": "DEEP",
                                    "specVersion": "1.0",
                                    "subcategories": [],
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        flat = _flatten_taxonomy(node)
        self.assertEqual(len(flat), 4)
        self.assertEqual(flat[3]["path"], "R > A > B > C")
        self.assertEqual(flat[3]["product_type"], "DEEP")

    def test_flatten_empty_tree(self) -> None:
        node = {"name": "R", "categoryId": "", "subcategories": []}
        flat = _flatten_taxonomy(node)
        self.assertEqual(len(flat), 1)

    def test_flatten_missing_optional_fields(self) -> None:
        """Nodes without productType/specVersion should not crash."""
        node = {
            "name": "R",
            "categoryId": "",
            "subcategories": [
                {"name": "Empty", "categoryId": "e1", "subcategories": []},
            ],
        }
        flat = _flatten_taxonomy(node)
        self.assertEqual(len(flat), 2)
        self.assertIsNone(flat[1]["product_type"])
        self.assertIsNone(flat[1]["spec_version"])


if __name__ == "__main__":
    unittest.main()


# ── get_category_by_id integration tests ──────────────────────────────────

class GetCategoryByIdTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-cat-test"
        self.environment = "sandbox"

        # Set up test secrets so ApiClient can init when force_refresh triggers API call
        for env in ("sandbox", "production"):
            secrets_dir = self.temp_dir / "secrets" / self.store_key
            secrets_dir.mkdir(parents=True, exist_ok=True)
            (secrets_dir / f"walmart-app.{env}.json").write_text(
                json.dumps({
                    "client_id": "test-cid",
                    "client_secret": "test-csecret",
                    "market": "cl",
                    "environment": env,
                }),
                encoding="utf-8",
            )
        self.taxonomy = {
            "name": "ROOT",
            "subcategories": [
                {
                    "categoryId": "cat-1",
                    "name": "Ropa",
                    "productType": "APPAREL",
                    "specVersion": "4.1",
                    "subcategories": [
                        {
                            "categoryId": "cat-1-1",
                            "name": "Polerones",
                            "productType": "SWEATSHIRT",
                            "specVersion": "4.1",
                            "subcategories": [],
                        }
                    ],
                },
                {"categoryId": "cat-2", "name": "Hogar", "subcategories": []},
            ],
        }

    def _write_cached_taxonomy(self) -> None:
        """Pre-populate env-scoped taxonomy cache using SpecCache."""
        from walmart_ops.runtime.spec_cache import SpecCache
        cache = SpecCache(self.store_key, environment=self.environment, workspace_dir=str(self.temp_dir))
        cache.write_taxonomy(self.taxonomy)

    def test_get_category_by_id_hits_env_scoped_cache(self) -> None:
        """get_category_by_id must read from env-scoped taxonomy cache."""
        self._write_cached_taxonomy()
        from walmart_ops.core.category_search import get_category_by_id

        result = get_category_by_id(
            "cat-1-1", self.store_key, self.environment, str(self.temp_dir)
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["name"], "Polerones")
        self.assertEqual(result["product_type"], "SWEATSHIRT")

    def test_get_category_by_id_returns_none_for_missing(self) -> None:
        self._write_cached_taxonomy()
        from walmart_ops.core.category_search import get_category_by_id

        result = get_category_by_id(
            "nonexistent", self.store_key, self.environment, str(self.temp_dir)
        )
        self.assertIsNone(result)

    def test_get_category_by_id_wrong_env_does_not_find(self) -> None:
        """Cache written to sandbox must not be visible from production."""
        self._write_cached_taxonomy()
        from walmart_ops.core.category_search import get_category_by_id
        from unittest.mock import patch

        # Mock API so production env doesn't try to fetch real taxonomy
        with patch("walmart_ops.walmart.auth.get_token") as mock_tok:
            mock_tok.return_value = {
                "access_token": "d", "token_type": "Bearer",
                "expires_at": 9999999999, "store_key": self.store_key,
            }
            with patch("walmart_ops.walmart.taxonomy.ApiClient.get") as mock_get:
                mock_get.return_value = {"subcategories": []}
                # Call with production — should not find sandbox cache
                result = get_category_by_id(
                    "cat-1", self.store_key, "production", str(self.temp_dir)
                )

        self.assertIsNone(result)

    def test_get_category_by_id_with_force_refresh(self) -> None:
        """force_refresh=True should not crash and should work with env-scoped paths."""
        self._write_cached_taxonomy()
        from walmart_ops.core.category_search import get_category_by_id
        from unittest.mock import patch

        # It should refresh the cache. Since cache already exists with data,
        # force_refresh will call search_categories which calls fetch_taxonomy.
        # Mock the API call so we don't need real credentials.
        with patch("walmart_ops.walmart.auth.get_token") as mock_tok:
            mock_tok.return_value = {
                "access_token": "d", "token_type": "Bearer",
                "expires_at": 9999999999, "store_key": self.store_key,
            }
            with patch("walmart_ops.walmart.taxonomy.ApiClient.get") as mock_get:
                mock_get.return_value = {
                    "subcategories": [{"categoryId": "new-1", "name": "NewCat", "subcategories": []}]
                }
                result = get_category_by_id(
                    "new-1", self.store_key, self.environment,
                    str(self.temp_dir), force_refresh=True,
                )

        self.assertIsNotNone(result)
        self.assertEqual(result["name"], "NewCat")
