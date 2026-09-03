"""Batch 3: .md/.txt/.docx candidate collection and reading.

Covers:
  - read_md: front matter parsing, allowed fields, no front matter
  - read_txt: body text reading
  - read_docx: plain text extraction (using real .docx via python-docx)
  - collect_candidates: multi-file scan, hidden file exclusion
  - Multiple .md merge order (filename sort)
  - Raw Ingest integration: build_metadata_scan produces correct structure
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent

sys.path.insert(0, str(PROJECT))

import pytest

from document_readers import (
    read_md,
    read_txt,
    read_docx,
    read_candidate,
    collect_candidates,
)


# ── Helpers ──


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _mk_img(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")


def _mk_docx(path: Path) -> None:
    """Create a minimal valid .docx using python-docx."""
    pytest.importorskip("docx", reason="python-docx not installed")
    from docx import Document
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()
    doc.add_paragraph("Hello from docx")
    doc.add_paragraph("Second paragraph with details.")
    doc.save(str(path))


# ── read_md ──


def test_read_md_no_front_matter(tmp_path: Path) -> None:
    p = tmp_path / "notes.md"
    _write(p, "Just body text.\nSecond line.")
    result = read_md(p)
    assert result["format"] == "md"
    assert result["front_matter"] is None
    assert "Just body text" in result["body"]
    assert not result["errors"]


def test_read_md_with_front_matter(tmp_path: Path) -> None:
    p = tmp_path / "product.md"
    _write(p, """---
localized_texts:
  title: Pijamas de Mujer
  description: Cómodos y suaves
facts:
  material: Algodón
channel_hints:
  mlc:
    category_id: "12345"
labels:
  group_display: Polar
---
Body text here.
""")
    result = read_md(p)
    assert result["format"] == "md"
    assert result["front_matter"]["localized_texts"]["title"] == "Pijamas de Mujer"
    assert result["front_matter"]["facts"]["material"] == "Algodón"
    assert result["front_matter"]["channel_hints"]["mlc"]["category_id"] == "12345"
    assert result["front_matter"]["labels"]["group_display"] == "Polar"
    assert result["body"] == "Body text here."
    assert not result["errors"]


def test_read_md_empty_front_matter(tmp_path: Path) -> None:
    p = tmp_path / "empty.md"
    _write(p, """---
---
Just body.
""")
    result = read_md(p)
    assert result["front_matter"] == {}
    assert result["body"] == "Just body."


def test_read_md_missing_closing_delimiter(tmp_path: Path) -> None:
    p = tmp_path / "broken.md"
    _write(p, "---\nkey: val\nno closing")
    result = read_md(p)
    assert result["warnings"]  # opening --- without closing
    assert result["body"]  # treated as body
    assert result["front_matter"] is None


def test_read_md_filters_unknown_keys(tmp_path: Path) -> None:
    """Unknown front matter keys are filtered, moved to _extra, warned."""
    p = tmp_path / "product.md"
    _write(p, """---
localized_texts:
  title: Pijamas
foo: bar
unknown_key: 42
channel_hints:
  mlc:
    category_id: "123"
---
Body
""")
    result = read_md(p)
    # Allowed keys survive
    assert "localized_texts" in result["front_matter"]
    assert "channel_hints" in result["front_matter"]
    # Unknown keys NOT in front_matter directly
    assert "foo" not in result["front_matter"]
    assert "unknown_key" not in result["front_matter"]
    # Unknown keys end up in _extra
    assert "_extra" in result["front_matter"]
    assert result["front_matter"]["_extra"]["foo"] == "bar"
    # Warnings emitted
    assert any("foo" in w for w in result["warnings"])
    assert any("unknown_key" in w for w in result["warnings"])


def test_read_md_allows_only_contract_keys(tmp_path: Path) -> None:
    """Only the 4 contract keys survive; everything else is _extra."""
    p = tmp_path / "test.md"
    _write(p, """---
