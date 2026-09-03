from dataclasses import FrozenInstanceError, fields
from types import MappingProxyType

import pytest

from core.inventory import (
    CanonicalVariant,
    Direction,
    ERROR_CODES,
    InventoryAdjustmentResult,
    InventoryBalance,
    InventoryError,
    InventoryMovement,
    InventoryReconcileAction,
    InventoryReconcileReport,
    RECONCILE_ACTION_KINDS,
    Reason,
)


def make_variant(**overrides) -> CanonicalVariant:
    values = {
        "product_key": "product-1",
        "style_key": "style-1",
        "variant_key": "variant-1",
        "style_label": "T-Shirt",
        "color_key": "red",
        "color_label": "Red",
        "size_key": "m",
        "size_label": "M",
        "axes": {"color": "red", "size": "m"},
        "style_sort_order": 0,
        "color_sort_order": 1,
        "variant_sort_order": 2,
    }
    values.update(overrides)
    return CanonicalVariant(**values)


def make_balance(**overrides) -> InventoryBalance:
    values = {
        "product_key": "product-1",
        "style_key": "style-1",
        "variant_key": "variant-1",
        "on_hand": 7,
        "status": "active",
        "archived_at": None,
        "revision": 2,
        "updated_at": "2026-08-31T01:00:00Z",
    }
    values.update(overrides)
    return InventoryBalance(**values)


def make_movement(**overrides) -> InventoryMovement:
    values = {
        "movement_id": "movement-1",
        "product_key": "product-1",
        "style_key": "style-1",
        "variant_key": "variant-1",
        "delta": 5,
        "direction": Direction.INCREASE,
        "reason": Reason.PURCHASE_RECEIPT,
        "quantity_before": 2,
        "quantity_after": 7,
        "note": None,
        "actor": "operator-1",
        "idempotency_key": "request-1",
        "occurred_at": "2026-08-31T01:00:00Z",
        "revision_after": 2,
    }
    values.update(overrides)
    return InventoryMovement(**values)


def test_reason_values_labels_and_unique_enum_members() -> None:
    expected = {
        "opening_balance": "期初库存",
        "purchase_receipt": "采购入库",
        "customer_return": "客户退回",
        "stock_count": "盘点调整",
        "manual_correction": "人工修正",
        "damage": "破损",
        "loss": "丢失",
        "other": "其他",
    }

    assert {reason.value: reason.label for reason in Reason} == expected
    assert set(Reason.__members__) == {
        "OPENING_BALANCE",
        "PURCHASE_RECEIPT",
        "CUSTOMER_RETURN",
        "STOCK_COUNT",
        "MANUAL_CORRECTION",
        "DAMAGE",
        "LOSS",
        "OTHER",
    }
    assert set(Direction.__members__) == {"INCREASE", "DECREASE"}
    assert not hasattr(Reason, "opening_balance")
    assert not hasattr(Direction, "increase")
    assert Direction("increase") is Direction.INCREASE
    assert Reason("purchase_receipt") is Reason.PURCHASE_RECEIPT


