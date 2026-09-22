"""空详情图时素材库选择器的行为回归。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest


JS_PATH = Path(__file__).resolve().parents[1] / "src/commerce_ops/web/static/js/media.js"


def test_empty_detail_exposes_gallery_choices_and_opens_picker(tmp_path: Path) -> None:
    """空详情图仍应暴露非重复素材，并默认展开选择器。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不可用")
    sha = "01" + "0" * 62
    other = "02" + "0" * 62
    copy = tmp_path / "media.mjs"
    copy.write_bytes(JS_PATH.read_bytes())
    driver = tmp_path / "driver.mjs"
    driver.write_text(
        """
import * as m from "./media.mjs";
const sha = "01" + "0".repeat(62);
const other = "02" + "0".repeat(62);
const variant = { shas: [] };
const choices = m.detailGalleryChoices([
  { sha256: sha, basename: "first.png" },
  { sha256: other, basename: "second.png" },
  { sha256: "bad", basename: "invalid.png" },
], variant);
const duplicateChoices = m.detailGalleryChoices([
  { sha256: sha, basename: "first.png" },
  { sha256: other, basename: "second.png" },
], { shas: [sha] });
console.log(JSON.stringify({
  shas: choices.map((item) => item.sha256),
  open: m.detailGalleryPickerOpen(variant),
  duplicateShas: duplicateChoices.map((item) => item.sha256),
  nonEmptyOpen: m.detailGalleryPickerOpen({ shas: [sha] }),
}));
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [node, str(driver)], capture_output=True, text=True, encoding="utf-8", timeout=30
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "shas": [sha, other],
        "open": True,
        "duplicateShas": [other],
        "nonEmptyOpen": False,
    }
