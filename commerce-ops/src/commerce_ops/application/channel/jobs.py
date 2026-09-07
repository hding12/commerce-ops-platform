"""Worker Job 合同（S6-01，V2 13.5）。

Browser/CLI 只创建 SQLite 持久化 Job；由单 Worker 进程执行发布、更新、重提、对账、
库存重分配；FastAPI 与 CLI **不直接等待**渠道请求。SQLite 侧用原子领取、租约、
心跳避免重复执行（S6-04 Infrastructure 实现，本模块只冻结 Job 状态机与 DTO）。

状态集（只增不改；字符串值为稳定机器码）：

    pending, running, succeeded, failed, unknown, canceled

允许迁移：

    pending → running | canceled
    running → succeeded | failed | unknown

- ``pending``：等待 Worker 领取；可被取消（对应 Submission 被取消、计划被取消等）。
- ``running``：已原子领取并持有租约（执行中）。
- ``succeeded``/``failed``：Job 明确结束（对应 Submission 的 SUCCEEDED/FAILED）。
- ``unknown``：租约丢失/进程中断、执行结果不确定（对应 Submission 的 UNKNOWN /
  RECONCILING 前状态；**不自动重试**）。
- ``canceled``：终止（只从 pending 进入；running 取消属于后续恢复阶段决策，需
  Codex 审核，首版 fail-closed 拒绝）。

状态变化一律返回**新不可变 DTO**，非法迁移抛 ``InvalidStateError``。``job_type``
为稳定机器 token（如 ``channel.publish``）；``actor`` 约定 ``system:<job_type>``
由 ExecutionContext 承载（见 ``application.contracts.context``）。本模块只用 Python
标准库与既有 ``application.contracts``；无存储/IO。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Any

from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601, utc_now
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError

from ._common import clean_identity_token, clean_optional_free_text, clean_optional_identity_token


class JobStatus(StrEnum):
    """Worker Job 状态（六值，只增不改）。"""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"
    CANCELED = "canceled"


def parse_job_status(token: Any) -> JobStatus:
    """解析 Job 状态 token；**精确匹配**；未知值拒绝。"""
    if isinstance(token, JobStatus):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "job status must be a string",
            details={"field": "status", "reason": "invalid_type"},
        )
    try:
        return JobStatus(token)
    except ValueError as exc:
        raise InvalidArgumentError(
            "unknown job status",
            details={"field": "status", "reason": "unknown_status"},
        ) from exc


_JOB_ALLOWED_TRANSITIONS: frozenset[tuple[JobStatus, JobStatus]] = frozenset(
    {
        (JobStatus.PENDING, JobStatus.RUNNING),
        (JobStatus.PENDING, JobStatus.CANCELED),
        (JobStatus.RUNNING, JobStatus.SUCCEEDED),
        (JobStatus.RUNNING, JobStatus.FAILED),
        (JobStatus.RUNNING, JobStatus.UNKNOWN),
    }
)

_JOB_TERMINAL_STATUSES: frozenset[JobStatus] = frozenset(
    {
        JobStatus.SUCCEEDED,
        JobStatus.FAILED,
        JobStatus.UNKNOWN,
        JobStatus.CANCELED,
    }
)


def job_can_transition(source: JobStatus, target: JobStatus) -> bool:
    """判断 Job 状态迁移是否合法（纯函数）。"""
    source = parse_job_status(source)
    target = parse_job_status(target)
    return (source, target) in _JOB_ALLOWED_TRANSITIONS


@dataclass(frozen=True, slots=True)
class Job:
    """一个 Worker 执行的持久化 Job（不可变；构造即校验）。

    ``job_type`` 为稳定机器 token（如 ``channel.publish``/``channel.reconcile``）；
    ``submission_id`` 关联被执行的 Submission（每 Job 执行一个 Submission 的
    一次实际执行）。``created_by`` 为创建者 actor（Web/CLI 创建时记录用户）。
    """

    job_id: str
    job_type: str
    submission_id: str
    created_by: str
    created_at: datetime
    status: JobStatus = JobStatus.PENDING
    updated_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    note: str | None = None

    def __post_init__(self) -> None:
        job_id = clean_identity_token(self.job_id, field="job_id")
        job_type = clean_identity_token(self.job_type, field="job_type")
        submission_id = clean_identity_token(self.submission_id, field="submission_id")
        created_by = clean_identity_token(self.created_by, field="created_by")
        created_at = ensure_aware_datetime(self.created_at, field="created_at")
        status = parse_job_status(self.status)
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
        started_at = (
            ensure_aware_datetime(self.started_at, field="started_at")
            if self.started_at is not None
            else None
        )
        finished_at = (
            ensure_aware_datetime(self.finished_at, field="finished_at")
            if self.finished_at is not None
            else None
        )
        if started_at is not None and started_at < created_at:
            raise InvalidArgumentError(
                "started_at must not be before created_at",
                details={"field": "started_at", "reason": "timeline_reversed"},
            )
        if finished_at is not None and started_at is not None and finished_at < started_at:
            raise InvalidArgumentError(
                "finished_at must not be before started_at",
                details={"field": "finished_at", "reason": "timeline_reversed"},
            )
        note = clean_optional_free_text(self.note, field="note")
        if status is JobStatus.RUNNING and started_at is None:
            raise InvalidArgumentError(
                "running status requires started_at",
                details={"field": "started_at", "reason": "missing"},
            )
        if status in (JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.UNKNOWN):
            if started_at is None or finished_at is None:
                raise InvalidArgumentError(
                    "terminal job status requires started_at and finished_at",
                    details={"field": "finished_at", "reason": "missing"},
                )
        object.__setattr__(self, "job_id", job_id)
        object.__setattr__(self, "job_type", job_type)
        object.__setattr__(self, "submission_id", submission_id)
        object.__setattr__(self, "created_by", created_by)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "updated_at", updated_at)
        object.__setattr__(self, "started_at", started_at)
        object.__setattr__(self, "finished_at", finished_at)
        object.__setattr__(self, "note", note)

    @property
    def is_terminal(self) -> bool:
        return self.status in _JOB_TERMINAL_STATUSES

    def _require(self, source: JobStatus, target: JobStatus, *, at: datetime) -> None:
        if not job_can_transition(source, target):
            raise InvalidStateError(
                "illegal job state transition",
                details={
                    "field": "status",
                    "reason": "illegal_transition",
                    "from": source.value,
                    "to": target.value,
                },
            )

    def start(self, *, at: datetime | None = None) -> Job:
        """``pending`` → ``running``：Worker 原子领取（租约开始）。"""
        at = at or utc_now()
        self._require(self.status, JobStatus.RUNNING, at=at)
        return replace(
            self,
            status=JobStatus.RUNNING,
            started_at=at,
            updated_at=at,
        )

    def succeed(self, *, at: datetime | None = None) -> Job:
        """``running`` → ``succeeded``：Job 明确成功。"""
        at = at or utc_now()
        self._require(self.status, JobStatus.SUCCEEDED, at=at)
        return replace(
            self,
            status=JobStatus.SUCCEEDED,
            finished_at=at,
            updated_at=at,
        )

    def fail(self, *, at: datetime | None = None) -> Job:
        """``running`` → ``failed``：Job 明确失败。"""
        at = at or utc_now()
        self._require(self.status, JobStatus.FAILED, at=at)
        return replace(
            self,
            status=JobStatus.FAILED,
            finished_at=at,
            updated_at=at,
        )

    def mark_unknown(self, *, at: datetime | None = None) -> Job:
        """``running`` → ``unknown``：租约丢失/结果不确定（不自动重试）。"""
        at = at or utc_now()
        self._require(self.status, JobStatus.UNKNOWN, at=at)
        return replace(
            self,
            status=JobStatus.UNKNOWN,
            finished_at=at,
            updated_at=at,
        )

    def cancel(self, *, by: str, at: datetime | None = None) -> Job:
        """``pending`` → ``canceled``：入队 Job 被取消（记录操作者）。"""
        at = at or utc_now()
        by_text = clean_optional_identity_token(by, field="canceled_by")
        if by_text is None:
            raise InvalidArgumentError(
                "cancel requires an actor",
                details={"field": "canceled_by", "reason": "missing"},
            )
        self._require(self.status, JobStatus.CANCELED, at=at)
        return replace(
            self,
            status=JobStatus.CANCELED,
            finished_at=at,
            updated_at=at,
            note=f"canceled_by={by_text}",
        )

    def to_public(self) -> dict[str, Any]:
        """确定性 JSON 安全公开结构。"""
        return {
            "job_id": self.job_id,
            "job_type": self.job_type,
            "submission_id": self.submission_id,
            "status": self.status.value,
            "created_by": self.created_by,
            "created_at": to_iso8601(self.created_at),
            "updated_at": to_iso8601(self.updated_at),
            "started_at": to_iso8601(self.started_at) if self.started_at else None,
            "finished_at": to_iso8601(self.finished_at) if self.finished_at else None,
            "note": self.note,
        }
