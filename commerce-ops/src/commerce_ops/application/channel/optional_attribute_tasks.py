"""Durable asynchronous wrapper for optional channel attribute suggestions.

The existing suggestion service remains synchronous and authoritative. This use
case persists only task identity, binding digests and its validated public
result; provider input and media remain in memory for the lifetime of one call.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Any, Callable, Mapping, Protocol, runtime_checkable
from uuid import uuid4

from commerce_ops.application.channel.accounts import ChannelAccount
from commerce_ops.application.channel.optional_attributes import OptionalAttributeSuggestion
from commerce_ops.application.contracts import Capability, ExecutionContext
from commerce_ops.application.contracts.errors import (
    ConflictError,
    InvalidArgumentError,
    NotFoundError,
    PermissionDeniedError,
)

logger = logging.getLogger(__name__)

OPTIONAL_ATTRIBUTE_TASK_WRITE_OPERATION = "channel.optional_attribute_task"
DEFAULT_TASK_DEADLINE_SECONDS = 600
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


class OptionalAttributeTaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


@dataclass(frozen=True, slots=True)
class OptionalAttributeTask:
    task_id: str
    actor: str
    account_key: str
    request_key: str
    request_fingerprint: str
    product_key: str
    source_revision_id: str
    category_id: str
    paris_category_id: str | None
    hero_version_id: str | None
    evidence_preview_id: str | None
    evidence_binding_sha256: str
    status: OptionalAttributeTaskStatus
    owner_id: str | None
    created_at: datetime
    updated_at: datetime
    deadline_at: datetime
    finished_at: datetime | None = None
    result_json: str | None = None
    error_code: str | None = None
    version: int = 0

    def __post_init__(self) -> None:
        for name in ("task_id", "actor", "account_key", "request_key", "product_key",
                     "source_revision_id", "category_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or _TOKEN_RE.fullmatch(value) is None:
                raise InvalidArgumentError("task identity is invalid", details={"field": name, "reason": "invalid_value"})
        for name in ("paris_category_id", "hero_version_id", "evidence_preview_id", "owner_id", "error_code"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or _TOKEN_RE.fullmatch(value) is None):
                raise InvalidArgumentError("task value is invalid", details={"field": name, "reason": "invalid_value"})
        if not isinstance(self.request_fingerprint, str) or _SHA256_RE.fullmatch(self.request_fingerprint) is None:
            raise InvalidArgumentError("task fingerprint is invalid", details={"field": "request_fingerprint", "reason": "invalid_value"})
        if not isinstance(self.evidence_binding_sha256, str) or _SHA256_RE.fullmatch(self.evidence_binding_sha256) is None:
            raise InvalidArgumentError("task evidence binding is invalid", details={"field": "evidence_binding_sha256", "reason": "invalid_value"})
        if not isinstance(self.status, OptionalAttributeTaskStatus):
            raise InvalidArgumentError("task status is invalid", details={"field": "status", "reason": "invalid_value"})
        if any(not isinstance(value, datetime) or value.tzinfo is None for value in (self.created_at, self.updated_at, self.deadline_at)):
            raise InvalidArgumentError("task timestamp is invalid", details={"field": "created_at", "reason": "invalid_value"})
        if self.finished_at is not None and (not isinstance(self.finished_at, datetime) or self.finished_at.tzinfo is None):
            raise InvalidArgumentError("task timestamp is invalid", details={"field": "finished_at", "reason": "invalid_value"})
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 0:
            raise InvalidArgumentError("task version is invalid", details={"field": "version", "reason": "invalid_value"})


@runtime_checkable
class OptionalAttributeTaskRepository(Protocol):
    def create_or_get(self, task: OptionalAttributeTask, *, context: ExecutionContext,
                      write_gate: Any, operation: str) -> tuple[OptionalAttributeTask, bool]: ...
    def claim(self, task_id: str, *, owner_id: str, at: datetime, context: ExecutionContext,
              write_gate: Any, operation: str) -> OptionalAttributeTask | None: ...
    def get(self, task_id: str) -> OptionalAttributeTask | None: ...
    def complete(self, task_id: str, *, owner_id: str, at: datetime, result_json: str,
                 context: ExecutionContext, write_gate: Any, operation: str) -> bool: ...
    def fail(self, task_id: str, *, owner_id: str, at: datetime, error_code: str,
             context: ExecutionContext, write_gate: Any, operation: str) -> bool: ...


@runtime_checkable
class OptionalAttributeTaskWriteGate(Protocol):
    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None: ...

    def require_write_allowed_in_transaction(
        self, context: ExecutionContext, operation: str, connection: object,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class OptionalAttributeTaskStart:
    task: OptionalAttributeTask
    created: bool


class OptionalAttributeTaskService:
    """Idempotent start/status use cases around the synchronous suggestion service."""

    __slots__ = ("_suggestions", "_repository", "_write_gate", "_clock", "_id_factory",
                 "_owner_id", "_deadline_seconds", "_thread_factory")

    def __init__(
        self, *, suggestions: object, repository: OptionalAttributeTaskRepository,
        write_gate: OptionalAttributeTaskWriteGate, clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None, owner_id: str | None = None,
        deadline_seconds: int = DEFAULT_TASK_DEADLINE_SECONDS,
        thread_factory: Callable[..., Any] = threading.Thread,
    ) -> None:
        if not callable(getattr(suggestions, "suggest", None)):
            raise InvalidArgumentError("suggestions service is invalid", details={"field": "suggestions", "reason": "dependency_invalid"})
        if not isinstance(repository, OptionalAttributeTaskRepository):
            raise InvalidArgumentError("task repository is invalid", details={"field": "repository", "reason": "dependency_invalid"})
        if (not callable(getattr(write_gate, "require_write_allowed", None))
                or not callable(getattr(write_gate, "require_write_allowed_in_transaction", None))):
            raise InvalidArgumentError("task write gate is invalid", details={"field": "write_gate", "reason": "dependency_invalid"})
        if isinstance(deadline_seconds, bool) or not isinstance(deadline_seconds, int) or deadline_seconds < 1:
            raise InvalidArgumentError("task deadline is invalid", details={"field": "deadline_seconds", "reason": "invalid_value"})
        self._suggestions = suggestions
        self._repository = repository
        self._write_gate = write_gate
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._id_factory = id_factory or (lambda: f"aat-{uuid4().hex}")
        self._owner_id = owner_id or uuid4().hex
        self._deadline_seconds = deadline_seconds
        self._thread_factory = thread_factory

    def start(
        self, account: ChannelAccount, context: ExecutionContext, *, request_key: object,
        product_key: object, source_revision_id: object, category_id: object,
        paris_category_id: object = None, hero_version_id: object = None,
        description: object = None, evidence_preview_id: object = None,
        approved_evidence_ids: object = (), locked_attributes: object = (),
        locked_variant_attributes: object = None,
    ) -> OptionalAttributeTaskStart:
        _require_context(context)
        if not isinstance(account, ChannelAccount):
            raise InvalidArgumentError("account is invalid", details={"field": "account", "reason": "invalid_type"})
        key = _token(request_key, "request_key")
        args = {
            "product_key": product_key, "source_revision_id": source_revision_id,
            "category_id": category_id, "paris_category_id": paris_category_id,
            "hero_version_id": hero_version_id, "description": description,
            "evidence_preview_id": evidence_preview_id,
            "approved_evidence_ids": approved_evidence_ids,
            "locked_attributes": locked_attributes,
            "locked_variant_attributes": locked_variant_attributes,
        }
        canonical = _canonical_request(account.channel_account_key, args)
        fingerprint = _digest(canonical)
        evidence_binding = _digest({
            "evidence_preview_id": evidence_preview_id,
            "approved_evidence_ids": approved_evidence_ids,
            "locked_attributes": locked_attributes,
            "locked_variant_attributes": locked_variant_attributes,
        })
        at = _now(self._clock)
        task = OptionalAttributeTask(
            task_id=_token(self._id_factory(), "task_id"), actor=context.actor,
            account_key=account.channel_account_key, request_key=key,
            request_fingerprint=fingerprint, product_key=_token(product_key, "product_key"),
            source_revision_id=_token(source_revision_id, "source_revision_id"),
            category_id=_token(category_id, "category_id"),
            paris_category_id=_optional_token(paris_category_id, "paris_category_id"),
            hero_version_id=_optional_token(hero_version_id, "hero_version_id"),
            evidence_preview_id=_optional_token(evidence_preview_id, "evidence_preview_id"),
            evidence_binding_sha256=evidence_binding, status=OptionalAttributeTaskStatus.PENDING,
            owner_id=None, created_at=at, updated_at=at,
            deadline_at=at + timedelta(seconds=self._deadline_seconds),
        )
        self._write_gate.require_write_allowed(context, OPTIONAL_ATTRIBUTE_TASK_WRITE_OPERATION)
        stored, created = self._repository.create_or_get(
            task, context=context, write_gate=self._write_gate,
            operation=OPTIONAL_ATTRIBUTE_TASK_WRITE_OPERATION,
        )
        if stored.request_fingerprint != fingerprint:
            raise ConflictError("request key is already bound to a different attribute task", details={"reason": "idempotency_conflict"})
        if not created:
            return OptionalAttributeTaskStart(task=_project_expired(stored, at), created=False)

        self._write_gate.require_write_allowed(context, OPTIONAL_ATTRIBUTE_TASK_WRITE_OPERATION)
        claimed = self._repository.claim(
            stored.task_id, owner_id=self._owner_id, at=_now(self._clock),
            context=context, write_gate=self._write_gate,
            operation=OPTIONAL_ATTRIBUTE_TASK_WRITE_OPERATION,
        )
        if claimed is None:
            current = self._repository.get(stored.task_id)
            return OptionalAttributeTaskStart(task=_project_expired(current or stored, _now(self._clock)), created=True)
        try:
            thread = self._thread_factory(
                target=self._run, args=(claimed.task_id, account, context, args),
                name="channel-optional-attribute-task", daemon=True,
            )
            thread.start()
        except Exception:
            self._finish_failure(context, claimed.task_id, "task_dispatch_failed")
        return OptionalAttributeTaskStart(task=claimed, created=True)

    def get(self, task_id: object, account: ChannelAccount, context: ExecutionContext) -> OptionalAttributeTask:
        _require_context(context)
        if not isinstance(account, ChannelAccount):
            raise InvalidArgumentError("account is invalid", details={"field": "account", "reason": "invalid_type"})
        clean_id = _token(task_id, "task_id")
        task = self._repository.get(clean_id)
        if task is None or task.actor != context.actor or task.account_key != account.channel_account_key:
            raise NotFoundError("attribute task was not found", details={"reason": "not_found"})
        return _project_expired(task, _now(self._clock))

    def _run(
        self, task_id: str, account: ChannelAccount, context: ExecutionContext,
        args: Mapping[str, object],
    ) -> None:
        claimed = self._repository.get(task_id)
        if (claimed is None or claimed.status is not OptionalAttributeTaskStatus.RUNNING
                or claimed.owner_id != self._owner_id):
            return
        if _now(self._clock) >= claimed.deadline_at:
            return
        try:
            result = self._suggestions.suggest(account, context, **dict(args))
            if not isinstance(result, OptionalAttributeSuggestion):
                self._finish_failure(context, task_id, "invalid_suggestion_result")
                return
            finished_at = _now(self._clock)
            if finished_at >= claimed.deadline_at:
                return
            result_json = json.dumps(result.to_public(), ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False)
            self._repository.complete(
                task_id, owner_id=self._owner_id, at=finished_at, result_json=result_json,
                context=context, write_gate=self._write_gate,
                operation=OPTIONAL_ATTRIBUTE_TASK_WRITE_OPERATION,
            )
        except PermissionDeniedError:
            # Maintenance mode changed while the provider was running. Keep the
            # running claim; GET will expose interrupted after its bounded deadline.
            return
        except Exception as exc:  # noqa: BLE001 - public task errors are fixed tokens only
            error_code = _safe_error_code(exc)
            self._finish_failure(context, task_id, error_code)

    def _finish_failure(self, context: ExecutionContext, task_id: str, error_code: str) -> None:
        try:
            self._repository.fail(
                task_id, owner_id=self._owner_id, at=_now(self._clock), error_code=error_code,
                context=context, write_gate=self._write_gate,
                operation=OPTIONAL_ATTRIBUTE_TASK_WRITE_OPERATION,
            )
        except Exception:  # noqa: BLE001 - retain running claim; deadline GET is safe recovery
            logger.warning("optional attribute task terminal update was not persisted")


def task_to_public(task: OptionalAttributeTask) -> dict[str, Any]:
    result: dict[str, Any] = {
        "task_id": task.task_id,
        "status": task.status.value,
        "created_at": _iso(task.created_at),
        "updated_at": _iso(task.updated_at),
        "deadline_at": _iso(task.deadline_at),
        "source_revision_id": task.source_revision_id,
        "hero_version_id": task.hero_version_id,
    }
    if task.status is OptionalAttributeTaskStatus.SUCCEEDED and task.result_json is not None:
        try:
            value = json.loads(task.result_json)
        except (ValueError, TypeError):
            result["status"] = OptionalAttributeTaskStatus.FAILED.value
            result["error"] = {"code": "result_unavailable", "reason": "invalid_result"}
        else:
            if isinstance(value, dict):
                result["result"] = value
            else:
                result["status"] = OptionalAttributeTaskStatus.FAILED.value
                result["error"] = {"code": "result_unavailable", "reason": "invalid_result"}
    if task.status is OptionalAttributeTaskStatus.FAILED:
        result["error"] = {"code": task.error_code or "task_failed", "reason": "provider_or_validation_failure"}
    elif task.status is OptionalAttributeTaskStatus.INTERRUPTED:
        result["error"] = {"code": "task_interrupted", "reason": "deadline_expired_without_completion"}
    return result


def _project_expired(task: OptionalAttributeTask, at: datetime) -> OptionalAttributeTask:
    """Expose bounded deadline recovery without mutating durable task state."""
    if task.status in (OptionalAttributeTaskStatus.PENDING, OptionalAttributeTaskStatus.RUNNING) and at >= task.deadline_at:
        return replace(task, status=OptionalAttributeTaskStatus.INTERRUPTED,
                       updated_at=task.deadline_at, finished_at=task.deadline_at,
                       error_code="task_interrupted")
    return task


def _require_context(context: ExecutionContext) -> None:
    if not isinstance(context, ExecutionContext):
        raise InvalidArgumentError("context is invalid", details={"field": "context", "reason": "invalid_type"})
    missing = [cap for cap in (Capability.READ, Capability.AI_INVOKE) if not context.has_capability(cap)]
    if missing:
        raise PermissionDeniedError("attribute task capability is required", details={"reason": "capability_required", "capability": missing[0].value})


def _token(value: object, field: str) -> str:
    if not isinstance(value, str) or _TOKEN_RE.fullmatch(value) is None:
        raise InvalidArgumentError("task identity is invalid", details={"field": field, "reason": "invalid_value"})
    return value


def _optional_token(value: object, field: str) -> str | None:
    return None if value is None or value == "" else _token(value, field)


def _canonical_request(account_key: str, args: Mapping[str, object]) -> dict[str, Any]:
    try:
        return json.loads(json.dumps({"account_key": account_key, "args": args}, sort_keys=True,
                                     ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise InvalidArgumentError("attribute task request is invalid", details={"field": "request", "reason": "invalid_value"}) from exc


def _digest(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _now(clock: Callable[[], datetime]) -> datetime:
    value = clock()
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise InvalidArgumentError("task clock must return a timezone-aware datetime", details={"field": "clock", "reason": "invalid_value"})
    return value.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_error_code(exc: Exception) -> str:
    details = getattr(exc, "details", None)
    reason = details.get("reason") if isinstance(details, Mapping) else None
    if isinstance(reason, str) and _TOKEN_RE.fullmatch(reason) is not None:
        return reason[:64]
    return "task_failed"


__all__ = [
    "DEFAULT_TASK_DEADLINE_SECONDS",
    "OPTIONAL_ATTRIBUTE_TASK_WRITE_OPERATION",
    "OptionalAttributeTask",
    "OptionalAttributeTaskRepository",
    "OptionalAttributeTaskService",
    "OptionalAttributeTaskStart",
    "OptionalAttributeTaskStatus",
    "task_to_public",
]
