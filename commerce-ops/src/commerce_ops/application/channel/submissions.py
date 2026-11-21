"""Submission 状态机与不可变合同（S6-01，V2 12.5 / 13）。

Submission 是每次业务发布的持久实体：冻结最终渠道 payload 与哈希、只执行一次
（每次**人工确认**只触发一次渠道写请求）、不可覆盖；每次实际执行追加一条
``SubmissionAttempt``（``attempts`` 元组只增不减）。

冻结状态集（**只增不改**，新增须 Codex 审核；字符串值即稳定机器码）：

    draft, confirmed, queued, blocked, sending, succeeded, failed,
    unknown, reconciling, needs_review, canceled

允许迁移（其余一律非法，fail-closed 抛 ``InvalidStateError``）：

    draft → queued | confirmed          （创建后入队 / 先冻结再入队）
    confirmed → queued | blocked        （冻结后入队 / 发送前门禁失败）
    queued → sending | blocked          （Worker 领取执行 / 发送前门禁失败）
    blocked → queued                    （用户修复后显式「重新检查并执行」）
    sending → succeeded | failed | unknown
    unknown → reconciling               （只读对账，禁止自动重发）
    failed → reconciling                （仅最新 SEND 歧义时开放，只读核对）
    reconciling → succeeded | failed | needs_review
    needs_review → reconciling          （仅经批准的中断只读对账恢复）

取消/删除边界（V2 13.4）：``draft`` 可**删除**（记录移除）；``confirmed``/
``queued``/``blocked`` 可**取消**（→ ``canceled``，保留历史并记录原因）；
``sending``（已触发渠道写）/``unknown``（须先对账）/``succeeded`` 不可取消。
最终状态：``succeeded``/``failed``/``needs_review``/``canceled``；``failed`` 仅在最新
SEND 仍有歧义时允许进入只读对账，不改变原发送记录或重提资格。
``failed`` 后的显式「重新提交」生成**新** Submission（见
``operations.resubmit_submission``），旧记录保持终态。

传输纪律（V2 13.2）：超时/断线/响应解析失败/响应丢失 → ``unknown``（Attempt 携带
``UncertainReason``），系统不自动重发；``failed`` 只用于**明确**失败（Attempt 携带
已分类 ``ChannelError``）。错误范围（局部/全局）见 ``errors.py``。

状态变化一律返回**新不可变 DTO**，原对象不变（供审计与并发比较）。本模块只用
Python 标准库与既有 ``application.contracts``；无存储/IO。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
import re
from typing import Any, Mapping

from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601, utc_now
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError

from ._common import (
    clean_identity_token,
    clean_optional_free_text,
    clean_optional_identity_token,
)
from .accounts import Channel, parse_channel
from .attempts import (
    AttemptKind,
    AttemptOutcome,
    SubmissionAttempt,
)
from .payload import FrozenPayload


class SubmissionStatus(StrEnum):
    """Submission 冻结状态集（11 值，只增不改）。"""

    DRAFT = "draft"
    CONFIRMED = "confirmed"
    QUEUED = "queued"
    BLOCKED = "blocked"
    SENDING = "sending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"
    RECONCILING = "reconciling"
    NEEDS_REVIEW = "needs_review"
    CANCELED = "canceled"


def parse_submission_status(token: Any) -> SubmissionStatus:
    """解析 Submission 状态 token；**精确匹配**；未知值拒绝。"""
    if isinstance(token, SubmissionStatus):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "submission status must be a string",
            details={"field": "status", "reason": "invalid_type"},
        )
    try:
        return SubmissionStatus(token)
    except ValueError as exc:
        raise InvalidArgumentError(
            "unknown submission status",
            details={"field": "status", "reason": "unknown_status"},
        ) from exc


class SubmissionOperation(StrEnum):
    """Submission 的业务意图（首版三值）。"""

    PUBLISH = "publish"
    UPDATE = "update"
    STOP = "stop"


def parse_submission_operation(token: Any) -> SubmissionOperation:
    """解析 Submission 操作 token；**精确匹配**；未知值拒绝。"""
    if isinstance(token, SubmissionOperation):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "submission operation must be a string",
            details={"field": "operation", "reason": "invalid_type"},
        )
    try:
        return SubmissionOperation(token)
    except ValueError as exc:
        raise InvalidArgumentError(
            "unknown submission operation",
            details={"field": "operation", "reason": "unknown_operation"},
        ) from exc


# 允许迁移表（冻结）：键 = (from, to)。其余组合一律非法（fail-closed）。
_ALLOWED_TRANSITIONS: frozenset[tuple[SubmissionStatus, SubmissionStatus]] = frozenset(
    {
        (SubmissionStatus.DRAFT, SubmissionStatus.QUEUED),
        (SubmissionStatus.DRAFT, SubmissionStatus.CONFIRMED),
        (SubmissionStatus.CONFIRMED, SubmissionStatus.QUEUED),
        (SubmissionStatus.CONFIRMED, SubmissionStatus.BLOCKED),
        (SubmissionStatus.QUEUED, SubmissionStatus.SENDING),
        (SubmissionStatus.QUEUED, SubmissionStatus.BLOCKED),
        (SubmissionStatus.BLOCKED, SubmissionStatus.QUEUED),
        (SubmissionStatus.SENDING, SubmissionStatus.SUCCEEDED),
        (SubmissionStatus.SENDING, SubmissionStatus.FAILED),
        (SubmissionStatus.SENDING, SubmissionStatus.UNKNOWN),
        (SubmissionStatus.UNKNOWN, SubmissionStatus.RECONCILING),
        (SubmissionStatus.NEEDS_REVIEW, SubmissionStatus.RECONCILING),
        (SubmissionStatus.FAILED, SubmissionStatus.RECONCILING),
        (SubmissionStatus.RECONCILING, SubmissionStatus.SUCCEEDED),
        (SubmissionStatus.RECONCILING, SubmissionStatus.FAILED),
        (SubmissionStatus.RECONCILING, SubmissionStatus.NEEDS_REVIEW),
        # 取消（V2 13.4）：confirmed / queued / blocked → canceled
        (SubmissionStatus.CONFIRMED, SubmissionStatus.CANCELED),
        (SubmissionStatus.QUEUED, SubmissionStatus.CANCELED),
        (SubmissionStatus.BLOCKED, SubmissionStatus.CANCELED),
    }
)

# 最终结果状态；FAILED 可按上述窄条件进入只读对账。
_TERMINAL_STATUSES: frozenset[SubmissionStatus] = frozenset(
    {
        SubmissionStatus.SUCCEEDED,
        SubmissionStatus.FAILED,
        SubmissionStatus.NEEDS_REVIEW,
        SubmissionStatus.CANCELED,
    }
)

_CANCELLABLE_STATUSES: frozenset[SubmissionStatus] = frozenset(
    {SubmissionStatus.CONFIRMED, SubmissionStatus.QUEUED, SubmissionStatus.BLOCKED}
)


def can_transition(source: SubmissionStatus, target: SubmissionStatus) -> bool:
    """判断状态迁移是否在冻结迁移表中（纯函数；非法组合返回 False）。"""
    source = parse_submission_status(source)
    target = parse_submission_status(target)
    return (source, target) in _ALLOWED_TRANSITIONS


def _require_transition(source: SubmissionStatus, target: SubmissionStatus) -> None:
    if not can_transition(source, target):
        raise InvalidStateError(
            "illegal submission state transition",
            details={
                "field": "status",
                "reason": "illegal_transition",
                "from": source.value,
                "to": target.value,
            },
        )


@dataclass(frozen=True, slots=True)
class Submission:
    """一次发布业务实体（不可变；构造即校验；V2 12.5/13）。

    冻结字段：``submission_id``、渠道/账号、``operation``、目标 ``listing_key``、
    关联 ``plan_id``/``source_revision_id``、冻结 ``payload``（FrozenPayload +
    内容哈希）、``idempotency_key``、创建者/时间、状态与状态相关元数据、追加式
    ``attempts`` 元组。**payload 构造后不可覆盖**；Worker 只发送冻结 payload。
    """

    submission_id: str
    channel: Channel
    channel_account_key: str
    operation: SubmissionOperation
    listing_key: str
    payload: FrozenPayload
    created_by: str
    created_at: datetime
    status: SubmissionStatus = SubmissionStatus.DRAFT
    plan_id: str | None = None
    source_revision_id: str | None = None
    idempotency_key: str | None = None
    resubmits_submission_id: str | None = None
    attempts: tuple[SubmissionAttempt, ...] = ()
    updated_at: datetime | None = None
    # 状态相关元数据（只允许出现在对应状态；见 __post_init__）
    confirmed_at: datetime | None = None
    queued_at: datetime | None = None
    sending_started_at: datetime | None = None
    blocked_reason: str | None = None
    blocked_at: datetime | None = None
    needs_review_reason: str | None = None
    canceled_reason: str | None = None
    canceled_by: str | None = None
    canceled_at: datetime | None = None

    def __post_init__(self) -> None:
        submission_id = clean_identity_token(self.submission_id, field="submission_id")
        channel = parse_channel(self.channel)
        account_key = clean_identity_token(self.channel_account_key, field="channel_account_key")
        operation = parse_submission_operation(self.operation)
        listing_key = clean_identity_token(self.listing_key, field="listing_key")
        if not isinstance(self.payload, FrozenPayload):
            raise InvalidArgumentError(
                "payload must be a FrozenPayload",
                details={"field": "payload", "reason": "invalid_payload"},
            )
        created_by = clean_identity_token(self.created_by, field="created_by")
        created_at = ensure_aware_datetime(self.created_at, field="created_at")
        status = parse_submission_status(self.status)
        plan_id = clean_optional_identity_token(self.plan_id, field="plan_id")
        source_revision_id = clean_optional_identity_token(
            self.source_revision_id, field="source_revision_id"
        )
        idempotency_key = clean_optional_identity_token(
            self.idempotency_key, field="idempotency_key"
        )
        resubmits = clean_optional_identity_token(
            self.resubmits_submission_id, field="resubmits_submission_id"
        )
        if resubmits == submission_id:
            raise InvalidArgumentError(
                "a submission must not resubmit itself",
                details={"field": "resubmits_submission_id", "reason": "self_reference"},
            )
        attempts = self._normalize_attempts(self.attempts, submission_id=submission_id)
        updated_at = (
            ensure_aware_datetime(self.updated_at, field="updated_at")
            if self.updated_at is not None
            else created_at
        )
        if updated_at < created_at:
            raise InvalidArgumentError(
                "updated_at must not be before created_at",
                details={"field": "updated_at", "reason": "timeline_reversed"},
            )
        # 状态相关元数据（只要求当前状态所需字段**存在**；历史标记允许保留，
        # 记录该阶段最后发生的时间/原因，供审计与展示）。
        confirmed_at = self._optional_aware(self.confirmed_at, "confirmed_at")
        queued_at = self._optional_aware(self.queued_at, "queued_at")
        sending_started_at = self._optional_aware(self.sending_started_at, "sending_started_at")
        blocked_reason = clean_optional_free_text(self.blocked_reason, field="blocked_reason")
        blocked_at = self._optional_aware(self.blocked_at, "blocked_at")
        needs_review_reason = clean_optional_free_text(
            self.needs_review_reason, field="needs_review_reason"
        )
        canceled_reason = clean_optional_free_text(self.canceled_reason, field="canceled_reason")
        canceled_by = clean_optional_identity_token(self.canceled_by, field="canceled_by")
        canceled_at = self._optional_aware(self.canceled_at, "canceled_at")
        self._validate_status_metadata(
            status=status,
            confirmed_at=confirmed_at,
            queued_at=queued_at,
            sending_started_at=sending_started_at,
            blocked_reason=blocked_reason,
            blocked_at=blocked_at,
            needs_review_reason=needs_review_reason,
            canceled_reason=canceled_reason,
            canceled_by=canceled_by,
            canceled_at=canceled_at,
        )
        object.__setattr__(self, "submission_id", submission_id)
        object.__setattr__(self, "channel", channel)
        object.__setattr__(self, "channel_account_key", account_key)
        object.__setattr__(self, "operation", operation)
        object.__setattr__(self, "listing_key", listing_key)
        object.__setattr__(self, "payload", self.payload)
        object.__setattr__(self, "created_by", created_by)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "plan_id", plan_id)
        object.__setattr__(self, "source_revision_id", source_revision_id)
        object.__setattr__(self, "idempotency_key", idempotency_key)
        object.__setattr__(self, "resubmits_submission_id", resubmits)
        object.__setattr__(self, "attempts", attempts)
        object.__setattr__(self, "updated_at", updated_at)
        object.__setattr__(self, "confirmed_at", confirmed_at)
        object.__setattr__(self, "queued_at", queued_at)
        object.__setattr__(self, "sending_started_at", sending_started_at)
        object.__setattr__(self, "blocked_reason", blocked_reason)
        object.__setattr__(self, "blocked_at", blocked_at)
        object.__setattr__(self, "needs_review_reason", needs_review_reason)
        object.__setattr__(self, "canceled_reason", canceled_reason)
        object.__setattr__(self, "canceled_by", canceled_by)
        object.__setattr__(self, "canceled_at", canceled_at)

    # -- 构造内部辅助 --------------------------------------------------------

    @staticmethod
    def _optional_aware(value: datetime | None, field: str) -> datetime | None:
        if value is None:
            return None
        return ensure_aware_datetime(value, field=field)

    @staticmethod
    def _normalize_attempts(
        attempts: Any, *, submission_id: str
    ) -> tuple[SubmissionAttempt, ...]:
        if not isinstance(attempts, tuple) and not isinstance(attempts, list):
            raise InvalidArgumentError(
                "attempts must be a sequence",
                details={"field": "attempts", "reason": "invalid_type"},
            )
        frozen = tuple(attempts)
        expected = 1
        for attempt in frozen:
            if not isinstance(attempt, SubmissionAttempt):
                raise InvalidArgumentError(
                    "attempts must contain SubmissionAttempt",
                    details={"field": "attempts", "reason": "invalid_attempt"},
                )
            if attempt.submission_id != submission_id:
                raise InvalidArgumentError(
                    "attempt submission_id mismatch",
                    details={"field": "attempts", "reason": "submission_mismatch"},
                )
            if attempt.sequence != expected:
                raise InvalidArgumentError(
                    "attempt sequences must be contiguous",
                    details={"field": "attempts", "reason": "sequence_gap"},
                )
            expected += 1
        return frozen

    @staticmethod
    def _validate_status_metadata(
        *,
        status: SubmissionStatus,
        confirmed_at: datetime | None,
        queued_at: datetime | None,
        sending_started_at: datetime | None,
        blocked_reason: str | None,
        blocked_at: datetime | None,
        needs_review_reason: str | None,
        canceled_reason: str | None,
        canceled_by: str | None,
        canceled_at: datetime | None,
    ) -> None:
        """只要求当前状态所需元数据**存在**（缺失即构造失败，fail-closed）。

        历史标记（如已取消前的 ``queued_at``/``blocked_reason``）允许保留在记录上，
        作为该阶段最后发生的时间/原因供审计与展示；不存在矛盾语义。
        """

        def require_missing(field: str) -> None:
            raise InvalidArgumentError(
                f"{field} is required for status {status.value!r}",
                details={"field": field, "reason": "missing"},
            )

        if status is SubmissionStatus.CONFIRMED and confirmed_at is None:
            require_missing("confirmed_at")
        if status is SubmissionStatus.QUEUED and queued_at is None:
            require_missing("queued_at")
        if status is SubmissionStatus.SENDING and sending_started_at is None:
            require_missing("sending_started_at")
        if status is SubmissionStatus.BLOCKED and (blocked_reason is None or blocked_at is None):
            require_missing("blocked_reason")
        if status is SubmissionStatus.NEEDS_REVIEW and needs_review_reason is None:
            require_missing("needs_review_reason")
        if status is SubmissionStatus.CANCELED and (
            canceled_reason is None or canceled_by is None or canceled_at is None
        ):
            require_missing("canceled_reason")

    # -- 属性 ----------------------------------------------------------------

    @property
    def is_terminal(self) -> bool:
        """是否已有最终业务结果（含允许歧义 FAILED 进入只读对账的情形）。"""
        return self.status in _TERMINAL_STATUSES

    @property
    def can_cancel(self) -> bool:
        """是否可取消（V2 13.4：confirmed/queued/blocked）。"""
        return self.status in _CANCELLABLE_STATUSES

    @property
    def can_delete(self) -> bool:
        """是否可删除记录（仅 draft 草稿可删，V2 13.4）。"""
        return self.status is SubmissionStatus.DRAFT

    @property
    def payload_sha256(self) -> str:
        """冻结 payload 的内容哈希（由 payload 内容计算）。"""
        return self.payload.payload_sha256

    # -- 状态迁移（一律返回新不可变 DTO；非法迁移 fail-closed） ---------------

    def _advance(
        self,
        target: SubmissionStatus,
        *,
        at: datetime,
        updates: Mapping[str, Any],
    ) -> Submission:
        _require_transition(self.status, target)
        payload = dict(updates)
        payload["status"] = target
        payload["updated_at"] = ensure_aware_datetime(at, field="at")
        return replace(self, **payload)

    def queue(self, *, at: datetime | None = None) -> Submission:
        """``draft``/``confirmed`` → ``queued``：确认入队（单次人工确认）。"""
        at = at or utc_now()
        return self._advance(
            SubmissionStatus.QUEUED,
            at=at,
            updates={"queued_at": at},
        )

    def confirm(self, *, at: datetime | None = None) -> Submission:
        """``draft`` → ``confirmed``：单独冻结步骤（可选的先冻结再入队路径）。"""
        at = at or utc_now()
        return self._advance(
            SubmissionStatus.CONFIRMED,
            at=at,
            updates={"confirmed_at": at},
        )

    def block(self, *, reason: str, at: datetime | None = None) -> Submission:
        """``confirmed``/``queued`` → ``blocked``：发送前门禁失败（库存/账号等）。"""
        at = at or utc_now()
        reason_text = clean_optional_free_text(reason, field="blocked_reason")
        if reason_text is None:
            raise InvalidArgumentError(
                "block requires a reason",
                details={"field": "blocked_reason", "reason": "missing"},
            )
        return self._advance(
            SubmissionStatus.BLOCKED,
            at=at,
            updates={"blocked_reason": reason_text, "blocked_at": at},
        )

    def requeue(self, *, at: datetime | None = None) -> Submission:
        """``blocked`` → ``queued``：用户修复后显式「重新检查并执行」。"""
        at = at or utc_now()
        return self._advance(SubmissionStatus.QUEUED, at=at, updates={"queued_at": at})

    def send_started(self, *, at: datetime | None = None) -> Submission:
        """``queued`` → ``sending``：Worker 领取执行（获取同 SKU 执行锁并重校验）。"""
        at = at or utc_now()
        return self._advance(
            SubmissionStatus.SENDING,
            at=at,
            updates={"sending_started_at": at},
        )

    def _finalize(self, target: SubmissionStatus, *, attempt: SubmissionAttempt) -> Submission:
        if not isinstance(attempt, SubmissionAttempt):
            raise InvalidArgumentError(
                "attempt must be a SubmissionAttempt",
                details={"field": "attempt", "reason": "invalid_attempt"},
            )
        if attempt.submission_id != self.submission_id:
            raise InvalidArgumentError(
                "attempt submission_id mismatch",
                details={"field": "attempt", "reason": "submission_mismatch"},
            )
        if attempt.sequence != len(self.attempts) + 1:
            raise InvalidArgumentError(
                "attempt sequence must follow the previous attempt",
                details={"field": "attempt", "reason": "sequence_gap"},
            )
        _require_transition(self.status, target)
        return replace(
            self,
            status=target,
            attempts=self.attempts + (attempt,),
            updated_at=attempt.finished_at,
        )

    def succeed(self, attempt: SubmissionAttempt) -> Submission:
        """``sending`` → ``succeeded``：渠道明确成功（attempt 为 SEND/SUCCEEDED）。

        时间以 attempt 的 ``started_at``/``finished_at`` 为准（Attempt 是已完成执行
        的记录），本方法不接受额外时间参数。"""
        if attempt.kind is not AttemptKind.SEND or attempt.outcome is not AttemptOutcome.SUCCEEDED:
            raise InvalidArgumentError(
                "succeed requires a SEND attempt with outcome SUCCEEDED",
                details={"field": "attempt", "reason": "invalid_attempt"},
            )
        return self._finalize(SubmissionStatus.SUCCEEDED, attempt=attempt)

    def fail(self, attempt: SubmissionAttempt) -> Submission:
        """``sending`` → ``failed``：**明确**失败（attempt 携带已分类错误）。

        明确失败**不自动重试**：用户修正后可显式「重新提交」生成新 Submission。
        超时/断线/响应解析失败/响应丢失**不属于**这里，走 ``mark_unknown``。
        时间以 attempt 为准，不接受额外时间参数。
        """
        if attempt.kind is not AttemptKind.SEND or attempt.outcome is not AttemptOutcome.FAILED:
            raise InvalidArgumentError(
                "fail requires a SEND attempt with outcome FAILED and a classified error",
                details={"field": "attempt", "reason": "invalid_attempt"},
            )
        return self._finalize(SubmissionStatus.FAILED, attempt=attempt)

    def mark_unknown(self, attempt: SubmissionAttempt) -> Submission:
        """``sending`` → ``unknown``：不确定传输（超时/断线/解析失败/丢失）。

        系统**禁止自动重发**；必须先行只读对账（``reconcile_start``）。UNKNOWN 记录
        「不确定暴露量」并阻止该部分库存再次发布。时间以 attempt 为准。
        """
        if attempt.kind is not AttemptKind.SEND or attempt.outcome is not AttemptOutcome.UNKNOWN:
            raise InvalidArgumentError(
                "mark_unknown requires a SEND attempt with outcome UNKNOWN",
                details={"field": "attempt", "reason": "invalid_attempt"},
            )
        return self._finalize(SubmissionStatus.UNKNOWN, attempt=attempt)

    def is_interrupted_reconcile(self) -> bool:
        """仅识别 Worker 中断恢复标记；Application 另核验持久 Job 证据。"""
        return (
            self.status is SubmissionStatus.NEEDS_REVIEW
            and self.needs_review_reason == "对账任务中断，结果未确认；请人工核对渠道后台后重新发起对账"
            and bool(self.attempts)
            and self.attempts[-1].kind is AttemptKind.SEND
            and self.attempts[-1].outcome is AttemptOutcome.UNKNOWN
        )

    def reconcile_start(self, *, at: datetime | None = None) -> Submission:
        """UNKNOWN 或仍有歧义的 FAILED → RECONCILING；只读对账，不重发 payload。"""
        if self.status is SubmissionStatus.FAILED and not has_ambiguous_latest_send_failure(self):
            raise InvalidStateError(
                "failed submission has no unresolved send outcome to reconcile",
                details={"field": "status", "reason": "not_reconcilable"},
            )
        if self.status is SubmissionStatus.NEEDS_REVIEW and not self.is_interrupted_reconcile():
            raise InvalidStateError(
                "only an interrupted read-only reconcile can be restarted",
                details={"field": "status", "reason": "not_reconcilable"},
            )
        at = at or utc_now()
        return self._advance(SubmissionStatus.RECONCILING, at=at, updates={})

    def reconcile_succeeded(self, attempt: SubmissionAttempt) -> Submission:
        """``reconciling`` → ``succeeded``：对账确认（渠道侧目标已确认/状态一致）。"""
        if attempt.kind is not AttemptKind.RECONCILE or attempt.outcome is not AttemptOutcome.SUCCEEDED:
            raise InvalidArgumentError(
                "reconcile_succeeded requires a RECONCILE attempt with outcome SUCCEEDED",
                details={"field": "attempt", "reason": "invalid_attempt"},
            )
        return self._finalize(SubmissionStatus.SUCCEEDED, attempt=attempt)

    def reconcile_failed(self, attempt: SubmissionAttempt) -> Submission:
        """``reconciling`` → ``failed``：对账确认渠道不存在目标且失败明确。"""
        if attempt.kind is not AttemptKind.RECONCILE or attempt.outcome is not AttemptOutcome.FAILED:
            raise InvalidArgumentError(
                "reconcile_failed requires a RECONCILE attempt with outcome FAILED",
                details={"field": "attempt", "reason": "invalid_attempt"},
            )
        return self._finalize(SubmissionStatus.FAILED, attempt=attempt)

    def needs_review(
        self,
        *,
        reason: str,
        attempt: SubmissionAttempt | None = None,
        at: datetime | None = None,
    ) -> Submission:
        """``reconciling`` → ``needs_review``：对账仍无法确认，由用户决定。"""
        if not can_transition(self.status, SubmissionStatus.NEEDS_REVIEW):
            raise InvalidStateError(
                "needs_review is only allowed from reconciling",
                details={
                    "field": "status",
                    "reason": "illegal_transition",
                    "from": self.status.value,
                    "to": SubmissionStatus.NEEDS_REVIEW.value,
                },
            )
        reason_text = clean_optional_free_text(reason, field="needs_review_reason")
        if reason_text is None:
            raise InvalidArgumentError(
                "needs_review requires a reason",
                details={"field": "needs_review_reason", "reason": "missing"},
            )
        at = at or utc_now()
        at_aware = ensure_aware_datetime(at, field="at")
        base = replace(
            self,
            status=SubmissionStatus.NEEDS_REVIEW,
            needs_review_reason=reason_text,
            updated_at=at_aware,
        )
        if attempt is not None:
            if attempt.kind is not AttemptKind.RECONCILE:
                raise InvalidArgumentError(
                    "needs_review attempt must be a RECONCILE attempt",
                    details={"field": "attempt", "reason": "invalid_attempt"},
                )
            if attempt.outcome is not AttemptOutcome.UNKNOWN or attempt.uncertain_reason is None:
                raise InvalidArgumentError(
                    "needs_review attempt must carry an unresolved reconcile outcome",
                    details={"field": "attempt", "reason": "invalid_attempt"},
                )
            if attempt.submission_id != self.submission_id:
                raise InvalidArgumentError(
                    "attempt submission_id mismatch",
                    details={"field": "attempt", "reason": "submission_mismatch"},
                )
            if attempt.sequence != len(self.attempts) + 1:
                raise InvalidArgumentError(
                    "attempt sequence must follow the previous attempt",
                    details={"field": "attempt", "reason": "sequence_gap"},
                )
            base = replace(base, attempts=self.attempts + (attempt,))
        return base

    def cancel(self, *, reason: str, by: str, at: datetime | None = None) -> Submission:
        """取消（V2 13.4）：只允许 ``confirmed``/``queued``/``blocked`` → ``canceled``。

        取消须填原因并进入审计；只阻止未发送请求，不假装撤回已到达渠道的请求。
        ``sending``/``unknown``/``succeeded`` 不可取消（fail-closed）。
        """
        at = at or utc_now()
        reason_text = clean_optional_free_text(reason, field="canceled_reason")
        if reason_text is None:
            raise InvalidArgumentError(
                "cancel requires a reason",
                details={"field": "canceled_reason", "reason": "missing"},
            )
        by_text = clean_identity_token(by, field="canceled_by")
        at_aware = ensure_aware_datetime(at, field="at")
        return self._advance(
            SubmissionStatus.CANCELED,
            at=at_aware,
            updates={
                "canceled_reason": reason_text,
                "canceled_by": by_text,
                "canceled_at": at_aware,
            },
        )

    # -- 公开输出 ------------------------------------------------------------

    def to_public(self) -> dict[str, Any]:
        """确定性 JSON 安全公开结构（payload 只暴露版本/长度/哈希）。"""
        latest_attempt = _attempt_to_public(self.attempts[-1]) if self.attempts else None
        latest_send = next(
            (attempt for attempt in reversed(self.attempts) if attempt.kind is AttemptKind.SEND),
            None,
        )
        unresolved_send = _has_unresolved_send_outcome(self)
        return {
            "submission_id": self.submission_id,
            "channel": self.channel.value,
            "channel_account_key": self.channel_account_key,
            "operation": self.operation.value,
            "listing_key": self.listing_key,
            "plan_id": self.plan_id,
            "source_revision_id": self.source_revision_id,
            "status": self.status.value,
            "payload": self.payload.to_public(),
            "idempotency_key": self.idempotency_key,
            "resubmits_submission_id": self.resubmits_submission_id,
            "attempt_count": len(self.attempts),
            "latest_attempt": latest_attempt,
            "latest_send_attempt": _attempt_to_public(latest_send) if latest_send else None,
            "recovery": {
                "can_reconcile": (
                    self.status is SubmissionStatus.UNKNOWN
                    or (
                        self.status is SubmissionStatus.FAILED
                        and has_ambiguous_latest_send_failure(self)
                    )
                ),
                "can_resubmit": (
                    self.status in (SubmissionStatus.FAILED, SubmissionStatus.NEEDS_REVIEW)
                    and not unresolved_send
                    and self.payload.payload_schema_version not in _GENERIC_RESUBMIT_EXCLUDED_SCHEMAS
                ),
            },
            "created_by": self.created_by,
            "created_at": to_iso8601(self.created_at),
            "updated_at": to_iso8601(self.updated_at),
            "confirmed_at": to_iso8601(self.confirmed_at) if self.confirmed_at else None,
            "queued_at": to_iso8601(self.queued_at) if self.queued_at else None,
            "sending_started_at": (
                to_iso8601(self.sending_started_at) if self.sending_started_at else None
            ),
            "blocked_reason": self.blocked_reason,
            "blocked_at": to_iso8601(self.blocked_at) if self.blocked_at else None,
            "needs_review_reason": self.needs_review_reason,
            "canceled_reason": self.canceled_reason,
            "canceled_by": self.canceled_by,
            "canceled_at": to_iso8601(self.canceled_at) if self.canceled_at else None,
        }


_GENERIC_RESUBMIT_EXCLUDED_SCHEMAS = frozenset({
    "mercado.forbidden-delete.v1",
    "paris.review_resubmit.v1",
    "paris.public_media_repair.v1",
    "paris.public_media_recovery.v1",
    "paris.public_media_validation_recovery.v1",
    "paris.derived_media_replace.v1",
    "paris.stock_repair.v1",
})


def _has_unresolved_send_outcome(submission: Submission) -> bool:
    """判断历史 SEND 是否仍缺少渠道无副作用证明；仅复刻本地 resubmit 门禁。"""
    return any(
        attempt.kind is AttemptKind.SEND
        and (
            attempt.outcome is AttemptOutcome.UNKNOWN
            or (
                attempt.outcome is AttemptOutcome.FAILED
                and (attempt.error is None or not attempt.error.no_remote_side_effect)
            )
        )
        for attempt in submission.attempts
    )


def _attempt_to_public(attempt: SubmissionAttempt) -> dict[str, Any]:
    """用 allowlist 投影单次执行，避免公开 exchange 或原始 error details。"""
    public: dict[str, Any] = {
        "sequence": attempt.sequence,
        "kind": attempt.kind.value,
        "outcome": attempt.outcome.value,
        "started_at": to_iso8601(attempt.started_at),
        "finished_at": to_iso8601(attempt.finished_at),
        "no_remote_side_effect": bool(
            attempt.error is not None and attempt.error.no_remote_side_effect
        ),
    }
    if attempt.error is not None:
        public["error_code"] = attempt.error.code
        http_status = attempt.error.details.get("http_status")
        if type(http_status) is int and 100 <= http_status <= 599:
            public["http_status"] = http_status
        raw_causes = attempt.error.details.get("cause_codes", [])
        if isinstance(raw_causes, (list, tuple)):
            public["cause_codes"] = [
                value for value in raw_causes
                if isinstance(value, str)
                and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,159}", value)
            ][:8]
        else:
            public["cause_codes"] = []
        details = attempt.error.details
        for key in ("validation_message",):
            value = details.get(key)
            if isinstance(value, str):
                safe = _safe_diagnostic_text(value)
                if safe:
                    public[key] = safe
        validation_fields = details.get("validation_fields")
        if isinstance(validation_fields, (list, tuple)):
            public["validation_fields"] = [
                value for value in validation_fields
                if isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", value)
            ][:8]
        validation_errors = details.get("validation_errors")
        if isinstance(validation_errors, (list, tuple)):
            projected_errors: list[dict[str, str]] = []
            for item in validation_errors[:8]:
                if not isinstance(item, Mapping):
                    continue
                projected: dict[str, str] = {}
                sku = item.get("sku_seller")
                error_type = item.get("type")
                message = item.get("message")
                if "sku_seller" in item and not (
                    isinstance(sku, str) and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", sku)
                ):
                    continue
                if "type" in item and not (
                    isinstance(error_type, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", error_type)
                ):
                    continue
                if isinstance(sku, str) and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", sku):
                    projected["sku_seller"] = sku
                if isinstance(error_type, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", error_type):
                    projected["type"] = error_type
                if isinstance(message, str):
                    safe = _safe_diagnostic_text(message)
                    if safe:
                        projected["message"] = safe
                if projected:
                    projected_errors.append(projected)
            if projected_errors:
                public["validation_errors"] = projected_errors
    elif attempt.uncertain_reason is not None:
        public["uncertain_reason"] = attempt.uncertain_reason.value
    return public


def _safe_diagnostic_text(value: str) -> str | None:
    """Return bounded error text after removing common credential forms."""
    text = " ".join("".join(char if char >= " " and char != "\x7f" else " " for char in value).split())
    text = re.sub(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [redacted]", text)
    text = re.sub(r"(?i)([\"']?(?:token|secret|password|credential|api[_-]?key|authorization)[\"']?\s*:\s*[\"']?)[^\"'\s,;}]+([\"']?)", r"\1[redacted]\2", text)
    text = re.sub(r"(?i)\b(token|secret|password|credential|api[_-]?key|authorization)\s*[:=]\s*[^\s,;]+", r"\1=[redacted]", text)
    text = re.sub(r"https?://\S+", "[url]", text, flags=re.IGNORECASE)
    text = re.sub(r"\b[A-Za-z0-9_-]{32,}\b", "[redacted]", text)
    return text[:240] or None


def has_ambiguous_latest_send_failure(submission: Submission) -> bool:
    """检查最新 SEND 是否为缺少无副作用证明的 FAILED。

    这是本地保守的只读核对入口条件，不代表渠道侧确认商品不存在，也不授权重提；
    核对记录不会改写历史 SEND。
    """
    latest_send = next(
        (attempt for attempt in reversed(submission.attempts)
         if attempt.kind is AttemptKind.SEND),
        None,
    )
    return (
        latest_send is not None
        and latest_send.outcome is AttemptOutcome.FAILED
        and (latest_send.error is None or not latest_send.error.no_remote_side_effect)
    )
