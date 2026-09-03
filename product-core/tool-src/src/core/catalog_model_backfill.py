"""Phase 0 one-off backfill from catalog_structure to catalog_model."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from core.catalog_compiler import compile_catalog_structure
from core.catalog_diagnostics import diagnose_product_catalog
from core.catalog_model import validate_catalog_model
from core.catalog_structure import validate_catalog_structure
from runtime import paths as runtime_paths
from runtime.product_store import list_products, read_product, write_product


class CatalogModelBackfillError(Exception):
    """Raised when Phase 0 catalog_model backfill cannot proceed safely."""


def project_catalog_model_from_structure(product: dict[str, Any]) -> dict[str, Any]:
    """Project a minimal reversible catalog_model from catalog_structure.

    This is intentionally mechanical and optimized for safe round-tripping:
    each existing variant becomes exactly one ``color -> size`` path.
    """
    cs = product.get("catalog_structure")
    if not cs:
        raise CatalogModelBackfillError("catalog_structure is missing")

    asset_by_key = {
        asset.get("asset_key"): asset
        for asset in product.get("media_assets", [])
        if asset.get("asset_key")
    }

    listing_assets = {"hero_asset_keys": [], "detail_asset_keys": []}
    for asset_key in cs.get("listing_level_asset_keys", []):
        asset = asset_by_key.get(asset_key, {})
        if asset.get("sub_role") == "hero":
            listing_assets["hero_asset_keys"].append(asset_key)
        else:
            listing_assets["detail_asset_keys"].append(asset_key)

    styles: list[dict[str, Any]] = []
    for style_index, style in enumerate(cs.get("styles", []), start=1):
        colors: list[dict[str, Any]] = []
        for variant_index, variant in enumerate(style.get("variants", []), start=1):
            variant_key = variant.get("variant_key") or f"variant-{variant_index}"
            variant_label = variant.get("variant_label") or variant_key
            dimensions = variant.get("variant_dimensions", {})
            if not isinstance(dimensions, dict):
                dimensions = {}
            sort_order = variant.get("sort_order", variant_index)

            colors.append(
                {
                    "color_key": variant_key,
                    "color_label": dimensions.get("color") or variant_label,
                    "sort_order": sort_order,
                    "hero_asset_keys": [],
                    "detail_asset_keys": [],
                    "sizes": [
                        {
                            "size_key": variant_key,
                            "size_label": variant_label,
                            "variant_key": variant_key,
                            "axes": dict(dimensions),
                            "hero_asset_keys": list(variant.get("hero_asset_keys", [])),
                            "detail_asset_keys": list(variant.get("detail_asset_keys", [])),
                            "size_chart_asset_keys": list(
                                variant.get("size_chart_asset_keys", [])
                            ),
                            "sort_order": sort_order,
                        }
                    ],
                }
            )

        styles.append(
            {
                "style_key": style.get("style_key", f"style-{style_index}"),
                "style_label": style.get("style_label", style.get("style_key", "")),
                "sort_order": style.get("sort_order", style_index),
                "colors": colors,
            }
        )

    return {
        "schema_version": "2",
        "catalog_version": "1",
        "category_key": product.get("product_type", ""),
        "product_key": product.get("product_key", ""),
        "axes_order": ["color", "size"],
        "listing_assets": listing_assets,
        "styles": styles,
    }


def normalized_catalog_structure_view(
    product: dict[str, Any],
    catalog_structure: dict[str, Any],
) -> dict[str, Any]:
    """Normalize a catalog_structure into a comparison-safe semantic view."""
    asset_by_key = {
        asset.get("asset_key"): asset
        for asset in product.get("media_assets", [])
        if asset.get("asset_key")
    }

    styles: list[dict[str, Any]] = []
    for style in catalog_structure.get("styles", []):
        variants: list[dict[str, Any]] = []
        for variant in style.get("variants", []):
            variants.append(
                {
                    "variant_key": variant.get("variant_key", ""),
                    "variant_label": variant.get(
                        "variant_label", variant.get("variant_key", "")
                    ),
                    "variant_dimensions": variant.get("variant_dimensions", {}),
                    "hero_asset_keys": list(variant.get("hero_asset_keys", [])),
                    "detail_asset_keys": list(variant.get("detail_asset_keys", [])),
                    "size_chart_asset_keys": list(
                        variant.get("size_chart_asset_keys", [])
                    ),
                    "sort_order": variant.get("sort_order", 0),
                }
            )
        styles.append(
            {
                "style_key": style.get("style_key", ""),
                "style_label": style.get("style_label", style.get("style_key", "")),
                "sort_order": style.get("sort_order", 0),
                "variants": variants,
            }
        )

    listing_hero_keys: list[str] = []
    listing_detail_keys: list[str] = []
    for asset_key in catalog_structure.get("listing_level_asset_keys", []):
        asset = asset_by_key.get(asset_key, {})
        if asset.get("sub_role") == "hero":
            listing_hero_keys.append(asset_key)
        else:
            listing_detail_keys.append(asset_key)

    return {
        "styles": styles,
        "listing_assets": {
            "hero_asset_keys": listing_hero_keys,
            "detail_asset_keys": listing_detail_keys,
        },
    }


def compare_catalog_structure_roundtrip(
    product: dict[str, Any],
    model: dict[str, Any],
) -> dict[str, Any]:
    """Return semantic equality check between current and recompiled structure."""
    compiled = compile_catalog_structure(
        {
            "product_key": product.get("product_key", ""),
            "product_type": product.get("product_type", ""),
            "catalog_model": model,
        }
    )
    if compiled is None:
        return {"ok": False, "errors": ["catalog_model did not compile"]}

    current_view = normalized_catalog_structure_view(
        product, product.get("catalog_structure", {})
    )
    compiled_view = normalized_catalog_structure_view(product, compiled)
    if current_view != compiled_view:
        return {
            "ok": False,
            "errors": [
                "roundtrip_mismatch: compiled catalog_structure differs from current structure"
            ],
            "current": current_view,
            "compiled": compiled_view,
        }
    return {"ok": True, "errors": []}


def backfill_product_catalog_model(product: dict[str, Any]) -> dict[str, Any]:
    """Validate, project, and round-trip-check one product."""
    product_key = product.get("product_key", "")

    if product.get("catalog_model"):
        return {
            "product_key": product_key,
            "status": "skipped_existing_model",
            "issues": [],
            "warnings": [],
            "generated_catalog_model_summary": None,
            "product": None,
        }

    issues: list[str] = []
    warnings: list[str] = []

    structure_report = validate_catalog_structure(product)
    if not structure_report.get("ok"):
        issues.extend(structure_report.get("errors", []))

    diagnostics = diagnose_product_catalog(product)
    if not diagnostics.get("ok"):
        issues.extend(diagnostics.get("issues", []))
    warnings.extend(diagnostics.get("warnings", []))

    if issues:
        return {
            "product_key": product_key,
            "status": "blocked",
            "issues": _unique_preserve_order(issues),
            "warnings": _unique_preserve_order(warnings),
            "generated_catalog_model_summary": None,
            "product": None,
        }

    try:
        model = project_catalog_model_from_structure(product)
    except CatalogModelBackfillError as exc:
        return {
            "product_key": product_key,
            "status": "blocked",
            "issues": [str(exc)],
            "warnings": _unique_preserve_order(warnings),
            "generated_catalog_model_summary": None,
            "product": None,
        }

    model_report = validate_catalog_model(model)
    if not model_report.get("ok"):
        return {
            "product_key": product_key,
            "status": "blocked",
            "issues": _unique_preserve_order(model_report.get("errors", [])),
            "warnings": _unique_preserve_order(warnings),
            "generated_catalog_model_summary": _catalog_model_summary(model),
            "product": None,
        }

    roundtrip = compare_catalog_structure_roundtrip(product, model)
    if not roundtrip.get("ok"):
        return {
            "product_key": product_key,
            "status": "blocked",
            "issues": _unique_preserve_order(roundtrip.get("errors", [])),
            "warnings": _unique_preserve_order(warnings),
            "generated_catalog_model_summary": _catalog_model_summary(model),
            "product": None,
        }

    updated_product = copy.deepcopy(product)
    updated_product["catalog_model"] = model
    return {
        "product_key": product_key,
        "status": "safe",
        "issues": [],
        "warnings": _unique_preserve_order(warnings),
        "generated_catalog_model_summary": _catalog_model_summary(model),
        "product": updated_product,
    }


def run_phase0_catalog_model_backfill(
    *,
    product_keys: list[str] | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Run the one-off Phase 0 migration and return a report payload."""
    keys = sorted(product_keys or list_products())
    entries: list[dict[str, Any]] = []

    for product_key in keys:
        product = read_product(product_key)
        result = backfill_product_catalog_model(product)

        entry = {
            "product_key": product_key,
            "status": result["status"],
            "issues": result["issues"],
            "warnings": result["warnings"],
            "style_count_before": len(
                product.get("catalog_structure", {}).get("styles", [])
            ),
            "variant_count_before": sum(
                len(style.get("variants", []))
                for style in product.get("catalog_structure", {}).get("styles", [])
            ),
            "listing_asset_count_before": len(
                product.get("catalog_structure", {}).get("listing_level_asset_keys", [])
            ),
            "generated_catalog_model_summary": result[
                "generated_catalog_model_summary"
            ],
        }

        if result["status"] == "safe":
            if apply:
                write_product(product_key, result["product"])
                entry["status"] = "safe_applied"
            else:
                entry["status"] = "safe_dry_run"

        entries.append(entry)

    summary = {
        "total": len(entries),
        "safe_applied": sum(1 for e in entries if e["status"] == "safe_applied"),
        "safe_dry_run": sum(1 for e in entries if e["status"] == "safe_dry_run"),
        "blocked": sum(1 for e in entries if e["status"] == "blocked"),
        "skipped_existing_model": sum(
            1 for e in entries if e["status"] == "skipped_existing_model"
        ),
    }

    report = {
        "phase": "catalog_model_phase0_backfill",
        "apply": apply,
        "summary": summary,
        "entries": entries,
    }
    return write_phase0_backfill_report(report)


