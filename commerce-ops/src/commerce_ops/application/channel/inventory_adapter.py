"""渠道库存窄能力：只读观测与精确数量写入，不复用通用 Listing Update。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Protocol, runtime_checkable

from commerce_ops.application.contracts.dto import ensure_aware_datetime


@dataclass(frozen=True, slots=True, repr=False)
class InventoryChannelRead:
    status: str
    quantity: int | None
    external_listing_id: str | None
    external_member_id: str | None
    observed_at: datetime
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.status not in {"ok", "unpublished", "error", "unsupported", "blocked"}:
            raise ValueError("invalid inventory read status")
        if self.quantity is not None and (isinstance(self.quantity, bool) or not isinstance(self.quantity, int) or self.quantity < 0):
            raise ValueError("invalid inventory quantity")
        if self.status == "ok" and (self.quantity is None or not self.external_listing_id):
            raise ValueError("a successful inventory read requires quantity and listing identity")
        object.__setattr__(self, "observed_at", ensure_aware_datetime(self.observed_at, field="observed_at"))


@dataclass(frozen=True, slots=True, repr=False)
class InventoryChannelWrite:
    outcome: str
    external_listing_id: str | None
    external_member_id: str | None
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.outcome not in {"accepted", "rejected", "unknown", "unsupported"}:
            raise ValueError("invalid inventory write outcome")
        if self.outcome == "accepted" and not self.external_listing_id:
            raise ValueError("an accepted inventory write requires listing identity")


@runtime_checkable
class InventoryChannelAdapter(Protocol):
    def read_inventory_quantity(self, account: object, listing: object, internal_sku: str) -> InventoryChannelRead: ...
    def write_inventory_quantity(self, account: object, listing: object, internal_sku: str, quantity: int, *, expected_quantity: int) -> InventoryChannelWrite: ...
    def read_fixed_bundle_inventory_quantity(self, account: object, listing: object, member: object, frozen_mapping: Mapping[str, object]) -> InventoryChannelRead: ...
    def write_fixed_bundle_inventory_quantity(self, account: object, listing: object, member: object, frozen_mapping: Mapping[str, object], quantity: int, *, expected_quantity: int) -> InventoryChannelWrite: ...


__all__ = ["InventoryChannelRead", "InventoryChannelWrite", "InventoryChannelAdapter"]
