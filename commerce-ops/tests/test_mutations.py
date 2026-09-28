"""Mutation Journal 合同测试（S1-01，V2 4.1 / 6.2）。"""

from __future__ import annotations

import datetime as dt
from dataclasses import FrozenInstanceError

import pytest

from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError
from commerce_ops.application.contracts.mutations import MutationJournalRecord, MutationStatus


def _fixed_time(seconds: int = 0) -> dt.datetime:
    base = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    return base + dt.timedelta(seconds=seconds)


def _record(**overrides: object) -> MutationJournalRecord:
    defaults: dict[str, object] = {
        "mutation_id": "mut-1",
        "operation": "product.apply",
        "status": MutationStatus.PENDING,
        "idempotency_key": None,
        "payload_ref": None,
        "created_at": _fixed_time(),
        "updated_at": _fixed_time(),
        "completed_at": None,
        "needs_review_reason": None,
    }
    defaults.update(overrides)
    return MutationJournalRecord(**defaults)  # type: ignore[arg-type]


def test_mutation_status_values_include_product_apply_abort() -> None:
    assert {status.value for status in MutationStatus} == {
        "pending",
        "completed",
        "needs_review",
        "aborted",
    }


def test_defaults_pending_and_timestamps_aware() -> None:
    record = MutationJournalRecord(mutation_id="m", operation="product.apply")
    assert record.status is MutationStatus.PENDING
    assert record.created_at == record.updated_at
    assert record.created_at.tzinfo is not None
    assert record.completed_at is None
    assert record.needs_review_reason is None
    assert not record.is_terminal


def test_completed_transition_returns_new_instance() -> None:
    record = _record()
    completed_at = _fixed_time(seconds=5)
    completed = record.mark_completed(completed_at=completed_at)
    # 原记录不变（不可变）
    assert record.status is MutationStatus.PENDING
    assert record.completed_at is None
    # 新记录为终态
    assert completed.status is MutationStatus.COMPLETED
    assert completed.is_terminal
    assert completed.completed_at == completed_at
    assert completed.updated_at == completed_at
    assert completed is not record


def test_needs_review_transition_requires_reason() -> None:
    record = _record()
    reviewed = record.mark_needs_review(reason="platform response missing", at=_fixed_time(seconds=3))
    assert reviewed.status is MutationStatus.NEEDS_REVIEW
    assert reviewed.needs_review_reason == "platform response missing"
    assert record.status is MutationStatus.PENDING
    with pytest.raises(InvalidArgumentError):
        record.mark_needs_review(reason="  ")


def test_terminal_records_cannot_transition() -> None:
    completed = _record(status=MutationStatus.COMPLETED, completed_at=_fixed_time(seconds=5), updated_at=_fixed_time(seconds=5))
    with pytest.raises(InvalidStateError):
        completed.mark_completed(completed_at=_fixed_time(seconds=6))
    reviewed = _record(status=MutationStatus.NEEDS_REVIEW, needs_review_reason="r", updated_at=_fixed_time(seconds=1))
    with pytest.raises(InvalidStateError):
        reviewed.mark_completed(completed_at=_fixed_time(seconds=2))


def test_completed_record_requires_completed_at() -> None:
    with pytest.raises(InvalidStateError):
        _record(status=MutationStatus.COMPLETED)
    # completed_at 只允许出现在 completed
    with pytest.raises(InvalidStateError):
        _record(status=MutationStatus.PENDING, completed_at=_fixed_time(seconds=5))


def test_needs_review_reason_only_for_needs_review() -> None:
    with pytest.raises(InvalidArgumentError):
        _record(status=MutationStatus.NEEDS_REVIEW)
    with pytest.raises(InvalidStateError):
        _record(status=MutationStatus.PENDING, needs_review_reason="unexpected")


def test_timeline_must_not_go_backwards() -> None:
    with pytest.raises(InvalidStateError):
        _record(created_at=_fixed_time(seconds=10), updated_at=_fixed_time(seconds=1))
    record = _record()
    with pytest.raises(InvalidStateError):
        record.mark_completed(completed_at=_fixed_time(seconds=-1))


def test_operation_token_must_be_stable_machine_token() -> None:
    for bad in ["Product Apply", "product apply", "123", "product/apply", "PRODUCT.APPLY"]:
        with pytest.raises(InvalidArgumentError):
            MutationJournalRecord(mutation_id="m", operation=bad)
    MutationJournalRecord(mutation_id="m", operation="product.apply")
    MutationJournalRecord(mutation_id="m", operation="reallocation.step-2_decrease")


def test_idempotency_and_payload_ref_are_optional_tokens() -> None:
    record = _record(idempotency_key=" idem-1 ", payload_ref=" staged-artifact-1 ")
    assert record.idempotency_key == "idem-1"
    assert record.payload_ref == "staged-artifact-1"
    assert _record().idempotency_key is None
    with pytest.raises(InvalidArgumentError):
        _record(idempotency_key="")


def test_journal_record_is_immutable() -> None:
    record = _record()
    with pytest.raises(FrozenInstanceError):
        record.status = MutationStatus.COMPLETED  # type: ignore[misc]


def test_to_public_is_json_safe() -> None:
    import json

    record = _record(idempotency_key="idem-1")
    payload = record.to_public()
    assert payload["operation"] == "product.apply"
    assert payload["status"] == "pending"
    assert json.loads(json.dumps(payload)) == payload