def write_phase0_backfill_report(report: dict[str, Any]) -> dict[str, Any]:
    """Write JSON and Markdown reports under workspace logs."""
    report_dir = runtime_paths.workspace_root() / "logs" / "product-browser"
    report_dir.mkdir(parents=True, exist_ok=True)
    json_path = report_dir / "catalog-model-phase0-backfill-report.json"
    md_path = report_dir / "catalog-model-phase0-backfill-report.md"

    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    md_path.write_text(_render_markdown_report(report), encoding="utf-8")

    report["report_paths"] = {
        "json": str(json_path),
        "markdown": str(md_path),
    }
    return report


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


def _render_markdown_report(report: dict[str, Any]) -> str:
    summary = report["summary"]
    lines = [
        "# Catalog Model Phase 0 Backfill Report",
        "",
        f"- apply: `{report['apply']}`",
        f"- total: `{summary['total']}`",
        f"- safe_applied: `{summary['safe_applied']}`",
        f"- safe_dry_run: `{summary['safe_dry_run']}`",
        f"- blocked: `{summary['blocked']}`",
        f"- skipped_existing_model: `{summary['skipped_existing_model']}`",
        "",
        "## Safe Applied / Dry Run",
    ]

    safe_entries = [
        entry
        for entry in report["entries"]
        if entry["status"] in {"safe_applied", "safe_dry_run"}
    ]
    if safe_entries:
        for entry in safe_entries:
            lines.append(
                f"- `{entry['product_key']}` — {entry['status']} "
                f"(styles={entry['style_count_before']}, variants={entry['variant_count_before']})"
            )
    else:
        lines.append("- none")

    lines.extend(["", "## Blocked"])
    blocked_entries = [entry for entry in report["entries"] if entry["status"] == "blocked"]
    if blocked_entries:
        for entry in blocked_entries:
            lines.append(f"- `{entry['product_key']}`")
            for issue in entry.get("issues", []):
                lines.append(f"  - issue: {issue}")
            for warning in entry.get("warnings", []):
                lines.append(f"  - warning: {warning}")
    else:
        lines.append("- none")

    lines.append("")
    return "\n".join(lines)


def _unique_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique
