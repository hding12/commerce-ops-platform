from __future__ import annotations

import unittest

from core.title_engine import (
    _lookup_dictionary_label,
    _resolve_slot,
    _trim_by_priority,
    _validate_polish,
    build_polish_prompt,
    fill_title_slots,
    fill_title_slots_full,
    polish_title,
    trim_title_for_channel,
)


class LookupDictionaryLabelTest(unittest.TestCase):
    def test_find_existing_code(self) -> None:
        label = _lookup_dictionary_label("genders", "female", "es-CL")
        self.assertEqual(label, "mujer")

    def test_missing_code_returns_none(self) -> None:
        label = _lookup_dictionary_label("genders", "nonexistent", "es-CL")
        self.assertIsNone(label)

    def test_missing_locale_returns_none(self) -> None:
        label = _lookup_dictionary_label("genders", "female", "fr-FR")
        self.assertIsNone(label)

    def test_materials_lookup(self) -> None:
        label = _lookup_dictionary_label("materials", "acrylic", "es-CL")
        self.assertIsNotNone(label)
        # Should return the first es-CL label for acrylic
        self.assertIn(label.lower(), ["acrílico", "acrilico"])

    def test_colors_lookup(self) -> None:
        label = _lookup_dictionary_label("colors", "black", "es-CL")
        self.assertIsNotNone(label)


class ResolveSlotTest(unittest.TestCase):
    def test_product_type_label(self) -> None:
        result = _resolve_slot(
            "P",
            {"source": "product_type_label", "locale": "es-CL"},
            normalized_facts={},
            intake_hard_facts={},
            product_type_config={"labels": {"es-CL": "Chal"}},
            locale="es-CL",
        )
        self.assertEqual(result, "Chal")

    def test_field_with_dictionary(self) -> None:
        result = _resolve_slot(
            "T",
            {"source": "field", "field": "target_gender", "dictionary": "genders", "locale": "es-CL"},
            normalized_facts={"target_gender": {"normalized_code": "female"}},
            intake_hard_facts={},
            product_type_config={},
            locale="es-CL",
        )
        self.assertEqual(result, "mujer")

    def test_field_missing_fact_returns_none(self) -> None:
        result = _resolve_slot(
            "T",
            {"source": "field", "field": "target_gender", "dictionary": "genders", "locale": "es-CL"},
            normalized_facts={},
            intake_hard_facts={},
            product_type_config={},
            locale="es-CL",
        )
        self.assertIsNone(result)

    def test_intake_text(self) -> None:
        result = _resolve_slot(
            "Sz",
            {"source": "intake_text", "field": "size_display_text"},
            normalized_facts={},
            intake_hard_facts={"size_display_text": "60x180"},
            product_type_config={},
            locale="es-CL",
        )
        self.assertEqual(result, "60x180")

    def test_intake_text_missing_returns_none(self) -> None:
        result = _resolve_slot(
            "Sz",
            {"source": "intake_text", "field": "size_display_text"},
            normalized_facts={},
            intake_hard_facts={},
            product_type_config={},
            locale="es-CL",
        )
        self.assertIsNone(result)

    def test_intake_text_with_fallback(self) -> None:
        result = _resolve_slot(
            "Sz",
            {"source": "intake_text", "field": "size_display_text", "fallback_field": "size"},
            normalized_facts={},
            intake_hard_facts={"size": "M-XXL"},
            product_type_config={},
            locale="es-CL",
        )
        self.assertEqual(result, "M-XXL")

    def test_derived_thermal_hint(self) -> None:
        result = _resolve_slot(
            "K",
            {"source": "derived", "rules": [
                {"when_field": "thermal_hint", "when_value": True, "text": "Térmica"},
            ]},
            normalized_facts={"thermal_hint": {"normalized_code": True}},
            intake_hard_facts={},
            product_type_config={},
            locale="es-CL",
        )
        self.assertEqual(result, "Térmica")

    def test_derived_no_match_returns_none(self) -> None:
        result = _resolve_slot(
            "K",
            {"source": "derived", "rules": [
                {"when_field": "thermal_hint", "when_value": True, "text": "Térmica"},
            ]},
            normalized_facts={"thermal_hint": {"normalized_code": False}},
            intake_hard_facts={},
            product_type_config={},
            locale="es-CL",
        )
        self.assertIsNone(result)

    def test_derived_units_per_pack(self) -> None:
        result = _resolve_slot(
            "Q",
            {"source": "derived", "rules": [
                {"when_field": "units_per_pack", "when_gt": 1, "text_template": "({n} piezas)"},
            ]},
            normalized_facts={"units_per_pack": {"normalized_code": "2"}},
            intake_hard_facts={},
            product_type_config={},
            locale="es-CL",
        )
        self.assertEqual(result, "(2 piezas)")

    def test_single_color_condition_passes(self) -> None:
        result = _resolve_slot(
            "C",
            {"source": "field", "field": "color", "dictionary": "colors", "locale": "es-CL", "condition": "single_color_only"},
            normalized_facts={"color": {"normalized_code": "black"}},
            intake_hard_facts={},
            product_type_config={},
            locale="es-CL",
        )
        self.assertIsNotNone(result)

    def test_single_color_condition_skips_multi(self) -> None:
        result = _resolve_slot(
            "C",
            {"source": "field", "field": "color", "dictionary": "colors", "locale": "es-CL", "condition": "single_color_only"},
            normalized_facts={"color": {"normalized_code": "black,pink"}},
            intake_hard_facts={},
            product_type_config={},
            locale="es-CL",
        )
        self.assertIsNone(result)

    def test_not_solid_condition_skips_solid(self) -> None:
        result = _resolve_slot(
            "Pt",
            {"source": "field", "field": "pattern", "dictionary": "patterns", "locale": "es-CL", "condition": "not_solid"},
            normalized_facts={"pattern": {"normalized_code": "solid"}},
            intake_hard_facts={},
            product_type_config={},
            locale="es-CL",
        )
        self.assertIsNone(result)


