"""稳定错误模型测试（S1-01）。"""

from __future__ import annotations

import datetime as dt

import pytest

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    FieldIssue,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    UnauthenticatedError,
    ValidationFailedError,
)

FROZEN_CODE_TOKENS = {
    "internal_error",
    "invalid_argument",
    "unauthorized",
    "forbidden",
    "not_found",
    "conflict",
    "invalid_state",
    "validation_failed",
    "idempotency_conflict",
    "configuration_error",
}


def test_error_code_tokens_are_frozen_and_stable() -> None:
    assert {code.value for code in ErrorCode} == FROZEN_CODE_TOKENS


def test_base_error_public_payload() -> None:
    error = CommerceOpsError("something failed", details={"field": "x", "reason": "boom"})
    payload = error.to_public()
    assert payload["code"] == "internal_error"
    assert payload["message"] == "something failed"
    assert payload["details"] == {"field": "x", "reason": "boom"}


def test_str_repr_only_contain_safe_message() -> None:
    error = InvalidArgumentError("bad value")
    assert str(error) == "bad value"
    assert "bad value" in repr(error)
    # 不携带任何内部参数化内容（如 repr 对象等）
    assert "<" not in str(error)


def test_cause_is_never_exposed_in_public_output() -> None:
    secret_path = "/private/secret/token-file"
    try:
        raise CommerceOpsError("wrapped failure") from PermissionError(secret_path)
    except CommerceOpsError as error:
        payload = error.to_public()
        assert secret_path not in str(payload)
        assert secret_path not in str(error)
        assert secret_path not in repr(error)


def test_details_are_deep_copied_on_construction() -> None:
    mutable = {"items": ["a"], "inner": {"x": 1}}
    error = CommerceOpsError("m", details=mutable)
    mutable["items"].append("b")
    mutable["inner"]["x"] = 99
    mutable["extra"] = "leak"
    assert error.details == {"items": ["a"], "inner": {"x": 1}}


def test_details_nested_mutation_cannot_affect_internal_state() -> None:
    error = CommerceOpsError(
        "m",
        details={
            "nested": {"items": ["a", "b"], "count": 1},
            "list": [{"key": "value"}],
        },
    )
    # 任意嵌套引用上的修改都必须只作用于副本
    error.details["nested"]["items"].append("hacked")
    error.details["nested"]["count"] = 99
    error.details["list"][0]["key"] = "hacked"
    error.details["new_key"] = "hacked"
    assert error.details == {
        "nested": {"items": ["a", "b"], "count": 1},
        "list": [{"key": "value"}],
    }
    assert error.to_public()["details"] == {
        "nested": {"items": ["a", "b"], "count": 1},
        "list": [{"key": "value"}],
    }


def test_to_public_mutation_does_not_affect_internal_state() -> None:
    error = CommerceOpsError("m", details={"items": ["a"]})
    payload = error.to_public()
    payload["details"]["items"].append("hacked")
    payload["code"] = "mutated"
    assert error.to_public() == {
        "code": "internal_error",
        "message": "m",
        "details": {"items": ["a"]},
    }
    assert error.details == {"items": ["a"]}


def test_subclass_default_codes() -> None:
    assert InvalidArgumentError("m").code is ErrorCode.INVALID_ARGUMENT
    assert UnauthenticatedError("m").code is ErrorCode.UNAUTHORIZED
    assert PermissionDeniedError("m").code is ErrorCode.FORBIDDEN
    assert NotFoundError("m").code is ErrorCode.NOT_FOUND
    assert ConflictError("m").code is ErrorCode.CONFLICT
    assert InvalidStateError("m").code is ErrorCode.INVALID_STATE
    assert ValidationFailedError("m").code is ErrorCode.VALIDATION_FAILED
    assert IdempotencyConflictError("m").code is ErrorCode.IDEMPOTENCY_CONFLICT
    assert ConfigurationError("m").code is ErrorCode.CONFIGURATION


def test_validation_failed_builds_structured_field_issues() -> None:
    issue = FieldIssue(field="sku", code="required", message="sku is required")
    error = ValidationFailedError("validation failed", issues=[issue])
    payload = error.to_public()
    assert payload["details"]["fields"] == [
        {"field": "sku", "code": "required", "message": "sku is required"}
    ]


def test_field_issue_rejects_empty_fields() -> None:
    with pytest.raises(ValueError):
        FieldIssue(field="", code="required", message="x")
    with pytest.raises(ValueError):
        FieldIssue(field="sku", code="", message="x")


def test_validation_failed_issues_are_copied() -> None:
    issues = [FieldIssue(field="sku", code="required", message="required")]
    error = ValidationFailedError(issues=issues)
    issues.append(FieldIssue(field="name", code="required", message="required"))
    assert len(error.to_public()["details"]["fields"]) == 1


@pytest.mark.parametrize("bad_details", [{}, None])
def test_details_accept_empty_or_none(bad_details: dict[str, object] | None) -> None:
    error = CommerceOpsError("m", details=bad_details)
    assert error.details == {}


@pytest.mark.parametrize(
    "unsafe_details",
    [
        {"at": dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)},
        {"blob": b"bytes"},
        {"nested": {"payload": object()}},
        {"nan": float("nan")},
        {1: "x"},  # type: ignore[dict-item]
    ],
)
def test_details_reject_non_json_safe_values(unsafe_details: object) -> None:
    with pytest.raises(ValueError):
        CommerceOpsError("m", details=unsafe_details)  # type: ignore[arg-type]


def test_error_requires_non_empty_message() -> None:
    with pytest.raises(ValueError):
        CommerceOpsError("   ")
    with pytest.raises(TypeError):
        CommerceOpsError("m", code="not-an-error-code")  # type: ignore[arg-type]
