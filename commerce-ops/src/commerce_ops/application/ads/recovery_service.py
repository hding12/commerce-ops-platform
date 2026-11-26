"""Admin-only, version-pinned recovery of tombstoned Ads item facts."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import uuid4

from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, InvalidStateError, PermissionDeniedError

METRICS = ("impressions", "clicks", "spend", "units", "revenue")


class AdsHistoryRecoveryService:
    def __init__(self, *, accounts: Any, store: Any, write_gate: Any, clock=None):
        self.accounts, self.store, self.write_gate = accounts, store, write_gate
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def _admin(context):
        if (not isinstance(context, ExecutionContext) or context.source is not Source.CLI
                or context.actor.startswith("machine:") or not context.has_capability(Capability.ADMIN)):
            raise PermissionDeniedError("Ads history recovery requires an Admin CLI context", details={"reason": "admin_cli_required"})

    def preview(self, context, account_key: str, metric_date: str, source_version: int,
                expected_version: int, group_keys: list[str]) -> dict[str, Any]:
        self._admin(context)
        self._active_account(account_key)
        scope = _scope(account_key, metric_date, source_version, expected_version, group_keys)
        return self.store.preview_recovery(context, **scope)

    def _active_account(self, account_key):
        account = self.accounts.get_account(account_key)
        channel = getattr(getattr(account, "channel", None), "value", getattr(account, "channel", None))
        if account is None or not getattr(account, "enabled", False) or channel != "mercado_libre":
            raise InvalidStateError("Ads account is unavailable", details={"reason": "account_unavailable"})

    def execute(self, context, account_key: str, metric_date: str, source_version: int,
                expected_version: int, group_keys: list[str], preview_hash: str,
                idempotency_key: str, *, confirm: bool) -> dict[str, Any]:
        self._admin(context)
        self._active_account(account_key)
        if confirm is not True:
            raise PermissionDeniedError("Explicit confirmation is required", details={"reason": "confirmation_required"})
        if not isinstance(preview_hash, str) or not preview_hash or not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise InvalidArgumentError("Recovery confirmation fields are invalid", details={"reason": "invalid_value"})
        scope = _scope(account_key, metric_date, source_version, expected_version, group_keys)
        return self.store.execute_recovery(context, **scope, preview_hash=preview_hash,
            idempotency_key=idempotency_key, write_gate=self.write_gate, occurred_at=self.clock().isoformat())


def _scope(account, day, source, expected, groups):
    if not isinstance(account, str) or not account.strip() or not isinstance(day, str):
        raise InvalidArgumentError("Recovery scope is invalid", details={"reason": "invalid_value"})
    try:
        parsed=datetime.strptime(day, "%Y-%m-%d")
        if parsed.date().isoformat()!=day: raise ValueError("noncanonical date")
    except ValueError as exc:
        raise InvalidArgumentError("Recovery date is invalid", details={"reason": "invalid_date"}) from exc
    if type(source) is not int or source < 1 or type(expected) is not int or expected < source:
        raise InvalidArgumentError("Recovery version is invalid", details={"reason": "invalid_version"})
    if not isinstance(groups, list) or not groups or any(not isinstance(k, str) or not k.strip() for k in groups) or len(set(groups)) != len(groups):
        raise InvalidArgumentError("Recovery group whitelist is invalid", details={"reason": "invalid_group_keys"})
    return {"account_key": account, "metric_date": day, "source_version": source,
            "expected_version": expected, "group_keys": sorted(groups)}


def canonical_hash(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def metric_total(records: list[dict[str, Any]]) -> dict[str, Decimal]:
    totals = {name: Decimal(0) for name in METRICS}
    for record in records:
        metrics = record.get("metrics")
        for name in METRICS:
            value = metrics.get(name) if isinstance(metrics, dict) else None
            if value is None:
                raise InvalidStateError("Ads recovery metrics are incomplete", details={"reason": "missing_metric"})
            try:
                number = Decimal(str(value))
            except (InvalidOperation, ValueError) as exc:
                raise InvalidStateError("Ads recovery metric is invalid", details={"reason": "invalid_metric"}) from exc
            if not number.is_finite():
                raise InvalidStateError("Ads recovery metric is invalid", details={"reason": "invalid_metric"})
            totals[name] += number
    return totals


__all__ = ["AdsHistoryRecoveryService", "canonical_hash", "metric_total", "METRICS"]