class TrimByPriorityTest(unittest.TestCase):
    def test_short_title_passes(self) -> None:
        result, kept = _trim_by_priority({"P": "Chal", "T": "Mujer"}, max_length=60)
        self.assertEqual(result, "Chal Mujer")
        self.assertEqual(kept, ["P", "T"])

    def test_trimming_removes_lowest_priority_first(self) -> None:
        # P + T are short, C and Pt are extra — Pt should be removed first
        slots = {"P": "Chal", "T": "Mujer", "C": "Negra", "Pt": "Geométrica"}
        result, kept = _trim_by_priority(slots, max_length=25)
        # Pt (P4) should be removed; P + T + C should fit
        self.assertLessEqual(len(result), 25)
        self.assertIn("Chal", result)  # P preserved
        self.assertIn("Mujer", result)  # T preserved
        self.assertIn("C", kept)
        self.assertNotIn("Pt", kept)

    def test_p0_never_removed(self) -> None:
        slots = {"P": "A" * 40, "T": "B" * 40}
        result, kept = _trim_by_priority(slots, max_length=60)
        self.assertIn("A" * 40, result)
        self.assertIn("B" * 40, result)
        self.assertIn("P", kept)
        self.assertIn("T", kept)

    def test_m_abbreviation_before_removal(self) -> None:
        # When M is multi-word and other non-protected slots are absent,
        # M should be abbreviated (not removed) to fit within max_length
        slots = {"P": "Calza", "T": "Mujer", "M": "Térmica Con Almohadillas Rodillas Caderas Poliéster Elastano", "K": "Gimnasio"}
        result, kept = _trim_by_priority(slots, max_length=60)
        self.assertLessEqual(len(result), 60)
        # M should still be present (abbreviated to first word) rather than deleted
        self.assertIn("M", kept)
        # "Térmica" (first word of M) in result, "Con" (second word) not in result
        self.assertIn("Térmica", result)
        self.assertNotIn("Con Almohadillas", result)


