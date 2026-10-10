"""Pure Product Revision traversal for frozen fixed-bundle picking evidence."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from core.v2 import Product


def project_component_specs(
    product: Product,
    allocation: object,
    components: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Match bundle SKUs to Style/Variant facts and media in one frozen Product."""
    if not isinstance(product, Product) or getattr(allocation, "product_key", None) != product.product_key:
        raise ValueError("frozen product and SKU allocation identities must match")
    assignments = getattr(allocation, "assignments", None)
    if not isinstance(assignments, Sequence) or isinstance(assignments, (str, bytes)):
        raise ValueError("SKU allocation assignments are unavailable")
    assignments_by_sku: dict[str, str] = {}
    for assignment in assignments:
        sku = getattr(assignment, "internal_sku", None)
        variant_id = getattr(assignment, "variant_id", None)
        if not isinstance(sku, str) or not isinstance(variant_id, str) or sku in assignments_by_sku:
            raise ValueError("SKU allocation identity is invalid")
        assignments_by_sku[sku] = variant_id

    variants: dict[str, tuple[object, object]] = {}
    for style in product.styles:
        for variant in style.variants:
            if variant.variant_id in variants:
                raise ValueError("frozen Product contains a duplicate variant identity")
            variants[variant.variant_id] = (style, variant)

    result: list[dict[str, Any]] = []
    for component in components:
        sku = component.get("internal_sku")
        quantity = component.get("quantity")
        if not isinstance(sku, str) or type(quantity) is not int or quantity < 1:
            raise ValueError("bundle component identity is invalid")
        variant_id = assignments_by_sku.get(sku)
        match = variants.get(variant_id) if variant_id is not None else None
        if match is None:
            result.append({
                "internal_sku": sku,
                "quantity_per_set": quantity,
                "style_name": None,
                "variant_name": None,
                "color": None,
                "size": None,
                "reference_media_sha256s": [],
                "spec_status": "variant_unavailable",
            })
            continue
        style, variant = match
        style_name = getattr(getattr(style, "name", None), "value", None)
        variant_name = getattr(getattr(variant, "name", None), "value", None)
        media = [ref.sha256 for ref in variant.detail_media_refs]
        result.append({
            "internal_sku": sku,
            "quantity_per_set": quantity,
            "style_name": style_name if isinstance(style_name, str) else None,
            "variant_name": variant_name if isinstance(variant_name, str) else None,
            "color": variant.dimensions.color,
            "size": variant.dimensions.size,
            "reference_media_sha256s": media,
            "spec_status": "available",
        })
    return result


__all__ = ["project_component_specs"]
