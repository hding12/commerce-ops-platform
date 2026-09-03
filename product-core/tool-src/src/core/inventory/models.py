"""Immutable domain models for inventory operations."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Final, Mapping, TypeVar


ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        "invalid_request",
        "unknown_product",
        "unknown_variant",
        "invalid_delta",
        "negative_inventory",
        "invalid_reason",
        "idempotency_conflict",
        "concurrency_conflict",
        "inventory_not_initialized",
        "inventory_integrity_error",
        "internal_error",
    }
)

RECONCILE_ACTION_KINDS: Final[frozenset[str]] = frozenset(
    {"create", "archive", "restore", "block_nonzero"}
)


class Direction(str, Enum):
    """The direction in which an inventory movement changes stock."""

    INCREASE = "increase"
    DECREASE = "decrease"


class Reason(str, Enum):
    """The business reason for an inventory movement."""

    OPENING_BALANCE = "opening_balance"
    PURCHASE_RECEIPT = "purchase_receipt"
    CUSTOMER_RETURN = "customer_return"
    STOCK_COUNT = "stock_count"
    MANUAL_CORRECTION = "manual_correction"
    DAMAGE = "damage"
    LOSS = "loss"
    OTHER = "other"

    @property
    def label(self) -> str:
        return _REASON_LABELS[self]


_REASON_LABELS: Final[Mapping[Reason, str]] = {
    Reason.OPENING_BALANCE: "期初库存",
    Reason.PURCHASE_RECEIPT: "采购入库",
    Reason.CUSTOMER_RETURN: "客户退回",
    Reason.STOCK_COUNT: "盘点调整",
    Reason.MANUAL_CORRECTION: "人工修正",
    Reason.DAMAGE: "破损",
    Reason.LOSS: "丢失",
    Reason.OTHER: "其他",
}


class InventoryError(Exception):
    """A stable, structured error exposed by the inventory domain."""

    __slots__ = ("_code", "_message", "_details")

    def __init__(
        self,
        code: str,
        message: str,
        details: Mapping[str, object] | None = None,
    ) -> None:
        _require_text(code, "code")
        if code not in ERROR_CODES:
            raise ValueError(f"unknown inventory error code: {code}")
        _require_text(message, "message")
        if details is not None and not isinstance(details, Mapping):
            raise TypeError("details must be a mapping")

        self._code = code
        self._message = message
        self._details = MappingProxyType(dict(details or {}))
        super().__init__(self._format_message())

    @property
    def code(self) -> str:
        return self._code

    @property
    def message(self) -> str:
        return self._message

    @property
    def details(self) -> Mapping[str, object]:
        return self._details

    def _format_message(self) -> str:
        return f"{self._code}: {self._message}"

    def __str__(self) -> str:
        return self._format_message()


EnumT = TypeVar("EnumT", bound=Enum)


def _require_text(value: str, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")


def _require_string(value: str, field_name: str) -> None:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")


def _require_optional_text(value: str | None, field_name: str) -> None:
    if value is not None:
        _require_text(value, field_name)


def _require_integer(value: int, field_name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer")


def _require_non_negative(value: int, field_name: str) -> None:
    _require_integer(value, field_name)
    if value < 0:
        raise ValueError(f"{field_name} must be >= 0")


def _require_positive(value: int, field_name: str) -> None:
    _require_integer(value, field_name)
    if value <= 0:
        raise ValueError(f"{field_name} must be > 0")


def _coerce_enum(enum_type: type[EnumT], value: EnumT | str, field_name: str) -> EnumT:
    if isinstance(value, enum_type):
        return value
    if not isinstance(value, str):
        raise ValueError(f"{field_name} is invalid")
    try:
        return enum_type(value)
    except ValueError as exc:
        raise ValueError(f"{field_name} is invalid") from exc


@dataclass(frozen=True, slots=True)
class CanonicalVariant:
    """The stable product and variant identity used by inventory."""

    product_key: str
    style_key: str
    variant_key: str
    style_label: str
    color_key: str
    color_label: str
    size_key: str
    size_label: str
    axes: Mapping[str, str]
    style_sort_order: int
    color_sort_order: int
    variant_sort_order: int

    def __post_init__(self) -> None:
        _require_text(self.product_key, "product_key")
        _require_text(self.style_key, "style_key")
        _require_text(self.variant_key, "variant_key")
        _require_string(self.style_label, "style_label")
        _require_text(self.color_key, "color_key")
        _require_string(self.color_label, "color_label")
        _require_text(self.size_key, "size_key")
        _require_string(self.size_label, "size_label")
        if not isinstance(self.axes, Mapping):
            raise TypeError("axes must be a mapping")
        axes = dict(self.axes)
        for axis_key, axis_value in axes.items():
            _require_text(axis_key, "axes key")
            _require_string(axis_value, "axes value")
        object.__setattr__(self, "axes", MappingProxyType(axes))
        _require_non_negative(self.style_sort_order, "style_sort_order")
        _require_non_negative(self.color_sort_order, "color_sort_order")
        _require_non_negative(self.variant_sort_order, "variant_sort_order")


@dataclass(frozen=True, slots=True)
class InventoryBalance:
    """The current on-hand quantity for one canonical variant."""

    product_key: str
    style_key: str
    variant_key: str
    on_hand: int
    status: str
    archived_at: str | None
    revision: int
    updated_at: str

    def __post_init__(self) -> None:
        _require_text(self.product_key, "product_key")
        _require_text(self.style_key, "style_key")
        _require_text(self.variant_key, "variant_key")
        _require_non_negative(self.on_hand, "on_hand")
        _require_string(self.status, "status")
        if self.status not in {"active", "archived"}:
            raise ValueError("status must be active or archived")
        if self.status == "active" and self.archived_at is not None:
            raise ValueError("active balance cannot have archived_at")
        if self.status == "archived":
            _require_optional_text(self.archived_at, "archived_at")
            if self.archived_at is None:
                raise ValueError("archived balance must have archived_at")
        elif self.archived_at is not None:
            _require_optional_text(self.archived_at, "archived_at")
        _require_positive(self.revision, "revision")
        _require_text(self.updated_at, "updated_at")


@dataclass(frozen=True, slots=True)
class InventoryMovement:
    """An immutable inventory change with a locally verifiable balance formula."""

    movement_id: str
    product_key: str
    style_key: str
    variant_key: str
    delta: int
    direction: Direction
    reason: Reason
    quantity_before: int
    quantity_after: int
    note: str | None
    actor: str
    idempotency_key: str
    occurred_at: str
    revision_after: int

    def __post_init__(self) -> None:
        _require_text(self.movement_id, "movement_id")
        _require_text(self.product_key, "product_key")
        _require_text(self.style_key, "style_key")
        _require_text(self.variant_key, "variant_key")
        _require_positive(self.delta, "delta")
        object.__setattr__(self, "direction", _coerce_enum(Direction, self.direction, "direction"))
        object.__setattr__(self, "reason", _coerce_enum(Reason, self.reason, "reason"))
        _require_non_negative(self.quantity_before, "quantity_before")
        _require_non_negative(self.quantity_after, "quantity_after")
        _require_optional_text(self.note, "note")
        _require_text(self.actor, "actor")
        _require_text(self.idempotency_key, "idempotency_key")
        _require_text(self.occurred_at, "occurred_at")
        _require_positive(self.revision_after, "revision_after")

        expected_after = (
            self.quantity_before + self.delta
            if self.direction is Direction.INCREASE
            else self.quantity_before - self.delta
        )
        if self.quantity_after != expected_after:
            raise ValueError("quantity_after does not match quantity_before, delta, and direction")


@dataclass(frozen=True, slots=True)
class InventoryAdjustmentResult:
    """The balance and movement returned by an inventory adjustment."""

    movement: InventoryMovement
    balance: InventoryBalance
    replayed: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.balance, InventoryBalance):
            raise TypeError("balance must be an InventoryBalance")
        if not isinstance(self.movement, InventoryMovement):
            raise TypeError("movement must be an InventoryMovement")
        if not isinstance(self.replayed, bool):
            raise TypeError("replayed must be a boolean")
        movement_identity = (
            self.movement.product_key,
            self.movement.style_key,
            self.movement.variant_key,
        )
        balance_identity = (
            self.balance.product_key,
            self.balance.style_key,
            self.balance.variant_key,
        )
        if movement_identity != balance_identity:
            raise ValueError("movement and balance identity must match")
        if self.movement.quantity_after != self.balance.on_hand:
            raise ValueError("movement quantity_after must match balance on_hand")
        if self.movement.revision_after != self.balance.revision:
            raise ValueError("movement revision_after must match balance revision")


@dataclass(frozen=True, slots=True)
class InventoryReconcileAction:
    """One lightweight action proposed by inventory reconciliation."""

    kind: str
    product_key: str
    style_key: str
    variant_key: str
    on_hand: int = 0

    def __post_init__(self) -> None:
        _require_text(self.kind, "kind")
        if self.kind not in RECONCILE_ACTION_KINDS:
            raise ValueError(f"kind must be one of {sorted(RECONCILE_ACTION_KINDS)}")
        _require_text(self.product_key, "product_key")
        _require_text(self.style_key, "style_key")
        _require_text(self.variant_key, "variant_key")
        _require_non_negative(self.on_hand, "on_hand")


@dataclass(frozen=True, slots=True)
class InventoryReconcileReport:
    """An immutable collection of reconciliation actions."""

    actions: tuple[InventoryReconcileAction, ...]

    def __post_init__(self) -> None:
        actions = tuple(self.actions)
        if any(not isinstance(action, InventoryReconcileAction) for action in actions):
            raise TypeError("actions must contain InventoryReconcileAction values")
        object.__setattr__(self, "actions", actions)

    @property
    def blocking(self) -> bool:
        return any(action.kind == "block_nonzero" for action in self.actions)


__all__ = [
    "CanonicalVariant",
    "Direction",
    "ERROR_CODES",
    "InventoryAdjustmentResult",
    "InventoryBalance",
    "InventoryError",
    "InventoryMovement",
    "InventoryReconcileAction",
    "InventoryReconcileReport",
    "RECONCILE_ACTION_KINDS",
    "Reason",
]
