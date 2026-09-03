"""Regression tests for scope-driven style grouping.

Style mapping is now mode-dependent (see _detect_style_mapping_mode):

``product_style`` mode (default):
  - One product → one style.
  - All image-bearing groups under one product share the same style.
  - Triggered when: root name is ``style-*``, OR groups are NOT all ``style-*``.

``group_style`` mode:
  - Each image-bearing group → its own style.
  - Triggered when: root name is NOT ``style-*`` AND ALL image-bearing groups
    are ``style-*`` (i.e. sibling style directories in a batch container).

Coverage includes:
  - product_style: single style + arbitrary group names (color groups)
  - group_style: batch root + multiple style siblings
  - group_style: same color across different groups → separate styles
  - Compatibility: existing degenerate and doc-only scenarios
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest  # for MonkeyPatch

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent

sys.path.insert(0, str(PROJECT))

import llm_client
from ingest_pipeline import (
    _build_scope_bindings,
    _build_group_style_map,
    _expected_style_leaf_counts,
    classify_and_name,
)
from raw_ingest import scan_scopes


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")


def _mk_img(path: Path) -> None:
    _touch(path)


def _mk_region_file(path: Path) -> None:
    _touch(path)


def _single_region() -> list[dict]:
    return [{"file": "region-0.png", "width": 100, "height": 100}]


def _split_entry(
    source_image: Path,
    region_dir: Path,
    scope_meta: dict[str, str],
) -> dict:
    _mk_region_file(region_dir / "region-0.png")
    return {
        "source": str(source_image),
        "region_count": 1,
        "regions": _single_region(),
        "region_dir": str(region_dir),
        **scope_meta,
    }


def test_scope_bindings_support_unnamed_dirs(tmp_path: Path) -> None:
    """Arbitrary raw group/leaf names are captured without renaming."""
    img = tmp_path / "未命名文件夹" / "未命名文件夹 2" / "img.png"
    _mk_img(img)

    scopes = scan_scopes(tmp_path)
    bindings = _build_scope_bindings(scopes)

    bound = bindings[str(img.resolve())]
    assert bound["raw_group_name"] == "未命名文件夹"
    assert bound["raw_leaf_name"] == "未命名文件夹 2"

    group_to_style = _build_group_style_map(scopes)
    assert list(group_to_style.values()) == ["style-1"]


def test_classify_uses_raw_group_not_grandparent(monkeypatch, tmp_path: Path) -> None:
    """Deep leaf images map to the outer group's style, not the grandparent dir."""
    img = tmp_path / "groupA" / "level1" / "level2" / "img.png"
    _mk_img(img)

    scopes = scan_scopes(tmp_path)
    bindings = _build_scope_bindings(scopes)
    group_to_style = _build_group_style_map(scopes)

    monkeypatch.setattr(llm_client, "identify_color", lambda _p: "Azul")
    monkeypatch.setattr(llm_client, "describe_pattern", lambda _p: "Liso")

    split_data = {
        str(img): [
            _split_entry(
                source_image=img,
                region_dir=tmp_path / "tmp" / "level2",
                scope_meta=bindings[str(img.resolve())],
            )
        ]
    }

    result = classify_and_name(split_data, group_to_style=group_to_style)
    assert list(result.keys()) == ["style-1"]
    item = result["style-1"][0]
    assert item["raw_group_name"] == "groupA"
    assert item["raw_leaf_name"] == "level2"
    assert item["raw_group_path"] == str((tmp_path / "groupA").resolve())


def test_mixed_group_names_all_merge_to_product_style(monkeypatch, tmp_path: Path) -> None:
    """All groups under one product merge to a single product-level style.

    Before: group → style, 3 groups → 3 styles (BUG).
    After:  product → style, 3 groups → 1 style.
    Also verifies that when the product name is a style-* name it is
    reused directly.
    """
    # Product root named "style-1"
    p = tmp_path / "style-1"
    p.mkdir()
    img_52006 = p / "52006" / "leafA" / "a.png"
    img_9 = p / "style-9" / "leafB" / "b.png"
    img_unnamed = p / "未命名文件夹" / "leafC" / "c.png"
    for img in (img_52006, img_9, img_unnamed):
        _mk_img(img)

    scopes = scan_scopes(p)
    bindings = _build_scope_bindings(scopes)
    group_to_style = _build_group_style_map(scopes)

    # All groups map to the product-level style "style-1"
    expected_values = {"style-1"}
    assert set(group_to_style.values()) == expected_values

    monkeypatch.setattr(llm_client, "identify_color", lambda _p: "Rojo")
    monkeypatch.setattr(llm_client, "describe_pattern", lambda _p: "Liso")

    split_data = {
        str(img_52006): [_split_entry(img_52006, tmp_path / "tmp" / "a", bindings[str(img_52006.resolve())])],
        str(img_9):     [_split_entry(img_9,     tmp_path / "tmp" / "b", bindings[str(img_9.resolve())])],
        str(img_unnamed): [_split_entry(img_unnamed, tmp_path / "tmp" / "c", bindings[str(img_unnamed.resolve())])],
    }

    result = classify_and_name(split_data, group_to_style=group_to_style)
    # All groups → single product-level style
    assert list(result.keys()) == ["style-1"]
    # All 3 raw_group_names present in items
    raw_names = {it["raw_group_name"] for it in result["style-1"]}
    assert raw_names == {"52006", "style-9", "未命名文件夹"}


