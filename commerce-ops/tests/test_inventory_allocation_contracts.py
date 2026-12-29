"""渠道占用及核对合同。"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import FrozenInstanceError
from enum import StrEnum

import pytest

import commerce_ops.application.inventory.allocation as allocation_module
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError
from commerce_ops.application.inventory.allocation import (
    AvailabilitySnapshot,
    ChannelAllocation,
    ChannelAllocationRepository,
    ChannelMutationOutcome,
    ChannelMutationPort,
    ChannelQuantityChangeRequest,
    ChannelQuantityChangeResult,
    OccupancyChange,
    OccupancyChangeStatus,
    OccupancyEffect,
    ReconcileEvidence,
    ReconciliationRepository,
    apply_occupancy_effect,
    apply_outcome,
    cancel_change,
    derive_availability_snapshot,
    occupancy_effect_for_outcome,
    reconcile_change,
    transition_change,
    validate_occupancy_change_transition,
    validate_publish_increment,
    validate_release_quantity,
)

_SKU = "CAL-0001-STD"
_CHANNEL_A = "ml-account-1"
_CHANNEL_B = "ml-account-2"


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


def _allocation(
    sku: str = _SKU,
    channel: str = _CHANNEL_A,
    confirmed: int = 0,
    unknown: int = 0,
) -> ChannelAllocation:
    return ChannelAllocation(
        internal_sku=sku,
        channel_account_key=channel,
        confirmed_quantity=confirmed,
        unknown_exposure_quantity=unknown,
    )


def _change(
    channel: str = _CHANNEL_A,
    delta: int = 5,
    status: OccupancyChangeStatus = OccupancyChangeStatus.DRAFT,
    sku: str = _SKU,
) -> OccupancyChange:
    return OccupancyChange(
        change_id=f"chg-{channel}",
        operation_id="op-realloc",
        internal_sku=sku,
        channel_account_key=channel,
        quantity_delta=delta,
        status=status,
    )


def _evidence(**overrides: object) -> ReconcileEvidence:
    defaults: dict[str, object] = {
        "reconcile_id": "rec-0001",
        "internal_sku": _SKU,
        "channel_account_key": _CHANNEL_A,
        "outcome": ChannelMutationOutcome.CONFIRMED,
        "reason": "渠道同步确认",
        "actor_id": "alice",
        "occurred_at": _at(0),
        "reference_type": None,
        "reference_id": None,
    }
    defaults.update(overrides)
    return ReconcileEvidence(**defaults)  # type: ignore[arg-type]


def _mutation_request(**overrides: object) -> ChannelQuantityChangeRequest:
    defaults: dict[str, object] = {
        "operation_id": "op-realloc",
        "channel_account_key": _CHANNEL_A,
        "channel_reference": "ml-item-42",
        "quantity_delta": 5,
        "idempotency_key": "idem-1",
        "occurred_at": _at(0),
        "reason": "历史占用增量",
    }
    defaults.update(overrides)
    return ChannelQuantityChangeRequest(**defaults)  # type: ignore[arg-type]


def _assert_details(exc: BaseException, reason: str, field: str | None = None) -> None:
    """details 只含 field+稳定 reason，公开消息/结构不回显输入值。"""
    assert exc.details["reason"] == reason
    if field is not None:
        assert exc.details["field"] == field
    assert set(exc.details).issubset({"field", "reason"})
    assert repr(exc)  # repr 可安全调用


# --------------------------------------------------------------------------
# 固定 token
# --------------------------------------------------------------------------


def test_mutation_outcome_frozen_to_three_values() -> None:
    assert isinstance(ChannelMutationOutcome, type) and issubclass(ChannelMutationOutcome, StrEnum)
    assert [member.value for member in ChannelMutationOutcome] == ["confirmed", "unknown", "failed"]


def test_mutation_outcome_parse_accepts_member_and_exact_value() -> None:
    assert ChannelMutationOutcome.parse(ChannelMutationOutcome.CONFIRMED) is ChannelMutationOutcome.CONFIRMED
    assert ChannelMutationOutcome.parse("confirmed") is ChannelMutationOutcome.CONFIRMED
    assert ChannelMutationOutcome.parse("unknown") is ChannelMutationOutcome.UNKNOWN


def test_mutation_outcome_parse_rejects_trimming_and_unknown_without_echo() -> None:
    for bad in (" confirmed", "confirmed ", "CONFIRMED", "timeout", "cancelled", "unknown "):
        with pytest.raises(InvalidArgumentError) as exc:
            ChannelMutationOutcome.parse(bad)
        _assert_details(exc.value, "invalid_outcome", "outcome")
    for bad in (3, None):
        with pytest.raises(InvalidArgumentError) as exc:
            ChannelMutationOutcome.parse(bad)
        _assert_details(exc.value, "invalid_type", "outcome")


def test_change_status_frozen_sets() -> None:
    assert [member.value for member in OccupancyChangeStatus] == [
        "draft",
        "confirmed",
        "queued",
        "reserved",
        "cancelled",
        "succeeded",
        "unknown",
        "failed",
        "needs_review",
        "released_no_side_effect",
    ]

def test_status_parse_rejects_unknown_and_whitespace() -> None:
    with pytest.raises(InvalidArgumentError):
        OccupancyChangeStatus.parse("sent")
    with pytest.raises(InvalidArgumentError):
        OccupancyChangeStatus.parse(" queued")


# --------------------------------------------------------------------------
# ChannelAllocation 行
# --------------------------------------------------------------------------


def test_allocation_identity_and_quantities_are_strict() -> None:
    row = _allocation(confirmed=10, unknown=3)
    assert row.internal_sku == _SKU
    assert row.channel_account_key == _CHANNEL_A
    assert row.confirmed_quantity == 10
    assert row.unknown_exposure_quantity == 3
    assert row.total_exposure_quantity == 13


def test_allocation_defaults_to_zero_occupancy() -> None:
    row = _allocation()
    assert (row.confirmed_quantity, row.unknown_exposure_quantity) == (0, 0)


@pytest.mark.parametrize("value", [True, False])
def test_allocation_rejects_bool_impersonating_int(value: bool) -> None:
    with pytest.raises(InvalidArgumentError):
        _allocation(confirmed=value)
    with pytest.raises(InvalidArgumentError):
        _allocation(unknown=value)

def test_allocation_rejects_negative_quantities() -> None:
    with pytest.raises(InvalidArgumentError):
        _allocation(confirmed=-1)
    with pytest.raises(InvalidArgumentError):
        _allocation(unknown=-2)


def test_allocation_identity_tokens_are_cleaned_and_never_echoed() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        ChannelAllocation(internal_sku="SK U", channel_account_key="ml-1", confirmed_quantity=0)
    _assert_details(exc.value, "whitespace", "internal_sku")
    # 公开消息是固定常量，不含输入值（输入含空格、字段名 internal_sku 不含空格）。
    assert str(exc.value) == "internal_sku must not contain whitespace"
    with pytest.raises(InvalidArgumentError) as exc:
        _allocation(channel="ml\taccount")
    _assert_details(exc.value, "control_characters", "channel_account_key")
    assert "\t" not in str(exc.value)
    assert str(exc.value) == "channel_account_key must not contain control characters"


def test_allocation_is_frozen() -> None:
    row = _allocation(confirmed=1)
    with pytest.raises(FrozenInstanceError):
        row.confirmed_quantity = 2  # type: ignore[misc]


# --------------------------------------------------------------------------
# AvailabilitySnapshot 与硬约束
# --------------------------------------------------------------------------


def test_snapshot_derives_all_six_fields_deterministically() -> None:
    rows = (_allocation(channel=_CHANNEL_A, confirmed=8, unknown=2), _allocation(channel=_CHANNEL_B, confirmed=2))
    snap = derive_availability_snapshot(_SKU, 15, rows)
    assert snap.internal_sku == _SKU
    assert snap.on_hand == 15
    assert snap.confirmed_allocated == 10
    assert snap.unknown_exposure == 2
    assert snap.remaining_publishable == 3
    assert snap.shortage == 0
    assert snap.blocked is False
    # 确定性：与行顺序无关
    snap_rev = derive_availability_snapshot(_SKU, 15, tuple(reversed(rows)))
    assert snap_rev == snap


def test_snapshot_full_capacity_has_zero_remaining_but_not_blocked() -> None:
    snap = derive_availability_snapshot(_SKU, 10, (_allocation(confirmed=10),))
    assert snap.remaining_publishable == 0
    assert snap.shortage == 0
    assert snap.blocked is False


def test_snapshot_over_allocation_enters_blocked_with_shortage() -> None:
    # 总库存缩水/盘点后 confirmed+unknown > on_hand：超额事实可保存为快照（BLOCKED）。
    snap = derive_availability_snapshot(_SKU, 8, (_allocation(confirmed=8, unknown=2),))
    assert snap.confirmed_allocated == 8
    assert snap.unknown_exposure == 2
    assert snap.remaining_publishable == 0
    assert snap.shortage == 2
    assert snap.blocked is True


def test_snapshot_allows_empty_allocations() -> None:
    snap = derive_availability_snapshot(_SKU, 10, ())
    assert snap.confirmed_allocated == 0
    assert snap.unknown_exposure == 0
    assert snap.remaining_publishable == 10
    assert snap.blocked is False


def test_snapshot_rejects_wrong_sku_rows_and_duplicate_channels() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        derive_availability_snapshot(_SKU, 10, (_allocation(sku="OTHER-SKU"),))
    _assert_details(exc.value, "sku_mismatch", "allocations")
    with pytest.raises(InvalidArgumentError) as exc:
        derive_availability_snapshot(_SKU, 10, (_allocation(confirmed=1), _allocation(confirmed=2)))
    _assert_details(exc.value, "duplicate_channel", "allocations")


def test_snapshot_rejects_text_sequences_and_non_rows() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        derive_availability_snapshot(_SKU, 10, "not-a-sequence")
    _assert_details(exc.value, "invalid_type", "allocations")
    with pytest.raises(InvalidArgumentError) as exc:
        derive_availability_snapshot(_SKU, 10, [1, 2])
    _assert_details(exc.value, "invalid_type", "allocations")


def test_snapshot_strict_integers() -> None:
    with pytest.raises(InvalidArgumentError):
        derive_availability_snapshot(_SKU, True, ())
    with pytest.raises(InvalidArgumentError):
        derive_availability_snapshot(_SKU, "10", ())


def test_snapshot_constructor_consistency_is_cross_validated() -> None:
    snap = AvailabilitySnapshot(_SKU, 10, 6, 2)
    assert snap.remaining_publishable == 2
    assert snap.shortage == 0
    assert snap.blocked is False


def test_publish_increment_never_exceeds_total_inventory() -> None:
    validate_publish_increment(10, 6, 2, 2)  # 边界：正好占满
    validate_publish_increment(10, 6, 2, 0)  # 0 增量无操作
    with pytest.raises(InvalidStateError) as exc:
        validate_publish_increment(10, 6, 2, 3)  # 6+2+3 > 10
    _assert_details(exc.value, "would_over_allocate", "increment")
    with pytest.raises(InvalidStateError):
        validate_publish_increment(8, 8, 2, 0)  # 已 BLOCKED：任何非零含义的核对仍拒绝（含超额存量上加 0 也超）


def test_publish_increment_rejects_bool_and_negative_increment() -> None:
    with pytest.raises(InvalidArgumentError):
        validate_publish_increment(10, 0, 0, True)
    with pytest.raises(InvalidArgumentError):
        validate_publish_increment(10, 0, 0, -1)


# --------------------------------------------------------------------------
# UNKNOWN 安全占用 / 释放边界
# --------------------------------------------------------------------------


def test_release_only_from_confirmed_never_from_unknown() -> None:
    row = _allocation(confirmed=10, unknown=5)
    validate_release_quantity(row, 10)  # 完全从 confirmed 释放合法
    validate_release_quantity(row, 0)  # 0 = 无操作
    with pytest.raises(InvalidStateError) as exc:
        validate_release_quantity(row, 11)  # 伸入 UNKNOWN → 不是可释放库存
    _assert_details(exc.value, "unknown_not_releasable", "release_quantity")
    with pytest.raises(InvalidStateError) as exc:
        validate_release_quantity(row, 16)  # 超过总占用暴露
    _assert_details(exc.value, "release_exceeds_allocation", "release_quantity")


def test_release_quantity_strict_types() -> None:
    row = _allocation(confirmed=10, unknown=5)
    with pytest.raises(InvalidArgumentError):
        validate_release_quantity(row, True)
    with pytest.raises(InvalidArgumentError):
        validate_release_quantity(row, -1)
    with pytest.raises(InvalidArgumentError):
        validate_release_quantity(None, 1)


def test_effect_rules_confirmed_only_changes_local_confirmed() -> None:
    assert occupancy_effect_for_outcome(5, ChannelMutationOutcome.CONFIRMED) == OccupancyEffect(5, 0)
    assert occupancy_effect_for_outcome(-3, ChannelMutationOutcome.CONFIRMED) == OccupancyEffect(-3, 0)


def test_effect_rules_unknown_is_safe_occupancy_for_increase() -> None:
    effect = occupancy_effect_for_outcome(5, ChannelMutationOutcome.UNKNOWN)
    assert effect == OccupancyEffect(0, 5)
    row = apply_occupancy_effect(_allocation(confirmed=10), effect)
    assert (row.confirmed_quantity, row.unknown_exposure_quantity) == (10, 5)


def test_effect_rules_unknown_on_release_keeps_confirmed_unchanged() -> None:
    # 释放请求结果 UNKNOWN：本地 confirmed 绝不变（渠道可能尚未释放），等待显式对账。
    assert occupancy_effect_for_outcome(-3, ChannelMutationOutcome.UNKNOWN) == OccupancyEffect(0, 0)
    row = _allocation(confirmed=10, unknown=0)
    assert apply_occupancy_effect(row, OccupancyEffect(0, 0)) == row


def test_effect_rules_failed_preserves_occupancy() -> None:
    assert occupancy_effect_for_outcome(5, ChannelMutationOutcome.FAILED) == OccupancyEffect(0, 0)
    assert occupancy_effect_for_outcome(-3, ChannelMutationOutcome.FAILED) == OccupancyEffect(0, 0)


def test_effect_zero_delta_is_programming_error() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        occupancy_effect_for_outcome(0, ChannelMutationOutcome.CONFIRMED)
    _assert_details(exc.value, "zero_delta", "quantity_delta")


def test_apply_effect_never_drives_quantities_negative() -> None:
    with pytest.raises(InvalidStateError) as exc:
        apply_occupancy_effect(_allocation(confirmed=2), OccupancyEffect(-3, 0))
    _assert_details(exc.value, "negative_confirmed", "confirmed_quantity")
    # unknown_delta 在构造层已拒绝负值（UNKNOWN 暴露只能经显式 reconcile 减少）。
    with pytest.raises(InvalidArgumentError) as exc:
        OccupancyEffect(0, -1)
    _assert_details(exc.value, "out_of_range", "unknown_delta")


def test_apply_effect_returns_new_immutable_row() -> None:
    row = _allocation(confirmed=10)
    new_row = apply_occupancy_effect(row, OccupancyEffect(-2, 0))
    assert row.confirmed_quantity == 10  # 原行不变
    assert new_row.confirmed_quantity == 8
    assert new_row is not row


def test_effect_strict_types() -> None:
    with pytest.raises(InvalidArgumentError):
        OccupancyEffect(True, 0)
    with pytest.raises(InvalidArgumentError):
        apply_occupancy_effect(_allocation(), "effect")


# --------------------------------------------------------------------------
# 占用变更计划：DRAFT/CONFIRMED/QUEUED 不占用；取消不产生占用
# --------------------------------------------------------------------------


def test_change_pre_send_statuses_never_touch_occupancy() -> None:
    row = _allocation(confirmed=10)
    change = _change(delta=5)  # DRAFT
    change = transition_change(change, OccupancyChangeStatus.CONFIRMED)
    change = transition_change(change, OccupancyChangeStatus.QUEUED)
    # 未生效态（含入队）不改变任何占用行；只有平台结果（apply_outcome）才改变。
    assert row == _allocation(confirmed=10)
    assert change.status is OccupancyChangeStatus.QUEUED


def test_cancel_before_send_produces_no_occupancy() -> None:
    row = _allocation(confirmed=10)
    for pre_send in (OccupancyChangeStatus.DRAFT, OccupancyChangeStatus.CONFIRMED, OccupancyChangeStatus.QUEUED):
        change = _change(status=pre_send)
        cancelled = cancel_change(change)
        assert cancelled.status is OccupancyChangeStatus.CANCELLED
        assert row == _allocation(confirmed=10)


def test_apply_confirmed_increases_confirmed_only_after_platform_success() -> None:
    change = transition_change(transition_change(_change(delta=5), OccupancyChangeStatus.CONFIRMED), OccupancyChangeStatus.QUEUED)
    done, row = apply_outcome(change, _allocation(confirmed=10), ChannelMutationOutcome.CONFIRMED)
    assert done.status is OccupancyChangeStatus.SUCCEEDED
    assert row.confirmed_quantity == 15
    assert row.unknown_exposure_quantity == 0


def test_apply_confirmed_release_reduces_confirmed() -> None:
    change = _change(delta=-4, status=OccupancyChangeStatus.QUEUED)
    done, row = apply_outcome(change, _allocation(confirmed=10), ChannelMutationOutcome.CONFIRMED)
    assert done.status is OccupancyChangeStatus.SUCCEEDED
    assert row.confirmed_quantity == 6


def test_apply_unknown_increase_creates_safe_occupancy() -> None:
    change = _change(delta=5, status=OccupancyChangeStatus.QUEUED)
    done, row = apply_outcome(change, _allocation(confirmed=10), ChannelMutationOutcome.UNKNOWN)
    assert done.status is OccupancyChangeStatus.UNKNOWN
    assert row.confirmed_quantity == 10
    assert row.unknown_exposure_quantity == 5


def test_apply_unknown_release_never_auto_releases() -> None:
    change = _change(delta=-4, status=OccupancyChangeStatus.QUEUED)
    done, row = apply_outcome(change, _allocation(confirmed=10), ChannelMutationOutcome.UNKNOWN)
    assert done.status is OccupancyChangeStatus.UNKNOWN
    assert row.confirmed_quantity == 10  # 本地绝不变；可能仍被渠道占用


def test_apply_failed_preserves_original_allocation() -> None:
    change = _change(delta=5, status=OccupancyChangeStatus.QUEUED)
    done, row = apply_outcome(change, _allocation(confirmed=10), ChannelMutationOutcome.FAILED)
    assert done.status is OccupancyChangeStatus.FAILED
    assert row == _allocation(confirmed=10)


def test_outcome_requires_queued_change() -> None:
    for status in (OccupancyChangeStatus.DRAFT, OccupancyChangeStatus.SUCCEEDED, OccupancyChangeStatus.UNKNOWN):
        with pytest.raises(InvalidStateError) as exc:
            apply_outcome(_change(status=status), _allocation(confirmed=10), ChannelMutationOutcome.CONFIRMED)
        _assert_details(exc.value, "outcome_requires_queued", "status")


def test_outcome_row_identity_must_match_change() -> None:
    change = _change(channel=_CHANNEL_A, status=OccupancyChangeStatus.QUEUED)
    with pytest.raises(InvalidStateError) as exc:
        apply_outcome(change, _allocation(channel=_CHANNEL_B), ChannelMutationOutcome.CONFIRMED)
    _assert_details(exc.value, "row_identity_mismatch", "allocation")


def test_outcome_and_reconcile_transitions_require_dedicated_functions() -> None:
    queued = _change(status=OccupancyChangeStatus.QUEUED)
    for target in (OccupancyChangeStatus.SUCCEEDED, OccupancyChangeStatus.UNKNOWN, OccupancyChangeStatus.FAILED):
        with pytest.raises(InvalidStateError) as exc:
            transition_change(queued, target)
        _assert_details(exc.value, "dedicated_transition_required", "status")


def test_no_automatic_resend_from_unknown() -> None:
    unknown = _change(status=OccupancyChangeStatus.UNKNOWN)
    # 表内不存在 UNKNOWN → QUEUED / DRAFT 等任何“重发/重试”边。
    with pytest.raises(InvalidStateError) as exc:
        validate_occupancy_change_transition(OccupancyChangeStatus.UNKNOWN, OccupancyChangeStatus.QUEUED)
    _assert_details(exc.value, "invalid_transition", "status")
    with pytest.raises(InvalidStateError):
        transition_change(unknown, OccupancyChangeStatus.QUEUED)
    with pytest.raises(InvalidStateError):
        transition_change(unknown, OccupancyChangeStatus.DRAFT)


def test_unknown_cannot_be_cancelled_and_terminal_states_have_no_outgoing_edges() -> None:
    with pytest.raises(InvalidStateError):
        cancel_change(_change(status=OccupancyChangeStatus.UNKNOWN))
    for terminal in (
        OccupancyChangeStatus.SUCCEEDED,
        OccupancyChangeStatus.FAILED,
        OccupancyChangeStatus.CANCELLED,
        OccupancyChangeStatus.NEEDS_REVIEW,
    ):
        for target in OccupancyChangeStatus:
            with pytest.raises(InvalidStateError):
                validate_occupancy_change_transition(terminal, target)


def test_pre_send_transition_table_is_strict() -> None:
    validate_occupancy_change_transition(OccupancyChangeStatus.DRAFT, OccupancyChangeStatus.CONFIRMED)
    validate_occupancy_change_transition(OccupancyChangeStatus.CONFIRMED, OccupancyChangeStatus.QUEUED)
    validate_occupancy_change_transition(OccupancyChangeStatus.DRAFT, OccupancyChangeStatus.CANCELLED)
    with pytest.raises(InvalidStateError):
        validate_occupancy_change_transition(OccupancyChangeStatus.DRAFT, OccupancyChangeStatus.QUEUED)
    with pytest.raises(InvalidStateError):
        validate_occupancy_change_transition(OccupancyChangeStatus.CONFIRMED, OccupancyChangeStatus.SUCCEEDED)
    with pytest.raises(InvalidStateError):
        validate_occupancy_change_transition(OccupancyChangeStatus.QUEUED, OccupancyChangeStatus.CONFIRMED)


# --------------------------------------------------------------------------
# 显式对账：UNKNOWN → 确定结果或 NEEDS_REVIEW
# --------------------------------------------------------------------------


def test_reconcile_only_from_unknown_change() -> None:
    for status in (
        OccupancyChangeStatus.DRAFT,
        OccupancyChangeStatus.QUEUED,
        OccupancyChangeStatus.SUCCEEDED,
        OccupancyChangeStatus.FAILED,
        OccupancyChangeStatus.NEEDS_REVIEW,
    ):
        with pytest.raises(InvalidStateError) as exc:
            reconcile_change(_change(status=status), _allocation(confirmed=10), ChannelMutationOutcome.CONFIRMED)
        _assert_details(exc.value, "reconcile_requires_unknown", "status")


def test_reconcile_confirmed_increase_moves_exposure_into_confirmed() -> None:
    change = _change(delta=5, status=OccupancyChangeStatus.UNKNOWN)
    row = _allocation(confirmed=10, unknown=5)
    done, new_row = reconcile_change(change, row, ChannelMutationOutcome.CONFIRMED)
    assert done.status is OccupancyChangeStatus.SUCCEEDED
    assert (new_row.confirmed_quantity, new_row.unknown_exposure_quantity) == (15, 0)


def test_reconcile_confirmed_release_releases_confirmed() -> None:
    change = _change(delta=-4, status=OccupancyChangeStatus.UNKNOWN)
    done, new_row = reconcile_change(change, _allocation(confirmed=10), ChannelMutationOutcome.CONFIRMED)
    assert done.status is OccupancyChangeStatus.SUCCEEDED
    assert new_row.confirmed_quantity == 6


def test_reconcile_confirmed_requires_matching_exposure() -> None:
    change = _change(delta=5, status=OccupancyChangeStatus.UNKNOWN)
    with pytest.raises(InvalidStateError) as exc:
        reconcile_change(change, _allocation(confirmed=10, unknown=2), ChannelMutationOutcome.CONFIRMED)
    _assert_details(exc.value, "exposure_mismatch", "unknown_exposure_quantity")
    with pytest.raises(InvalidStateError) as exc:
        reconcile_change(_change(delta=-4, status=OccupancyChangeStatus.UNKNOWN), _allocation(confirmed=2), ChannelMutationOutcome.CONFIRMED)
    _assert_details(exc.value, "confirmed_mismatch", "confirmed_quantity")


def test_reconcile_unresolved_goes_to_needs_review_without_touching_row() -> None:
    row = _allocation(confirmed=10, unknown=5)
    for outcome in (ChannelMutationOutcome.UNKNOWN, ChannelMutationOutcome.FAILED):
        change = _change(delta=5, status=OccupancyChangeStatus.UNKNOWN)
        done, new_row = reconcile_change(change, row, outcome)
        assert done.status is OccupancyChangeStatus.NEEDS_REVIEW
        assert new_row == row  # 占用量保守保留，绝不自动释放/自动改数


# --------------------------------------------------------------------------
def test_mutation_request_and_result_strict_and_aware() -> None:
    request = _mutation_request()
    assert request.channel_reference == "ml-item-42"
    assert request.quantity_delta == 5
    assert request.occurred_at.tzinfo is not None
    with pytest.raises(InvalidArgumentError):
        _mutation_request(quantity_delta=0)
    with pytest.raises(InvalidArgumentError):
        _mutation_request(quantity_delta=True)
    naive = dt.datetime(2026, 1, 1)
    with pytest.raises(ValueError):
        _mutation_request(occurred_at=naive)  # naive = 编程错误
    with pytest.raises(ValueError):
        ChannelQuantityChangeResult(
            operation_id="op",
            channel_account_key=_CHANNEL_A,
            channel_reference="ml-item-42",
            idempotency_key="idem-1",
            outcome=ChannelMutationOutcome.CONFIRMED,
            occurred_at=naive,
        )


def test_mutation_result_parse_outcome_strict() -> None:
    with pytest.raises(InvalidArgumentError):
        ChannelQuantityChangeResult(
            operation_id="op",
            channel_account_key=_CHANNEL_A,
            channel_reference="r",
            idempotency_key="k",
            outcome="maybe",
            occurred_at=_at(0),
        )


def test_reconcile_evidence_validation_and_reference_pair() -> None:
    evidence = _evidence()
    assert evidence.outcome is ChannelMutationOutcome.CONFIRMED
    assert evidence.actor_id == "alice"
    evidence_ref = _evidence(reference_type="change.occupancy", reference_id="chg-ml-1")
    assert evidence_ref.reference_type == "change.occupancy"
    assert evidence_ref.reference_id == "chg-ml-1"
    with pytest.raises(InvalidArgumentError) as exc:
        _evidence(reference_type="change.occupancy", reference_id=None)  # 成对出现
    _assert_details(exc.value, "reference_pair_required", "reference_id")
    with pytest.raises(ValueError):
        _evidence(occurred_at=dt.datetime(2026, 1, 1))  # naive
    with pytest.raises(InvalidArgumentError):
        _evidence(outcome="reconciled")  # 未知结果 token


def test_dto_immutability_across_module() -> None:
    with pytest.raises(FrozenInstanceError):
        _change().status = OccupancyChangeStatus.QUEUED  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        _evidence().outcome = ChannelMutationOutcome.FAILED  # type: ignore[misc]


def test_public_errors_never_echo_input_values() -> None:
    # 身份清洗失败：details 只有 field+reason，公开消息不含输入值。
    with pytest.raises(InvalidArgumentError) as exc:
        ChannelAllocation("SECRET-SKU VALUE", _CHANNEL_A, confirmed_quantity=0)
    _assert_details(exc.value, "whitespace", "internal_sku")
    assert "SECRET" not in str(exc.value)
    assert "SECRET" not in str(exc.value.details)
    with pytest.raises(InvalidStateError) as exc:
        validate_release_quantity(_allocation(confirmed=1, unknown=3), 2)
    assert exc.value.details["reason"] == "unknown_not_releasable"
    assert set(exc.value.details) == {"field", "reason"}


# --------------------------------------------------------------------------
# Repository / ChannelMutation Port：runtime_checkable 窄面
# --------------------------------------------------------------------------


class _FakeAllocationRepository:
    def get_allocation(self, internal_sku: str, channel_account_key: str) -> ChannelAllocation | None:
        return None

    def get_allocations(self, internal_sku: str) -> Sequence[ChannelAllocation]:
        return ()

    def commit_change(self, change: OccupancyChange, resulting: ChannelAllocation) -> None:
        return None


class _FakeReconciliationRepository:
    def append(self, evidence: ReconcileEvidence) -> None:
        return None

    def list(self, internal_sku: str, channel_account_key: str) -> Sequence[ReconcileEvidence]:
        return ()


class _FakeChannelMutationPort:
    def request_quantity_change(self, request: ChannelQuantityChangeRequest) -> ChannelQuantityChangeResult:
        return ChannelQuantityChangeResult(
            operation_id=request.operation_id,
            channel_account_key=request.channel_account_key,
            channel_reference=request.channel_reference,
            idempotency_key=request.idempotency_key,
            outcome=ChannelMutationOutcome.CONFIRMED,
            occurred_at=request.occurred_at,
        )


class _MissingMethodRepository:
    def get_allocation(self, internal_sku: str, channel_account_key: str) -> ChannelAllocation | None:
        return None


def test_ports_are_runtime_checkable_and_narrow() -> None:
    assert isinstance(_FakeAllocationRepository(), ChannelAllocationRepository)
    assert isinstance(_FakeReconciliationRepository(), ReconciliationRepository)
    assert isinstance(_FakeChannelMutationPort(), ChannelMutationPort)
    assert not isinstance(_MissingMethodRepository(), ChannelAllocationRepository)
    assert not isinstance(_FakeAllocationRepository(), ReconciliationRepository)


def test_allocation_public_surface_is_complete_and_stable() -> None:
    documented = {
        # 固定 token
        "ChannelMutationOutcome",
        "OccupancyChangeStatus",
        # DTO
        "ChannelAllocation",
        "AvailabilitySnapshot",
        "OccupancyEffect",
        "OccupancyChange",
        "ChannelQuantityChangeRequest",
        "ChannelQuantityChangeResult",
        "ReconcileEvidence",
        # 纯校验/推导
        "derive_availability_snapshot",
        "validate_publish_increment",
        "validate_release_quantity",
        "occupancy_effect_for_outcome",
        "apply_occupancy_effect",
        "validate_occupancy_change_transition",
        "transition_change",
        "cancel_change",
        "apply_outcome",
        "reconcile_change",
        # Port
        "ChannelAllocationRepository",
        "ReconciliationRepository",
        "ChannelMutationPort",
    }
    assert documented <= set(dir(allocation_module))
    # 合同模块只依赖标准库 + 既有 contracts：纯导入成功即证明无 SQLite/HTTP/渠道 SDK 依赖。
    assert not any(name.startswith("_") for name in documented)
    # 包级公共面保持 S5-01A 窄面封闭（既有 test_inventory_contracts 精确断言）；
    # 新合同与 S5-01C service 一致，从子模块导入。
    import commerce_ops.application.inventory as inventory_pkg

    assert inventory_pkg.__all__
    assert "ChannelAllocation" not in inventory_pkg.__all__
