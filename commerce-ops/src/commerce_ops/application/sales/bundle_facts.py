"""Immutable, channel-snapshot-derived facts for fixed-bundle sales.

This module does not resolve current product structure or mutate inventory. It
normalizes the already-confirmed frozen composition supplied by the channel
snapshot, then provides deterministic quantities, cost totals, and a fingerprint
for the sales inventory repository to persist atomically.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any

from core.sales_packaging import (
    MAX_UNITS_PER_SALE,
    BundleComponent,
    FixedBundleComposition,
    validate_bundle_components,
)

_SQLITE_INT_MAX = 9_223_372_036_854_775_807
_TOKEN_RE = re.compile(r"[^\s\x00-\x1f\x7f]+\Z")


def _token(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or _TOKEN_RE.fullmatch(value) is None:
        raise ValueError(f"{field} must be a non-empty identity token")
    return value


def _positive_int(value: object, field: str, *, maximum: int = MAX_UNITS_PER_SALE) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"{field} must be an integer between 1 and {maximum}")
    return value


def _aware_utc(value: object, field: str) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{field} must be a timezone-aware datetime") from exc
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _datetime_text(value: datetime) -> str:
    # Match the inventory cost ledger's canonical UTC representation.
    return value.isoformat(timespec="microseconds")


@dataclass(frozen=True, slots=True)
class BundleComponentCost:
    """Historical CLP cost fact for one component SKU.

    Pass ``None`` in ``component_costs`` when the cost is absent. A present
    record must carry its complete identity, effective time, and amount; zero is
    a valid amount and is kept distinct from an absent record.
    """

    internal_sku: str
    cost_record_id: str
    effective_at: datetime
    amount_clp: int
    currency: str = "CLP"

    def __post_init__(self) -> None:
        object.__setattr__(self, "internal_sku", _token(self.internal_sku, "internal_sku"))
        object.__setattr__(self, "cost_record_id", _token(self.cost_record_id, "cost_record_id"))
        object.__setattr__(self, "effective_at", _aware_utc(self.effective_at, "effective_at"))
        if type(self.amount_clp) is not int or not 0 <= self.amount_clp <= _SQLITE_INT_MAX:
            raise ValueError("amount_clp must be an integer within the CLP storage range")
        if self.currency != "CLP":
            raise ValueError("bundle component cost currency must be CLP")

    @classmethod
    def from_value(cls, internal_sku: str, value: object) -> BundleComponentCost | None:
        if value is None:
            return None
        if isinstance(value, cls):
            if value.internal_sku != internal_sku:
                raise ValueError("component cost SKU does not match its component")
            return value
        if not isinstance(value, Mapping):
            raise ValueError("component cost must be a mapping or None")
        allowed = {"internal_sku", "cost_record_id", "effective_at", "amount_clp", "currency"}
        if set(value) - allowed or not {"cost_record_id", "effective_at", "amount_clp"} <= set(value):
            raise ValueError("component cost fields are invalid")
        if value.get("internal_sku", internal_sku) != internal_sku:
            raise ValueError("component cost SKU does not match its component")
        return cls(
            internal_sku=internal_sku,
            cost_record_id=value["cost_record_id"],  # type: ignore[arg-type]
            effective_at=value["effective_at"],  # type: ignore[arg-type]
            amount_clp=value["amount_clp"],  # type: ignore[arg-type]
            currency=value.get("currency", "CLP"),  # type: ignore[arg-type]
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "internal_sku": self.internal_sku,
            "cost_record_id": self.cost_record_id,
            "effective_at": _datetime_text(self.effective_at),
            "amount_clp": self.amount_clp,
            "currency": self.currency,
        }


def _normalize_components(value: object) -> FixedBundleComposition:
    raw: object = value.components if isinstance(value, FixedBundleComposition) else value
    try:
        components = validate_bundle_components(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("fixed-bundle components are invalid") from exc
    if isinstance(components, (str, bytes)) or not isinstance(components, Sequence) or not components:
        raise ValueError("fixed-bundle components must be a non-empty sequence")
    for component in components:
        if not isinstance(component, BundleComponent):
            raise ValueError("fixed-bundle component validator returned an invalid value")
        _token(component.internal_sku, "internal_sku")
        _positive_int(component.quantity, "component quantity")
    try:
        return FixedBundleComposition(tuple(components))
    except (TypeError, ValueError) as exc:
        raise ValueError("fixed-bundle components are invalid") from exc


def _canonical_json(value: Mapping[str, object]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True, slots=True)
class SalesBundleFacts:
    """Frozen bundle facts for one platform order item.

    ``components`` is always derived by product-core's fixed-bundle validator;
    no current Product lookup participates. ``component_costs`` is aligned to
    the SKU-sorted component tuple and may contain ``None`` for missing costs.
    """

    sale_identity: str
    packaging_id: str
    packaging_version: int
    name: str
    composition: FixedBundleComposition
    sold_quantity: int
    listing_key: str
    member_key: str
    plan_id: str
    snapshot_seq: int
    component_costs: tuple[BundleComponentCost | None, ...]

    def __post_init__(self) -> None:
        for field in ("sale_identity", "packaging_id", "listing_key", "member_key", "plan_id"):
            _token(getattr(self, field), field)
        _positive_int(self.packaging_version, "packaging_version")
        _positive_int(self.sold_quantity, "sold_quantity")
        _positive_int(self.snapshot_seq, "snapshot_seq")
        if (not isinstance(self.name, str) or not self.name.strip() or self.name != self.name.strip()
                or any(ord(char) < 0x20 or ord(char) == 0x7f for char in self.name)):
            raise ValueError("name must be non-empty text without control characters")
        composition = _normalize_components(self.composition)
        if composition != self.composition:
            object.__setattr__(self, "composition", composition)
        if isinstance(self.component_costs, (str, bytes)) or not isinstance(self.component_costs, Sequence):
            raise ValueError("component_costs must be a sequence")
        costs = tuple(self.component_costs)
        object.__setattr__(self, "component_costs", costs)
        if len(costs) != len(composition.components):
            raise ValueError("component cost facts must align with bundle components")
        for component, cost in zip(composition.components, costs, strict=True):
            if cost is not None and (not isinstance(cost, BundleComponentCost) or cost.internal_sku != component.internal_sku):
                raise ValueError("component cost fact does not match its bundle component")
        # Validate both quantity and aggregate monetary ranges at construction,
        # so no caller can create an invalid snapshot and defer failure to use.
        composition.required_base_units(self.sold_quantity)
        _ = self.total_cost_clp

    @classmethod
    def create(
        cls,
        *,
        sale_identity: object,
        packaging_id: object,
        packaging_version: object,
        name: object,
        components: object,
        sold_quantity: object,
        listing_key: object,
        member_key: object,
        plan_id: object,
        snapshot_seq: object,
        component_costs: Mapping[str, object] | None = None,
    ) -> SalesBundleFacts:
        composition = _normalize_components(components)
        normalized_components = composition.components
        if component_costs is None:
            cost_map: Mapping[str, object] = {}
        elif isinstance(component_costs, Mapping):
            cost_map = component_costs
        else:
            raise ValueError("component_costs must be a mapping or None")
        expected_skus = {component.internal_sku for component in normalized_components}
        if any(not isinstance(sku, str) for sku in cost_map) or set(cost_map) - expected_skus:
            raise ValueError("component cost facts contain an unknown SKU")
        normalized_costs = tuple(
            BundleComponentCost.from_value(component.internal_sku, cost_map.get(component.internal_sku))
            for component in normalized_components
        )
        if not isinstance(name, str) or not name.strip() or name != name.strip() or any(ord(char) < 0x20 or ord(char) == 0x7f for char in name):
            raise ValueError("name must be non-empty text without control characters")
        return cls(
            sale_identity=_token(sale_identity, "sale_identity"),
            packaging_id=_token(packaging_id, "packaging_id"),
            packaging_version=_positive_int(packaging_version, "packaging_version"),
            name=name,
            composition=composition,
            sold_quantity=_positive_int(sold_quantity, "sold_quantity"),
            listing_key=_token(listing_key, "listing_key"),
            member_key=_token(member_key, "member_key"),
            plan_id=_token(plan_id, "plan_id"),
            snapshot_seq=_positive_int(snapshot_seq, "snapshot_seq"),
            component_costs=normalized_costs,
        )

    @property
    def required_inventory(self) -> dict[str, int]:
        return self.composition.required_base_units(self.sold_quantity)

    @property
    def component_cost_lines_clp(self) -> dict[str, int | None]:
        lines: dict[str, int | None] = {}
        for component, cost in zip(self.composition.components, self.component_costs, strict=True):
            if cost is None:
                lines[component.internal_sku] = None
                continue
            line_total = cost.amount_clp * component.quantity * self.sold_quantity
            if line_total > _SQLITE_INT_MAX:
                raise ValueError("bundle component cost exceeds the CLP storage range")
            lines[component.internal_sku] = line_total
        return lines

    @property
    def total_cost_clp(self) -> int | None:
        lines = self.component_cost_lines_clp
        if any(amount is None for amount in lines.values()):
            return None
        total = 0
        for amount in lines.values():
            assert amount is not None
            if amount > _SQLITE_INT_MAX - total:
                raise ValueError("bundle cost total exceeds the CLP storage range")
            total += amount
        return total

    @property
    def missing_cost_skus(self) -> tuple[str, ...]:
        return tuple(
            component.internal_sku
            for component, cost in zip(self.composition.components, self.component_costs, strict=True)
            if cost is None
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "sale_identity": self.sale_identity,
            "packaging_id": self.packaging_id,
            "packaging_version": self.packaging_version,
            "name": self.name,
            "components": self.composition.to_public(),
            "sold_quantity": self.sold_quantity,
            "listing_key": self.listing_key,
            "member_key": self.member_key,
            "plan_id": self.plan_id,
            "snapshot_seq": self.snapshot_seq,
            "component_costs": [cost.to_dict() if cost is not None else None for cost in self.component_costs],
        }

    def to_json(self) -> str:
        return _canonical_json(self.to_dict())

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(self.to_json().encode("utf-8")).hexdigest()

    @classmethod
    def from_dict(cls, value: object) -> SalesBundleFacts:
        if not isinstance(value, Mapping):
            raise ValueError("sales bundle facts must be a mapping")
        expected = {
            "sale_identity", "packaging_id", "packaging_version", "name", "components",
            "sold_quantity", "listing_key", "member_key", "plan_id", "snapshot_seq", "component_costs",
        }
        if set(value) != expected:
            raise ValueError("sales bundle fact fields are invalid")
        raw_costs = value["component_costs"]
        raw_components = value["components"]
        if isinstance(raw_components, (str, bytes)) or not isinstance(raw_components, Sequence):
            raise ValueError("sales bundle components are invalid")
        if isinstance(raw_costs, (str, bytes)) or not isinstance(raw_costs, Sequence) or len(raw_costs) != len(raw_components):
            raise ValueError("sales bundle component costs are invalid")
        # Validate raw components once, then align serialized costs by their
        # canonical SKU order before rebuilding through the shared factory.
        decoded_costs: dict[str, object] = {}
        if len(raw_costs) != len(raw_components):
            raise ValueError("sales bundle component costs are invalid")
        for raw_component, raw_cost in zip(raw_components, raw_costs, strict=True):
            if not isinstance(raw_component, Mapping) or not isinstance(raw_component.get("internal_sku"), str):
                raise ValueError("sales bundle components are invalid")
            decoded_costs[raw_component["internal_sku"]] = raw_cost
        return cls.create(
            sale_identity=value["sale_identity"],
            packaging_id=value["packaging_id"],
            packaging_version=value["packaging_version"],
            name=value["name"],
            components=raw_components,
            sold_quantity=value["sold_quantity"],
            listing_key=value["listing_key"],
            member_key=value["member_key"],
            plan_id=value["plan_id"],
            snapshot_seq=value["snapshot_seq"],
            component_costs=decoded_costs,
        )

    @classmethod
    def from_json(cls, value: object) -> SalesBundleFacts:
        if not isinstance(value, str):
            raise ValueError("sales bundle fact JSON must be text")

        def reject_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
            result: dict[str, object] = {}
            for key, item in pairs:
                if key in result:
                    raise ValueError("sales bundle fact JSON contains duplicate keys")
                result[key] = item
            return result

        try:
            decoded = json.loads(value, object_pairs_hook=reject_duplicates,
                                 parse_constant=lambda _token: (_ for _ in ()).throw(ValueError("invalid number")))
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("sales bundle fact JSON is invalid") from exc
        return cls.from_dict(decoded)


__all__ = ["BundleComponentCost", "SalesBundleFacts"]
