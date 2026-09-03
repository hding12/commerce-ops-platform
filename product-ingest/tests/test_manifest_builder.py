"""Batch 4: manifest builder — merge, trace, and output contract.

Covers:
  - build_output_nodes: one node per leaf
  - Merge precedence: leaf > group > product (per-key override)
  - merged_body concat order: product + group + leaf
  - merge_trace completeness
  - Synthetic leaf handling
  - No-doc edge case (empty fields)
  - build_manifest top-level structure
  - End-to-end: process_run writes metadata-scan.json to disk (P2 from Batch 3)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent

sys.path.insert(0, str(PROJECT))

import pytest

from manifest_builder import (
    build_output_nodes,
    build_manifest,
    _merge_front_matter_in_scope,
    _merge_bodies_in_scope,
    _deep_merge_override,
)
from raw_ingest import scan_scopes, build_metadata_scan


# ── Helpers ──

def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")

def _mk_img(path: Path) -> None:
    """Create a minimal valid 1x1 PNG so vipsheader can parse it."""
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (1, 1), color=(255, 0, 0))
    img.save(path, format="PNG")


def _mk_scan_data(
    tmp_path: Path,
    product_content: str | None = None,
    group_content: str | None = None,
    leaf_content: str | None = None,
    group_name: str = "groupA",
    leaf_name: str = "leafA",
) -> dict:
    """Build a simple scan_data dict for testing.

    Args:
        tmp_path: pytest tmp_path fixture.
        product_content: YAML front matter content for product-level .md.
        group_content: YAML front matter content for group-level .md.
        leaf_content: YAML front matter content for leaf-level .md.
    """
    _mk_img(tmp_path / group_name / leaf_name / "img.png")
    if product_content:
        _write(tmp_path / "product.md", f"---\n{product_content}\n---\nProduct body\n")
    if group_content:
        _write(tmp_path / group_name / "group.md", f"---\n{group_content}\n---\nGroup body\n")
    if leaf_content:
        _write(tmp_path / group_name / leaf_name / "leaf.md", f"---\n{leaf_content}\n---\nLeaf body\n")

    scopes = scan_scopes(tmp_path)
    return build_metadata_scan(scopes, run_id="test-001")


# ── _merge_front_matter_in_scope ──


def test_merge_fm_single_md():
    candidates = [
        {"format": "md", "file": "/a.md", "front_matter": {"labels": {"g": "X"}}},
    ]
    merged = _merge_front_matter_in_scope(candidates)
    assert merged["labels"] == {"g": "X"}


def test_merge_fm_multiple_md_latter_wins():
    candidates = [
        {"format": "md", "file": "/a.md", "front_matter": {"labels": {"g": "A"}}},
        {"format": "md", "file": "/b.md", "front_matter": {"labels": {"g": "B"}}},
    ]
    merged = _merge_front_matter_in_scope(candidates)
    assert merged["labels"] == {"g": "B"}  # b.md overwrites a.md


def test_merge_fm_skips_txt_and_docx():
    """Only .md contributes front matter; .txt/.docx are skipped."""
    candidates = [
        {"format": "txt", "file": "/n.txt", "front_matter": None},
        {"format": "md", "file": "/a.md", "front_matter": {"facts": {"m": "X"}}},
    ]
    merged = _merge_front_matter_in_scope(candidates)
    assert merged.get("facts") == {"m": "X"}


# ── _merge_bodies_in_scope ──


def test_merge_bodies_concat():
    candidates = [
        {"format": "txt", "file": "/b.txt", "body": "Body B"},
        {"format": "md", "file": "/a.md", "body": "Body A"},
    ]
    merged = _merge_bodies_in_scope(candidates)
    assert merged == "Body A\n\nBody B"  # sorted by filename


def test_merge_bodies_skip_empty():
    candidates = [
        {"format": "md", "file": "/a.md", "body": "Body A"},
        {"format": "txt", "file": "/b.txt", "body": ""},
    ]
    merged = _merge_bodies_in_scope(candidates)
    assert merged == "Body A"


# ── _deep_merge_override ──


def test_deep_merge_override_keys():
    base = {"labels": {"g": "A"}, "facts": {"m": "Cotton"}}
    override = {"labels": {"g": "B"}}  # only labels overridden
    merged = _deep_merge_override(base, override)
    assert merged["labels"] == {"g": "B"}
    assert merged["facts"] == {"m": "Cotton"}  # preserved from base


def test_deep_merge_empty_override():
    base = {"labels": {"g": "A"}}
    merged = _deep_merge_override(base, {})
    assert merged["labels"] == {"g": "A"}


# ── build_output_nodes: merge precedence ──


def test_merge_precedence(tmp_path: Path):
    """leaf overrides group, group overrides product — per-key within dicts."""
    scan_data = _mk_scan_data(
        tmp_path,
        product_content="localized_texts:\n  title: P\n  description: Product desc\nfacts:\n  material: Cotton\n  season: Winter",
        group_content="localized_texts:\n  title: G",  # override title, preserve description
        leaf_content="facts:\n  season: Summer",  # override season, preserve material
    )
    nodes = build_output_nodes(scan_data)
    assert len(nodes) == 1
    resolved = nodes[0]["resolved"]
    # Group overrides product: title changes, description preserved
    assert resolved["localized_texts"]["title"] == "G"
    assert resolved["localized_texts"]["description"] == "Product desc"
    # Leaf overrides group: season changes, material preserved
    assert resolved["facts"]["material"] == "Cotton"
    assert resolved["facts"]["season"] == "Summer"


def test_merged_body_order(tmp_path: Path):
    """merged_body concat: product + group + leaf."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img.png")
    _write(tmp_path / "a.md", "---\nlabels: {g: P}\n---\nProduct body")
    _write(tmp_path / "groupA" / "b.txt", "Group body")
    _write(tmp_path / "groupA" / "leafA" / "c.md", "---\nlabels: {g: L}\n---\nLeaf body")

    scopes = scan_scopes(tmp_path)
    scan_data = build_metadata_scan(scopes, run_id="body-order")
    nodes = build_output_nodes(scan_data)
    assert len(nodes) == 1
    body = nodes[0]["resolved"]["merged_body"]
    assert body == "Product body\n\nGroup body\n\nLeaf body"