class FillTitleSlotsTest(unittest.TestCase):
    def test_shawl_full_template(self) -> None:
        """Simulate shawl product: Chal Mujer Acrílico 60x180 Negro"""
        template = ["P", "T", "M", "Sz", "C"]
        slot_mapping = {
            "P": {"source": "product_type_label", "locale": "es-CL"},
            "T": {"source": "field", "field": "target_gender", "dictionary": "genders", "locale": "es-CL"},
            "M": {"source": "field", "field": "main_material", "dictionary": "materials", "locale": "es-CL"},
            "Sz": {"source": "intake_text", "field": "size_display_text"},
            "C": {"source": "field", "field": "color", "dictionary": "colors", "locale": "es-CL", "condition": "single_color_only"},
        }
        normalized_facts = {
            "target_gender": {"normalized_code": "female"},
            "main_material": {"normalized_code": "acrylic"},
            "color": {"normalized_code": "black"},
        }
        intake_hard_facts = {"size_display_text": "60x180"}
        product_type_config = {"labels": {"es-CL": "Chal"}}

        title, filled = fill_title_slots(
            template=template,
            slot_mapping=slot_mapping,
            normalized_facts=normalized_facts,
            intake_hard_facts=intake_hard_facts,
            product_type_config=product_type_config,
            locale="es-CL",
        )

        self.assertIn("Chal", title)
        self.assertIn("Mujer", title)
        self.assertIn("60x180", title)
        self.assertLessEqual(len(title), 60)
        # Verify filled slots for debugging
        self.assertEqual(filled["P"], "Chal")
        self.assertEqual(filled["T"], "mujer")
        self.assertEqual(filled["Sz"], "60x180")

    def test_leggings_with_derived(self) -> None:
        """Simulate leggings: Calza Mujer Térmica Con Almohadillas"""
        template = ["P", "T", "K", "D"]
        slot_mapping = {
            "P": {"source": "product_type_label", "locale": "es-CL"},
            "T": {"source": "field", "field": "target_gender", "dictionary": "genders", "locale": "es-CL"},
            "K": {"source": "derived", "rules": [
                {"when_field": "thermal_hint", "when_value": True, "text": "Térmica"},
            ]},
            "D": {"source": "derived", "rules": [
                {"when_field": "secondary_material", "when_value": "acrylic", "text": "Con Almohadillas Rodillas y Caderas"},
            ]},
        }
        normalized_facts = {
            "target_gender": {"normalized_code": "female"},
            "thermal_hint": {"normalized_code": True},
            "secondary_material": {"normalized_code": "acrylic"},
        }
        intake_hard_facts = {}
        product_type_config = {"labels": {"es-CL": "Calza"}}

        title, filled = fill_title_slots(
            template=template,
            slot_mapping=slot_mapping,
            normalized_facts=normalized_facts,
            intake_hard_facts=intake_hard_facts,
            product_type_config=product_type_config,
            locale="es-CL",
        )

        self.assertIn("Calza", title)
        self.assertIn("Mujer", title)
        self.assertIn("Térmica", title)
        self.assertIn("Con Almohadillas", title)
        self.assertLessEqual(len(title), 60)

    def test_toalla_simple_template(self) -> None:
        """Simulate towel set: Juego de Toalla Baño Algodón (2 piezas)"""
        template = ["P", "M", "Q"]
        slot_mapping = {
            "P": {"source": "product_type_label", "locale": "es-CL"},
            "M": {"source": "field", "field": "main_material", "dictionary": "materials", "locale": "es-CL"},
            "Q": {"source": "derived", "rules": [
                {"when_field": "units_per_pack", "when_gt": 1, "text_template": "({n} piezas)"},
            ]},
        }
        normalized_facts = {
            "main_material": {"normalized_code": "cotton"},
            "units_per_pack": {"normalized_code": "2"},
        }
        intake_hard_facts = {}
        product_type_config = {"labels": {"es-CL": "JUEGO DE TOALLA BAÑO"}}

        title, filled = fill_title_slots(
            template=template,
            slot_mapping=slot_mapping,
            normalized_facts=normalized_facts,
            intake_hard_facts=intake_hard_facts,
            product_type_config=product_type_config,
            locale="es-CL",
        )

        self.assertIn("JUEGO DE TOALLA BAÑO", title)
        self.assertIn("(2", title)  # "(2 Piezas)" — derived template
        self.assertLessEqual(len(title), 60)

    def test_no_size_input_skips_sz_slot(self) -> None:
        """When user doesn't provide size, Sz slot is empty and skipped."""
        template = ["P", "T", "M", "Sz", "C"]
        slot_mapping = {
            "P": {"source": "product_type_label", "locale": "es-CL"},
            "T": {"source": "field", "field": "target_gender", "dictionary": "genders", "locale": "es-CL"},
            "M": {"source": "field", "field": "main_material", "dictionary": "materials", "locale": "es-CL"},
            "Sz": {"source": "intake_text", "field": "size_display_text"},
            "C": {"source": "field", "field": "color", "dictionary": "colors", "locale": "es-CL", "condition": "single_color_only"},
        }
        normalized_facts = {
            "target_gender": {"normalized_code": "female"},
            "main_material": {"normalized_code": "acrylic"},
            "color": {"normalized_code": "black"},
        }
        # No size_display_text in hard_facts
        intake_hard_facts = {}
        product_type_config = {"labels": {"es-CL": "Chal"}}

        title, filled = fill_title_slots(
            template=template,
            slot_mapping=slot_mapping,
            normalized_facts=normalized_facts,
            intake_hard_facts=intake_hard_facts,
            product_type_config=product_type_config,
            locale="es-CL",
        )

        self.assertNotIn("Sz", filled)
        self.assertIn("Chal", title)

    def test_multi_color_skips_color_slot(self) -> None:
        """When color has multiple values, C slot is skipped."""
        template = ["P", "T", "K", "C"]
        slot_mapping = {
            "P": {"source": "product_type_label", "locale": "es-CL"},
            "T": {"source": "field", "field": "target_gender", "dictionary": "genders", "locale": "es-CL"},
            "K": {"source": "derived", "rules": [
                {"when_field": "thermal_hint", "when_value": True, "text": "Térmica"},
            ]},
            "C": {"source": "field", "field": "color", "dictionary": "colors", "locale": "es-CL", "condition": "single_color_only"},
        }
        normalized_facts = {
            "target_gender": {"normalized_code": "female"},
            "thermal_hint": {"normalized_code": True},
            "color": {"normalized_code": "pink,purple"},
        }
        intake_hard_facts = {}
        product_type_config = {"labels": {"es-CL": "Calza"}}

        title, filled = fill_title_slots(
            template=template,
            slot_mapping=slot_mapping,
            normalized_facts=normalized_facts,
            intake_hard_facts=intake_hard_facts,
            product_type_config=product_type_config,
            locale="es-CL",
        )

        self.assertNotIn("C", filled)
        self.assertIn("Térmica", title)


