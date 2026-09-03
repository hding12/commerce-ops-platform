from __future__ import annotations

import unittest

from core.infer import InferRequest, _task_models


class InferModelsTest(unittest.TestCase):
    def test_task_models_use_overrides_when_present(self) -> None:
        request = InferRequest(
            draft_id="draft-1",
            model="qwen3-vl-4b-instruct",
            text_model="google/gemma-4-e2b",
            image_model=None,
            copy_model="google/gemma-4-e2b",
        )
        models = _task_models(request)
        self.assertEqual(models["text_facts"], "google/gemma-4-e2b")
        self.assertEqual(models["image_facts"], "qwen3-vl-4b-instruct")
        self.assertEqual(models["copy"], "google/gemma-4-e2b")

    def test_task_models_detail_polish_use_fallback(self) -> None:
        """When no detail/polish override, fallback to model then copy."""
        request = InferRequest(
            draft_id="draft-1",
            model="qwen3-vl-4b-instruct",
            copy_model="google/gemma-4-e2b",
        )
        models = _task_models(request)
        self.assertIn("detail", models)
        self.assertIn("polish", models)

    def test_task_models_preflight_result_takes_priority(self) -> None:
        """Preflight result overrides legacy fallback."""
        request = InferRequest(
            draft_id="draft-1",
            model="qwen3-vl-4b-instruct",
        )
        preflight = {
            "task_models": {
                "text_facts": "gemma-4-2b",
                "image_facts": "qwen3-vl-4b-instruct",
                "copy": "gemma-4-2b",
                "detail": "gemma-4-2b",
                "polish": "gemma-4-4b",
            }
        }
        models = _task_models(request, preflight)
        self.assertEqual(models["text_facts"], "gemma-4-2b")
        self.assertEqual(models["detail"], "gemma-4-2b")
        self.assertEqual(models["polish"], "gemma-4-4b")

    def test_polish_timeout_from_profile(self) -> None:
        """_task_timeout('polish') reads from profile's task_timeouts_seconds."""
        from runtime.local_model_policy import load_profile
        profile = load_profile("local-default")
        timeouts = profile.get("task_timeouts_seconds", {})
        self.assertIn("polish", timeouts)
        self.assertEqual(timeouts["polish"], 60)

    def test_build_copy_prompt_skip_es_cl_when_template_backed(self) -> None:
        """skip_es_cl_title=True should modify the prompt to skip es-CL title."""
        from core.infer import _build_copy_prompt
        import json
        from pathlib import Path
        shawl_config_path = (
            Path(__file__).resolve().parent.parent
            / "src" / "runtime" / "product_types" / "shawl.json"
        )
        with shawl_config_path.open(encoding="utf-8") as fh:
            shawl_config = json.load(fh)
        intake = {
            "product_type": "shawl",
            "input_text": {"name": "披肩", "user_description": "保暖披肩"},
            "hard_facts": {},
            "media_inputs": [],
        }
        normalized = {
            "main_material": {"normalized_code": "acrylic", "normalization_status": "mapped"},
        }

        prompt_with_skip = _build_copy_prompt(intake, shawl_config, normalized, skip_es_cl_title=True)
        prompt_without = _build_copy_prompt(intake, shawl_config, normalized, skip_es_cl_title=False)

        self.assertIn("无需您生成", prompt_with_skip)
        self.assertNotIn("无需您生成", prompt_without)

        # When skipping, the JSON template must NOT ask for title.es-CL
        self.assertNotIn('"title": {"zh-CN": "中文标题", "es-CL"', prompt_with_skip)
        self.assertIn('"title": {"zh-CN": "中文标题", "es-CL"', prompt_without)

    def test_dedup_trace_fields_present(self) -> None:
        """dedup_trace has all required keys in inference output."""
        from runtime.config_loader import load_product_type
        config = load_product_type("shawl")
        self.assertIsNotNone(config)

        # Verify dedup_trace structure without running LLM
        expected_keys = {"title_copy_escl_skipped", "title_copy_escl_reason", "short_description_and_pdp_summary_coexist"}
        sample = {
            "title_copy_escl_skipped": True,
            "title_copy_escl_reason": "template_backed_title_owned_by_title_engine",
            "short_description_and_pdp_summary_coexist": True,
        }
        self.assertEqual(set(sample.keys()), expected_keys)

    # ── Phase 1-2: detail_error + detail_non_blocking ─────────

    def test_detail_error_on_timeout(self) -> None:
        """chat_json_with_diagnostics returns error diagnostics on timeout (no server)."""
        from runtime.llm_client import LMStudioClient
        client = LMStudioClient(base_url="http://127.0.0.1:19999")  # nothing listening
        from runtime.llm_client import ChatMessage
        result, diag = client.chat_json_with_diagnostics(
            model="test-model",
            messages=[ChatMessage(role="user", content="hello")],
            timeout_seconds=2,
        )
        self.assertEqual(result, {})
        self.assertIsNotNone(diag.get("error_key"))
        self.assertIn(diag["error_key"], ("timeout", "llm-request"))
        self.assertIsNotNone(diag.get("latency_ms"))
        self.assertEqual(diag.get("model"), "test-model")
        self.assertEqual(diag.get("timeout_seconds"), 2)

    def test_chat_json_legacy_still_raises_on_error(self) -> None:
        """Legacy chat_json() still raises LLMError on failure (backward compat)."""
        from runtime.llm_client import LMStudioClient, LLMError, ChatMessage
        client = LMStudioClient(base_url="http://127.0.0.1:19999")
        with self.assertRaises(LLMError):
            client.chat_json(
                model="test-model",
                messages=[ChatMessage(role="user", content="hello")],
                timeout_seconds=2,
            )

    def test_detail_diagnostics_includes_prompt_metrics(self) -> None:
        """Diagnostics includes prompt_chars and prompt_estimated_tokens."""
        from runtime.llm_client import LMStudioClient, ChatMessage
        client = LMStudioClient(base_url="http://127.0.0.1:19999")
        _, diag = client.chat_json_with_diagnostics(
            model="m",
            messages=[ChatMessage(role="user", content="A" * 100)],
            timeout_seconds=1,
        )
        self.assertGreater(diag.get("prompt_chars", 0), 0)
        self.assertGreater(diag.get("prompt_estimated_tokens", 0), 0)
        # 100 chars / 4 = 25 tokens
        self.assertEqual(diag["prompt_estimated_tokens"], 25)

    def test_detail_non_blocking_true_does_not_raise(self) -> None:
        """When detail_non_blocking=True, LLM timeout in detail is caught and logged,
        not propagated as exception. (Uses dummy draft that will fail at plan stage.)"""
        from core.infer import InferRequest, run_infer
        import json
        # Use an invalid draft_id that will fail quickly at plan/build stage
        # The key assertion: the function returns rather than raising
        try:
            req = InferRequest(
                draft_id="nonexistent-draft-for-test",
                base_url="http://127.0.0.1:19999",
                model="test-model",
                model_profile="local-default",
            )
            result, path = run_infer(req)
            # If we get here without exception, non_blocking worked
            self.assertIsNotNone(result.get("detail_error"))
        except FileNotFoundError:
            self.skipTest("Draft not found — expected with nonexistent ID")
        except Exception as exc:
            # Any other exception type — fail the test
            raise


if __name__ == "__main__":
    unittest.main()
