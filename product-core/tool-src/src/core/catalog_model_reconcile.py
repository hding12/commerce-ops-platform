"""Safely reconcile legacy catalog labels into the canonical catalog model."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.catalog_compiler import compile_catalog_structure
from core.catalog_model import validate_catalog_model
from core.catalog_model_backfill import (
    compare_catalog_structure_roundtrip,
    normalized_catalog_structure_view,
)
from core.catalog_model_health import doctor_product_catalog_model
from core.catalog_structure import validate_catalog_structure
from runtime.product_store import CatalogRepository


class CatalogModelReconcileError(Exception):
    """Raised when a requested catalog model migration is unsafe."""


def plan_catalog_model_reconcile(
    product: dict[str, Any],
    *,
    repository: CatalogRepository | None = None,
) -> dict[str, Any]:
    """Plan a label-only reconciliation from the accepted structure.

    This migration path is deliberately narrow. It accepts only differences in
    variant labels and dimensions, then updates the matching model size nodes.
    Hierarchy, keys, ordering, and media bindings must already be identical.
    """
    product_key = product.get("product_key", "")
    structure_report = validate_catalog_structure(product, repository=repository)
    if not structure_report.get("ok"):
        return _blocked(
            product_key,
            [
                f"current_structure: {error}"
                for error in structure_report.get("errors", [])
            ],
        )

    model = product.get("catalog_model")
    if not isinstance(model, dict):
        return _blocked(product_key, ["catalog_model is missing"])

    model_report = validate_catalog_model(model)
    if not model_report.get("ok"):
        return _blocked(
            product_key,
            [f"catalog_model: {error}" for error in model_report.get("errors", [])],
        )

    compiled = compile_catalog_structure(product)
    if compiled is None:
        return _blocked(product_key, ["catalog_model did not compile"])

    current_view = normalized_catalog_structure_view(
        product, product.get("catalog_structure", {})
    )
    compiled_view = normalized_catalog_structure_view(product, compiled)
    if current_view == compiled_view:
        return {
            "product_key": product_key,
            "status": "already_consistent",
            "issues": [],
            "warnings": structure_report.get("warnings", []),
            "change_count": 0,
            "changes": [],
        }

    unsafe_differences = _find_unsafe_semantic_differences(
        current_view, compiled_view
    )
    if unsafe_differences:
        return _blocked(product_key, unsafe_differences)

    candidate = copy.deepcopy(product)
    candidate_model = candidate["catalog_model"]
    model_nodes, node_issues = _index_model_variant_nodes(candidate_model)
    if node_issues:
        return _blocked(product_key, node_issues)

    changes: list[dict[str, Any]] = []
    current_variants = _index_structure_variants(current_view)
    if set(model_nodes) != set(current_variants):
        missing = sorted(set(current_variants) - set(model_nodes))
        extra = sorted(set(model_nodes) - set(current_variants))
        issues = []
        if missing:
            issues.append(f"model is missing explicit size nodes for variants: {missing}")
        if extra:
            issues.append(f"model has unmatched explicit size nodes: {extra}")
        return _blocked(product_key, issues)

    for identity, current_variant in current_variants.items():
        color, size = model_nodes[identity]
        _record_change(
            changes,
            identity,
            "size_label",
            size.get("size_label"),
            current_variant.get("variant_label", identity[1]),
        )
        size["size_label"] = current_variant.get("variant_label", identity[1])

        current_dimensions = copy.deepcopy(
            current_variant.get("variant_dimensions", {})
        )
        _record_change(
            changes,
            identity,
            "axes",
            size.get("axes", {}),
            current_dimensions,
        )
        size["axes"] = current_dimensions

        color_value = current_dimensions.get("color")
        if len(color.get("sizes", [])) == 1 and isinstance(color_value, str):
            _record_change(
                changes,
                identity,
                "color_label",
                color.get("color_label"),
                color_value,
            )
            color["color_label"] = color_value

    candidate_model_report = validate_catalog_model(candidate_model)
    if not candidate_model_report.get("ok"):
        return _blocked(
            product_key,
            [
                f"candidate_model: {error}"
                for error in candidate_model_report.get("errors", [])
            ],
        )

    roundtrip = compare_catalog_structure_roundtrip(candidate, candidate_model)
    if not roundtrip.get("ok"):
        return _blocked(
            product_key,
            [
                f"candidate_roundtrip: {error}"
                for error in roundtrip.get("errors", [])
            ],
        )

    warnings = list(structure_report.get("warnings", []))
    if repository is not None:
        doctor = doctor_product_catalog_model(
            candidate,
            repository.product_dir(product_key),
            repository=repository,
        )
        if not doctor.get("ok"):
            return _blocked(
                product_key,
                [f"candidate_doctor: {issue}" for issue in doctor.get("issues", [])],
            )
        warnings.extend(doctor.get("warnings", []))

    return {
        "product_key": product_key,
        "status": "safe_to_apply",
        "issues": [],
        "warnings": _unique(warnings),
        "change_count": len(changes),
        "changes": changes,
        "candidate_product": candidate,
    }


def reconcile_product_catalog_model(
    product_key: str,
    *,
    repository: CatalogRepository,
    apply: bool = False,
    backup_root: Path | str | None = None,
    reconciled_by: str | None = None,
) -> dict[str, Any]:
    """Dry-run or atomically apply one safe reconciliation with rollback."""
    original = repository.read(product_key)
    plan = plan_catalog_model_reconcile(original, repository=repository)
    if plan["status"] != "safe_to_apply":
        return _public_report(plan)

    if not apply:
        result = _public_report(plan)
        result["status"] = "safe_dry_run"
        return result

    if backup_root is None:
        raise CatalogModelReconcileError("--backup-root is required with --apply")
    if not reconciled_by or not reconciled_by.strip():
        raise CatalogModelReconcileError("--reconciled-by is required with --apply")

    backup_base = Path(backup_root).expanduser().resolve(strict=False)
    backup_base.mkdir(parents=True, exist_ok=True)
    operation_id = (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        + f"-{product_key}-catalog-model-reconcile"
    )
    backup_dir = backup_base / operation_id
    backup_dir.mkdir(parents=False, exist_ok=False)

    product_path = repository.product_json_path(product_key)
    before_bytes = product_path.read_bytes()
    before_path = backup_dir / "product-before.json"
    shutil.copy2(product_path, before_path)

    attempted_path = backup_dir / "product-attempted.json"
    candidate = plan["candidate_product"]
    try:
        repository.write(product_key, candidate)
        shutil.copy2(product_path, attempted_path)
        post_write = doctor_product_catalog_model(
            repository.read(product_key),
            repository.product_dir(product_key),
            repository=repository,
        )
    except Exception as exc:
        post_write = {
            "ok": False,
            "issues": [f"post-write verification raised {type(exc).__name__}: {exc}"],
            "warnings": [],
        }
    public_plan = _public_report(plan)
    common = {
        **public_plan,
        "operation_id": operation_id,
        "reconciled_by": reconciled_by.strip(),
        "backup_dir": str(backup_dir),
        "before_sha256": _sha256_bytes(before_bytes),
        "attempted_sha256": (
            _sha256_path(attempted_path) if attempted_path.is_file() else None
        ),
    }

    if not post_write.get("ok"):
        _atomic_restore(product_path, before_bytes)
        rollback_doctor = doctor_product_catalog_model(
            repository.read(product_key),
            repository.product_dir(product_key),
            repository=repository,
        )
        after_path = backup_dir / "product-after.json"
        shutil.copy2(product_path, after_path)
        result = {
            **common,
            "status": "rolled_back",
            "issues": [
                f"post_write_doctor: {issue}"
                for issue in post_write.get("issues", [])
            ],
            "post_write_doctor": post_write,
            "rollback_doctor": rollback_doctor,
            "after_sha256": _sha256_path(after_path),
        }
        _write_json(backup_dir / "migration-record.json", result)
        return result

    after_path = backup_dir / "product-after.json"
    shutil.copy2(product_path, after_path)
    result = {
        **common,
        "status": "applied",
        "post_write_doctor": post_write,
        "after_sha256": _sha256_path(after_path),
    }
    _write_json(backup_dir / "migration-record.json", result)
    return result


def _find_unsafe_semantic_differences(
    current: dict[str, Any],
    compiled: dict[str, Any],
) -> list[str]:
    issues: list[str] = []
    if current.get("listing_assets") != compiled.get("listing_assets"):
        issues.append("listing_assets differs; label-only reconciliation refused")

    current_styles = current.get("styles", [])
    compiled_styles = compiled.get("styles", [])
    current_style_keys = [style.get("style_key") for style in current_styles]
    compiled_style_keys = [style.get("style_key") for style in compiled_styles]
    if current_style_keys != compiled_style_keys:
        issues.append(
            f"style keys/order differs: {current_style_keys!r} != {compiled_style_keys!r}"
        )
        return issues

    immutable_style_fields = ("style_label", "sort_order")
    immutable_variant_fields = (
        "hero_asset_keys",
        "detail_asset_keys",
        "size_chart_asset_keys",
        "sort_order",
    )
    for current_style, compiled_style in zip(current_styles, compiled_styles):
        style_key = current_style.get("style_key", "")
        for field in immutable_style_fields:
            if current_style.get(field) != compiled_style.get(field):
                issues.append(f"{style_key}.{field} differs")

        current_variants = current_style.get("variants", [])
        compiled_variants = compiled_style.get("variants", [])
        current_keys = [variant.get("variant_key") for variant in current_variants]
        compiled_keys = [variant.get("variant_key") for variant in compiled_variants]
        if current_keys != compiled_keys:
            issues.append(
                f"{style_key} variant keys/order differs: {current_keys!r} != {compiled_keys!r}"
            )
            continue

        for current_variant, compiled_variant in zip(
            current_variants, compiled_variants
        ):
            variant_key = current_variant.get("variant_key", "")
            for field in immutable_variant_fields:
                if current_variant.get(field, []) != compiled_variant.get(field, []):
                    issues.append(f"{style_key}/{variant_key}.{field} differs")
    return issues


def _index_structure_variants(
    view: dict[str, Any],
) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (style.get("style_key", ""), variant.get("variant_key", "")): variant
        for style in view.get("styles", [])
        for variant in style.get("variants", [])
    }


def _index_model_variant_nodes(
    model: dict[str, Any],
) -> tuple[
    dict[tuple[str, str], tuple[dict[str, Any], dict[str, Any]]],
    list[str],
]:
    nodes: dict[tuple[str, str], tuple[dict[str, Any], dict[str, Any]]] = {}
    issues: list[str] = []
    for style in model.get("styles", []):
        style_key = style.get("style_key", "")
        for color in style.get("colors", []):
            for size in color.get("sizes", []):
                identity = (style_key, size.get("variant_key", ""))
                if identity in nodes:
                    issues.append(f"duplicate model variant node: {identity}")
                nodes[identity] = (color, size)
    return nodes, issues


def _record_change(
    changes: list[dict[str, Any]],
    identity: tuple[str, str],
    field: str,
    before: Any,
    after: Any,
) -> None:
    if before == after:
        return
    changes.append(
        {
            "style_key": identity[0],
            "variant_key": identity[1],
            "field": field,
            "before": copy.deepcopy(before),
            "after": copy.deepcopy(after),
        }
    )


def _blocked(product_key: str, issues: list[str]) -> dict[str, Any]:
    return {
        "product_key": product_key,
        "status": "blocked",
        "issues": _unique(issues),
        "warnings": [],
        "change_count": 0,
        "changes": [],
    }


def _public_report(report: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in report.items() if key != "candidate_product"}


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _sha256_path(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _atomic_restore(path: Path, payload: bytes) -> None:
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".rollback.tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