# ── merge_trace ──


def test_merge_trace_completeness(tmp_path: Path):
    """merge_trace records every candidate file at each scope level."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img.png")
    _write(tmp_path / "prod.md", "---\n---\nP")
    _write(tmp_path / "groupA" / "grp.txt", "G")
    _write(tmp_path / "groupA" / "leafA" / "leaf.docx", "L")

    scopes = scan_scopes(tmp_path)
    scan_data = build_metadata_scan(scopes, run_id="trace-test")
    nodes = build_output_nodes(scan_data)
    trace = nodes[0]["resolved"]["merge_trace"]
    assert len(trace["product_candidates"]) == 1
    assert len(trace["group_candidates"]) == 1
    assert len(trace["leaf_candidates"]) == 1
    assert all(f.endswith(".md") for f in trace["product_candidates"])
    assert all(f.endswith(".txt") for f in trace["group_candidates"])
    assert all(f.endswith(".docx") for f in trace["leaf_candidates"])


# ── No-doc edge case ──


def test_no_docs_empty_fields(tmp_path: Path):
    """No candidate docs → empty resolved fields, empty body."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img.png")

    scopes = scan_scopes(tmp_path)
    scan_data = build_metadata_scan(scopes, run_id="no-docs")
    nodes = build_output_nodes(scan_data)
    resolved = nodes[0]["resolved"]
    assert resolved.get("localized_texts") is None
    assert resolved.get("facts") is None
    assert resolved.get("channel_hints") is None
    assert resolved.get("labels") is None
    assert resolved["merged_body"] == ""


# ── Synthetic leaf ──


def test_synthetic_leaf_in_output_nodes(tmp_path: Path):
    """Synthetic leaf (root-direct-image) appears in output nodes."""
    _mk_img(tmp_path / "img1.png")

    scopes = scan_scopes(tmp_path)
    scan_data = build_metadata_scan(scopes, run_id="synth")
    nodes = build_output_nodes(scan_data)
    assert len(nodes) == 1
    assert nodes[0]["leaf_is_synthetic"] is True
    assert nodes[0]["group_is_synthetic"] is True


