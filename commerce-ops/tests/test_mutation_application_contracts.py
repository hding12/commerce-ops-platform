"""S1-04A Mutation 应用合同测试（MutationRequest / MutationResult）。

覆盖：frozen+slots 不可变性、字段清洗、operation/revision 语义 token、
revision_number 边界与跨字段不变量（首版无父修订/回滚源、非首版必须声明父修订、
禁止自引用父修订/回滚源）、锁等待时间有限非负、终态约束（completed 需要
completed_at、needs_review 不允许 completed_at）、公开 repr/序列化不泄漏内容。

本测试只用内存对象，不读取或写入任何正式 data root、workspace、state、secrets
或媒体文件。
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import FrozenInstanceError

import pytest

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    MutationStatus,
    RevisionSnapshot,
    Source,
)
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError
from commerce_ops.application.mutation import MutationRequest, MutationResult


def _fixed_time(seconds: int = 0) -> dt.datetime:
    base = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    return base + dt.timedelta(seconds=seconds)


def _product_doc(product_key: str = "cal-0001", title: str = "Calcetines algodón") -> bytes:
    return json.dumps(
        {"product_key": product_key, "title": title, "price": 5990},
        ensure_ascii=False,
    ).encode("utf-8")


_MANIFEST_DOC = json.dumps({"schema_version": 1, "media": []}).encode("utf-8")


def _snapshot(
    product_key: str = "cal-0001", revision_id: str = "rev-0002", title: str = "Calcetines algodón"
) -> RevisionSnapshot:
    return RevisionSnapshot(
        product_key=product_key,
        revision_id=revision_id,
        product_json=_product_doc(product_key, title),
        media_manifest_json=_MANIFEST_DOC,
    )


def _context(actor: str = "alice") -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=Source.WEB,
        capabilities=[Capability.READ, Capability.PRODUCT_WRITE],
        request_id="req-0001",
        idempotency_key="idem-0001",
    )


def _request(**overrides: object) -> MutationRequest:
    defaults: dict[str, object] = {
        "mutation_id": "mut-0001",
        "operation": "product.apply",
        "context": _context(),
        "snapshot": _snapshot(),
        "revision_number": 2,
        "parent_revision_id": "rev-0001",
        "change_reason": "actualizar precio",
        "restored_from_revision_id": None,
    }
    defaults.update(overrides)
    return MutationRequest(**defaults)  # type: ignore[arg-type]


def _result(**overrides: object) -> MutationResult:
    defaults: dict[str, object] = {
        "mutation_id": "mut-0001",
        "operation": "product.apply",
        "product_key": "cal-0001",
        "revision_id": "rev-0002",
        "status": MutationStatus.COMPLETED,
        "replayed": False,
        "lock_wait_seconds": 0.0,
        "completed_at": _fixed_time(),
    }
    defaults.update(overrides)
    return MutationResult(**defaults)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# MutationRequest：不可变 DTO 基础
# ---------------------------------------------------------------------------


def test_mutation_request_is_frozen_and_slotted() -> None:
    request = _request()
    with pytest.raises(FrozenInstanceError):
        request.mutation_id = "other"  # type: ignore[misc]
    with pytest.raises(AttributeError):
        request.__dict__  # type: ignore[attr-defined]


def test_mutation_request_valid_second_revision() -> None:
    request = _request()
    assert request.mutation_id == "mut-0001"
    assert request.operation == "product.apply"
    assert request.revision_number == 2
    assert request.parent_revision_id == "rev-0001"
    assert request.restored_from_revision_id is None
    assert request.context.actor == "alice"
    assert request.snapshot.product_key == "cal-0001"
    assert request.snapshot.revision_id == "rev-0002"


def test_mutation_request_valid_first_revision() -> None:
    request = _request(revision_number=1, parent_revision_id=None, change_reason=None)
    assert request.revision_number == 1
    assert request.parent_revision_id is None
    assert request.change_reason is None


def test_mutation_request_valid_rollback() -> None:
    request = _request(
        snapshot=_snapshot(revision_id="rev-0003"),
        revision_number=3,
        parent_revision_id="rev-0002",
        restored_from_revision_id="rev-0001",
    )
    assert request.restored_from_revision_id == "rev-0001"
    assert request.parent_revision_id == "rev-0002"


def test_mutation_request_tokens_are_cleaned() -> None:
    request = _request(
        mutation_id="  mut-0001  ",
        operation="product.apply",
        parent_revision_id=" rev-0001 ",
    )
    assert request.mutation_id == "mut-0001"
    assert request.parent_revision_id == "rev-0001"


@pytest.mark.parametrize("bad", ["", "   ", "mut\n0001", 42, None])
def test_mutation_id_required_token_validated(bad: object) -> None:
    with pytest.raises(InvalidArgumentError):
        _request(mutation_id=bad)


@pytest.mark.parametrize("bad", ["Product Apply", "product apply", "product/apply", "PRODUCT.APPLY", "123", ""])
def test_operation_must_be_stable_machine_token(bad: object) -> None:
    with pytest.raises(InvalidArgumentError):
        _request(operation=bad)


def test_context_must_be_execution_context() -> None:
    for bad in (None, {"actor": "alice"}, "alice"):
        with pytest.raises(InvalidArgumentError) as exc_info:
            _request(context=bad)  # type: ignore[arg-type]
        assert exc_info.value.details == {"field": "context", "reason": "invalid_type"}


def test_snapshot_must_be_revision_snapshot() -> None:
    from pathlib import Path

    for bad in (None, Path("/tmp/whatever"), b'{"x": 1}', "cal-0001"):
        with pytest.raises(InvalidArgumentError) as exc_info:
            _request(snapshot=bad)  # type: ignore[arg-type]
        assert exc_info.value.details == {"field": "snapshot", "reason": "invalid_type"}


# ---------------------------------------------------------------------------
# MutationRequest：revision_number 与跨字段不变量
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [0, -1, 1.5, True])
def test_revision_number_must_be_positive_integer(bad: object) -> None:
    with pytest.raises(InvalidArgumentError):
        _request(revision_number=bad)  # type: ignore[arg-type]


def test_first_revision_must_not_declare_parent() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(revision_number=1, parent_revision_id="rev-0001")
    assert exc_info.value.details == {"field": "parent_revision_id", "reason": "first_revision_has_no_parent"}


def test_first_revision_must_not_declare_restore_source() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(revision_number=1, parent_revision_id=None, restored_from_revision_id="rev-0001")
    assert exc_info.value.details == {
        "field": "restored_from_revision_id",
        "reason": "first_revision_cannot_restore",
    }


def test_non_first_revision_requires_parent() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(revision_number=2, parent_revision_id=None)
    assert exc_info.value.details == {"field": "parent_revision_id", "reason": "missing"}


def test_parent_revision_must_not_be_the_new_revision_itself() -> None:
    snapshot = _snapshot(revision_id="rev-0002")
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(snapshot=snapshot, revision_number=2, parent_revision_id="rev-0002")
    assert exc_info.value.details == {"field": "parent_revision_id", "reason": "self_reference"}


def test_restore_source_must_not_be_the_new_revision_itself() -> None:
    snapshot = _snapshot(revision_id="rev-0003")
    with pytest.raises(InvalidArgumentError) as exc_info:
        _request(
            snapshot=snapshot,
            revision_number=3,
            parent_revision_id="rev-0002",
            restored_from_revision_id="rev-0003",
        )
    assert exc_info.value.details == {"field": "restored_from_revision_id", "reason": "self_reference"}


def test_change_reason_is_optional_free_text() -> None:
    assert _request(change_reason=None).change_reason is None
    assert _request(change_reason="  ").change_reason is None
    multiline = _request(change_reason="actualizar precio\npor revisión")
    assert multiline.change_reason == "actualizar precio\npor revisión"


def test_change_reason_rejects_control_characters() -> None:
    with pytest.raises(InvalidArgumentError):
        _request(change_reason="motivo\x00malo")


@pytest.mark.parametrize("attr", ["parent_revision_id", "restored_from_revision_id"])
def test_revision_reference_tokens_validated(attr: str) -> None:
    kwargs: dict[str, object] = {attr: "ref\nbad"}
    with pytest.raises(InvalidArgumentError):
        _request(**kwargs)


# ---------------------------------------------------------------------------
# MutationRequest：repr 安全
# ---------------------------------------------------------------------------


def test_mutation_request_repr_does_not_leak_snapshot_content() -> None:
    marker = "LEAKMARK-7f3a9c"
    snapshot = _snapshot(title=marker)
    text = repr(_request(snapshot=snapshot))
    assert marker not in text
    assert "'mut-0001'" in text
    assert "'product.apply'" in text
    assert "product_json" not in text


# ---------------------------------------------------------------------------
# MutationResult：不可变 DTO 与字段校验
# ---------------------------------------------------------------------------


def test_mutation_result_is_frozen_and_slotted() -> None:
    result = _result()
    with pytest.raises(FrozenInstanceError):
        result.mutation_id = "other"  # type: ignore[misc]
    with pytest.raises(AttributeError):
        result.__dict__  # type: ignore[attr-defined]


def test_mutation_result_completed_carries_terminal_state() -> None:
    result = _result(replayed=True, lock_wait_seconds=1.5)
    assert result.mutation_id == "mut-0001"
    assert result.operation == "product.apply"
    assert result.product_key == "cal-0001"
    assert result.revision_id == "rev-0002"
    assert result.status is MutationStatus.COMPLETED
    assert result.replayed is True
    assert result.lock_wait_seconds == 1.5
    assert result.completed_at == _fixed_time()


def test_mutation_result_needs_review_forbids_completed_at() -> None:
    result = _result(status=MutationStatus.NEEDS_REVIEW, completed_at=None)
    assert result.status is MutationStatus.NEEDS_REVIEW
    assert result.completed_at is None


def test_mutation_result_tokens_are_cleaned() -> None:
    result = _result(
        mutation_id="  mut-0001 ",
        operation="product.apply",
        product_key=" cal-0001 ",
        revision_id=" rev-0002 ",
    )
    assert result.mutation_id == "mut-0001"
    assert result.product_key == "cal-0001"
    assert result.revision_id == "rev-0002"


@pytest.mark.parametrize("bad", ["", "  ", "mut\n0001", None, 7])
def test_mutation_result_identity_fields_validated(bad: object) -> None:
    with pytest.raises(InvalidArgumentError):
        _result(mutation_id=bad)
    with pytest.raises(InvalidArgumentError):
        _result(operation="not an operation")
    with pytest.raises(InvalidArgumentError):
        _result(product_key=bad)
    with pytest.raises(InvalidArgumentError):
        _result(revision_id=bad)


def test_mutation_result_status_must_be_member() -> None:
    with pytest.raises(InvalidArgumentError):
        _result(status="completed")  # type: ignore[arg-type]


def test_mutation_result_status_must_be_terminal() -> None:
    with pytest.raises(InvalidStateError) as exc_info:
        _result(status=MutationStatus.PENDING, completed_at=None)
    assert exc_info.value.details == {"field": "status", "reason": "not_terminal"}


def test_completed_result_requires_completed_at() -> None:
    with pytest.raises(InvalidStateError) as exc_info:
        _result(status=MutationStatus.COMPLETED, completed_at=None)
    assert exc_info.value.details == {"field": "completed_at", "reason": "missing"}


def test_needs_review_result_rejects_completed_at() -> None:
    with pytest.raises(InvalidStateError) as exc_info:
        _result(status=MutationStatus.NEEDS_REVIEW, completed_at=_fixed_time())
    assert exc_info.value.details == {"field": "completed_at", "reason": "invalid_status"}


def test_completed_at_must_be_timezone_aware() -> None:
    with pytest.raises(ValueError):
        _result(completed_at=dt.datetime(2026, 1, 1))
    with pytest.raises(TypeError):
        _result(completed_at="2026-01-01T00:00:00Z")  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [None, 1, "1.5", "1"])
def test_replayed_must_be_bool(bad: object) -> None:
    with pytest.raises(InvalidArgumentError):
        _result(replayed=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [-1, -0.5, float("nan"), float("inf"), float("-inf"), "0.5", True, None])
def test_lock_wait_seconds_must_be_finite_non_negative_number(bad: object) -> None:
    with pytest.raises(InvalidArgumentError):
        _result(lock_wait_seconds=bad)  # type: ignore[arg-type]


def test_lock_wait_seconds_accepts_finite_non_negative_values() -> None:
    assert _result(lock_wait_seconds=0).lock_wait_seconds == 0.0
    assert _result(lock_wait_seconds=3).lock_wait_seconds == 3.0
    assert _result(lock_wait_seconds=2.75).lock_wait_seconds == 2.75


def test_mutation_result_to_public_is_json_safe() -> None:
    payload = _result(replayed=False, lock_wait_seconds=0.25).to_public()
    assert payload["mutation_id"] == "mut-0001"
    assert payload["operation"] == "product.apply"
    assert payload["product_key"] == "cal-0001"
    assert payload["revision_id"] == "rev-0002"
    assert payload["status"] == "completed"
    assert payload["replayed"] is False
    assert payload["lock_wait_seconds"] == 0.25
    assert payload["completed_at"] == _fixed_time().astimezone(dt.timezone.utc).isoformat()
    assert json.loads(json.dumps(payload)) == payload