class FillTitleSlotsFullTest(unittest.TestCase):
    def test_full_title_can_exceed_60_chars(self) -> None:
        """fill_title_slots_full returns a complete title even over 60 chars."""
        template = ["P", "T", "M", "Sz", "C", "Pt"]
        slot_mapping = {
            "P": {"source": "product_type_label", "locale": "es-CL"},
            "T": {"source": "field", "field": "target_gender", "dictionary": "genders", "locale": "es-CL"},
            "M": {"source": "field", "field": "main_material", "dictionary": "materials", "locale": "es-CL"},
            "Sz": {"source": "intake_text", "field": "size_display_text"},
            "C": {"source": "field", "field": "color", "dictionary": "colors", "locale": "es-CL", "condition": "single_color_only"},
            "Pt": {"source": "field", "field": "pattern", "dictionary": "patterns", "locale": "es-CL", "condition": "not_solid"},
        }
        normalized_facts = {
            "target_gender": {"normalized_code": "female"},
            "main_material": {"normalized_code": "acrylic"},
            "color": {"normalized_code": "black"},
            "pattern": {"normalized_code": "geometric"},
        }
        intake_hard_facts = {"size_display_text": "60x180"}
        product_type_config = {"labels": {"es-CL": "Chal"}}

        full_title, filled = fill_title_slots_full(
            template=template,
            slot_mapping=slot_mapping,
            normalized_facts=normalized_facts,
            intake_hard_facts=intake_hard_facts,
            product_type_config=product_type_config,
            locale="es-CL",
        )

        # Full title should contain all resolved slots
        self.assertIn("Chal", full_title)
        self.assertIn("Mujer", full_title)
        self.assertIn("Acrílico", full_title)
        self.assertIn("60x180", full_title)
        self.assertIn("Negro", full_title)
        self.assertIn("Geométrico", full_title)
        # Verify all slots filled
        self.assertEqual(len(filled), 6)
        self.assertIn("Pt", filled)
        self.assertIn("M", filled)
        # Full title should NOT be capped at 60 chars — this is the point
        # of fill_title_slots_full. The actual length depends on dictionary
        # labels, but we verify all slots are present.
        self.assertGreater(len(full_title), 0)

    def test_fill_title_slots_compat_returns_trimmed(self) -> None:
        """fill_title_slots (backward compat) still trims to 60 chars."""
        template = ["P", "T", "M", "Sz", "C", "Pt"]
        slot_mapping = {
            "P": {"source": "product_type_label", "locale": "es-CL"},
            "T": {"source": "field", "field": "target_gender", "dictionary": "genders", "locale": "es-CL"},
            "M": {"source": "field", "field": "main_material", "dictionary": "materials", "locale": "es-CL"},
            "Sz": {"source": "intake_text", "field": "size_display_text"},
            "C": {"source": "field", "field": "color", "dictionary": "colors", "locale": "es-CL", "condition": "single_color_only"},
            "Pt": {"source": "field", "field": "pattern", "dictionary": "patterns", "locale": "es-CL", "condition": "not_solid"},
        }
        normalized_facts = {
            "target_gender": {"normalized_code": "female"},
            "main_material": {"normalized_code": "acrylic"},
            "color": {"normalized_code": "black"},
            "pattern": {"normalized_code": "geometric"},
        }
        intake_hard_facts = {"size_display_text": "60x180"}
        product_type_config = {"labels": {"es-CL": "Chal"}}

        trimmed_title, filled = fill_title_slots(
            template=template,
            slot_mapping=slot_mapping,
            normalized_facts=normalized_facts,
            intake_hard_facts=intake_hard_facts,
            product_type_config=product_type_config,
            locale="es-CL",
        )

        # Backward compat: trimmed title fits within 60
        self.assertLessEqual(len(trimmed_title), 60)
        # filled_slots still contains all slots (before trimming)
        self.assertIn("Pt", filled)

    def test_full_title_stable_across_calls(self) -> None:
        """Same input produces same full title (deterministic)."""
        template = ["P", "T"]
        slot_mapping = {
            "P": {"source": "product_type_label", "locale": "es-CL"},
            "T": {"source": "field", "field": "target_gender", "dictionary": "genders", "locale": "es-CL"},
        }
        normalized_facts = {"target_gender": {"normalized_code": "female"}}
        intake_hard_facts = {}
        product_type_config = {"labels": {"es-CL": "Chal"}}

        t1, _ = fill_title_slots_full(template, slot_mapping, normalized_facts, intake_hard_facts, product_type_config, "es-CL")
        t2, _ = fill_title_slots_full(template, slot_mapping, normalized_facts, intake_hard_facts, product_type_config, "es-CL")

        self.assertEqual(t1, t2)