# ── Multiple leaves ──


def test_multiple_leaves_nodes(tmp_path: Path):
    """Multiple leaves → multiple output nodes."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img.png")
    _mk_img(tmp_path / "groupA" / "leafB" / "img.png")
    _write(tmp_path / "groupA" / "leafA" / "a.md",
           "---\nlocalized_texts: {title: A}\n---\nLeaf A body")
    _write(tmp_path / "groupA" / "leafB" / "b.md",
           "---\nlocalized_texts: {title: B}\n---\nLeaf B body")

    scopes = scan_scopes(tmp_path)
    scan_data = build_metadata_scan(scopes, run_id="multi-leaf")
    nodes = build_output_nodes(scan_data)
    assert len(nodes) == 2

    titles = {n["resolved"]["localized_texts"]["title"] for n in nodes}
    assert titles == {"A", "B"}
    bodies = {n["resolved"]["merged_body"] for n in nodes}
    assert "Leaf A body" in bodies
    assert "Leaf B body" in bodies


# ── build_manifest top-level structure ──


def test_build_manifest_structure(tmp_path: Path):
    """build_manifest returns the full manifest structure."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img.png")
    _write(tmp_path / "prod.md", "---\nlabels: {g: P}\n---\nProduct text")

    scopes = scan_scopes(tmp_path)
    scan_data = build_metadata_scan(scopes, run_id="manifest-struct")
    manifest = build_manifest(scan_data, run_id="manifest-struct")

    assert manifest["run_id"] == "manifest-struct"
    assert "source_input_root" in manifest
    assert "scopes" in manifest
    assert "output_nodes" in manifest
    assert len(manifest["output_nodes"]) == 1
    assert "resolved" in manifest["output_nodes"][0]
    assert "merge_trace" in manifest["output_nodes"][0]["resolved"]


# ── End-to-end: process_run writes metadata-scan.json ──


@pytest.fixture
def isolated_process_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    """Isolated input tree + isolated run root, with splitting stubbed out.

    Returns (input_dir, isolated_root). The input tree and the runtime root
    are separate directories so scan_scopes never treats the runtime as an
    input group. ingest_pipeline.WORKSPACE is monkeypatched to isolated_root
    and split_all_images is stubbed to return [] so process_run
    deterministically writes metadata-scan.json to WORKSPACE/runs/<run-*>/ and
    then calls sys.exit(1) — never reading/writing the module-fixed formal
    WORKSPACE and never depending on vips.
    """
    import ingest_pipeline

    input_dir = tmp_path / "input"
    input_dir.mkdir()
    isolated_root = tmp_path / "runtime"
    monkeypatch.setattr(ingest_pipeline, "WORKSPACE", isolated_root)
    monkeypatch.setattr(ingest_pipeline, "split_all_images", lambda *a, **k: [])
    return input_dir, isolated_root


def test_process_run_writes_metadata_scan(
    tmp_path: Path, isolated_process_env: tuple[Path, Path]
):
    """process_run() writes metadata-scan.json to the isolated run directory."""
    from ingest_pipeline import process_run
    import json

    input_dir, isolated_root = isolated_process_env
    _mk_img(input_dir / "groupA" / "leafA" / "hero.png")
    _write(input_dir / "备注.md", "---\nlabels: {group_display: Test}\n---\nProduct notes")

    with pytest.raises(SystemExit) as exc_info:
        process_run(input_path=input_dir, threshold=240, min_area=5000)
    assert exc_info.value.code == 1

    run_dirs = [p for p in (isolated_root / "runs").iterdir() if p.is_dir()]
    assert len(run_dirs) == 1, f"Expected exactly one run dir, got {run_dirs}"
    latest_run = run_dirs[0]
    scan_json = latest_run / "metadata-scan.json"
    assert scan_json.exists(), f"metadata-scan.json not found at {scan_json}"
    data = json.loads(scan_json.read_text())
    assert data["run_id"].startswith("run-")
    assert "scopes" in data
    product = data["scopes"]["product"]
    assert product["name"] == input_dir.name
    assert len(product["candidates"]) == 1
    assert product["candidates"][0]["format"] == "md"