def test_expected_style_counts_are_scope_first(tmp_path: Path) -> None:
    """Stage 4 expectations: all groups merge into single product-level style.
    
    Verifies: style count = 1, leaf count = sum of all group leaves.
    """
    _mk_img(tmp_path / "未命名文件夹" / "未命名文件夹" / "img.png")
    _mk_img(tmp_path / "未命名文件夹" / "未命名文件夹 2" / "img.png")
    _mk_img(tmp_path / "style-9" / "leafA" / "img.png")

    scopes = scan_scopes(tmp_path)
    group_to_style = _build_group_style_map(scopes)
    expected = _expected_style_leaf_counts(scopes, group_to_style)

    # All groups merge into a single style since product name is not style-*
    assert list(expected.keys()) == ["style-1"]
    meta = expected["style-1"]
    # Both groups listed
    assert "style-9" in meta["group_name"]
    assert "未命名文件夹" in meta["group_name"]
    # Total leaf_count = 1 (leafA) + 2 (未命名文件夹, 未命名文件夹 2) = 3
    assert meta["leaf_count"] == 3
    assert "leafA" in meta["leaf_names"]
    assert "未命名文件夹" in meta["leaf_names"]
    assert "未命名文件夹 2" in meta["leaf_names"]


def test_single_product_multi_group_one_style(tmp_path: Path) -> None:
    """The actual bug case: single style-1 product with 9 color groups.
    
    Asserts: 1 output style (style-1), no style-2/3/..., all groups map
    to the same style.
    """
    p = tmp_path / "style-1"
    p.mkdir()
    names = [f"未命名文件夹{i}" for i in range(1, 10)]
    for i, name in enumerate(names):
        _mk_img(p / name / "leafA" / f"img{i}.png")

    scopes = scan_scopes(p)
    group_to_style = _build_group_style_map(scopes)

    # All 9 groups map to style-1
    assert len(group_to_style) == 9
    assert set(group_to_style.values()) == {"style-1"}
    # No style-2, style-3, ...
    for k in group_to_style:
        assert group_to_style[k] == "style-1"

    expected = _expected_style_leaf_counts(scopes, group_to_style)
    # Only 1 style expected
    assert list(expected.keys()) == ["style-1"]
    assert expected["style-1"]["leaf_count"] == 9


def test_group_direct_and_root_direct_style_numbers_stable(tmp_path: Path) -> None:
    """Synthetic root/group leaves still produce stable style numbering."""
    # group-direct-image
    _mk_img(tmp_path / "groupA" / "img1.png")
    # doc-only group should not consume a style number
    _touch(tmp_path / "groupB" / "notes.txt")

    scopes = scan_scopes(tmp_path)
    group_to_style = _build_group_style_map(scopes)
    assert group_to_style == {str((tmp_path / "groupA").resolve()): "style-1"}

    # Root-direct-image variant as a separate scenario
    other = tmp_path / "root_case"
    _mk_img(other / "img.png")
    _touch(other / "doc_only" / "notes.txt")
    root_scopes = scan_scopes(other)
    root_map = _build_group_style_map(root_scopes)
    assert root_map == {str(other.resolve()): "style-1"}


# ── New: group_style mode (batch root + style siblings) ──


