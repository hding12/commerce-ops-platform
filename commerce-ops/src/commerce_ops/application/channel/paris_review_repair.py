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
PUBLIC_REVIEW_REPAIR_SCHEMA = "paris.public_review_resubmit.v1"
_REVIEW_SCHEMAS = {PARIS_REVIEW_REPAIR_SCHEMA, PUBLIC_REVIEW_REPAIR_SCHEMA}


class ReviewRepairStore(Protocol):
    def get_account(self, channel_account_key: str) -> Any: ...
    def get_listing(self, channel_account_key: str, listing_key: str) -> Any: ...
    def get_plan(self, plan_id: str) -> Any: ...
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


def _source_submission(store: ReviewRepairStore, original_submission_id: object, *, allow_completed_manual_retry=False) -> tuple[Submission, Any, Any, Any]:
    if not isinstance(original_submission_id, str) or not original_submission_id:
        raise InvalidArgumentError("publish submission id is required", details={"field": "submission_id", "reason": "required"})
    source = store.get_submission(original_submission_id)
    if (not isinstance(source, Submission) or source.channel is not Channel.PARIS
            or source.operation is not SubmissionOperation.PUBLISH
            or source.status is not SubmissionStatus.SUCCEEDED or not source.attempts
            or source.attempts[-1].outcome.value != "succeeded"
            or (source.resubmits_submission_id is not None and not allow_completed_manual_retry)):
        raise InvalidStateError("a successful Paris publish source is required", details={"field": "submission_id", "reason": "source_not_successful_publish"})
    if source.resubmits_submission_id is not None:
        from .manual_publish_retry import completed_manual_retry_parent
        completed_manual_retry_parent(store, source)
    listing = store.get_listing(source.channel_account_key, source.listing_key)
    account = store.get_account(source.channel_account_key)
    if (listing is None or account is None or listing.channel is not Channel.PARIS
            or listing.external_listing_id is None or listing.created_from_plan_id != source.plan_id):
        raise InvalidStateError("the source publish is not bound to an active Paris listing", details={"field": "listing", "reason": "source_listing_mismatch"})
    jobs = tuple(store.list_jobs_for_submission(source.submission_id))
    jobs_complete = bool(jobs) and all(job.status.value == 'succeeded' for job in jobs)
    if allow_completed_manual_retry and source.resubmits_submission_id is not None:
        from .manual_publish_retry import completed_manual_retry_jobs
        jobs_complete = completed_manual_retry_jobs(jobs)
    if not jobs_complete:
        raise InvalidStateError("the source publish has unsettled jobs", details={"field": "submission_id", "reason": "source_job_unsettled"})
    return source, account, listing, jobs


