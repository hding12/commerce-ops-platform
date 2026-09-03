from __future__ import annotations

import unittest
from unittest.mock import patch

from runtime.local_model_policy import (
    LoadedModel,
    _find_first_loaded,
    resolve_task_models,
    load_profile,
    list_profiles,
)


class TestLoadedModel(unittest.TestCase):
    """LoadedModel vision detection with canonical state."""

    def test_vision_model_detected_by_id(self) -> None:
        m = LoadedModel("qwen3-vl-4b-instruct")
        self.assertTrue(m.supports_vision)
        self.assertEqual(m.canonical_id, "qwen3-vl-4b-instruct")
        self.assertEqual(m.family, "qwen3-vl")

    def test_text_model_not_vision(self) -> None:
        m = LoadedModel("gemma-4-4b")
        self.assertFalse(m.supports_vision)
        self.assertEqual(m.canonical_id, "gemma-4-4b")
        self.assertEqual(m.family, "gemma-4")

    def test_vision_model_detected_by_capabilities(self) -> None:
        m = LoadedModel("custom-model", {"vision": True})
        self.assertTrue(m.supports_vision)
        self.assertEqual(m.detection_source, "capabilities")

    def test_vision_with_provider_prefix(self) -> None:
        m = LoadedModel("zai-org/glm-4.6v-flash")
        self.assertTrue(m.supports_vision)
        self.assertEqual(m.canonical_id, "glm-4.6v-flash")
        self.assertEqual(m.family, "glm-4.6v")
        self.assertEqual(m.provider_prefix, "zai-org/")


class TestFindFirstLoaded(unittest.TestCase):
    """_find_first_loaded with hierarchical matching."""

    def test_first_candidate_selected_by_raw_exact(self) -> None:
        loaded = [LoadedModel("gemma-4-2b"), LoadedModel("qwen3-vl-4b-instruct")]
        result, mode = _find_first_loaded(
            ["gemma-4-4b", "gemma-4-2b", "qwen3-vl-4b-instruct"],
            loaded,
        )
        self.assertEqual(result, "gemma-4-2b")
        # gemma-4-4b matches gemma-4-2b via family (both are gemma-4)
        self.assertIn(mode, ("family", "raw-exact"))

    def test_canonical_match(self) -> None:
        """google/gemma-4-e2b matches profile candidate 'gemma-4-4b' via canonical? No — family, not canonical exact."""
        loaded = [LoadedModel("google/gemma-4-e2b")]
        result, mode = _find_first_loaded(
            ["gemma-4-4b"],
            loaded,
        )
        # gemma-4-4b != gemma-4-e2b at raw-exact or canonical-exact level
        # but they share family gemma-4
        self.assertIsNotNone(result)
        self.assertIn(mode, ("family", "prefix"))

    def test_none_when_no_match(self) -> None:
        loaded = [LoadedModel("qwen3-vl-4b-instruct")]
        result, mode = _find_first_loaded(
            ["gemma-4-4b"], loaded,
        )
        self.assertIsNone(result)

    def test_vision_required_excludes_non_vision(self) -> None:
        loaded = [LoadedModel("gemma-4-4b"), LoadedModel("qwen3-vl-4b-instruct")]
        result, mode = _find_first_loaded(
            ["gemma-4-4b", "qwen3-vl-4b-instruct"],
            loaded,
            vision_required=True,
        )
        self.assertEqual(result, "qwen3-vl-4b-instruct")


class TestResolveTaskModels(unittest.TestCase):
    """resolve_task_models integration."""

    def test_explicit_override_wins(self) -> None:
        loaded = [LoadedModel("gemma-4-4b"), LoadedModel("qwen3-vl-4b-instruct")]
        task_models, trace = resolve_task_models(
            {"text_facts": "gemma-4-4b", "image_facts": "qwen3-vl-4b-instruct",
             "copy": None, "detail": None, "polish": None},
            loaded,
            load_profile("local-default"),
        )
        self.assertEqual(task_models["text_facts"], "gemma-4-4b")
        self.assertEqual(task_models["image_facts"], "qwen3-vl-4b-instruct")

    def test_explicit_unloaded_raises(self) -> None:
        loaded = [LoadedModel("gemma-4-2b")]
        with self.assertRaises(Exception):
            resolve_task_models(
                {"text_facts": "gemma-4-4b", "image_facts": None,
                 "copy": None, "detail": None, "polish": None},
                loaded,
                load_profile("local-default"),
            )


class TestLoadProfile(unittest.TestCase):
    """Profile loading and structure."""

    def test_local_default_loads(self) -> None:
        profile = load_profile("local-default")
        self.assertEqual(profile["profile"], "local-default")
        self.assertIn("text_facts_model_candidates", profile)
        self.assertIn("image_facts_model_candidates", profile)
        self.assertIn("copy_model_candidates", profile)
        self.assertIn("detail_model_candidates", profile)
        self.assertIn("polish_model_candidates", profile)
        self.assertIn("task_timeouts_seconds", profile)

    def test_local_fast_has_shorter_timeouts(self) -> None:
        default = load_profile("local-default")
        fast = load_profile("local-fast")
        for task in ("text", "copy", "polish"):
            self.assertLess(fast["task_timeouts_seconds"][task],
                           default["task_timeouts_seconds"][task])

    def test_local_quality_has_longest_timeouts(self) -> None:
        default = load_profile("local-default")
        quality = load_profile("local-quality")
        for task in ("text", "image", "copy", "detail", "polish"):
            self.assertGreaterEqual(
                quality["task_timeouts_seconds"][task],
                default["task_timeouts_seconds"][task],
            )

    def test_unknown_profile_raises(self) -> None:
        with self.assertRaises(Exception):
            load_profile("nonexistent")

    def test_list_profiles(self) -> None:
        profiles = list_profiles()
        names = {p["profile"] for p in profiles}
        self.assertIn("local-default", names)
        self.assertIn("local-fast", names)
        self.assertIn("local-quality", names)


if __name__ == "__main__":
    unittest.main()