def test_batch_root_with_style_siblings(tmp_path: Path) -> None:
    """Batch container root + sibling style-1/style-2 → each group keeps its own style.

    Regression test: previously style-2 would be merged into style-1.
    """
    _mk_img(tmp_path / "style-1" / "leafA" / "img.png")
    _mk_img(tmp_path / "style-2" / "leafB" / "img.png")

    scopes = scan_scopes(tmp_path)
    # Root name is NOT style-N, but both groups ARE style-N
    assert not re.match(r"^style-\d+$", scopes.product_name)

    group_to_style = _build_group_style_map(scopes)

    # Must have 2 entries, each mapping to its own style
    assert len(group_to_style) == 2
    p1 = str((tmp_path / "style-1").resolve())
    p2 = str((tmp_path / "style-2").resolve())
    assert group_to_style[p1] == "style-1"
    assert group_to_style[p2] == "style-2"
    # No cross-contamination
    assert group_to_style[p1] != group_to_style[p2]


def test_batch_root_classify_preserves_separate_styles(monkeypatch, tmp_path: Path) -> None:
    """classify_and_name() produces 2 keys for batch root + 2 style siblings."""
    _mk_img(tmp_path / "style-1" / "leafA" / "a.png")
    _mk_img(tmp_path / "style-2" / "leafB" / "b.png")

    scopes = scan_scopes(tmp_path)
    bindings = _build_scope_bindings(scopes)
    group_to_style = _build_group_style_map(scopes)

    monkeypatch.setattr(llm_client, "identify_color", lambda _p: "Azul")
    monkeypatch.setattr(llm_client, "describe_pattern", lambda _p: "Liso")

    img_a = tmp_path / "style-1" / "leafA" / "a.png"
    img_b = tmp_path / "style-2" / "leafB" / "b.png"

    split_data = {
        str(img_a): [_split_entry(img_a, tmp_path / "tmp" / "a", bindings[str(img_a.resolve())])],
        str(img_b): [_split_entry(img_b, tmp_path / "tmp" / "b", bindings[str(img_b.resolve())])],
    }

    result = classify_and_name(split_data, group_to_style=group_to_style)
    # Must have exactly 2 style keys
    assert set(result.keys()) == {"style-1", "style-2"}
    # style-1 items come from style-1 group
    style1_items = result["style-1"]
    assert all(it["raw_group_name"] == "style-1" for it in style1_items)
    # style-2 items come from style-2 group
    style2_items = result["style-2"]
    assert all(it["raw_group_name"] == "style-2" for it in style2_items)


def test_group_style_expected_counts(tmp_path: Path) -> None:
    """expected_style_leaf_counts produces 2 entries in group_style mode."""
    _mk_img(tmp_path / "style-1" / "leafA" / "img.png")
    _mk_img(tmp_path / "style-1" / "leafB" / "extra.png")
    _mk_img(tmp_path / "style-2" / "leafC" / "img.png")

    scopes = scan_scopes(tmp_path)
    group_to_style = _build_group_style_map(scopes)
    expected = _expected_style_leaf_counts(scopes, group_to_style)

    # Two separate style entries
    assert set(expected.keys()) == {"style-1", "style-2"}
    # style-1: 2 leaves (leafA, leafB)
    assert expected["style-1"]["leaf_count"] == 2
    assert expected["style-1"]["group_name"] == "style-1"
    # style-2: 1 leaf (leafC)
    assert expected["style-2"]["leaf_count"] == 1
    assert expected["style-2"]["group_name"] == "style-2"


def test_group_style_same_color_kept_separate(monkeypatch, tmp_path: Path) -> None:
    """Same color name across groups in group_style → styles still separate."""
    _mk_img(tmp_path / "style-1" / "Azul" / "a.png")
    _mk_img(tmp_path / "style-2" / "Azul" / "b.png")

    scopes = scan_scopes(tmp_path)
    bindings = _build_scope_bindings(scopes)
    group_to_style = _build_group_style_map(scopes)

    monkeypatch.setattr(llm_client, "identify_color", lambda _p: "Azul")
    monkeypatch.setattr(llm_client, "describe_pattern", lambda _p: "Liso")

    img_a = tmp_path / "style-1" / "Azul" / "a.png"
    img_b = tmp_path / "style-2" / "Azul" / "b.png"

    split_data = {
        str(img_a): [_split_entry(img_a, tmp_path / "tmp" / "a", bindings[str(img_a.resolve())])],
        str(img_b): [_split_entry(img_b, tmp_path / "tmp" / "b", bindings[str(img_b.resolve())])],
    }

    result = classify_and_name(split_data, group_to_style=group_to_style)
    # Two separate styles despite same color name
    assert set(result.keys()) == {"style-1", "style-2"}


