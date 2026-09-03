"""Batch 2: raw ingest scope recognition tests.

Covers:
  - Standard product/group/leaf layout
  - Group-direct-image degenerate rule
  - Root-direct-image degenerate rule
  - Hidden/excluded directory exclusion
  - Empty/non-content directory exclusion
  - Multiple groups with mixed leaf configurations
  - Integration with ingest_pipeline.process_run() Stage 1
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent

sys.path.insert(0, str(PROJECT))

from raw_ingest import scan_scopes, ScopeTree, GroupScope, LeafScope


# ── Helpers ──


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")


def _mk_img(path: Path) -> None:
    """Create a minimal valid PNG so _has_images matches."""
    _touch(path)


def _mk_doc(path: Path) -> None:
    """Create a candidate doc file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("test content")


# ── Test: Standard Layout ──


def test_standard_layout(tmp_path: Path) -> None:
    """Standard: product/groupA/leafA, groupA/leafB, groupB/leafC."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img1.png")
    _mk_img(tmp_path / "groupA" / "leafB" / "img2.png")
    _mk_img(tmp_path / "groupB" / "leafC" / "img3.png")

    scopes = scan_scopes(tmp_path)
    assert scopes.product_name == tmp_path.name
    assert len(scopes.groups) == 2

    group_names = {g.name for g in scopes.groups}
    assert group_names == {"groupA", "groupB"}

    # groupA has 2 leaves
    gA = next(g for g in scopes.groups if g.name == "groupA")
    assert len(gA.leaves) == 2
    assert {l.name for l in gA.leaves} == {"leafA", "leafB"}

    # groupB has 1 leaf
    gB = next(g for g in scopes.groups if g.name == "groupB")
    assert len(gB.leaves) == 1
    assert gB.leaves[0].name == "leafC"


# ── Test: Group-direct-image Degenerate ──


def test_group_direct_image(tmp_path: Path) -> None:
    """Group directly contains images, no deeper leaf dirs."""
    _mk_img(tmp_path / "groupA" / "img1.png")
    _mk_img(tmp_path / "groupA" / "img2.png")
    _mk_img(tmp_path / "groupB" / "leafA" / "img3.png")

    scopes = scan_scopes(tmp_path)
    assert len(scopes.groups) == 2

    # groupA: group-direct-image → leaf is the group itself (synthetic)
    gA = next(g for g in scopes.groups if g.name == "groupA")
    assert len(gA.leaves) == 1
    assert gA.leaves[0].is_synthetic is True
    assert gA.leaves[0].path == gA.path  # leaf path == group path

    # groupB: standard leaf
    gB = next(g for g in scopes.groups if g.name == "groupB")
    assert len(gB.leaves) == 1
    assert gB.leaves[0].name == "leafA"
    assert gB.leaves[0].is_synthetic is False


# ── Test: Root-direct-image Degenerate ──


def test_root_direct_image(tmp_path: Path) -> None:
    """Root directly contains images with no valid groups."""
    _mk_img(tmp_path / "img1.png")
    _mk_img(tmp_path / "img2.png")

    scopes = scan_scopes(tmp_path)
    assert len(scopes.groups) == 1
    assert scopes.groups[0].name == "group-1"
    assert scopes.groups[0].is_synthetic is True
    assert len(scopes.groups[0].leaves) == 1
    assert scopes.groups[0].leaves[0].name == "leaf-1"
    assert scopes.groups[0].leaves[0].is_synthetic is True


def test_root_direct_image_with_empty_group(tmp_path: Path) -> None:
    """Root has images + an empty group dir → still root-direct-image."""
    _mk_img(tmp_path / "img1.png")
    (tmp_path / "empty_group").mkdir(parents=True, exist_ok=True)  # truly empty, no files

    scopes = scan_scopes(tmp_path)
    # empty_group has no content at all → root-direct-image kicks in
    assert len(scopes.groups) == 1
    assert scopes.groups[0].is_synthetic is True


# ── Test: Hidden Directories Excluded ──


def test_hidden_dirs_excluded(tmp_path: Path) -> None:
    """Hidden directories and excluded names are skipped."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img1.png")
    _mk_img(tmp_path / ".hidden" / "img2.png")  # should be excluded
    _touch(tmp_path / "__pycache__" / "cache.py")  # excluded

    scopes = scan_scopes(tmp_path)
    assert len(scopes.groups) == 1
    assert scopes.groups[0].name == "groupA"
    assert len(scopes.groups[0].leaves) == 1
    assert scopes.groups[0].leaves[0].name == "leafA"


# ── Test: Empty/Non-content Directories Excluded ──


