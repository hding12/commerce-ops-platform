"""Trusted Spanish labels for fixed-bundle composition copy.

The adapter binds every requested internal SKU through the exact Product
Revision and the read-only SKU allocation registry.  It never derives product
facts from SKU tokens, packaging names, or internal descriptions.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol

from core.v2 import ItemStatus, ProductStatus

from commerce_ops.application.contracts import InvalidStateError
from commerce_ops.application.product.size_identity import canonical_size_identity


class ProductRevisionReader(Protocol):
    def get(self, product_key: str, revision_id: str) -> object | None: ...


class SkuAllocationReader(Protocol):
    def get_product_allocation(self, product_key: str) -> object | None: ...


class ProductCoreFixedBundleLabelReader:
    """Resolve component SKUs to deterministic labels from formal es-CL fields."""

    __slots__ = ("_products", "_allocations")

    def __init__(self, *, products: object, sku_allocations: object) -> None:
        if not callable(getattr(products, "get", None)):
            raise TypeError("a product revision reader is required")
        if not callable(getattr(sku_allocations, "get_product_allocation", None)):
            raise TypeError("a SKU allocation reader is required")
        self._products = products
        self._allocations = sku_allocations

    def labels(
        self,
        product_key: str,
        revision_id: str,
        internal_skus: Sequence[str],
    ) -> Mapping[str, str]:
        if (
            not isinstance(product_key, str) or not product_key
            or not isinstance(revision_id, str) or not revision_id
            or isinstance(internal_skus, (str, bytes))
            or not isinstance(internal_skus, Sequence)
            or not internal_skus
            or any(not isinstance(sku, str) or not sku for sku in internal_skus)
            or len(set(internal_skus)) != len(internal_skus)
        ):
            raise self._invalid()

        product = self._products.get(product_key, revision_id)
        if (
            product is None
            or getattr(product, "product_key", None) != product_key
            or getattr(product, "status", None) is not ProductStatus.ACTIVE
        ):
            raise self._invalid()

        allocation = self._allocations.get_product_allocation(product_key)
        assignments = getattr(allocation, "assignments", None)
        if (
            getattr(allocation, "product_key", None) != product_key
            or isinstance(assignments, (str, bytes))
            or not isinstance(assignments, Sequence)
            or not assignments
        ):
            raise self._invalid()
        sku_by_variant: dict[str, str] = {}
        variant_by_sku: dict[str, str] = {}
        for assignment in assignments:
            variant_id = getattr(assignment, "variant_id", None)
            sku = getattr(assignment, "internal_sku", None)
            if (
                not isinstance(variant_id, str) or not variant_id
                or not isinstance(sku, str) or not sku
                or variant_id in sku_by_variant or sku in variant_by_sku
            ):
                raise self._invalid()
            sku_by_variant[variant_id] = sku
            variant_by_sku[sku] = variant_id

        revision_variants: dict[str, tuple[object, object]] = {}
        for style in getattr(product, "styles", ()):
            if getattr(style, "status", None) is not ItemStatus.ACTIVE:
                continue
            for variant in getattr(style, "variants", ()):
                variant_id = getattr(variant, "variant_id", None)
                if not isinstance(variant_id, str) or not variant_id or variant_id in revision_variants:
                    raise self._invalid()
                revision_variants[variant_id] = (style, variant)

        result: dict[str, str] = {}
        for sku in internal_skus:
            variant_id = variant_by_sku.get(sku)
            pair = revision_variants.get(variant_id) if variant_id is not None else None
            if pair is None:
                raise self._invalid()
            style, variant = pair
            if getattr(variant, "status", None) is not ItemStatus.ACTIVE:
                raise self._invalid()
            revision_sku = getattr(getattr(variant, "sku", None), "internal_sku", None)
            if revision_sku is not None and revision_sku != sku:
                raise self._invalid()
            label = self._formal_label(style, variant)
            result[sku] = label

        # Different physical variants must remain distinguishable in buyer copy.
        if len(set(result.values())) != len(result):
            raise self._invalid()
        return result

    @staticmethod
    def _formal_label(style: object, variant: object) -> str:
        style_name = getattr(getattr(style, "name", None), "value", None)
        if not isinstance(style_name, str) or not style_name.strip() or "\n" in style_name:
            raise ProductCoreFixedBundleLabelReader._invalid()
        parts = [style_name.strip()]
        variant_name = getattr(getattr(variant, "name", None), "value", None)
        if variant_name is not None:
            if not isinstance(variant_name, str) or not variant_name.strip() or "\n" in variant_name:
                raise ProductCoreFixedBundleLabelReader._invalid()
            parts.append(variant_name.strip())
        dimensions = getattr(variant, "dimensions", None)
        color = getattr(dimensions, "color", None)
        size = getattr(dimensions, "size", None)
        if color is not None:
            if not isinstance(color, str) or not color.strip() or "\n" in color:
                raise ProductCoreFixedBundleLabelReader._invalid()
            parts.append(f"color {color.strip()}")
        if size is not None:
            if not isinstance(size, str) or not size.strip() or "\n" in size:
                raise ProductCoreFixedBundleLabelReader._invalid()
            if canonical_size_identity(size) == "one_size":
                parts.append("Talla única")
            else:
                parts.append(f"talla {size.strip()}")
        return ", ".join(parts)

    @staticmethod
    def _invalid() -> InvalidStateError:
        return InvalidStateError(
            "fixed bundle composition labels could not be verified",
            details={"field": "members", "reason": "fixed_bundle_labels_unavailable"},
        )


__all__ = ["ProductCoreFixedBundleLabelReader"]