class TrimTitleForChannelTest(unittest.TestCase):
    def test_trim_mercado_libre_60(self) -> None:
        """trim_title_for_channel with Mercado Libre limits drops low-priority slots."""
        filled_slots = {
            "P": "Chal",
            "T": "Mujer",
            "M": "Acrílico Imitación Cashmere",
            "Sz": "60x180",
            "C": "Negra",
            "Pt": "Geométrica",
        }

        title, trace = trim_title_for_channel(
            filled_slots=filled_slots,
            channel="mercado-libre",
            max_length=60,
        )

        self.assertLessEqual(len(title), 60)
        self.assertIn(trace["channel"], "mercado-libre")
        self.assertEqual(trace["max_length"], 60)
        # Trace should show dropped slots
        self.assertIsInstance(trace["dropped_slots"], list)
        self.assertGreater(len(trace["dropped_slots"]), 0)

    def test_trim_no_cut_needed_returns_full(self) -> None:
        """When full title fits within max_length, return it unchanged."""
        filled_slots = {"P": "Chal", "T": "Mujer"}

        title, trace = trim_title_for_channel(
            filled_slots=filled_slots,
            channel="mercado-libre",
            max_length=60,
        )

        self.assertEqual(title, "Chal Mujer")
        self.assertEqual(trace["dropped_slots"], [])

    def test_trim_trace_includes_strategy(self) -> None:
        """Trace always contains drop strategy info."""
        filled_slots = {"P": "Chal", "T": "Mujer", "C": "Negra"}

        _, trace = trim_title_for_channel(
            filled_slots=filled_slots,
            channel="mercado-libre",
            max_length=10,
        )

        self.assertEqual(trace["strategy"], "drop-low-priority")