def test_group_style_doc_only_group_not_consuming_style(tmp_path: Path) -> None:
    """Doc-only groups in group_style mode don't affect style count."""
    _mk_img(tmp_path / "style-1" / "leafA" / "img.png")
    _mk_img(tmp_path / "style-2" / "leafB" / "img.png")
    _touch(tmp_path / "notes_group" / "notes.txt")  # doc-only, no leaves

    scopes = scan_scopes(tmp_path)
    group_to_style = _build_group_style_map(scopes)
    expected = _expected_style_leaf_counts(scopes, group_to_style)

    # Only 2 style entries — doc-only group doesn't consume a style
    assert set(expected.keys()) == {"style-1", "style-2"}


# ── E2E-style: batch root + style siblings through full pipeline ──


def test_batch_root_e2e_style_separation(tmp_path: Path) -> None:
    """Batch root + style siblings: scan → mapping → expected → manifest-compatible.

    Verifies:
      - group_to_style produces 2 mappings (style-1, style-2)
      - classify_and_name with those mappings produces 2 output style keys
      - expected_style_leaf_counts matches 2 separate style entries
      - Each upload's raw_group_name stays in its own style
    """
    _mk_img(tmp_path / "style-1" / "leafA" / "a.png")
    _mk_img(tmp_path / "style-2" / "leafB" / "b.png")

    scopes = scan_scopes(tmp_path)
    assert not re.match(r"^style-\d+$", scopes.product_name)
    assert len(scopes.groups) == 2

    # All groups are style-N → group_style mode
    image_groups = [g for g in scopes.groups if g.leaves]
    assert all(re.match(r"^style-\d+$", g.name) for g in image_groups)

    group_to_style = _build_group_style_map(scopes)
    assert len(group_to_style) == 2

    style_1_path = str((tmp_path / "style-1").resolve())
    style_2_path = str((tmp_path / "style-2").resolve())
    assert group_to_style[style_1_path] == "style-1"
    assert group_to_style[style_2_path] == "style-2"

    bindings = _build_scope_bindings(scopes)
    assert bindings[str((tmp_path / "style-1" / "leafA" / "a.png").resolve())]["raw_group_name"] == "style-1"
    assert bindings[str((tmp_path / "style-2" / "leafB" / "b.png").resolve())]["raw_group_name"] == "style-2"

    # Expected leaf counts
    expected = _expected_style_leaf_counts(scopes, group_to_style)
    assert set(expected.keys()) == {"style-1", "style-2"}
    assert expected["style-1"]["leaf_count"] == 1
    assert expected["style-1"]["group_name"] == "style-1"
    assert expected["style-2"]["leaf_count"] == 1
    assert expected["style-2"]["group_name"] == "style-2"

    # classify_and_name with mocked color/pattern
    import llm_client
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(llm_client, "identify_color", lambda _p: "Azul")
    monkeypatch.setattr(llm_client, "describe_pattern", lambda _p: "Liso")

    img_a = tmp_path / "style-1" / "leafA" / "a.png"
    img_b = tmp_path / "style-2" / "leafB" / "b.png"
    _mk_region_file(tmp_path / "tmp_a" / "region-0.png")
    _mk_region_file(tmp_path / "tmp_b" / "region-0.png")

    split_data = {
        str(img_a): [{
            "source": str(img_a), "region_count": 1,
            "regions": [{"file": "region-0.png", "width": 100, "height": 100}],
            "region_dir": str(tmp_path / "tmp_a"),
            **bindings[str(img_a.resolve())],
        }],
        str(img_b): [{
            "source": str(img_b), "region_count": 1,
            "regions": [{"file": "region-0.png", "width": 100, "height": 100}],
            "region_dir": str(tmp_path / "tmp_b"),
            **bindings[str(img_b.resolve())],
        }],
    }

    result = classify_and_name(split_data, group_to_style=group_to_style)
    assert set(result.keys()) == {"style-1", "style-2"}
    # style-1 items have raw_group_name == style-1
    assert all(it["raw_group_name"] == "style-1" for it in result["style-1"])
    # style-2 items have raw_group_name == style-2
    assert all(it["raw_group_name"] == "style-2" for it in result["style-2"])

    monkeypatch.undo()

    # Manifest-friendly: each style has its own set of items — downstream
    # Stage 4 (square & organize) would write:
    #   output/style-1/Azul/...
    #   output/style-2/Azul/...
    # Both directories exist conceptually in the expected output.
    total_leaf_count = sum(meta["leaf_count"] for meta in expected.values())
    total_styles = len(expected)
    assert total_styles == 2
    assert total_leaf_count == 2
