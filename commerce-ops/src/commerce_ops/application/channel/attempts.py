"""Submission Attempt 合同（S6-01，V2 12.5）。

Submission 不可覆盖；每次实际执行记录为一个**追加式 Attempt**（``Submission`` 的
``attempts`` 元组只增不减，见 ``submissions.py``）。Attempt 语义：

- ``kind``：``SEND``（实际渠道写请求：publish/update/stop）或 ``RECONCILE``
  （UNKNOWN 后的**只读**对账查询，V2 13.2）。
- ``outcome``：``SUCCEEDED``/``FAILED``/``UNKNOWN``。``FAILED`` 必须携带已分类
  ``ChannelError``（局部/全局见 ``errors.py``）；``UNKNOWN`` 必须携带不确定传输
  reason（超时/断线/响应解析失败/响应丢失），**禁止**把不确定当作失败或成功。
- Attempt 是**已完成**执行的记录：``started_at``/``finished_at`` 均必填且
  ``finished_at >= started_at``；执行中状态由 ``Submission.status`` 承载。
- 系统**不自动重试**：新的 SEND 只能由用户显式「重新提交」生成新 Submission（见
  ``operations.resubmit_submission``），Attempt 记录永不改写。
- 请求/响应只保存脱敏快照与白名单 header（``SanitizedExchange``）。

本模块只用 Python 标准库与既有 ``application.contracts``。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601
from commerce_ops.application.contracts.errors import InvalidArgumentError

from ._common import _invalid, clean_identity_token, clean_optional_free_text
from .errors import ChannelError
from .exchange import SanitizedExchange


class AttemptKind(StrEnum):
    """Attempt 执行种类：写请求（SEND）或只读对账（RECONCILE）。"""

    SEND = "send"
    RECONCILE = "reconcile"


class AttemptOutcome(StrEnum):
    """Attempt 完成结果：明确成功 / 明确失败 / 不确定（UNKNOWN）。"""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"


class UncertainReason(StrEnum):
    """不确定传输 reason（UNKNOWN 的必须原因；V2 13.2）。

    超时、断线、响应解析失败、响应丢失统一进入 UNKNOWN；**禁止盲目重发**，必须先
    只读对账（先查询渠道确认不存在目标后才允许新的重试尝试）。
    ``RECONCILE_UNRESOLVED`` 表示只读对账已执行但仍无法确认目标状态
    （对应 Submission 的 ``needs_review`` 结果），同样不是明确失败。
    """

    TIMEOUT = "timeout"
    CONNECTION_DROPPED = "connection_dropped"
    RESPONSE_PARSE_FAILED = "response_parse_failed"
    RESPONSE_LOST = "response_lost"
    RECONCILE_UNRESOLVED = "reconcile_unresolved"


def parse_uncertain_reason(token: Any) -> UncertainReason:
    """解析不确定 reason token；**精确匹配**；未知值拒绝。"""
    if isinstance(token, UncertainReason):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "uncertain reason must be a string",
            details={"field": "uncertain_reason", "reason": "invalid_type"},
        )
    try:
        return UncertainReason(token)
    except ValueError as exc:
        raise InvalidArgumentError(
            "unknown uncertain reason",
            details={"field": "uncertain_reason", "reason": "unknown_reason"},
        ) from exc


@dataclass(frozen=True, slots=True)
class SubmissionAttempt:
    """一次已完成执行的追加式记录（不可变；构造即校验跨字段不变量）。

    不变量：``error`` 当且仅当 ``outcome is FAILED``；``uncertain_reason`` 当且仅当
    ``outcome is UNKNOWN``；``exchange`` 必填（RECONCILE 的响应可能为 None）；
    ``sequence`` 为该 Submission 内第 N 次执行（>=1，由 ``Submission`` 方法校验
    连续追加）；``started_at``/``finished_at`` 均为 tz-aware 且不回退。
    """

    attempt_id: str
    submission_id: str
    sequence: int
    kind: AttemptKind
    outcome: AttemptOutcome
    started_at: datetime
    finished_at: datetime
    exchange: SanitizedExchange
    error: ChannelError | None = None
    uncertain_reason: UncertainReason | None = None
    note: str | None = None

    def __post_init__(self) -> None:
        attempt_id = clean_identity_token(self.attempt_id, field="attempt_id")
        submission_id = clean_identity_token(self.submission_id, field="submission_id")
        if isinstance(self.sequence, bool) or not isinstance(self.sequence, int) or self.sequence < 1:
            raise _invalid("sequence", "invalid_sequence", "sequence must be a positive integer")
        if not isinstance(self.kind, AttemptKind):
            raise InvalidArgumentError(
                "kind must be an AttemptKind member",
                details={"field": "kind", "reason": "invalid_kind"},
            )
        if not isinstance(self.outcome, AttemptOutcome):
            raise InvalidArgumentError(
                "outcome must be an AttemptOutcome member",
                details={"field": "outcome", "reason": "invalid_outcome"},
            )
        started_at = ensure_aware_datetime(self.started_at, field="started_at")
        finished_at = ensure_aware_datetime(self.finished_at, field="finished_at")
        if finished_at < started_at:
            raise InvalidArgumentError(
                "finished_at must not be before started_at",
                details={"field": "finished_at", "reason": "timeline_reversed"},
            )
        if not isinstance(self.exchange, SanitizedExchange):
            raise _invalid("exchange", "invalid_exchange", "exchange must be a SanitizedExchange")
        error = self.error
        if error is not None and not isinstance(error, ChannelError):
            raise _invalid("error", "invalid_error", "error must be a ChannelError")
        uncertain = self.uncertain_reason
        if uncertain is not None:
            uncertain = parse_uncertain_reason(uncertain)
        if self.outcome is AttemptOutcome.FAILED:
            if error is None:
                raise InvalidArgumentError(
                    "failed attempt requires a classified error",
                    details={"field": "error", "reason": "missing"},
                )
            if uncertain is not None:
                raise InvalidArgumentError(
                    "failed attempt must not carry an uncertain reason",
                    details={"field": "uncertain_reason", "reason": "invalid"},
                )
        elif self.outcome is AttemptOutcome.UNKNOWN:
            if error is not None:
                raise InvalidArgumentError(
                    "unknown attempt must not carry a classified error",
                    details={"field": "error", "reason": "invalid"},
                )
            if uncertain is None:
                raise InvalidArgumentError(
                    "unknown attempt requires an uncertain transport reason",
                    details={"field": "uncertain_reason", "reason": "missing"},
                )
        else:  # SUCCEEDED
            if error is not None or uncertain is not None:
                raise InvalidArgumentError(
                    "succeeded attempt must not carry error or uncertain reason",
                    details={"field": "error", "reason": "invalid"},
                )
        note = clean_optional_free_text(self.note, field="note")
        object.__setattr__(self, "attempt_id", attempt_id)
        object.__setattr__(self, "submission_id", submission_id)
        object.__setattr__(self, "sequence", self.sequence)
        object.__setattr__(self, "kind", self.kind)
        object.__setattr__(self, "outcome", self.outcome)
        object.__setattr__(self, "started_at", started_at)
        object.__setattr__(self, "finished_at", finished_at)
        object.__setattr__(self, "exchange", self.exchange)
        object.__setattr__(self, "error", error)
        object.__setattr__(self, "uncertain_reason", uncertain)
        object.__setattr__(self, "note", note)

    def to_public(self) -> dict[str, Any]:
        """确定性 JSON 安全公开结构（error 只含安全分类，不泄漏内容）。"""
        return {
            "attempt_id": self.attempt_id,
            "submission_id": self.submission_id,
            "sequence": self.sequence,
            "kind": self.kind.value,
            "outcome": self.outcome.value,
            "started_at": to_iso8601(self.started_at),
            "finished_at": to_iso8601(self.finished_at),
            "exchange": self.exchange.to_public(),
            "error": self.error.to_public() if self.error is not None else None,
            "uncertain_reason": (
                self.uncertain_reason.value if self.uncertain_reason is not None else None
            ),
            "note": self.note,
        }
