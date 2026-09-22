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

PANTIES_FIELDS = {
    "SIZE": {"id": "SIZE", "value_type": "text", "tags": {"required": True}},
    "FILTRABLE_SIZE": {
        "id": "FILTRABLE_SIZE",
        "value_type": "list",
        "tags": {"required": True, "multivalued": True},
        "values": [
            {"id": "201", "name": "M"},
            {"id": "202", "name": "L"},
            {"id": "203", "name": "XL"},
            {"id": "204", "name": "2XL"},
        ],
    },
    "WAIST_CIRCUMFERENCE_FROM": {
        "id": "WAIST_CIRCUMFERENCE_FROM", "value_type": "number_unit",
        "tags": {"required": True},
    },
    "WAIST_CIRCUMFERENCE_TO": {
        "id": "WAIST_CIRCUMFERENCE_TO", "value_type": "number_unit",
        "tags": {"required": True},
    },
    "HIP_CIRCUMFERENCE_FROM": {
        "id": "HIP_CIRCUMFERENCE_FROM", "value_type": "number_unit",
        "tags": {"required": True},
    },
    "HIP_CIRCUMFERENCE_TO": {
        "id": "HIP_CIRCUMFERENCE_TO", "value_type": "number_unit",
        "tags": {"required": True},
    },
}

UNDERPANTS_FIELDS = {
    key: {
        **field,
        "tags": {
            **(field.get("tags") or {}),
            "required": key in {"SIZE", "FILTRABLE_SIZE", "HIP_CIRCUMFERENCE_FROM"},
        },
    }
    for key, field in PANTIES_FIELDS.items()
}


