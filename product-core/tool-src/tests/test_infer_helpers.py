from __future__ import annotations

import unittest

from core.infer import _merge_suggestions


class InferHelpersTest(unittest.TestCase):
    def test_user_fact_alias_is_canonicalized_before_merge(self) -> None:
        merged = _merge_suggestions(
            user_facts={"color_or_colors": "black"},
            text_suggestions={},
            image_suggestions={"color": {"value": "gray", "source": "llm-image", "confidence": None}},
        )
        self.assertEqual(merged["color"]["value"], "black")
        self.assertEqual(merged["color"]["source"], "user")

    # ---- helper ----

    def _make_minimal_intake(self, product_type: str) -> dict:
        return {
            "product_type": product_type,
            "input_text": {"name": "Test", "user_description": "Test"},
            "hard_facts": {},
        }

    def _load_product_type(self, pt: str) -> dict:
        from runtime.config_loader import load_product_type
        return load_product_type(pt)

    # ---- text prompt fields ----

    def _assert_text_field_list_line(self, prompt: str, expected_fields: list[str]) -> None:
        for line in prompt.split("\n"):
            if line.startswith("输出字段只保留"):
                fields_str = line.replace("输出字段只保留 ", "").rstrip("。")
                actual = [f.strip() for f in fields_str.split(",")]
                self.assertEqual(set(actual), set(expected_fields))
                return
        self.fail("field list line not found in text prompt")

    def test_text_prompt_leggings_has_secondary_material(self) -> None:
        from core.infer import _build_text_prompt
        intake = self._make_minimal_intake("leggings")
        config = self._load_product_type("leggings")
        prompt = _build_text_prompt(intake, config)
        self._assert_text_field_list_line(prompt, [
            "sale_format", "units_per_pack", "target_gender", "main_material",
            "secondary_material", "season_usage", "size_scheme_hint",
            "thermal_hint", "likely_product_form", "brand", "model",
        ])

    def test_text_prompt_toalla_no_thermal_hint(self) -> None:
        from core.infer import _build_text_prompt
        intake = self._make_minimal_intake("toalla-y-toallon")
        config = self._load_product_type("toalla-y-toallon")
        prompt = _build_text_prompt(intake, config)
        self._assert_text_field_list_line(prompt, [
            "sale_format", "units_per_pack", "main_material", "brand",
            "model", "usage_hint", "size_scheme_hint", "softness_hint",
            "likely_product_form",
        ])

    def test_text_prompt_alfombras_no_target_gender(self) -> None:
        from core.infer import _build_text_prompt
        intake = self._make_minimal_intake("alfombras")
        config = self._load_product_type("alfombras")
        prompt = _build_text_prompt(intake, config)
        self._assert_text_field_list_line(prompt, [
            "sale_format", "units_per_pack", "main_material", "brand",
            "model", "usage_hint", "size_scheme_hint", "likely_product_form",
        ])

    # ---- image prompt fields ----

    def test_image_prompt_shawl_includes_with_fringes(self) -> None:
        from core.infer import _build_image_prompt
        intake = self._make_minimal_intake("shawl")
        config = self._load_product_type("shawl")
        prompt = _build_image_prompt(intake, config)
        self.assertIn("with_fringes", prompt)
        self.assertNotIn("has_pockets", prompt)
        self.assertNotIn("waist_rise", prompt)

    def test_image_prompt_leggings_includes_has_pockets(self) -> None:
        from core.infer import _build_image_prompt
        intake = self._make_minimal_intake("leggings")
        config = self._load_product_type("leggings")
        prompt = _build_image_prompt(intake, config)
        self.assertIn("has_pockets", prompt)
        self.assertNotIn("with_fringes", prompt)

    def test_image_prompt_toalla_includes_style(self) -> None:
        from core.infer import _build_image_prompt
        intake = self._make_minimal_intake("toalla-y-toallon")
        config = self._load_product_type("toalla-y-toallon")
        prompt = _build_image_prompt(intake, config)
        self.assertIn("style", prompt)
        self.assertNotIn("shape", prompt)
        self.assertNotIn("with_fringes", prompt)

    def test_image_prompt_shawl_has_shape_rule(self) -> None:
        from core.infer import _build_image_prompt
        intake = self._make_minimal_intake("shawl")
        config = self._load_product_type("shawl")
        prompt = _build_image_prompt(intake, config)
        self.assertIn("rectangular", prompt)

    def test_image_prompt_leggings_no_shape_rule(self) -> None:
        from core.infer import _build_image_prompt
        intake = self._make_minimal_intake("leggings")
        config = self._load_product_type("leggings")
        prompt = _build_image_prompt(intake, config)
        self.assertNotIn("rectangular", prompt)

    # ---- value constraints ----

    def test_value_constraints_toalla_no_target_gender(self) -> None:
        from core.infer import _build_value_constraints
        config = self._load_product_type("toalla-y-toallon")
        constraints = _build_value_constraints(config)
        self.assertNotIn("target_gender", constraints)

    def test_value_constraints_shawl_has_thermal_hint(self) -> None:
        from core.infer import _build_value_constraints
        config = self._load_product_type("shawl")
        constraints = _build_value_constraints(config)
        self.assertIn("thermal_hint", constraints)

    # ---- copy prompt rules ----

    def _make_normalized_fields_leggings(self) -> dict:
        return {
            "sale_format": {"normalized_code": "unit", "normalization_status": "mapped"},
            "target_gender": {"normalized_code": "female", "normalization_status": "mapped"},
            "main_material": {"normalized_code": "spandex", "normalization_status": "mapped"},
        }

    def test_copy_rules_appended_for_shawl(self) -> None:
        from core.infer import _build_copy_prompt
        intake = self._make_minimal_intake("shawl")
        config = self._load_product_type("shawl")
        normalized = self._make_normalized_fields_leggings()
        prompt = _build_copy_prompt(intake, config, normalized)
        self.assertIn("chal", prompt)
        self.assertIn("chaqueta", prompt)

    def test_copy_rules_empty_for_leggings(self) -> None:
        from core.infer import _build_copy_prompt
        intake = self._make_minimal_intake("leggings")
        config = self._load_product_type("leggings")
        normalized = self._make_normalized_fields_leggings()
        prompt = _build_copy_prompt(intake, config, normalized)
        self.assertNotIn("chaqueta", prompt)

    # ---- backward compat ----

    def _make_legacy_config(self, pt: str) -> dict:
        from runtime.config_loader import load_product_type
        config = dict(load_product_type(pt))
        config.pop("image_prompt_rules", None)
        config.pop("copy_prompt_rules", None)
        return config

    def test_backward_compat_no_image_rules(self) -> None:
        from core.infer import _build_image_prompt
        intake = self._make_minimal_intake("leggings")
        config = self._make_legacy_config("leggings")
        prompt = _build_image_prompt(intake, config)
        self.assertIsInstance(prompt, str)
        self.assertTrue(len(prompt) > 0)

    def test_backward_compat_no_copy_rules(self) -> None:
        from core.infer import _build_copy_prompt
        intake = self._make_minimal_intake("leggings")
        config = self._make_legacy_config("leggings")
        normalized = self._make_normalized_fields_leggings()
        prompt = _build_copy_prompt(intake, config, normalized)
        self.assertIsInstance(prompt, str)
        self.assertTrue(len(prompt) > 0)


if __name__ == "__main__":
    unittest.main()