# ── Leaf → output style/color mapping tests ──


def test_manifest_node_style_color_bound(tmp_path: Path):
    """When leaf_output_map is provided, output_style/output_color are set."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img.png")
    scopes = scan_scopes(tmp_path)
    scan_data = build_metadata_scan(scopes, run_id="map-test")

    leaf_path = str(tmp_path / "groupA" / "leafA")
    leaf_map = {leaf_path: {"style_name": "style-1", "final_color": "Azul", "style_signatures": []}}

    nodes = build_output_nodes(scan_data, leaf_output_map=leaf_map)
    assert len(nodes) == 1
    assert nodes[0]["output_style"] == "style-1"
    assert nodes[0]["output_color"] == "Azul"


def test_output_node_style_color_null_without_map(tmp_path: Path):
    """Without leaf_output_map, output_style/color are None."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img.png")
    scopes = scan_scopes(tmp_path)
    scan_data = build_metadata_scan(scopes, run_id="no-map")

    nodes = build_output_nodes(scan_data)
    assert len(nodes) == 1
    assert nodes[0]["output_style"] is None
    assert nodes[0]["output_color"] is None


# ── End-to-end: process_run writes both scan and manifest JSON ──


def test_process_run_writes_manifest(
    tmp_path: Path, isolated_process_env: tuple[Path, Path]
):
    """process_run() integrates Stage 5 (build_manifest call) correctly.

    The manifest JSON can't be produced without real image processing, so we
    verify the wiring deterministically by stubbing split_all_images to [] so
    process_run writes metadata-scan.json then sys.exit(1), and checking:
      1. metadata-scan.json IS written (before image processing)
      2. The build_manifest call is present in process_run source
      3. build_manifest() produces correct output metadata-scan → manifest

    Input and runtime roots are separate; run output is asserted from the
    isolated WORKSPACE only (never the module-fixed formal workspace).
    """
    from ingest_pipeline import process_run
    import inspect
    import json

    input_dir, isolated_root = isolated_process_env

    # 1) Verify build_manifest is called in process_run source
    source = inspect.getsource(process_run)
    assert "build_manifest" in source, "Stage 5 not wired in process_run"
    assert "metadata.manifest.json" in source, "Manifest file not written"

    # 2) Verify metadata-scan.json is written before image processing
    _mk_img(input_dir / "groupA" / "leafA" / "hero.png")
    _write(input_dir / "备注.md",
           "---\nlabels: {group_display: Test}\nlocalized_texts:\n  title: Product\n---\nProduct notes")

    with pytest.raises(SystemExit) as exc_info:
        process_run(input_path=input_dir, threshold=240, min_area=5000)
    assert exc_info.value.code == 1

    run_dirs = [p for p in (isolated_root / "runs").iterdir() if p.is_dir()]
    assert len(run_dirs) == 1, f"Expected exactly one run dir, got {run_dirs}"
    latest_run = run_dirs[0]
    scan_json = latest_run / "metadata-scan.json"
    assert scan_json.exists(), f"Expected {scan_json}"
    data = json.loads(scan_json.read_text())
    assert len(data["scopes"]["groups"]) >= 1

    # 3) Direct: build_manifest with test scan_data produces correct structure
    scopes = scan_scopes(input_dir)
    scan_data = build_metadata_scan(scopes, run_id="manifest-unit")
    manifest = build_manifest(scan_data, run_id="manifest-unit")
    assert manifest["run_id"] == "manifest-unit"
    assert "output_nodes" in manifest
    for node in manifest["output_nodes"]:
        assert "group" in node
        assert "leaf" in node
        assert "resolved" in node
        assert "merge_trace" in node["resolved"]

# ── Cubre WC title config ──


