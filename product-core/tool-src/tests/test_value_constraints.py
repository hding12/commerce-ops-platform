"""Tests for _build_value_constraints — prompt injection of dictionary values."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from core.infer import _build_value_constraints


class TestValueConstraintsBase(unittest.TestCase):
    """Base: config without field_policies (all fields default to reference)."""

    def setUp(self):
        self.config_no_policies = {
            "llm_inference_focus": {"text": ["season_usage", "size_scheme_hint"]},
            "copy_profile": {"description_focus": [], "title_must_include": []},
        }


class TestStrictFields(TestValueConstraintsBase):
    """strict 字段生成正确的约束语言。"""

    def test_strict_fields_use_correct_language(self):
        config = {
            "allowed_text_fields": ["sale_format", "target_gender", "thermal_hint", "main_material"],
            "field_policies": {
                "sale_format": {"mode": "strict"},
                "target_gender": {"mode": "strict"},
                "thermal_hint": {"mode": "strict"},
            }
        }
        result = _build_value_constraints(config)
        # Strict fields use strict language
        self.assertIn("sale_format → 只从以下值中选择: unit, pack, set", result)
        self.assertIn("target_gender → 只从以下值中选择: female, male, unisex", result)
        self.assertIn("thermal_hint → 只从以下值中选择: true, false", result)
        # Other fields (not in policies) default to reference
        self.assertIn("可自定义", result)


class TestReferenceFields(TestValueConstraintsBase):
    """reference 字段生成正确的约束语言。"""

    def test_reference_fields_produce_correct_prompt(self):
        config = {
            "field_policies": {
                "main_material": {"mode": "reference"},
                "likely_product_form": {"mode": "reference"},
            }
        }
        result = _build_value_constraints(config)
        self.assertIn("优先从以下值中选择", result)
        self.assertIn("可自定义", result)
        self.assertIn("spandex, acrylic", result)
        self.assertIn("shawl, scarf", result)


class TestMixedPolicies(TestValueConstraintsBase):
    """混合 strict + reference 字段。"""

    def test_mixed_policies(self):
        config = {
            "field_policies": {
                "sale_format": {"mode": "strict"},
                "main_material": {"mode": "reference"},
                "thermal_hint": {"mode": "strict"},
            }
        }
        result = _build_value_constraints(config)
        # Strict fields
        self.assertIn("只从以下值中选择: unit, pack, set", result)
        self.assertIn("只从以下值中选择: true, false", result)
        # Reference fields
        self.assertIn("优先从以下值中选择: spandex", result)
        self.assertIn("可自定义", result)


class TestNoFieldPolicies(TestValueConstraintsBase):
    """无 field_policies 配置时全部默认为 reference。"""

    def test_default_is_reference(self):
        config = {
            "allowed_text_fields": ["sale_format", "target_gender", "main_material", "season_usage"],
        }
        result = _build_value_constraints(config)
        # All fields should use reference language
        self.assertNotIn("只从以下值中选择", result)
        self.assertIn("可自定义", result)


class TestPartialPolicies(TestValueConstraintsBase):
    """部分字段未在 policies 中配置。"""

    def test_unconfigured_fields_default_to_reference(self):
        config = {
            "allowed_text_fields": ["sale_format", "target_gender", "main_material"],
            "field_policies": {
                "sale_format": {"mode": "strict"},
            }
        }
        result = _build_value_constraints(config)
        # sale_format is strict
        self.assertIn("只从以下值中选择: unit, pack, set", result)
        # target_gender not in policies → still appears, but with reference language
        self.assertIn("target_gender → 优先从以下值中选择", result)


class TestNoDictionaryField(TestValueConstraintsBase):
    """无字典映射的字段（units_per_pack）不生成约束。"""

    def test_no_dictionary_field_skipped(self):
        """units_per_pack 无字典映射，不应生成约束行。"""
        config = {
            "field_policies": {
                "units_per_pack": {"mode": "strict"},
            }
        }
        result = _build_value_constraints(config)
        # Other fields still get constraints, but units_per_pack should not appear
        self.assertNotIn("units_per_pack", result)


class TestMissingDictionary(TestValueConstraintsBase):
    """字典文件缺失时不抛异常，跳过。"""

    @patch("runtime.config_loader.load_dictionary", side_effect=FileNotFoundError)
    def test_missing_dictionary_skipped_gracefully(self, mock_load):
        config = {
            "field_policies": {
                "sale_format": {"mode": "strict"},
            }
        }
        result = _build_value_constraints(config)
        self.assertEqual(result, "")


class TestAllProductTypes(TestValueConstraintsBase):
    """对所有已知 product type 生成正确的约束。"""

    def _load_product_type(self, name):
        path = Path(__file__).resolve().parents[1] / "src" / "runtime" / "product_types" / f"{name}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_leggings_constraints(self):
        config = self._load_product_type("leggings")
        result = _build_value_constraints(config)
        self.assertIn("只从以下值中选择: unit, pack, set", result)
        self.assertIn("只从以下值中选择: female, male, unisex", result)
        self.assertIn("只从以下值中选择: true, false", result)
        self.assertIn("优先从以下值中选择: spandex", result)

    def test_shawl_constraints(self):
        config = self._load_product_type("shawl")
        result = _build_value_constraints(config)
        self.assertIn("只从以下值中选择", result)
        self.assertIn("unit, pack, set", result)

    def test_toalla_constraints(self):
        config = self._load_product_type("toalla-y-toallon")
        result = _build_value_constraints(config)
        self.assertIn("unit, pack, set", result)
        # toalla has no target_gender → should not appear in output_fields
        self.assertNotIn("target_gender", config.get("field_policies", {}))

    def test_alfombras_constraints(self):
        config = self._load_product_type("alfombras")
        result = _build_value_constraints(config)
        self.assertIn("pvc_sintetico", result)
        self.assertIn("mat", result)


class TestEdgeCases(TestValueConstraintsBase):
    """边界条件。"""

    def test_empty_dictionary(self):
        config = {
            "field_policies": {
                "sale_format": {"mode": "strict"},
            }
        }
        with patch("runtime.config_loader.load_dictionary", return_value=[]):
            result = _build_value_constraints(config)
            self.assertIn("只从以下值中选择: ", result)
            self.assertIn("sale_format", result)

    def test_single_entry_dictionary(self):
        config = {
            "field_policies": {
                "thermal_hint": {"mode": "strict"},
            }
        }
        result = _build_value_constraints(config)
        self.assertIn("true, false", result)

    def test_output_not_contain_unauthorized_fields(self):
        """不应包含未知字段的约束。"""
        config = {
            "field_policies": {
                "sale_format": {"mode": "strict"},
                "brand": {"mode": "strict"},  # brand is not in output_fields
            }
        }
        result = _build_value_constraints(config)
        self.assertIn("sale_format", result)
        self.assertNotIn("brand", result)


if __name__ == "__main__":
    unittest.main()
