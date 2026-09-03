from __future__ import annotations

import unittest

from runtime.llm_client import _clean_json_text


class LLMClientTest(unittest.TestCase):
    def test_clean_json_text_strips_markdown_fence(self) -> None:
        raw = """```json
{
  "a": 1
}
```"""
        cleaned = _clean_json_text(raw)
        self.assertEqual(cleaned, '{\n  "a": 1\n}')


if __name__ == "__main__":
    unittest.main()