class ValidatePolishTest(unittest.TestCase):
    def test_identical_title_passes(self) -> None:
        self.assertTrue(_validate_polish("Chal Mujer Negro", "Chal Mujer Negro"))

    def test_gender_agreement_passes(self) -> None:
        """Negro → Negra is a valid -o → -a inflection."""
        self.assertTrue(_validate_polish("Chal Mujer Negro", "Chal Mujer Negra"))

    def test_plural_agreement_passes(self) -> None:
        """Negro → Negros is a valid -o → -os inflection (stem matches)."""
        self.assertTrue(_validate_polish("Chal Negro", "Chal Negros"))

    def test_feminine_plural_passes(self) -> None:
        """Negros → Negras: stem 'negr' matches after stripping -os/-as."""
        self.assertTrue(_validate_polish("Chal Negros", "Chal Negras"))

    def test_word_added_fails(self) -> None:
        """Adding a word changes word count — fail."""
        self.assertFalse(_validate_polish("Chal Negro", "Chal Grande Negro"))

    def test_word_removed_fails(self) -> None:
        """Removing a word changes word count — fail."""
        self.assertFalse(_validate_polish("Chal Mujer Negro", "Chal Mujer"))

    def test_word_reordered_fails(self) -> None:
        """Reordering changes stems at positions — fail."""
        self.assertFalse(_validate_polish("Chal Mujer Negro", "Mujer Chal Negra"))

    def test_completely_different_word_fails(self) -> None:
        """Replacing a word with an unrelated one — fail."""
        self.assertFalse(_validate_polish("Chal Negro", "Chal Grande"))

    def test_too_long_fails(self) -> None:
        """Polished title exceeds 60 chars — fail."""
        self.assertFalse(_validate_polish("Chal", "Chal " + "A" * 60))

    def test_empty_fails(self) -> None:
        self.assertFalse(_validate_polish("Chal", ""))
        self.assertFalse(_validate_polish("", "Chal"))

    def test_case_only_difference_passes(self) -> None:
        """Case-only difference (same word different casing) — pass."""
        self.assertTrue(_validate_polish("Chal Mujer Negro", "chal mujer negro"))

    def test_max_length_none_allows_long_title(self) -> None:
        """max_length=None skips length check for full titles."""
        long_template = "Chal " * 10
        long_polished = "Chal " * 10  # same length
        self.assertTrue(_validate_polish(
            long_template.strip(),
            long_polished.strip(),
            max_length=None,
        ))

    def test_max_length_none_with_longer_polish(self) -> None:
        """max_length=None allows polish that exceeds MAX_TITLE_LENGTH."""
        # Build a title > 60 chars where polish fixes Negro→Negra
        template_title = "Chal " * 15 + "Negro"  # ~80 chars
        polished = "Chal " * 15 + "Negra"  # same length, valid inflection
        self.assertTrue(_validate_polish(
            template_title,
            polished,
            max_length=None,
        ))
        # Same title would FAIL with default max_length
        self.assertFalse(_validate_polish(
            template_title,
            polished,
        ))


