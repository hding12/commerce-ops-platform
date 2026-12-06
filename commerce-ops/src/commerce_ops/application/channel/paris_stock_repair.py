"""Admin preview/confirm flow for restoring exact frozen Paris publish quantities."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Protocol

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import Capability, ExecutionContext, Source, PermissionDeniedError, InvalidArgumentError, InvalidStateError, ConflictError
from commerce_ops.application.contracts.dto import utc_now
from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.payload import FrozenPayload, canonical_json_bytes
from commerce_ops.application.channel.submissions import Submission, SubmissionOperation
from commerce_ops.application.channel.jobs import Job
from commerce_ops.application.channel.services import CHANNEL_WRITE_OPERATION, JOB_TYPE_UPDATE
from .paris_review_repair import _source_submission

SCHEMA = "paris.stock_repair.v1"


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _admin(ctx: object) -> ExecutionContext:
    if (not isinstance(ctx, ExecutionContext) or ctx.source is not Source.CLI
            or not ctx.has_capability(Capability.ADMIN) or ctx.actor.startswith("machine:")):
        raise PermissionDeniedError("Paris stock repair requires an Admin CLI context")
    return ctx


class ParisStockRepairService:
    def __init__(self, *, query: object, live: object, store: object, write_gate: object, clock=utc_now):
        self.query, self.live, self.store, self.gate, self.clock = query, live, store, write_gate, clock

    def preview(self, ctx: object, *, publish_submission_id: object) -> Mapping[str, Any]:
        _admin(ctx)
        source, account, listing, _ = _source_submission(self.store, publish_submission_id)
        plan = self.store.get_plan(source.plan_id)
        if plan is None or plan.plan_id != source.plan_id or not listing.members:
            raise InvalidStateError("the source publish plan or listing members are unavailable")
        plan_rows = {m.internal_sku: m for m in plan.members if isinstance(getattr(m, "internal_sku", None), str)}
        listing_skus = {m.internal_sku for m in listing.members}
        if (len(plan_rows) != len(plan.members) or len(listing_skus) != len(listing.members)
                or not listing_skus.issubset(plan_rows)):
            raise InvalidStateError("the original plan has ambiguous SKU membership")
        snapshot = self.live.paris_stock_repair_snapshot(account, listing)
        if (not isinstance(snapshot, Mapping) or snapshot.get("external_listing_id") != listing.external_listing_id
                or not isinstance(snapshot.get("fingerprint"), str)):
            raise InvalidStateError("a complete identity-bound remote stock snapshot is required")
        rows = snapshot.get("rows", ())
        if not isinstance(rows, (tuple, list)) or not all(isinstance(r, Mapping) for r in rows):
            raise InvalidStateError("remote stock membership is invalid")
        remote = {r.get("internal_sku"): r for r in rows}
        if len(rows) != len(remote) or set(remote) != listing_skus:
            raise InvalidStateError("remote stock membership differs from the published listing")
        targets = []
        for member in listing.members:
            planned = plan_rows.get(member.internal_sku)
            row = remote.get(member.internal_sku)
            quantity = getattr(planned, "publish_quantity", None)
            if (row is None or row.get("external_variant_id") != member.external_variant_id
                    or type(quantity) is not int or quantity <= 0 or type(row.get("quantity")) is not int):
                raise InvalidStateError("the original quantity or exact remote SKU mapping is unavailable")
            if row["quantity"] == 0:
                targets.append({**dict(row), "current_quantity": 0, "target_quantity": quantity})
            elif row["quantity"] < 0:
                raise InvalidStateError("invalid remote stock quantity")
        envelope = {"publish_submission_id": source.submission_id, "external_listing_id": listing.external_listing_id,
                    "base_snapshot": dict(snapshot), "expected_remote_fingerprint": snapshot["fingerprint"], "rows": targets}
        return {"channel_account_key": source.channel_account_key, "listing_key": listing.listing_key,
                "publish_submission_id": source.submission_id, "targets": targets,
                "fingerprint": _hash(envelope), "envelope": envelope}

    def confirm(self, ctx: object, *, publish_submission_id: object, expected_fingerprint: object) -> Mapping[str, Any]:
        ctx = _admin(ctx)
        if not ctx.idempotency_key or not isinstance(expected_fingerprint, str):
            raise InvalidArgumentError("an idempotency key and preview fingerprint are required")
        source, account, listing, _ = _source_submission(self.store, publish_submission_id)
        self.gate.require_write_allowed(ctx, CHANNEL_WRITE_OPERATION)
        for prior in self.store.list_submissions_for_listing(source.channel_account_key, listing.listing_key):
            if prior.payload.payload_schema_version != SCHEMA:
                continue
            doc = json.loads(prior.payload.payload_bytes)
            if (prior.idempotency_key != ctx.idempotency_key or prior.created_by != ctx.actor
                    or doc.get("preview_fingerprint") != expected_fingerprint
                    or doc.get("publish_submission_id") != source.submission_id):
                raise ConflictError("this listing already has a claimed stock repair")
            return {"submission_id": prior.submission_id, "replayed": True}
        preview = self.preview(ctx, publish_submission_id=publish_submission_id)
        if not preview["targets"] or preview["fingerprint"] != expected_fingerprint:
            raise ConflictError("the remote stock or original plan changed after preview")
        now = self.clock()
        envelope = {**preview["envelope"], "preview_fingerprint": expected_fingerprint}
        payload = FrozenPayload(canonical_json_bytes(envelope), SCHEMA, frozen_at=now)
        sid = "psr-" + _hash([source.submission_id, expected_fingerprint])[:24]
        submission = Submission(submission_id=sid, channel=Channel.PARIS, channel_account_key=source.channel_account_key,
            operation=SubmissionOperation.UPDATE, listing_key=source.listing_key, payload=payload, created_by=ctx.actor,
            created_at=now, plan_id=source.plan_id, source_revision_id=source.source_revision_id,
            idempotency_key=ctx.idempotency_key, resubmits_submission_id=source.submission_id).queue(at=now)
        job = Job(job_id=sid + ".job.1", job_type=JOB_TYPE_UPDATE, submission_id=sid, created_by=ctx.actor, created_at=now)
        event = AuditEvent.from_context(ctx, event_id="audit-" + sid, action="channel.paris_stock_repair.confirm",
            object_type="channel.listing", object_id=listing.listing_key, result=AuditResult.SUCCESS,
            occurred_at=now, reason="Restore zero Paris stock to original frozen publish quantities",
            change_summary={"publish_submission_id": source.submission_id, "submission_id": sid,
                            "preview_fingerprint": expected_fingerprint, "payload_sha256": payload.payload_sha256})
        self.store.create_paris_stock_repair_step(submission, job, event, ctx, self.gate)
        return {"submission_id": sid, "replayed": False}
