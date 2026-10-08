"""Admin-only Ads account grant management Application service."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from typing import Any, Callable, Protocol

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.contracts.errors import InvalidArgumentError
from commerce_ops.application.contracts.dto import utc_now

from .permissions import require_ads_access


class AdsAccessStore(Protocol):
    def can_access(self, actor: str, channel_account_key: str) -> bool: ...
    def change_grant(self, *, context: ExecutionContext, username: str, channel_account_key: str,
                     active: bool, expected_revision: int, idempotency_key: str,
                     fingerprint: str, event: AuditEvent, occurred_at: datetime,
                     write_gate: object) -> dict[str, Any]: ...
    def list_grants(self, channel_account_key: str | None = None) -> list[dict[str, Any]]: ...


class AdsAccessService:
    """管理账号级 Ads read grants；权限判断和写门禁均在 Application 层。"""

    __slots__ = ("_store", "_write_gate", "_clock", "_event_id_factory")

    def __init__(self, *, store: AdsAccessStore, write_gate: object,
                 clock: Callable[[], datetime] = utc_now,
                 event_id_factory: Callable[[], str] = lambda: str(uuid.uuid4())) -> None:
        if not callable(getattr(store, "change_grant", None)) or not callable(getattr(store, "list_grants", None)):
            raise InvalidArgumentError("Ads access store is invalid", details={"reason": "dependency_invalid"})
        if not callable(getattr(write_gate, "require_write_allowed", None)):
            raise InvalidArgumentError("Ads access write gate is invalid", details={"reason": "dependency_invalid"})
        if not callable(clock) or not callable(event_id_factory):
            raise InvalidArgumentError("Ads access factories are invalid", details={"reason": "dependency_invalid"})
        self._store, self._write_gate, self._clock, self._event_id_factory = store, write_gate, clock, event_id_factory

    def grant(self, context: ExecutionContext, username: str, channel_account_key: str, *,
              expected_revision: int, idempotency_key: str) -> dict[str, Any]:
        return self._change(context, username, channel_account_key, active=True,
                            expected_revision=expected_revision, idempotency_key=idempotency_key)

    def revoke(self, context: ExecutionContext, username: str, channel_account_key: str, *,
               expected_revision: int, idempotency_key: str) -> dict[str, Any]:
        return self._change(context, username, channel_account_key, active=False,
                            expected_revision=expected_revision, idempotency_key=idempotency_key)

    def list_grants(self, context: ExecutionContext, channel_account_key: str | None = None) -> list[dict[str, Any]]:
        if channel_account_key is not None:
            require_ads_access(context, channel_account_key, grants=self._store, action="manage_access")
        else:
            # Access management is Admin-only; use a valid sentinel key only for the pure role/source guard.
            require_ads_access(context, "ads-access-list", grants=self._store, action="manage_access")
        return self._store.list_grants(channel_account_key)

    def _change(self, context: ExecutionContext, username: str, channel_account_key: str, *, active: bool,
                expected_revision: int, idempotency_key: str) -> dict[str, Any]:
        require_ads_access(context, channel_account_key, grants=self._store, action="manage_access")
        self._write_gate.require_write_allowed(context, "ads.access.manage")
        if not isinstance(username, str) or not username.strip():
            raise InvalidArgumentError("username is required", details={"field": "username", "reason": "empty"})
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 0:
            raise InvalidArgumentError("expected_revision must be a non-negative integer", details={"field": "expected_revision", "reason": "invalid_value"})
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise InvalidArgumentError("idempotency_key is required", details={"field": "idempotency_key", "reason": "empty"})
        now = self._clock()
        request = {"active": active, "channel_account_key": channel_account_key, "expected_revision": expected_revision,
                   "username": username.strip()}
        fingerprint = hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        event = AuditEvent.from_context(
            context, event_id=self._event_id_factory(), action="ads.access.grant" if active else "ads.access.revoke",
            object_type="ads.account.grant", object_id=f"{username.strip()}:{channel_account_key}",
            result=AuditResult.SUCCESS, change_summary={"active": active, "revision": expected_revision + 1},
            occurred_at=now,
        )
        return self._store.change_grant(
            context=context, username=username.strip(), channel_account_key=channel_account_key,
            active=active, expected_revision=expected_revision, idempotency_key=idempotency_key.strip(),
            fingerprint=fingerprint, event=event, occurred_at=now, write_gate=self._write_gate,
        )


__all__ = ["AdsAccessService", "AdsAccessStore"]