localized_texts: {title: A}
facts: {material: Cotton}
channel_hints: {mlc: {cat: "1"}}
labels: {group_display: X}
untracked: will be filtered
---
body
""")
    result = read_md(p)
    fm = result["front_matter"]
    assert set(fm.keys()) == {"localized_texts", "facts", "channel_hints", "labels", "_extra"}
    assert fm["_extra"]["untracked"] == "will be filtered"


# ── read_txt ──


def test_read_txt(tmp_path: Path) -> None:
    p = tmp_path / "notes.txt"
    _write(p, "Plain text content.\nSecond line.")
    result = read_txt(p)
    assert result["format"] == "txt"
    assert result["body"] == "Plain text content.\nSecond line."
    assert not result["errors"]


def test_read_txt_empty(tmp_path: Path) -> None:
    p = tmp_path / "empty.txt"
    _write(p, "")
    result = read_txt(p)
    assert result["body"] == ""
    assert not result["errors"]


# ── read_docx ──


def test_read_docx(tmp_path: Path) -> None:
    p = tmp_path / "notes.docx"
    _mk_docx(p)
    result = read_docx(p)
    assert result["format"] == "docx"
    assert "Hello from docx" in result["body"]
    assert "Second paragraph" in result["body"]
    assert not result["errors"]


def test_read_docx_no_front_matter(tmp_path: Path) -> None:
    """docx never has front_matter in reader output."""
    p = tmp_path / "notes.docx"
    _mk_docx(p)
    result = read_docx(p)
    assert "front_matter" not in result
    assert not result["errors"]


# ── read_candidate dispatch ──


def test_read_candidate_md(tmp_path: Path) -> None:
    p = tmp_path / "test.md"
    _write(p, "---\nkey: val\n---\nbody")
    result = read_candidate(p)
    assert result["format"] == "md"
    assert result["file"] == str(p)


def test_read_candidate_txt(tmp_path: Path) -> None:
    p = tmp_path / "test.txt"
    _write(p, "plain")
    result = read_candidate(p)
    assert result["format"] == "txt"


def test_read_candidate_docx(tmp_path: Path) -> None:
    p = tmp_path / "test.docx"
    _mk_docx(p)
    result = read_candidate(p)
    assert result["format"] == "docx"


def test_read_candidate_unsupported(tmp_path: Path) -> None:
    p = tmp_path / "data.csv"
    _write(p, "a,b,c")
    result = read_candidate(p)
    assert result["errors"]
    assert "Unsupported" in result["errors"][0]


# ── collect_candidates ──


def test_collect_candidates_basic(tmp_path: Path) -> None:
    _write(tmp_path / "a.md", "---\n---\nbody a")
    _write(tmp_path / "b.txt", "body b")
    _write(tmp_path / "c.docx", "not really a docx")  # will have read error
    _write(tmp_path / ".hidden.md", "should not appear")
    _write(tmp_path / "image.png", "not a doc")

    candidates = collect_candidates(tmp_path)
    # .hidden.md excluded, image.png excluded
    assert len(candidates) == 3
    files = [c["file"] for c in candidates]
    assert all("hidden" not in f for f in files)
    assert len([c for c in candidates if c["format"] == "md"]) == 1
    assert len([c for c in candidates if c["format"] == "txt"]) == 1
    assert len([c for c in candidates if c["format"] == "docx"]) == 1


def test_collect_candidates_sorted(tmp_path: Path) -> None:
    _write(tmp_path / "z.md", "---\n---\nbody z")
    _write(tmp_path / "a.md", "---\n---\nbody a")

    candidates = collect_candidates(tmp_path)
    assert len(candidates) == 2
    # Sorted by filename: a.md before z.md
    names = [Path(c["file"]).name for c in candidates]
    assert names == ["a.md", "z.md"]


def test_collect_candidates_empty(tmp_path: Path) -> None:
    candidates = collect_candidates(tmp_path)
    assert candidates == []


# ── Multiple .md merge order (verified via sort) ──


def test_multi_md_sort_order(tmp_path: Path) -> None:
    """Multiple .md files in same scope: sorted by filename."""
    _write(tmp_path / "b.md", "---\ntitle: B\n---\nbody b")
    _write(tmp_path / "a.md", "---\ntitle: A\n---\nbody a")

    candidates = collect_candidates(tmp_path)
    md_candidates = [c for c in candidates if c["format"] == "md"]
    titles = [
        c["front_matter"]["_extra"]["title"]
        for c in md_candidates
        if c.get("front_matter") and "_extra" in c["front_matter"]
    ]
    assert titles == ["A", "B"]  # alphabetical


# ── Raw Ingest Integration: build_metadata_scan ──


def test_build_metadata_scan_basic(tmp_path: Path) -> None:
    """build_metadata_scan produces correct structure with candidates."""
    from raw_ingest import scan_scopes, build_metadata_scan

    _mk_img(tmp_path / "groupA" / "leafA" / "img1.png")
    _mk_img(tmp_path / "groupA" / "leafB" / "img2.png")
    _write(tmp_path / "备注.md", "---\nlabels:\n  group_display: Lote Baño\n---\n备注正文")
    _write(tmp_path / "groupA" / "notes.txt", "Group notes")
    _write(tmp_path / "groupA" / "leafA" / "color.md", "---\nlocalized_texts:\n  title: Azul\n---\nColor notes")

    scopes = scan_scopes(tmp_path)
    scan_data = build_metadata_scan(scopes, run_id="test-run-001")

    assert scan_data["run_id"] == "test-run-001"
    assert scan_data["source_input_root"] == str(tmp_path)

    # Product-level doc
    product = scan_data["scopes"]["product"]
    assert len(product["candidates"]) == 1
    assert product["candidates"][0]["format"] == "md"

    # Groups
    assert len(scan_data["scopes"]["groups"]) == 1
    g = scan_data["scopes"]["groups"][0]
    assert g["name"] == "groupA"
    assert len(g["candidates"]) == 1  # notes.txt
    assert g["candidates"][0]["format"] == "txt"

    # Leaves
    assert len(g["leaves"]) == 2
    leaf_names = {l["name"] for l in g["leaves"]}
    assert leaf_names == {"leafA", "leafB"}

    leafA = next(l for l in g["leaves"] if l["name"] == "leafA")
    assert len(leafA["candidates"]) == 1
    assert leafA["candidates"][0]["format"] == "md"
    assert leafA["candidates"][0]["front_matter"]["localized_texts"]["title"] == "Azul"


def test_build_metadata_scan_synthetic_leaf(tmp_path: Path) -> None:
    """Synthetic leaf has empty candidates."""
    from raw_ingest import scan_scopes, build_metadata_scan

    _mk_img(tmp_path / "img1.png")  # root-direct-image

    scopes = scan_scopes(tmp_path)
    scan_data = build_metadata_scan(scopes, run_id="test-synth")

    assert len(scan_data["scopes"]["groups"]) == 1
    g = scan_data["scopes"]["groups"][0]
    assert g["is_synthetic"] is True
    assert len(g["candidates"]) == 0  # synthetic → empty
    assert len(g["leaves"]) == 1
    assert g["leaves"][0]["is_synthetic"] is True
    assert g["leaves"][0]["candidates"] == []


def test_build_metadata_scan_no_docs(tmp_path: Path) -> None:
    """Scope tree with no doc files produces empty candidate lists."""
    from raw_ingest import scan_scopes, build_metadata_scan

    _mk_img(tmp_path / "groupA" / "leafA" / "img.png")

    scopes = scan_scopes(tmp_path)
    scan_data = build_metadata_scan(scopes, run_id="no-docs")

    product = scan_data["scopes"]["product"]
    assert product["candidates"] == []

    g = scan_data["scopes"]["groups"][0]
    assert g["candidates"] == []
    assert g["leaves"][0]["candidates"] == []


def test_build_metadata_scan_doc_only_group(tmp_path: Path) -> None:
    """Doc-only group (no images) has candidates but no leaves."""
    from raw_ingest import scan_scopes, build_metadata_scan

    _mk_img(tmp_path / "img1.png")
    _write(tmp_path / "groupA" / "notes.txt", "Only docs")

    scopes = scan_scopes(tmp_path)
    scan_data = build_metadata_scan(scopes, run_id="doc-only")

    groups = scan_data["scopes"]["groups"]
    assert len(groups) == 2  # synthetic group-1 + doc-only groupA

    doc_group = next(g for g in groups if g["name"] == "groupA")
    assert len(doc_group["candidates"]) == 1
    assert doc_group["candidates"][0]["format"] == "txt"
    assert doc_group["leaves"] == []  # no leaves
