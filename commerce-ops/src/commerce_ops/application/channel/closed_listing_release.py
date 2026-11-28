"""Admin preview/confirm service for releasing a locally confirmed closed ML listing."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import (
    Capability, ExecutionContext, InvalidArgumentError, InvalidStateError,
    PermissionDeniedError, ConflictError,
)


class ClosedListingReleaseService:
    """Release only the confirmed allocation backed by one closed, zero-sale listing."""

    __slots__ = ("_query", "_gateway", "_store", "_write_gate", "_write_lock", "_now")

    def __init__(self, *, query: object, gateway: object, store: object, write_gate: object,
                 write_lock: object | None = None, now: object | None = None) -> None:
        for dep, methods in ((query, ("get_account",)), (gateway, ("inspect",)),
                             (store, ("get_listing", "inspect_closed_listing_release", "confirm_closed_listing_release", "get_closed_listing_release_receipt")),
                             (write_gate, ("require_write_allowed_in_transaction",))):
            if any(not callable(getattr(dep, method, None)) for method in methods):
                raise InvalidArgumentError("closed listing release dependency is invalid", details={"reason": "dependency_invalid"})
        self._query, self._gateway, self._store = query, gateway, store
        self._write_gate, self._write_lock = write_gate, write_lock
        self._now = now or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def _admin(context: object) -> ExecutionContext:
        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.ADMIN):
            raise PermissionDeniedError("Admin capability is required", details={"reason": "admin_required"})
        return context

    @staticmethod
    def _token(value: object, field: str, maximum: int = 200) -> str:
        if not isinstance(value, str) or not value.strip() or len(value) > maximum or any(ord(c) < 32 for c in value):
            raise InvalidArgumentError(f"{field} is invalid", details={"field": field, "reason": "invalid_value"})
        return value.strip()

    def _evidence(self, context: ExecutionContext, account_key: str, listing_key: str) -> tuple[dict[str, Any], dict[str, Any]]:
        listing = self._store.get_listing(account_key, listing_key)
        if listing is None:
            raise InvalidStateError("listing was not found", details={"reason": "listing_not_found"})
        local = self._store.inspect_closed_listing_release(account_key, listing_key)
        account = self._query.get_account(context, account_key)
        if (getattr(getattr(account, "channel", None), "value", None) != "mercado_libre"
                or getattr(getattr(account, "status", None), "value", None) != "enabled"):
            raise InvalidStateError("closed listing release requires an enabled Mercado Libre account", details={"reason": "account_not_enabled"})
        remote = self._gateway.inspect(account, listing.external_listing_id, str(local["seller_sku"]))
        if remote.get("item_id") != listing.external_listing_id or remote.get("seller_sku") != local["seller_sku"]:
            raise InvalidStateError("remote listing identity changed", details={"reason": "remote_identity_mismatch"})
        item_ids = remote.get("member_item_ids")
        if (not isinstance(item_ids, list) or not item_ids or len(item_ids) > 1000
                or any(not isinstance(item_id, str) for item_id in item_ids)):
            raise InvalidStateError("remote item set could not be verified", details={"reason": "remote_identity_mismatch"})
        local = self._store.inspect_closed_listing_release(account_key, listing_key, item_ids)
        return local, remote

    @staticmethod
    def _fingerprint(account_key: str, listing_key: str, local: dict[str, Any], remote: dict[str, Any]) -> str:
        value = {"account": account_key, "listing": listing_key,
                 "local": local["fingerprint"], "remote": remote["fingerprint"]}
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def preview(self, context: object, channel_account_key: object, listing_key: object) -> dict[str, Any]:
        ctx = self._admin(context)
        account = self._token(channel_account_key, "channel_account_key")
        key = self._token(listing_key, "listing_key")
        local, remote = self._evidence(ctx, account, key)
        listing = local["listing"]
        return {"channel_account_key": account, "listing_key": key,
                "external_listing_id": listing.external_listing_id,
                "internal_sku": local["internal_sku"], "seller_sku": local["seller_sku"],
                "release_quantity": local["release_units"], "sold_quantity": remote["sold_quantity"],
                "remote_status": remote["status"], "remote_fingerprint": remote["fingerprint"],
                "expected_fingerprint": self._fingerprint(account, key, local, remote)}

    def confirm(self, context: object, channel_account_key: object, listing_key: object,
                expected_fingerprint: object, reason: object) -> dict[str, Any]:
        ctx = self._admin(context)
        account = self._token(channel_account_key, "channel_account_key")
        key = self._token(listing_key, "listing_key")
        expected = self._token(expected_fingerprint, "expected_fingerprint")
        clean_reason = self._token(reason, "reason", 500)
        idempotency_key = getattr(ctx, "idempotency_key", None)
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise InvalidArgumentError("Idempotency-Key is required", details={"field": "idempotency_key", "reason": "required"})
        request_fp = hashlib.sha256(json.dumps({"account": account, "listing": key, "fingerprint": expected,
                                                "reason": clean_reason, "idempotency_key": idempotency_key},
                                               sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        event_id = "closed-release-" + hashlib.sha256(
            f"{ctx.actor}\nchannel.closed_listing.release.confirm\n{account}\n{key}\n{idempotency_key}".encode()
        ).hexdigest()
        # Let the repository recognize an exact successful replay before requiring ACTIVE state.
        prior = self._store.get_closed_listing_release_receipt(event_id, request_fp)
        if prior is not None:
            return prior
        try:
            local, remote = self._evidence(ctx, account, key)
            if self._fingerprint(account, key, local, remote) != expected:
                raise ConflictError("remote or local listing evidence changed after preview", details={"reason": "snapshot_stale"})
            now = self._now()
            event = AuditEvent.from_context(
                ctx, event_id=event_id, action="channel.closed_listing.release.confirm",
                object_type="channel.listing", object_id=key, result=AuditResult.SUCCESS,
                change_summary={"channel_account_key": account, "listing_key": key,
                                "external_listing_id": local["listing"].external_listing_id,
                                "internal_sku": local["internal_sku"], "seller_sku": local["seller_sku"],
                                "released_units": local["release_units"], "remote_status": "closed",
                                "remote_fingerprint": remote["fingerprint"], "request_fingerprint": request_fp},
                reason=clean_reason, occurred_at=now,
            )
            lock = self._write_lock
            if lock is None:
                return self._store.confirm_closed_listing_release(
                    context=ctx, channel_account_key=account, listing_key=key,
                    expected_fingerprint=local["fingerprint"], release_units=local["release_units"],
                    remote_item_ids=remote["member_item_ids"],
                    event_id=event_id, audit_event=event, write_gate=self._write_gate,
                )
            with lock:
                return self._store.confirm_closed_listing_release(
                    context=ctx, channel_account_key=account, listing_key=key,
                    expected_fingerprint=local["fingerprint"], release_units=local["release_units"],
                    remote_item_ids=remote["member_item_ids"],
                    event_id=event_id, audit_event=event, write_gate=self._write_gate,
                )
        except ConflictError:
            # A concurrent same-key request may win the SQLite CAS after this request's read.
            receipt = self._store.get_closed_listing_release_receipt(event_id, request_fp)
            if receipt is not None:
                return receipt
            raise