class ParisReviewRepairService:
    """Preview and enqueue one narrowly scoped review-triggering BFF PATCH."""

    schema = PARIS_REVIEW_REPAIR_SCHEMA

    def __init__(self, *, store: ReviewRepairStore, gateway: ParisReviewRepairGateway,
                 write_gate: object, audit_repository: object,
                 media_selection_resolver: object | None = None) -> None:
        self._store, self._gateway = store, gateway
        self._write_gate, self._audit = write_gate, audit_repository
        self._media_selection_resolver = media_selection_resolver

    def preview(self, context: object, *, publish_submission_id: object,
                refresh_media: bool = False) -> Mapping[str, Any]:
        _require_admin_cli(context)
        source, account, listing, _ = _source_submission(
            self._store, publish_submission_id, allow_completed_manual_retry=True)
        snapshot = self._snapshot(account, listing, source.payload)
        result = {"channel_account_key": source.channel_account_key, "listing_key": listing.listing_key,
                "external_listing_id": listing.external_listing_id, "publish_submission_id": source.submission_id,
                "remote_fingerprint": snapshot["fingerprint"], "status": snapshot.get("status"),
                "approval": snapshot.get("approval"), "rejection_reasons": snapshot.get("rejection_reasons", ()),
                "variant_count": len(snapshot["document"].get("variants", ())),
                "media_count": sum(len(v.get("medias", ())) for v in snapshot["document"].get("variants", ())),
                "repair_supported": snapshot.get("repair_supported", False),
                "bff_diagnostic": snapshot.get("bff_diagnostic", {})}
        if refresh_media:
            refs = self._source_media_refs(source, listing, snapshot)
            result["refresh_media"] = True
            result["source_media_count"] = len(refs)
        return result

    def confirm(self, context: object, *, publish_submission_id: object,
                expected_remote_fingerprint: object, reason: object,
                refresh_media: bool = False,
                at: datetime | None = None) -> Mapping[str, Any]:
        ctx = _require_admin_cli(context)
        if ctx.idempotency_key is None:
            raise InvalidArgumentError("an idempotency key is required", details={"field": "idempotency_key", "reason": "required"})
        if not isinstance(reason, str) or not reason.strip():
            raise InvalidArgumentError("a confirmation reason is required", details={"field": "reason", "reason": "required"})
        source, account, listing, _ = _source_submission(
            self._store, publish_submission_id, allow_completed_manual_retry=True)
        # The durable claim wins over fresh remote state on an idempotent retry. This
        # prevents a lost CLI response from creating a second PATCH after status changed.
        existing_repairs = [s for s in self._store.list_submissions_for_listing(source.channel_account_key, source.listing_key)
                           if s.payload.payload_schema_version in _REVIEW_SCHEMAS]
        if existing_repairs:
            existing = existing_repairs[0]
            try:
                previous = json.loads(existing.payload.payload_bytes)
            except (TypeError, ValueError):
                previous = {}
            previous_refresh = bool((previous.get("repair") or {}).get("refresh_media")) if isinstance(previous, dict) else False
            if (existing.payload.payload_schema_version != self.schema
                    or existing.idempotency_key != ctx.idempotency_key or previous_refresh != bool(refresh_media)):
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
            raise InvalidStateError("the Paris review payload shape is not verified", details={"field": "snapshot", "reason": "bff_shape_unverified"})
        frozen_document = snapshot.get("frozen_document")
        if not isinstance(frozen_document, Mapping):
            raise InvalidStateError("the Paris context is not safe to repair", details={"field": "snapshot", "reason": "bff_context_unavailable"})
        envelope = dict(frozen_document)
        repair = envelope.get("repair")
        if (not isinstance(repair, Mapping)
                or repair.get("expected_remote_fingerprint") != fingerprint
                or str(repair.get("pre_approval", "")).casefold() != "rejected"):
            raise InvalidStateError("the Paris repair metadata is not bound to the confirmed snapshot", details={"field": "snapshot", "reason": "repair_metadata_mismatch"})
        envelope["repair"] = {**repair, "publish_submission_id": source.submission_id}
        if refresh_media:
            envelope["repair"]["refresh_media"] = True
            envelope["repair"]["source_plan_id"] = source.plan_id
            envelope["repair"]["source_revision_id"] = source.source_revision_id
            envelope["repair"]["source_channel_account_key"] = source.channel_account_key
            envelope["repair"]["source_media"] = self._source_media_refs(source, listing, snapshot)
        frozen = FrozenPayload(canonical_json_bytes(envelope), self.schema, frozen_at=at or utc_now())
        digest = hashlib.sha256((source.submission_id + "\n" + fingerprint + "\n" + str(bool(refresh_media))).encode()).hexdigest()[:20]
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
                            "refresh_media": bool(refresh_media),
                            "payload_sha256": frozen.payload_sha256},
        )
        created = self._store.create_paris_review_repair_step(submission, job, event, ctx, self._write_gate)
        stored = self._store.get_submission(submission_id)
        if not isinstance(stored, Submission):
            raise InvalidStateError("the review repair claim was not persisted", details={"field": "submission_id", "reason": "claim_missing"})
        stored_jobs = tuple(self._store.list_jobs_for_submission(submission_id))
        return {"submission": stored.to_public(), "jobs": [j.to_public() for j in stored_jobs], "replayed": not created}

    def _source_media_refs(self, source: Submission, listing: object,
                           snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Resolve exact immutable source revision media, scoped to this listing's SKU."""
        resolver = self._media_selection_resolver
        if resolver is None or not callable(getattr(resolver, "resolve_media_selection", None)):
            raise InvalidStateError("original listing media selection is unavailable", details={"field": "media", "reason": "source_media_unavailable"})
        plan = self._store.get_plan(source.plan_id)
        if (plan is None or getattr(plan, "plan_id", None) != source.plan_id
                or getattr(plan, "source_revision_id", None) != source.source_revision_id
                or getattr(plan, "channel_account_key", None) != source.channel_account_key):
            raise InvalidStateError("the original media plan binding is unavailable", details={"field": "plan", "reason": "source_plan_mismatch"})
        selection = resolver.resolve_media_selection(plan)
        if (getattr(selection, "plan_id", None) != source.plan_id
                or getattr(selection, "source_revision_id", None) != source.source_revision_id
                or getattr(selection, "channel_account_key", None) != source.channel_account_key):
            raise InvalidStateError("the original media selection is not bound to the source publish", details={"field": "media", "reason": "source_selection_mismatch"})
        members = getattr(listing, "members", ())
        if (len(members) != 1 or not isinstance(getattr(members[0], "internal_sku", None), str)
                or not isinstance(getattr(members[0], "external_variant_id", None), str)):
            raise InvalidStateError("media refresh currently requires one listing SKU", details={"field": "listing", "reason": "multi_member_refresh_unsupported"})
        sku = members[0].internal_sku
        variant_id = members[0].external_variant_id
        remote_variants = snapshot.get("document", {}).get("variants", ())
        if len(remote_variants) != 1 or remote_variants[0].get("id") != variant_id:
            raise InvalidStateError("the source SKU does not match the current remote variant", details={"field": "listing", "reason": "variant_identity_mismatch"})
        assets = [asset for asset in getattr(selection, "assets", ()) if asset.internal_sku == sku]
        # User requested original plan media. One hero and at least one detail are mandatory.
        from .media_preparation import MediaRole
        if len(assets) < 2 or sum(asset.role is MediaRole.HERO for asset in assets) != 1 or not any(asset.role is MediaRole.DETAIL for asset in assets):
            raise InvalidStateError("the source listing does not have a complete original media set", details={"field": "media", "reason": "source_media_incomplete"})
        return [{"media_id": asset.media_id, "sha256": asset.sha256,
                 "variant_sku": sku, "variant_id": variant_id, "position": position,
                 "role": asset.role.value, "ordinal": asset.ordinal}
                for position, asset in enumerate(assets, start=1)]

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


class ParisPublicReviewRepairService(ParisReviewRepairService):
    """Submit current content through Public API; approval remains a separate observation."""
    schema = PUBLIC_REVIEW_REPAIR_SCHEMA

    @staticmethod
    def _no_refresh(refresh_media):
        if refresh_media:
            raise InvalidArgumentError("Public review repair preserves current images; use the dedicated image repair capability", details={"reason": "public_review_refresh_unsupported"})

    def preview(self, context, *, publish_submission_id, refresh_media=False):
        self._no_refresh(refresh_media)
        result = dict(super().preview(context, publish_submission_id=publish_submission_id))
        result.pop("bff_diagnostic", None)
        result.update(transport="public", approval_observed=result.get("approval"))
        return result

    def confirm(self, context, *, refresh_media=False, **kwargs):
        self._no_refresh(refresh_media)
        return super().confirm(context, refresh_media=False, **kwargs)

    def _snapshot(self, account, listing, source_payload):
        try:
            snapshot = self._gateway.public_review_repair_snapshot(account, listing, source_payload)
        except (ValueError, KeyError, TypeError):
            raise InvalidStateError("Public product context is incomplete; no update submitted", details={"reason": "public_context_unavailable"}) from None
        if (not isinstance(snapshot, Mapping) or not isinstance(snapshot.get("document"), Mapping)
                or not isinstance(snapshot["document"].get("variants"), list)
                or not isinstance(snapshot.get("fingerprint"), str)
                or re.fullmatch(r"[0-9a-f]{64}", snapshot["fingerprint"]) is None):
            raise InvalidStateError("invalid Public review snapshot", details={"reason": "invalid_snapshot"})
        return snapshot
