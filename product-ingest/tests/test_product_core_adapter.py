"""Batch 5: product_core_adapter manifest-first path.

Covers:
  - prepare_intake_from_manifest: manifest exists → uses manifest data
  - prepare_intake_from_manifest: manifest missing → falls back to legacy
  - prepare_intake_from_manifest: name/description/facts from resolved data
  - prepare_intake (legacy): still works unchanged
  - scan_output: structural scan unchanged
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent

sys.path.insert(0, str(PROJECT))

# Add product-core source path for IntakeRequest import
CORE_SRC = PROJECT.parent / "product-core" / "tool-src" / "src"
if CORE_SRC.exists():
    sys.path.insert(0, str(CORE_SRC))

import pytest

from product_core_adapter import (
    ExportConfig,
    scan_output,
    prepare_intake,
    prepare_intake_from_manifest,
    _scan_output_for_media,
)


# ── Helpers ──


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _mk_img(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")


def _make_output_dir(out_dir: Path, styles: dict[str, list[str]]) -> None:
    """Create output/style/color/hero.png structure for testing."""
    for style, colors in styles.items():
        for color in colors:
            hero = out_dir / style / color / "hero.png"
            hero.parent.mkdir(parents=True, exist_ok=True)
            hero.write_text("")
            detail = out_dir / style / color / "detail-0.png"
            detail.write_text("")


def _make_manifest(
    manifest_path: Path,
    nodes: list[dict],
    run_id: str = "test-run",
) -> None:
    """Create a metadata.manifest.json for testing."""
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "source_input_root": "/tmp/test",
        "run_id": run_id,
        "scopes": {"product": {"name": "test", "path": "/tmp/test"}, "groups": []},
        "output_nodes": nodes,
    }
    _write(manifest_path, json.dumps(manifest, indent=2))


# ── _scan_output_for_media ──


def test_scan_output_for_media(tmp_path: Path) -> None:
    """_scan_output_for_media finds hero + detail images, carries style."""
    _make_output_dir(tmp_path, {"style-1": ["Azul", "Rojo"]})
    media = _scan_output_for_media(tmp_path)
    assert len(media) == 4  # 2 heroes + 2 details
    heroes = [m for m in media if m["sub_role"] == "hero"]
    details = [m for m in media if m["sub_role"] == "detail"]
    assert len(heroes) == 2
    assert len(details) == 2
    # Each entry carries both style and color
    for m in media:
        assert "style" in m
        assert "color" in m
    assert all(m["style"] == "style-1" for m in media)
    assert {m["color"] for m in media} == {"Azul", "Rojo"}


# ── prepare_intake_from_manifest: manifest exists ──


def test_prepare_intake_from_manifest_exists(tmp_path: Path) -> None:
    """Manifest exists → new path: name/description from manifest data."""
    out_dir = tmp_path / "output"
    _make_output_dir(out_dir, {"style-1": ["Azul"]})

    manifest_path = tmp_path / "output" / "metadata.manifest.json"
    _make_manifest(manifest_path, [
        {
            "group": "groupA", "leaf": "leafA",
            "output_style": "style-1", "output_color": "Azul",
            "resolved": {
                "localized_texts": {
                    "title": "Pijamas Azules",
                    "description": "Cómodas y suaves",
                },
                "facts": {"material": "Algodón"},
                "merged_body": "Product notes",
                "merge_trace": {},
                "warnings": [],
            },
        },
    ])

    config = ExportConfig(product_type="pijamas")
    req = prepare_intake_from_manifest(
        output_dir=out_dir,
        manifest_path=manifest_path,
        config=config,
    )

    assert req.name == "Pijamas Azules"  # from manifest resolved data
    assert "Cómodas" in req.description
    assert req.facts.get("material") == "Algodón"
    assert req.product_type == "pijamas"
    assert len(req.media or []) >= 1


def test_prepare_intake_from_manifest_facts_merged(tmp_path: Path) -> None:
    """Facts from manifest resolved data are merged into IntakeRequest facts."""
    out_dir = tmp_path / "output"
    _make_output_dir(out_dir, {"style-1": ["Azul"]})

    manifest_path = tmp_path / "output" / "metadata.manifest.json"
    _make_manifest(manifest_path, [
        {
            "group": "groupA", "leaf": "leafA",
            "output_style": "style-1", "output_color": "Azul",
            "resolved": {
                "localized_texts": {"title": "Test"},
                "facts": {"material": "Cotton", "season": "Summer"},
                "merged_body": "",
                "merge_trace": {},
                "warnings": [],
            },
        },
    ])

    config = ExportConfig(
        product_type="test",
        extra_facts={"brand": "MarcaX"},
    )
    req = prepare_intake_from_manifest(
        output_dir=out_dir,
        manifest_path=manifest_path,
        config=config,
    )

    # extra_facts preserved
    assert req.facts.get("brand") == "MarcaX"
    # manifest facts merged in
    assert req.facts.get("material") == "Cotton"
    assert req.facts.get("season") == "Summer"


# ── prepare_intake_from_manifest: manifest missing (legacy fallback) ──


def test_prepare_intake_from_manifest_missing(tmp_path: Path) -> None:
    """Manifest missing → falls back to legacy prepare_intake."""
    out_dir = tmp_path / "output"
    _make_output_dir(out_dir, {"style-1": ["Azul"]})

    manifest_path = tmp_path / "output" / "metadata.manifest.json"
    # Intentionally NOT creating the manifest

    config = ExportConfig(product_type="fallback_test", name="LegacyName")
    req = prepare_intake_from_manifest(
        output_dir=out_dir,
        manifest_path=manifest_path,
        config=config,
    )

    # Falls back: name from config (not manifest)
    assert req.name == "LegacyName"
    assert req.product_type == "fallback_test"
    assert len(req.media or []) >= 1


# ── prepare_intake (legacy) unchanged ──


def test_prepare_intake_legacy(tmp_path: Path) -> None:
    """Legacy prepare_intake still works with direct output scan."""
    out_dir = tmp_path / "output"
    _make_output_dir(out_dir, {"style-1": ["Azul", "Rojo"]})

    config = ExportConfig(product_type="legacy_test", name="Legacy")
    req = prepare_intake(
        output_dir=out_dir,
        config=config,
        variant_keys={"style-1": "VariantX"},
    )

    assert req.name == "Legacy"
    assert req.product_type == "legacy_test"
    assert len(req.media or []) == 4  # 2 heroes + 2 details
    # variant_keys applied
    for m in (req.media or []):
        assert m.get("variant_key") == "VariantX"


# ── scan_output unchanged ──


def test_scan_output_unchanged(tmp_path: Path) -> None:
    """scan_output still returns {style: [{color, hero, details}]}."""
    _make_output_dir(tmp_path, {"style-1": ["Azul", "Rojo"]})
    result = scan_output(tmp_path)
    assert "style-1" in result
    assert len(result["style-1"]) == 2
    colors = [e["color"] for e in result["style-1"]]
    assert "Azul" in colors
    assert "Rojo" in colors


# ── prepare_intake_from_manifest: variant_keys via style matching ──


def test_manifest_variant_keys(tmp_path: Path) -> None:
    """Manifest style/color mapping used for variant_key assignment."""
    out_dir = tmp_path / "output"
    _make_output_dir(out_dir, {"style-1": ["Azul"]})

    manifest_path = tmp_path / "output" / "metadata.manifest.json"
    _make_manifest(manifest_path, [
        {
            "group": "groupA", "leaf": "leafA",
            "output_style": "style-1", "output_color": "Azul",
            "resolved": {
                "localized_texts": {"title": "Variant Test"},
                "merged_body": "",
                "merge_trace": {},
                "warnings": [],
            },
        },
    ])

    config = ExportConfig(product_type="test")
    req = prepare_intake_from_manifest(
        output_dir=out_dir,
        manifest_path=manifest_path,
        config=config,
        variant_keys={"style-1": "Estampado"},
    )

    for m in (req.media or []):
        assert m.get("variant_key") == "Estampado"


# ── Regression: multi-style same-color variant_key ──


def test_multi_style_same_color_variant_keys(tmp_path: Path) -> None:
    """Different styles with same color get different variant_keys.

    Regression for P1: style-1/Azul + style-2/Azul must not share
    variant_key via color-based guessing.
    """
    out_dir = tmp_path / "output"
    _make_output_dir(out_dir, {"style-1": ["Azul"], "style-2": ["Azul"]})

    manifest_path = tmp_path / "output" / "metadata.manifest.json"
    _make_manifest(manifest_path, [
        {
            "group": "groupA", "leaf": "leafA",
            "output_style": "style-1", "output_color": "Azul",
            "resolved": {"localized_texts": {"title": "S1"}},
        },
        {
            "group": "groupB", "leaf": "leafB",
            "output_style": "style-2", "output_color": "Azul",
            "resolved": {"localized_texts": {"title": "S2"}},
        },
    ])

    config = ExportConfig(product_type="multi-style")
    req = prepare_intake_from_manifest(
        output_dir=out_dir,
        manifest_path=manifest_path,
        config=config,
        variant_keys={"style-1": "VK1", "style-2": "VK2"},
    )

    # style-1 media → VK1, style-2 media → VK2
    s1_media = [m for m in (req.media or []) if m.get("variant_key") == "VK1"]
    s2_media = [m for m in (req.media or []) if m.get("variant_key") == "VK2"]
    assert len(s1_media) == 2  # hero + detail
    assert len(s2_media) == 2  # hero + detail
    # No unassigned media
    assert all(m.get("variant_key") for m in (req.media or []))

# ── Pattern-aware variant key tests ──


def test_build_variant_key_map_patterns_distinguishable(tmp_path: Path) -> None:
    """Two nodes: same base color, different signatures → distinguishable keys."""
    from product_core_adapter import _build_variant_key_map_from_manifest

    output_nodes = [
        {
            "group": "gA", "leaf": "l1",
            "output_style": "style-1", "output_color": "Azul",
            "style_signatures": ["Patrón geométrico en zigzag"],
        },
        {
            "group": "gA", "leaf": "l2",
            "output_style": "style-1", "output_color": "Azul-2",
            "style_signatures": ["Rayas"],
        },
    ]

    vk_map = _build_variant_key_map_from_manifest(output_nodes)
    # Keys must be distinguishable
    v1 = vk_map.get("style-1|Azul", "")
    v2 = vk_map.get("style-1|Azul-2", "")
    assert v1, f"Missing key for style-1|Azul"
    assert v2, f"Missing key for style-1|Azul-2"
    assert v1 != v2, f"Keys must differ: both are {v1}"
    assert "zigzag" in v1.lower(), f"Expected zigzag in {v1}"
    assert "Rayas" in v2, f"Expected Rayas in {v2}"


def test_build_variant_key_map_single_with_pattern(tmp_path: Path) -> None:
    """Single node with pattern → color + pattern variant key."""
    from product_core_adapter import _build_variant_key_map_from_manifest

    output_nodes = [
        {
            "group": "gA", "leaf": "l1",
            "output_style": "style-1", "output_color": "Azul",
            "style_signatures": ["Flores"],
        },
    ]

    vk_map = _build_variant_key_map_from_manifest(output_nodes)
    vk = vk_map.get("style-1|Azul", "")
    assert vk, "Missing variant key"
    assert "Azul" in vk
    assert "Flores" in vk


def test_build_variant_key_map_no_pattern_fallback(tmp_path: Path) -> None:
    """Single node, no pattern → fallback to base color (regression)."""
    from product_core_adapter import _build_variant_key_map_from_manifest

    output_nodes = [
        {
            "group": "gA", "leaf": "l1",
            "output_style": "style-1", "output_color": "Rojo",
            "style_signatures": [],
        },
    ]

    vk_map = _build_variant_key_map_from_manifest(output_nodes)
    vk = vk_map.get("style-1|Rojo", "")
    assert vk == "Rojo", f"Expected Rojo, got {vk}"


def test_build_variant_key_map_no_pattern_same_color_group(tmp_path: Path) -> None:
    """Multiple nodes same color, all without pattern → fallback to base color."""
    from product_core_adapter import _build_variant_key_map_from_manifest

    output_nodes = [
        {
            "group": "gA", "leaf": "l1",
            "output_style": "style-1", "output_color": "Azul",
            "style_signatures": [],
        },
        {
            "group": "gA", "leaf": "l2",
            "output_style": "style-1", "output_color": "Azul-2",
            "style_signatures": [],
        },
    ]

    vk_map = _build_variant_key_map_from_manifest(output_nodes)
    v1 = vk_map.get("style-1|Azul", "")
    v2 = vk_map.get("style-1|Azul-2", "")
    assert v1 and v2, "Missing variant keys"
    # Without pattern info, keys fall back to base color for each node
    # (distinction requires external variant_keys or pattern info)
    assert v1 == "Azul", f"Expected Azul for v1, got {v1}"
    assert v2 == "Azul", f"Expected Azul for v2, got {v2}"


def test_prepare_intake_from_manifest_pattern_variant_keys(tmp_path: Path) -> None:
    """Manifest-first: pattern-aware variant keys applied to media."""
    from product_core_adapter import _build_variant_key_map_from_manifest

    out_dir = tmp_path / "output"
    _make_output_dir(out_dir, {"style-1": ["Azul", "Azul-2"]})

    manifest_path = tmp_path / "output" / "metadata.manifest.json"
    nodes = [
        {
            "group": "gA", "leaf": "l1",
            "output_style": "style-1", "output_color": "Azul",
            "style_signatures": ["Zigzag"],
            "resolved": {"localized_texts": {"title": "Cubre WC Zigzag"}, "merged_body": "", "merge_trace": {}, "warnings": []},
        },
        {
            "group": "gA", "leaf": "l2",
            "output_style": "style-1", "output_color": "Azul-2",
            "style_signatures": ["Rayas"],
            "resolved": {"localized_texts": {"title": "Cubre WC Rayas"}, "merged_body": "", "merge_trace": {}, "warnings": []},
        },
    ]
    _make_manifest(manifest_path, nodes)

    config = ExportConfig(product_type="cubre_wc")
    req = prepare_intake_from_manifest(
        output_dir=out_dir,
        manifest_path=manifest_path,
        config=config,
    )

    # Verify variant keys are pattern-aware and distinguishable
    vks = sorted(set(m.get("variant_key", "") for m in (req.media or [])))
    assert len(vks) == 2, f"Expected 2 distinct variant keys, got {vks}"
    assert any("Zigzag" in vk for vk in vks), f"Expected Zigzag in {vks}"
    assert any("Rayas" in vk for vk in vks), f"Expected Rayas in {vks}"
    # Keys should NOT be just Azul / Azul-2
    assert "Azul - Zigzag" in vks, f"Missing Azul - Zigzag in {vks}"
    assert "Azul - Rayas" in vks, f"Missing Azul - Rayas in {vks}"
