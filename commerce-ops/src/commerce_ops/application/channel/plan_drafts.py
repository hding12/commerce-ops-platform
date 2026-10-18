"""Service contract for resumable, incomplete channel publishing work drafts.

These records are editor recovery state only. They never participate in listing
plan validation or publishing until the existing complete-plan command succeeds.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Protocol
from uuid import uuid4

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)

_OPERATION = "channel.write"
_MAX_SNAPSHOT_BYTES = 128_000
_TOP_LEVEL = frozenset({
    "version", "accountKey", "productKey", "packagingId", "packagingVersion",
    "revisionId", "category", "parisClassification", "selected", "modeValue",
    "categoryAttributes", "attributeSources", "variationAttributes",
    "variationAttributeSources", "variationDims", "heroRef",
    "parisDescriptionAttributeId", "parisPricing", "reviewRequiredAttributes",
    "reviewRequiredVariantAttributes", "title", "description",
    "listingCopySuggestion", "step", "modelCleared", "aiTaskIds",
})
_DANGEROUS_KEYS = frozenset({
    "access_token", "refresh_token", "client_secret", "password", "credential",
    "authorization", "cookie", "session", "api_key", "private_key",
})
_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")


class ChannelPlanDraftStore(Protocol):
    def create(self, *, draft_id: str, actor: str, account_key: str, product_key: str,
               snapshot: Mapping[str, Any], idempotency_key: str,
               request_fingerprint: str, at: datetime, event: AuditEvent,
               context: ExecutionContext, write_gate: object) -> dict[str, Any]: ...

    def get(self, draft_id: str) -> dict[str, Any] | None: ...

    def save(self, *, draft_id: str, actor: str, expected_version: int,
             snapshot: Mapping[str, Any], idempotency_key: str,
             request_fingerprint: str, at: datetime, event: AuditEvent,
             context: ExecutionContext, write_gate: object) -> dict[str, Any]: ...

    def link_plan(self, *, draft_id: str, actor: str, expected_version: int,
                  plan_id: str, idempotency_key: str,
                  request_fingerprint: str, at: datetime, event: AuditEvent,
                  context: ExecutionContext, write_gate: object) -> dict[str, Any]: ...


class MaintenanceWriteGate(Protocol):
    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None: ...
    def require_write_allowed_in_transaction(self, context: ExecutionContext, operation: str, conn: object) -> None: ...


def _canonical(value: Mapping[str, Any]) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise InvalidArgumentError("draft snapshot must be JSON data", details={"field": "snapshot", "reason": "invalid_json"}) from exc


def _validate_snapshot(value: object, account_key: str, product_key: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) - _TOP_LEVEL:
        raise InvalidArgumentError("draft snapshot has an invalid shape", details={"field": "snapshot", "reason": "invalid_shape"})
    if value.get("accountKey") != account_key or value.get("productKey") != product_key:
        raise InvalidArgumentError("draft target does not match its snapshot", details={"field": "snapshot", "reason": "target_mismatch"})
    step = value.get("step", 1)
    if isinstance(step, bool) or not isinstance(step, int) or not 1 <= step <= 4:
        raise InvalidArgumentError("draft step is invalid", details={"field": "step", "reason": "invalid_value"})
    snapshot = dict(value)
    snapshot["step"] = step
    encoded = _canonical(snapshot)
    if len(encoded.encode("utf-8")) > _MAX_SNAPSHOT_BYTES:
        raise InvalidArgumentError("draft snapshot is too large", details={"field": "snapshot", "reason": "too_large"})

    def inspect(node: object) -> None:
        if isinstance(node, dict):
            for key, item in node.items():
                if isinstance(key, str) and key.lower() in _DANGEROUS_KEYS:
                    raise InvalidArgumentError("draft snapshot contains a forbidden field", details={"field": "snapshot", "reason": "forbidden_field"})
                inspect(item)
        elif isinstance(node, list):
            for item in node:
                inspect(item)
        elif not (node is None or isinstance(node, (str, int, float, bool))):
            raise InvalidArgumentError("draft snapshot contains an invalid value", details={"field": "snapshot", "reason": "invalid_value"})
    inspect(snapshot)
    task_ids = snapshot.get("aiTaskIds", {})
    if not isinstance(task_ids, Mapping) or set(task_ids) - {"optional_attributes", "listing_copy"}:
        raise InvalidArgumentError("draft AI task references are invalid", details={"field": "aiTaskIds", "reason": "invalid_shape"})
    if any(not isinstance(task_id, str) or not _TOKEN_RE.fullmatch(task_id) for task_id in task_ids.values()):
        raise InvalidArgumentError("draft AI task references are invalid", details={"field": "aiTaskIds", "reason": "invalid_value"})
    return snapshot


def _context(context: object, capability: Capability) -> ExecutionContext:
    if not isinstance(context, ExecutionContext):
        raise InvalidArgumentError("a valid execution context is required", details={"field": "context", "reason": "invalid_type"})
    if not context.has_capability(Capability.READ):
        raise PermissionDeniedError("the caller lacks the required capability", details={"reason": "read_required"})
    if not context.has_capability(capability):
        raise PermissionDeniedError("the caller lacks the required capability", details={"reason": "capability_required"})
    return context


class ChannelPlanDraftService:
    """CAS-protected server draft persistence; no listing or channel operation occurs here."""

    def __init__(self, store: ChannelPlanDraftStore, write_gate: MaintenanceWriteGate, *,
                 query: object | None = None, current_revision: object | None = None,
                 clock: object | None = None):
        if not callable(getattr(store, "create", None)) or not callable(getattr(store, "save", None)):
            raise TypeError("a channel plan draft store is required")
        if (not callable(getattr(write_gate, "require_write_allowed", None))
                or not callable(getattr(write_gate, "require_write_allowed_in_transaction", None))):
            raise TypeError("a maintenance write gate is required")
        self._store = store
        self._write_gate = write_gate
        self._query = query
        self._current_revision = current_revision
        self._clock = clock

    def create(self, context: object, *, account_key: object, product_key: object,
               snapshot: object) -> dict[str, Any]:
        ctx = _context(context, Capability.PRODUCT_WRITE)
        self._write_gate.require_write_allowed(ctx, _OPERATION)
        account = self._token(account_key, "account_key")
        product = self._token(product_key, "product_key")
        key = self._idempotency(ctx)
        body = _validate_snapshot(snapshot, account, product)
        self._validate_target(ctx, account, product, body)
        fingerprint = hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()
        draft_id = "pdr-" + hashlib.sha256(f"{ctx.actor}\0{key}".encode()).hexdigest()[:32]
        event = self._event(ctx, "channel.plan_draft.create", draft_id, 0, self._now())
        return self._store.create(draft_id=draft_id, actor=ctx.actor, account_key=account,
                                  product_key=product, snapshot=body, idempotency_key=key,
                                  request_fingerprint=fingerprint, at=self._now(), event=event,
                                  context=ctx, write_gate=self._write_gate)

    def get(self, context: object, draft_id: object) -> dict[str, Any]:
        ctx = _context(context, Capability.READ)
        row = self._require_draft(draft_id)
        if row["owner"] != ctx.actor and not ctx.has_capability(Capability.ADMIN):
            raise NotFoundError("the publishing draft was not found", details={"reason": "not_found"})
        if self._query is not None:
            self._query.get_account(ctx, row["account_key"])
        return row

    def save(self, context: object, draft_id: object, *, expected_version: object,
             snapshot: object) -> dict[str, Any]:
        ctx = _context(context, Capability.PRODUCT_WRITE)
        self._write_gate.require_write_allowed(ctx, _OPERATION)
        row = self._owned_draft(ctx, draft_id)
        if row["status"] == "frozen":
            raise InvalidStateError("the publishing draft is read-only", details={"reason": "draft_frozen"})
        if row["status"] == "linked":
            plan = self._query.get_plan(ctx, row["plan_id"]) if self._query is not None else None
            if plan is None or getattr(getattr(plan, "status", None), "value", getattr(plan, "status", None)) != "draft":
                raise InvalidStateError("the publishing draft is read-only", details={"reason": "draft_frozen"})
        version = self._version(expected_version)
        body = _validate_snapshot(snapshot, row["account_key"], row["product_key"])
        self._validate_target(ctx, row["account_key"], row["product_key"], body)
        key = self._idempotency(ctx)
        fingerprint = hashlib.sha256(f"save\0{row['draft_id']}\0{version}\0{_canonical(body)}".encode()).hexdigest()
        event = self._event(ctx, "channel.plan_draft.save", row["draft_id"], version + 1, self._now())
        return self._store.save(draft_id=row["draft_id"], actor=ctx.actor, expected_version=version,
                                snapshot=body, idempotency_key=key,
                                request_fingerprint=fingerprint, at=self._now(), event=event,
                                context=ctx, write_gate=self._write_gate)

    def link_plan(self, context: object, draft_id: object, *, expected_version: object,
                  plan_id: object) -> dict[str, Any]:
        ctx = _context(context, Capability.PRODUCT_WRITE)
        self._write_gate.require_write_allowed(ctx, _OPERATION)
        row = self._owned_draft(ctx, draft_id)
        version = self._version(expected_version)
        plan = self._token(plan_id, "plan_id")
        if self._query is None:
            raise InvalidStateError("the listing plan could not be verified", details={"reason": "plan_query_unavailable"})
        actual_plan = self._query.get_plan(ctx, plan)
        status = getattr(getattr(actual_plan, "status", None), "value", getattr(actual_plan, "status", None))
        if (actual_plan.plan_id != plan or actual_plan.channel_account_key != row["account_key"]
                or actual_plan.product_key != row["product_key"] or actual_plan.created_by != row["owner"]
                or status != "draft"):
            raise InvalidStateError("the listing plan does not match the work draft", details={"reason": "plan_target_mismatch"})
        key = self._idempotency(ctx)
        fingerprint = hashlib.sha256(f"link\0{row['draft_id']}\0{version}\0{plan}".encode()).hexdigest()
        event = self._event(ctx, "channel.plan_draft.link", row["draft_id"], version + 1, self._now())
        return self._store.link_plan(draft_id=row["draft_id"], actor=ctx.actor,
                                     expected_version=version, plan_id=plan,
                                     idempotency_key=key, request_fingerprint=fingerprint, at=self._now(), event=event,
                                     context=ctx, write_gate=self._write_gate)

    def _validate_target(self, ctx: ExecutionContext, account: str, product: str, snapshot: Mapping[str, Any]) -> None:
        if self._query is not None:
            self._query.get_account(ctx, account)
        if callable(self._current_revision):
            revision = self._current_revision(product)
            if not isinstance(revision, str) or not revision:
                raise NotFoundError("the product was not found", details={"reason": "not_found"})
            snapshot_revision = snapshot.get("revisionId")
            if snapshot_revision is not None and snapshot_revision != revision:
                raise ConflictError("the product revision changed", details={"reason": "revision_mismatch"})

    def _owned_draft(self, ctx: ExecutionContext, draft_id: object) -> dict[str, Any]:
        row = self._require_draft(draft_id)
        if row["owner"] != ctx.actor:
            raise NotFoundError("the publishing draft was not found", details={"reason": "not_found"})
        return row

    def _require_draft(self, draft_id: object) -> dict[str, Any]:
        token = self._token(draft_id, "draft_id")
        row = self._store.get(token)
        if row is None:
            raise NotFoundError("the publishing draft was not found", details={"reason": "not_found"})
        return row

    def _now(self) -> datetime:
        now = self._clock.now() if callable(getattr(self._clock, "now", None)) else datetime.now(timezone.utc)
        if now.tzinfo is None or now.utcoffset() is None:
            raise InvalidStateError("draft clock must return an aware timestamp", details={"reason": "invalid_clock"})
        return now.astimezone(timezone.utc)

    @staticmethod
    def _token(value: object, field: str) -> str:
        if not isinstance(value, str) or not _TOKEN_RE.fullmatch(value):
            raise InvalidArgumentError("draft identity is invalid", details={"field": field, "reason": "invalid_token"})
        return value

    @staticmethod
    def _version(value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise InvalidArgumentError("draft version is invalid", details={"field": "expected_version", "reason": "invalid_version"})
        return value

    @staticmethod
    def _idempotency(ctx: ExecutionContext) -> str:
        if not ctx.idempotency_key:
            raise InvalidArgumentError("Idempotency-Key is required", details={"field": "idempotency_key", "reason": "missing_idempotency_key"})
        return ctx.idempotency_key

    @staticmethod
    def _event(ctx: ExecutionContext, action: str, draft_id: str, version: int, at: datetime) -> AuditEvent:
        key = ctx.idempotency_key or draft_id
        return AuditEvent.from_context(ctx, event_id="audit-plan-draft-" + hashlib.sha256(f"{action}\0{ctx.actor}\0{key}".encode()).hexdigest()[:40],
            action=action, object_type="channel.plan_draft", object_id=draft_id,
            result=AuditResult.SUCCESS, change_summary={"version": version}, occurred_at=at)

