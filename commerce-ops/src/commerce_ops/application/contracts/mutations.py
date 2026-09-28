"""Mutation Journal 合同（S1-01，V2 设计 4.1、6.2）。

- ``MutationStatus`` 包含 ``pending``、``completed``、``needs_review`` 与仅用于
  ``product.apply`` 失败终止的 ``aborted``。
- ``MutationJournalRecord`` 是不可变 journal 记录：pending → completed / needs_review，
  以及 needs_review → aborted
  的迁移返回**新实例**，原实例不变（供审计与并发比较）。
- ``payload_ref`` 为不透明机器引用（如待落盘的 Revision 临时产物引用），由
  S1-04 Mutation 执行器在恢复时使用；不在此层展开含义。
- actor/source/request_id 等审计字段不放入 journal（属于 S1-05 Audit 合同；
  执行器的 ExecutionContext 已携带这些信息）。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Any

from ._tokens import clean_free_text, clean_optional_token, clean_required_token, validate_operation_token
from .dto import as_public, ensure_aware_datetime, utc_now
from .errors import InvalidArgumentError, InvalidStateError


class MutationStatus(StrEnum):
    """Mutation Journal 状态。``aborted`` 只表示 Product Apply 的失败终止。"""

    PENDING = "pending"
    COMPLETED = "completed"
    NEEDS_REVIEW = "needs_review"
    ABORTED = "aborted"


@dataclass(frozen=True, slots=True)
class MutationJournalRecord:
    """Mutation Journal 记录（不可变；构造即校验跨字段不变量）。"""

    mutation_id: str
    operation: str
    status: MutationStatus = MutationStatus.PENDING
    idempotency_key: str | None = None
    payload_ref: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    completed_at: datetime | None = None
    needs_review_reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "mutation_id", clean_required_token(self.mutation_id, field="mutation_id"))
        object.__setattr__(self, "operation", validate_operation_token(self.operation))
        if not isinstance(self.status, MutationStatus):
            raise InvalidArgumentError(
                "status must be a MutationStatus member",
                details={"field": "status", "reason": "invalid_status"},
            )
        object.__setattr__(self, "idempotency_key", clean_optional_token(self.idempotency_key, field="idempotency_key"))
        object.__setattr__(self, "payload_ref", clean_optional_token(self.payload_ref, field="payload_ref"))
        created_at = ensure_aware_datetime(self.created_at, field="created_at") if self.created_at is not None else utc_now()
        updated_at = ensure_aware_datetime(self.updated_at, field="updated_at") if self.updated_at is not None else created_at
        if updated_at < created_at:
            raise InvalidStateError(
                "updated_at must not be earlier than created_at",
                details={"field": "updated_at", "reason": "invalid_timeline"},
            )
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "updated_at", updated_at)
        completed_at = (
            ensure_aware_datetime(self.completed_at, field="completed_at")
            if self.completed_at is not None
            else None
        )
        if self.status is MutationStatus.COMPLETED:
            if completed_at is None:
                raise InvalidStateError(
                    "a completed journal record requires completed_at",
                    details={"field": "completed_at", "reason": "missing"},
                )
            if completed_at < created_at:
                raise InvalidStateError(
                    "completed_at must not be earlier than created_at",
                    details={"field": "completed_at", "reason": "invalid_timeline"},
                )
        elif completed_at is not None:
            raise InvalidStateError(
                "completed_at is only allowed for completed records",
                details={"field": "completed_at", "reason": "invalid_status"},
            )
        object.__setattr__(self, "completed_at", completed_at)
        reason = clean_free_text(self.needs_review_reason, field="needs_review_reason")
        if self.status in (MutationStatus.NEEDS_REVIEW, MutationStatus.ABORTED) and reason is None:
            raise InvalidArgumentError(
                "a review or aborted journal record requires a reason",
                details={"field": "needs_review_reason", "reason": "missing"},
            )
        if self.status not in (MutationStatus.NEEDS_REVIEW, MutationStatus.ABORTED) and reason is not None:
            raise InvalidStateError(
                "needs_review_reason is only allowed for needs_review or aborted records",
                details={"field": "needs_review_reason", "reason": "invalid_status"},
            )
        if self.status is MutationStatus.ABORTED and self.operation != "product.apply":
            raise InvalidStateError(
                "only product.apply journal records can be aborted",
                details={"field": "operation", "reason": "invalid_aborted_operation"},
            )
        object.__setattr__(self, "needs_review_reason", reason)

    @property
    def is_terminal(self) -> bool:
        return self.status is not MutationStatus.PENDING

    def mark_completed(self, *, completed_at: datetime | None = None) -> "MutationJournalRecord":
        """pending → completed（返回新实例；非 pending 抛 InvalidStateError）。"""
        if self.status is not MutationStatus.PENDING:
            raise InvalidStateError(
                "only pending journal records can be completed",
                details={"field": "status", "reason": "invalid_transition"},
            )
        at = ensure_aware_datetime(completed_at, field="completed_at") if completed_at is not None else utc_now()
        if at < self.created_at:
            raise InvalidStateError(
                "completed_at must not be earlier than created_at",
                details={"field": "completed_at", "reason": "invalid_timeline"},
            )
        return replace(
            self,
            status=MutationStatus.COMPLETED,
            updated_at=at,
            completed_at=at,
        )

    def mark_needs_review(self, *, reason: str, at: datetime | None = None) -> "MutationJournalRecord":
        """pending → needs_review（返回新实例；需 reason；非 pending 抛 InvalidStateError）。"""
        if self.status is not MutationStatus.PENDING:
            raise InvalidStateError(
                "only pending journal records can be moved to needs_review",
                details={"field": "status", "reason": "invalid_transition"},
            )
        cleaned = clean_free_text(reason, field="needs_review_reason")
        if cleaned is None:
            raise InvalidArgumentError(
                "needs_review reason must not be empty",
                details={"field": "needs_review_reason", "reason": "missing"},
            )
        at = ensure_aware_datetime(at, field="at") if at is not None else utc_now()
        if at < self.created_at:
            raise InvalidStateError(
                "review timestamp must not be earlier than created_at",
                details={"field": "at", "reason": "invalid_timeline"},
            )
        return replace(
            self,
            status=MutationStatus.NEEDS_REVIEW,
            updated_at=at,
            needs_review_reason=cleaned,
        )

    def mark_aborted(self, *, at: datetime | None = None) -> "MutationJournalRecord":
        """needs_review → aborted（仅 ``product.apply``；保留原失败原因）。"""
        if self.status is not MutationStatus.NEEDS_REVIEW:
            raise InvalidStateError(
                "only needs_review journal records can be aborted",
                details={"field": "status", "reason": "invalid_transition"},
            )
        if self.operation != "product.apply":
            raise InvalidStateError(
                "only product.apply journal records can be aborted",
                details={"field": "operation", "reason": "invalid_aborted_operation"},
            )
        at = ensure_aware_datetime(at, field="at") if at is not None else utc_now()
        if at < self.updated_at:
            raise InvalidStateError(
                "abort timestamp must not be earlier than updated_at",
                details={"field": "at", "reason": "invalid_timeline"},
            )
        return replace(
            self,
            status=MutationStatus.ABORTED,
            updated_at=at,
        )

    def to_public(self) -> dict[str, Any]:
        return as_public(self)