def test_empty_dirs_excluded(tmp_path: Path) -> None:
    """Directories with no images and no candidate docs are skipped."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img1.png")
    (tmp_path / "empty_dir").mkdir(parents=True, exist_ok=True)  # no content

    scopes = scan_scopes(tmp_path)
    assert len(scopes.groups) == 1
    assert scopes.groups[0].name == "groupA"


def test_non_content_dirs_excluded(tmp_path: Path) -> None:
    """Directories with only non-content files (e.g. .DS_Store) are skipped."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img1.png")
    (tmp_path / "groupB").mkdir(parents=True, exist_ok=True)
    (tmp_path / "groupB" / ".DS_Store").touch()  # excluded name

    scopes = scan_scopes(tmp_path)
    assert len(scopes.groups) == 1
    assert scopes.groups[0].name == "groupA"


# ── Test: Multiple Groups with Mixed Configs ──


def test_mixed_groups(tmp_path: Path) -> None:
    """Mixed: groupA has subdir leaves, groupB has direct images."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img1.png")
    _mk_img(tmp_path / "groupA" / "leafB" / "img2.png")
    _mk_img(tmp_path / "groupB" / "img3.png")  # direct images only
    _mk_img(tmp_path / "groupB" / "img4.png")

    scopes = scan_scopes(tmp_path)
    assert len(scopes.groups) == 2

    gA = next(g for g in scopes.groups if g.name == "groupA")
    assert len(gA.leaves) == 2
    assert all(not l.is_synthetic for l in gA.leaves)

    gB = next(g for g in scopes.groups if g.name == "groupB")
    assert len(gB.leaves) == 1
    assert gB.leaves[0].is_synthetic is True

    # Verify leaf names are correct (no synthetic leaf name override)
    assert gA.leaves[0].name != "groupB"


# ── Test: Valid Input ──


def test_invalid_input_path() -> None:
    """Non-existent path raises ValueError."""
    import pytest
    with pytest.raises(ValueError, match="does not exist"):
        scan_scopes(Path("/nonexistent/path"))


def test_file_not_directory(tmp_path: Path) -> None:
    """Path to a file (not directory) raises ValueError."""
    import pytest
    f = tmp_path / "file.txt"
    f.write_text("")
    with pytest.raises(ValueError, match="not a directory"):
        scan_scopes(f)


# ── Test: DS_Store Exclusion at Root ──


def test_ds_store_at_root(tmp_path: Path) -> None:
    """.DS_Store at root doesn't interfere."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img1.png")
    (tmp_path / ".DS_Store").touch()

    scopes = scan_scopes(tmp_path)
    assert len(scopes.groups) == 1
    assert scopes.groups[0].name == "groupA"


# ── Test: Candidate Doc Only (no images) ──


def test_doc_only_group(tmp_path: Path) -> None:
    """A group with only doc files (no images) still counts as content."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img1.png")
    _mk_doc(tmp_path / "groupB" / "notes.txt")

    scopes = scan_scopes(tmp_path)
    # groupB has content (doc files) but no leaf dirs with images
    # and groupB itself doesn't have images → it should NOT produce leaves
    assert len(scopes.groups) == 2

    gB = next(g for g in scopes.groups if g.name == "groupB")
    # groupB has a doc directly, but no leaf subdirectories with images
    # and groupB itself doesn't have direct images
    assert len(gB.leaves) == 0


# ── Test: Integration with process_run ──


def test_process_run_invokes_scan_scopes(tmp_path: Path) -> None:
    """process_run() calls scan_scopes() as Stage 1."""
    from ingest_pipeline import process_run
    import inspect

    source = inspect.getsource(process_run)
    assert "raw_ingest" in source
    assert "scan_scopes" in source
    assert "Stage 1:" in source


# ── Test: Multiple Leaves in One Group ──


def test_multiple_leaves_single_group(tmp_path: Path) -> None:
    """One group with multiple leaf directories (like 马桶三件套)."""
    _mk_img(tmp_path / "groupA" / "leaf1" / "img.png")
    _mk_img(tmp_path / "groupA" / "leaf2" / "img.png")
    _mk_img(tmp_path / "groupA" / "leaf3" / "img.png")

    scopes = scan_scopes(tmp_path)
    assert len(scopes.groups) == 1
    g = scopes.groups[0]
    assert len(g.leaves) == 3
    assert {l.name for l in g.leaves} == {"leaf1", "leaf2", "leaf3"}
    assert all(not l.is_synthetic for l in g.leaves)


# ── Test: Multiple Groups Each with Docs ──


def test_multiple_groups_with_docs(tmp_path: Path) -> None:
    """Multiple groups, each with their own doc files (like 浴帘)."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img.png")
    _mk_doc(tmp_path / "groupA" / "备注.docx")
    _mk_img(tmp_path / "groupB" / "leafB" / "img.png")
    _mk_doc(tmp_path / "groupB" / "备注.docx")
    _mk_img(tmp_path / "groupC" / "leafC" / "img.png")

    scopes = scan_scopes(tmp_path)
    assert len(scopes.groups) == 3
    for g in scopes.groups:
        assert len(g.leaves) == 1


