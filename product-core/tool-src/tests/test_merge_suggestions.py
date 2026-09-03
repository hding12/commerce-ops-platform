"""Tests for _merge_suggestions — intake field protection from LLM override."""
from unittest import TestCase
from core.infer import _merge_suggestions


def llm(**kwargs):
    """Build an LLM suggestions dict."""
    return {k: {"value": v, "source": "llm-text"} for k, v in kwargs.items()}


def image(**kwargs):
    """Build an image suggestions dict."""
    return {k: {"value": v, "source": "llm-image"} for k, v in kwargs.items()}


class TestCLIFieldProtection(TestCase):
    """CLI 传入的 sale_format/units_per_pack 不被 LLM 覆盖。"""

    def test_sale_format_protected(self):
        r = _merge_suggestions({}, llm(sale_format="pack"), {},
                               intake_fields={"sale_format": "unit"})
        self.assertEqual(r["sale_format"]["value"], "unit")

    def test_units_per_pack_protected(self):
        r = _merge_suggestions({}, llm(units_per_pack=5), {},
                               intake_fields={"sale_format": "unit", "units_per_pack": 2})
        self.assertEqual(r["units_per_pack"]["value"], 2)

    def test_non_cli_field_not_protected(self):
        r = _merge_suggestions({}, llm(target_gender="female"), {},
                               intake_fields={"sale_format": "unit"})
        self.assertEqual(r["target_gender"]["value"], "female")

    def test_image_suggestions_also_blocked(self):
        r = _merge_suggestions({}, {}, image(sale_format="pack"),
                               intake_fields={"sale_format": "unit"})
        self.assertEqual(r["sale_format"]["value"], "unit")


class TestHardFactsPriority(TestCase):
    """--fact 的优先级高于 CLI 传入字段。"""

    def test_hard_fact_overrides_cli(self):
        r = _merge_suggestions(
            {"sale_format": "pack"}, llm(sale_format="set"), {},
            intake_fields={"sale_format": "unit"},
        )
        self.assertEqual(r["sale_format"]["value"], "pack")

    def test_hard_fact_independent_from_intake(self):
        r = _merge_suggestions(
            {"brand": "Nike"}, llm(brand="Adidas"), {},
            intake_fields={"sale_format": "unit"},
        )
        self.assertEqual(r["brand"]["value"], "Nike")


class TestBackwardCompat(TestCase):
    """不传 intake_fields 时行为不变。"""

    def test_without_intake_fields(self):
        r = _merge_suggestions({}, llm(sale_format="pack"), {})
        self.assertEqual(r["sale_format"]["value"], "pack")

    def test_user_facts_still_work(self):
        r = _merge_suggestions({"brand": "Genérica"}, llm(brand="Nike"), {})
        self.assertEqual(r["brand"]["value"], "Genérica")

    def test_llm_fills_gaps(self):
        r = _merge_suggestions({}, llm(thermal_hint=True), {})
        self.assertEqual(r["thermal_hint"]["value"], True)


class TestLLMStillFillsNonCLIFields(TestCase):
    """非 CLI 字段仍然由 LLM 填充。"""

    def test_text_suggestion_fills(self):
        r = _merge_suggestions({}, llm(season_usage="winter"), {},
                               intake_fields={"sale_format": "unit"})
        self.assertEqual(r["season_usage"]["value"], "winter")

    def test_image_suggestion_fills(self):
        r = _merge_suggestions({}, {}, image(pattern="solid"),
                               intake_fields={"sale_format": "unit"})
        self.assertEqual(r["pattern"]["value"], "solid")

    def test_both_sources(self):
        r = _merge_suggestions(
            {}, llm(main_material="cotton"), image(pattern="striped"),
            intake_fields={"sale_format": "unit"},
        )
        self.assertEqual(r["main_material"]["value"], "cotton")
        self.assertEqual(r["pattern"]["value"], "striped")
        self.assertEqual(r["sale_format"]["value"], "unit")
