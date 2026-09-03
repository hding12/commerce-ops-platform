"""Health checks for persisted ``catalog_model`` blocks."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from core.catalog_compiler import compile_catalog_structure
from core.catalog_model import validate_catalog_model
from core.catalog_model_backfill import compare_catalog_structure_roundtrip
from core.catalog_structure import validate_catalog_structure
from core.media_control.doctor import diagnose_media_control_state
from runtime.product_store import CatalogRepository


def validate_product_catalog_model(
    product: dict[str, Any],
    *,
    repository: CatalogRepository | None = None,
) -> dict[str, Any]:
    """Validate model persistence, compilation, and round-trip stability."""
    product_key = product.get("product_key", "")
    product_type = product.get("product_type", "")
    model = product.get("catalog_model")

    if not model:
        return {
            "product_key": product_key,
            "ok": False,
            "issues": ["missing_catalog_model"],
            "warnings": [],
            "model_report": {"ok": False, "errors": ["catalog_model is missing"]},
            "current_structure_report": validate_catalog_structure(
                product,
                repository=repository,
            ),
            "compiled_structure_report": {
                "ok": False,
                "mapping_status": "invalid",
                "errors": ["catalog_model is missing"],
                "warnings": [],
            },
            "roundtrip_report": {
                "ok": False,
                "errors": ["catalog_model is missing"],
            },
            "summary": None,
        }

    issues: list[str] = []
    warnings: list[str] = []

    model_report = validate_catalog_model(model)
    if not model_report.get("ok"):
        issues.extend(f"model: {error}" for error in model_report.get("errors", []))

    identity_errors = _validate_model_identity(model, product_key, product_type)
    if identity_errors:
        issues.extend(f"model: {error}" for error in identity_errors)

    current_structure_report = validate_catalog_structure(
        product,
        repository=repository,
    )
    if not current_structure_report.get("ok"):
        issues.extend(
            f"current_structure: {error}"
            for error in current_structure_report.get("errors", [])
        )
    warnings.extend(
        f"current_structure: {warning}"
        for warning in current_structure_report.get("warnings", [])
    )

    compiled = compile_catalog_structure(product)
    if compiled is None:
        compiled_structure_report = {
            "ok": False,
            "mapping_status": "invalid",
            "errors": ["catalog_model did not compile"],
            "warnings": [],
        }
        roundtrip_report = {
            "ok": False,
            "errors": ["catalog_model did not compile"],
        }
    else:
        compiled_product = copy.deepcopy(product)
        compiled_product["catalog_structure"] = compiled
        compiled_structure_report = validate_catalog_structure(
            compiled_product,
            repository=repository,
        )
        if current_structure_report.get("ok"):
            roundtrip_report = compare_catalog_structure_roundtrip(product, model)
        else:
            roundtrip_report = {
                "ok": False,
                "errors": ["current catalog_structure is missing or invalid"],
            }

    if not compiled_structure_report.get("ok"):
        issues.extend(
            f"compiled_structure: {error}"
            for error in compiled_structure_report.get("errors", [])
        )
    warnings.extend(
        f"compiled_structure: {warning}"
        for warning in compiled_structure_report.get("warnings", [])
    )

    if not roundtrip_report.get("ok"):
        issues.extend(
            f"roundtrip: {error}"
            for error in roundtrip_report.get("errors", [])
        )

    return {
        "product_key": product_key,
        "ok": not issues,
        "issues": _unique_preserve_order(issues),
        "warnings": _unique_preserve_order(warnings),
        "model_report": model_report,
        "current_structure_report": current_structure_report,
        "compiled_structure_report": compiled_structure_report,
        "roundtrip_report": roundtrip_report,
        "summary": _catalog_model_summary(model),
    }


def doctor_product_catalog_model(
    product: dict[str, Any],
    product_root: Path | None = None,
    *,
    repository: CatalogRepository | None = None,
) -> dict[str, Any]:
    """Run the full operator-facing doctor for model + media bindings."""
    product_key = product.get("product_key", "")
    if repository is not None:
        product_root = repository.product_dir(product_key)

    validate_report = validate_product_catalog_model(product, repository=repository)
    media_report = diagnose_media_control_state(
        product,
        product_root,
        repository=repository,
    )

    issues = list(validate_report.get("issues", []))
    issues.extend(f"media_control: {issue}" for issue in media_report.get("issues", []))

    warnings = list(validate_report.get("warnings", []))
    warnings.extend(
        f"media_control: {warning}" for warning in media_report.get("warnings", [])
    )

    return {
        "product_key": product.get("product_key", ""),
        "ok": validate_report.get("ok", False) and media_report.get("ok", False),
        "issues": _unique_preserve_order(issues),
        "warnings": _unique_preserve_order(warnings),
        "orphan_file_count": media_report.get("orphan_file_count", 0),
        "asset_count": media_report.get("asset_count", 0),
        "validate_report": validate_report,
        "media_control_report": media_report,
    }


def _validate_model_identity(
    model: dict[str, Any],
    product_key: str,
    product_type: str,
) -> list[str]:
    errors: list[str] = []
    if model.get("product_key") != product_key:
        errors.append(
            f"catalog_model.product_key {model.get('product_key')!r} != "
            f"product.product_key {product_key!r}"
        )
    if model.get("category_key") != product_type:
        errors.append(
            f"catalog_model.category_key {model.get('category_key')!r} != "
            f"product.product_type {product_type!r}"
        )
    return errors


def _catalog_model_summary(model: dict[str, Any]) -> dict[str, Any]:
    style_count = len(model.get("styles", []))
    color_count = sum(len(style.get("colors", [])) for style in model.get("styles", []))
    size_count = sum(
        len(color.get("sizes", []))
        for style in model.get("styles", [])
        for color in style.get("colors", [])
    )
    listing_assets = model.get("listing_assets", {})
    return {
        "style_count": style_count,
        "color_count": color_count,
        "size_count": size_count,
        "listing_hero_count": len(listing_assets.get("hero_asset_keys", [])),
        "listing_detail_count": len(listing_assets.get("detail_asset_keys", [])),
    }


def _unique_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique
