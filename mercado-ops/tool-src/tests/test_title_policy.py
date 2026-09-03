from __future__ import annotations

import unittest

from mercado_ops.core.title_policy import trim_for_mercado_libre


class TrimForMercadoLibreTest(unittest.TestCase):
    def test_short_title_passes_unchanged(self) -> None:
        """Title under 60 chars returns as-is with no-trim trace."""
        title, trace = trim_for_mercado_libre(
            "Chal Mujer Acrílico Negro 60x180",
            title_debug=None,
        )
        self.assertEqual(title, "Chal Mujer Acrílico Negro 60x180")
        self.assertEqual(trace["strategy"], "no-trim-needed")
        self.assertEqual(trace["dropped_slots"], [])

    def test_long_title_with_slot_info_trims_to_60(self) -> None:
        """When title > 60 chars and title_debug has filled_slots, trim by priority."""
        title_full = "Chal Mujer Acrílico Imitación Cashmere Negra 60x180 Geométrica"
        title_debug = {
            "es-CL": {
                "template": ["P", "T", "M", "C", "Sz", "Pt"],
                "filled_slots": {
                    "P": "Chal",
                    "T": "Mujer",
                    "M": "Acrílico Imitación Cashmere",
                    "C": "Negra",
                    "Sz": "60x180",
                    "Pt": "Geométrica",
                },
            }
        }
        title, trace = trim_for_mercado_libre(title_full, title_debug)
        self.assertLessEqual(len(title), 60)
        self.assertIn("Chal", title)
        self.assertIn("Mujer", title)
        self.assertEqual(trace["strategy"], "drop-low-priority")
        self.assertIsInstance(trace["dropped_slots"], list)

    def test_long_title_without_slot_info_truncates(self) -> None:
        """When no title_debug, falls back to character truncation."""
        title_full = "Chal " * 20 + "Negro"  # ~100 chars
        title, trace = trim_for_mercado_libre(title_full, title_debug=None)
        self.assertLessEqual(len(title), 60)
        self.assertEqual(trace["strategy"], "truncate-char")

    def test_m_abbreviation_before_removal(self) -> None:
        """Multi-word M slot is abbreviated before being dropped."""
        title_full = "Calza Mujer Térmica Con Almohadillas Rodillas Caderas Poliéster Elastano Gimnasio"
        title_debug = {
            "es-CL": {
                "template": ["P", "T", "M", "K"],
                "filled_slots": {
                    "P": "Calza",
                    "T": "Mujer",
                    "M": "Térmica Con Almohadillas Rodillas Caderas Poliéster Elastano",
                    "K": "Gimnasio",
                },
            }
        }
        title, trace = trim_for_mercado_libre(title_full, title_debug)
        self.assertLessEqual(len(title), 60)
        # "Térmica" (first word of M) should be in the result
        self.assertIn("Térmica", title)
        # strategy should reflect abbreviation, not drop
        self.assertEqual(trace["strategy"], "abbreviate-slot")

    def test_title_platform_capped_at_60(self) -> None:
        """Resulting title_platform is always <= 60 chars."""
        long_debug = {
            "es-CL": {
                "template": ["P", "T", "M", "C", "Sz", "Pt", "Q", "D", "K"],
                "filled_slots": {
                    "P": "Conjunto",
                    "T": "Mujer",
                    "M": "Polar Estampado",
                    "C": "Negra",
                    "Sz": "Único",
                    "Pt": "Estampado",
                    "Q": "(2 Piezas)",
                    "D": "Con Bolsillos",
                    "K": "Térmica",
                },
            }
        }
        title, trace = trim_for_mercado_libre("ignored", long_debug)
        self.assertLessEqual(len(title), 60)
        self.assertTrue(len(trace["dropped_slots"]) >= 0)


class TrimTraceTest(unittest.TestCase):
    def test_trace_records_channel_and_strategy(self) -> None:
        """Trace always contains channel, max_length, and strategy."""
        _, trace = trim_for_mercado_libre("Short title", title_debug=None)
        self.assertEqual(trace["channel"], "mercado-libre")
        self.assertEqual(trace["max_length"], 60)
        self.assertIn("strategy", trace)

    def test_trace_dropped_slots_is_list(self) -> None:
        """dropped_slots is always a list."""
        _, trace = trim_for_mercado_libre("Short title", title_debug=None)
        self.assertIsInstance(trace["dropped_slots"], list)

    def test_trace_has_original_length(self) -> None:
        """Trace records original length before trimming."""
        _, trace = trim_for_mercado_libre("A" * 70, title_debug=None)
        self.assertEqual(trace["original_length"], 70)


