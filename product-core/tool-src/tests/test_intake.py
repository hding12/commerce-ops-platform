from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from core.intake import IntakeError, IntakeRequest, create_intake


class IntakeTest(unittest.TestCase):
    def test_create_intake_writes_expected_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace_state = Path(temp_dir) / "workspace" / "state" / "drafts"
            image_path = Path(temp_dir) / "image.png"
            image_path.write_bytes(b"fake-image")

            request = IntakeRequest(
                product_type="shawl",
                sale_format="unit",
                units_per_pack=1,
                source_language="zh-CN",
                name="女士羊绒披肩",
                description="仿羊绒女士披肩，黑色，均码，适合秋冬。",
                facts={
                    "main_material": "acrylic",
                    "color_or_colors": "black",
                },
                images=[str(image_path)],
            )

            fixed_now = datetime(2026, 5, 6, 10, 30, 0)
            with patch("runtime.draft_store.drafts_root", return_value=workspace_state):
                draft_id, intake_path = create_intake(request, now=fixed_now)

            self.assertTrue(intake_path.exists())
            data = json.loads(intake_path.read_text(encoding="utf-8"))
            self.assertEqual(draft_id, "draft-20260506-103000-shawl")
            self.assertEqual(data["product_type"], "shawl")
            self.assertEqual(data["hard_facts"]["main_material"], "acrylic")
            self.assertEqual(
                data["media_inputs"][0]["source_path"],
                str(image_path.resolve()),
            )

    def test_create_intake_structured_media_persists_absolute_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace_state = Path(temp_dir) / "workspace" / "state" / "drafts"
            image_path = Path(temp_dir) / "image.png"
            image_path.write_bytes(b"fake-image")
            cwd = Path.cwd()

            request = IntakeRequest(
                product_type="shawl",
                sale_format="unit",
                units_per_pack=1,
                source_language="zh-CN",
                name="女士羊绒披肩",
                description="仿羊绒女士披肩，黑色，均码，适合秋冬。",
                facts={
                    "main_material": "acrylic",
                    "color_or_colors": "black",
                },
                images=[],
                media=[{
                    "source_path": "image.png",
                    "variant_key": "black",
                    "sub_role": "hero",
                }],
            )

            fixed_now = datetime(2026, 5, 6, 10, 30, 0)
            os.chdir(temp_dir)
            try:
                with patch("runtime.draft_store.drafts_root", return_value=workspace_state):
                    draft_id, intake_path = create_intake(request, now=fixed_now)
            finally:
                os.chdir(cwd)

            self.assertEqual(draft_id, "draft-20260506-103000-shawl")
            data = json.loads(intake_path.read_text(encoding="utf-8"))
            self.assertEqual(data["media_inputs"][0]["source_path"], str(image_path.resolve()))

    def test_create_intake_persists_structured_media_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace_state = Path(temp_dir) / "workspace" / "state" / "drafts"
            workspace_state.mkdir(parents=True)

            with (
                patch("runtime.draft_store.drafts_root", return_value=workspace_state),
                patch("core.intake.load_product_type", return_value={
                    "required_slots": ["sale_format", "units_per_pack", "images", "target_gender",
                                       "main_material", "color_or_colors", "raw_user_description"],
                    "optional_slots": [],
                }),
                patch("core.intake.canonicalize_media_source_path", return_value=Path("/abs/image.png")),
            ):
                request = IntakeRequest(
                    product_type="boys_briefs",
                    sale_format="unit",
                    units_per_pack=1,
                    source_language="zh-CN",
                    name="test",
                    description="desc",
                    facts={"main_material": "cotton", "color_or_colors": "azul", "target_gender": "boys"},
                    images=[],
                    media=[{
                        "source_path": "image.png",
                        "asset_scope": "color",
                        "style_key": "style-1",
                        "style_code": "8137",
                        "style_label": "Style 8137",
                        "color_key": "azul",
                        "color_label": "Azul",
                        "role": "hero",
                        "sort_order": 1,
                    }],
                )
                _, path = create_intake(request)
                data = json.loads(path.read_text())
                mi = data["media_inputs"][0]
                self.assertEqual(mi["asset_scope"], "color")
                self.assertEqual(mi["style_code"], "8137")
                self.assertEqual(mi["color_key"], "azul")

    def test_create_intake_rejects_multi_axis_flat_images(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace_state = Path(temp_dir) / "workspace" / "state" / "drafts"
            workspace_state.mkdir(parents=True)

            with (
                patch("runtime.draft_store.drafts_root", return_value=workspace_state),
                patch("core.intake.load_product_type", return_value={
                    "required_slots": ["sale_format", "units_per_pack", "images", "target_gender",
                                       "main_material", "color_or_colors", "raw_user_description"],
                    "optional_slots": [],
                }),
            ):
                request = IntakeRequest(
                    product_type="boys_briefs",
                    sale_format="unit",
                    units_per_pack=1,
                    source_language="zh-CN",
                    name="test",
                    description="desc",
                    facts={"color_or_colors": ["azul", "rojo"]},
                    images=["a.png", "b.png"],
                )
                with self.assertRaises(IntakeError):
                    create_intake(request)

    def test_create_intake_rejects_flat_images_for_multi_style_product_type(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace_state = Path(temp_dir) / "workspace" / "state" / "drafts"
            workspace_state.mkdir(parents=True)

            with (
                patch("runtime.draft_store.drafts_root", return_value=workspace_state),
                patch("core.intake.load_product_type", return_value={
                    "required_slots": ["sale_format", "units_per_pack", "images", "target_gender",
                                       "main_material", "color_or_colors", "raw_user_description"],
                    "optional_slots": [],
                }),
            ):
                request = IntakeRequest(
                    product_type="boys_briefs",
                    sale_format="unit",
                    units_per_pack=1,
                    source_language="zh-CN",
                    name="test",
                    description="desc",
                    facts={"target_gender": "boys", "main_material": "cotton", "color_or_colors": "azul"},
                    images=["a.png"],
                )
                with self.assertRaises(IntakeError):
                    create_intake(request)

    def test_create_intake_structured_role_normalized_to_sub_role(self) -> None:
        """Structured manifest with role instead of sub_role is normalized."""
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace_state = Path(temp_dir) / "workspace" / "state" / "drafts"
            workspace_state.mkdir(parents=True)

            with (
                patch("runtime.draft_store.drafts_root", return_value=workspace_state),
                patch("core.intake.load_product_type", return_value={
                    "required_slots": ["sale_format", "units_per_pack", "images", "target_gender",
                                       "main_material", "color_or_colors", "raw_user_description"],
                    "optional_slots": [],
                }),
                patch("core.intake.canonicalize_media_source_path", return_value=Path("/abs/img.png")),
            ):
                request = IntakeRequest(
                    product_type="shawl",
                    sale_format="unit",
                    units_per_pack=1,
                    source_language="zh-CN",
                    name="test",
                    description="desc",
                    facts={"main_material": "cotton", "color_or_colors": "black", "target_gender": "women"},
                    images=[],
                    media=[
                        {"source_path": "a.png", "role": "detail", "asset_scope": "listing"},
                        {"source_path": "b.png", "role": "hero", "asset_scope": "listing"},
                    ],
                )
                _, path = create_intake(request)
                data = json.loads(path.read_text())
                mi = data["media_inputs"]
                # Item with role=detail → sub_role="detail"
                self.assertEqual(mi[0]["sub_role"], "detail")
                # Item with role=hero → sub_role="hero" (not overwritten by first-item hero fallback)
                self.assertEqual(mi[1]["sub_role"], "hero")

    def test_leggings_missing_brand_raises_intake_error(self) -> None:
        """Leggings intake without brand in facts must raise IntakeError."""
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace_state = Path(temp_dir) / "workspace" / "state" / "drafts"
            workspace_state.mkdir(parents=True)

            with (
                patch("runtime.draft_store.drafts_root", return_value=workspace_state),
                patch("core.intake.load_product_type", return_value={
                    "required_slots": ["sale_format", "units_per_pack", "images", "target_gender",
                                       "main_material", "color_or_colors", "raw_user_description",
                                       "brand", "model"],
                    "optional_slots": [],
                }),
                patch("core.intake.canonicalize_media_source_path", return_value=Path("/abs/img.png")),
            ):
                request = IntakeRequest(
                    product_type="leggings",
                    sale_format="unit",
                    units_per_pack=1,
                    source_language="zh-CN",
                    name="test",
                    description="desc",
                    facts={
                        "target_gender": "women",
                        "main_material": "cotton",
                        "color_or_colors": "black",
                        # NO brand, NO model
                    },
                    images=[],
                    media=[{"source_path": "img.png", "variant_key": "black", "sub_role": "hero"}],
                )
                with self.assertRaises(IntakeError) as ctx:
                    create_intake(request)
                msg = str(ctx.exception)
                self.assertIn("brand", msg)
                self.assertIn("model", msg)


if __name__ == "__main__":
    unittest.main()
