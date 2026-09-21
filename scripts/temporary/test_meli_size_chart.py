#!/usr/bin/env python3
import importlib.util
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("meli_size_chart.py")
SPEC = importlib.util.spec_from_file_location("meli_size_chart_under_test", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


FIELDS = {
    "SIZE": {"id": "SIZE", "value_type": "text"},
    "FILTRABLE_SIZE": {
        "id": "FILTRABLE_SIZE",
        "value_type": "list",
        "tags": {"multivalued": True},
        "values": [
            {"id": "101", "name": "S"},
            {"id": "102", "name": "M"},
            {"id": "103", "name": "L"},
        ],
    },
    "GARMENT_CHEST_WIDTH_FROM": {"id": "GARMENT_CHEST_WIDTH_FROM", "value_type": "number_unit"},
    "GARMENT_CHEST_WIDTH_TO": {"id": "GARMENT_CHEST_WIDTH_TO", "value_type": "number_unit"},
}


class MultiSizeChartTests(unittest.TestCase):
    def test_chart_body_places_all_rows_in_one_grid_request(self):
        required_fields = {
            "SIZE": {"id": "SIZE", "value_type": "text", "tags": {"required": True}},
            "FILTRABLE_SIZE": {
                **FIELDS["FILTRABLE_SIZE"],
                "tags": {"required": True, "multivalued": True},
            },
            "GARMENT_CHEST_WIDTH_FROM": {
                "id": "GARMENT_CHEST_WIDTH_FROM",
                "value_type": "number_unit",
                "tags": {"required": True},
            },
            "GARMENT_CHEST_WIDTH_TO": FIELDS["GARMENT_CHEST_WIDTH_TO"],
        }
        category_attrs = [
            {"id": "GENDER", "values": [{"id": "1", "name": "Mujer"}]},
            {"id": "BRAND", "values": [{"id": "2", "name": "Generic"}]},
        ]
        original_api = MODULE.api

        def fake_api(func, *args):
            get_path = args[0] if func is MODULE.meli_get else None
            post_path = args[2] if func is MODULE.meli_post else None
            if func is MODULE.meli_get and get_path == "/categories/MLC158467":
                return {"settings": {"catalog_domain": "MLC-T_SHIRTS"}}
            if func is MODULE.meli_get and get_path == "/categories/MLC158467/attributes":
                return category_attrs
            if func is MODULE.meli_post and post_path == "/domains/MLC-T_SHIRTS/technical_specs?section=grids":
                return {"input": required_fields}
            raise AssertionError(f"unexpected API call: {func} {args}")

        MODULE.api = fake_api
        try:
            body = MODULE.chart_body(
                None,
                "jingjing-mlc",
                "Test size grid",
                "CLOTHING_MEASURE",
                rows=MODULE.normalize_rows([
                    {"size": "S", "chest_from_cm": 42, "chest_to_cm": 44},
                    {"size": "M", "chest_from_cm": 44, "chest_to_cm": 46},
                ]),
            )
        finally:
            MODULE.api = original_api

        self.assertEqual(len(body["rows"]), 2)
        self.assertEqual(
            [row["attributes"][0]["values"][0]["name"] for row in body["rows"]],
            ["S", "M"],
        )

    def test_builds_multiple_rows_with_independent_clothing_measurements(self):
        rows = MODULE.normalize_rows([
            {"size": "S", "chest_from_cm": 42, "chest_to_cm": 44},
            {"size": "M", "chest_from_cm": 44, "chest_to_cm": 46},
            {
                "size": "S-M",
                "filtrable_sizes": ["S", "M"],
                "chest_from_cm": 44,
                "chest_to_cm": 48,
            },
        ])

        result = MODULE.build_chart_rows(rows, FIELDS, "CLOTHING_MEASURE")

        self.assertEqual(len(result), 3)
        self.assertEqual(
            [attribute for attribute in result[2]["attributes"] if attribute["id"] == "SIZE"],
            [{"id": "SIZE", "values": [{"name": "S-M"}]}],
        )
        filtrable = next(item for item in result[2]["attributes"] if item["id"] == "FILTRABLE_SIZE")
        self.assertEqual(filtrable["values"], [
            {"id": "101", "name": "S"},
            {"id": "102", "name": "M"},
        ])
        from_value = next(
            item for item in result[2]["attributes"]
            if item["id"] == "GARMENT_CHEST_WIDTH_FROM"
        )
        to_value = next(
            item for item in result[2]["attributes"]
            if item["id"] == "GARMENT_CHEST_WIDTH_TO"
        )
        self.assertEqual(from_value["values"][0]["struct"]["number"], 44)
        self.assertEqual(to_value["values"][0]["struct"]["number"], 48)

    def test_composite_size_defaults_to_multiple_official_filter_values(self):
        rows = MODULE.normalize_rows([
            {"size": "S-M", "chest_from_cm": 44, "chest_to_cm": 48},
        ])

        result = MODULE.build_chart_rows(rows, FIELDS, "CLOTHING_MEASURE")

        filtrable = next(item for item in result[0]["attributes"] if item["id"] == "FILTRABLE_SIZE")
        self.assertEqual([value["name"] for value in filtrable["values"]], ["S", "M"])

    def test_composite_filter_mapping_requires_multivalued_schema(self):
        fields = {**FIELDS, "FILTRABLE_SIZE": {**FIELDS["FILTRABLE_SIZE"], "tags": {}}}
        rows = MODULE.normalize_rows([
            {"size": "S-M", "chest_from_cm": 44, "chest_to_cm": 48},
        ])

        with self.assertRaisesRegex(RuntimeError, "multivalued"):
            MODULE.build_chart_rows(rows, fields, "CLOTHING_MEASURE")

    def test_rejects_duplicate_size_and_unknown_filter_value(self):
        with self.assertRaisesRegex(RuntimeError, "重复"):
            MODULE.normalize_rows([
                {"size": "M", "chest_from_cm": 44},
                {"size": "m", "chest_from_cm": 45},
            ])

        rows = MODULE.normalize_rows([
            {"size": "S", "filtrable_sizes": ["XXL"], "chest_from_cm": 44},
        ])
        with self.assertRaisesRegex(RuntimeError, "FILTRABLE_SIZE"):
            MODULE.build_chart_rows(rows, FIELDS, "CLOTHING_MEASURE")


if __name__ == "__main__":
    unittest.main()
