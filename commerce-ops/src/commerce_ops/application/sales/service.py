"""Authorized order/shipment query, synchronization, labels, and CSV export."""

from __future__ import annotations
from commerce_ops.application.api_usage import metered

import csv
import io
import inspect
import json
import re
import uuid
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.dto import ensure_aware_datetime, utc_now
from commerce_ops.application.contracts.errors import (
    ConflictError, InvalidArgumentError, InvalidStateError, NotFoundError, PermissionDeniedError,
)

_SANTIAGO = ZoneInfo("America/Santiago")
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z")
_ITEM_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_MAX_PAGE_SIZE = 200
_MAX_SYNC_PAGES = 3
_SYNC_PAGE_SIZE = 50
_MAX_LABELS = 50
_MAX_ORDER_DETAIL_REFRESH = 10
_MAX_ORDER_DISCOUNT_REFRESH = 5
_MAX_SHIPMENT_REFRESH = 50
_MAX_PICTURE_REFRESH = 20
_SYNC_BUDGET_SECONDS = 180.0
_CONTENTS_STALE_AFTER = timedelta(minutes=15)
_MAX_EXPORT_ROWS = 10_000
_UNFINISHED = frozenset({"ready_to_ship", "handling", "shipped", "in_transit", "out_for_delivery", "delayed"})
_TERMINAL = frozenset({"delivered", "cancelled", "canceled", "returned"})
_ORDER_COLUMNS = (
    "order_id", "account_key", "item_rows", "status", "date_created", "date_closed",
    "date_last_updated", "total_amount", "paid_amount", "currency_id", "payments",
    "shipment_id", "pack_id",
)


class SalesAccounts(Protocol):
    def list_accounts(self) -> Sequence[ChannelAccount]: ...
    def get_account(self, channel_account_key: str) -> ChannelAccount | None: ...


class SalesGateway(Protocol):
    def fetch_orders(self, account: ChannelAccount, *, date_from: str, date_to: str, offset: int = 0,
                     limit: int = 50, updated_since: str | None = None) -> Mapping[str, Any]: ...
    def get_order(self, account: ChannelAccount, order_id: str) -> Mapping[str, Any]: ...
    def fetch_order_discounts(self, account: ChannelAccount, order_id: str) -> Mapping[str, Any]: ...
    def fetch_shipment(self, account: ChannelAccount, shipment_id: str) -> Mapping[str, Any]: ...
    def fetch_shipment_items(self, account: ChannelAccount, shipment_id: str) -> Sequence[Mapping[str, Any]]: ...
    def fetch_item_picture(self, account: ChannelAccount, item_id: str,
                           variation_id: str | None = None) -> Mapping[str, Any] | None: ...
    def download_labels(self, account: ChannelAccount, shipment_ids: Sequence[str]) -> bytes: ...


class SalesStore(Protocol):
    def can_access(self, actor: str, account_key: str) -> bool: ...
    def machine_can_access(self, actor: str, account_key: str) -> bool: ...
    def get_sync_state(self, account_key: str) -> dict[str, Any] | None: ...
    def save_sync_state(self, account_key: str, state: Mapping[str, Any], *, context: ExecutionContext, write_gate: object) -> None: ...
    def upsert_orders(self, account_key: str, orders: Sequence[Mapping[str, Any]], fetched_at: datetime, *, context: ExecutionContext, write_gate: object) -> None: ...
    def list_orders_requiring_detail(self, account_key: str, *, now: datetime, limit: int) -> Sequence[str]: ...
    def list_orders_requiring_discounts(self, account_key: str, *, stale_before: datetime,
                                       failed_before: datetime, limit: int) -> Sequence[str]: ...
    def record_order_discounts(self, account_key: str, order_id: str, *, response: object,
                               observed_at: datetime, error_code: str | None = None,
                               context: ExecutionContext, write_gate: object) -> None: ...
    def get_order_discount_evidence(self, account_key: str, order_id: str, item_rows: object, *,
                                   now: datetime | None = None) -> dict[str, Any]: ...
    def record_order_archive_refresh_failure(self, account_key: str, order_id: str, attempted_at: datetime,
                                             error_code: str, *, context: ExecutionContext, write_gate: object) -> None: ...
    def get_order(self, account_key: str, order_id: str) -> dict[str, Any] | None: ...
    def query_orders(self, account_key: str, *, date_from: str | None, date_to: str | None,
                     date_field: str, statuses: Sequence[str] | None, payment_status: str | None,
                     logistic_type: str | None, bucket: str | None, search: str | None,
                     page: int, page_size: int, now: datetime, needs_attention: bool = False) -> dict[str, Any]: ...
    def query_shipments(self, account_key: str, *, statuses: Sequence[str] | None, workbench_only: bool,
                        date_from: str | None, date_to: str | None, date_field: str,
                        logistic_type: str | None, bucket: str | None,
                        search: str | None, page: int, page_size: int, now: datetime,
                        needs_attention: bool = False) -> dict[str, Any]: ...
    def list_shipments_to_refresh(self, account_key: str, *, limit: int, stale_before: str) -> Sequence[str]: ...
    def shipment_refresh_remaining(self, account_key: str, stale_before: str) -> bool: ...
    def record_shipment_refresh_failure(self, account_key: str, shipment_id: str, attempted_at: datetime,
                                       retry_at: datetime, error_code: str, *, context: ExecutionContext,
                                       write_gate: object) -> None: ...
    def list_picture_candidate(self, account_key: str, now: datetime | None = None) -> tuple[str, str | None] | None: ...
    def save_item_picture(self, account_key: str, item_id: str, variation_id: str | None,
                          picture_url: str | None, attempted_at: datetime, *, context: ExecutionContext,
                          write_gate: object) -> None: ...
    def upsert_shipment(self, account_key: str, shipment: Mapping[str, Any], fetched_at: datetime, *, context: ExecutionContext, write_gate: object) -> None: ...
    def record_shipment_contents(self, account_key: str, shipment_id: str, *, manifest: Sequence[Mapping[str, Any]] | None,
                                 outcome: str, observed_at: datetime | None, attempted_at: datetime,
                                 context: ExecutionContext, write_gate: object) -> None: ...
    def load_shipment(self, account_key: str, shipment_id: str) -> dict[str, Any] | None: ...
    def sync_coverage(self, account_key: str) -> dict[str, Any]: ...
    def sales_facets(self, account_key: str) -> dict[str, list[str]]: ...
    def get_aftersales_sync_state(self, account_key: str) -> dict[str, Any] | None: ...
    def save_aftersales_sync_state(self, account_key: str, state: Mapping[str, Any], *, context: ExecutionContext, write_gate: object) -> None: ...
    def upsert_aftersales_cases(self, account_key: str, cases: Sequence[Mapping[str, Any]], observed_at: datetime, *, context: ExecutionContext, write_gate: object) -> None: ...
    def query_aftersales(self, account_key: str, **filters: Any) -> dict[str, Any]: ...
    def record_label_event(self, context: ExecutionContext, account_key: str, shipment_ids: Sequence[str],
                           success: bool, occurred_at: datetime, event: AuditEvent, *, write_gate: object) -> None: ...
    def set_machine_account_grant(self, **kwargs: Any) -> dict[str, Any]: ...
    def list_machine_account_grants(self, credential_id: str | None = None) -> list[dict[str, Any]]: ...