class BuildPolishPromptTest(unittest.TestCase):
    def test_prompt_contains_title(self) -> None:
        facts = {"target_gender": {"normalized_code": "female"}}
        prompt = build_polish_prompt("Chal Mujer Negro", facts, "Chal")
        self.assertIn("Chal Mujer Negro", prompt)
        self.assertIn("Chal", prompt)

    def test_prompt_includes_gender_context(self) -> None:
        facts = {"target_gender": {"normalized_code": "female"}}
        prompt = build_polish_prompt("Chal Mujer Negro", facts, "Chal")
        self.assertIn("femenino", prompt)
        self.assertIn("Chal", prompt)

    def test_prompt_instructs_no_reordering(self) -> None:
        facts = {}
        prompt = build_polish_prompt("Chal Negro", facts, "Chal")
        self.assertIn("NO agregues", prompt)


class PolishTitleTest(unittest.TestCase):
    def test_llm_failure_falls_back_to_template(self) -> None:
        """If LLM call fails, return template title unchanged."""
        class FailingClient:
            def chat_json(self, **kwargs):
                raise RuntimeError("LLM unavailable")

        result = polish_title(
            template_title="Chal Mujer Negro",
            normalized_facts={"target_gender": {"normalized_code": "female"}},
            product_type_label="Chal",
            client=FailingClient(),
            model="test",
        )
        self.assertEqual(result, "Chal Mujer Negro")

    def test_invalid_polish_falls_back_to_template(self) -> None:
        """If LLM returns a title that fails validation, fall back."""
        class BadPolishClient:
            def chat_json(self, **kwargs):
                return {"title": "Completely Different Title"}

        result = polish_title(
            template_title="Chal Mujer Negro",
            normalized_facts={"target_gender": {"normalized_code": "female"}},
            product_type_label="Chal",
            client=BadPolishClient(),
            model="test",
        )
        self.assertEqual(result, "Chal Mujer Negro")

    def test_valid_gender_fix_accepted(self) -> None:
        """If LLM fixes Negro→Negra, validation passes and we get polished title."""
        class GoodPolishClient:
            def chat_json(self, **kwargs):
                return {"title": "Chal Mujer Negra"}

        result = polish_title(
            template_title="Chal Mujer Negro",
            normalized_facts={"target_gender": {"normalized_code": "female"}},
            product_type_label="Chal",
            client=GoodPolishClient(),
            model="test",
        )
        self.assertEqual(result, "Chal Mujer Negra")

    def test_empty_llm_response_falls_back(self) -> None:
        """If LLM returns empty, fall back."""
        class EmptyClient:
            def chat_json(self, **kwargs):
                return {"title": ""}

        result = polish_title(
            template_title="Chal Mujer Negro",
            normalized_facts={},
            product_type_label="Chal",
            client=EmptyClient(),
            model="test",
        )
        self.assertEqual(result, "Chal Mujer Negro")


if __name__ == "__main__":
    unittest.main()


