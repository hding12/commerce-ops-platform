"""Tests for review.py field_policies — strict vs reference unmapped handling."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.review import build_review


def _make_inference(field_suggestions: dict) -> dict:
    return {
        "draft_id": "test-draft",
        "field_suggestions": field_suggestions,
        "localized_text_suggestions": {
            "title": {"zh-CN": "测试", "es-CL": "Test"},
            "short_description": {"zh-CN": "描述", "es-CL": "Desc"},
        },
    }


def _make_intake(product_type: str = "leggings") -> dict:
    return {
        "product_type": product_type,
        "sale_format": "unit",
        "units_per_pack": 1,
        "source_language": "zh-CN",
        "input_text": {"name": "测试", "user_description": ""},
        "hard_facts": {},
        "media_inputs": [],
    }


def _make_field(status: str, raw_value: str = "val") -> dict:
    return {
        "value": raw_value,
        "source": "llm-text",
        "confidence": None,
        "field_name": "f",
        "raw_value": raw_value,
        "normalized_code": None if status == "unmapped" else raw_value,
        "normalization_status": status,
    }


def _load_config(product_type: str = "leggings") -> dict:
    base = Path(__file__).resolve().parents[1] / "src" / "runtime" / "product_types"
    path = base / f"{product_type}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _run_review(inference: dict, config: dict, intake: dict | None = None):
    """Helper: run build_review with mocked dependencies."""
    if intake is None:
        intake = _make_intake()
    tmp = tempfile.NamedTemporaryFile(suffix=".json", delete=False, mode="w")
    tmp.write("{}")
    tmp.close()
    tmp_path = Path(tmp.name)
    with (
        patch("core.review._read_inference", return_value=inference),
        patch("core.review.read_intake", return_value=intake),
        patch("core.review.load_product_type", return_value=config),
        patch("core.review.review_path", return_value=tmp_path),
    ):
        try:
            review, _ = build_review("test-draft")
        finally:
            tmp_path.unlink(missing_ok=True)
    return review


class TestStrictFieldBlocks(unittest.TestCase):
    """strict 字段 unmapped → 阻塞。"""

    def test_strict_unmapped_blocks(self):
        config = {**_load_config(), "field_policies": {"sale_format": {"mode": "strict"}}}
        inf = _make_inference({"sale_format": _make_field("unmapped")})
        review = _run_review(inf, config)
        self.assertIn("sale_format", review["blocking_missing_fields"])
        self.assertFalse(review["review_summary"]["is_ready_for_approval"])

    def test_strict_mapped_not_blocking(self):
        config = {**_load_config(), "field_policies": {"sale_format": {"mode": "strict"}}}
        inf = _make_inference({"sale_format": _make_field("mapped", "unit")})
        review = _run_review(inf, config)
        self.assertNotIn("sale_format", review["blocking_missing_fields"])
        self.assertTrue(review["review_summary"]["is_ready_for_approval"])

    def test_multiple_strict_all_block(self):
        config = {**_load_config(), "field_policies": {
            "sale_format": {"mode": "strict"}, "target_gender": {"mode": "strict"},
        }}
        inf = _make_inference({
            "sale_format": _make_field("unmapped"),
            "target_gender": _make_field("unmapped"),
        })
        review = _run_review(inf, config)
        self.assertEqual(len(review["blocking_missing_fields"]), 2)


class TestReferenceFieldNotBlock(unittest.TestCase):
    """reference 字段 unmapped → 不阻塞，auto-passthrough。"""

    def test_reference_unmapped_not_blocking(self):
        config = {**_load_config(), "field_policies": {"main_material": {"mode": "reference"}}}
        inf = _make_inference({"main_material": _make_field("unmapped", "microfiber")})
        review = _run_review(inf, config)
        self.assertNotIn("main_material", review["blocking_missing_fields"])
        self.assertTrue(review["review_summary"]["is_ready_for_approval"])

    def test_reference_auto_passthrough(self):
        config = {**_load_config(), "field_policies": {"main_material": {"mode": "reference"}}}
        inf = _make_inference({"main_material": _make_field("unmapped", "microfiber")})
        review = _run_review(inf, config)
        self.assertIn("main_material", review["normalized_passed"])
        np = review["normalized_passed"]["main_material"]
        self.assertEqual(np["normalized_code"], "microfiber")
        self.assertEqual(np["normalization_status"], "passthrough")

    def test_reference_in_needs_review(self):
        config = {**_load_config(), "field_policies": {"main_material": {"mode": "reference"}}}
        inf = _make_inference({"main_material": _make_field("unmapped", "microfiber")})
        review = _run_review(inf, config)
        self.assertIn("main_material", review["needs_review"])


class TestMixedBlocking(unittest.TestCase):
    """混合：strict 阻塞，reference 通过。"""

    def test_only_strict_blocks(self):
        config = {**_load_config(), "field_policies": {
            "sale_format": {"mode": "strict"}, "main_material": {"mode": "reference"},
        }}
        inf = _make_inference({
            "sale_format": _make_field("unmapped", "x"),
            "main_material": _make_field("unmapped", "microfiber"),
        })
        review = _run_review(inf, config)
        self.assertIn("sale_format", review["blocking_missing_fields"])
        self.assertNotIn("main_material", review["blocking_missing_fields"])
        self.assertEqual(len(review["blocking_missing_fields"]), 1)


class TestNoPolicies(unittest.TestCase):
    """无 field_policies → 所有 unmapped 默认 reference，不阻塞。"""

    def test_no_policies_allows_all(self):
        config = _load_config()
        if "field_policies" in config:
            del config["field_policies"]
        inf = _make_inference({"main_material": _make_field("unmapped", "microfiber")})
        review = _run_review(inf, config)
        self.assertEqual(len(review["blocking_missing_fields"]), 0)
        self.assertTrue(review["review_summary"]["is_ready_for_approval"])


class TestPartialPolicies(unittest.TestCase):
    """部分字段在 policies 中，其他默认 reference。"""

    def test_unspecified_default_reference(self):
        config = {**_load_config(), "field_policies": {"sale_format": {"mode": "strict"}}}
        inf = _make_inference({
            "sale_format": _make_field("mapped", "unit"),
            "main_material": _make_field("unmapped", "leather"),
        })
        review = _run_review(inf, config)
        self.assertNotIn("main_material", review["blocking_missing_fields"])


class TestRawValueFallback(unittest.TestCase):
    """raw_value 为 None 时用 value 字段。"""

    def test_raw_value_none(self):
        payload = {
            "value": "microfiber", "source": "llm-text", "confidence": None,
            "field_name": "main_material", "raw_value": None,
            "normalized_code": None, "normalization_status": "unmapped",
        }
        config = {**_load_config(), "field_policies": {"main_material": {"mode": "reference"}}}
        inf = _make_inference({"main_material": payload})
        review = _run_review(inf, config)
        np = review["normalized_passed"]["main_material"]
        self.assertEqual(np["normalized_code"], "microfiber")


class TestAllMapped(unittest.TestCase):
    """所有字段已映射 → 0 阻塞。"""

    def test_all_mapped_no_blocking(self):
        config = {**_load_config(), "field_policies": {"sale_format": {"mode": "strict"}}}
        inf = _make_inference({
            "sale_format": _make_field("mapped", "unit"),
            "main_material": _make_field("mapped", "spandex"),
        })
        review = _run_review(inf, config)
        self.assertEqual(len(review["blocking_missing_fields"]), 0)
        self.assertTrue(review["review_summary"]["is_ready_for_approval"])


class TestAlfombrasConfig(unittest.TestCase):
    """使用 alfombras 配置（含 pattern reference）。"""

    def test_alfombras_pattern_reference(self):
        config = _load_config("alfombras")
        inf = _make_inference({
            "pattern": _make_field("unmapped", "custom design"),
            "sale_format": _make_field("mapped", "unit"),
        })
        review = _run_review(inf, config)
        self.assertNotIn("pattern", review["blocking_missing_fields"])
        self.assertIn("pattern", review["normalized_passed"])


if __name__ == "__main__":
    unittest.main()
