from __future__ import annotations

import unittest
from unittest.mock import patch, MagicMock

from runtime.local_model_policy import (
    LoadedModel,
    preflight_check,
    list_loaded_models,
    ModelPreflightError,
)
from runtime.model_capabilities import (
    supports_vision,
    infer_supports_vision,
    canonicalize_model_id,
    infer_model_family,
    build_model_descriptor,
)


class TestListLoadedModels(unittest.TestCase):
    """list_loaded_models — LM Studio API integration."""

    @patch("urllib.request.urlopen")
    def test_parses_model_list(self, mock_urlopen: MagicMock) -> None:
        mock_response = MagicMock()
        mock_response.read.return_value = b'{"data": [{"id": "gemma-4-4b"}, {"id": "qwen3-vl-4b-instruct", "capabilities": {"vision": true}}]}'
        mock_urlopen.return_value.__enter__.return_value = mock_response

        models = list_loaded_models("http://127.0.0.1:1234")
        self.assertEqual(len(models), 2)
        self.assertEqual(models[0].model_id, "gemma-4-4b")
        self.assertFalse(models[0].supports_vision)
        self.assertTrue(models[1].supports_vision)

    @patch("urllib.request.urlopen")
    def test_empty_models_list_raises(self, mock_urlopen: MagicMock) -> None:
        mock_response = MagicMock()
        mock_response.read.return_value = b'{"data": []}'
        mock_urlopen.return_value.__enter__.return_value = mock_response

        with self.assertRaises(ModelPreflightError):
            list_loaded_models("http://127.0.0.1:1234")

    @patch("urllib.request.urlopen")
    def test_connection_error_raises(self, mock_urlopen: MagicMock) -> None:
        import urllib.error
        mock_urlopen.side_effect = urllib.error.URLError("connection refused")

        with self.assertRaises(ModelPreflightError):
            list_loaded_models("http://127.0.0.1:9999")


class TestPreflightCheck(unittest.TestCase):
    """preflight_check integration tests."""

    @patch("runtime.local_model_policy.list_loaded_models")
    def test_preflight_with_loaded_models(self, mock_list: MagicMock) -> None:
        mock_list.return_value = [
            LoadedModel("gemma-4-4b"),
            LoadedModel("qwen3-vl-4b-instruct"),
        ]
        result = preflight_check(
            base_url="http://127.0.0.1:1234",
            model_overrides={},
            profile_name="local-default",
        )
        self.assertTrue(result["ok"])
        self.assertIn("task_models", result)
        self.assertIn("selection_trace", result)
        self.assertIn("profile", result)

    @patch("runtime.local_model_policy.list_loaded_models")
    def test_preflight_missing_vision_model_fails(self, mock_list: MagicMock) -> None:
        mock_list.return_value = [LoadedModel("gemma-4-4b")]
        with self.assertRaises(ModelPreflightError):
            preflight_check(
                base_url="http://127.0.0.1:1234",
                model_overrides={},
                profile_name="local-default",
            )

    @patch("runtime.local_model_policy.list_loaded_models")
    def test_skip_preflight(self, mock_list: MagicMock) -> None:
        result = preflight_check(
            base_url="http://127.0.0.1:1234",
            model_overrides={
                "text_facts": None,
                "image_facts": None,
                "copy": None,
                "detail": None,
                "polish": None,
            },
            profile_name=None,
            skip_preflight=True,
        )
        self.assertTrue(result["ok"])
        # skip_preflight should not call list_loaded_models
        mock_list.assert_not_called()


class TestModelCapabilities(unittest.TestCase):
    """model_capabilities.supports_vision detection."""

    def test_vision_model_detected(self) -> None:
        self.assertTrue(supports_vision("qwen3-vl-4b-instruct"))
        self.assertTrue(supports_vision("qwen2-vl-7b"))

    def test_text_model_not_vision(self) -> None:
        self.assertFalse(supports_vision("gemma-4-4b"))
        self.assertFalse(supports_vision("mistral-7b"))

    def test_capabilities_dict_overrides(self) -> None:
        self.assertTrue(supports_vision("custom-model", {"vision": True}))
        self.assertFalse(supports_vision("custom-model", {"vision": False}))


if __name__ == "__main__":
    unittest.main()