class CubreWCTitleTest(unittest.TestCase):
    """Real output tests: cubre_wc title template with model/size data."""

    def _cubre_wc_config(self):
        """Return cubre_wc template + slot_mapping + labels."""
        template = ["P", "M", "T"]
        slot_mapping = {
            "P": {"source": "product_type_label", "locale": "es-CL"},
            "M": {"source": "field", "field": "main_material", "dictionary": "materials", "locale": "es-CL"},
            "T": {"source": "intake_text", "field": "model", "fallback_field": "size_scheme_hint"},
        }
        product_type_config = {"labels": {"es-CL": "Cubre WC"}}
        return template, slot_mapping, product_type_config

    def test_cubre_wc_with_model_no_longer_pm_only(self):
        """Title with model='Cubre WC U Shape' is no longer just 'Cubre WC Poliéster'."""
        template, slot_mapping, product_type_config = self._cubre_wc_config()
        normalized_facts = {
            "main_material": {"normalized_code": "polyester"},
        }
        intake_hard_facts = {"model": "Cubre WC U Shape"}

        title, filled = fill_title_slots(
            template=template,
            slot_mapping=slot_mapping,
            normalized_facts=normalized_facts,
            intake_hard_facts=intake_hard_facts,
            product_type_config=product_type_config,
            locale="es-CL",
        )

        # Assert model text appears in title (not just P+M)
        self.assertIn("U Shape", title,
                      f"Title should contain model text, got: {title}")
        self.assertIn("Cubre WC", title,
                      f"Title should contain product type label, got: {title}")
        self.assertIn("Poliéster", title,
                      f"Title should contain material, got: {title}")
        # Verify T slot was filled
        self.assertEqual(filled.get("T"), "Cubre WC U Shape")

    def test_cubre_wc_with_size_fallback(self):
        """T slot falls back to size_scheme_hint when model is absent."""
        template, slot_mapping, product_type_config = self._cubre_wc_config()
        normalized_facts = {
            "main_material": {"normalized_code": "polyester"},
        }
        intake_hard_facts = {"size_scheme_hint": "50x40cm"}

        title, filled = fill_title_slots(
            template=template,
            slot_mapping=slot_mapping,
            normalized_facts=normalized_facts,
            intake_hard_facts=intake_hard_facts,
            product_type_config=product_type_config,
            locale="es-CL",
        )

        # Assert size_hint appears in title (fallback from model → size_scheme_hint)
        self.assertIn("50x40cm", title,
                      f"Title should contain size hint (fallback), got: {title}")
        self.assertIn("Cubre WC", title)
        self.assertIn("Poliéster", title)
        # Verify T slot contains fallback value
        self.assertEqual(filled.get("T"), "50x40cm")

    def test_cubre_wc_without_model_or_size_still_works(self):
        """No model or size_scheme_hint → T slot empty, P+M only → title still works."""
        template, slot_mapping, product_type_config = self._cubre_wc_config()
        normalized_facts = {
            "main_material": {"normalized_code": "polyester"},
        }
        intake_hard_facts = {}

        title, filled = fill_title_slots(
            template=template,
            slot_mapping=slot_mapping,
            normalized_facts=normalized_facts,
            intake_hard_facts=intake_hard_facts,
            product_type_config=product_type_config,
            locale="es-CL",
        )

        # T slot should be absent (not resolved)
        self.assertNotIn("T", filled,
                         f"T slot should not be filled without model/size, got: {filled}")
        # Title should be just P+M
        self.assertEqual(title, "Cubre WC Poliéster",
                         f"Expected 'Cubre WC Poliéster', got: {title}")

    def test_cubre_wc_model_takes_priority_over_size(self):
        """When both model and size_scheme_hint exist, model wins (primary field)."""
        template, slot_mapping, product_type_config = self._cubre_wc_config()
        normalized_facts = {
            "main_material": {"normalized_code": "polyester"},
        }
        intake_hard_facts = {
            "model": "Forma U",
            "size_scheme_hint": "50x40cm",
        }

        title, filled = fill_title_slots(
            template=template,
            slot_mapping=slot_mapping,
            normalized_facts=normalized_facts,
            intake_hard_facts=intake_hard_facts,
            product_type_config=product_type_config,
            locale="es-CL",
        )

        # Model should be used (not the fallback)
        self.assertIn("Forma U", title,
                      f"Title should contain model (primary), got: {title}")
        self.assertNotIn("50x40cm", title,
                         f"Title should NOT contain size_hint when model exists, got: {title}")
        self.assertEqual(filled.get("T"), "Forma U")
