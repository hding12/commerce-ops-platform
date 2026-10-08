"""Admin-only, fail-closed workflow for replacing externally forbidden listings.

This service owns the business checks and the confirmation fingerprint. The store
owns the single SQLite transaction that creates all delete Submissions/Jobs and
appends the corresponding audit event.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from typing import Any, Mapping, Protocol, Sequence

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
    Source,
)

from .services import CHANNEL_WRITE_OPERATION


class _ReplacementStore(Protocol):
    def preview_replacement_state(self, plan_id: str, listing_keys: tuple[str, ...]) -> Mapping[str, Any]: ...
    def get_replacement_replay(self, *, plan_id: str, listing_keys: tuple[str, ...],
                              fingerprint: str, audit_event_id: str) -> Mapping[str, Any] | None: ...
    def prepare_replacement(self, *, plan_id: str, listing_keys: tuple[str, ...],
                            fingerprint: str, actor: str, reason: str,
                            audit_event: AuditEvent) -> Mapping[str, Any]: ...


class ChannelReplacementService:
    """Admin CLI workflow for a tightly scoped set of deleted-listing replacements."""

    __slots__ = ("_store", "_write_gate", "_audit_repository", "_write_lock", "_authorized_targets")

    def __init__(self, *, store: _ReplacementStore, write_gate: object,
                 audit_repository: object, write_lock: object | None = None,
                 authorized_targets: Sequence[tuple[str, str]] = ()) -> None:
        if not callable(getattr(store, "preview_replacement_state", None)) or not callable(
            getattr(store, "prepare_replacement", None)
        ):
            raise TypeError("replacement service requires a conforming store")
        if not callable(getattr(write_gate, "require_write_allowed", None)):
            raise TypeError("replacement service requires a write gate")
        if not callable(getattr(audit_repository, "append", None)):
            raise TypeError("replacement service requires an audit repository")
        self._store = store
        self._write_gate = write_gate
        self._audit_repository = audit_repository
        self._write_lock = write_lock
        if isinstance(authorized_targets, (str, bytes, bytearray)) or not isinstance(
            authorized_targets, Sequence
        ):
            raise TypeError("authorized_targets must be a sequence")
        targets = tuple(authorized_targets)
        if len(targets) > 10 or any(
            not isinstance(pair, tuple) or len(pair) != 2
            or any(not isinstance(value, str) or not value.strip() or "*" in value for value in pair)
            for pair in targets
        ) or len(set(targets)) != len(targets):
            raise ValueError("authorized_targets must contain at most ten exact pairs")
        self._authorized_targets = frozenset((a.strip(), b.strip()) for a, b in targets)

    @staticmethod
    def _require_admin_cli(ctx: object) -> ExecutionContext:
        if not isinstance(ctx, ExecutionContext):
            raise InvalidArgumentError("context must be an ExecutionContext",
                                       details={"field": "context", "reason": "invalid_type"})
        if ctx.source is not Source.CLI:
            raise PermissionDeniedError("replacement is available only from the Admin CLI",
                                        details={"field": "source", "reason": "admin_cli_required"})
        if Capability.ADMIN not in ctx.capabilities:
            raise PermissionDeniedError("actor lacks the admin capability",
                                        details={"field": "capability", "reason": "admin_required"})
        return ctx

    @staticmethod
    def _normalize_keys(value: object) -> tuple[str, ...]:
        if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
            raise InvalidArgumentError("previous_listing_keys must be a sequence",
                                       details={"field": "previous_listing_keys", "reason": "invalid_type"})
        keys = tuple(value)
        if not keys or any(not isinstance(key, str) or not key.strip() for key in keys):
            raise InvalidArgumentError("previous_listing_keys must be non-empty",
                                       details={"field": "previous_listing_keys", "reason": "invalid_value"})
        keys = tuple(key.strip() for key in keys)
        if len(set(keys)) != len(keys):
            raise InvalidArgumentError("previous_listing_keys must be unique",
                                       details={"field": "previous_listing_keys", "reason": "duplicate"})
        return keys

    @staticmethod
    def _fingerprint(plan_id: str, keys: tuple[str, ...], state: Mapping[str, Any]) -> str:
        data = json.dumps({"plan_id": plan_id, "previous_listing_keys": keys,
                           "state": state}, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), default=str).encode("utf-8")
        return hashlib.sha256(data).hexdigest()

    def _snapshot(self, plan_id: str, keys: tuple[str, ...]) -> Mapping[str, Any]:
        state = self._store.preview_replacement_state(plan_id, keys)
        if not isinstance(state, Mapping):
            raise InvalidStateError("replacement store returned an invalid state",
                                    details={"field": "store", "reason": "store_invalid"})
        return state

    @staticmethod
    def _state_targets(value: object, *, expected_count: int) -> frozenset[tuple[str, str]] | None:
        if (isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence)
                or not value or len(value) > 10 or len(value) != expected_count):
            return None
        targets: list[tuple[str, str]] = []
        for pair in value:
            if (isinstance(pair, (str, bytes, bytearray)) or not isinstance(pair, Sequence)
                    or len(pair) != 2):
                return None
            account, external_id = pair
            if (not isinstance(account, str) or not account.strip() or "*" in account
                    or not isinstance(external_id, str) or not external_id.strip()
                    or "*" in external_id):
                return None
            targets.append((account.strip(), external_id.strip()))
        if len(set(targets)) != len(targets):
            return None
        return frozenset(targets)

    def preview_replacement(self, ctx: object, *, plan_id: str,
                            previous_listing_keys: Sequence[str]) -> dict[str, Any]:
        self._require_admin_cli(ctx)
        keys = self._normalize_keys(previous_listing_keys)
        if not isinstance(plan_id, str) or not plan_id.strip():
            raise InvalidArgumentError("plan_id must be non-empty",
                                       details={"field": "plan_id", "reason": "invalid_value"})
        plan_id = plan_id.strip()
        state = self._snapshot(plan_id, keys)
        quantities = state.get("sku_quantities")
        if not isinstance(quantities, Mapping):
            raise InvalidStateError("replacement state is incomplete",
                                    details={"field": "sku_quantities", "reason": "store_invalid"})
        return {"fingerprint": self._fingerprint(plan_id, keys, state),
                "plan_id": plan_id, "previous_listing_keys": list(keys),
                "sku_quantities": dict(quantities),
                "warnings": list(state.get("warnings", ())) }

    def prepare_replacement(self, ctx: object, *, plan_id: str,
                            previous_listing_keys: Sequence[str],
                            expected_fingerprint: str, reason: str) -> dict[str, Any]:
        context = self._require_admin_cli(ctx)
        keys = self._normalize_keys(previous_listing_keys)
        if not isinstance(plan_id, str) or not plan_id.strip():
            raise InvalidArgumentError("plan_id must be non-empty",
                                       details={"field": "plan_id", "reason": "invalid_value"})
        if not isinstance(expected_fingerprint, str) or len(expected_fingerprint) != 64:
            raise InvalidArgumentError("expected_fingerprint is invalid",
                                       details={"field": "expected_fingerprint", "reason": "invalid_value"})
        if not isinstance(reason, str) or not reason.strip():
            raise InvalidArgumentError("reason must be non-empty",
                                       details={"field": "reason", "reason": "invalid_value"})
        plan_id = plan_id.strip()
        reason = reason.strip()
        self._write_gate.require_write_allowed(context, CHANNEL_WRITE_OPERATION)
        lock = self._write_lock if self._write_lock is not None else nullcontext()
        with lock:
            audit_event_id = "channel-replacement:" + hashlib.sha256(
                f"{context.actor}\n{expected_fingerprint}\n{reason}".encode("utf-8")
            ).hexdigest()
            replay_reader = getattr(self._store, "get_replacement_replay", None)
            replay = replay_reader(
                plan_id=plan_id, listing_keys=keys, fingerprint=expected_fingerprint,
                audit_event_id=audit_event_id,
            ) if callable(replay_reader) else None
            if isinstance(replay, Mapping):
                requested_targets = self._state_targets(
                    replay.get("authorized_targets"), expected_count=len(keys)
                )
                if not self._authorized_targets or requested_targets != self._authorized_targets:
                    raise PermissionDeniedError("replacement targets are not explicitly authorized",
                                                details={"field": "previous_listing_keys", "reason": "target_not_authorized"})
                return {key: value for key, value in replay.items() if key != "authorized_targets"}
            state = self._snapshot(plan_id, keys)
            requested_targets = self._state_targets(
                state.get("authorized_targets"), expected_count=len(keys)
            )
            if not self._authorized_targets or requested_targets != self._authorized_targets:
                raise PermissionDeniedError("replacement targets are not explicitly authorized",
                                            details={"field": "previous_listing_keys", "reason": "target_not_authorized"})
            actual = self._fingerprint(plan_id, keys, state)
            if actual != expected_fingerprint:
                raise ConflictError("replacement preview has changed",
                                    details={"field": "fingerprint", "reason": "content_drift"})
            event = AuditEvent.from_context(
                context, event_id=audit_event_id,
                action="channel.replacement.prepare", object_type="channel.replacement",
                object_id=plan_id, result=AuditResult.SUCCESS,
                change_summary={"previous_listing_keys": list(keys),
                                "sku_quantities": dict(state["sku_quantities"])},
                reason=reason,
            )
            result = self._store.prepare_replacement(
                plan_id=plan_id, listing_keys=keys, fingerprint=actual,
                actor=context.actor, reason=reason, audit_event=event,
            )
            if not isinstance(result, Mapping):
                raise InvalidStateError("replacement store returned an invalid result",
                                        details={"field": "store", "reason": "store_invalid"})
            return dict(result)
