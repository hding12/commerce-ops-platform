from __future__ import annotations

import unittest

from runtime.config_loader import list_dictionaries, list_product_types, load_dictionary, load_product_type


class RuntimeConfigTest(unittest.TestCase):
    def test_product_type_configs_load(self) -> None:
        product_types = list_product_types()
        self.assertIn("leggings", product_types)
        self.assertIn("shawl", product_types)
        leggings = load_product_type("leggings")
        self.assertEqual(leggings["product_type"], "leggings")

    def test_dictionaries_load(self) -> None:
        dictionaries = list_dictionaries()
        self.assertIn("colors", dictionaries)
        self.assertIn("season_usages", dictionaries)
        colors = load_dictionary("colors")
        codes = {entry["code"] for entry in colors}
        self.assertIn("black", codes)