class SalesService:
    """Sales read Application service; all remote payloads pass a strict normalizer."""

    __slots__ = ("_accounts", "_store", "_gateway", "_write_gate", "_clock", "_authorize", "_event_id_factory",
                 "_bundle_picking_projection")

    def __init__(self, *, accounts: SalesAccounts, store: SalesStore, gateway: SalesGateway,
                 write_gate: object, clock: Callable[[], datetime] = utc_now,
                 authorize: Callable[[ExecutionContext, str, str], None] | None = None,
                 event_id_factory: Callable[[], str] = lambda: str(uuid.uuid4()),
                 bundle_picking_projection: object | None = None) -> None:
        for dep, methods in ((accounts, ("list_accounts", "get_account")),
                             (store, ("can_access", "machine_can_access", "get_sync_state", "save_sync_state",
                                      "upsert_orders", "list_orders_requiring_detail", "record_order_archive_refresh_failure",
                                      "get_order", "query_orders", "query_shipments",
                                      "list_shipments_to_refresh", "shipment_refresh_remaining",
                                      "record_shipment_refresh_failure", "list_picture_candidate", "save_item_picture",
                                      "upsert_shipment", "record_shipment_contents", "load_shipment", "list_machine_account_grants",
                                      "sync_coverage", "sales_facets", "record_label_event")),
                             (gateway, ("fetch_orders", "get_order", "fetch_shipment", "fetch_shipment_items", "fetch_item_picture", "download_labels")),
                             (write_gate, ("require_write_allowed",))):
            if any(not callable(getattr(dep, name, None)) for name in methods):
                raise InvalidArgumentError("Sales dependency is invalid", details={"reason": "dependency_invalid"})
        if not callable(clock) or (authorize is not None and not callable(authorize)) or not callable(event_id_factory):
            raise InvalidArgumentError("Sales factory is invalid", details={"reason": "dependency_invalid"})
        if bundle_picking_projection is not None and not callable(
            getattr(bundle_picking_projection, "project_items", None)
        ):
            raise InvalidArgumentError("Sales bundle picking projection is invalid", details={"reason": "dependency_invalid"})
        self._accounts, self._store, self._gateway = accounts, store, gateway
        self._write_gate, self._clock, self._authorize, self._event_id_factory = write_gate, clock, authorize, event_id_factory
        self._bundle_picking_projection = bundle_picking_projection

    def accounts(self, context: ExecutionContext) -> list[dict[str, Any]]:
        self._require_identity(context, "read", account_key=None)
        visible: list[dict[str, Any]] = []
        for account in self._accounts.list_accounts():
            if not self._enabled(account):
                continue
            if self._authorized(context, account.channel_account_key, "read"):
                visible.append({"channel_account_key": account.channel_account_key,
                                "display_name": account.display_name,
                                "coverage": self._store.sync_coverage(account.channel_account_key),
                                "facets": self._store.sales_facets(account.channel_account_key)})
        return visible

    def orders(self, context: ExecutionContext, account_key: str, *, date_from: str | None = None,
               date_to: str | None = None, date_field: str = "date_created", statuses: Sequence[str] | None = None,
               payment_status: str | None = None, logistic_type: str | None = None, bucket: str | None = None,
               search: str | None = None, page: int = 1, page_size: int = 50,
               needs_attention: bool = False) -> dict[str, Any]:
        account = self._require_account(context, account_key, "read")
        start, end = _validate_dates(date_from, date_to, self._now().astimezone(_SANTIAGO).date())
        _validate_date_field(date_field)
        status_list, query = _validate_filters(statuses, search, page, page_size, bucket)
        payment = _optional_filter(payment_status, "payment_status")
        logistic = _optional_filter(logistic_type, "logistic_type")
        if not isinstance(needs_attention, bool):
            raise InvalidArgumentError("needs_attention must be boolean", details={"field": "needs_attention", "reason": "invalid_type"})
        attention_filter = {"needs_attention": True} if needs_attention else {}
        result = self._store.query_orders(account.channel_account_key, date_from=start, date_to=end, date_field=date_field,
                                          statuses=status_list, payment_status=payment, logistic_type=logistic,
                                          bucket=bucket, search=query, page=page, page_size=page_size, now=self._now(),
                                          **attention_filter)
        result = self._project_order_collection(result)
        return {**result, "coverage": self._store.sync_coverage(account.channel_account_key)}

    def shipments(self, context: ExecutionContext, account_key: str, *, date_from: str | None = None,
                  date_to: str | None = None, date_field: str = "date_created", statuses: Sequence[str] | None = None,
                  logistic_type: str | None = None, bucket: str | None = None,
                  workbench_only: bool = False, search: str | None = None,
                  page: int = 1, page_size: int = 50, needs_attention: bool = False) -> dict[str, Any]:
        account = self._require_account(context, account_key, "read")
        start, end = _validate_dates(date_from, date_to, self._now().astimezone(_SANTIAGO).date())
        _validate_date_field(date_field)
        status_list, query = _validate_filters(statuses, search, page, page_size, bucket)
        logistic = _optional_filter(logistic_type, "logistic_type")
        if not isinstance(workbench_only, bool):
            raise InvalidArgumentError("workbench_only must be boolean", details={"field": "workbench_only", "reason": "invalid_type"})
        if not isinstance(needs_attention, bool):
            raise InvalidArgumentError("needs_attention must be boolean", details={"field": "needs_attention", "reason": "invalid_type"})
        attention_filter = {"needs_attention": True} if needs_attention else {}
        result = self._store.query_shipments(account.channel_account_key, statuses=status_list,
                                             workbench_only=workbench_only, date_from=start, date_to=end,
                                             date_field=date_field, logistic_type=logistic, bucket=bucket,
                                             search=query, page=page, page_size=page_size, now=self._now(),
                                             **attention_filter)
        result = self._with_contents_checks(result, self._now())
        result = self._project_shipment_collection(result, account.channel_account_key)
        return {**result, "coverage": self._store.sync_coverage(account.channel_account_key)}

    def detail(self, context: ExecutionContext, account_key: str, order_id: str) -> dict[str, Any]:
        account = self._require_account(context, account_key, "read")
        order_key = _clean_token(order_id, "order_id")
        order = self._store.get_order(account.channel_account_key, order_key)
        if order is None:
            raise NotFoundError("Sales order was not found", details={"reason": "order_not_found"})
        order = self._project_order_bundle_picking(order)
        get_discount_evidence = getattr(self._store, "get_order_discount_evidence", None)
        if callable(get_discount_evidence):
            order = {**order, "sale_origin": {"traffic_source": "unknown",
                                                 "discounts": get_discount_evidence(
                                                     account.channel_account_key, order_key,
                                                     order.get("item_rows"), now=self._now())}}
        shipment_id = order.get("shipment_id")
        shipment = self._store.load_shipment(account.channel_account_key, shipment_id) if shipment_id else None
        if shipment is not None:
            shipment = self._with_contents_check(shipment, self._now())
            for internal_key in ("order_ids", "orders", "order_time_range", "item_rows"):
                shipment.pop(internal_key, None)
        pictures = [{"item_id": item["item_id"], "variation_id": item.get("variation_id"),
                     "url": item["picture_url"]} for item in order["item_rows"] if item.get("picture_url")]
        return {"order": order, "shipment": shipment, "pictures": pictures}

    def _project_order_bundle_picking(self, order: Mapping[str, Any]) -> dict[str, Any]:
        if self._bundle_picking_projection is None:
            return dict(order)
        inventory = order.get("inventory_status")
        if not isinstance(inventory, Mapping) or not isinstance(inventory.get("items"), Sequence):
            return dict(order)
        projected_items = self._bundle_picking_projection.project_items(inventory["items"])
        return {**order, "inventory_status": {**inventory, "items": projected_items}}

    def _project_order_collection(self, result: Mapping[str, Any]) -> dict[str, Any]:
        rows = result.get("items")
        if self._bundle_picking_projection is None or not isinstance(rows, Sequence):
            return dict(result)
        return {**result, "items": [self._project_order_bundle_picking(row)
                                    if isinstance(row, Mapping) else row for row in rows]}

    def _project_shipment_collection(self, result: Mapping[str, Any], account_key: str) -> dict[str, Any]:
        if self._bundle_picking_projection is None:
            return dict(result)
        shipments = result.get("items")
        if not isinstance(shipments, Sequence):
            return dict(result)
        projected_shipments = []
        for shipment in shipments:
            if not isinstance(shipment, Mapping):
                projected_shipments.append(shipment)
                continue
            bundle_lines: list[dict[str, Any]] = []
            order_ids = shipment.get("order_ids", ())
            if isinstance(order_ids, Sequence) and not isinstance(order_ids, (str, bytes)):
                for order_id in order_ids:
                    if not isinstance(order_id, str):
                        continue
                    order = self._store.get_order(account_key, order_id)
                    if not isinstance(order, Mapping):
                        continue
                    projected_order = self._project_order_bundle_picking(order)
                    inventory = projected_order.get("inventory_status")
                    facts = inventory.get("items", ()) if isinstance(inventory, Mapping) else ()
                    for item in facts if isinstance(facts, Sequence) else ():
                        if not isinstance(item, Mapping) or not item.get("bundle_facts"):
                            continue
                        bundle_lines.append({
                            "order_id": order_id,
                            "item_id": item.get("item_id"),
                            "bundle_product_key": item.get("bundle_product_key"),
                            "bundle_name": item["bundle_facts"].get("name"),
                            "sold_quantity": item["bundle_facts"].get("sold_quantity"),
                            "issue_quantity": item.get("issue_quantity"),
                            "debit_status": item.get("bundle_debit_status"),
                            "cost_status": item.get("cost_status", "unknown"),
                            "line_cost_amount": item.get("line_cost_amount"),
                            "component_costs": item["bundle_facts"].get("component_costs", []),
                            "components": item.get("bundle_components", []),
                        })
            projected_shipments.append({**shipment, "bundle_picking": bundle_lines})
        return {**result, "items": projected_shipments}

    def aftersales(self, context: ExecutionContext, account_key: str, *, date_from: str | None = None,
                   date_to: str | None = None, statuses: Sequence[str] | None = None,
                   search: str | None = None, needs_attention: bool = False,
                   page: int = 1, page_size: int = 50) -> dict[str, Any]:
        """Return the safe latest claim projection; private snapshots never cross this boundary."""
        if context.actor.startswith("machine:"):
            raise PermissionDeniedError("Machine credentials cannot read aftersales", details={"reason": "machine_action_forbidden"})
        account = self._require_account(context, account_key, "read")
        if not callable(getattr(self._store, "query_aftersales", None)):
            raise InvalidStateError("Sales aftersales is not configured", details={"reason": "aftersales_not_configured"})
        start, end = _validate_dates(date_from, date_to, self._now().astimezone(_SANTIAGO).date())
        status_list, query = _validate_filters(statuses, search, page, page_size, None)
        if not isinstance(needs_attention, bool):
            raise InvalidArgumentError("needs_attention must be boolean", details={"field": "needs_attention", "reason": "invalid_type"})
        result = self._store.query_aftersales(account.channel_account_key, date_from=start, date_to=end,
                                              statuses=status_list, search=query,
                                              needs_attention=needs_attention, page=page,
                                              page_size=page_size, now=self._now())
        state = self._store.get_aftersales_sync_state(account.channel_account_key)
        coverage = {"status": state.get("status", "pending") if state else "pending",
                    "last_attempt_at": state.get("last_attempt_at") if state else None,
                    "last_success_at": state.get("last_success_at") if state else None,
                    "last_error_code": state.get("last_error_code") if state else None,
                    "next_offset": state.get("next_offset") if state else None,
                    "window_total": state.get("window_total") if state else None}
        counts = getattr(self._store, "stage_counts", None)
        if callable(counts):
            coverage["account_stages"] = counts(account.channel_account_key)
        return {**result, "coverage": coverage}

    @metered("销售与售后", "售后同步")
    def sync_aftersales_account(self, context: ExecutionContext, account_key: str, *,
                                page_size: int = 5, detail_limit: int = 5,
                                budget_seconds: float = 20.0) -> dict[str, Any]:
        """Process one bounded claim page; a later run restarts at zero after completion."""
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 20:
            raise InvalidArgumentError("Aftersales page size is invalid", details={"reason": "invalid_paging"})
        if isinstance(detail_limit, bool) or not isinstance(detail_limit, int) or not 0 <= detail_limit <= page_size:
            raise InvalidArgumentError("Aftersales detail limit is invalid", details={"reason": "invalid_paging"})
        if isinstance(budget_seconds, bool) or not isinstance(budget_seconds, (int, float)) or not 1 <= budget_seconds <= 60:
            raise InvalidArgumentError("Aftersales sync budget is invalid", details={"reason": "invalid_budget"})
        account = self._require_account(context, account_key, "sync")
        self._write_gate.require_write_allowed(context, "sales.sync")
        factory = getattr(self._gateway, "for_aftersales_page", None)
        reader = factory(account) if callable(factory) else self._gateway
        fetch_page = getattr(reader, "search_aftersales", None)
        fetch_detail = getattr(reader, "get_aftersales_detail", None)
        fetch_returns = getattr(reader, "fetch_aftersales_returns", None)
        required = ("get_aftersales_sync_state", "save_aftersales_sync_state", "upsert_aftersales_cases")
        if not all(callable(getattr(self._store, name, None)) for name in required) or not callable(fetch_page):
            return {"status": "unknown", "last_error_code": "aftersales_not_configured"}
        now = self._now()
        cursor = self._store.get_aftersales_sync_state(account.channel_account_key) or {}
        offset = int(cursor.get("next_offset", 0)) if cursor.get("status") in {"running", "failed"} else 0
        limited = cursor.get("last_error_code") == "upstream_rate_limited"
        if limited and cursor.get("last_attempt_at"):
            last = datetime.fromisoformat(cursor["last_attempt_at"].replace("Z", "+00:00"))
            if now - last < timedelta(minutes=5):
                return {"status": cursor["status"], "last_error_code": "upstream_rate_limited",
                        "next_offset": offset, "claims_seen": 0}
        is_new_window = not cursor.get("window_started_at")
        state = {**cursor, "status": "running", "window_started_at": cursor.get("window_started_at") or _utc_text(now),
                 "next_offset": offset, "last_attempt_at": _utc_text(now), "last_error_code": None}
        if is_new_window:
            state["window_complete"] = True
        self._store.save_aftersales_sync_state(account.channel_account_key, state, context=context, write_gate=self._write_gate)
        self._require_account(context, account_key, "sync")
        deadline = time.monotonic() + float(budget_seconds)
        try:
            response = _call_aftersales_gateway(fetch_page, account, deadline=deadline,
                                                offset=offset, limit=page_size)
            claims, total, response_complete = _normalize_aftersales_page(response, account.channel_account_key, offset, page_size)
            if offset < total and not claims:
                raise InvalidStateError("Aftersales sync returned an empty page before the reported end", details={"reason": "incomplete_page"})
            lookup = getattr(self._store, "settled_claims", None)
            settled = lookup(account.channel_account_key, [c["claim_id"] for c in claims]) if callable(lookup) else set()
            progress = getattr(self._store, "claim_progress", None)
            prior = progress(account.channel_account_key, [c["claim_id"] for c in claims]) if callable(progress) else {}
            known_returns = {identity[0] for identity, saved in prior.items() if saved.get("returns")}
            hydrated = []
            skipped = 0
            calls_used = 0
            throttled = deferred = False
            for case in claims:
                index = calls_used
                if (case["status"] == "closed" and case.get("last_updated")
                        and case["last_updated"] < _utc_text(now - timedelta(days=7)) and
                        (case["claim_id"], case["last_updated"], case["resource"], case["resource_id"]) in settled):
                    skipped += 1
                    continue
                if detail_limit and index >= detail_limit:
                    break
                if time.monotonic() >= deadline:
                    break
                projection = case["projection"]
                previous = prior.get(tuple(case[k] for k in (
                    "claim_id", "last_updated", "resource", "resource_id", "status")), {})
                stages = projection["sync_stages"] = {"search": {"ok": response_complete, "at": _utc_text(now)}}
                attempted = False
                for name, fetch in (("detail", fetch_detail), ("returns", fetch_returns)):
                    if index >= detail_limit or not callable(fetch):
                        continue
                    # Skip only with explicit relationship evidence. A mediation may
                    # have a return. Never discard a known reverse shipment.
                    if (name == "returns" and stages.get("detail", {}).get("return_linked") is False
                            and case["type"] != "returns" and case["claim_id"] not in known_returns
                            and projection.get("stage") not in ("return", "returns", "return_review")):
                        stages[name] = {"at": _utc_text(now), "applicable": False}
                        continue
                    old = previous.get("sync_stages", {}).get(name, {})
                    closed = case["status"] == "closed"
                    retry_at = _parse_aware_timestamp(old.get("retry_at"))
                    if retry_at is not None and retry_at > now:
                        stages[name] = old
                        case.update(fetch_status="partial", last_error_code=old["error"])
                        continue
                    if old.get("ok"):
                        ttl = timedelta(hours=24 if closed else 1)
                        if name == "returns" and any(
                            r.get("status") not in ("delivered", "cancelled", "canceled")
                            for r in previous.get("returns", ())
                        ):
                            ttl = timedelta(hours=1)
                        if old["at"] > _utc_text(now - ttl):
                            stages[name] = old
                            fields = ("returns", "order_ids") if name == "returns" else (
                                "due_date", "action_responsible", "title", "description", "problem")
                            for field in fields:
                                if field in previous:
                                    projection[field] = previous[field]
                            if name == "detail":
                                case["fetch_status"] = "complete"
                            continue
                    elif (old.get("error") in ("upstream_not_found", "incomplete_detail_response") and
                          old["at"] > _utc_text(now - timedelta(hours=(
                              24 if closed and old["error"] == "upstream_not_found" else 1)))):
                        stages[name] = old
                        case.update(fetch_status="partial", last_error_code=old["error"])
                        continue
                    stage = stages[name] = {"at": _utc_text(now), "ok": False}
                    if time.monotonic() >= deadline:
                        stage["error"] = "sync_budget_exhausted"
                        case.update(fetch_status="partial", last_error_code=stage["error"])
                        break
                    try:
                        attempted = True
                        data = _call_aftersales_gateway(fetch, account, case["claim_id"], deadline=deadline)
                        if name == "detail":
                            _merge_aftersales_detail(case, data)
                            if isinstance(data.get("return_linked"), bool):
                                stage["return_linked"] = data["return_linked"]
                            stage["ok"] = case["fetch_status"] == "complete"
                        else:
                            _merge_aftersales_returns(case, data)
                            stage["ok"] = data.get("complete") is True and all(
                                snap.get("complete") is True for snap in data["snapshots"])
                        if not stage["ok"]:
                            stage["error"] = case["last_error_code"]
                    except PermissionDeniedError:
                        raise
                    except Exception as error:
                        stage["error"] = _safe_error_code(error)
                        endpoint = getattr(error, "aftersales_endpoint", None)
                        if endpoint in ("claim", "detail", "returns"):
                            stage["endpoint"] = endpoint
                        case.update(fetch_status="failed" if name == "detail" else "partial",
                                    last_error_code=stage["error"])
                        if stage["error"] == "local_quota_deferred":
                            # A local reservation failed. Resume this claim at the next tick.
                            # Do not penalize the account or count a remote failure.
                            deferred = True
                            case["fetch_status"] = "partial"
                            break
                        if stage["error"] == "upstream_rate_limited":
                            from .feedback import _pause_until
                            failures = min(6, int(old.get("failures", 0)))
                            stage["failures"] = failures + 1
                            stage["retry_at"] = _pause_until(now, getattr(error, "retry_after", None), failures)
                            throttled = True
                            break
                # A successful detail cannot turn a missing return stage into a success.
                if not all(stages.get(n, {}).get("ok") or stages.get(n, {}).get("applicable") is False
                           for n in ("search", "detail", "returns")):
                    if case.get("fetch_status") == "complete":
                        case["fetch_status"] = "partial"
                calls_used += int(attempted)
                action = str(projection.get("action_responsible") or "").lower()
                return_attention = any(str(ret.get("status", "")).lower() in {"pending", "in_process", "unknown"}
                                       for ret in projection.get("returns", ()) if isinstance(ret, Mapping))
                case["needs_attention"] = (case.get("fetch_status") in {"failed", "partial"}
                                            and bool(case.get("last_error_code"))) or action == "seller" or return_attention
                hydrated.append(case)
                if throttled or deferred:
                    break
            self._store.upsert_aftersales_cases(account.channel_account_key, hydrated, now,
                                                context=context, write_gate=self._write_gate)
            next_offset = offset + skipped + len(hydrated)
            # Retry this claim once after cooldown, then let later claims progress.
            if deferred or (throttled and not (limited and len(hydrated) == 1)):
                next_offset -= 1
            all_claims_processed = skipped + len(hydrated) == len(claims)
            page_complete = state.get("window_complete", True) is True and response_complete
            round_finished = next_offset >= total
            complete = round_finished and page_complete and all_claims_processed
            state = {**state, "status": "complete" if complete else "failed" if round_finished else "running",
                     "next_offset": 0 if complete else next_offset,
                     "window_complete": page_complete,
                     "window_total": total, "last_success_at": _utc_text(now) if complete else cursor.get("last_success_at"),
                     "last_error_code": None if complete or not round_finished else "incomplete_search_response"}
            if deferred:
                state["last_error_code"] = "local_quota_deferred"
            if throttled:
                state["last_error_code"] = "upstream_rate_limited"
            if round_finished:
                # Every completed pass starts at page zero next time; absence never deletes a stored row.
                state["window_started_at"] = None
                state["next_offset"] = 0
            self._store.save_aftersales_sync_state(account.channel_account_key, state,
                                                   context=context, write_gate=self._write_gate)
            return {"status": state["status"], "claims_seen": len(hydrated), "next_offset": state["next_offset"],
                    **({"last_error_code": state["last_error_code"]} if state["last_error_code"] else {}),
                    "budget_exhausted": deferred or not all_claims_processed}
        except PermissionDeniedError:
            raise
        except Exception as exc:
            state = {**state, "status": "failed", "next_offset": offset,
                     "last_attempt_at": _utc_text(now), "last_error_code": _safe_error_code(exc)}
            self._store.save_aftersales_sync_state(account.channel_account_key, state,
                                                   context=context, write_gate=self._write_gate)
            return {"status": "failed", "last_error_code": state["last_error_code"]}

    def export_csv(self, context: ExecutionContext, account_key: str, *, kind: str = "orders", **filters: Any) -> str:
        account = self._require_account(context, account_key, "read")
        if kind not in {"orders", "items", "shipments", "aftersales"}:
            raise InvalidArgumentError("unsupported Sales export kind", details={"field": "kind", "reason": "invalid_value"})
        filters = dict(filters)
        filters.pop("page_size", None)
        filters.pop("page", None)
        workbench_only = filters.pop("workbench_only", False) if kind == "shipments" else False
        allowed_filters = {"date_from", "date_to", "date_field", "statuses", "payment_status",
                           "logistic_type", "bucket", "search", "needs_attention"}
        if kind == "aftersales":
            if context.actor.startswith("machine:"):
                raise PermissionDeniedError("Machine credentials cannot export aftersales", details={"reason": "machine_action_forbidden"})
            allowed_filters = {"date_from", "date_to", "statuses", "search", "needs_attention"}
            if set(filters) - allowed_filters:
                raise InvalidArgumentError("unsupported Sales export filter", details={"reason": "invalid_filter"})
            if not callable(getattr(self._store, "query_aftersales", None)):
                raise InvalidStateError("Sales aftersales is not configured", details={"reason": "aftersales_not_configured"})
            start, end = _validate_dates(filters.get("date_from"), filters.get("date_to"),
                                         self._now().astimezone(_SANTIAGO).date())
            statuses, search = _validate_filters(filters.get("statuses"), filters.get("search"), 1, 50)
            needs_attention = filters.get("needs_attention", False)
            if not isinstance(needs_attention, bool):
                raise InvalidArgumentError("needs_attention must be boolean", details={"field": "needs_attention", "reason": "invalid_type"})
            result = self._store.query_aftersales(account.channel_account_key, date_from=start, date_to=end,
                                                  statuses=statuses, search=search,
                                                  needs_attention=needs_attention, page=1,
                                                  page_size=_MAX_EXPORT_ROWS + 1, now=self._now())
            if result["total"] > _MAX_EXPORT_ROWS:
                raise InvalidArgumentError("CSV export exceeds 10,000 rows; narrow the filters", details={"reason": "export_limit"})
            return self._aftersales_csv(result["items"])
        if kind == "shipments":
            allowed_filters.discard("payment_status")
        if set(filters) - allowed_filters:
            raise InvalidArgumentError("unsupported Sales export filter", details={"reason": "invalid_filter"})
        start, end = _validate_dates(filters.get("date_from"), filters.get("date_to"),
                                     self._now().astimezone(_SANTIAGO).date())
        date_field = filters.get("date_field", "date_created")
        _validate_date_field(date_field)
        statuses, search = _validate_filters(filters.get("statuses"), filters.get("search"),
                                             1, 50, filters.get("bucket"))
        logistic_type = _optional_filter(filters.get("logistic_type"), "logistic_type")
        needs_attention = filters.get("needs_attention", False)
        if not isinstance(needs_attention, bool):
            raise InvalidArgumentError("needs_attention must be boolean", details={"field": "needs_attention", "reason": "invalid_type"})
        attention_filter = {"needs_attention": True} if needs_attention else {}
        if kind == "shipments":
            if not isinstance(workbench_only, bool):
                raise InvalidArgumentError("workbench_only must be boolean", details={"field": "workbench_only", "reason": "invalid_type"})
            result = self._store.query_shipments(account.channel_account_key, statuses=statuses,
                                                 workbench_only=workbench_only, date_from=start, date_to=end,
                                                 date_field=date_field, logistic_type=logistic_type,
                                                 bucket=filters.get("bucket"), search=search, page=1,
                                                 page_size=_MAX_EXPORT_ROWS + 1, now=self._now(),
                                                 **attention_filter)
        else:
            payment_status = _optional_filter(filters.get("payment_status"), "payment_status")
            result = self._store.query_orders(account.channel_account_key, date_from=start, date_to=end,
                                              date_field=date_field, statuses=statuses,
                                              payment_status=payment_status, logistic_type=logistic_type,
                                              bucket=filters.get("bucket"), search=search, page=1,
                                              page_size=_MAX_EXPORT_ROWS + 1, now=self._now(),
                                              **attention_filter)
        if result["total"] > _MAX_EXPORT_ROWS:
            raise InvalidArgumentError("CSV export exceeds 10,000 rows; narrow the filters", details={"reason": "export_limit"})
        items = list(result["items"])
        if kind == "shipments":
            result = self._with_contents_checks(result, self._now())
            result = self._project_shipment_collection(result, account.channel_account_key)
            items = list(result["items"])
            return self._shipments_csv(items)
        if kind == "items":
            result = self._project_order_collection(result)
            items = self._attach_discount_evidence(account.channel_account_key, result["items"])
            return self._items_csv(items)
        items = self._attach_discount_evidence(account.channel_account_key, items)
        output = io.StringIO(newline="")
        columns = ("order_id", "status", "date_created", "date_closed", "date_last_updated", "shipment_id",
                   "pack_id", "total_amount", "paid_amount", "currency_id", "payment_status", "item_count", "total_quantity",
                   "traffic_source", "discount_status", "discount_types", "discount_campaigns", "discount_order_level_amount")
        writer = csv.DictWriter(output, fieldnames=columns, lineterminator="\r\n")
        writer.writeheader()
        for order in items:
            payments = order.get("payments") or [{}]
            payment_status = ";".join(str(p.get("status", "")) for p in payments if isinstance(p, Mapping))
            row = {**order, "payment_status": payment_status, "item_count": len(order.get("item_rows", ())),
                   "total_quantity": sum(item.get("quantity", 0) for item in order.get("item_rows", ()))}
            evidence = order.get("sale_origin", {}).get("discounts", {}) if isinstance(order.get("sale_origin"), Mapping) else {}
            row.update(_discount_csv_fields(evidence))
            row["traffic_source"] = "unknown"
            writer.writerow({key: _csv_cell(row.get(key)) for key in columns})
        return output.getvalue()

    @staticmethod
    def _aftersales_csv(cases: Sequence[Mapping[str, Any]]) -> str:
        output = io.StringIO(newline="")
        columns = ("case_id", "claim_id", "type", "stage", "status", "reason_id", "title",
                   "problem", "date_created", "last_updated", "due_date", "action_responsible",
                   "order_ids", "claim_linked_returns_json", "fetch_status", "last_error_code")
        writer = csv.DictWriter(output, fieldnames=columns, lineterminator="\r\n")
        writer.writeheader()
        for case in cases:
            returns = case.get("returns", ())
            if not isinstance(returns, Sequence) or isinstance(returns, (str, bytes)):
                returns = ()
            row = dict(case)
            order_ids = case.get("order_ids", ())
            if not isinstance(order_ids, Sequence) or isinstance(order_ids, (str, bytes)):
                order_ids = [item.get("order_id") for item in case.get("orders", ())
                             if isinstance(item, Mapping) and item.get("order_id")]
            row["order_ids"] = ";".join(str(order_id) for order_id in order_ids if order_id is not None)
            # These are claim-linked references; the same return can appear on multiple claims.
            row["claim_linked_returns_json"] = json.dumps([
                {key: item.get(key) for key in ("return_id", "status", "status_money", "shipments", "orders")}
                for item in returns if isinstance(item, Mapping)
            ], ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            writer.writerow({key: _csv_cell(row.get(key)) for key in columns})
        return output.getvalue()

    @staticmethod
    def _items_csv(orders: Sequence[Mapping[str, Any]]) -> str:
        output = io.StringIO(newline="")
        columns = ("order_id", "status", "date_created", "shipment_id", "item_id", "variation_id",
                   "user_product_id", "seller_sku", "title", "quantity", "unit_price", "currency_id", "picture_url",
                   "internal_sku", "listing_key", "member_key", "packaging_id", "plan_id", "snapshot_seq",
                   "units_per_sale", "sale_quantity", "issue_quantity", "sale_occurred_at", "cost_status",
                   "cost_record_id", "unit_cost_amount", "cost_effective_at", "line_cost_amount",
                   "bundle_debit_status", "bundle_components_json", "traffic_source", "discount_status",
                   "discount_types", "discount_campaigns", "item_discount_amount", "discount_order_level_amount")
        writer = csv.DictWriter(output, fieldnames=columns, lineterminator="\r\n")
        writer.writeheader()
        for order in orders:
            inventory_status = order.get("inventory_status")
            inventory_items = (inventory_status.get("items", ())
                               if isinstance(inventory_status, Mapping) else ())
            if not isinstance(inventory_items, Sequence) or isinstance(inventory_items, (str, bytes)):
                inventory_items = ()
            inventory_by_identity = {
                (str(fact.get("item_id", "")), str(fact.get("variation_id") or "")): fact
                for fact in inventory_items if isinstance(fact, Mapping)
            }
            for item_index, item in enumerate(order.get("item_rows", ())):
                identity = (str(item.get("item_id", "")), str(item.get("variation_id") or ""))
                inventory_item = inventory_by_identity.get(identity, {})
                row = {**order, **item}
                for key in ("internal_sku", "listing_key", "member_key", "packaging_id", "plan_id",
                            "snapshot_seq", "units_per_sale", "issue_quantity", "sale_occurred_at",
                            "cost_status", "cost_record_id", "unit_cost_amount", "cost_effective_at",
                            "line_cost_amount"):
                    row[key] = inventory_item.get(key)
                row["sale_quantity"] = item.get("quantity")
                row["cost_status"] = inventory_item.get("cost_status") or "unknown"
                row["bundle_debit_status"] = inventory_item.get("bundle_debit_status")
                row["bundle_components_json"] = json.dumps(
                    inventory_item.get("bundle_components", []), ensure_ascii=False,
                    sort_keys=True, separators=(",", ":"), allow_nan=False,
                ) if inventory_item.get("bundle_facts") else ""
                origin = order.get("sale_origin", {}) if isinstance(order.get("sale_origin"), Mapping) else {}
                evidence = origin.get("discounts", {}) if isinstance(origin.get("discounts"), Mapping) else {}
                row.update(_discount_csv_fields(evidence))
                row["traffic_source"] = "unknown"
                allocations = evidence.get("items", ()) if isinstance(evidence, Mapping) else ()
                matches = [entry for entry in allocations if isinstance(entry, Mapping)
                           and str(entry.get("item_id")) == identity[0]
                           and entry.get("amount") is not None]
                row["item_discount_amount"] = ";".join(str(entry["amount"]) for entry in matches)
                if item_index > 0:
                    row["discount_order_level_amount"] = ""
                writer.writerow({key: _csv_cell(row.get(key)) for key in columns})
        return output.getvalue()

    def _attach_discount_evidence(self, account_key: str, orders: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        getter = getattr(self._store, "get_order_discount_evidence", None)
        output = []
        for order in orders:
            evidence = getter(account_key, str(order.get("order_id", "")), order.get("item_rows"), now=self._now()) if callable(getter) else {
                "status": "unknown", "offers": [], "items": [], "order_level": [], "last_error_code": None,
            }
            output.append({**order, "sale_origin": {"traffic_source": "unknown", "discounts": evidence}})
        return output

    @staticmethod
    def _shipments_csv(shipments: Sequence[Mapping[str, Any]]) -> str:
        output = io.StringIO(newline="")
        columns = ("shipment_id", "status", "substatus", "logistic_type", "mode", "tracking_number",
                   "tracking_method", "date_created", "last_updated", "expected_dispatch_date", "sla_status", "order_ids", "item_count",
                   "contents_status", "contents_checked_at", "contents_issues", "bundle_components_json")
        writer = csv.DictWriter(output, fieldnames=columns, lineterminator="\r\n")
        writer.writeheader()
        for shipment in shipments:
            row = {**shipment, "order_ids": ";".join(shipment.get("order_ids", ())),
                   "item_count": sum(item.get("quantity", 0) for item in shipment.get("item_rows", ())),
                   "contents_status": shipment.get("contents_check", {}).get("status", "unverified"),
                   "contents_checked_at": shipment.get("contents_check", {}).get("checked_at"),
                   "contents_issues": ";".join(shipment.get("contents_check", {}).get("issues", ())),
                   "bundle_components_json": json.dumps(
                       shipment.get("bundle_picking", []), ensure_ascii=False,
                       sort_keys=True, separators=(",", ":"), allow_nan=False,
                   )}
            writer.writerow({key: _csv_cell(row.get(key)) for key in columns})
        return output.getvalue()

    @metered("销售与售后", "下载面单")
    def labels(self, context: ExecutionContext, account_key: str, shipment_ids: Sequence[str]) -> bytes:
        account = self._require_account(context, account_key, "labels")
        if context.source is not Source.WEB:
            raise PermissionDeniedError("Shipment labels can only be downloaded from the web interface", details={"reason": "web_only"})
        if context.actor.startswith("machine:"):
            raise PermissionDeniedError("Machine credentials cannot download shipment labels", details={"reason": "machine_identity_forbidden"})
        if isinstance(shipment_ids, (str, bytes)) or not isinstance(shipment_ids, Sequence):
            raise InvalidArgumentError("shipment_ids must be a list", details={"field": "shipment_ids", "reason": "invalid_type"})
        ids = tuple(dict.fromkeys(_clean_token(value, "shipment_id") for value in shipment_ids))
        if not ids or len(ids) > _MAX_LABELS:
            raise InvalidArgumentError("Select between 1 and 50 shipments", details={"field": "shipment_ids", "reason": "invalid_count"})
        for shipment_id in ids:
            if self._store.load_shipment(account.channel_account_key, shipment_id) is None:
                raise NotFoundError("Shipment was not found for this account", details={"reason": "shipment_not_found"})
        now = self._now()
        self._write_gate.require_write_allowed(context, "sales.labels.download")
        try:
            payload = self._gateway.download_labels(account, ids)
            if not isinstance(payload, bytes) or not payload.startswith(b"%PDF-"):
                raise InvalidStateError("Shipment label response is invalid", details={"reason": "invalid_label_response"})
            current_account = self._accounts.get_account(account_key)
            if not self._enabled(current_account):
                raise NotFoundError("Sales account was not found", details={"reason": "account_not_found"})
            self._require_identity(context, "labels", account_key)
        except Exception as exc:
            event = self._label_event(context, account_key, ids, False, now)
            try:
                self._store.record_label_event(context, account_key, ids, False, now, event, write_gate=self._write_gate)
            except Exception:
                pass
            if isinstance(exc, (InvalidArgumentError, InvalidStateError, NotFoundError, PermissionDeniedError)):
                raise
            code = _safe_gateway_code(exc)
            raise InvalidStateError("Shipment labels could not be downloaded", details={"reason": code}) from exc
        event = self._label_event(context, account_key, ids, True, now)
        self._store.record_label_event(context, account_key, ids, True, now, event, write_gate=self._write_gate)
        return payload

    @metered("销售与售后", "销售增量同步")
    def sync_account(self, context: ExecutionContext, account_key: str) -> dict[str, Any]:
        account = self._require_account(context, account_key, "sync")
        self._write_gate.require_write_allowed(context, "sales.sync")
        now = self._now()
        state = self._store.get_sync_state(account_key) or {}
        now_text = _utc_text(now)
        if state.get("window_end") and state.get("status") in {"running", "failed"}:
            window_start, window_end = str(state["window_start"]), str(state["window_end"])
            offset = int(state.get("next_offset", 0))
            updated_since = state.get("updated_since")
            initial = bool(state.get("initial", False))
            state = {**state, "status": "running", "last_attempt_at": now_text}
        else:
            coverage_start = state.get("coverage_start") or (now.astimezone(_SANTIAGO).date() - timedelta(days=89)).isoformat()
            floor = date.fromisoformat(str(coverage_start))
            window_start = _utc_text(datetime.combine(floor, datetime_time.min, tzinfo=_SANTIAGO))
            window_end = now_text
            offset = 0
            initial = not bool(state.get("last_success_at"))
            watermark = state.get("watermark")
            updated_since = _overlap_timestamp(watermark) if watermark else None
            state = {**state, "window_start": window_start, "window_end": window_end, "next_offset": 0,
                     "updated_since": updated_since, "initial": initial, "status": "running", "last_attempt_at": now_text,
                     "coverage_start": str(coverage_start)}
            self._store.save_sync_state(account_key, state, context=context, write_gate=self._write_gate)
        if state.get("status") != "running":
            state = {**state, "status": "running", "last_attempt_at": now_text}
            self._store.save_sync_state(account_key, state, context=context, write_gate=self._write_gate)

        completed = False
        fetched_count = 0
        pages = 0
        sync_started = time.monotonic()
        try:
            while pages < _MAX_SYNC_PAGES:
                self._require_account(context, account_key, "sync")
                response = self._gateway.fetch_orders(account, date_from=window_start, date_to=window_end,
                                                      offset=offset, limit=_SYNC_PAGE_SIZE,
                                                      updated_since=None if initial else updated_since)
                orders, paging = _normalize_page(response, account_key)
                if not orders and isinstance(paging.get("total"), int) and offset < paging["total"]:
                    raise InvalidStateError("Sales sync returned an empty page before the reported end", details={"reason": "incomplete_page"})
                self._store.upsert_orders(account_key, orders, now, context=context, write_gate=self._write_gate)
                fetched_count += len(orders)
                pages += 1
                total = paging.get("total")
                has_more = (offset + len(orders) < total) if isinstance(total, int) and not isinstance(total, bool) else len(orders) >= _SYNC_PAGE_SIZE
                offset += len(orders)
                state = {**state, "next_offset": offset, "status": "running", "last_attempt_at": now_text,
                         "last_error_code": None}
                if not has_more:
                    completed = True
                    break
                self._store.save_sync_state(account_key, state, context=context, write_gate=self._write_gate)
            # Search results can omit personal/forwarding fields; bounded detail
            # refresh fills the private archive independently of public reads.
            for order_id in self._store.list_orders_requiring_detail(
                    account_key, now=now, limit=_MAX_ORDER_DETAIL_REFRESH):
                if self._budget_exhausted(sync_started):
                    break
                self._require_account(context, account_key, "sync")
                try:
                    detail_response = self._gateway.get_order(account, order_id)
                except Exception as detail_error:
                    self._store.record_order_archive_refresh_failure(
                        account_key, order_id, self._now(), _safe_error_code(detail_error),
                        context=context, write_gate=self._write_gate)
                    continue
                try:
                    detailed_order = _normalize_order(detail_response, account_key)
                except Exception as detail_error:
                    self._store.record_order_archive_refresh_failure(
                        account_key, order_id, self._now(), _safe_error_code(detail_error),
                        context=context, write_gate=self._write_gate)
                    continue
                snapshot = detailed_order.get("_sales_raw_snapshot")
                if (detailed_order.get("order_id") != order_id or not isinstance(snapshot, Mapping)
                        or snapshot.get("source") != "order_detail"):
                    self._store.record_order_archive_refresh_failure(
                        account_key, order_id, self._now(), "invalid_detail_response",
                        context=context, write_gate=self._write_gate)
                    continue
                self._store.upsert_orders(account_key, [detailed_order], self._now(),
                                          context=context, write_gate=self._write_gate)
            # Shipment work runs on every scheduler turn, including during a large resumable order backfill.
            stale_before = _utc_text(now - timedelta(minutes=5))
            shipment_ids = self._store.list_shipments_to_refresh(account_key, limit=_MAX_SHIPMENT_REFRESH, stale_before=stale_before)
            shipment_error_code = None
            shipment_attempted = False
            for shipment_id in shipment_ids:
                if self._budget_exhausted(sync_started):
                    break
                self._require_account(context, account_key, "sync")
                shipment_attempted = True
                try:
                    raw_shipment = self._gateway.fetch_shipment(account, shipment_id)
                    shipment = _normalize_shipment(raw_shipment, account_key, shipment_id)
                except Exception as shipment_error:
                    shipment_error_code = _safe_error_code(shipment_error)
                    self._store.record_shipment_refresh_failure(
                        account_key, shipment_id, now, now + timedelta(minutes=15), shipment_error_code,
                        context=context, write_gate=self._write_gate)
                else:
                    self._store.upsert_shipment(account_key, shipment, now, context=context, write_gate=self._write_gate)
                    try:
                        raw_manifest = self._gateway.fetch_shipment_items(account, shipment_id)
                        manifest = _normalize_shipment_contents(raw_manifest)
                    except Exception as contents_error:
                        code = _safe_error_code(contents_error)
                        details = getattr(contents_error, "details", {})
                        reason = details.get("reason") if isinstance(details, Mapping) else None
                        outcome = "invalid" if code in {
                            "invalid_contents_response", "incomplete_contents_response", "invalid_contents",
                            "invalid_identifier", "shipment_not_owned", "invalid_item_id", "invalid_variation_id",
                            "invalid_quantity", "invalid_value",
                        } or reason == "invalid_contents" else "unavailable"
                        self._store.record_shipment_contents(
                            account_key, shipment_id, manifest=None, outcome=outcome, observed_at=None,
                            attempted_at=now, context=context, write_gate=self._write_gate)
                    else:
                        self._store.record_shipment_contents(
                            account_key, shipment_id, manifest=manifest, outcome="available", observed_at=self._now(),
                            attempted_at=now, context=context, write_gate=self._write_gate)
            self._refresh_order_discounts(context, account, account_key, now, sync_started)
            remaining_shipments = self._store.shipment_refresh_remaining(account_key, stale_before)
            if not self._budget_exhausted(sync_started):
                self._cache_pictures(context, account, now, sync_started)
            if completed:
                state = {**state, "status": "complete", "next_offset": 0, "window_end": None,
                         "updated_since": None, "watermark": window_end, "last_success_at": now_text,
                         "coverage_start": state.get("coverage_start", window_start), "coverage_end": window_end,
                         "initial": False, "last_error_code": None}
            else:
                state = {**state, "status": "running", "next_offset": offset}
            state = {**state, "shipment_refresh_at": now_text if shipment_attempted else state.get("shipment_refresh_at"),
                     "shipment_refresh_complete": not remaining_shipments,
                     "shipment_last_error_code": (shipment_error_code or state.get("shipment_last_error_code")) if remaining_shipments else None}
            self._store.save_sync_state(account_key, state, context=context, write_gate=self._write_gate)
        except Exception as exc:
            state = {**state, "status": "failed", "next_offset": offset,
                     "last_attempt_at": now_text, "last_error_code": _safe_error_code(exc)}
            self._store.save_sync_state(account_key, state, context=context, write_gate=self._write_gate)
            raise
        result = {"channel_account_key": account_key, "status": "complete" if completed else "in_progress",
                  "pages": pages, "orders_seen": fetched_count, "next_offset": 0 if completed else offset,
                  "coverage": self._store.sync_coverage(account_key)}
        if callable(getattr(self._gateway, "search_aftersales", None)):
            # Keep aftersales failure isolated from the already completed order/shipment sync.
            try:
                sync = self.sync_aftersales_account(context, account_key, page_size=20)
                counts = getattr(self._store, "stage_counts", None)
                if callable(counts):
                    stages = counts(account_key)
                    sync["account_stages"] = stages
                    sync["details_complete"] = (stages["recorded"] == stages["detail_ok"] ==
                        stages["returns_ok"] + stages.get("returns_not_applicable", 0))
                result["aftersales"] = sync
            except PermissionDeniedError:
                raise
            except Exception as exc:
                result["aftersales"] = {"status": "failed", "last_error_code": _safe_error_code(exc)}
        else:
            result["aftersales"] = {"status": "unknown", "last_error_code": "aftersales_not_configured"}
        return result

    @metered("销售与售后", "刷新订单")
    def refresh_order(self, context: ExecutionContext, account_key: str, order_id: str) -> dict[str, Any]:
        """Refresh one seller-owned detail before internal inventory reconciliation."""
        self._require_admin(context)
        account = self._require_account(context, account_key, "sync")
        order = _clean_token(order_id, "order_id")
        self._write_gate.require_write_allowed(context, "sales.sync")
        try:
            response = self._gateway.get_order(account, order)
            normalized = _normalize_order(response, account.channel_account_key)
            snapshot = normalized.get("_sales_raw_snapshot")
            if (normalized["order_id"] != order or not isinstance(snapshot, Mapping)
                    or snapshot.get("source") != "order_detail"):
                raise InvalidStateError("Order detail could not be verified", details={"reason": "invalid_detail_response"})
        except Exception:
            self._record_order_refresh_failure(context, account.channel_account_key, order,
                                               "order_refresh_failed")
            raise
        self._store.upsert_orders(account.channel_account_key, [normalized], self._now(),
                                  context=context, write_gate=self._write_gate)
        shipment_complete = False
        if normalized.get("shipment_id"):
            shipment_id = normalized["shipment_id"]
            try:
                response = self._gateway.fetch_shipment(account, shipment_id)
                shipment = _normalize_shipment(response, account.channel_account_key, shipment_id)
                shipment_snapshot = shipment.get("_sales_raw_snapshot")
                if not isinstance(shipment_snapshot, Mapping) or shipment_snapshot.get("source") != "shipment_detail":
                    raise InvalidStateError("Shipment detail could not be verified", details={"reason": "invalid_detail_response"})
            except Exception:
                self._record_order_refresh_failure(context, account.channel_account_key, order,
                                                   "shipment_refresh_failed")
                raise
            self._store.upsert_shipment(account.channel_account_key, shipment, self._now(),
                                        context=context, write_gate=self._write_gate)
            shipment_complete = shipment_snapshot.get("complete") is True
        return {"order_id": order, "archive_complete": snapshot.get("complete") is True,
                "shipment_complete": shipment_complete}

    def _record_order_refresh_failure(self, context: ExecutionContext, account_key: str,
                                      order_id: str, error_code: str) -> None:
        """Best-effort retry metadata without replacing the original upstream/validation error."""
        try:
            if self._store.get_order(account_key, order_id) is None:
                return
            self._store.record_order_archive_refresh_failure(
                account_key, order_id, self._now(), error_code,
                context=context, write_gate=self._write_gate)
        except Exception:
            # Missing rows and failed gates must never mask the original refresh failure.
            return

    def grant_machine_account(self, context: ExecutionContext, actor: str, account_key: str, enabled: bool, *,
                              expected_revision: int, idempotency_key: str) -> dict[str, Any]:
        self._require_admin(context)
        self._write_gate.require_write_allowed(context, "sales.machine_access.manage")
        actor_key = _clean_token(actor, "actor")
        if re.fullmatch(r"machine:mc_[A-Za-z0-9_-]{13,61}", actor_key) is None:
            raise InvalidArgumentError("actor must use a machine credential id", details={"field": "actor", "reason": "invalid_machine_actor"})
        if not isinstance(enabled, bool):
            raise InvalidArgumentError("enabled must be boolean", details={"field": "enabled", "reason": "invalid_type"})
        revision = _validate_int(expected_revision, "expected_revision", 0, 2**31 - 1)
        idem = _clean_token(idempotency_key, "idempotency_key")
        now = self._now()
        from hashlib import sha256
        import json
        request = {"actor": actor_key, "account_key": account_key, "enabled": enabled, "expected_revision": revision}
        fingerprint = sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        event = AuditEvent.from_context(context, event_id=self._event_id_factory(),
                                        action="sales.machine_access.grant" if enabled else "sales.machine_access.revoke",
                                        object_type="sales.machine_account_grant", object_id=f"{actor_key}:{account_key}",
                                        result=AuditResult.SUCCESS,
                                        change_summary={"active": enabled, "revision": revision + 1}, occurred_at=now)
        return self._store.set_machine_account_grant(context=context, actor=actor_key, account_key=account_key,
                                                     enabled=enabled, expected_revision=revision,
                                                     idempotency_key=idem, fingerprint=fingerprint,
                                                     event=event, occurred_at=now, write_gate=self._write_gate)

    def list_machine_account_grants(self, context: ExecutionContext, credential_id: str | None = None) -> list[dict[str, Any]]:
        self._require_admin(context)
        if credential_id is not None and re.fullmatch(r"mc_[A-Za-z0-9_-]{13,61}", credential_id) is None:
            raise InvalidArgumentError("credential_id is invalid", details={"field": "credential_id", "reason": "invalid_value"})
        return self._store.list_machine_account_grants(credential_id)

    def _now(self) -> datetime:
        return ensure_aware_datetime(self._clock(), field="clock")

    def _label_event(self, context: ExecutionContext, account_key: str, shipment_ids: Sequence[str],
                     success: bool, occurred_at: datetime) -> AuditEvent:
        return AuditEvent.from_context(context, event_id=self._event_id_factory(),
                                       action="sales.labels.download", object_type="sales.shipment_labels",
                                       object_id=account_key, result=AuditResult.SUCCESS if success else AuditResult.FAILURE,
                                       change_summary={"shipment_count": len(shipment_ids)},
                                       reason=None if success else "download_failed", occurred_at=occurred_at)

    @staticmethod
    def _with_contents_checks(result: Mapping[str, Any], now: datetime) -> dict[str, Any]:
        projected = dict(result)
        projected["items"] = [SalesService._with_contents_check(item, now) for item in result.get("items", ())]
        return projected

    @staticmethod
    def _with_contents_check(shipment: Mapping[str, Any], now: datetime) -> dict[str, Any]:
        projected = dict(shipment)
        observation = projected.pop("_contents_observation", None)
        contents_orders = projected.pop("_contents_orders", projected.get("orders", ()))
        local_item_rows = projected.get("item_rows", ())
        local_lines = _aggregate_contents(local_item_rows)
        local_count = len(local_item_rows) if isinstance(local_item_rows, Sequence) else 0
        checked_at = None
        platform_count = None
        issues: set[str] = set()
        if not isinstance(observation, Mapping):
            status = "unverified"
        else:
            checked_at = observation.get("observed_at")
            outcome = observation.get("last_outcome")
            manifest = observation.get("manifest")
            if outcome != "available" or not isinstance(manifest, list):
                status = "unavailable"
                issues.add("contents_invalid" if outcome == "invalid" else "contents_unavailable")
            else:
                platform_lines = _aggregate_contents(manifest)
                platform_count = len(manifest)
                if not local_lines:
                    issues.add("local_items_missing")
                if set(local_lines) != set(platform_lines):
                    issues.add("item_mismatch")
                if any(local_lines.get(key) != platform_lines.get(key)
                       for key in local_lines.keys() & platform_lines.keys()):
                    issues.add("quantity_mismatch")
                for order in contents_orders:
                    order_status = str(order.get("status", "")).lower()
                    if order_status in {"cancelled", "canceled"}:
                        issues.add("order_cancelled")
                    payments = order.get("payments", ())
                    payment_statuses = [str(payment.get("status", "")).lower()
                                        for payment in payments if isinstance(payment, Mapping)]
                    paid = order_status == "paid" and (
                        not payment_statuses or all(value in {"approved", "accredited"} for value in payment_statuses)
                    )
                    if not paid:
                        issues.add("order_not_paid")
                observed = _parse_aware_timestamp(checked_at)
                if observed is None or observed > now or now - observed > _CONTENTS_STALE_AFTER:
                    issues.add("contents_stale")
                    status = "stale"
                else:
                    status = "mismatch" if issues else "complete"
        issue_order = ("contents_unavailable", "contents_invalid", "item_mismatch", "quantity_mismatch",
                       "local_items_missing", "order_not_paid", "order_cancelled", "contents_stale")
        projected["contents_check"] = {
            "status": status, "checked_at": checked_at, "platform_line_count": platform_count,
            "local_line_count": local_count, "issues": [code for code in issue_order if code in issues],
        }
        return projected

    def _cache_pictures(self, context: ExecutionContext, account: ChannelAccount, now: datetime,
                        sync_started: float) -> None:
        for _ in range(_MAX_PICTURE_REFRESH):
            if self._budget_exhausted(sync_started):
                return
            candidate = self._store.list_picture_candidate(account.channel_account_key, now)
            if candidate is None:
                return
            item_id, variation_id = candidate
            url = None
            try:
                image = self._gateway.fetch_item_picture(account, item_id, variation_id)
                if isinstance(image, Mapping):
                    raw_url = image.get("secure_url") or image.get("url")
                    if isinstance(raw_url, str) and raw_url.startswith("https://") and len(raw_url) <= 2048:
                        url = raw_url
            except Exception:
                pass
            self._store.save_item_picture(account.channel_account_key, item_id, variation_id, url, now,
                                          context=context, write_gate=self._write_gate)

    @staticmethod
    def _budget_exhausted(started: float) -> bool:
        return time.monotonic() - started >= _SYNC_BUDGET_SECONDS

    def _refresh_order_discounts(self, context: ExecutionContext, account: ChannelAccount,
                                 account_key: str, now: datetime, sync_started: float) -> None:
        fetch = getattr(self._gateway, "fetch_order_discounts", None)
        list_due = getattr(self._store, "list_orders_requiring_discounts", None)
        record = getattr(self._store, "record_order_discounts", None)
        if not all(callable(value) for value in (fetch, list_due, record)):
            return
        order_ids = list_due(account_key, stale_before=now - timedelta(hours=24),
                             failed_before=now - timedelta(minutes=5),
                             limit=_MAX_ORDER_DISCOUNT_REFRESH)
        for order_id in order_ids:
            if self._budget_exhausted(sync_started):
                break
            self._require_account(context, account_key, "sync")
            observed_at = self._now()
            try:
                result = fetch(account, order_id)
                if (not isinstance(result, Mapping)
                        or result.get("account_key") != account_key
                        or str(result.get("order_id")) != str(order_id)
                        or "response" not in result):
                    raise InvalidStateError("Sales discount response identity is invalid",
                                            details={"reason": "discount_identity_mismatch"})
                response = result["response"]
            except Exception as exc:
                record(account_key, order_id, response=None, observed_at=observed_at,
                       error_code=_safe_error_code(exc), context=context, write_gate=self._write_gate)
                continue
            record(account_key, order_id, response=response, observed_at=observed_at,
                   context=context, write_gate=self._write_gate)

    def _require_account(self, context: ExecutionContext, account_key: str, action: str) -> ChannelAccount:
        self._require_identity(context, action, account_key)
        account = self._accounts.get_account(account_key)
        if not self._enabled(account):
            raise NotFoundError("Sales account was not found", details={"reason": "account_not_found"})
        return account

    def _require_identity(self, context: ExecutionContext, action: str, account_key: str | None) -> None:
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError("context must be an ExecutionContext", details={"field": "context", "reason": "invalid_type"})
        if context.source is Source.WORKER:
            if action == "sync" and context.actor == "system:sales_sync":
                return
            raise PermissionDeniedError("Sales worker context is limited to scheduled sync", details={"reason": "unsupported_source"})
        if context.source not in (Source.WEB, Source.CLI) or context.source is Source.CLI and action == "labels":
            raise PermissionDeniedError("Sales user operations require an interactive web or CLI context", details={"reason": "unsupported_source"})
        if action == "labels" and context.source is not Source.WEB:
            raise PermissionDeniedError("Shipment labels are web only", details={"reason": "web_only"})
        from ..system.product_access import ProductReadContext, sales_reader
        if isinstance(context, ProductReadContext):
            if action != "read" or not sales_reader(context, account_key):
                raise PermissionDeniedError("商品查询未获该店铺读取授权")
            if self._authorize is not None:
                self._authorize(context, account_key or "", action)
            return
        if context.actor.startswith("machine:"):
            if action != "read":
                raise PermissionDeniedError("Machine credentials cannot perform this Sales action", details={"reason": "machine_action_forbidden"})
            if action == "labels":
                raise PermissionDeniedError("Machine credentials cannot download shipment labels", details={"reason": "machine_identity_forbidden"})
            if not context.has_capability(Capability.READ) or not context.has_capability(Capability.PRODUCT_WRITE):
                raise PermissionDeniedError("Sales machine access requires Editor or higher", details={"reason": "insufficient_capability"})
            if account_key is None:
                return
            if not self._store.machine_can_access(context.actor, account_key):
                raise PermissionDeniedError("Machine credential has no Sales account grant", details={"reason": "account_access_denied"})
            return
        if action == "manage_access":
            self._require_admin(context)
            return
        if not (context.has_capability(Capability.ADMIN) or (
            context.has_capability(Capability.READ) and context.has_capability(Capability.PRODUCT_WRITE)
        )):
            raise PermissionDeniedError("Sales access requires Editor, Publisher, or Admin", details={"reason": "insufficient_capability"})
        if self._authorize is not None:
            self._authorize(context, account_key or "", action)

    @staticmethod
    def _enabled(account: object) -> bool:
        return isinstance(account, ChannelAccount) and account.channel is Channel.MERCADO_LIBRE and account.status is ChannelAccountStatus.ENABLED

    @staticmethod
    def _require_admin(context: ExecutionContext) -> None:
        if not isinstance(context, ExecutionContext) or context.source is not Source.CLI or not context.has_capability(Capability.ADMIN):
            raise PermissionDeniedError("Sales account access management requires CLI Admin", details={"reason": "admin_required"})

    def _authorized(self, context: ExecutionContext, account_key: str, action: str) -> bool:
        try:
            self._require_identity(context, action, account_key)
            return True
        except PermissionDeniedError:
            return False


def _normalize_page(value: object, account_key: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if not isinstance(value, Mapping) or not isinstance(value.get("orders"), Sequence) or isinstance(value.get("orders"), (str, bytes)):
        raise InvalidStateError("Sales response is invalid", details={"reason": "invalid_response"})
    paging = value.get("paging", {})
    if not isinstance(paging, Mapping):
        raise InvalidStateError("Sales pagination is invalid", details={"reason": "invalid_paging"})
    total = paging.get("total")
    if total is not None and (isinstance(total, bool) or not isinstance(total, int) or total < 0):
        raise InvalidStateError("Sales pagination is invalid", details={"reason": "invalid_paging"})
    return [_normalize_order(row, account_key) for row in value["orders"]], {"total": total}


def _normalize_aftersales_page(value: object, account_key: str, offset: int,
                               limit: int) -> tuple[list[dict[str, Any]], int, bool]:
    if not isinstance(value, Mapping) or not isinstance(value.get("items"), Sequence) or isinstance(value.get("items"), (str, bytes)):
        raise InvalidStateError("Aftersales search response is invalid", details={"reason": "invalid_aftersales_response"})
    paging = value.get("paging")
    if not isinstance(paging, Mapping):
        raise InvalidStateError("Aftersales paging is invalid", details={"reason": "invalid_aftersales_paging"})
    total, response_offset = paging.get("total"), paging.get("offset")
    if isinstance(total, bool) or not isinstance(total, int) or total < 0 or response_offset != offset or len(value["items"]) > limit:
        raise InvalidStateError("Aftersales paging is invalid", details={"reason": "invalid_aftersales_paging"})
    claims, seen = [], set()
    for item in value["items"]:
        if not isinstance(item, Mapping) or item.get("account_key") != account_key:
            raise InvalidStateError("Aftersales row is invalid", details={"reason": "invalid_aftersales_row"})
        claim_id = _clean_token(item.get("claim_id"), "claim_id")
        if claim_id in seen:
            raise InvalidStateError("Aftersales page contains a duplicate claim", details={"reason": "duplicate_claim"})
        seen.add(claim_id)
        projection = item.get("projection")
        if not isinstance(projection, Mapping) or projection.get("claim_id") != claim_id:
            raise InvalidStateError("Aftersales projection is invalid", details={"reason": "invalid_aftersales_row"})
        clean = {key: _safe_text(projection.get(key)) for key in
                 ("resource", "resource_id", "type", "stage", "status", "title", "description", "problem")}
        if not clean["resource"] or not clean["resource_id"]:
            raise InvalidStateError("Aftersales resource is invalid", details={"reason": "invalid_aftersales_row"})
        clean.update({"claim_id": claim_id, "reason_id": _optional_token(projection.get("reason_id"), "reason_id"),
                      "date_created": _timestamp(projection.get("date_created")),
                      "last_updated": _timestamp(projection.get("last_updated")),
                      "due_date": _timestamp(projection.get("due_date")),
                      "action_responsible": _safe_text(projection.get("action_responsible")) or None,
                      "urgent": projection.get("urgent") is True, "returns": [], "orders": []})
        order_ids = projection.get("order_ids", ())
        if not isinstance(order_ids, Sequence) or isinstance(order_ids, (str, bytes)):
            raise InvalidStateError("Aftersales order links are invalid", details={"reason": "invalid_aftersales_row"})
        clean_order_ids = list(dict.fromkeys(_clean_token(value, "order_id") for value in order_ids))
        private = item.get("_aftersales_snapshots", ())
        if not isinstance(private, Sequence) or isinstance(private, (str, bytes)):
            raise InvalidStateError("Aftersales snapshot is invalid", details={"reason": "invalid_aftersales_row"})
        case = {"account_key": account_key, "claim_id": claim_id,
                "resource": clean["resource"], "resource_id": clean["resource_id"],
                "type": _safe_text(item.get("type")) or clean["type"],
                "status": clean["status"], "date_created": clean["date_created"],
                "last_updated": clean["last_updated"], "needs_attention": False,
                "fetch_status": "partial", "last_error_code": None,
                "projection": {**clean, "order_ids": clean_order_ids},
                "_aftersales_snapshots": list(private)}
        claims.append(case)
    return claims, total, value.get("complete") is True


def _call_aftersales_gateway(function: Callable[..., Any], *args: Any,
                             deadline: float, **kwargs: Any) -> Any:
    """Pass the shared wall-clock deadline when supported, preserving older fakes."""
    try:
        parameters = inspect.signature(function).parameters.values()
        supports_deadline = any(parameter.name == "deadline" or parameter.kind is inspect.Parameter.VAR_KEYWORD
                                for parameter in parameters)
    except (TypeError, ValueError):
        supports_deadline = False
    if supports_deadline:
        kwargs["deadline"] = deadline
    return function(*args, **kwargs)


def _merge_aftersales_detail(case: dict[str, Any], value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping) or value.get("claim_id") != case["claim_id"] or not isinstance(value.get("fields"), Mapping):
        raise InvalidStateError("Aftersales detail is invalid", details={"reason": "invalid_aftersales_detail"})
    projection = case["projection"]
    fields = value["fields"]
    for key in ("action_responsible", "title", "description", "problem"):
        if key in fields:
            projection[key] = _safe_text(fields.get(key)) or None
    for key in ("due_date", "last_updated"):
        if key in fields:
            projection[key] = _timestamp(fields.get(key))
    for key in ("status", "stage"):
        if key in fields and fields.get(key) is not None:
            projection[key] = _safe_text(fields.get(key))
    if "reason_id" in fields:
        projection["reason_id"] = _optional_token(fields.get("reason_id"), "reason_id")
    snapshot = value.get("snapshot")
    if not isinstance(snapshot, Mapping):
        raise InvalidStateError("Aftersales detail snapshot is invalid", details={"reason": "invalid_aftersales_detail"})
    case["_aftersales_snapshots"].append(snapshot)
    case["status"] = projection.get("status", case["status"])
    case["last_updated"] = projection.get("last_updated", case["last_updated"])
    if value.get("complete") is True and snapshot.get("complete") is True:
        case["fetch_status"] = "complete"
        case["last_error_code"] = None
    else:
        case["fetch_status"] = "partial"
        case["last_error_code"] = "incomplete_detail_response"
    return case


def _merge_aftersales_returns(case: dict[str, Any], value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not isinstance(value.get("returns"), Sequence) or isinstance(value.get("returns"), (str, bytes)):
        raise InvalidStateError("Aftersales returns are invalid", details={"reason": "invalid_aftersales_returns"})
    snapshots = value.get("snapshots")
    if not isinstance(snapshots, Sequence) or isinstance(snapshots, (str, bytes)) or any(not isinstance(item, Mapping) for item in snapshots):
        raise InvalidStateError("Aftersales returns snapshot is invalid", details={"reason": "invalid_aftersales_returns"})
    returns, order_ids, seen_returns = [], list(case["projection"].get("order_ids", ())), set()
    for entry in value["returns"]:
        if not isinstance(entry, Mapping):
            raise InvalidStateError("Aftersales return is invalid", details={"reason": "invalid_aftersales_returns"})
        return_id = _clean_token(entry.get("return_id"), "return_id")
        orders = entry.get("orders", ())
        if not isinstance(orders, Sequence) or isinstance(orders, (str, bytes)):
            raise InvalidStateError("Aftersales return orders are invalid", details={"reason": "invalid_aftersales_returns"})
        clean_orders = []
        for order in orders:
            if not isinstance(order, Mapping):
                raise InvalidStateError("Aftersales return order is invalid", details={"reason": "invalid_aftersales_returns"})
            order_id = _clean_token(order.get("order_id"), "order_id")
            order_ids.append(order_id)
            clean_orders.append({"order_id": order_id, "item_id": _clean_token(order.get("item_id"), "item_id"),
                                 "variation_id": _optional_token(order.get("variation_id"), "variation_id"),
                                 "total_quantity": _validate_int(order.get("total_quantity"), "total_quantity", 0, 1_000_000),
                                 "return_quantity": _validate_int(order.get("return_quantity"), "return_quantity", 0, 1_000_000),
                                 "context_type": _safe_text(order.get("context_type")) or None})
        # A single reverse shipment can cover several order lines.
        signature = (return_id, tuple(sorted((line["order_id"], line["item_id"],
                     line["variation_id"] or "", line["return_quantity"]) for line in clean_orders)))
        if signature in seen_returns:
            continue
        seen_returns.add(signature)
        shipments = entry.get("shipments", ())
        if not isinstance(shipments, Sequence) or isinstance(shipments, (str, bytes)):
            raise InvalidStateError("Aftersales return shipments are invalid", details={"reason": "invalid_aftersales_returns"})
        clean_shipments = [{"id": _clean_token(item.get("id"), "shipment_id"), "status": _safe_text(item.get("status"))}
                           for item in shipments if isinstance(item, Mapping) and item.get("id") is not None]
        returns.append({"return_id": return_id, "status": _safe_text(entry.get("status")),
                        "status_money": _safe_text(entry.get("status_money")) or None,
                        "shipments": clean_shipments, "orders": clean_orders})
    case["projection"]["returns"] = returns
    case["projection"]["order_ids"] = list(dict.fromkeys(order_ids))
    case["_aftersales_snapshots"].extend(snapshots)
    if value.get("complete") is not True or any(item.get("complete") is not True for item in snapshots):
        case["fetch_status"] = "partial"
        case["last_error_code"] = "incomplete_returns_response"
    elif case.get("fetch_status") == "complete":
        case["fetch_status"] = "complete"
    else:
        case["fetch_status"] = "partial"
    return case


def _normalize_order(value: object, account_key: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise InvalidStateError("Sales order is invalid", details={"reason": "invalid_order"})
    order_id = _clean_token(value.get("order_id"), "order_id")
    raw_items = value.get("item_rows", ())
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
        raise InvalidStateError("Sales order items are invalid", details={"reason": "invalid_order"})
    items = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            raise InvalidStateError("Sales order item is invalid", details={"reason": "invalid_order"})
        item_id = _clean_item_id(item.get("item_id"), "item_id")
        attrs = item.get("variation_attributes", ()) or ()
        if not isinstance(attrs, Sequence) or isinstance(attrs, (str, bytes)):
            raise InvalidStateError("Sales variation attributes are invalid", details={"reason": "invalid_order"})
        clean_attrs = [{"name": _safe_text(attr.get("name")), "value_name": _safe_text(attr.get("value_name"))}
                       for attr in attrs if isinstance(attr, Mapping)]
        items.append({"item_id": item_id, "variation_id": _optional_token(item.get("variation_id"), "variation_id"),
                      "user_product_id": _optional_token(item.get("user_product_id"), "user_product_id"),
                      "seller_sku": _safe_text(item.get("seller_sku")), "title": _safe_text(item.get("title")),
                      "quantity": _quantity(item.get("quantity", 0)), "unit_price": _money(item.get("unit_price")),
                      "currency_id": _safe_text(item.get("currency_id")), "variation_attributes": clean_attrs})
    payments_raw = value.get("payments", ()) or ()
    if not isinstance(payments_raw, Sequence) or isinstance(payments_raw, (str, bytes)):
        raise InvalidStateError("Sales payments are invalid", details={"reason": "invalid_order"})
    payments = [{"status": _safe_text(p.get("status")), "status_detail": _safe_text(p.get("status_detail"))}
                for p in payments_raw if isinstance(p, Mapping)]
    raw_warnings = value.get("warnings", ()) or ()
    if not isinstance(raw_warnings, Sequence) or isinstance(raw_warnings, (str, bytes)):
        raise InvalidStateError("Sales order warnings are invalid", details={"reason": "invalid_order"})
    warnings = [warning for warning in raw_warnings if warning == "shipment_association_unavailable"]
    normalized = {"order_id": order_id, "account_key": account_key, "item_rows": items, "warnings": warnings,
            "status": _safe_text(value.get("status")), "date_created": _timestamp(value.get("date_created")),
            "date_closed": _timestamp(value.get("date_closed")), "date_last_updated": _timestamp(value.get("date_last_updated")),
            "total_amount": _money(value.get("total_amount")), "paid_amount": _money(value.get("paid_amount")),
            "currency_id": _safe_text(value.get("currency_id")), "payments": payments,
            "shipment_id": _optional_token(value.get("shipment_id"), "shipment_id"),
            "pack_id": _optional_token(value.get("pack_id"), "pack_id")}
    snapshot = _normalize_raw_snapshot(value.get("_sales_raw_snapshot"), "order", account_key, order_id,
                                       "date_last_updated")
    if snapshot is not None:
        normalized["_sales_raw_snapshot"] = snapshot
    return normalized


def _normalize_shipment(value: object, account_key: str, shipment_id: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise InvalidStateError("Shipment response is invalid", details={"reason": "invalid_shipment"})
    history = value.get("history", ()) or ()
    if not isinstance(history, Sequence) or isinstance(history, (str, bytes)):
        raise InvalidStateError("Shipment history is invalid", details={"reason": "invalid_shipment"})
    clean_history = []
    for event in history:
        if isinstance(event, Mapping):
            clean_history.append({"status": _safe_text(event.get("status")), "substatus": _safe_text(event.get("substatus")),
                                  "date": _timestamp(event.get("date"))})
    normalized = {"shipment_id": shipment_id, "account_key": account_key,
            "status": _safe_text(value.get("status")), "substatus": _safe_text(value.get("substatus")),
            "logistic_type": _safe_text(value.get("logistic_type")), "mode": _safe_text(value.get("mode")),
            "tracking_number": _safe_text(value.get("tracking_number")), "tracking_method": _safe_text(value.get("tracking_method")),
            "date_created": _timestamp(value.get("date_created")), "last_updated": _timestamp(value.get("last_updated")),
            "expected_dispatch_date": _timestamp(value.get("expected_dispatch_date")),
            "sla_status": _safe_text(value.get("sla_status")), "history": clean_history}
    snapshot = _normalize_raw_snapshot(value.get("_sales_raw_snapshot"), "shipment", account_key, shipment_id,
                                       "last_updated")
    if snapshot is not None:
        normalized["_sales_raw_snapshot"] = snapshot
    return normalized


def _normalize_raw_snapshot(value: object, resource_kind: str, account_key: str, resource_id: str,
                            upstream_updated_field: str) -> dict[str, Any] | None:
    """Validate the private gateway-to-store envelope without exposing it in projections."""
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) != {
            "account_key", "resource_kind", "resource_id", "payload", "upstream_updated_at",
            "auxiliary_responses", "source", "complete"}:
        raise InvalidStateError("Sales archive snapshot is invalid", details={"reason": "invalid_archive_snapshot"})
    payload = value.get("payload")
    upstream = value.get("upstream_updated_at")
    auxiliary = value.get("auxiliary_responses")
    source = value.get("source")
    complete = value.get("complete")
    payload_id = payload.get("id") if isinstance(payload, Mapping) else None
    if isinstance(payload_id, int) and not isinstance(payload_id, bool):
        payload_id = str(payload_id)
    expected_sources = {"order": {"orders_search", "order_detail"}, "shipment": {"shipment_detail"}}
    expected_upstream = payload.get(upstream_updated_field) if isinstance(payload, Mapping) else None
    if resource_kind == "order" and expected_upstream is None and isinstance(payload, Mapping):
        expected_upstream = payload.get("last_updated")
    if (value.get("account_key") != account_key or value.get("resource_kind") != resource_kind
            or value.get("resource_id") != resource_id or not isinstance(payload, Mapping)
            or not isinstance(auxiliary, Mapping)
            or set(auxiliary) - ({"history", "sla"} if resource_kind == "shipment" else set())
            or source not in expected_sources[resource_kind] or not isinstance(complete, bool)
            or (resource_kind == "order" and source == "orders_search" and complete)
            or payload_id != resource_id
            or (upstream is not None and not isinstance(upstream, str))
            or upstream != expected_upstream):
        raise InvalidStateError("Sales archive snapshot is invalid", details={"reason": "invalid_archive_snapshot"})
    return {"account_key": account_key, "resource_kind": resource_kind, "resource_id": resource_id,
            "payload": payload, "upstream_updated_at": upstream,
            "auxiliary_responses": dict(auxiliary), "source": source, "complete": complete}


def _normalize_shipment_contents(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or len(value) > 1000:
        raise InvalidStateError("Shipment contents are invalid", details={"reason": "invalid_contents"})
    lines = []
    for row in value:
        if not isinstance(row, Mapping):
            raise InvalidStateError("Shipment contents are invalid", details={"reason": "invalid_contents"})
        item_id = _clean_item_id(row.get("item_id"), "item_id")
        variation_id = _optional_token(row.get("variation_id"), "variation_id")
        quantity = row.get("quantity")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise InvalidStateError("Shipment contents are invalid", details={"reason": "invalid_contents"})
        lines.append({"item_id": item_id, "variation_id": variation_id, "quantity": quantity})
    return sorted(lines, key=lambda line: (line["item_id"], line["variation_id"] or ""))


def _aggregate_contents(rows: object, *, require_positive: bool = False) -> dict[tuple[str, str | None], int]:
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        raise InvalidStateError("Stored shipment contents are invalid", details={"reason": "invalid_contents"})
    aggregate: dict[tuple[str, str | None], int] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise InvalidStateError("Stored shipment contents are invalid", details={"reason": "invalid_contents"})
        item_id = row.get("item_id")
        variation_id = row.get("variation_id")
        quantity = row.get("quantity")
        if (not isinstance(item_id, str) or _ITEM_ID_RE.fullmatch(item_id) is None
                or (variation_id is not None and (not isinstance(variation_id, str) or _TOKEN_RE.fullmatch(variation_id) is None))
                or isinstance(quantity, bool) or not isinstance(quantity, int)
                or quantity < (1 if require_positive else 0)):
            raise InvalidStateError("Stored shipment contents are invalid", details={"reason": "invalid_contents"})
        key = (item_id, variation_id)
        aggregate[key] = aggregate.get(key, 0) + quantity
    return aggregate


def _parse_aware_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None


def _validate_dates(date_from: str | None, date_to: str | None, today: date) -> tuple[str | None, str | None]:
    values = []
    for field, value in (("date_from", date_from), ("date_to", date_to)):
        if value is None:
            values.append(None)
            continue
        if not isinstance(value, str):
            raise InvalidArgumentError("dates must use ISO format", details={"field": field, "reason": "invalid_type"})
        try:
            parsed = date.fromisoformat(value)
        except ValueError as exc:
            raise InvalidArgumentError("dates must use ISO format", details={"field": field, "reason": "invalid_value"}) from exc
        if parsed.isoformat() != value or parsed > today:
            raise InvalidArgumentError("dates must be ISO dates that are not in the future", details={"field": field, "reason": "invalid_value"})
        values.append(value)
    start, end = values
    if start and end and start > end:
        raise InvalidArgumentError("date range is invalid", details={"field": "date", "reason": "invalid_range"})
    return start, end


def _validate_filters(statuses: Sequence[str] | None, search: str | None, page: int, page_size: int,
                      bucket: str | None = None) -> tuple[list[str] | None, str | None]:
    if statuses is None:
        clean_statuses = None
    elif isinstance(statuses, (str, bytes)) or not isinstance(statuses, Sequence) or len(statuses) > 30:
        raise InvalidArgumentError("statuses must be a bounded list", details={"field": "statuses", "reason": "invalid_type"})
    else:
        clean_statuses = list(dict.fromkeys(_clean_token(item, "statuses") for item in statuses))
    if search is not None and (not isinstance(search, str) or len(search.strip()) > 128):
        raise InvalidArgumentError("search must be at most 128 characters", details={"field": "search", "reason": "invalid_value"})
    query = search.strip() if search and search.strip() else None
    if bucket is not None and bucket not in {"all", "pending", "awaiting_shipment", "in_transit", "due_soon", "overdue", "attention", "completed", "unknown"}:
        raise InvalidArgumentError("bucket is invalid", details={"field": "bucket", "reason": "invalid_value"})
    _validate_int(page, "page", 1, 100_000)
    _validate_int(page_size, "page_size", 1, _MAX_PAGE_SIZE)
    return clean_statuses, query


def _validate_date_field(value: object) -> None:
    if value not in {"date_created", "date_closed"}:
        raise InvalidArgumentError("date_field must be date_created or date_closed", details={"field": "date_field", "reason": "invalid_value"})


def _optional_filter(value: object, field: str) -> str | None:
    if value is None or value == "" or value == "all":
        return None
    if not isinstance(value, str) or len(value) > 100:
        raise InvalidArgumentError(f"{field} is invalid", details={"field": field, "reason": "invalid_value"})
    return value.strip()


def _validate_int(value: object, field: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise InvalidArgumentError(f"{field} is out of range", details={"field": field, "reason": "out_of_range"})
    return value


def _clean_token(value: object, field: str) -> str:
    if not isinstance(value, str) or _TOKEN_RE.fullmatch(value.strip()) is None:
        raise InvalidArgumentError(f"{field} is invalid", details={"field": field, "reason": "invalid_token"})
    return value.strip()


def _clean_item_id(value: object, field: str) -> str:
    if not isinstance(value, str) or _ITEM_ID_RE.fullmatch(value.strip()) is None:
        raise InvalidArgumentError(f"{field} is invalid", details={"field": field, "reason": "invalid_token"})
    return value.strip()


def _optional_token(value: object, field: str) -> str | None:
    return None if value is None or value == "" else _clean_token(value, field)


def _safe_text(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, (str, int, float, Decimal)) or isinstance(value, bool):
        return ""
    return str(value)[:1000]


def _discount_csv_fields(evidence: object) -> dict[str, str]:
    if not isinstance(evidence, Mapping):
        evidence = {}
    offers = evidence.get("offers", ())
    offers = [offer for offer in offers if isinstance(offer, Mapping)] if isinstance(offers, Sequence) and not isinstance(offers, (str, bytes)) else []
    status = str(evidence.get("status") or "unknown")
    if status == "stale":
        display_status = "stale"
    elif status != "complete":
        display_status = "unknown"
    elif offers:
        display_status = "discount_evidence_returned"
    else:
        display_status = "no_discount_evidence_returned"
    types = list(dict.fromkeys(str(offer["type"]) for offer in offers if offer.get("type")))
    campaigns = list(dict.fromkeys(str(offer.get("campaign") or offer.get("offer_id"))
                                   for offer in offers if offer.get("campaign") or offer.get("offer_id")))
    order_level = evidence.get("order_level", ())
    amounts = [str(entry["amount"]) for entry in order_level
               if isinstance(entry, Mapping) and entry.get("amount") is not None] \
        if isinstance(order_level, Sequence) and not isinstance(order_level, (str, bytes)) else []
    return {"discount_status": display_status, "discount_types": ";".join(types),
            "discount_campaigns": ";".join(campaigns),
            "discount_order_level_amount": ";".join(amounts)}


def _money(value: object) -> str | None:
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise InvalidStateError("Sales amount is invalid", details={"reason": "invalid_amount"})
    if not amount.is_finite() or abs(amount) > Decimal("999999999999999"):
        raise InvalidStateError("Sales amount is invalid", details={"reason": "invalid_amount"})
    return format(amount, "f")


def _quantity(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise InvalidStateError("Sales quantity is invalid", details={"reason": "invalid_quantity"})
    try:
        parsed = Decimal(str(value))
        if not parsed.is_finite() or parsed != parsed.to_integral_value():
            raise InvalidOperation
        quantity = int(parsed)
    except (InvalidOperation, ValueError, TypeError):
        raise InvalidStateError("Sales quantity is invalid", details={"reason": "invalid_quantity"})
    if quantity < 0 or quantity > 1_000_000:
        raise InvalidStateError("Sales quantity is invalid", details={"reason": "invalid_quantity"})
    return quantity


def _timestamp(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return _utc_text(parsed)


def _overlap_timestamp(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return _utc_text(parsed - timedelta(minutes=5))


def _utc_text(value: datetime) -> str:
    aware = ensure_aware_datetime(value, field="timestamp")
    return aware.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


def _safe_error_code(error: Exception) -> str:
    code = getattr(error, "code", None)
    return code if isinstance(code, str) and _TOKEN_RE.fullmatch(code) else "sync_failed"


def _safe_gateway_code(error: Exception) -> str:
    allowed = {"label_not_ready", "upstream_forbidden", "timeout", "ownership_denied"}
    code = getattr(error, "code", None)
    if code is None and isinstance(getattr(error, "details", None), Mapping):
        code = error.details.get("reason") or error.details.get("code")
    return code if isinstance(code, str) and code in allowed else "label_download_failed"


__all__ = ["SalesService", "SalesAccounts", "SalesGateway", "SalesStore"]
