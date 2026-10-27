"""Controlled, idempotent application command for deducting sold SKU units.

This command is intentionally internal: only CLI Admin and the dedicated
``system:sales_inventory`` Worker may invoke it. It does not expose or persist
buyer data, call a channel API, or release channel occupancy.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
import re
from typing import Any, Protocol, runtime_checkable

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidArgumentError,
    PermissionDeniedError,
    Source,
)
from commerce_ops.application.contracts._tokens import clean_required_token

SALES_INVENTORY_OPERATION = "sales.inventory.process"


@dataclass(frozen=True, slots=True)
class SalesInventoryResult:
    """PII-free order processing summary."""

    account_key: str
    order_id: str
    status: str
    applied_items: int
    pending_items: int
    review_items: int


@dataclass(frozen=True, slots=True)
class SalesInventoryBatchItem:
    """PII-free outcome for one independently committed order in a batch."""

    order_id: str
    result: SalesInventoryResult | None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class SalesOrderProofDiagnostic:
    """PII-free comparison details for the latest archived order proof."""

    reason: str | None
    mismatched_fields: tuple[str, ...]
    timestamp_presence: Mapping[str, bool]
    timestamp_equality: Mapping[str, bool]


@runtime_checkable
class SalesInventoryWriteGate(Protocol):
    def require_write_allowed_in_transaction(
        self, context: ExecutionContext, operation: str, connection: object
    ) -> None: ...


SalesOrderRefresh = Callable[[ExecutionContext, str, str], None]


@runtime_checkable
class SalesInventoryRepository(Protocol):
    def process_order(
        self,
        context: ExecutionContext,
        account_key: str,
        order_id: str,
        *,
        write_gate: SalesInventoryWriteGate,
        clock: Callable[[], datetime],
        audit_event_factory: Callable[[str, Mapping[str, Any], datetime], AuditEvent],
    ) -> SalesInventoryResult: ...

    def get_order_result(self, context: ExecutionContext, account_key: str, order_id: str) -> SalesInventoryResult | None: ...

    def list_candidate_order_ids(
        self, account_key: str, limit: int, *, now: datetime
    ) -> tuple[str, ...]: ...


class SalesInventoryService:
    """The only Application entry for automatic Sales inventory deductions."""

    __slots__ = ("_repository", "_write_gate", "_clock", "_event_id_factory")

    def __init__(
        self,
        *,
        repository: SalesInventoryRepository,
        write_gate: SalesInventoryWriteGate,
        clock: Callable[[], datetime],
        event_id_factory: Callable[[], str],
    ) -> None:
        for dependency, methods, field in (
            (repository, ("process_order", "get_order_result", "list_candidate_order_ids"), "repository"),
            (write_gate, ("require_write_allowed_in_transaction",), "write_gate"),
        ):
            if any(not callable(getattr(dependency, method, None)) for method in methods):
                raise InvalidArgumentError(
                    "Sales inventory dependency is invalid",
                    details={"field": field, "reason": "dependency_invalid"},
                )
        if not callable(clock) or not callable(event_id_factory):
            raise InvalidArgumentError(
                "Sales inventory factory is invalid", details={"reason": "dependency_invalid"}
            )
        self._repository = repository
        self._write_gate = write_gate
        self._clock = clock
        self._event_id_factory = event_id_factory

    def process_order(
        self, context: object, account_key: object, order_id: object
    ) -> SalesInventoryResult:
        """Evaluate and, where safe, atomically deduct every unique item in an order."""
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "invalid_type"},
            )
        self._require_internal_admin(context)
        account = clean_required_token(account_key, field="account_key")
        order = clean_required_token(order_id, field="order_id")

        def audit_event_factory(
            order_fingerprint: str, summary: Mapping[str, Any], occurred_at: datetime
        ) -> AuditEvent:
            # The repository provides only counts/state; the object ID is a hash,
            # so raw account/order/item identities never enter audit storage.
            return AuditEvent.from_context(
                context,
                event_id=self._event_id_factory(),
                action=SALES_INVENTORY_OPERATION,
                object_type="sales.inventory_order",
                object_id=order_fingerprint,
                result=AuditResult.SUCCESS,
                change_summary=dict(summary),
                reason="Sales inventory order evaluation",
                occurred_at=occurred_at,
            )

        result = self._repository.process_order(
            context,
            account,
            order,
            write_gate=self._write_gate,
            clock=self._clock,
            audit_event_factory=audit_event_factory,
        )
        if not isinstance(result, SalesInventoryResult):
            raise InvalidArgumentError(
                "Sales inventory repository returned an invalid result",
                details={"field": "repository", "reason": "invalid_result"},
            )
        return result

    def process_pending(
        self, context: object, account_key: object, limit: object = 20,
        *, refresh_order: SalesOrderRefresh | None = None,
    ) -> tuple[SalesInventoryBatchItem, ...]:
        """Process a bounded candidate page; optionally refresh each order first.

        A refresh callback must synchronously refresh order and shipment data and
        raise on any incomplete/failed refresh. It is called once per candidate,
        before that order's local deduction transaction.
        """
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError("context must be an ExecutionContext", details={"field": "context", "reason": "invalid_type"})
        self._require_internal_admin(context)
        account = clean_required_token(account_key, field="account_key")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise InvalidArgumentError("limit is invalid", details={"field": "limit", "reason": "out_of_range"})
        if refresh_order is not None and not callable(refresh_order):
            raise InvalidArgumentError("refresh_order is invalid", details={"field": "refresh_order", "reason": "invalid_type"})
        candidate_now = self._clock()
        if not isinstance(candidate_now, datetime) or candidate_now.tzinfo is None or candidate_now.utcoffset() is None:
            raise InvalidArgumentError("clock must return a timezone-aware datetime", details={"field": "clock", "reason": "invalid_datetime"})
        order_ids = self._repository.list_candidate_order_ids(account, limit, now=candidate_now)
        results: list[SalesInventoryBatchItem] = []
        for order in order_ids:
            try:
                if refresh_order is not None:
                    refresh_order(context, account, order)
            except PermissionDeniedError:
                # Authorization and write-gate failures are systemic; stop before
                # attempting this order or any later order.
                raise
            except Exception:
                results.append(SalesInventoryBatchItem(order, None, "order_refresh_failed"))
                continue
            try:
                result = self.process_order(context, account, order)
            except PermissionDeniedError:
                # Gate denial is systemic: stop immediately, retaining completed
                # earlier per-order transactions and avoiding a denial storm.
                raise
            except Exception as exc:
                details = getattr(exc, "details", {})
                reason = details.get("reason") if isinstance(details, Mapping) else None
                code = reason if isinstance(reason, str) and re.fullmatch(r"[a-z0-9_]{1,80}", reason) else "processing_failed"
                results.append(SalesInventoryBatchItem(order, None, code))
            else:
                results.append(SalesInventoryBatchItem(order, result, None))
        return tuple(results)

    def get_order_result(
        self, context: object, account_key: object, order_id: object
    ) -> SalesInventoryResult | None:
        """Return only the internal fulfilment status; restricted to internal Admin."""
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "invalid_type"},
            )
        self._require_internal_admin(context)
        account = clean_required_token(account_key, field="account_key")
        order = clean_required_token(order_id, field="order_id")
        result = self._repository.get_order_result(context, account, order)
        if result is not None and not isinstance(result, SalesInventoryResult):
            raise InvalidArgumentError(
                "Sales inventory repository returned an invalid result",
                details={"field": "repository", "reason": "invalid_result"},
            )
        return result

    def diagnose_order_proof(
        self, context: object, account_key: object, order_id: object
    ) -> SalesOrderProofDiagnostic:
        """Compare archived order proof with its projection without processing it."""
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "invalid_type"},
            )
        self._require_internal_admin(context)
        account = clean_required_token(account_key, field="account_key")
        order = clean_required_token(order_id, field="order_id")
        now = self._clock()
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise InvalidArgumentError(
                "clock must return a timezone-aware datetime",
                details={"field": "clock", "reason": "invalid_datetime"},
            )
        method = getattr(self._repository, "diagnose_order_proof", None)
        if not callable(method):
            raise InvalidArgumentError(
                "Sales inventory repository does not support proof diagnostics",
                details={"field": "repository", "reason": "diagnostic_unavailable"},
            )
        result = method(context, account, order, now=now)
        if not isinstance(result, SalesOrderProofDiagnostic):
            raise InvalidArgumentError(
                "Sales inventory repository returned an invalid diagnostic",
                details={"field": "repository", "reason": "invalid_result"},
            )
        return result

    @staticmethod
    def _require_internal_admin(context: ExecutionContext) -> None:
        if not context.has_capability(Capability.ADMIN):
            raise PermissionDeniedError(
                "Sales inventory processing requires Admin",
                details={"reason": "admin_required"},
            )
        if context.source is Source.CLI:
            allowed = not context.actor.startswith("machine:")
        elif context.source is Source.WORKER:
            allowed = context.actor == "system:sales_inventory"
        else:
            allowed = False
        if not allowed:
            raise PermissionDeniedError(
                "Sales inventory processing is restricted to Admin CLI and its dedicated Worker",
                details={"reason": "internal_entry_required"},
            )


__all__ = [
    "SALES_INVENTORY_OPERATION",
    "SalesInventoryResult",
    "SalesInventoryBatchItem",
    "SalesInventoryWriteGate",
    "SalesOrderRefresh",
    "SalesInventoryRepository",
    "SalesInventoryService",
]