def test_inventory_error_is_structured_stable_and_read_only() -> None:
    source_details = {"field": "delta"}
    error = InventoryError("invalid_request", "请求无效", source_details)
    source_details["changed"] = True

    assert error.code == "invalid_request"
    assert error.message == "请求无效"
    assert isinstance(error.details, MappingProxyType)
    assert dict(error.details) == {"field": "delta"}
    assert str(error) == "invalid_request: 请求无效"
    assert str(error) == str(error)
    with pytest.raises(TypeError):
        error.details["field"] = "other"  # type: ignore[index]
    with pytest.raises(AttributeError):
        error.details = {}  # type: ignore[misc]
    with pytest.raises(ValueError):
        InventoryError("not_a_stable_code", "请求无效")

    assert ERROR_CODES >= {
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


def test_canonical_variant_schema_and_axes_are_copied_and_read_only() -> None:
    source_axes = {"color": "red", "size": "m"}
    variant = make_variant(axes=source_axes)
    source_axes["color"] = "blue"

    assert [field.name for field in fields(CanonicalVariant)] == [
        "product_key",
        "style_key",
        "variant_key",
        "style_label",
        "color_key",
        "color_label",
        "size_key",
        "size_label",
        "axes",
        "style_sort_order",
        "color_sort_order",
        "variant_sort_order",
    ]
    assert dict(variant.axes) == {"color": "red", "size": "m"}
    assert isinstance(variant.axes, MappingProxyType)
    with pytest.raises(TypeError):
        variant.axes["color"] = "blue"  # type: ignore[index]


def test_balance_status_and_archive_timestamp_invariants() -> None:
    active = make_balance()
    archived = make_balance(status="archived", archived_at="2026-08-31T02:00:00Z")

    assert active.archived_at is None
    assert archived.archived_at == "2026-08-31T02:00:00Z"

    invalid_values = [
        {"status": "unknown"},
        {"status": "active", "archived_at": "2026-08-31T02:00:00Z"},
        {"status": "archived", "archived_at": None},
        {"status": "archived", "archived_at": ""},
        {"on_hand": -1},
        {"revision": 0},
        {"updated_at": ""},
    ]
    for overrides in invalid_values:
        with pytest.raises((TypeError, ValueError)):
            make_balance(**overrides)


def test_movement_schema_formula_and_enum_string_coercion() -> None:
    increase = make_movement(direction="increase", reason="purchase_receipt")
    decrease = make_movement(
        delta=2,
        direction=Direction.DECREASE,
        reason=Reason.DAMAGE,
        quantity_before=7,
        quantity_after=5,
        revision_after=3,
    )

    assert [field.name for field in fields(InventoryMovement)] == [
        "movement_id",
        "product_key",
        "style_key",
        "variant_key",
        "delta",
        "direction",
        "reason",
        "quantity_before",
        "quantity_after",
        "note",
        "actor",
        "idempotency_key",
        "occurred_at",
        "revision_after",
    ]
    assert increase.direction is Direction.INCREASE
    assert increase.reason is Reason.PURCHASE_RECEIPT
    assert increase.quantity_after == increase.quantity_before + increase.delta
    assert decrease.quantity_after == decrease.quantity_before - decrease.delta
    assert not hasattr(increase, "before")
    assert not hasattr(increase, "after")
    assert not hasattr(increase, "revision")

    invalid_values = [
        {"delta": 0},
        {"quantity_before": -1},
        {"quantity_after": -1},
        {"revision_after": 0},
        {"direction": "sideways"},
        {"reason": "not_a_reason"},
        {"actor": ""},
        {"idempotency_key": ""},
        {"occurred_at": ""},
        {"quantity_after": 8},
    ]
    for overrides in invalid_values:
        with pytest.raises((TypeError, ValueError)):
            make_movement(**overrides)


def test_adjustment_result_requires_composite_identity_and_current_values() -> None:
    movement = make_movement()
    balance = make_balance()
    result = InventoryAdjustmentResult(movement=movement, balance=balance, replayed=True)

    assert result.movement is movement
    assert result.balance is balance
    assert result.replayed is True

    with pytest.raises(ValueError):
        InventoryAdjustmentResult(
            movement=movement,
            balance=make_balance(style_key="other-style"),
        )
    with pytest.raises(ValueError):
        InventoryAdjustmentResult(
            movement=make_movement(delta=4, quantity_after=6),
            balance=balance,
        )
    with pytest.raises(ValueError):
        InventoryAdjustmentResult(
            movement=make_movement(revision_after=3),
            balance=balance,
        )


def test_reconcile_actions_are_controlled_and_report_is_tuple_based() -> None:
    actions = [
        InventoryReconcileAction("create", "product-1", "style-1", "variant-1", 0),
        InventoryReconcileAction("archive", "product-1", "style-1", "variant-2", 0),
        InventoryReconcileAction("restore", "product-1", "style-1", "variant-3", 0),
        InventoryReconcileAction("block_nonzero", "product-1", "style-1", "variant-4", 4),
    ]
    report = InventoryReconcileReport(actions)

    assert [field.name for field in fields(InventoryReconcileAction)] == [
        "kind",
        "product_key",
        "style_key",
        "variant_key",
        "on_hand",
    ]
    assert report.actions == tuple(actions)
    assert isinstance(report.actions, tuple)
    assert report.blocking is True
    assert InventoryReconcileReport(()).blocking is False
    assert RECONCILE_ACTION_KINDS == {"create", "archive", "restore", "block_nonzero"}

    with pytest.raises(ValueError):
        InventoryReconcileAction("unknown", "product-1", "style-1", "variant-1", 0)
    with pytest.raises(ValueError):
        InventoryReconcileAction("create", "product-1", "style-1", "variant-1", -1)


def test_all_domain_dataclasses_are_frozen_and_slot_based() -> None:
    movement = make_movement()
    objects = [
        make_variant(),
        make_balance(),
        movement,
        InventoryAdjustmentResult(movement, make_balance()),
        InventoryReconcileAction("create", "product-1", "style-1", "variant-1", 0),
        InventoryReconcileReport(()),
    ]

    assert all(not hasattr(value, "__dict__") for value in objects)
    with pytest.raises(FrozenInstanceError):
        objects[0].product_key = "other"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        objects[-1].actions = ()  # type: ignore[misc]