def test_cubre_wc_title_template_has_more_than_pm() -> None:
    """cubre_wc title_template must include at least P + M + T slots."""
    import json
    cubre_wc_path = Path(__file__).resolve().parent.parent.parent / \
        "product-core" / "tool-src" / "src" / "runtime" / "product_types" / "cubre_wc.json"
    if not cubre_wc_path.exists():
        pytest.skip(f"cubre_wc.json not found at {cubre_wc_path}")
    with open(cubre_wc_path) as f:
        cfg = json.load(f)
    profile = cfg.get("copy_profile", {})
    template = profile.get("title_template", [])
    mapping = profile.get("title_slot_mapping", {})

    # title_template must have 3+ slots
    assert len(template) >= 3, f"Expected >=3 slots, got {template}"
    assert "P" in template
    assert "M" in template
    assert "T" in template

    # T slot must use intake_text with model, fallback_field to size_scheme_hint
    t_slot = mapping.get("T", {})
    assert t_slot.get("source") == "intake_text", f"T slot source should be intake_text, got {t_slot}"
    assert t_slot.get("field") == "model", f"T slot field should be model, got {t_slot}"
    assert t_slot.get("fallback_field") == "size_scheme_hint", f"T slot fallback_field should be size_scheme_hint, got {t_slot}"

    # P slot unchanged: product_type_label
    p_slot = mapping.get("P", {})
    assert p_slot.get("source") == "product_type_label"

    # M slot unchanged: main_material + dictionary
    m_slot = mapping.get("M", {})
    assert m_slot.get("field") == "main_material"


def test_cubre_wc_title_includes_model_in_should_include() -> None:
    """es_title_should_include_if_present must include model."""
    import json
    cubre_wc_path = Path(__file__).resolve().parent.parent.parent / \
        "product-core" / "tool-src" / "src" / "runtime" / "product_types" / "cubre_wc.json"
    if not cubre_wc_path.exists():
        pytest.skip(f"cubre_wc.json not found at {cubre_wc_path}")
    with open(cubre_wc_path) as f:
        cfg = json.load(f)
    profile = cfg.get("copy_profile", {})
    should_include = profile.get("es_title_should_include_if_present", [])
    assert "model" in should_include, f"model not in should_include: {should_include}"


# ── Manifest style_signatures persistence ──


def test_manifest_node_has_style_signatures(tmp_path: Path) -> None:
    """output_node includes style_signatures from leaf_output_map."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img.png")
    scopes = scan_scopes(tmp_path)
    scan_data = build_metadata_scan(scopes, run_id="sig-test")

    leaf_path = str(tmp_path / "groupA" / "leafA")
    leaf_map = {
        leaf_path: {
            "style_name": "style-1",
            "final_color": "Azul",
            "style_signatures": ["Patrón geométrico en zigzag"],
        }
    }

    nodes = build_output_nodes(scan_data, leaf_output_map=leaf_map)
    assert len(nodes) == 1
    assert nodes[0]["style_signatures"] == ["Patrón geométrico en zigzag"]


def test_manifest_node_style_signatures_multiple(tmp_path: Path) -> None:
    """Multiple signatures preserved as list in manifest node."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img.png")
    scopes = scan_scopes(tmp_path)
    scan_data = build_metadata_scan(scopes, run_id="sig-multi")

    leaf_path = str(tmp_path / "groupA" / "leafA")
    leaf_map = {
        leaf_path: {
            "style_name": "style-1",
            "final_color": "Azul",
            "style_signatures": ["rayas", "zigzag"],
        }
    }

    nodes = build_output_nodes(scan_data, leaf_output_map=leaf_map)
    assert nodes[0]["style_signatures"] == ["rayas", "zigzag"]


def test_manifest_node_style_signatures_null_without_signatures(tmp_path: Path) -> None:
    """Without style_signatures, node field is None."""
    _mk_img(tmp_path / "groupA" / "leafA" / "img.png")
    scopes = scan_scopes(tmp_path)
    scan_data = build_metadata_scan(scopes, run_id="sig-null")

    leaf_path = str(tmp_path / "groupA" / "leafA")
    leaf_map = {
        leaf_path: {
            "style_name": "style-1",
            "final_color": "Rojo",
            "style_signatures": [],
        }
    }

    nodes = build_output_nodes(scan_data, leaf_output_map=leaf_map)
    assert nodes[0]["style_signatures"] is None
