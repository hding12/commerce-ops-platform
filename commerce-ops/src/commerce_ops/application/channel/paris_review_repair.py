"""Admin-only, one-shot Paris review repair for an existing published listing."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Protocol

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import (
    Capability, ExecutionContext, PermissionDeniedError, Source, InvalidArgumentError,
    InvalidStateError, NotFoundError, ConflictError,
)
from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.payload import FrozenPayload, canonical_json_bytes
from commerce_ops.application.channel.submissions import Submission, SubmissionOperation, SubmissionStatus
from commerce_ops.application.channel.jobs import Job
from commerce_ops.application.channel.services import CHANNEL_WRITE_OPERATION, JOB_TYPE_UPDATE
from commerce_ops.application.contracts.dto import utc_now

PARIS_REVIEW_REPAIR_SCHEMA = "paris.review_resubmit.v1"


class ReviewRepairStore(Protocol):
    def get_account(self, channel_account_key: str) -> Any: ...
    def get_listing(self, channel_account_key: str, listing_key: str) -> Any: ...
    def get_submission(self, submission_id: str) -> Submission | None: ...
    def list_submissions_for_listing(self, channel_account_key: str, listing_key: str) -> Any: ...
    def list_jobs_for_submission(self, submission_id: str) -> Any: ...
    def create_paris_review_repair_step(self, submission: Submission, job: Job, audit_event: AuditEvent, context: ExecutionContext, write_gate: object) -> bool: ...


class ParisReviewRepairGateway(Protocol):
    def review_repair_snapshot(
        self, account: object, listing: object, source_payload: FrozenPayload
    ) -> Mapping[str, Any]: ...


def _require_admin_cli(context: object) -> ExecutionContext:
    if (not isinstance(context, ExecutionContext) or context.source is not Source.CLI
            or not context.has_capability(Capability.ADMIN)
            or context.actor.startswith("machine:")):
        raise PermissionDeniedError("Paris review repair requires an Admin CLI context", details={"reason": "admin_cli_required"})
    return context


def _source_submission(store: ReviewRepairStore, original_submission_id: object) -> tuple[Submission, Any, Any, Any]:
    if not isinstance(original_submission_id, str) or not original_submission_id:
        raise InvalidArgumentError("publish submission id is required", details={"field": "submission_id", "reason": "required"})
    source = store.get_submission(original_submission_id)
    if (not isinstance(source, Submission) or source.channel is not Channel.PARIS
            or source.operation is not SubmissionOperation.PUBLISH
            or source.status is not SubmissionStatus.SUCCEEDED or not source.attempts
            or source.attempts[-1].outcome.value != "succeeded"
            or source.resubmits_submission_id is not None):
        raise InvalidStateError("a successful Paris publish source is required", details={"field": "submission_id", "reason": "source_not_successful_publish"})
    listing = store.get_listing(source.channel_account_key, source.listing_key)
    account = store.get_account(source.channel_account_key)
    if (listing is None or account is None or listing.channel is not Channel.PARIS
            or listing.external_listing_id is None or listing.created_from_plan_id != source.plan_id):
        raise InvalidStateError("the source publish is not bound to an active Paris listing", details={"field": "listing", "reason": "source_listing_mismatch"})
    jobs = tuple(store.list_jobs_for_submission(source.submission_id))
    if not jobs or any(job.status.value != "succeeded" for job in jobs):
        raise InvalidStateError("the source publish has unsettled jobs", details={"field": "submission_id", "reason": "source_job_unsettled"})
    return source, account, listing, jobs


class ParisReviewRepairService:
    """Preview and enqueue one narrowly scoped review-triggering BFF PATCH."""

    def __init__(self, *, store: ReviewRepairStore, gateway: ParisReviewRepairGateway,
                 write_gate: object, audit_repository: object) -> None:
        self._store, self._gateway = store, gateway
        self._write_gate, self._audit = write_gate, audit_repository

    def preview(self, context: object, *, publish_submission_id: object) -> Mapping[str, Any]:
        _require_admin_cli(context)
        source, account, listing, _ = _source_submission(self._store, publish_submission_id)
        snapshot = self._snapshot(account, listing, source.payload)
        return {"channel_account_key": source.channel_account_key, "listing_key": source.listing_key,
                "external_listing_id": listing.external_listing_id, "publish_submission_id": source.submission_id,
                "remote_fingerprint": snapshot["fingerprint"], "status": snapshot.get("status"),
                "approval": snapshot.get("approval"), "rejection_reasons": snapshot.get("rejection_reasons", ()),
                "variant_count": len(snapshot["document"].get("variants", ())),
                "media_count": sum(len(v.get("medias", ())) for v in snapshot["document"].get("variants", ())),
                "repair_supported": snapshot.get("repair_supported", False),
                "bff_diagnostic": snapshot.get("bff_diagnostic", {})}

    def confirm(self, context: object, *, publish_submission_id: object,
                expected_remote_fingerprint: object, reason: object,
                at: datetime | None = None) -> Mapping[str, Any]:
        ctx = _require_admin_cli(context)
        if ctx.idempotency_key is None:
            raise InvalidArgumentError("an idempotency key is required", details={"field": "idempotency_key", "reason": "required"})
        if not isinstance(reason, str) or not reason.strip():
            raise InvalidArgumentError("a confirmation reason is required", details={"field": "reason", "reason": "required"})
        source, account, listing, _ = _source_submission(self._store, publish_submission_id)
        # The durable claim wins over fresh remote state on an idempotent retry. This
        # prevents a lost CLI response from creating a second PATCH after status changed.
        existing_repairs = [s for s in self._store.list_submissions_for_listing(source.channel_account_key, source.listing_key)
                           if s.payload.payload_schema_version == PARIS_REVIEW_REPAIR_SCHEMA]
        if existing_repairs:
            existing = existing_repairs[0]
            if existing.idempotency_key != ctx.idempotency_key:
                raise ConflictError("this listing already has a claimed review repair", details={"field": "listing", "reason": "repair_already_claimed"})
            jobs = tuple(self._store.list_jobs_for_submission(existing.submission_id))
            return {"submission": existing.to_public(), "jobs": [j.to_public() for j in jobs], "replayed": True}
        self._write_gate.require_write_allowed(ctx, CHANNEL_WRITE_OPERATION)
        snapshot = self._snapshot(account, listing, source.payload)
        fingerprint = snapshot["fingerprint"]
        if not isinstance(expected_remote_fingerprint, str) or expected_remote_fingerprint != fingerprint:
            raise ConflictError("the remote listing changed after preview", details={"field": "remote_fingerprint", "reason": "remote_changed"})
        approval = snapshot.get("approval")
        if not isinstance(approval, str) or approval.casefold() != "rejected":
            raise InvalidStateError("only a currently rejected Paris listing can be resubmitted", details={"field": "approval", "reason": "listing_not_rejected"})
        if snapshot.get("repair_supported") is not True:
            raise InvalidStateError("the Paris BFF review payload shape is not verified", details={"field": "snapshot", "reason": "bff_shape_unverified"})
        frozen_document = snapshot.get("frozen_document")
        if not isinstance(frozen_document, Mapping):
            raise InvalidStateError("the Paris BFF context is not safe to repair", details={"field": "snapshot", "reason": "bff_context_unavailable"})
        envelope = dict(frozen_document)
        repair = envelope.get("repair")
        if (not isinstance(repair, Mapping)
                or repair.get("expected_remote_fingerprint") != fingerprint
                or str(repair.get("pre_approval", "")).casefold() != "rejected"):
            raise InvalidStateError("the Paris repair metadata is not bound to the confirmed snapshot", details={"field": "snapshot", "reason": "repair_metadata_mismatch"})
        envelope["repair"] = {**repair, "publish_submission_id": source.submission_id}
        frozen = FrozenPayload(canonical_json_bytes(envelope), PARIS_REVIEW_REPAIR_SCHEMA, frozen_at=at or utc_now())
        digest = hashlib.sha256((source.submission_id + "\n" + fingerprint).encode()).hexdigest()[:20]
        submission_id = f"prr-{digest}"
        created_at = at or utc_now()
        submission = Submission(
            submission_id=submission_id, channel=Channel.PARIS,
            channel_account_key=source.channel_account_key, operation=SubmissionOperation.UPDATE,
            listing_key=source.listing_key, payload=frozen, created_by=ctx.actor,
            created_at=created_at, plan_id=source.plan_id, source_revision_id=source.source_revision_id,
            idempotency_key=ctx.idempotency_key, resubmits_submission_id=source.submission_id,
        ).queue(at=created_at)
        job = Job(job_id=f"{submission_id}.job.1", job_type=JOB_TYPE_UPDATE,
                  submission_id=submission_id, created_by=ctx.actor, created_at=created_at)
        event = AuditEvent.from_context(
            ctx, event_id=f"audit-{submission_id}", action="channel.paris_review_repair.confirm",
            object_type="channel.listing", object_id=source.listing_key,
            result=AuditResult.SUCCESS, reason=reason.strip(), occurred_at=created_at,
            change_summary={"channel_account_key": source.channel_account_key,
                            "publish_submission_id": source.submission_id,
                            "submission_id": submission_id,
                            "remote_fingerprint": fingerprint,
                            "payload_sha256": frozen.payload_sha256},
        )
        created = self._store.create_paris_review_repair_step(submission, job, event, ctx, self._write_gate)
        stored = self._store.get_submission(submission_id)
        if not isinstance(stored, Submission):
            raise InvalidStateError("the review repair claim was not persisted", details={"field": "submission_id", "reason": "claim_missing"})
        stored_jobs = tuple(self._store.list_jobs_for_submission(submission_id))
        return {"submission": stored.to_public(), "jobs": [j.to_public() for j in stored_jobs], "replayed": not created}

    def _snapshot(self, account: object, listing: object, source_payload: FrozenPayload) -> Mapping[str, Any]:
        snapshot = self._gateway.review_repair_snapshot(account, listing, source_payload)
        if (not isinstance(snapshot, Mapping)
                or not isinstance(snapshot.get("document"), Mapping)
                or not isinstance(snapshot.get("fingerprint"), str)
                or re.fullmatch(r"[0-9a-f]{64}", snapshot["fingerprint"]) is None
                or not isinstance(snapshot["document"].get("variants"), list)):
            raise InvalidStateError("the Paris review snapshot is invalid", details={"field": "snapshot", "reason": "invalid_snapshot"})
        return snapshot


__all__ = ["PARIS_REVIEW_REPAIR_SCHEMA", "ParisReviewRepairService"]