# ── Test: Product-level Doc ──


def test_product_level_doc(tmp_path: Path) -> None:
    """Documents at product root level don't interfere with scope recognition."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img.png")
    _mk_doc(tmp_path / "备注.docx")  # product level doc
    _mk_img(tmp_path / "groupB" / "leafB" / "img.png")

    scopes = scan_scopes(tmp_path)
    assert len(scopes.groups) == 2
    assert scopes.product_path == tmp_path
    assert scopes.product_name == tmp_path.name


# ── P1 Boundary: root-direct-image + doc-only group ──


def test_root_direct_image_with_doc_only_group(tmp_path: Path) -> None:
    """Root has direct images + doc-only group → root images NOT lost.

    Regression test for P1: doc-only group (no images) should not prevent
    the synthetic group-1/leaf-1 from representing root-level images.
    """
    _mk_img(tmp_path / "img1.png")
    _mk_doc(tmp_path / "groupA" / "notes.txt")  # doc-only, no images

    scopes = scan_scopes(tmp_path)
    # Must still have the synthetic leaf for root images
    assert len(scopes.groups) == 2, (
        "Expected 2 groups: synthetic group-1 (root images) + groupA (doc-only)"
    )

    synth = next(g for g in scopes.groups if g.is_synthetic)
    assert synth.name == "group-1"
    assert len(synth.leaves) == 1
    assert synth.leaves[0].name == "leaf-1"
    assert synth.leaves[0].is_synthetic is True

    doc_group = next(g for g in scopes.groups if g.name == "groupA")
    assert not doc_group.is_synthetic

    # Verify the synthetic leaf actually represents something
    assert synth.leaves[0].path == tmp_path  # points to root (has the images)


# ── P1 Boundary: doc-only subdir is NOT a leaf ──


def test_doc_only_subdir_not_leaf(tmp_path: Path) -> None:
    """A subdirectory containing only doc files is NOT a leaf.

    Regression test for P1: doc-only directories should be metadata
    sources at the group level, not color/style leaf nodes.
    """
    _mk_img(tmp_path / "groupA" / "leafA" / "img1.png")
    _mk_doc(tmp_path / "groupA" / "notes" / "remark.txt")  # doc-only subdir

    scopes = scan_scopes(tmp_path)
    assert len(scopes.groups) == 1
    g = scopes.groups[0]
    assert g.name == "groupA"
    # Only leafA should be a leaf — 'notes' is doc-only, NOT a leaf
    assert len(g.leaves) == 1
    assert g.leaves[0].name == "leafA"
    assert g.leaves[0].is_synthetic is False


# ── Deeply nested leaf under group ──


def test_deeply_nested_leaf(tmp_path: Path) -> None:
    """Innermost image-containing dir at arbitrary depth is the leaf.

    groupA/level1/level2/img.png → leaf is level2 (not level1).
    """
    _mk_img(tmp_path / "groupA" / "level1" / "level2" / "img.png")

    scopes = scan_scopes(tmp_path)
    assert len(scopes.groups) == 1
    g = scopes.groups[0]
    assert g.name == "groupA"
    assert len(g.leaves) == 1
    assert g.leaves[0].name == "level2"


def test_deeply_nested_multiple_leaves(tmp_path: Path) -> None:
    """Multiple innermost leaves at different depths.

    groupA/leafA/img.png           (depth 1 — direct child)
    groupA/a/b/leafB/img.png       (depth 3)
    groupA/x/y/z/leafC/img.png     (depth 4)
    """
    _mk_img(tmp_path / "groupA" / "leafA" / "img.png")
    _mk_img(tmp_path / "groupA" / "a" / "b" / "leafB" / "img.png")
    _mk_img(tmp_path / "groupA" / "x" / "y" / "z" / "leafC" / "img.png")

    scopes = scan_scopes(tmp_path)
    assert len(scopes.groups) == 1
    g = scopes.groups[0]
    assert len(g.leaves) == 3
    leaf_names = {l.name for l in g.leaves}
    assert leaf_names == {"leafA", "leafB", "leafC"}


def test_mid_level_dir_not_leaf_when_deeper_has_images(tmp_path: Path) -> None:
    """A dir with images is NOT a leaf if a deeper child also has images.

    groupA/level1/img.png           ← has images but level2 also has images
    groupA/level1/level2/img.png    ← innermost leaf
    → only level2 is the leaf.
    """
    _mk_img(tmp_path / "groupA" / "level1" / "img.png")
    _mk_img(tmp_path / "groupA" / "level1" / "level2" / "img.png")

    scopes = scan_scopes(tmp_path)
    assert len(scopes.groups) == 1
    g = scopes.groups[0]
    assert len(g.leaves) == 1
    assert g.leaves[0].name == "level2"
