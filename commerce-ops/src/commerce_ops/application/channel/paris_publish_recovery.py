"""受控 Paris 发布计划恢复：只恢复完整 Listing 单位，不改写来源历史。"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any, Protocol

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.jobs import JobStatus
from commerce_ops.application.channel.payload import canonical_json_bytes
from commerce_ops.application.channel.plans import (
    ListingContent, ListingPlan, ListingPlanStatus, ListingMode, ParisPricing,
)
from commerce_ops.application.channel.submissions import (
    Submission, SubmissionOperation, SubmissionStatus, AttemptKind, AttemptOutcome,
    has_ambiguous_latest_send_failure,
)
from commerce_ops.application.contracts import (
    Capability, ConflictError, ExecutionContext, InvalidArgumentError,
    InvalidStateError, NotFoundError, PermissionDeniedError, Source,
)
from commerce_ops.application.contracts.dto import utc_now


class ParisPublishRecoveryStore(Protocol):
    def get_plan(self, plan_id: str) -> ListingPlan | None: ...
    def get_submission(self, submission_id: str) -> Submission | None: ...
    def list_submissions_for_plan(self, plan_id: str) -> Sequence[Submission]: ...
    def list_listings_for_plan(self, plan_id: str) -> Sequence[Any]: ...
    def get_listing(self, channel_account_key: str, listing_key: str) -> Any: ...
    def list_jobs_for_submission(self, submission_id: str) -> Sequence[Any]: ...
    def get_publish_recovery(self, recovery_plan_id: str) -> Mapping[str, Any] | None: ...
    def list_publish_recoveries_for_source(self, source_plan_id: str) -> Sequence[Mapping[str, Any]]: ...
    def create_publish_recovery(self, *, plan: ListingPlan, source_plan_id: str,
                                source_submission_ids: Sequence[str], source_fingerprint: str,
                                context: ExecutionContext, idempotency_key: str,
                                audit_event: AuditEvent, write_gate: object) -> bool: ...


def _require_recovery_actor(context: object) -> ExecutionContext:
    web_user = (isinstance(context, ExecutionContext) and context.source is Source.WEB
                and (context.has_capability(Capability.PRODUCT_WRITE)
                     or context.has_capability(Capability.CHANNEL_PUBLISH)))
    admin_cli = (isinstance(context, ExecutionContext) and context.source is Source.CLI
                 and context.has_capability(Capability.ADMIN))
    if (not isinstance(context, ExecutionContext) or context.actor.startswith("machine:")
            or not (web_user or admin_cli)):
        raise PermissionDeniedError("publish recovery requires an authorized web user or system Admin CLI",
                                    details={"reason": "capability_required"})
    return context


def _needs_attestation(row: Submission) -> bool:
    latest = _latest_send(row)
    return (row.status in (SubmissionStatus.UNKNOWN, SubmissionStatus.NEEDS_REVIEW)
            or has_ambiguous_latest_send_failure(row)
            or (latest is not None and latest.outcome.value == "unknown"))


def _recovery_member_preserved(source: PlanMember, current: PlanMember) -> bool:
    return source == current


def _fingerprint(plan: ListingPlan, rows: Sequence[Submission],
                 listings: Sequence[Any], selected_ids: Sequence[str]) -> str:
    selected = set(selected_ids)
    selected_rows = [row for row in rows if row.submission_id in selected]
    selected_listing_keys = {row.listing_key for row in selected_rows}
    document = {
        "plan": plan.to_public(),
        "submissions": [
            {"id": row.submission_id, "status": row.status.value,
             "payload_sha256": row.payload.payload_sha256,
             "attempts": [a.to_public() for a in row.attempts]}
            for row in selected_rows
        ],
        "listings": [
            {"key": row.listing_key, "external_listing_id": row.external_listing_id,
             "member_skus": list(getattr(row, "member_skus", ()))}
            for row in listings if row.listing_key in selected_listing_keys
        ],
    }
    return hashlib.sha256(canonical_json_bytes(document)).hexdigest()


def _reconcile_prefix(row: Submission) -> Submission | None:
    """Undo exactly one trailing read-only UNKNOWN reconcile for hash comparison."""
    if (row.status is not SubmissionStatus.NEEDS_REVIEW or len(row.attempts) < 2
            or row.attempts[-1].kind is not AttemptKind.RECONCILE
            or row.attempts[-1].outcome is not AttemptOutcome.UNKNOWN):
        return None
    previous = row.attempts[:-1]
    if (previous[-1].kind is not AttemptKind.SEND
            or previous[-1].outcome is not AttemptOutcome.FAILED):
        return None
    return replace(row, status=SubmissionStatus.FAILED, attempts=previous,
                   updated_at=previous[-1].finished_at, needs_review_reason=None)


def _source_binding_matches(plan: ListingPlan, rows: Sequence[Submission],
                            listings: Sequence[Any], selected_ids: Sequence[str],
                            original: str, *, context: object) -> bool:
    """Keep the immutable binding; prove only one appended read-only reconcile."""
    if _fingerprint(plan, rows, listings, selected_ids) == original:
        return True
    if (not isinstance(context, ExecutionContext) or context.source is not Source.CLI
            or context.actor.startswith("machine:") or not context.has_capability(Capability.ADMIN)):
        return False
    selected = set(selected_ids)
    chosen = [row for row in rows if row.submission_id in selected]
    if len(chosen) != len(selected) or not selected:
        return False
    keys = {row.listing_key for row in chosen}
    if any(row.external_listing_id for row in listings if row.listing_key in keys):
        return False
    prefixes = {row.submission_id: _reconcile_prefix(row) for row in chosen}
    if any(row is None for row in prefixes.values()):
        return False
    historical = tuple(prefixes.get(row.submission_id, row) for row in rows)
    return _fingerprint(plan, historical, listings, selected_ids) == original


def _latest_send(row: Submission) -> Any | None:
    return next((a for a in reversed(row.attempts) if a.kind.value == "send"), None)


class ParisPublishRecoveryService:
    """Plan-centric recovery port; all durable mutations are delegated to the store transaction."""

    def __init__(self, *, store: ParisPublishRecoveryStore, write_gate: object,
                 clock: object | None = None) -> None:
        self._store, self._write_gate, self._clock = store, write_gate, clock

    def list_units(self, context: object, source_plan_id: object) -> Mapping[str, Any]:
        ctx = _require_recovery_actor(context)
        if not ctx.has_capability(Capability.READ):
            raise PermissionDeniedError("read capability is required", details={"reason": "read_required"})
        plan = self._source_plan(source_plan_id)
        rows = tuple(self._store.list_submissions_for_plan(plan.plan_id))
        listings = tuple(self._store.list_listings_for_plan(plan.plan_id))
        latest = self._latest_by_listing(rows)
        active_recoveries = [r for r in self._store.list_publish_recoveries_for_source(plan.plan_id)
                             if r.get("status") == "draft"]
        active_plan_id = active_recoveries[-1].get("recovery_plan_id") if active_recoveries else None
        output = []
        for listing_key in self._listing_keys(plan):
            row = latest.get(listing_key)
            if row is None:
                continue
            listing = self._store.get_listing(plan.channel_account_key, listing_key)
            state = self._unit_state(row, listing)
            associated = next((r.get("recovery_plan_id") for r in self._store.list_publish_recoveries_for_source(plan.plan_id)
                               if row.submission_id in r.get("source_submission_ids", ())), None)
            if associated is not None:
                state = (False, "already_associated")
            output.append({
                "source_submission_id": row.submission_id,
                "listing_key": listing_key,
                "internal_skus": sorted(getattr(listing, "member_skus", ())) if listing else [],
                "status": row.status.value,
                "eligible": state[0],
                "reason": state[1],
                "unknown": _needs_attestation(row),
                "associated_recovery_plan_id": associated,
            })
        return {"source_plan_id": plan.plan_id, "units": output,
                "active_recovery_plan_id": active_plan_id}

    def create_draft(self, context: object, source_plan_id: object,
                     submission_ids: object, *, plan_id: str,
                     idempotency_key: str, at: datetime | None = None) -> Mapping[str, Any]:
        ctx = _require_recovery_actor(context)
        if not ctx.has_capability(Capability.CHANNEL_PUBLISH):
            raise PermissionDeniedError("channel publish capability is required",
                                        details={"reason": "publish_required"})
        self._write_gate.require_write_allowed(ctx, "channel.write")
        if not isinstance(submission_ids, Sequence) or isinstance(submission_ids, (str, bytes)):
            raise InvalidArgumentError("submission_ids must be a list",
                                       details={"field": "submission_ids", "reason": "invalid_type"})
        selected = tuple(dict.fromkeys(submission_ids))
        if not selected or any(not isinstance(item, str) or not item for item in selected):
            raise InvalidArgumentError("one or more submission ids are required",
                                       details={"field": "submission_ids", "reason": "required"})
        # A successful first preparation may have canceled selected QUEUED rows.
        # Resolve an exact-key replay before eligibility checks, which correctly
        # reject new requests against those now-canceled rows.
        find_replay = getattr(self._store, "find_publish_recovery_idempotent", None)
        if callable(find_replay):
            replay_id = find_replay(
                owner_actor=ctx.actor, idempotency_key=idempotency_key,
                source_plan_id=str(source_plan_id), source_submission_ids=selected,
            )
            if replay_id is not None:
                replay_plan = self._store.get_plan(replay_id)
                replay_metadata = self._store.get_publish_recovery(replay_id)
                if not isinstance(replay_plan, ListingPlan) or replay_metadata is None:
                    raise InvalidStateError("the recovery draft was not persisted",
                                            details={"reason": "recovery_draft_missing"})
                return {"plan": replay_plan, "recovery": replay_metadata, "replayed": True}
        source = self._source_plan(source_plan_id)
        rows = tuple(self._store.list_submissions_for_plan(source.plan_id))
        listings = tuple(self._store.list_listings_for_plan(source.plan_id))
        latest = self._latest_by_listing(rows)
        selected_rows = []
        for item in selected:
            row = latest.get(next((key for key, current in latest.items()
                                  if current.submission_id == item), ""))
            if row is None or self._unit_state(row, self._store.get_listing(source.channel_account_key, row.listing_key))[0] is not True:
                raise InvalidStateError("a selected publish unit is no longer eligible",
                                        details={"field": "submission_ids", "reason": "unit_not_eligible"})
            selected_rows.append(row)
        now = at or (self._clock.now() if callable(getattr(self._clock, "now", None)) else utc_now())
        fingerprint = _fingerprint(source, rows, listings, selected)
        members = self._selected_members(source, selected_rows)
        selected_sale_keys = {member.sale_key for member in members}
        content = source.content
        variation = {sku: dict(attrs) for sku, attrs in content.variation_attributes.items()
                     if sku in selected_sale_keys}
        paris_pricing = content.paris_pricing
        if paris_pricing is not None:
            overrides = {store: {key: value for key, value in values.items()
                                 if key in {m.sale_key for m in members}}
                         for store, values in paris_pricing.price_overrides.items()}
            paris_pricing = replace(paris_pricing, price_overrides=overrides)
        content = replace(content, variation_attributes=variation, paris_pricing=paris_pricing)
        recovery = replace(
            source, plan_id=plan_id, members=members, content=content,
            created_by=ctx.actor, created_at=now, updated_at=now,
            status=ListingPlanStatus.DRAFT, stale=False, stale_reasons=(),
            validation=None, confirmed_by=None, confirmed_at=None, frozen_payload=None,
            canceled_reason=None, canceled_by=None, canceled_at=None,
        )
        event = AuditEvent.from_context(
            ctx, event_id=f"audit-{plan_id}", action="channel.paris_publish_recovery.draft",
            object_type="channel.plan", object_id=plan_id, result=AuditResult.SUCCESS,
            reason="创建 Paris 失败发布恢复草稿", occurred_at=now,
            change_summary={"source_plan_id": source.plan_id,
                            "source_submission_ids": list(selected),
                            "source_canceled_submission_ids": [
                                row.submission_id for row in selected_rows
                                if row.status in (SubmissionStatus.QUEUED,
                                                  SubmissionStatus.BLOCKED,
                                                  SubmissionStatus.CONFIRMED)
                            ],
                            "source_cancel_reason": "category_recovery",
                            "source_fingerprint": fingerprint},
        )
        created = self._store.create_publish_recovery(
            plan=recovery, source_plan_id=source.plan_id,
            source_submission_ids=tuple(selected), source_fingerprint=fingerprint,
            context=ctx, idempotency_key=idempotency_key,
            audit_event=event, write_gate=self._write_gate,
        )
        stored_plan_id = plan_id
        if not created and callable(find_replay):
            replay_id = find_replay(
                owner_actor=ctx.actor, idempotency_key=idempotency_key,
                source_plan_id=source.plan_id, source_submission_ids=selected,
            )
            if replay_id is not None:
                stored_plan_id = replay_id
        stored = self._store.get_plan(stored_plan_id)
        if not isinstance(stored, ListingPlan):
            raise InvalidStateError("the recovery draft was not persisted",
                                    details={"reason": "recovery_draft_missing"})
        metadata = self._store.get_publish_recovery(stored_plan_id)
        return {"plan": stored, "recovery": metadata, "replayed": not created}

    def preview(self, context: object, recovery_plan_id: object) -> Mapping[str, Any]:
        _require_recovery_actor(context)
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.READ):
            raise PermissionDeniedError("read capability is required", details={"reason": "read_required"})
        if not isinstance(recovery_plan_id, str) or not recovery_plan_id:
            raise InvalidArgumentError("plan id is required", details={"field": "plan_id", "reason": "required"})
        metadata = self._store.get_publish_recovery(recovery_plan_id)
        if metadata is None:
            raise NotFoundError("the plan is not a recovery draft",
                                details={"field": "plan_id", "reason": "not_recovery_plan"})
        source = self._source_plan(metadata["source_plan_id"])
        child = self._store.get_plan(recovery_plan_id)
        if not isinstance(child, ListingPlan):
            raise NotFoundError("the recovery draft was not found", details={"reason": "not_found"})
        expected = str(metadata["source_fingerprint"])
        rows = tuple(self._store.list_submissions_for_plan(source.plan_id))
        listings = tuple(self._store.list_listings_for_plan(source.plan_id))
        selected = tuple(metadata["source_submission_ids"])
        actual = _fingerprint(source, rows, listings, selected)
        compatible = (child.status is ListingPlanStatus.DRAFT
                      and not self._store.list_submissions_for_plan(child.plan_id)
                      and _source_binding_matches(source, rows, listings, selected, expected, context=context))
        selected_rows = [self._store.get_submission(item) for item in selected]
        unknown = [row.submission_id for row in selected_rows if row and _needs_attestation(row)]
        differences = []
        for field, label, before, after in self._plan_diff(source, child):
            if before != after:
                differences.append({"field": field, "label": label, "before": before, "after": after})
        rejection_history = self._category_rejection_history(source)
        return {
            "source_plan_id": source.plan_id,
            "source_submission_ids": list(selected),
            "source_fingerprint": actual if compatible else expected,
            "source_changed_since_draft": actual != expected and not compatible,
            "source_reconcile_only": actual != expected and compatible,
            "original_source_fingerprint": expected,
            "differences": differences,
            "units": [{"source_submission_id": row.submission_id,
                       "listing_key": row.listing_key,
                       "internal_skus": sorted(getattr(self._store.get_listing(row.channel_account_key, row.listing_key), "member_skus", ())),
                       "status": row.status.value} for row in selected_rows if row],
            "attestation_required": bool(unknown),
            "unknown_submission_ids": unknown,
            "inventory_notice": {"new_reservation_created": True,
                                 "source_unknown_reservation_retained": True},
            "category_rejection_history": rejection_history,
        }

    def _category_rejection_history(self, source: ListingPlan) -> list[dict[str, Any]]:
        """Return explicit category rejections from this recovery lineage only."""
        allowed_codes = {
            "category_invalid", "category_not_found", "invalid_category",
            "category_validation_failed", "family_invalid", "family_not_found",
            "invalid_family", "family_validation_failed",
        }
        rows: list[dict[str, Any]] = []
        seen_plans: set[str] = set()
        current: ListingPlan | None = source
        while isinstance(current, ListingPlan) and current.plan_id not in seen_plans:
            seen_plans.add(current.plan_id)
            if (current.channel is Channel.PARIS
                    and current.channel_account_key == source.channel_account_key
                    and current.product_key == source.product_key):
                classification = current.content.paris_classification
                if classification is not None:
                    for submission in self._store.list_submissions_for_plan(current.plan_id):
                        if (submission.channel_account_key != source.channel_account_key
                                or submission.plan_id != current.plan_id
                                or submission.operation is not SubmissionOperation.PUBLISH):
                            continue
                        for attempt in submission.attempts:
                            if attempt.kind is not AttemptKind.SEND or attempt.outcome is not AttemptOutcome.FAILED:
                                continue
                            error = attempt.error
                            if error is None:
                                continue
                            code = error.code if isinstance(error.code, str) else ""
                            details = error.details if isinstance(error.details, Mapping) else {}
                            causes = details.get("cause_codes", ())
                            cause_codes = [item for item in causes if isinstance(item, str)] if isinstance(causes, (tuple, list)) else []
                            validation_errors = details.get("validation_errors", ())
                            explicit_message = ""
                            explicit_field = False
                            if isinstance(validation_errors, (tuple, list)):
                                for item in validation_errors:
                                    if not isinstance(item, Mapping):
                                        continue
                                    field = str(item.get("field", item.get("type", ""))).lower()
                                    message = item.get("message")
                                    spanish_family_mismatch = (isinstance(message, str) and re.search(
                                        r"categor[ií]a\s+[\"']?[^\s\"']+[\"']?\s+no\s+est[aá]\s+disponible\s+"
                                        r"para\s+la\s+familia\s+[\"']?[^\s\"']+[\"']?", message, re.I))
                                    generic_category_rejection = (re.search(r"categor|family", field)
                                        and isinstance(message, str)
                                        and re.search(r"categor|family", message, re.I)
                                        and re.search(r"invalid|not valid|not found|does not exist|reject|no v.lid|incorrect", message, re.I))
                                    if spanish_family_mismatch or generic_category_rejection:
                                        explicit_field = True
                                        explicit_message = "category_family_unavailable" if spanish_family_mismatch else message[:240]
                                        break
                            rejected_by_code = code in allowed_codes or any(item in allowed_codes for item in cause_codes)
                            if not rejected_by_code and not explicit_field:
                                continue
                            reason = code if code in allowed_codes else next((item for item in cause_codes if item in allowed_codes), "")
                            if not reason:
                                reason = explicit_message
                            rows.append({
                                "channel_account_key": source.channel_account_key,
                                "product_key": source.product_key,
                                "family_id": classification.family_id,
                                "category_id": classification.category_id,
                                "reason": reason,
                                "occurred_at": attempt.finished_at.isoformat(),
                                "source_plan_id": current.plan_id,
                            })
            metadata = self._store.get_publish_recovery(current.plan_id)
            parent_id = metadata.get("source_plan_id") if isinstance(metadata, Mapping) else None
            if not isinstance(parent_id, str) or not parent_id or parent_id in seen_plans:
                break
            current = self._store.get_plan(parent_id)
        rows.sort(key=lambda item: (item["occurred_at"], item["family_id"], item["category_id"]))
        return rows

    def validate_confirmation(self, context: object, recovery_plan_id: str,
                              confirmation: object) -> Mapping[str, Any]:
        metadata = self._store.get_publish_recovery(recovery_plan_id)
        if metadata is None:
            # 普通确认已由共享入口检查 READ / CHANNEL_PUBLISH；恢复专用网页
            # 身份门禁仅适用于真实恢复计划，不能误拦原有机器发布。
            return {}
        ctx = _require_recovery_actor(context)
        if not isinstance(confirmation, Mapping):
            raise InvalidArgumentError("recovery confirmation is required",
                                       details={"field": "recovery_confirmation", "reason": "required"})
        source = self._source_plan(metadata["source_plan_id"])
        rows = tuple(self._store.list_submissions_for_plan(source.plan_id))
        listings = tuple(self._store.list_listings_for_plan(source.plan_id))
        selected_ids = tuple(metadata["source_submission_ids"])
        actual = _fingerprint(source, rows, listings, selected_ids)
        if (confirmation.get("expected_source_fingerprint") != actual
                or not _source_binding_matches(source, rows, listings, selected_ids,
                                               str(metadata["source_fingerprint"]), context=ctx)):
            raise ConflictError("the source publish changed after recovery preview",
                                details={"field": "source_fingerprint", "reason": "source_changed_since_preview"})
        selected = [self._store.get_submission(item) for item in selected_ids]
        unknown = [row for row in selected if row and _needs_attestation(row)]
        if unknown and (not ctx.has_capability(Capability.ADMIN)
                        or confirmation.get("manual_not_found") is not True
                        or confirmation.get("duplicate_risk_acknowledged") is not True
                        or not isinstance(confirmation.get("reason"), str)
                        or not confirmation["reason"].strip()):
            raise PermissionDeniedError("Admin absence and duplicate-risk attestations are required",
                                        details={"field": "recovery_confirmation", "reason": "unknown_attestation_required"})
        for row in selected:
            if row is None or not self._confirmation_source_state(row):
                raise ConflictError("a source unit changed after recovery preview",
                                    details={"field": "source_submission_ids", "reason": "source_unit_changed"})
        recovery_plan = self._store.get_plan(recovery_plan_id)
        if not isinstance(recovery_plan, ListingPlan):
            raise NotFoundError("the recovery plan was not found", details={"reason": "not_found"})
        source_keys = self._listing_keys(source)
        source_by_listing = ({source_keys[0]: tuple(source.members)}
                             if source.listing_mode is ListingMode.ONE_LISTING_WITH_VARIATIONS
                             or source.members[0].packaging_kind == "fixed_bundle"
                             else {key: (member,) for key, member in zip(source_keys, source.members)})
        selected_by_listing = {row.listing_key: row for row in selected if row is not None}
        expected = {member.sale_key: member for key, members in source_by_listing.items()
                    if key in selected_by_listing for member in members}
        actual_members = {member.sale_key: member for member in recovery_plan.members}
        if (set(expected) != set(actual_members)
                or any(not _recovery_member_preserved(expected[key], actual_members[key]) for key in expected)):
            raise ConflictError("the recovery plan must preserve every selected listing member",
                                details={"reason": "recovery_member_set_drift"})
        mapping: dict[str, str] = {}
        if recovery_plan.listing_mode is ListingMode.ONE_LISTING_WITH_VARIATIONS or recovery_plan.members[0].packaging_kind == "fixed_bundle":
            if len(selected_by_listing) != 1:
                raise ConflictError("the recovery source unit mapping changed",
                                    details={"reason": "source_unit_mapping_invalid"})
            source_submission_id = next(iter(selected_by_listing.values())).submission_id
            mapping = {member.sale_key: source_submission_id for member in recovery_plan.members}
        else:
            for member in recovery_plan.members:
                source_key = next((key for key, members in source_by_listing.items()
                                   if any(original.sale_key == member.sale_key for original in members)), None)
                source_row = selected_by_listing.get(source_key or "")
                if source_row is None:
                    raise ConflictError("a recovery member has no selected source unit",
                                        details={"reason": "source_unit_mapping_invalid"})
                mapping[member.sale_key] = source_row.submission_id
        if set(mapping) != {member.sale_key for member in recovery_plan.members}:
            raise ConflictError("the recovery plan contains an unmapped member",
                                details={"reason": "source_unit_mapping_invalid"})
        return {"source_submission_ids": tuple(metadata["source_submission_ids"]),
                "member_source_ids": mapping,
                "unknown_submission_ids": tuple(row.submission_id for row in unknown)}

    @staticmethod
    def _confirmation_source_state(row: Submission) -> bool:
        if row.status is SubmissionStatus.CANCELED:
            return row.canceled_reason == "category_recovery" and not row.attempts
        if row.status in (SubmissionStatus.UNKNOWN, SubmissionStatus.NEEDS_REVIEW):
            return True
        if row.status is SubmissionStatus.FAILED:
            return True
        return False

    @classmethod
    def _listing_keys_with_members(cls, plan: ListingPlan) -> Mapping[str, Any]:
        keys = cls._listing_keys(plan)
        if plan.listing_mode is ListingMode.ONE_LISTING_WITH_VARIATIONS or plan.members[0].packaging_kind == "fixed_bundle":
            return {keys[0]: member for member in plan.members}
        return {key: member for key, member in zip(keys, plan.members)}

    def _source_plan(self, plan_id: object) -> ListingPlan:
        if not isinstance(plan_id, str) or not plan_id:
            raise InvalidArgumentError("source plan id is required", details={"field": "source_plan_id", "reason": "required"})
        plan = self._store.get_plan(plan_id)
        if not isinstance(plan, ListingPlan) or plan.channel is not Channel.PARIS:
            raise NotFoundError("the Paris source plan was not found", details={"field": "source_plan_id", "reason": "not_found"})
        return plan

    def _unit_state(self, row: Submission, listing: Any) -> tuple[bool, str | None]:
        if row.operation is not SubmissionOperation.PUBLISH:
            return False, "not_source_publish"
        if listing is None or listing.external_listing_id is not None or listing.created_from_plan_id != row.plan_id:
            return False, "listing_bound_or_mismatched"
        jobs = tuple(self._store.list_jobs_for_submission(row.submission_id))
        if any(job.status in (JobStatus.RUNNING, JobStatus.PENDING) for job in jobs):
            # Pending jobs may be canceled atomically by the store when draft is created.
            if any(job.status is JobStatus.RUNNING for job in jobs):
                return False, "job_running"
        if row.status in (SubmissionStatus.SENDING, SubmissionStatus.RECONCILING):
            return False, "submission_in_flight"
        if row.status is SubmissionStatus.SUCCEEDED:
            return False, "already_succeeded"
        if row.status in (SubmissionStatus.UNKNOWN, SubmissionStatus.NEEDS_REVIEW):
            return True, None
        if row.status in (SubmissionStatus.QUEUED, SubmissionStatus.BLOCKED):
            return True, None
        if row.status is SubmissionStatus.FAILED:
            return True, None
        return False, "status_not_recoverable"

    @staticmethod
    def _latest_by_listing(rows: Sequence[Submission]) -> dict[str, Submission]:
        result: dict[str, Submission] = {}
        for row in rows:
            if row.payload.payload_schema_version == "paris.publish.v2":
                prior = result.get(row.listing_key)
                if prior is None or (row.created_at, row.submission_id) > (prior.created_at, prior.submission_id):
                    result[row.listing_key] = row
        return result

    @staticmethod
    def _listing_keys(plan: ListingPlan) -> tuple[str, ...]:
        if plan.listing_mode is ListingMode.ONE_LISTING_WITH_VARIATIONS:
            return (f"lst-{plan.plan_id}",)
        if plan.members[0].packaging_kind == "fixed_bundle":
            return (f"lst-{plan.plan_id}-{plan.members[0].sale_key}",)
        return tuple(f"lst-{plan.plan_id}-{member.internal_sku}" for member in plan.members)

    @staticmethod
    def _selected_members(plan: ListingPlan, rows: Sequence[Submission]) -> tuple[Any, ...]:
        if plan.listing_mode is ListingMode.ONE_LISTING_WITH_VARIATIONS or plan.members[0].packaging_kind == "fixed_bundle":
            return plan.members
        skus = set()
        for row in rows:
            # Listing key is generated from plan id and SKU; match exactly against known members.
            for member in plan.members:
                if row.listing_key == f"lst-{plan.plan_id}-{member.internal_sku}":
                    skus.add(member.internal_sku)
        return tuple(member for member in plan.members if member.internal_sku in skus)

    @staticmethod
    def _plan_diff(source: ListingPlan, child: ListingPlan) -> Sequence[tuple[str, str, Any, Any]]:
        source_classification = source.content.paris_classification
        child_classification = child.content.paris_classification
        source_pricing = source.content.paris_pricing
        child_pricing = child.content.paris_pricing
        return (
            ("category_id", "类目", source.content.category_id, child.content.category_id),
            ("paris_classification.family_id", "Paris 家族类目",
             source_classification.family_id if source_classification else None,
             child_classification.family_id if child_classification else None),
            ("paris_classification.category_id", "Paris 具体类目",
             source_classification.category_id if source_classification else None,
             child_classification.category_id if child_classification else None),
            ("paris_pricing.store_price_id", "Paris 站点价格",
             source_pricing.store_price_id if source_pricing else None,
             child_pricing.store_price_id if child_pricing else None),
            ("paris_pricing.price_type_id", "Paris 价格类型",
             source_pricing.price_type_id if source_pricing else None,
             child_pricing.price_type_id if child_pricing else None),
            ("paris_pricing.additional_store_price_ids", "Paris 其他站点",
             list(source_pricing.additional_store_price_ids) if source_pricing else [],
             list(child_pricing.additional_store_price_ids) if child_pricing else []),
            ("paris_pricing.price_overrides", "Paris 站点价格覆盖",
             ({store: dict(values) for store, values in source_pricing.price_overrides.items()}
              if source_pricing else {}),
             ({store: dict(values) for store, values in child_pricing.price_overrides.items()}
              if child_pricing else {})),
            ("paris_description_attribute_id", "Paris 描述属性",
             source.content.paris_description_attribute_id,
             child.content.paris_description_attribute_id),
            ("title", "标题", source.content.title, child.content.title),
            ("description", "描述", source.content.description, child.content.description),
            ("attributes", "属性", dict(source.content.attributes), dict(child.content.attributes)),
            ("variation_attributes", "变体属性", {k: dict(v) for k, v in source.content.variation_attributes.items()},
             {k: dict(v) for k, v in child.content.variation_attributes.items()}),
            ("members", "SKU/价格/数量/媒体", [m.to_public() for m in source.members],
             [m.to_public() for m in child.members]),
            ("hero_version_refs", "主图版本", list(source.hero_version_refs), list(child.hero_version_refs)),
        )


__all__ = ["ParisPublishRecoveryService", "ParisPublishRecoveryStore"]