class MultiSizeChartTests(unittest.TestCase):
    def test_underpants_profile_uses_waist_and_hip(self):
        self.assertEqual(
            MODULE.resolve_measure_profile("MLC-UNDERPANTS", "AUTO"),
            ("BODY_MEASURE", ("waist", "hip")),
        )

    def test_panties_profile_uses_waist_and_hip(self):
        self.assertEqual(
            MODULE.resolve_measure_profile("MLC-PANTIES", "AUTO"),
            ("BODY_MEASURE", ("waist", "hip")),
        )

        rows = MODULE.normalize_rows([
            {
                "size": "Única",
                "filtrable_sizes": ["M", "L", "XL", "2XL"],
                "waist_from_cm": 82,
                "waist_to_cm": 96,
                "hip_from_cm": 102,
                "hip_to_cm": 115,
            },
        ])
        result = MODULE.build_chart_rows(
            rows, PANTIES_FIELDS, "BODY_MEASURE", ("waist", "hip")
        )

        attributes = {item["id"]: item for item in result[0]["attributes"]}
        self.assertEqual(
            attributes["FILTRABLE_SIZE"]["values"],
            [
                {"id": "201", "name": "M"},
                {"id": "202", "name": "L"},
                {"id": "203", "name": "XL"},
                {"id": "204", "name": "2XL"},
            ],
        )
        self.assertEqual(
            attributes["WAIST_CIRCUMFERENCE_FROM"]["values"][0]["struct"]["number"],
            82,
        )
        self.assertEqual(
            attributes["WAIST_CIRCUMFERENCE_TO"]["values"][0]["struct"]["number"],
            96,
        )
        self.assertEqual(
            attributes["HIP_CIRCUMFERENCE_FROM"]["values"][0]["struct"]["number"],
            102,
        )
        self.assertEqual(
            attributes["HIP_CIRCUMFERENCE_TO"]["values"][0]["struct"]["number"],
            115,
        )

    def test_panties_rows_can_share_one_grid_with_independent_measurements(self):
        rows = MODULE.normalize_rows([
            {
                "size": "M",
                "waist_from_cm": 72,
                "waist_to_cm": 78,
                "hip_from_cm": 94,
                "hip_to_cm": 100,
            },
            {
                "size": "L",
                "waist_from_cm": 79,
                "waist_to_cm": 85,
                "hip_from_cm": 101,
                "hip_to_cm": 108,
            },
        ])
        result = MODULE.build_chart_rows(
            rows, PANTIES_FIELDS, "BODY_MEASURE", ("waist", "hip")
        )

        self.assertEqual(len(result), 2)
        self.assertEqual(
            [row["attributes"][0]["values"][0]["name"] for row in result],
            ["M", "L"],
        )
        second = {item["id"]: item for item in result[1]["attributes"]}
        self.assertEqual(
            second["HIP_CIRCUMFERENCE_TO"]["values"][0]["struct"]["number"],
            108,
        )

    def test_chart_body_resolves_panties_domain_and_generic_brand(self):
        category_attrs = [
            {"id": "GENDER", "values": [{"id": "1", "name": "Mujer"}]},
            {"id": "BRAND", "values": [{"id": "2", "name": "Marca real"}]},
        ]
        live_fields = {
            key: {
                **field,
                "tags": {
                    "required": key in {"SIZE", "FILTRABLE_SIZE", "HIP_CIRCUMFERENCE_FROM"},
                    "multivalued": field.get("tags", {}).get("multivalued", False),
                },
            }
            for key, field in PANTIES_FIELDS.items()
        }
        original_api = MODULE.api

        def fake_api(func, *args):
            get_path = args[0] if func is MODULE.meli_get else None
            post_path = args[2] if func is MODULE.meli_post else None
            if func is MODULE.meli_get and get_path == "/categories/MLC6428":
                return {"settings": {"catalog_domain": "MLC-PANTIES"}}
            if func is MODULE.meli_get and get_path == "/categories/MLC6428/attributes":
                return category_attrs
            if func is MODULE.meli_post and post_path == "/domains/MLC-PANTIES/technical_specs?section=grids":
                return {"input": live_fields}
            raise AssertionError(f"unexpected API call: {func} {args}")

        MODULE.api = fake_api
        try:
            body = MODULE.chart_body(
                None,
                "jingjing-mlc",
                "Calzones mujer talla unica",
                "AUTO",
                rows=[{
                    "size": "Única",
                    "filtrable_sizes": ["M", "L", "XL", "2XL"],
                    "waist_from_cm": 82,
                    "waist_to_cm": 96,
                    "hip_from_cm": 102,
                    "hip_to_cm": 115,
                }],
                category_id="MLC6428",
                size_label="Única",
            )
        finally:
            MODULE.api = original_api

        self.assertEqual(body["domain_id"], "PANTIES")
        self.assertEqual(body["measure_type"], "BODY_MEASURE")
        self.assertEqual(body["attributes"][0], {"id": "BRAND", "values": [{"name": "Genérica"}]})
        row_ids = [item["id"] for item in body["rows"][0]["attributes"]]
        self.assertEqual(
            row_ids,
            [
                "SIZE",
                "FILTRABLE_SIZE",
                "WAIST_CIRCUMFERENCE_FROM",
                "WAIST_CIRCUMFERENCE_TO",
                "HIP_CIRCUMFERENCE_FROM",
                "HIP_CIRCUMFERENCE_TO",
            ],
        )

    def test_chart_body_resolves_underpants_domain_and_hombre_gender(self):
        category_attrs = [
            {"id": "GENDER", "values": [{"id": "1", "name": "Hombre"}]},
            {"id": "BRAND", "values": [{"id": "2", "name": "Generic"}]},
        ]
        original_api = MODULE.api

        def fake_api(func, *args):
            get_path = args[0] if func is MODULE.meli_get else None
            post_path = args[2] if func is MODULE.meli_post else None
            if func is MODULE.meli_get and get_path == "/categories/MLC440330":
                return {"settings": {"catalog_domain": "MLC-UNDERPANTS"}}
            if func is MODULE.meli_get and get_path == "/categories/MLC440330/attributes":
                return category_attrs
            if func is MODULE.meli_post and post_path == "/domains/MLC-UNDERPANTS/technical_specs?section=grids":
                return {"input": UNDERPANTS_FIELDS}
            raise AssertionError(f"unexpected API call: {func} {args}")

        MODULE.api = fake_api
        try:
            body = MODULE.chart_body(
                None,
                "jingjing-mlc",
                "Boxers hombre talla unica",
                "BODY_MEASURE",
                rows=MODULE.normalize_rows([
                    {
                        "size": "Única",
                        "filtrable_sizes": ["M", "L", "XL", "2XL"],
                        "waist_from_cm": 70,
                        "waist_to_cm": 107,
                        "hip_from_cm": 85,
                        "hip_to_cm": 110,
                    },
                ]),
                category_id="MLC440330",
                size_label="Única",
                gender_label="Hombre",
            )
        finally:
            MODULE.api = original_api

        self.assertEqual(body["domain_id"], "UNDERPANTS")
        self.assertEqual(body["measure_type"], "BODY_MEASURE")
        self.assertEqual(
            body["attributes"][1],
            {"id": "GENDER", "values": [{"id": "1", "name": "Hombre"}]},
        )
        row_ids = [item["id"] for item in body["rows"][0]["attributes"]]
        self.assertEqual(
            row_ids,
            [
                "SIZE",
                "FILTRABLE_SIZE",
                "WAIST_CIRCUMFERENCE_FROM",
                "WAIST_CIRCUMFERENCE_TO",
                "HIP_CIRCUMFERENCE_FROM",
                "HIP_CIRCUMFERENCE_TO",
            ],
        )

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
