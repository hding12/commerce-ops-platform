"""Channel-neutral invariants for virtual sales packaging."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence


MIN_UNITS_PER_SALE = 2
MAX_UNITS_PER_SALE = 2_147_483_647


def validate_units_per_sale(value: object) -> int:
    """Return an exact supported integer; bool and lossy numeric coercions fail."""
    if type(value) is not int:
        raise ValueError("units_per_sale must be an integer")
    if not MIN_UNITS_PER_SALE <= value <= MAX_UNITS_PER_SALE:
        raise ValueError("units_per_sale is outside the supported range")
    return value


def validate_internal_skus(values: object) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence) or not values:
        raise ValueError("internal_skus must be a non-empty sequence")
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise ValueError("internal_skus contains an invalid value")
        if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f for ch in value):
            raise ValueError("internal_skus contains an invalid value")
        if value in seen:
            raise ValueError("internal_skus must be unique")
        seen.add(value)
        result.append(value)
    return tuple(sorted(result))


@dataclass(frozen=True, slots=True)
class BundleComponent:
    """One concrete SKU and its per-sale quantity in a fixed bundle."""

    internal_sku: str
    quantity: int

    def __post_init__(self) -> None:
        # Reuse the established SKU token rules without introducing a second grammar.
        validate_internal_skus((self.internal_sku,))
        if type(self.quantity) is not int or not 1 <= self.quantity <= MAX_UNITS_PER_SALE:
            raise ValueError("bundle component quantity must be a positive supported integer")

    def to_public(self) -> dict[str, object]:
        return {"internal_sku": self.internal_sku, "quantity": self.quantity}


def validate_bundle_components(values: object) -> tuple[BundleComponent, ...]:
    """Validate a non-empty, unique-SKU component sequence and return SKU-sorted values."""
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence) or not values:
        raise ValueError("bundle components must be a non-empty sequence")
    components: list[BundleComponent] = []
    seen: set[str] = set()
    total = 0
    for value in values:
        if isinstance(value, BundleComponent):
            component = value
        elif isinstance(value, dict) and set(value) == {"internal_sku", "quantity"}:
            component = BundleComponent(value["internal_sku"], value["quantity"])
        else:
            raise ValueError("bundle component must contain internal_sku and quantity")
        if component.internal_sku in seen:
            raise ValueError("bundle component SKUs must be unique")
        seen.add(component.internal_sku)
        total += component.quantity
        if total > MAX_UNITS_PER_SALE:
            raise ValueError("bundle quantity is outside the supported range")
        components.append(component)
    if total < MIN_UNITS_PER_SALE:
        raise ValueError("bundle total quantity must be at least two")
    return tuple(sorted(components, key=lambda item: item.internal_sku))


@dataclass(frozen=True, slots=True)
class FixedBundleComposition:
    """Immutable fixed composition for a sale spanning one or more concrete SKUs."""

    components: tuple[BundleComponent, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "components", validate_bundle_components(self.components))

    @property
    def units_per_sale(self) -> int:
        return sum(component.quantity for component in self.components)

    def to_public(self) -> list[dict[str, object]]:
        return [component.to_public() for component in self.components]

    def required_base_units(self, sale_quantity: object) -> dict[str, int]:
        return required_base_units(self.components, sale_quantity)


def required_base_units(components: object, sale_quantity: object) -> dict[str, int]:
    """Calculate per-SKU base units, rejecting quantities beyond the supported bound."""
    if type(sale_quantity) is not int or sale_quantity < 0:
        raise ValueError("sale quantity must be a non-negative integer")
    composition = validate_bundle_components(components)
    result: dict[str, int] = {}
    total = 0
    for component in composition:
        units = component.quantity * sale_quantity
        if units > MAX_UNITS_PER_SALE:
            raise ValueError("required base units are outside the supported range")
        total += units
        if total > MAX_UNITS_PER_SALE:
            raise ValueError("required base units are outside the supported range")
        result[component.internal_sku] = units
    return result


@dataclass(frozen=True, slots=True)
class SalesPackaging:
    packaging_id: str
    product_key: str
    units_per_sale: int
    internal_skus: tuple[str, ...]
    hero_version_id: str | None
    active: bool
    version: int

    def __post_init__(self) -> None:
        if not isinstance(self.packaging_id, str) or not self.packaging_id.strip():
            raise ValueError("packaging_id is required")
        if not isinstance(self.product_key, str) or not self.product_key.strip():
            raise ValueError("product_key is required")
        validate_units_per_sale(self.units_per_sale)
        object.__setattr__(self, "internal_skus", validate_internal_skus(self.internal_skus))
        if self.hero_version_id is not None and (not isinstance(self.hero_version_id, str) or not self.hero_version_id.strip()):
            raise ValueError("hero_version_id must be a non-empty string or None")
        if not isinstance(self.active, bool):
            raise ValueError("active must be a bool")
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise ValueError("version must be a positive integer")

    def to_public(self) -> dict[str, object]:
        return {
            "packaging_id": self.packaging_id,
            "product_key": self.product_key,
            "units_per_sale": self.units_per_sale,
            "internal_skus": list(self.internal_skus),
            "hero_version_id": self.hero_version_id,
            "active": self.active,
            "version": self.version,
        }


__all__ = [
    "MAX_UNITS_PER_SALE",
    "MIN_UNITS_PER_SALE",
    "BundleComponent",
    "FixedBundleComposition",
    "SalesPackaging",
    "required_base_units",
    "validate_bundle_components",
    "validate_internal_skus",
    "validate_units_per_sale",
]
