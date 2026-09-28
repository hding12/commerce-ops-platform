"""Pure Intake SKU identity preflight.

The allocator assigns one product number to every active variant in an Apply
batch.  This module evaluates the same deterministic SKU generator with a
fixed number before any identity is allocated or persistence begins.  It does
not reserve numbers and it does not replace the database uniqueness guard.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from commerce_ops.application.product.sku import (
    SkuVariantRequest,
    build_internal_sku,
)

__all__ = [
    "SKU_PREFLIGHT_DUPLICATE_CODE",
    "SkuPreflightCollision",
    "SkuPreflightResult",
    "preflight_sku_allocation",
]


SKU_PREFLIGHT_DUPLICATE_CODE = "sku_preflight_duplicate"
_PREFLIGHT_PRODUCT_NUMBER = 1


@dataclass(frozen=True, slots=True)
class SkuPreflightCollision:
    """One generated SKU shared by two or more stable variant IDs."""

    internal_sku: str
    variant_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SkuPreflightResult:
    """Deterministic result for a complete active-variant SKU batch."""

    code: str
    collisions: tuple[SkuPreflightCollision, ...]

    @property
    def ok(self) -> bool:
        return not self.collisions


def preflight_sku_allocation(
    *,
    category_code: object,
    variants: Iterable[SkuVariantRequest],
) -> SkuPreflightResult:
    """Check generated SKU uniqueness for every active variant.

    ``build_internal_sku`` is deliberately called for every variant with the
    same fixed product number.  The number is only a representative input:
    all variants in one allocation batch receive the same real number, so a
    collision here is independent of allocation state.  Input order is kept
    in both collision groups and results, preserving stable variant IDs for
    review diagnostics.
    """
    by_sku: dict[str, list[str]] = {}
    for variant in variants:
        internal_sku = build_internal_sku(
            category_code, _PREFLIGHT_PRODUCT_NUMBER, variant.basis)
        by_sku.setdefault(internal_sku, []).append(variant.variant_id)

    collisions = tuple(
        SkuPreflightCollision(internal_sku=internal_sku,
                              variant_ids=tuple(variant_ids))
        for internal_sku, variant_ids in by_sku.items()
        if len(variant_ids) > 1
    )
    return SkuPreflightResult(
        code=SKU_PREFLIGHT_DUPLICATE_CODE,
        collisions=collisions,
    )
