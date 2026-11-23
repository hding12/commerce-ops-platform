"""Admin-only, explicitly attested one-shot recovery of an ambiguous publish."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Protocol

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.jobs import Job
from commerce_ops.application.channel.payload import canonical_json_bytes
from commerce_ops.application.channel.services import JOB_TYPE_PUBLISH
from commerce_ops.application.channel.submissions import (
    Submission, SubmissionOperation, SubmissionStatus, has_ambiguous_latest_send_failure,
)
from commerce_ops.application.contracts import (
    Capability, ConflictError, ExecutionContext, InvalidArgumentError,
    InvalidStateError, NotFoundError, PermissionDeniedError, Source,
)
from commerce_ops.application.contracts.dto import utc_now


class ManualPublishRetryStore(Protocol):
    def get_submission(self, submission_id: str) -> Submission | None: ...
    def get_listing(self, channel_account_key: str, listing_key: str) -> Any: ...
    def list_jobs_for_submission(self, submission_id: str) -> Any: ...
    def create_manual_publish_retry_step(
        self, source: Submission, submission: Submission, job: Job,
        audit_event: AuditEvent, context: ExecutionContext, write_gate: object,
    ) -> bool: ...


def _require_admin_cli(context: object) -> ExecutionContext:
    if (not isinstance(context, ExecutionContext) or context.source is not Source.CLI
            or not context.has_capability(Capability.ADMIN)
            or context.actor.startswith("machine:")):
        raise PermissionDeniedError(
            "manual publish retry requires an Admin CLI context",
            details={"reason": "admin_cli_required"},
        )
    return context


def _source_fingerprint(source: Submission) -> str:
    return hashlib.sha256(canonical_json_bytes(source.to_public())).hexdigest()


def _latest_send_is_ambiguous(source: Submission) -> bool:
    if has_ambiguous_latest_send_failure(source):
        return True
    latest_send = next((attempt for attempt in reversed(source.attempts)
                        if attempt.kind.value == "send"), None)
    return latest_send is not None and latest_send.outcome.value == "unknown"


def completed_manual_retry_jobs(jobs):
    return (bool(jobs) and any(j.status.value == 'succeeded' for j in jobs)
            and all(j.job_type == 'channel.publish' and j.status.value in {'succeeded','canceled'} for j in jobs))


def completed_manual_retry_parent(store, submission):
    """Validate an already successful recovery without resolving its old ambiguity."""
    parent = store.get_submission(submission.resubmits_submission_id)
    if (not isinstance(parent, Submission) or submission.channel is not Channel.PARIS
            or submission.operation is not SubmissionOperation.PUBLISH
            or submission.status is not SubmissionStatus.SUCCEEDED
            or len(submission.attempts) != 1 or submission.attempts[0].kind.value != 'send'
            or submission.attempts[0].outcome.value != 'succeeded'
            or parent.channel is not submission.channel
            or parent.operation is not SubmissionOperation.PUBLISH
            or parent.resubmits_submission_id is not None
            or parent.status not in {SubmissionStatus.NEEDS_REVIEW, SubmissionStatus.FAILED}
            or not _latest_send_is_ambiguous(parent)
            or submission.payload.payload_schema_version != 'paris.publish.v2'
            or submission.payload != parent.payload
            or any(getattr(submission, field) != getattr(parent, field)
                   for field in ('channel_account_key','listing_key','plan_id','source_revision_id'))
            or not submission.idempotency_key
            or submission.submission_id != ManualPublishRetryService._retry_id(
                parent.submission_id, submission.created_by, submission.idempotency_key)
            or any(j.status.value in {'pending','running'} for j in store.list_jobs_for_submission(parent.submission_id))):
        raise InvalidStateError('the completed manual publish recovery binding is invalid')
    return parent


class ManualPublishRetryService:
    """Preview and atomically queue one operator-attested supported-channel recovery."""

    def __init__(self, *, store: ManualPublishRetryStore, write_gate: object) -> None:
        self._store, self._write_gate = store, write_gate

    def preview(self, context: object, submission_id: object) -> Mapping[str, Any]:
        """Return safe confirmation facts; the caller must separately enforce Admin access."""
        _require_admin_cli(context)
        source, listing = self._eligible_source(submission_id)
        jobs = tuple(self._store.list_jobs_for_submission(source.submission_id))
        if any(job.status.value in ("pending", "running") for job in jobs):
            raise InvalidStateError("the source publish still has an active job",
                                    details={"reason": "source_job_active"})
        return {
            "source_submission_id": source.submission_id,
            "channel_account_key": source.channel_account_key,
            "listing_key": source.listing_key,
            "status": source.status.value,
            "payload_sha256": source.payload.payload_sha256,
            "source_fingerprint": _source_fingerprint(source),
            "attempt_count": len(source.attempts),
            "external_listing_id": listing.external_listing_id,
            "manual_not_found_required": True,
            "duplicate_publish_risk_acknowledgement_required": True,
        }

    def confirm(
        self, context: object, submission_id: object, *,
        expected_source_fingerprint: object, expected_payload_sha256: object,
        expected_status: object, manual_not_found: object,
        duplicate_risk_acknowledged: object, reason: object,
        at: datetime | None = None,
    ) -> Mapping[str, Any]:
        """Persist one new normal PUBLISH job after explicit operator risk attestations."""
        ctx = _require_admin_cli(context)
        if ctx.idempotency_key is None:
            raise InvalidArgumentError("an idempotency key is required",
                                       details={"field": "idempotency_key", "reason": "required"})
        if manual_not_found is not True or duplicate_risk_acknowledged is not True:
            raise InvalidArgumentError("manual absence and duplicate-risk attestations are required",
                                       details={"field": "attestation", "reason": "required"})
        if not isinstance(reason, str) or not reason.strip():
            raise InvalidArgumentError("a confirmation reason is required",
                                       details={"field": "reason", "reason": "required"})
        if not isinstance(submission_id, str) or not submission_id:
            raise InvalidArgumentError("submission id is required",
                                       details={"field": "submission_id", "reason": "required"})
        source = self._store.get_submission(submission_id)
        if not isinstance(source, Submission):
            raise NotFoundError("the source submission was not found",
                                details={"field": "submission_id", "reason": "not_found"})
        submission_id_new = self._retry_id(source.submission_id, ctx.actor, ctx.idempotency_key)
        existing = self._store.get_submission(submission_id_new)
        if existing is not None:
            if (existing.resubmits_submission_id != source.submission_id
                    or existing.created_by != ctx.actor
                    or existing.idempotency_key != ctx.idempotency_key
                    or existing.payload.payload_bytes != source.payload.payload_bytes):
                raise ConflictError("the manual retry idempotency claim conflicts",
                                    details={"reason": "retry_idempotency_conflict"})
            return self._result(existing, replayed=True)

        fingerprint = _source_fingerprint(source)
        if (expected_source_fingerprint != fingerprint
                or expected_payload_sha256 != source.payload.payload_sha256
                or expected_status != source.status.value):
            raise ConflictError("the source publish changed after preview",
                                details={"reason": "source_changed_since_preview"})
        listing = self._validate_source(source)
        jobs = tuple(self._store.list_jobs_for_submission(source.submission_id))
        if any(job.status.value in ("pending", "running") for job in jobs):
            raise InvalidStateError("the source publish still has an active job",
                                    details={"reason": "source_job_active"})

        created_at = at or utc_now()
        submission = Submission(
            submission_id=submission_id_new, channel=source.channel,
            channel_account_key=source.channel_account_key,
            operation=SubmissionOperation.PUBLISH, listing_key=source.listing_key,
            payload=source.payload, created_by=ctx.actor, created_at=created_at,
            plan_id=source.plan_id, source_revision_id=source.source_revision_id,
            idempotency_key=ctx.idempotency_key,
            resubmits_submission_id=source.submission_id,
        ).queue(at=created_at)
        job = Job(job_id=f"{submission_id_new}.job.1", job_type=JOB_TYPE_PUBLISH,
                  submission_id=submission_id_new, created_by=ctx.actor, created_at=created_at)
        event = AuditEvent.from_context(
            ctx, event_id=f"audit-{submission_id_new}",
            action="channel.manual_publish_retry.confirm", object_type="channel.listing",
            object_id=source.listing_key, result=AuditResult.SUCCESS,
            reason=reason.strip(), occurred_at=created_at,
            change_summary={
                "source_submission_id": source.submission_id,
                "new_submission_id": submission_id_new,
                "source_status": source.status.value,
                "source_fingerprint": fingerprint,
                "payload_sha256": source.payload.payload_sha256,
                "manual_not_found_attested": True,
                "duplicate_publish_risk_acknowledged": True,
                "source_listing_external_id": listing.external_listing_id,
            },
        )
        created = self._store.create_manual_publish_retry_step(
            source, submission, job, event, ctx, self._write_gate,
        )
        stored = self._store.get_submission(submission_id_new)
        if not isinstance(stored, Submission):
            raise InvalidStateError("the manual retry claim was not persisted",
                                    details={"reason": "retry_claim_missing"})
        return self._result(stored, replayed=not created)

    def _eligible_source(self, submission_id: object) -> tuple[Submission, Any]:
        if not isinstance(submission_id, str) or not submission_id:
            raise InvalidArgumentError("submission id is required",
                                       details={"field": "submission_id", "reason": "required"})
        source = self._store.get_submission(submission_id)
        if not isinstance(source, Submission):
            raise NotFoundError("the source submission was not found",
                                details={"field": "submission_id", "reason": "not_found"})
        listing = self._validate_source(source)
        if any(job.status.value in ("pending", "running")
               for job in self._store.list_jobs_for_submission(source.submission_id)):
            raise InvalidStateError("the source publish still has an active job",
                                    details={"reason": "source_job_active"})
        return source, listing

    def _validate_source(self, source: Submission) -> Any:
        if source.channel is Channel.MERCADO_LIBRE:
            eligible_status = source.status is SubmissionStatus.NEEDS_REVIEW
            expected_schema = "mercado.publish.v1"
            label = "Mercado Libre"
        elif source.channel is Channel.PARIS:
            eligible_status = source.status in {
                SubmissionStatus.FAILED, SubmissionStatus.NEEDS_REVIEW,
            }
            expected_schema = "paris.publish.v2"
            label = "Paris"
        else:  # Defensive against malformed adapters / future channels.
            eligible_status = False
            expected_schema = ""
            label = "supported channel"
        if (source.operation is not SubmissionOperation.PUBLISH
                or source.resubmits_submission_id is not None
                or not eligible_status
                or source.payload.payload_schema_version != expected_schema
                or not _latest_send_is_ambiguous(source)):
            raise InvalidStateError(f"the source is not an ambiguous {label} publish",
                                    details={"reason": "source_not_ambiguous_publish"})
        listing = self._store.get_listing(source.channel_account_key, source.listing_key)
        if (listing is None or listing.channel is not source.channel
                or listing.external_listing_id is not None
                or listing.created_from_plan_id != source.plan_id
                or listing.source_revision_id != source.source_revision_id):
            raise InvalidStateError("the source has an external or mismatched listing binding",
                                    details={"reason": "source_listing_not_unbound"})
        return listing

    @staticmethod
    def _retry_id(source_id: str, actor: str, key: str) -> str:
        digest = hashlib.sha256(f"{source_id}\n{actor}\n{key}".encode("utf-8")).hexdigest()[:24]
        return f"mpr-{digest}"

    def _result(self, submission: Submission, *, replayed: bool) -> Mapping[str, Any]:
        jobs = tuple(self._store.list_jobs_for_submission(submission.submission_id))
        return {"submission": submission.to_public(),
                "jobs": [job.to_public() for job in jobs], "replayed": replayed}


__all__ = ["ManualPublishRetryService"]
