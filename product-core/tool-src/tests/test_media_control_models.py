"""Tests for media control models."""
from __future__ import annotations

from core.media_control.models import (
    MediaControlError,
    MediaMutationResult,
    MediaTarget,
    validate_role,
)


def test_media_target_requires_known_scope() -> None:
    try:
        MediaTarget(asset_scope="style")  # "style" is not valid
    except MediaControlError as exc:
        assert "asset_scope" in str(exc)
    else:
        raise AssertionError("expected MediaControlError")


def test_media_target_accepts_color_scope() -> None:
    target = MediaTarget(
        asset_scope="color",
        style_key="style-1",
        color_key="azul",
    )
    assert target.asset_scope == "color"
    assert target.style_key == "style-1"
    assert target.color_key == "azul"


def test_media_target_requires_style_key_for_color() -> None:
    try:
        MediaTarget(asset_scope="color", color_key="azul")
    except MediaControlError:
        pass
    else:
        raise AssertionError("expected MediaControlError")


def test_media_target_requires_size_key_for_size() -> None:
    try:
        MediaTarget(asset_scope="size", style_key="s1", color_key="c1")
    except MediaControlError:
        pass
    else:
        raise AssertionError("expected MediaControlError")


def test_validate_role_rejects_bad_role() -> None:
    try:
        validate_role("invalid_role")
    except MediaControlError:
        pass
    else:
        raise AssertionError("expected MediaControlError")


def test_validate_role_normalizes_upper() -> None:
    assert validate_role("HERO") == "hero"


def test_media_mutation_result_serializes() -> None:
    result = MediaMutationResult(
        product_key="p1",
        operation="replace",
        dry_run=True,
        changed=False,
        messages=["validated"],
        audit_path=None,
    )
    d = result.to_dict()
    assert d["operation"] == "replace"
    assert d["dry_run"] is True
