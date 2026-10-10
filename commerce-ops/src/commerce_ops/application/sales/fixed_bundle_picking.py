"""Build read-only fixed-bundle picking details from the frozen source Revision."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Protocol


class ProductRevisionReader(Protocol):
    def get(self, product_key: str, revision_id: str) -> object | None: ...


class SkuAllocationReader(Protocol):
    def get_product_allocation(self, product_key: str) -> object | None: ...


class ComponentSpecProjector(Protocol):
    def __call__(
        self,
        product: object,
        allocation: object,
        components: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]: ...


class FixedBundlePickingProjection:
    """Enrich sales bundle lines with immutable source-Revision SKU evidence."""

    __slots__ = ("_products", "_sku_allocations", "_component_projector")

    def __init__(
        self,
        *,
        products: ProductRevisionReader,
        sku_allocations: SkuAllocationReader,
        component_projector: ComponentSpecProjector,
    ) -> None:
        if not callable(getattr(products, "get", None)) or not callable(
            getattr(sku_allocations, "get_product_allocation", None)
        ) or not callable(component_projector):
            raise TypeError("fixed-bundle picking readers are invalid")
        self._products = products
        self._sku_allocations = sku_allocations
        self._component_projector = component_projector

    def project_items(self, items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        product_cache: dict[tuple[str, str], object | None] = {}
        allocation_cache: dict[str, object | None] = {}
        projected: list[dict[str, Any]] = []
        for item in items:
            row = dict(item)
            facts = item.get("bundle_facts")
            if not isinstance(facts, Mapping) or not isinstance(facts.get("components"), Sequence):
                projected.append(row)
                continue
            components = [part for part in facts["components"] if isinstance(part, Mapping)]
            fallback = [_fallback_component(part, facts.get("sold_quantity")) for part in components]
            product_key = item.get("bundle_product_key")
            revision_id = item.get("bundle_source_revision_id")
            if not isinstance(product_key, str) or not product_key or not isinstance(revision_id, str) or not revision_id:
                row["bundle_components"] = fallback
                row["bundle_spec_status"] = "source_revision_unavailable"
                projected.append(row)
                continue
            cache_key = (product_key, revision_id)
            try:
                if cache_key not in product_cache:
                    product_cache[cache_key] = self._products.get(product_key, revision_id)
                product = product_cache[cache_key]
                if product is None:
                    row["bundle_components"] = fallback
                    row["bundle_spec_status"] = "source_revision_unavailable"
                    projected.append(row)
                    continue
                if product_key not in allocation_cache:
                    allocation_cache[product_key] = self._sku_allocations.get_product_allocation(product_key)
                allocation = allocation_cache[product_key]
                if allocation is None:
                    row["bundle_components"] = fallback
                    row["bundle_spec_status"] = "sku_assignment_unavailable"
                    projected.append(row)
                    continue
                specs = self._component_projector(product, allocation, components)
                enriched = []
                for spec in specs:
                    enriched.append({
                        **spec,
                        "issue_quantity": int(spec["quantity_per_set"]) * int(facts.get("sold_quantity", 0)),
                    })
                row["bundle_components"] = enriched
                row["bundle_spec_status"] = (
                    "available" if all(component["spec_status"] == "available" for component in enriched)
                    else "component_mapping_incomplete"
                )
            except Exception:  # Revision corruption/unavailable readers must not blank the Sales page.
                row["bundle_components"] = fallback
                row["bundle_spec_status"] = "source_revision_unavailable"
            projected.append(row)
        return projected


def _fallback_component(component: Mapping[str, Any], sold_quantity: object) -> dict[str, Any]:
    per_set = component.get("quantity")
    sold = sold_quantity if type(sold_quantity) is int and sold_quantity >= 0 else 0
    quantity = per_set if type(per_set) is int and per_set > 0 else None
    return {
        "internal_sku": component.get("internal_sku"),
        "quantity_per_set": quantity,
        "issue_quantity": quantity * sold if quantity is not None else None,
        "style_name": None,
        "variant_name": None,
        "color": None,
        "size": None,
        "reference_media_sha256s": [],
        "spec_status": "awaiting_verification",
    }


__all__ = [
    "ComponentSpecProjector",
    "FixedBundlePickingProjection",
    "ProductRevisionReader",
    "SkuAllocationReader",
]
