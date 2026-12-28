"""Resumable, bounded backfill for historical Mercado Libre orders.

History work has its own cursor and task ledger. It deliberately never reads or
writes ``sales_sync_state`` so an old-range scan cannot reset the live sync
watermark. Input dates are inclusive Santiago calendar dates; adjacent API
windows share their midnight boundary because the upstream ``to`` bound is
inclusive. Replayed boundary orders are safe through the Sales upsert key.
"""

from __future__ import annotations
from commerce_ops.application.api_usage import metered

import re
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.dto import utc_now
from commerce_ops.application.contracts.errors import (
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.sales.service import SalesGateway, _normalize_page

_SANTIAGO = ZoneInfo("America/Santiago")
_PAGE_SIZE = 50
_MAX_PAGES_PER_RUN = 3
_MAX_WINDOW_TOTAL = 10_000
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_TASK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z")


class HistoryAccounts(Protocol):
    def get_account(self, channel_account_key: str) -> ChannelAccount | None: ...


class HistoryOrdersStore(Protocol):
    def upsert_orders(
        self,
        account_key: str,
        orders: list[dict[str, Any]],
        fetched_at: datetime,
        *,
        context: ExecutionContext,
        write_gate: object,
    ) -> None: ...


class SalesHistoryStore(Protocol):
    def create_task(self, account_key: str, date_from: str, date_to: str, task_id: str,
                    now: datetime, *, context: ExecutionContext, write_gate: object) -> dict[str, Any]: ...
    def get_task(self, task_id: str) -> dict[str, Any] | None: ...
    def list_tasks(self, account_key: str, *, limit: int = 50) -> list[dict[str, Any]]: ...
    def claim_task(self, task_id: str, account_key: str, expected_version: int, now: datetime,
                   *, context: ExecutionContext, write_gate: object) -> dict[str, Any]: ...
    def advance_task(self, task_id: str, account_key: str, expected_version: int, *,
                     window_start: str, window_end: str, next_offset: int, window_total: int | None,
                     status: str, attempted_at: datetime, completed_at: datetime | None,
                     last_error_code: str | None, context: ExecutionContext,
                     write_gate: object) -> dict[str, Any]: ...


class SalesHistoryService:
    """Application use cases for creating, running, and listing history tasks."""

    __slots__ = ("_accounts", "_gateway", "_orders", "_history", "_write_gate", "_clock", "_id_factory")

    def __init__(self, *, accounts: HistoryAccounts, gateway: SalesGateway,
                 orders_store: HistoryOrdersStore, history_store: SalesHistoryStore,
                 write_gate: object, clock: Callable[[], datetime] = utc_now,
                 task_id_factory: Callable[[], str] = lambda: str(uuid.uuid4())) -> None:
        for dep, methods in (
            (accounts, ("get_account",)),
            (gateway, ("fetch_orders",)),
            (orders_store, ("upsert_orders",)),
            (history_store, ("create_task", "get_task", "list_tasks", "claim_task", "advance_task")),
            (write_gate, ("require_write_allowed",)),
        ):
            if any(not callable(getattr(dep, method, None)) for method in methods):
                raise InvalidArgumentError("Sales history dependency is invalid", details={"reason": "dependency_invalid"})
        if not callable(clock) or not callable(task_id_factory):
            raise InvalidArgumentError("Sales history factory is invalid", details={"reason": "dependency_invalid"})
        self._accounts, self._gateway = accounts, gateway
        self._orders, self._history, self._write_gate = orders_store, history_store, write_gate
        self._clock, self._id_factory = clock, task_id_factory

    def start(self, context: ExecutionContext, account_key: str, *, date_from: str,
              date_to: str) -> dict[str, Any]:
        self._require_admin(context)
        account = self._enabled_account(account_key)
        start_date, end_date = _date_range(date_from, date_to, self._today())
        self._write_gate.require_write_allowed(context, "sales.sync")
        return self._history.create_task(
            account.channel_account_key, start_date.isoformat(), end_date.isoformat(),
            self._id_factory(), self._now(), context=context, write_gate=self._write_gate,
        )

    def list(self, context: ExecutionContext, account_key: str) -> list[dict[str, Any]]:
        self._require_admin(context)
        account = self._enabled_account(account_key)
        return [_public_progress(task, pages=0)
                for task in self._history.list_tasks(account.channel_account_key)]

    @metered("销售与售后", "销售历史补采")
    def run(self, context: ExecutionContext, account_key: str, task_id: str, *,
            max_pages: int = _MAX_PAGES_PER_RUN, budget_seconds: float = 180.0) -> dict[str, Any]:
        self._require_runner(context)
        account = self._enabled_account(account_key)
        task_key = _clean_task_id(task_id)
        if isinstance(max_pages, bool) or not isinstance(max_pages, int) or not 1 <= max_pages <= _MAX_PAGES_PER_RUN:
            raise InvalidArgumentError("max_pages is out of range", details={"field": "max_pages", "reason": "out_of_range"})
        if isinstance(budget_seconds, bool) or not isinstance(budget_seconds, (int, float)) or not 1 <= budget_seconds <= 180:
            raise InvalidArgumentError("budget_seconds is out of range", details={"field": "budget_seconds", "reason": "out_of_range"})
        self._write_gate.require_write_allowed(context, "sales.sync")
        task = self._history.get_task(task_key)
        if task is None or task.get("account_key") != account.channel_account_key:
            raise NotFoundError("Sales history task was not found", details={"reason": "history_task_not_found"})
        if task["status"] == "complete":
            return _public_progress(task, pages=0)

        try:
            task = self._history.claim_task(task_key, account.channel_account_key, task["version"], self._now(),
                                            context=context, write_gate=self._write_gate)
        except ConflictError:
            raise

        started = time.monotonic()
        pages = 0
        while pages < max_pages and time.monotonic() - started < budget_seconds:
            current_start = date.fromisoformat(task["window_start"])
            current_end = date.fromisoformat(task["window_end"])
            query_from, query_to = _window_query_bounds(current_start, current_end)
            offset = task["next_offset"]
            try:
                response = self._gateway.fetch_orders(account, date_from=query_from, date_to=query_to,
                                                      offset=offset, limit=_PAGE_SIZE, updated_since=None)
                orders, paging = _normalize_page(response, account.channel_account_key)
                total = paging.get("total")
                if isinstance(total, bool) or not isinstance(total, int) or total < 0:
                    raise InvalidStateError("Sales history pagination is incomplete", details={"reason": "invalid_paging"})
                if total >= _MAX_WINDOW_TOTAL:
                    raise InvalidStateError("Sales history window exceeds upstream pagination limit",
                                            details={"reason": "window_result_limit"})
                if offset < total and not orders:
                    raise InvalidStateError("Sales history page is empty before the reported end",
                                            details={"reason": "incomplete_page"})
                if offset + len(orders) > total:
                    raise InvalidStateError("Sales history page exceeds the reported end", details={"reason": "invalid_paging"})

                # Upsert first. If the process crashes before the CAS below, this
                # same page is replayed and the existing account/order key is idempotent.
                self._orders.upsert_orders(account.channel_account_key, orders, self._now(),
                                           context=context, write_gate=self._write_gate)
                pages += 1
                now = self._now()
                next_offset = offset + len(orders)
                if next_offset < total:
                    task = self._history.advance_task(
                        task_key, account.channel_account_key, task["version"],
                        window_start=current_start.isoformat(), window_end=current_end.isoformat(),
                        next_offset=next_offset, window_total=total, status="running", attempted_at=now,
                        completed_at=None, last_error_code=None, context=context, write_gate=self._write_gate,
                    )
                    continue

                next_start = current_end + timedelta(days=1)
                if next_start > date.fromisoformat(task["date_to"]):
                    task = self._history.advance_task(
                    task_key, account.channel_account_key, task["version"],
                    window_start=current_start.isoformat(), window_end=current_end.isoformat(),
                    next_offset=next_offset, window_total=total, status="complete", attempted_at=now,
                        completed_at=now, last_error_code=None, context=context, write_gate=self._write_gate,
                    )
                    break
                next_end = min(next_start + timedelta(days=6), date.fromisoformat(task["date_to"]))
                task = self._history.advance_task(
                    task_key, account.channel_account_key, task["version"],
                    window_start=next_start.isoformat(), window_end=next_end.isoformat(),
                    next_offset=0, window_total=None, status="running", attempted_at=now,
                    completed_at=None, last_error_code=None, context=context, write_gate=self._write_gate,
                )
            except ConflictError:
                raise
            except Exception as exc:
                code = _safe_failure_code(exc)
                try:
                    task = self._history.advance_task(
                        task_key, account.channel_account_key, task["version"],
                        window_start=current_start.isoformat(), window_end=current_end.isoformat(),
                        next_offset=offset, window_total=task.get("window_total"), status="failed",
                        attempted_at=self._now(), completed_at=None, last_error_code=code,
                        context=context, write_gate=self._write_gate,
                    )
                except ConflictError:
                    raise
                return _public_progress(task, pages=pages)
        return _public_progress(task, pages=pages)

    def _enabled_account(self, account_key: str) -> ChannelAccount:
        account = self._accounts.get_account(account_key)
        if not isinstance(account, ChannelAccount) or account.channel is not Channel.MERCADO_LIBRE or account.status is not ChannelAccountStatus.ENABLED:
            raise NotFoundError("Sales account was not found", details={"reason": "account_not_found"})
        return account

    def _now(self) -> datetime:
        value = self._clock()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise InvalidArgumentError("clock must return an aware datetime", details={"reason": "invalid_datetime"})
        return value.astimezone(timezone.utc)

    def _today(self) -> date:
        return self._now().astimezone(_SANTIAGO).date()

    @staticmethod
    def _require_admin(context: ExecutionContext) -> None:
        if (not isinstance(context, ExecutionContext) or context.source is not Source.CLI
                or not context.has_capability(Capability.ADMIN) or context.actor.startswith("machine:")):
            raise PermissionDeniedError("Sales history administration requires CLI Admin", details={"reason": "admin_required"})

    @staticmethod
    def _require_runner(context: ExecutionContext) -> None:
        if not isinstance(context, ExecutionContext) or context.actor.startswith("machine:"):
            raise PermissionDeniedError("Sales history is unavailable to machine credentials", details={"reason": "machine_identity_forbidden"})
        if context.source is Source.CLI and context.has_capability(Capability.ADMIN):
            return
        if context.source is Source.WORKER and context.actor == "system:sales_sync":
            return
        raise PermissionDeniedError("Sales history runner is not authorized", details={"reason": "unsupported_source"})


def _date_range(date_from: object, date_to: object, today: date) -> tuple[date, date]:
    parsed: list[date] = []
    for field, value in (("date_from", date_from), ("date_to", date_to)):
        if not isinstance(value, str) or _DATE_RE.fullmatch(value) is None:
            raise InvalidArgumentError("history dates must use YYYY-MM-DD", details={"field": field, "reason": "invalid_date"})
        try:
            result = date.fromisoformat(value)
        except ValueError as exc:
            raise InvalidArgumentError("history dates must use YYYY-MM-DD", details={"field": field, "reason": "invalid_date"}) from exc
        if result.isoformat() != value or result > today:
            raise InvalidArgumentError("history date is invalid", details={"field": field, "reason": "invalid_date"})
        parsed.append(result)
    if parsed[0] > parsed[1]:
        raise InvalidArgumentError("history date range is invalid", details={"reason": "invalid_range"})
    return parsed[0], parsed[1]


def _window_query_bounds(start: date, end: date) -> tuple[str, str]:
    start_at = datetime.combine(start, datetime_time.min, tzinfo=_SANTIAGO)
    # The API's upper bound is inclusive. Query the next midnight exactly;
    # adjacent fixed windows share this boundary and duplicate orders upsert.
    end_at = datetime.combine(end + timedelta(days=1), datetime_time.min, tzinfo=_SANTIAGO)
    return start_at.isoformat(timespec="milliseconds"), end_at.isoformat(timespec="milliseconds")


def _clean_task_id(value: object) -> str:
    if not isinstance(value, str) or _TASK_ID_RE.fullmatch(value) is None:
        raise InvalidArgumentError("task_id is invalid", details={"field": "task_id", "reason": "invalid_value"})
    return value


def _safe_failure_code(error: Exception) -> str:
    # Persist only a short machine code. Never persist exception text/payload.
    details = getattr(error, "details", None)
    reason = details.get("reason") if isinstance(details, Mapping) else None
    if isinstance(reason, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", reason):
        return reason
    code = getattr(error, "code", None)
    if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", code):
        return code
    return "upstream_failure"


def _public_progress(task: Mapping[str, Any], *, pages: int) -> dict[str, Any]:
    return {"task_id": task["task_id"], "account_key": task["account_key"],
            "date_from": task["date_from"], "date_to": task["date_to"],
            "window_start": task["window_start"], "window_end": task["window_end"],
            "next_offset": task["next_offset"], "window_total": task["window_total"],
            "status": task["status"], "last_error_code": task["last_error_code"],
            "version": task["version"], "pages": pages}


__all__ = ["SalesHistoryService", "HistoryAccounts", "HistoryOrdersStore", "SalesHistoryStore"]