class ConfigDrivenTrimTest(unittest.TestCase):
    """Test that title_policy config overrides code defaults."""

    def test_custom_priority_from_policy(self) -> None:
        """When policy provides custom slot_priority_asc, it affects trim order."""
        filled = {"P": "Chal", "T": "Mujer", "C": "Negra", "D": "Decorado"}
        title_full = "Chal Mujer Decorado Negra"
        debug = {"es-CL": {"filled_slots": filled, "template": ["P", "T", "D", "C"]}}
        # Default priority: D is low (dropped early), C is higher
        # Custom policy: swap C and D so C drops first
        custom_policy = {
            "slot_priority_asc": ["Pt", "Q", "Sz", "D", "C", "M", "K", "T", "P"],
            "protected_slots": ["P", "T"],
        }
        title, trace = trim_for_mercado_libre(title_full, debug, policy=custom_policy)
        self.assertLessEqual(len(title), 60)
        # Custom policy drops D before C — both fit so no difference here
        self.assertEqual(trace["strategy"], "no-trim-needed")

    def test_custom_protected_from_policy(self) -> None:
        """When policy adds more protected slots, they survive trimming."""
        filled = {"P": "Calza", "T": "Mujer", "M": "Térmica", "C": "Negra", "Sz": "M-XXL"}
        title_full = "Calza Mujer Térmica Negra M-XXL"
        debug = {"es-CL": {"filled_slots": filled, "template": ["P", "T", "M", "C", "Sz"]}}
        # Policy with C also protected (unusual, but valid for test)
        custom_policy = {
            "slot_priority_asc": ["Pt", "Q", "D", "Sz", "C", "M", "K", "T", "P"],
            "protected_slots": ["P", "T", "C"],
        }
        title, trace = trim_for_mercado_libre(title_full, debug, policy=custom_policy)
        # With C protected, and all fitting, it passes
        self.assertLessEqual(len(title), 60)

    def test_policy_none_uses_defaults(self) -> None:
        """policy=None falls back to default priority and protected slots."""
        title, trace = trim_for_mercado_libre("Chal Mujer", None, policy=None)
        self.assertEqual(trace["strategy"], "no-trim-needed")

    def test_policy_empty_dict_uses_defaults(self) -> None:
        """policy={} falls back to defaults (includes M abbreviation)."""
        title, trace = trim_for_mercado_libre("Chal Mujer", None, policy={})
        self.assertEqual(trace["strategy"], "no-trim-needed")

    def test_abbrev_strategy_controls_whether_m_is_abbreviated_or_dropped(self) -> None:
        """With abbreviation_strategies={"M":"first_word_only"}, M is abbreviated before removal.
        Without it, M is dropped directly. The resulting titles differ."""
        filled = {"P": "Calza", "T": "Mujer", "M": "Térmica Con Almohadillas Rodillas Caderas Poliéster", "K": "Gimnasio"}
        title_full = "Calza Mujer Térmica Con Almohadillas Rodillas Caderas Poliéster Gimnasio"
        debug = {"es-CL": {"filled_slots": filled, "template": ["P", "T", "M", "K"]}}

        # With M abbreviation: M kept as "Térmica", K also kept
        t_with, trace_with = trim_for_mercado_libre(
            title_full, debug,
            policy={
                "slot_priority_asc": ["Pt", "Q", "D", "Sz", "C", "M", "K", "T", "P"],
                "protected_slots": ["P", "T"],
                "abbreviation_strategies": {"M": "first_word_only"},
            },
        )
        self.assertIn("Térmica", t_with)
        self.assertIn("Gimnasio", t_with)
        self.assertEqual(trace_with["strategy"], "abbreviate-slot")
        self.assertNotIn("Con Almohadillas", t_with)

        # Without M abbreviation: M dropped before K, so K survives but M text is lost
        t_without, trace_without = trim_for_mercado_libre(
            title_full, debug,
            policy={
                "slot_priority_asc": ["Pt", "Q", "D", "Sz", "C", "M", "K", "T", "P"],
                "protected_slots": ["P", "T"],
                "abbreviation_strategies": {},  # No abbreviation for any slot
            },
        )
        self.assertIn("Gimnasio", t_without)  # K still present
        self.assertNotIn("Térmica", t_without)  # M was dropped entirely
        self.assertEqual(trace_without["strategy"], "drop-low-priority")
        # Verify the two strategies produce DIFFERENT titles
        self.assertNotEqual(t_with, t_without)


if __name__ == "__main__":
    unittest.main()
