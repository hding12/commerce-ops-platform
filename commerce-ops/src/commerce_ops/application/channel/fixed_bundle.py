"""Fixed mixed-SKU bundle helpers used by channel DTO contracts."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from core.sales_packaging import (
    BundleComponent,
    FixedBundleComposition,
    validate_bundle_components,
)

from ._common import _invalid


PACKAGING_KIND_UNIFORM = "uniform"
PACKAGING_KIND_FIXED_BUNDLE = "fixed_bundle"
PACKAGING_KINDS = frozenset({PACKAGING_KIND_UNIFORM, PACKAGING_KIND_FIXED_BUNDLE})


def normalize_packaging_kind(value: object, *, field: str = "packaging_kind") -> str:
    if not isinstance(value, str) or value not in PACKAGING_KINDS:
        raise _invalid(field, "unsupported_kind", f"{field} is unsupported")
    return value


def normalize_bundle_components(value: object) -> tuple[BundleComponent, ...]:
    """Normalize components with the shared channel-neutral core contract."""
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise _invalid("components", "invalid_type", "components must be a sequence")
    if not value:
        return ()
    try:
        return validate_bundle_components(value)
    except (TypeError, ValueError) as exc:
        raise _invalid("components", "invalid_components", "bundle components are invalid") from exc


def bundle_required_inventory(
    components: Sequence[BundleComponent], sale_quantity: int
) -> dict[str, int]:
    """Return deterministic per-physical-SKU base-unit requirements."""
    try:
        values = FixedBundleComposition(tuple(components)).required_base_units(sale_quantity)
    except (TypeError, ValueError) as exc:
        raise _invalid("components", "invalid_components", "bundle components are invalid") from exc
    return dict(sorted(values.items()))


def bundle_units_per_sale(components: Sequence[BundleComponent]) -> int:
    return FixedBundleComposition(tuple(components)).units_per_sale


def components_to_public(components: Sequence[BundleComponent]) -> list[dict[str, Any]]:
    return [component.to_public() for component in components]


def components_from_public(value: object) -> tuple[BundleComponent, ...]:
    """Read old public member documents and normalize optional component data."""
    if value is None:
        return ()
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise _invalid("components", "invalid_type", "components must be a sequence")
    return normalize_bundle_components(value)


__all__ = [
    "BundleComponent",
    "PACKAGING_KIND_FIXED_BUNDLE",
    "PACKAGING_KIND_UNIFORM",
    "components_from_public",
    "components_to_public",
    "normalize_bundle_components",
    "normalize_packaging_kind",
    "bundle_required_inventory",
    "bundle_units_per_sale",
]
