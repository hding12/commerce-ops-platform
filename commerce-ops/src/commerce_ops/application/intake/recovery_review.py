"""Failed Product Apply -> associated review session recovery.

The service deliberately stops at creating a new ``REVIEW`` session.  It never
replays a pending Apply and never mutates the source ``APPLYING`` session.
SQLite evidence and the final source CAS check are delegated to the storage
port so they can run in the same short ``BEGIN IMMEDIATE`` transaction as the
child insert.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from commerce_ops.application.contracts import Capability, ExecutionContext, Source, ensure_aware_datetime, to_iso8601
from commerce_ops.application.contracts.errors import (
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
)
from commerce_ops.application.mutation import MutationWriteGate, MutationWriteLock
from commerce_ops.application.contracts.dto import utc_now

from .contracts import IntakeSession, IntakeSessionStatus


def _clean_token(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value
    ):
        raise InvalidArgumentError(
            f"{field} is invalid",
            details={"field": field, "reason": "invalid_token"},
        )
    return value


def derive_recovery_session_id(source_session_id: str, mutation_id: str) -> str:
    """Derive one stable child id per failed source mutation."""
    source = _clean_token(source_session_id, "source_session_id")
    mutation = _clean_token(mutation_id, "mutation_id")
    digest = hashlib.sha256(f"{source}\0{mutation}".encode("utf-8")).hexdigest()
    return f"recovery-{digest}"


@runtime_checkable
class IntakeRecoveryMediaClonePort(Protocol):
    """Minimal media capability; intentionally separate from temporary storage."""

    def clone_session_media(
        self,
        source_session_id: str,
        target_session_id: str,
        *,
        expected_manifest: bytes,
    ) -> None:
        ...


@runtime_checkable
class IntakeRecoveryCommitPort(Protocol):
    """Atomic SQLite commit and evidence re-check capability."""

    def validate_recovery_source(
        self,
        *,
        source_session: IntakeSession,
        expected_source_version: int,
    ) -> IntakeSession:
        """Read-only evidence preflight performed before any media clone."""

    def create_recovery_review(
        self,
        *,
        source_session: IntakeSession,
        child_session: IntakeSession,
        expected_source_version: int,
        context: ExecutionContext,
    ) -> IntakeSession:
        ...

    def validate_abort_source(
        self,
        *,
        source_session: IntakeSession,
        expected_source_version: int,
    ) -> IntakeSession:
        """Read-only abort evidence preflight before a media clone."""

    def abort_recovery_review(
        self,
        *,
        source_session: IntakeSession,
        child_session: IntakeSession,
        expected_source_version: int,
        context: ExecutionContext,
        reason: str,
        at: datetime,
    ) -> IntakeSession:
        """Atomically persist the child, audit, and source journal termination."""


class IntakeRecoverySessionReadPort(Protocol):
    def get(self, session_id: str) -> IntakeSession | None:
        ...


@dataclass(frozen=True, slots=True)
class RecoveryReviewResult:
    child_session: IntakeSession
    created: bool


def _build_child(source: IntakeSession, *, child_id: str, actor: str, at: datetime) -> IntakeSession:
    if source.mutation_id is None or source.apply_plan_sha256 is None:
        raise InvalidStateError(
            "the source session has no complete Apply identity",
            details={"reason": "missing_apply_identity"},
        )
    return IntakeSession(
        session_id=child_id,
        created_by=actor,
        status=IntakeSessionStatus.REVIEW,
        version=0,
        input_manifest_json=source.input_manifest_json,
        proposal=source.proposal,
        source_revision_id=source.source_revision_id,
        ai_run_audit=source.ai_run_audit,
        proposal_ai_run_audit=source.proposal_ai_run_audit,
        input_text=source.input_text,
        recovery_of_session_id=source.session_id,
        recovery_of_mutation_id=source.mutation_id,
        recovery_of_apply_plan_sha256=source.apply_plan_sha256,
        created_at=at,
        updated_at=at,
    )


class IntakeFailedApplyReviewService:
    """Create one associated child review session after fail-closed evidence checks."""

    def __init__(
        self,
        *,
        sessions: IntakeRecoverySessionReadPort,
        commit: IntakeRecoveryCommitPort,
        media: IntakeRecoveryMediaClonePort,
        maintenance_gate: MutationWriteGate,
        write_lock: MutationWriteLock,
    ) -> None:
        self._sessions = sessions
        self._commit = commit
        self._media = media
        self._maintenance_gate = maintenance_gate
        self._write_lock = write_lock

    def create_review(
        self,
        *,
        source_session_id: str,
        context: ExecutionContext,
        expected_source_version: int,
        at: datetime | None = None,
    ) -> RecoveryReviewResult:
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "recovery review requires an ExecutionContext",
                details={"field": "context", "reason": "invalid_type"},
            )
        if not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": "product_write_required"},
            )
        if isinstance(expected_source_version, bool) or not isinstance(expected_source_version, int) \
                or expected_source_version < 0:
            raise InvalidArgumentError(
                "expected_source_version must be a non-negative integer",
                details={"field": "expected_source_version", "reason": "invalid_version"},
            )
        source_id = _clean_token(source_session_id, "source_session_id")
        # The maintenance gate is deliberately before any Session repository IO.
        self._maintenance_gate.require_write_allowed(context, RECOVERY_REVIEW_OPERATION)
        source = self._sessions.get(source_id)
        if source is None:
            raise InvalidStateError(
                "the failed Apply source session is unavailable",
                details={"reason": "source_session_missing"},
            )
        if source.status is not IntakeSessionStatus.APPLYING:
            raise InvalidStateError(
                "failed Apply recovery requires an APPLYING source session",
                details={"reason": "source_not_applying"},
            )
        if source.version != expected_source_version:
            raise InvalidStateError(
                "the failed Apply source version does not match the expected checkpoint",
                details={"reason": "source_session_changed"},
            )
        if source.mutation_id is None or source.apply_plan_sha256 is None:
            raise InvalidStateError(
                "failed Apply recovery requires a complete source identity",
                details={"reason": "missing_apply_identity"},
            )
        child_id = derive_recovery_session_id(source.session_id, source.mutation_id)
        existing = self._sessions.get(child_id)
        if existing is not None:
            if (
                existing.recovery_of_session_id != source.session_id
                or existing.recovery_of_mutation_id != source.mutation_id
                or existing.recovery_of_apply_plan_sha256 != source.apply_plan_sha256
            ):
                raise InvalidStateError(
                    "the deterministic recovery child is associated with another source",
                    details={"reason": "child_association_mismatch"},
                )
            child = existing
        else:
            child = _build_child(
                source,
                child_id=child_id,
                actor=context.actor,
                at=at if at is not None else utc_now(),
            )
            # Fail closed before creating a child media directory.  The commit
            # boundary repeats this evidence check under its transaction.
            self._commit.validate_recovery_source(
                source_session=source,
                expected_source_version=expected_source_version,
            )
            # Files are cloned before the short SQLite lock.  The adapter is
            # content-addressed/idempotent and never writes the source directory.
            self._media.clone_session_media(
                source.session_id,
                child.session_id,
                expected_manifest=source.input_manifest_json,
            )
        with self._write_lock:
            self._maintenance_gate.require_write_allowed(context, RECOVERY_REVIEW_OPERATION)
            stored = self._commit.create_recovery_review(
                source_session=source,
                child_session=child,
                expected_source_version=expected_source_version,
                context=context,
            )
        return RecoveryReviewResult(child_session=stored, created=stored is child and existing is None)

    def resolve_failed_apply(
        self,
        *,
        source_session_id: str,
        context: ExecutionContext,
        expected_source_version: int,
        reason: str,
        at: datetime | None = None,
    ) -> RecoveryReviewResult:
        """Terminate one proven failed Apply and create/reuse its review child.

        This is deliberately a CLI/Admin maintenance operation.  It does not
        call the normal product write gate and has no generic gate bypass
        switch; the narrow source and capability checks happen before any
        repository, lock, or media I/O.
        """
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "failed Apply resolution requires an ExecutionContext",
                details={"field": "context", "reason": "invalid_type"},
            )
        if context.source is not Source.CLI:
            raise PermissionDeniedError(
                "failed Apply resolution requires the CLI source",
                details={"reason": "cli_source_required"},
            )
        if not context.has_capability(Capability.ADMIN):
            raise PermissionDeniedError(
                "actor lacks the admin capability",
                details={"reason": "admin_required"},
            )
        if not isinstance(reason, str) or not reason.strip() or any(
            ord(ch) < 0x20 or ord(ch) == 0x7F for ch in reason
        ):
            raise InvalidArgumentError(
                "reason must be a non-empty safe string",
                details={"field": "reason", "reason": "invalid_reason"},
            )
        if isinstance(expected_source_version, bool) or not isinstance(expected_source_version, int) \
                or expected_source_version < 0:
            raise InvalidArgumentError(
                "expected_source_version must be a non-negative integer",
                details={"field": "expected_source_version", "reason": "invalid_version"},
            )
        source_id = _clean_token(source_session_id, "source_session_id")
        resolved_at = ensure_aware_datetime(at if at is not None else utc_now(), field="at")
        source = self._sessions.get(source_id)
        if source is None:
            raise InvalidStateError(
                "the failed Apply source session is unavailable",
                details={"reason": "source_session_missing"},
            )
        if source.status is not IntakeSessionStatus.APPLYING:
            raise InvalidStateError(
                "failed Apply resolution requires an APPLYING source session",
                details={"reason": "source_not_applying"},
            )
        if source.version != expected_source_version:
            raise InvalidStateError(
                "the failed Apply source version does not match the expected checkpoint",
                details={"reason": "source_session_changed"},
            )
        if source.mutation_id is None or source.apply_plan_sha256 is None:
            raise InvalidStateError(
                "failed Apply resolution requires a complete source identity",
                details={"reason": "missing_apply_identity"},
            )
        child_id = derive_recovery_session_id(source.session_id, source.mutation_id)
        existing = self._sessions.get(child_id)
        if existing is not None:
            if (
                existing.recovery_of_session_id != source.session_id
                or existing.recovery_of_mutation_id != source.mutation_id
                or existing.recovery_of_apply_plan_sha256 != source.apply_plan_sha256
            ):
                raise InvalidStateError(
                    "the deterministic recovery child is associated with another source",
                    details={"reason": "child_association_mismatch"},
                )
            child = existing
        else:
            child = _build_child(
                source,
                child_id=child_id,
                actor=context.actor,
                at=resolved_at,
            )
            self._commit.validate_abort_source(
                source_session=source,
                expected_source_version=expected_source_version,
            )
            self._media.clone_session_media(
                source.session_id,
                child.session_id,
                expected_manifest=source.input_manifest_json,
            )
        with self._write_lock:
            stored = self._commit.abort_recovery_review(
                source_session=source,
                child_session=child,
                expected_source_version=expected_source_version,
                context=context,
                reason=reason.strip(),
                at=resolved_at,
            )
        return RecoveryReviewResult(child_session=stored, created=stored is child and existing is None)


RECOVERY_REVIEW_OPERATION = "intake.recovery_review"
RECOVERY_ABORT_OPERATION = "intake.recovery_abort"


__all__ = [
    "derive_recovery_session_id",
    "IntakeRecoveryMediaClonePort",
    "IntakeRecoveryCommitPort",
    "RECOVERY_REVIEW_OPERATION",
    "RECOVERY_ABORT_OPERATION",
    "RecoveryReviewResult",
    "IntakeFailedApplyReviewService",
]
