"""Atomic SQLite implementation of the internal Sales inventory fulfilment port."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.contracts import (
    ConfigurationError,
    ConflictError,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.inventory.contracts import (
    InventoryAdjustmentLine,
    InventoryAdjustmentRequest,
    MovementType,
)
from commerce_ops.application.sales.inventory import (
    SalesInventoryResult,
    SalesOrderProofDiagnostic,
    SalesInventoryService,
    SalesInventoryWriteGate,
)
from commerce_ops.application.sales.bundle_facts import SalesBundleFacts
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite._time import decode_datetime, encode_datetime
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.inventory_repository import (
    _KIND_ADJUSTMENT,
    _derive_balance_movement,
    _insert_movement,
    _insert_operation,
    _operation_fingerprint,
    _read_strict_balance,
    _require_schema as _require_inventory_schema,
    _upsert_balance,
    SQLiteInventoryLedgerRepository,
)
from commerce_ops.infrastructure.sqlite.allocation_repository import _allocation_rows_for_sku
from commerce_ops.infrastructure.sqlite.channel_repository import resolve_confirmed_bundle_mapping

_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z")
_REFUND_SIGNAL_RE = re.compile(r"refund|charge.?back|return|reclaim|cancel|canceled|cancelled", re.I)
_ALLOWED_LOGISTICS = frozenset({"self_service", "cross_docking", "drop_off", "xd_drop_off"})


def _storage_error() -> ConfigurationError:
    return ConfigurationError("Sales inventory storage is unavailable", details={"reason": "storage_unavailable"})


def _token(value: object, field: str) -> str:
    if not isinstance(value, str) or _TOKEN_RE.fullmatch(value.strip()) is None:
        raise InvalidArgumentError("Sales inventory identity is invalid", details={"field": field, "reason": "invalid_token"})
    return value.strip()


def _hash_doc(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _strict_json(value: object) -> object:
    def reject_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, item in pairs:
            if key in result:
                raise ValueError("duplicate stored key")
            result[key] = item
        return result

    if not isinstance(value, str):
        raise ValueError("stored JSON must be text")
    return json.loads(value, object_pairs_hook=reject_duplicates, parse_constant=lambda _x: (_ for _ in ()).throw(ValueError("non-finite JSON")))


def _parse_items(value: object) -> tuple[dict[str, Any], ...]:
    decoded = _strict_json(value)
    if not isinstance(decoded, list):
        raise ValueError("stored items must be an array")
    items: list[dict[str, Any]] = []
    for item in decoded:
        if not isinstance(item, dict):
            raise ValueError("stored item must be an object")
        item_id = _token(item.get("item_id"), "item_id")
        variation = item.get("variation_id")
        variation_id = "" if variation is None else _token(variation, "variation_id")
        quantity = item.get("quantity")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
            raise ValueError("stored quantity is invalid")
        items.append({"item_id": item_id, "variation_id": variation_id, "quantity": quantity})
    return tuple(items)


def _parse_payments(value: object) -> tuple[dict[str, str], ...]:
    decoded = _strict_json(value)
    if not isinstance(decoded, list):
        raise ValueError("stored payments must be an array")
    result: list[dict[str, str]] = []
    for item in decoded:
        if not isinstance(item, dict):
            raise ValueError("stored payment must be an object")
        result.append({"status": str(item.get("status", "")).strip().lower(),
                       "status_detail": str(item.get("status_detail", "")).strip().lower()})
    return tuple(result)


def _source_order_fingerprint(items: tuple[dict[str, Any], ...]) -> tuple[str, bool]:
    facts = sorted((item["item_id"], item["variation_id"], item["quantity"]) for item in items)
    identities = [(item, variation) for item, variation, _quantity in facts]
    duplicate = any(count > 1 for count in Counter(identities).values())
    return _hash_doc(facts), duplicate


def _item_fact_fingerprint(*, account: str, order: str, item: str, variation: str,
                           quantity: int, sku: str, units_per_sale: int) -> str:
    return _hash_doc([account, order, item, variation, quantity, sku, units_per_sale])


class SQLiteSalesInventoryRepository:
    """Commits stock movement, fulfilment ledger, and audit in one IMMEDIATE tx."""

    def __init__(self, database: SQLiteDatabase, audit_repository: SQLiteAuditEventRepository | None = None,
                 binding_resolver: object | None = None, *, track_local_stock: bool = True):
        if not isinstance(database, SQLiteDatabase):
            raise InvalidArgumentError("Sales inventory repository requires SQLiteDatabase", details={"reason": "invalid_type"})
        if binding_resolver is not None and not callable(getattr(binding_resolver, "resolve_member", None)):
            raise InvalidArgumentError("Sales listing binding resolver is invalid", details={"reason": "dependency_invalid"})
        if not isinstance(track_local_stock, bool):
            raise InvalidArgumentError("track_local_stock must be boolean")
        self._track_local_stock = track_local_stock
        self._database = database
        self._audit = audit_repository or SQLiteAuditEventRepository(database)
        self._ledger_identity = SQLiteInventoryLedgerRepository(database)
        self._binding_resolver = binding_resolver

    def process_order(
        self,
        context: ExecutionContext,
        account_key: str,
        order_id: str,
        *,
        write_gate: SalesInventoryWriteGate,
        clock: Callable[[], datetime],
        audit_event_factory: Callable[[str, Mapping[str, Any], datetime], AuditEvent],
    ) -> SalesInventoryResult:
        account = _token(account_key, "account_key")
        order = _token(order_id, "order_id")
        if not callable(getattr(write_gate, "require_write_allowed_in_transaction", None)):
            raise InvalidArgumentError("transactional write gate is invalid", details={"reason": "dependency_invalid"})
        if not callable(clock) or not callable(audit_event_factory):
            raise InvalidArgumentError("Sales inventory factory is invalid", details={"reason": "dependency_invalid"})
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                _require_inventory_schema(conn)
                _require_sales_inventory_schema(conn)
                write_gate.require_write_allowed_in_transaction(context, "sales.inventory.process", conn)
                account_row = conn.execute(
                    "SELECT channel,status FROM channel_accounts WHERE channel_account_key=?", (account,)
                ).fetchone()
                if account_row is None:
                    raise NotFoundError("Sales account does not exist", details={"field": "account_key", "reason": "not_found"})
                if account_row[0] != "mercado_libre" or account_row[1] != "enabled":
                    raise PermissionDeniedError("Sales inventory requires an enabled Mercado Libre account", details={"reason": "account_not_enabled"})
                order_row = conn.execute(
                    "SELECT status,date_created,date_closed,date_last_updated,shipment_id,item_rows_json,payments_json"
                    " FROM sales_orders WHERE account_key=? AND order_id=?", (account, order)
                ).fetchone()
                if order_row is None:
                    raise NotFoundError("Sales order does not exist", details={"field": "order_id", "reason": "not_found"})
                sale_occurred_at = _sale_time(order_row["date_closed"], order_row["date_created"])
                sale_time = datetime.fromisoformat(sale_occurred_at) if sale_occurred_at is not None else None
                try:
                    items = _parse_items(order_row["item_rows_json"])
                    payments = _parse_payments(order_row["payments_json"])
                except (ValueError, TypeError, InvalidArgumentError) as exc:
                    raise InvalidStateError("Stored Sales order cannot be safely evaluated", details={"reason": "corrupt_sales_order"}) from exc
                source_fingerprint, duplicate_identity = _source_order_fingerprint(items)
                now = clock()
                updated_at = encode_datetime(now)
                order_hash = _hash_doc([account, order])
                prior_order = conn.execute(
                    "SELECT source_fingerprint,status FROM sales_inventory_orders WHERE account_key=? AND order_id=?",
                    (account, order),
                ).fetchone()
                if prior_order is not None and prior_order[0] != source_fingerprint:
                    last_observation_id = _latest_order_observation_id(conn, account, order)
                    conn.execute(
                        "UPDATE sales_inventory_orders SET status='needs_review',reason_code='source_changed',last_observation_id=?,updated_at=?"
                        " WHERE account_key=? AND order_id=?", (last_observation_id, updated_at, account, order)
                    )
                    conn.execute(
                        "UPDATE sales_inventory_order_items SET status='needs_review',reason_code='source_changed',updated_at=?"
                        " WHERE account_key=? AND order_id=?", (updated_at, account, order)
                    )
                    result = self._result(conn, account, order, "needs_review")
                    self._append_audit(conn, audit_event_factory, order_hash, result, now)
                    return result
                if prior_order is None:
                    conn.execute(
                        "INSERT INTO sales_inventory_orders(account_key,order_id,source_fingerprint,status,reason_code,created_at,updated_at)"
                        " VALUES(?,?,?,'pending','evaluation_pending',?,?)",
                        (account, order, source_fingerprint, updated_at, updated_at),
                    )

                shipment = None
                shipment_id = order_row["shipment_id"]
                if shipment_id:
                    shipment = conn.execute(
                        "SELECT status,substatus,logistic_type,mode,last_updated FROM sales_shipments WHERE account_key=? AND shipment_id=?",
                        (account, shipment_id),
                    ).fetchone()
                proof_reason, raw_order = _recent_order_detail_proof(
                    conn, account=account, order=order,
                    current_status=order_row["status"],
                    current_updated_at=order_row["date_last_updated"],
                    current_items=items, current_payments=payments, now=now,
                )
                shipment_proof_reason = None
                if shipment is not None and shipment_id:
                    shipment_proof_reason = _recent_shipment_detail_proof(
                        conn, account=account, shipment_id=str(shipment_id),
                        current_shipment=shipment, now=now,
                    )
                order_eligibility = _order_eligibility(
                    order_row["status"], payments, shipment, raw_order=raw_order
                )
                if sale_time is None:
                    order_eligibility = ("needs_review", "sale_time_unavailable")
                elif proof_reason is not None and order_eligibility[0] != "needs_review":
                    order_eligibility = ("pending", proof_reason)
                elif shipment_proof_reason is not None and order_eligibility[0] != "needs_review":
                    order_eligibility = ("pending", shipment_proof_reason)
                if duplicate_identity and sale_time is not None:
                    order_eligibility = ("pending", "duplicate_item_identity")

                before = self._state_signature(conn, account, order)
                bundle_facts_before = _bundle_fact_count(conn, account, order)
                for item in items:
                    identity = (account, order, item["item_id"], item["variation_id"])
                    occurrences = sum(1 for other in items
                                      if other["item_id"] == item["item_id"]
                                      and other["variation_id"] == item["variation_id"])
                    prior_item = conn.execute(
                        "SELECT source_fingerprint,internal_sku,units_per_sale,source_quantity,status,operation_id"
                        " FROM sales_inventory_order_items WHERE account_key=? AND order_id=? AND item_id=? AND variation_id=?",
                        identity,
                    ).fetchone()
                    if prior_item is not None and prior_item[5] is not None:
                        # A completed sale keeps its original mapping and cost facts.
                        # Later channel/package edits never rewrite a frozen order.
                        if order_eligibility[0] == "needs_review":
                            self._set_item_state(conn, identity, "needs_review", order_eligibility[1], updated_at)
                        continue
                    if sale_time is None:
                        self._upsert_pending(conn, identity, prior_item, item["quantity"],
                                             None, None, None,
                                             ("needs_review", "sale_time_unavailable"), updated_at)
                        continue
                    if self._process_bundle_order_item(
                        conn, account=account, order=order, item=item,
                        identity=identity, prior_item=prior_item, occurrences=occurrences,
                        eligibility=order_eligibility,
                        sale_time=sale_occurred_at,
                        now=now, updated_at=updated_at,
                    ):
                        continue
                    mapping, mapping_reason = _map_listing_member(
                        conn, account=account, item_id=item["item_id"],
                        variation_id=item["variation_id"],
                        sale_time=sale_time, binding_resolver=self._binding_resolver,
                    )
                    if mapping is None:
                        self._upsert_pending(conn, identity, prior_item, item["quantity"],
                                             None, None, None,
                                             ("pending", mapping_reason or "listing_unmapped"), updated_at)
                        continue
                    sku = mapping["internal_sku"]
                    units_per_sale = mapping["units_per_sale"]
                    mapping_fingerprint = _hash_doc([
                        mapping["listing_key"], mapping["member_key"], mapping["packaging_id"],
                        mapping["plan_id"], mapping["snapshot_seq"], units_per_sale,
                        mapping.get("binding_version_id"), mapping.get("binding_effective_at"),
                        mapping.get("batch_binding_version_id"), mapping.get("batch_binding_effective_at"),
                    ])
                    pending_mapping_kwargs = {
                        "packaging": mapping,
                        "sale_occurred_at": sale_occurred_at,
                        "mapping_fingerprint": mapping_fingerprint,
                    }
                    fact = _item_fact_fingerprint(account=account, order=order,
                                                  item=item["item_id"], variation=item["variation_id"],
                                                  quantity=item["quantity"], sku=sku,
                                                  units_per_sale=units_per_sale)
                    if prior_item is not None and prior_item[0] is not None and prior_item[0] != fact:
                        self._set_item_state(conn, identity, "needs_review", "source_changed", updated_at)
                        continue
                    if prior_item is not None and prior_item[5] is not None:
                        if order_eligibility[0] == "needs_review":
                            self._set_item_state(conn, identity, "needs_review", order_eligibility[1], updated_at)
                        continue
                    if occurrences != 1:
                        self._upsert_pending(conn, identity, prior_item, item["quantity"],
                                             fact, sku, units_per_sale,
                                             ("pending", "duplicate_item_identity"), updated_at,
                                             **pending_mapping_kwargs)
                        continue
                    if order_eligibility[0] != "eligible":
                        self._upsert_pending(conn, identity, prior_item, item["quantity"],
                                             fact, sku, units_per_sale, order_eligibility, updated_at,
                                             **pending_mapping_kwargs)
                        continue
                    if item["quantity"] <= 0:
                        self._upsert_pending(conn, identity, prior_item, item["quantity"],
                                             fact, sku, units_per_sale,
                                             ("pending", "invalid_quantity"), updated_at,
                                             **pending_mapping_kwargs)
                        continue
                    issue_quantity = item["quantity"] * units_per_sale
                    if not self._track_local_stock:
                        # Keep immutable sales composition and historical cost evidence,
                        # without treating retired local balances as channel availability.
                        cost_snapshot = _sale_cost(conn, sku, sale_occurred_at, issue_quantity)
                        self._upsert_pending(
                            conn, identity, prior_item, item["quantity"], fact, sku, units_per_sale,
                            ("applied", "cost_recorded"), updated_at,
                            operation_id=f"sales_cost_{_hash_doc(list(identity))}",
                            applied_at=updated_at, packaging=mapping,
                            sale_occurred_at=sale_occurred_at, cost=cost_snapshot,
                            mapping_fingerprint=mapping_fingerprint,
                        )
                        continue
                    blocker = _inventory_sync_blocker(conn, sku)
                    if blocker:
                        self._upsert_pending(conn, identity, prior_item, item["quantity"],
                                             fact, sku, units_per_sale,
                                             ("pending", blocker), updated_at,
                                             **pending_mapping_kwargs)
                        continue
                    balance = _read_strict_balance(conn, sku)
                    if balance is None:
                        self._upsert_pending(conn, identity, prior_item, item["quantity"],
                                             fact, sku, units_per_sale,
                                             ("pending", "inventory_not_initialized"), updated_at,
                                             **pending_mapping_kwargs)
                        continue
                    if issue_quantity > balance.on_hand:
                        self._upsert_pending(conn, identity, prior_item, item["quantity"],
                                             fact, sku, units_per_sale,
                                             ("pending", "insufficient_stock"), updated_at,
                                             **pending_mapping_kwargs)
                        continue
                    occupied = sum(row.total_exposure_quantity for row in _allocation_rows_for_sku(conn, sku))
                    resulting_on_hand = balance.on_hand - issue_quantity
                    if resulting_on_hand < occupied:
                        self._upsert_pending(conn, identity, prior_item, item["quantity"],
                                             fact, sku, units_per_sale,
                                             ("pending", "occupancy_floor"), updated_at,
                                             **pending_mapping_kwargs)
                        continue
                    cost_snapshot = _sale_cost(conn, sku, sale_occurred_at, issue_quantity)
                    self._apply_item_movement(
                        conn, context=context, account=account, order=order,
                        item_id=item["item_id"], variation_id=item["variation_id"],
                        quantity=item["quantity"], sku=sku, units_per_sale=units_per_sale,
                        occurred_at=now,
                        expected_revision=balance.revision,
                    )
                    self._upsert_pending(conn, identity, prior_item, item["quantity"],
                                         fact, sku, units_per_sale,
                                         ("applied", "deducted"), updated_at,
                                         issue_quantity=issue_quantity,
                                         operation_id=f"sales_sale_{_hash_doc(list(identity))}",
                                         applied_at=updated_at,
                                         packaging=mapping,
                                         sale_occurred_at=sale_occurred_at,
                                         cost=cost_snapshot,
                                         mapping_fingerprint=mapping_fingerprint)

                counts = self._state_counts(conn, account, order)
                order_status = _overall_status(counts)
                order_reason = _overall_reason(counts)
                if order_reason == "deducted" and conn.execute(
                    "SELECT 1 FROM sales_inventory_order_items WHERE account_key=? AND order_id=? "
                    "AND reason_code='cost_recorded' LIMIT 1", (account, order),
                ).fetchone() is not None:
                    order_reason = "processed"
                last_observation_id = _latest_order_observation_id(conn, account, order)
                conn.execute(
                    "UPDATE sales_inventory_orders SET status=?,reason_code=?,last_observation_id=?,updated_at=? WHERE account_key=? AND order_id=?",
                    (order_status, order_reason, last_observation_id, updated_at, account, order),
                )
                result = SalesInventoryResult(account, order, order_status,
                                              counts["applied"], counts["pending"], counts["needs_review"])
                if (before != self._state_signature(conn, account, order) or prior_order is None
                        or bundle_facts_before != _bundle_fact_count(conn, account, order)):
                    self._append_audit(conn, audit_event_factory, order_hash, result, now)
                return result
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _process_bundle_order_item(
        self,
        conn: sqlite3.Connection,
        *,
        account: str,
        order: str,
        item: Mapping[str, Any],
        identity: tuple[str, str, str, str],
        prior_item: sqlite3.Row | None,
        occurrences: int,
        eligibility: tuple[str, str],
        sale_time: str | None,
        now: datetime,
        updated_at: str,
    ) -> bool:
        """Handle a confirmed fixed bundle within the enclosing order transaction."""
        if not _confirmed_bundle_mapping_schema_available(conn):
            return False
        facts_row = _load_bundle_fact_row(conn, identity)
        facts: SalesBundleFacts | None = None
        mapping: Mapping[str, object] | None = None
        if facts_row is not None:
            facts, mapping = _decode_bundle_fact_row(facts_row, identity, item["quantity"])
        else:
            try:
                mapping = resolve_confirmed_bundle_mapping(
                    conn, account, item["item_id"], item["variation_id"] or None,
                    binding_resolver=self._binding_resolver, as_of=(datetime.fromisoformat(sale_time) if sale_time else None),
                )
            except ConflictError as exc:
                reason = exc.details.get("reason") if isinstance(exc.details, Mapping) else None
                safe_reason = reason if isinstance(reason, str) and re.fullmatch(r"[a-z0-9_]{1,80}", reason) else "conflict"
                _upsert_pending_bundle(
                    self._upsert_pending, conn, identity, prior_item, item["quantity"],
                    ("pending", f"bundle_mapping_{safe_reason}"), updated_at,
                )
                return True
            if mapping is None:
                return False

        if not _fixed_bundle_sales_schema_available(conn):
            _upsert_pending_bundle(self._upsert_pending, conn, identity, prior_item, item["quantity"],
                                   ("pending", "bundle_sales_schema_unavailable"), updated_at,
                                   mapping=mapping)
            return True
        if occurrences != 1:
            _upsert_pending_bundle(self._upsert_pending, conn, identity, prior_item, item["quantity"],
                                   ("pending", "duplicate_item_identity"), updated_at,
                                   mapping=mapping)
            return True
        if eligibility[0] != "eligible":
            _upsert_pending_bundle(self._upsert_pending, conn, identity, prior_item, item["quantity"], eligibility,
                                   updated_at, mapping=mapping, facts=facts, sale_time=sale_time)
            return True
        quantity = item["quantity"]
        if quantity <= 0:
            _upsert_pending_bundle(self._upsert_pending, conn, identity, prior_item, quantity,
                                   ("pending", "invalid_quantity"), updated_at,
                                   mapping=mapping, facts=facts, sale_time=sale_time)
            return True

        if facts is None:
            assert mapping is not None
            facts = self._create_bundle_facts(conn, mapping, quantity, sale_time)
            mapping = dict(mapping)
            mapping["mapping_fingerprint"] = _hash_doc([
                mapping.get("mapping_fingerprint"), facts.fingerprint,
                mapping.get("hero_sha256"), mapping.get("detail_sha256s", []),
            ])
            _upsert_pending_bundle(self._upsert_pending, conn, identity, prior_item, quantity,
                                   ("pending", "evaluation_pending"), updated_at,
                                   mapping=mapping, facts=facts, sale_time=sale_time)
            _insert_bundle_fact_row(conn, identity, facts, mapping, quantity, updated_at)
        else:
            assert mapping is not None
        if not self._track_local_stock:
            _upsert_pending_bundle(
                self._upsert_pending, conn, identity, _fetch_inventory_item(conn, identity), quantity,
                ("applied", "cost_recorded"), updated_at, mapping=mapping, facts=facts,
                sale_time=sale_time, operation_id=f"sales_bundle_cost_{_hash_doc(list(identity))}",
                applied_at=updated_at,
            )
            return True
        required = facts.required_inventory
        balances: dict[str, Any] = {}
        failure: str | None = None
        for sku, issue_quantity in sorted(required.items()):
            blocker = _inventory_sync_blocker(conn, sku)
            if blocker is not None:
                failure = blocker
                break
            balance = _read_strict_balance(conn, sku)
            if balance is None:
                failure = "inventory_not_initialized"
                break
            occupied = sum(row.total_exposure_quantity for row in _allocation_rows_for_sku(conn, sku))
            if issue_quantity > balance.on_hand:
                failure = "insufficient_stock"
                break
            if balance.on_hand - issue_quantity < occupied:
                failure = "occupancy_floor"
                break
            balances[sku] = balance
        if failure is not None:
            _upsert_pending_bundle(self._upsert_pending, conn, identity, _fetch_inventory_item(conn, identity), quantity,
                                   ("pending", failure), updated_at, mapping=mapping,
                                   facts=facts, sale_time=sale_time)
            return True

        for sku, issue_quantity in sorted(required.items()):
            self._apply_bundle_component_movement(
                conn, account=account, order=order, item_id=item["item_id"],
                variation_id=item["variation_id"], sku=sku,
                issue_quantity=issue_quantity, occurred_at=now,
                expected_revision=balances[sku].revision,
            )
        _upsert_pending_bundle(
            self._upsert_pending, conn, identity, _fetch_inventory_item(conn, identity), quantity,
            ("applied", "deducted"), updated_at, mapping=mapping, facts=facts,
            sale_time=sale_time,
            operation_id=f"sales_bundle_sale_{_hash_doc(list(identity))}",
            applied_at=updated_at,
        )
        return True

    @staticmethod
    def _create_bundle_facts(
        conn: sqlite3.Connection,
        mapping: Mapping[str, object],
        quantity: int,
        sale_time: str | None,
    ) -> SalesBundleFacts:
        try:
            costs: dict[str, object] = {}
            for component in mapping["components"]:  # type: ignore[index]
                sku = str(component["internal_sku"])
                part_quantity = int(component["quantity"])
                cost = _sale_cost(conn, sku, sale_time, part_quantity * quantity)
                costs[sku] = None if cost["cost_status"] != "known" else {
                    "cost_record_id": cost["cost_record_id"],
                    "effective_at": cost["cost_effective_at"],
                    "amount_clp": cost["unit_cost_amount"],
                }
            return SalesBundleFacts.create(
                sale_identity=mapping["sale_identity"],
                packaging_id=mapping["packaging_id"],
                packaging_version=mapping["packaging_version"],
                name=mapping["packaging_name"],
                components=mapping["components"],
                sold_quantity=quantity,
                listing_key=mapping["listing_key"],
                member_key=mapping["member_key"],
                plan_id=mapping["plan_id"],
                snapshot_seq=mapping["snapshot_seq"],
                component_costs=costs,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidStateError("Confirmed fixed-bundle mapping cannot be safely evaluated",
                                    details={"reason": "invalid_bundle_mapping"}) from exc

    def _apply_bundle_component_movement(
        self,
        conn: sqlite3.Connection,
        *,
        account: str,
        order: str,
        item_id: str,
        variation_id: str,
        sku: str,
        issue_quantity: int,
        occurred_at: datetime,
        expected_revision: int,
    ) -> None:
        component_digest = _hash_doc([account, order, item_id, variation_id, sku])
        operation_id = f"sales_bundle_{component_digest}"
        request = InventoryAdjustmentRequest(
            operation_id=operation_id,
            actor_id="system:sales_inventory",
            reason="销售固定组合订单扣库",
            idempotency_key=operation_id,
            occurred_at=occurred_at,
            lines=(InventoryAdjustmentLine(
                internal_sku=sku,
                movement_type=MovementType.MANUAL_ADJUSTMENT,
                quantity_delta=-issue_quantity,
                reference_type="sales_order_bundle_component",
                reference_id=component_digest,
                expected_balance_revision=expected_revision,
            ),),
        )
        fingerprint = _operation_fingerprint(_KIND_ADJUSTMENT, request)
        prior = self._ledger_identity._resolve_operation_identity(
            conn, kind=_KIND_ADJUSTMENT, request=request, fingerprint=fingerprint
        )
        if prior is not None:
            raise ConfigurationError("Sales inventory ledger is inconsistent",
                                      details={"reason": "orphan_inventory_operation"})
        balance = _read_strict_balance(conn, sku)
        if balance is None:
            raise InvalidStateError("Inventory balance is unavailable",
                                    details={"reason": "inventory_not_initialized"})
        movement = _derive_balance_movement(
            conn, line=request.lines[0], request=request, prior=balance,
            movement_id=uuid.uuid4().hex,
        )
        _insert_operation(conn, kind=_KIND_ADJUSTMENT, request=request, fingerprint=fingerprint)
        _insert_movement(conn, movement)
        _upsert_balance(conn, balance, movement)

    def get_order_result(self, context: ExecutionContext, account_key: str,
                         order_id: str) -> SalesInventoryResult | None:
        # Keep direct repository access under the same narrow principal boundary
        # as the Application service; this query is not a public read port.
        SalesInventoryService._require_internal_admin(context)
        account = _token(account_key, "account_key")
        order = _token(order_id, "order_id")
        conn = self._database.connect()
        try:
            _require_sales_inventory_schema(conn)
            row = conn.execute(
                "SELECT status FROM sales_inventory_orders WHERE account_key=? AND order_id=?",
                (account, order),
            ).fetchone()
            return None if row is None else self._result(conn, account, order, str(row[0]))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def diagnose_order_proof(
        self, context: ExecutionContext, account_key: str, order_id: str, *, now: datetime
    ) -> SalesOrderProofDiagnostic:
        """Read-only diagnosis of the latest order detail proof and projection."""
        SalesInventoryService._require_internal_admin(context)
        account = _token(account_key, "account_key")
        order = _token(order_id, "order_id")
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise InvalidArgumentError("now must be timezone-aware", details={"field": "now", "reason": "invalid_datetime"})
        conn = self._database.connect()
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            _require_sales_inventory_schema(conn)
            order_row = conn.execute(
                "SELECT status,date_last_updated,item_rows_json,payments_json "
                "FROM sales_orders WHERE account_key=? AND order_id=?", (account, order)
            ).fetchone()
            if order_row is None:
                raise NotFoundError("Sales order does not exist", details={"field": "order_id", "reason": "not_found"})
            mismatches: set[str] = set()
            try:
                items = _parse_items(order_row["item_rows_json"])
                payments = _parse_payments(order_row["payments_json"])
            except (ValueError, TypeError, InvalidArgumentError):
                items, payments = (), ()
                mismatches.add("sales_order_projection")
                reason = "corrupt_sales_order"
            else:
                reason = None
            detail: dict[str, Any] = {}
            proof_reason, _ = _recent_order_detail_proof(
                conn, account=account, order=order,
                current_status=order_row["status"],
                current_updated_at=order_row["date_last_updated"],
                current_items=items, current_payments=payments, now=now,
                diagnostics=detail,
            )
            if reason is None:
                reason = proof_reason
            mismatches.update(detail.get("mismatched_fields", ()))
            presence = detail.get("timestamp_presence", {})
            equality = detail.get("timestamp_equality", {})
            timestamp_sources = conn.execute(
                "SELECT DISTINCT source FROM sales_resource_snapshots WHERE account_key=? "
                "AND resource_kind='order' AND resource_id=? AND upstream_updated_at=?",
                (account, order, order_row["date_last_updated"]),
            ).fetchall()
            equality["projection_timestamp_has_order_detail_evidence"] = any(x[0] == "order_detail" for x in timestamp_sources)
            equality["projection_timestamp_has_orders_search_evidence"] = any(x[0] == "orders_search" for x in timestamp_sources)
            conn.execute("COMMIT")
            return SalesOrderProofDiagnostic(
                reason=reason,
                mismatched_fields=tuple(sorted(mismatches)),
                timestamp_presence=dict(presence),
                timestamp_equality=dict(equality),
            )
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise _storage_error() from exc
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def list_candidate_order_ids(self, account_key: str, limit: int, *, now: datetime) -> tuple[str, ...]:
        account = _token(account_key, "account_key")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise InvalidArgumentError("limit is invalid", details={"field": "limit", "reason": "out_of_range"})
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise InvalidArgumentError("now must be timezone-aware", details={"field": "now", "reason": "invalid_datetime"})
        conn = self._database.connect()
        try:
            _require_sales_inventory_schema(conn)
            now_text = encode_datetime(now)
            rows = conn.execute(
                "SELECT o.order_id FROM sales_orders o "
                "LEFT JOIN sales_inventory_orders l ON l.account_key=o.account_key AND l.order_id=o.order_id "
                "LEFT JOIN sales_order_archive_refresh r ON r.account_key=o.account_key AND r.order_id=o.order_id "
                "WHERE o.account_key=? AND (r.order_id IS NULL OR coalesce(r.last_error_code,'')='' "
                "OR coalesce(r.next_attempt_at,'')<=?) AND (l.order_id IS NULL OR l.status='pending' OR "
                "(l.status='applied' AND COALESCE((SELECT max(observation_id) FROM sales_resource_observations x "
                "WHERE x.account_key=o.account_key AND x.resource_kind='order' AND x.resource_id=o.order_id),0) "
                "> COALESCE(l.last_observation_id,0))) "
                "ORDER BY CASE WHEN l.updated_at IS NULL AND r.last_attempt_at IS NULL THEN 0 ELSE 1 END, "
                "CASE WHEN l.updated_at IS NULL THEN r.last_attempt_at "
                "WHEN r.last_attempt_at IS NULL THEN l.updated_at "
                "WHEN l.updated_at >= r.last_attempt_at THEN l.updated_at ELSE r.last_attempt_at END ASC, "
                "o.date_created ASC, o.order_id ASC LIMIT ?",
                (account, now_text, limit),
            ).fetchall()
            return tuple(str(row[0]) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _apply_item_movement(self, conn: sqlite3.Connection, *, context: ExecutionContext,
                             account: str, order: str, item_id: str, variation_id: str,
                             quantity: int, sku: str, units_per_sale: int,
                             occurred_at: datetime, expected_revision: int) -> None:
        digest = _hash_doc([account, order, item_id, variation_id])
        operation_id = f"sales_sale_{digest}"
        idempotency_key = f"sales_sale_{digest}"
        reference_id = digest
        request = InventoryAdjustmentRequest(
            operation_id=operation_id,
            actor_id="system:sales_inventory",
            reason="销售订单扣库",
            idempotency_key=idempotency_key,
            occurred_at=occurred_at,
            lines=(InventoryAdjustmentLine(
                internal_sku=sku,
                movement_type=MovementType.MANUAL_ADJUSTMENT,
                quantity_delta=-(quantity * units_per_sale),
                reference_type="sales_order_item",
                reference_id=reference_id,
                expected_balance_revision=expected_revision,
            ),),
        )
        fingerprint = _operation_fingerprint(_KIND_ADJUSTMENT, request)
        prior = self._ledger_identity._resolve_operation_identity(
            conn, kind=_KIND_ADJUSTMENT, request=request, fingerprint=fingerprint
        )
        if prior is not None:
            raise ConfigurationError("Sales inventory ledger is inconsistent", details={"reason": "orphan_inventory_operation"})
        line = request.lines[0]
        balance = _read_strict_balance(conn, sku)
        if balance is None:
            raise InvalidStateError("Inventory balance is unavailable", details={"reason": "inventory_not_initialized"})
        movement = _derive_balance_movement(
            conn, line=line, request=request, prior=balance, movement_id=uuid.uuid4().hex
        )
        _insert_operation(conn, kind=_KIND_ADJUSTMENT, request=request, fingerprint=fingerprint)
        _insert_movement(conn, movement)
        _upsert_balance(conn, balance, movement)

    @staticmethod
    def _upsert_pending(conn: sqlite3.Connection, identity: tuple[str, str, str, str],
                        prior: sqlite3.Row | None, quantity: int,
                        fact: str | None, sku: str | None, units: int | None,
                        outcome: tuple[str, str], updated_at: str,
                        issue_quantity: int | None = None,
                        operation_id: str | None = None,
                        applied_at: str | None = None,
                        packaging: Mapping[str, Any] | None = None,
                        sale_occurred_at: str | None = None,
                        cost: Mapping[str, Any] | None = None,
                        mapping_fingerprint: str | None = None) -> None:
        status, reason = outcome
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(sales_inventory_order_items)").fetchall()}
        extended = {"packaging_id", "listing_key", "member_key", "plan_id", "snapshot_seq",
                    "mapping_fingerprint", "sale_occurred_at", "cost_record_id", "unit_cost_amount",
                    "cost_effective_at", "line_cost_amount", "cost_status"} <= columns
        has_binding = packaging is not None and packaging.get("binding_version_id") is not None
        has_batch_binding = packaging is not None and packaging.get("batch_binding_version_id") is not None
        if has_binding and not extended:
            raise ConfigurationError("Sales binding history storage is unavailable",
                                     details={"reason": "schema_not_initialized"})
        if has_binding and not {"binding_version_id", "binding_effective_at"} <= columns:
            raise ConfigurationError("Sales binding history storage is unavailable",
                                     details={"reason": "schema_not_initialized"})
        if has_binding and not packaging.get("binding_effective_at"):
            raise InvalidStateError("Sales listing binding facts are incomplete",
                                    details={"reason": "listing_binding_invalid"})
        if has_batch_binding and not {"batch_binding_version_id", "batch_binding_effective_at"} <= columns:
            raise ConfigurationError("Sales batch binding history storage is unavailable",
                                     details={"reason": "schema_not_initialized"})
        if has_batch_binding and not packaging.get("batch_binding_effective_at"):
            raise InvalidStateError("Sales batch listing binding facts are incomplete",
                                    details={"reason": "listing_binding_invalid"})
        packaging_values = (
            packaging.get("packaging_id") if packaging else None,
            packaging.get("listing_key") if packaging else None,
            packaging.get("member_key") if packaging else None,
            packaging.get("plan_id") if packaging else None,
            packaging.get("snapshot_seq") if packaging else None,
            mapping_fingerprint,
        )
        cost_values = (
            cost.get("cost_record_id") if cost else None,
            cost.get("unit_cost_amount") if cost else None,
            cost.get("cost_effective_at") if cost else None,
            cost.get("line_cost_amount") if cost else None,
            (cost.get("cost_status") if cost else "unknown"),
        )
        if prior is not None:
            if prior[5] is not None:
                return
            if prior[0] is not None and fact is not None and prior[0] != fact:
                status, reason = "needs_review", "source_changed"
                fact, sku, units = prior[0], prior[1], prior[2]
            elif prior[0] is not None and fact is None:
                fact, sku, units = prior[0], prior[1], prior[2]
            sql = ("UPDATE sales_inventory_order_items SET source_fingerprint=?,internal_sku=?,units_per_sale=?,"
                   "issue_quantity=coalesce(?,issue_quantity),operation_id=coalesce(?,operation_id),"
                   "idempotency_key=coalesce(?,idempotency_key),applied_at=coalesce(?,applied_at),"
                   "status=?,reason_code=?,updated_at=?")
            params: tuple[Any, ...] = (fact, sku, units, issue_quantity, operation_id, operation_id, applied_at,
                                       status, reason, updated_at)
            if extended:
                sql += (",packaging_id=coalesce(?,packaging_id),listing_key=coalesce(?,listing_key),"
                        "member_key=coalesce(?,member_key),plan_id=coalesce(?,plan_id),"
                        "snapshot_seq=coalesce(?,snapshot_seq),mapping_fingerprint=coalesce(?,mapping_fingerprint),"
                        "sale_occurred_at=coalesce(?,sale_occurred_at),cost_record_id=coalesce(?,cost_record_id),"
                        "unit_cost_amount=coalesce(?,unit_cost_amount),cost_effective_at=coalesce(?,cost_effective_at),"
                        "line_cost_amount=coalesce(?,line_cost_amount),cost_status=coalesce(?,cost_status)")
                params += (*packaging_values, sale_occurred_at, *cost_values)
            if has_binding:
                sql += (",binding_version_id=coalesce(?,binding_version_id),"
                        "binding_effective_at=coalesce(?,binding_effective_at)")
                params += (packaging["binding_version_id"], packaging["binding_effective_at"])
            if has_batch_binding:
                sql += (",batch_binding_version_id=coalesce(?,batch_binding_version_id),"
                        "batch_binding_effective_at=coalesce(?,batch_binding_effective_at)")
                params += (packaging["batch_binding_version_id"], packaging["batch_binding_effective_at"])
            sql += " WHERE account_key=? AND order_id=? AND item_id=? AND variation_id=?"
            conn.execute(sql, (*params, *identity))
            return
        digest = _hash_doc(list(identity))
        base_columns = ("account_key,order_id,item_id,variation_id,source_fingerprint,internal_sku,units_per_sale,"
                        "source_quantity,issue_quantity,status,reason_code,operation_id,idempotency_key,applied_at,updated_at")
        base_values: tuple[Any, ...] = (*identity, fact, sku, units, quantity, issue_quantity, status, reason,
            f"sales_sale_{digest}" if status == "applied" else None,
            f"sales_sale_{digest}" if status == "applied" else None,
            updated_at if status == "applied" else None, updated_at)
        if extended:
            base_columns += (",packaging_id,listing_key,member_key,plan_id,snapshot_seq,mapping_fingerprint,"
                             "sale_occurred_at,cost_record_id,unit_cost_amount,cost_effective_at,line_cost_amount,cost_status")
            base_values += (*packaging_values, sale_occurred_at, *cost_values)
        if has_binding:
            base_columns += ",binding_version_id,binding_effective_at"
            base_values += (packaging["binding_version_id"], packaging["binding_effective_at"])
        if has_batch_binding:
            base_columns += ",batch_binding_version_id,batch_binding_effective_at"
            base_values += (packaging["batch_binding_version_id"], packaging["batch_binding_effective_at"])
        placeholders = ",".join("?" for _ in base_values)
        conn.execute(f"INSERT INTO sales_inventory_order_items({base_columns}) VALUES({placeholders})", base_values)

    @staticmethod
    def _set_item_state(conn: sqlite3.Connection, identity: tuple[str, str, str, str],
                        status: str, reason: str, updated_at: str) -> None:
        conn.execute(
            "UPDATE sales_inventory_order_items SET status=?,reason_code=?,updated_at=?"
            " WHERE account_key=? AND order_id=? AND item_id=? AND variation_id=?",
            (status, reason, updated_at, *identity),
        )

    @staticmethod
    def _state_counts(conn: sqlite3.Connection, account: str, order: str) -> dict[str, int]:
        counts = {"applied": 0, "pending": 0, "needs_review": 0}
        for row in conn.execute(
            "SELECT status,operation_id,count(*) FROM sales_inventory_order_items WHERE account_key=? AND order_id=? GROUP BY status,operation_id",
            (account, order),
        ):
            status, operation_id, count = str(row[0]), row[1], int(row[2])
            if operation_id is not None:
                counts["applied"] += count
            if status in {"pending", "needs_review"}:
                counts[status] += count
        return counts

    @staticmethod
    def _state_signature(conn: sqlite3.Connection, account: str, order: str) -> tuple[tuple[object, ...], ...]:
        return tuple(tuple(row) for row in conn.execute(
            "SELECT item_id,variation_id,status,reason_code,operation_id "
            "FROM sales_inventory_order_items WHERE account_key=? AND order_id=? "
            "ORDER BY item_id,variation_id", (account, order),
        ).fetchall())

    @staticmethod
    def _result(conn: sqlite3.Connection, account: str, order: str, status: str) -> SalesInventoryResult:
        counts = SQLiteSalesInventoryRepository._state_counts(conn, account, order)
        return SalesInventoryResult(account, order, status, counts["applied"], counts["pending"], counts["needs_review"])

    def _append_audit(self, conn: sqlite3.Connection,
                      factory: Callable[[str, Mapping[str, Any], datetime], AuditEvent],
                      order_hash: str, result: SalesInventoryResult, now: datetime) -> None:
        event = factory(order_hash, {"status": result.status,
                                     "applied_items": result.applied_items,
                                     "pending_items": result.pending_items,
                                     "review_items": result.review_items}, now)
        self._audit.append_locked(conn, event)


def _require_sales_inventory_schema(conn: sqlite3.Connection) -> None:
    names = ("sales_inventory_orders", "sales_inventory_order_items")
    rows = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN (?,?)", names
    ).fetchone()
    if int(rows[0]) != len(names):
        raise ConfigurationError("Sales inventory schema is not installed", details={"reason": "schema_not_initialized"})


def _fixed_bundle_sales_schema_available(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sales_inventory_bundle_facts'"
    ).fetchone() is not None


def _confirmed_bundle_mapping_schema_available(conn: sqlite3.Connection) -> bool:
    required = ("fixed_bundle_plan_members", "fixed_bundle_listing_members")
    placeholders = ",".join("?" for _ in required)
    row = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN (" + placeholders + ")",
        required,
    ).fetchone()
    return int(row[0]) == len(required)


def _bundle_fact_count(conn: sqlite3.Connection, account: str, order: str) -> int:
    if not _fixed_bundle_sales_schema_available(conn):
        return 0
    return int(conn.execute(
        "SELECT count(*) FROM sales_inventory_bundle_facts WHERE account_key=? AND order_id=?",
        (account, order),
    ).fetchone()[0])


def _load_bundle_fact_row(
    conn: sqlite3.Connection, identity: tuple[str, str, str, str]
) -> sqlite3.Row | None:
    if not _fixed_bundle_sales_schema_available(conn):
        return None
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(sales_inventory_bundle_facts)").fetchall()}
    batch_column = ",batch_binding_version_id" if "batch_binding_version_id" in columns else ""
    return conn.execute(
        "SELECT source_fingerprint,facts_fingerprint,facts_json,mapping_fingerprint,"
        "product_key,hero_sha256,detail_sha256s_json" + batch_column + " FROM sales_inventory_bundle_facts "
        "WHERE account_key=? AND order_id=? AND item_id=? AND variation_id=?",
        identity,
    ).fetchone()


def _decode_bundle_fact_row(
    row: sqlite3.Row,
    identity: tuple[str, str, str, str],
    quantity: int,
) -> tuple[SalesBundleFacts, dict[str, object]]:
    try:
        facts_json = str(row[2])
        facts = SalesBundleFacts.from_json(facts_json)
        details = _strict_json(row[6])
        if (facts.to_json() != facts_json or facts.fingerprint != row[1]
                or facts.sold_quantity != quantity or not isinstance(details, list)
                or any(not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None
                       for value in details)):
            raise ValueError("stored bundle facts do not match their fingerprint")
        hero = row[5]
        if hero is not None and (not isinstance(hero, str) or re.fullmatch(r"[0-9a-f]{64}", hero) is None):
            raise ValueError("stored bundle hero hash is invalid")
        mapping_fingerprint = str(row[3])
        if re.fullmatch(r"[0-9a-f]{64}", mapping_fingerprint) is None:
            raise ValueError("stored bundle mapping fingerprint is invalid")
        product_key = str(row[4])
        if not product_key or str(row[0]) != _bundle_source_fingerprint(
            identity, quantity, facts, mapping_fingerprint, product_key, hero, details
        ):
            raise ValueError("stored bundle source fingerprint is invalid")
        return facts, {
            "packaging_id": facts.packaging_id,
            "packaging_version": facts.packaging_version,
            "packaging_name": facts.name,
            "listing_key": facts.listing_key,
            "member_key": facts.member_key,
            "plan_id": facts.plan_id,
            "snapshot_seq": facts.snapshot_seq,
            "mapping_fingerprint": mapping_fingerprint,
            "product_key": product_key,
            "hero_sha256": hero,
            "detail_sha256s": details,
            "batch_binding_version_id": (str(row[7]) if len(row) > 7 and row[7] is not None else None),
        }
    except (KeyError, TypeError, ValueError) as exc:
        raise InvalidStateError("Stored fixed-bundle sales facts are invalid",
                                details={"reason": "corrupt_bundle_sales_facts"}) from exc


def _bundle_source_fingerprint(
    identity: tuple[str, str, str, str],
    quantity: int,
    facts: SalesBundleFacts,
    mapping_fingerprint: str,
    product_key: str,
    hero_sha256: object,
    detail_sha256s: object,
) -> str:
    return _hash_doc([
        list(identity), quantity, facts.fingerprint, mapping_fingerprint,
        product_key, hero_sha256, detail_sha256s,
    ])


def _insert_bundle_fact_row(
    conn: sqlite3.Connection,
    identity: tuple[str, str, str, str],
    facts: SalesBundleFacts,
    mapping: Mapping[str, object],
    quantity: int,
    created_at: str,
) -> None:
    mapping_fingerprint = mapping.get("mapping_fingerprint")
    if not isinstance(mapping_fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", mapping_fingerprint) is None:
        raise InvalidStateError("Confirmed fixed-bundle mapping fingerprint is invalid",
                                details={"reason": "invalid_bundle_mapping"})
    hero = mapping.get("hero_sha256")
    details = mapping.get("detail_sha256s", [])
    if hero is not None and (not isinstance(hero, str) or re.fullmatch(r"[0-9a-f]{64}", hero) is None):
        raise InvalidStateError("Confirmed fixed-bundle image reference is invalid",
                                details={"reason": "invalid_bundle_mapping"})
    if not isinstance(details, list) or any(
        not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None for value in details
    ):
        raise InvalidStateError("Confirmed fixed-bundle image references are invalid",
                                details={"reason": "invalid_bundle_mapping"})
    source_fingerprint = _bundle_source_fingerprint(
        identity, quantity, facts, mapping_fingerprint, str(mapping.get("product_key") or ""), hero, details
    )
    conn.execute(
        "INSERT INTO sales_inventory_bundle_facts(account_key,order_id,item_id,variation_id,"
        "source_fingerprint,facts_fingerprint,facts_json,mapping_fingerprint,product_key,"
        "hero_sha256,detail_sha256s_json,created_at,batch_binding_version_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (*identity, source_fingerprint, facts.fingerprint, facts.to_json(), mapping_fingerprint,
         str(mapping.get("product_key") or ""), hero,
         json.dumps(details, separators=(",", ":")), created_at, mapping.get("batch_binding_version_id")),
    )


def _fetch_inventory_item(
    conn: sqlite3.Connection, identity: tuple[str, str, str, str]
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT source_fingerprint,internal_sku,units_per_sale,source_quantity,status,operation_id "
        "FROM sales_inventory_order_items WHERE account_key=? AND order_id=? AND item_id=? AND variation_id=?",
        identity,
    ).fetchone()


def _bundle_cost_projection(facts: SalesBundleFacts) -> dict[str, Any]:
    total = facts.total_cost_clp
    return {
        "cost_record_id": None,
        "unit_cost_amount": None,
        "cost_effective_at": None,
        "line_cost_amount": total,
        "cost_status": "unknown" if total is None else "known",
    }


def _upsert_pending_bundle(
    upsert_pending: Callable[..., None],
    conn: sqlite3.Connection,
    identity: tuple[str, str, str, str],
    prior: sqlite3.Row | None,
    quantity: int,
    outcome: tuple[str, str],
    updated_at: str,
    *,
    mapping: Mapping[str, object] | None = None,
    facts: SalesBundleFacts | None = None,
    sale_time: str | None = None,
    operation_id: str | None = None,
    applied_at: str | None = None,
) -> None:
    if facts is not None:
        units_per_sale = sum(component.quantity for component in facts.composition.components)
    else:
        components = mapping.get("components", ()) if mapping is not None else ()
        component_total = sum(int(component["quantity"]) for component in components)
        units_per_sale = component_total if component_total else None
    issue_quantity = (sum(facts.required_inventory.values()) if facts is not None else None)
    upsert_pending(
        conn, identity, prior, quantity, None, None, units_per_sale,
        outcome, updated_at, issue_quantity=issue_quantity,
        operation_id=operation_id, applied_at=applied_at,
        packaging=mapping, sale_occurred_at=sale_time,
        cost=_bundle_cost_projection(facts) if facts is not None else None,
        mapping_fingerprint=(str(mapping["mapping_fingerprint"])
                             if mapping is not None and mapping.get("mapping_fingerprint") else None),
    )


def _order_created_at(value: object) -> datetime:
    if not isinstance(value, str):
        raise InvalidStateError("Sales order date is unavailable", details={"reason": "missing_order_time"})
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvalidStateError("Sales order date is invalid", details={"reason": "invalid_order_time"}) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise InvalidStateError("Sales order date is invalid", details={"reason": "invalid_order_time"})
    return parsed.astimezone(timezone.utc)


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _latest_order_observation_id(conn: sqlite3.Connection, account: str, order: str) -> int | None:
    try:
        row = conn.execute(
            "SELECT max(observation_id) FROM sales_resource_observations "
            "WHERE account_key=? AND resource_kind='order' AND resource_id=?", (account, order)
        ).fetchone()
    except sqlite3.Error:
        return None
    return None if row is None or row[0] is None else int(row[0])


def _recent_order_detail_proof(
    conn: sqlite3.Connection, *, account: str, order: str, current_status: object,
    current_updated_at: object, current_items: tuple[dict[str, Any], ...],
    current_payments: tuple[dict[str, str], ...], now: datetime,
    diagnostics: dict[str, Any] | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Require the latest archived observation to prove the current projection.

    An incomplete or stale latest row is a blocker; older complete versions are
    deliberately never considered as a fallback.
    """
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sales_resource_snapshots'"
    ).fetchone()
    if exists is None:
        return "order_detail_proof_missing", None
    try:
        row = conn.execute(
            "SELECT s.payload_sha256,s.version,s.payload_json,o.observed_at,s.upstream_updated_at,s.source,s.is_complete "
            "FROM sales_resource_observations o JOIN sales_resource_snapshots s "
            "ON s.account_key=o.account_key AND s.resource_kind=o.resource_kind "
            "AND s.resource_id=o.resource_id AND s.version=o.snapshot_version "
            "WHERE o.account_key=? AND o.resource_kind='order' AND o.resource_id=? "
            "AND s.source='order_detail' "
            "ORDER BY o.observation_id DESC LIMIT 1", (account, order),
        ).fetchone()
    except sqlite3.Error:
        return "order_detail_proof_missing", None
    if row is None:
        return "order_detail_proof_missing", None
    if not isinstance(row[0], str) or hashlib.sha256(str(row[2]).encode("utf-8")).hexdigest() != row[0]:
        return "order_detail_proof_corrupt", None
    if diagnostics is not None:
        _collect_order_detail_mismatches(
            diagnostics, row=row, order=order, current_status=current_status,
            current_updated_at=current_updated_at, current_items=current_items,
            current_payments=current_payments,
        )
    observed = _timestamp(row[3])
    current_time = now.astimezone(timezone.utc) if now.tzinfo is not None else None
    if (row[5] != "order_detail" or row[6] != 1 or observed is None or current_time is None
            or observed > current_time or (current_time - observed).total_seconds() > 900):
        return "order_detail_proof_stale_or_incomplete", None
    try:
        envelope = _strict_json(row[2])
        if not isinstance(envelope, dict) or envelope.get("complete") is not True or envelope.get("source") != "order_detail":
            return "order_detail_proof_stale_or_incomplete", None
        raw = envelope.get("resource")
        if not isinstance(raw, dict) or str(raw.get("id", "")) != order:
            return "order_detail_projection_mismatch", None
        raw_status = str(raw.get("status", "")).strip().lower()
        projection_status = str(current_status or "").strip().lower()
        raw_updated = _timestamp(raw.get("date_last_updated") or raw.get("last_updated"))
        projection_updated = _timestamp(current_updated_at)
        upstream_updated = _timestamp(row[4])
        # Search projections may advance independently of detail snapshots; freshness is
        # enforced by observed_at above, while detail integrity and business facts remain strict.
        if (raw_status != projection_status or raw_updated is None or projection_updated is None
                or upstream_updated != raw_updated):
            return "order_detail_projection_mismatch", None
        raw_rows = raw.get("order_items")
        if not isinstance(raw_rows, list):
            return "order_detail_projection_mismatch", None
        normalized_raw: list[tuple[str, str, int]] = []
        for raw_row in raw_rows:
            if not isinstance(raw_row, dict) or not isinstance(raw_row.get("item"), dict):
                return "order_detail_projection_mismatch", None
            external_id = _token(raw_row["item"].get("id"), "item_id")
            raw_variation = raw_row["item"].get("variation_id")
            if raw_variation is None:
                variation = ""
            elif isinstance(raw_variation, bool) or not isinstance(raw_variation, (str, int)):
                return "order_detail_projection_mismatch", None
            else:
                variation = _token(str(raw_variation), "variation_id")
            quantity = raw_row.get("quantity")
            if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
                return "order_detail_projection_mismatch", None
            normalized_raw.append((external_id, variation, quantity))
        normalized_current = [(item["item_id"], item["variation_id"], item["quantity"]) for item in current_items]
        if sorted(normalized_raw) != sorted(normalized_current):
            return "order_detail_projection_mismatch", None
        raw_payments = raw.get("payments")
        if not isinstance(raw_payments, list):
            return "order_detail_projection_mismatch", None
        payment_facts = []
        for payment in raw_payments:
            if not isinstance(payment, dict):
                return "order_detail_projection_mismatch", None
            # The safe order projection stores a missing/null optional detail
            # as an empty string. Preserve all populated values for comparison;
            # do not turn false, zero, or malformed values into an empty detail.
            detail = payment.get("status_detail")
            payment_facts.append({
                "status": str(payment.get("status", "")).strip().lower(),
                "status_detail": "" if detail is None else str(detail).strip().lower(),
            })
        if sorted(payment_facts, key=lambda x: (x["status"], x["status_detail"])) != sorted(
                current_payments, key=lambda x: (x["status"], x["status_detail"])):
            return "order_detail_projection_mismatch", None
    except (ValueError, TypeError, InvalidArgumentError):
        return "order_detail_projection_mismatch", None
    return None, raw


def _collect_order_detail_mismatches(
    diagnostics: dict[str, Any], *, row: sqlite3.Row, order: str,
    current_status: object, current_updated_at: object,
    current_items: tuple[dict[str, Any], ...],
    current_payments: tuple[dict[str, str], ...],
) -> None:
    """Collect comparison facts only; never retain or return archived values."""
    mismatches: set[str] = set()
    raw_updated = projection_updated = upstream_updated = None
    try:
        envelope = _strict_json(row[2])
        if row[5] != "order_detail":
            mismatches.add("source")
        if row[6] != 1:
            mismatches.add("is_complete")
        if isinstance(envelope, dict):
            if envelope.get("source") != "order_detail":
                mismatches.add("source")
            if envelope.get("complete") is not True:
                mismatches.add("complete")
        raw = envelope.get("resource") if isinstance(envelope, dict) else None
        if not isinstance(raw, dict):
            mismatches.add("resource")
        else:
            if str(raw.get("id", "")) != order:
                mismatches.add("resource.id")
            raw_status = str(raw.get("status", "")).strip().lower()
            projection_status = str(current_status or "").strip().lower()
            if raw_status != projection_status:
                mismatches.add("status")
            raw_updated = _timestamp(raw.get("date_last_updated") or raw.get("last_updated"))
            projection_updated = _timestamp(current_updated_at)
            upstream_updated = _timestamp(row[4])
            if raw_updated is None or projection_updated is None or raw_updated != projection_updated:
                mismatches.add("date_last_updated")
            if raw_updated is None or upstream_updated is None or upstream_updated != raw_updated:
                mismatches.add("upstream_updated_at")
            raw_rows = raw.get("order_items")
            normalized_raw: list[tuple[str, str, int]] = []
            if not isinstance(raw_rows, list):
                mismatches.add("order_items")
            else:
                for raw_row in raw_rows:
                    if not isinstance(raw_row, dict) or not isinstance(raw_row.get("item"), dict):
                        mismatches.add("order_items")
                        continue
                    try:
                        external_id = _token(raw_row["item"].get("id"), "item_id")
                        raw_variation = raw_row["item"].get("variation_id")
                        if raw_variation is None:
                            variation = ""
                        elif isinstance(raw_variation, bool) or not isinstance(raw_variation, (str, int)):
                            raise ValueError("invalid variation")
                        else:
                            variation = _token(str(raw_variation), "variation_id")
                        quantity = raw_row.get("quantity")
                        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
                            raise ValueError("invalid quantity")
                        normalized_raw.append((external_id, variation, quantity))
                    except (ValueError, TypeError, InvalidArgumentError):
                        mismatches.add("order_items")
                normalized_current = [(item["item_id"], item["variation_id"], item["quantity"]) for item in current_items]
                if sorted(normalized_raw) != sorted(normalized_current):
                    mismatches.add("order_items")
                    raw_by_id = Counter(normalized_raw)
                    current_by_id = Counter(normalized_current)
                    if {x[0] for x in raw_by_id} != {x[0] for x in current_by_id}:
                        mismatches.add("order_items.item_id")
                    if {(x[0], x[1]) for x in raw_by_id} != {(x[0], x[1]) for x in current_by_id}:
                        mismatches.add("order_items.variation_id")
                    raw_quantity_by_key: Counter[tuple[str, str, int]] = Counter()
                    current_quantity_by_key: Counter[tuple[str, str, int]] = Counter()
                    for (item_id, variation, quantity), count in raw_by_id.items():
                        raw_quantity_by_key[(item_id, variation, quantity)] += count
                    for (item_id, variation, quantity), count in current_by_id.items():
                        current_quantity_by_key[(item_id, variation, quantity)] += count
                    shared_keys = {(item_id, variation) for item_id, variation, _ in raw_by_id} & {
                        (item_id, variation) for item_id, variation, _ in current_by_id
                    }
                    raw_quantities = Counter({key: count for key, count in raw_quantity_by_key.items()
                                              if (key[0], key[1]) in shared_keys})
                    current_quantities = Counter({key: count for key, count in current_quantity_by_key.items()
                                                  if (key[0], key[1]) in shared_keys})
                    if raw_quantities != current_quantities:
                        mismatches.add("order_items.quantity")
            raw_payments = raw.get("payments")
            payment_facts: list[dict[str, str]] = []
            if not isinstance(raw_payments, list):
                mismatches.add("payments")
            else:
                for payment in raw_payments:
                    if not isinstance(payment, dict):
                        mismatches.add("payments")
                        continue
                    detail = payment.get("status_detail")
                    payment_facts.append({
                        "status": str(payment.get("status", "")).strip().lower(),
                        "status_detail": "" if detail is None else str(detail).strip().lower(),
                    })
                raw_statuses = sorted(item["status"] for item in payment_facts)
                current_statuses = sorted(item["status"] for item in current_payments)
                if raw_statuses != current_statuses:
                    mismatches.add("payments.status")
                raw_details = sorted(item["status_detail"] for item in payment_facts)
                current_details = sorted(item["status_detail"] for item in current_payments)
                if raw_details != current_details:
                    mismatches.add("payments.status_detail")
                if sorted((x["status"], x["status_detail"]) for x in payment_facts) != sorted(
                    (x["status"], x["status_detail"]) for x in current_payments
                ):
                    mismatches.add("payments")
    except (ValueError, TypeError, InvalidArgumentError):
        mismatches.add("order_detail_payload")
    observed = _timestamp(row[3])
    diagnostics["mismatched_fields"] = tuple(sorted(mismatches))
    diagnostics["timestamp_presence"] = {
        "observed_at": observed is not None,
        "raw_date_last_updated": raw_updated is not None,
        "projection_date_last_updated": projection_updated is not None,
        "upstream_updated_at": upstream_updated is not None,
    }
    diagnostics["timestamp_equality"] = {
        "raw_projection": raw_updated is not None and projection_updated is not None and raw_updated == projection_updated,
        "raw_upstream": raw_updated is not None and upstream_updated is not None and raw_updated == upstream_updated,
        "alternate_last_updated_matches_projection": isinstance(raw,dict) and _timestamp(raw.get("last_updated")) is not None and _timestamp(raw.get("last_updated")) == projection_updated,
        "both_raw_update_fields_present": isinstance(raw,dict) and raw.get("date_last_updated") is not None and raw.get("last_updated") is not None,
        "raw_before_projection": raw_updated is not None and projection_updated is not None and raw_updated < projection_updated,
        "raw_after_projection": raw_updated is not None and projection_updated is not None and raw_updated > projection_updated,
        "raw_projection_within_one_second": raw_updated is not None and projection_updated is not None and abs((raw_updated - projection_updated).total_seconds()) < 1,
    }


def _recent_shipment_detail_proof(
    conn: sqlite3.Connection, *, account: str, shipment_id: str,
    current_shipment: sqlite3.Row, now: datetime,
) -> str | None:
    """Require recent, complete, hash-verified shipment detail matching projection."""
    try:
        row = conn.execute(
            "SELECT s.payload_sha256,s.payload_json,o.observed_at,s.upstream_updated_at,s.source,s.is_complete "
            "FROM sales_resource_observations o JOIN sales_resource_snapshots s "
            "ON s.account_key=o.account_key AND s.resource_kind=o.resource_kind "
            "AND s.resource_id=o.resource_id AND s.version=o.snapshot_version "
            "WHERE o.account_key=? AND o.resource_kind='shipment' AND o.resource_id=? "
            "AND s.source='shipment_detail' ORDER BY o.observation_id DESC LIMIT 1",
            (account, shipment_id),
        ).fetchone()
    except sqlite3.Error:
        return "shipment_detail_proof_missing"
    if row is None:
        return "shipment_detail_proof_missing"
    if not isinstance(row[0], str) or hashlib.sha256(str(row[1]).encode("utf-8")).hexdigest() != row[0]:
        return "shipment_detail_proof_corrupt"
    observed = _timestamp(row[2])
    current_time = now.astimezone(timezone.utc) if now.tzinfo is not None else None
    if (row[4] != "shipment_detail" or row[5] != 1 or observed is None or current_time is None
            or observed > current_time or (current_time - observed).total_seconds() > 900):
        return "shipment_detail_proof_stale_or_incomplete"
    try:
        envelope = _strict_json(row[1])
        if (not isinstance(envelope, dict) or envelope.get("complete") is not True
                or envelope.get("source") != "shipment_detail"):
            return "shipment_detail_proof_stale_or_incomplete"
        raw = envelope.get("resource")
        if not isinstance(raw, dict) or str(raw.get("id", "")) != shipment_id:
            return "shipment_detail_projection_mismatch"
        logistic = raw.get("logistic")
        if not isinstance(logistic, dict):
            return "shipment_detail_projection_mismatch"
        raw_updated = _timestamp(raw.get("last_updated"))
        projected_updated = _timestamp(current_shipment["last_updated"])
        upstream_updated = _timestamp(row[3])
        if raw_updated is None or projected_updated is None or upstream_updated != raw_updated or projected_updated != raw_updated:
            return "shipment_detail_projection_mismatch"
        projected = {
            "status": str(current_shipment["status"] or "").strip().lower(),
            "substatus": str(current_shipment["substatus"] or "").strip().lower(),
            "logistic_type": str(current_shipment["logistic_type"] or "").strip().lower(),
            "mode": str(current_shipment["mode"] or "").strip().lower(),
        }
        raw_values = {
            "status": str(raw.get("status") or "").strip().lower(),
            "substatus": str(raw.get("substatus") or "").strip().lower(),
            "logistic_type": str(logistic.get("type") or "").strip().lower(),
            "mode": str(logistic.get("mode") or "").strip().lower(),
        }
        if raw_values != projected:
            return "shipment_detail_projection_mismatch"
        if _REFUND_SIGNAL_RE.search(" ".join((raw_values["status"], raw_values["substatus"]))):
            # Eligibility reads the same verified projection; keep this explicit
            # reason even if future projection enums are expanded.
            return None
    except (ValueError, TypeError):
        return "shipment_detail_projection_mismatch"
    return None


def _nonempty_signal(value: object) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict, set)):
        return bool(value)
    return value != 0


def _positive_refund_amounts(raw_order: Mapping[str, Any]) -> bool:
    known_fields = ("transaction_amount_refunded", "amount_refunded", "refunded_amount")
    containers: list[Mapping[str, Any]] = [raw_order]
    payments = raw_order.get("payments")
    if isinstance(payments, list):
        containers.extend(payment for payment in payments if isinstance(payment, Mapping))
    for container in containers:
        for field in known_fields:
            value = container.get(field)
            if value is None:
                continue
            if isinstance(value, bool):
                return True
            try:
                if Decimal(str(value)) > 0:
                    return True
            except (InvalidOperation, ValueError):
                # A populated, explicitly monetary refund field that cannot be
                # interpreted is ambiguous; retain stock and send for review.
                if _nonempty_signal(value):
                    return True
    return False


def _order_has_after_sale_signal(raw_order: Mapping[str, Any]) -> bool:
    if any(_nonempty_signal(raw_order.get(field)) for field in ("mediations", "returns")):
        return True
    return _positive_refund_amounts(raw_order)


def _order_eligibility(status: object, payments: tuple[dict[str, str], ...], shipment: sqlite3.Row | None,
                       *, raw_order: Mapping[str, Any] | None = None) -> tuple[str, str]:
    if raw_order is not None and _order_has_after_sale_signal(raw_order):
        return "needs_review", "cancel_refund_or_return_signal"
    order_status = str(status or "").strip().lower()
    payment_statuses = [payment["status"] for payment in payments]
    signal_text = " ".join((order_status, *(p["status"] for p in payments),
                            *(p["status_detail"] for p in payments)))
    if _REFUND_SIGNAL_RE.search(signal_text):
        return "needs_review", "cancel_refund_or_return_signal"
    if not payments or any(value != "approved" for value in payment_statuses):
        return "pending", "payment_not_approved"
    if order_status not in {"paid", "shipped", "delivered"}:
        return "pending", "order_status_unconfirmed"
    if shipment is None:
        return "pending", "shipment_unavailable"
    shipment_signal = " ".join(str(shipment[key] or "").lower() for key in ("status", "substatus"))
    if _REFUND_SIGNAL_RE.search(shipment_signal):
        return "needs_review", "cancel_refund_or_return_signal"
    logistics = str(shipment["logistic_type"] or "").strip().lower()
    mode = str(shipment["mode"] or "").strip().lower()
    if logistics == "fulfillment" or mode in {"fulfillment", "full"}:
        return "pending", "full_warehouse_excluded"
    if logistics not in _ALLOWED_LOGISTICS or not mode:
        return "pending", "unknown_logistics"
    return "eligible", "eligible"


def _map_listing_member(conn: sqlite3.Connection, *, account: str, item_id: str,
                        variation_id: str, sale_time: datetime | None = None,
                        binding_resolver: object | None = None) -> tuple[dict[str, Any] | None, str | None]:
    listings = conn.execute(
        "SELECT listing_key,listing_mode,created_from_plan_id,product_key FROM channel_listings "
        "WHERE channel_account_key=? AND external_listing_id=? ORDER BY listing_key",
        (account, item_id),
    ).fetchall()
    if not listings:
        return None, "listing_unmapped"
    if len(listings) != 1:
        return None, "listing_ambiguous"
    listing_key, listing_mode, plan_id, source_product_key = (
        str(listings[0][0]), str(listings[0][1]), str(listings[0][2]), str(listings[0][3])
    )
    members = conn.execute(
        "SELECT member_key,variant_key,internal_sku,external_variant_id FROM channel_listing_members "
        "WHERE channel_account_key=? AND listing_key=? ORDER BY member_key", (account, listing_key)
    ).fetchall()
    if variation_id:
        matched = [row for row in members if row[3] == variation_id]
    else:
        matched = members if len(members) == 1 else []
    if len(matched) != 1:
        return None, "member_unmapped" if not matched else "member_ambiguous"
    member = matched[0]
    snapshot_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(listing_plan_snapshots)").fetchall()}
    if not {"packaging_id", "packaging_version"} <= snapshot_columns:
        return None, "packaging_snapshot_unavailable"
    snapshots = conn.execute(
        "SELECT pm.snapshot_seq,pm.units_per_sale,ps.packaging_id,ps.packaging_version "
        "FROM listing_plan_members pm "
        "JOIN listing_plan_snapshots ps ON ps.plan_id=pm.plan_id AND ps.snapshot_seq=pm.snapshot_seq "
        "WHERE pm.plan_id=? AND pm.internal_sku=? AND pm.variant_key=? "
        "AND ps.status='confirmed' AND ps.confirmed_at IS NOT NULL AND ps.frozen_payload_bytes IS NOT NULL",
        (plan_id, member[2], member[1]),
    ).fetchall()
    if len(snapshots) != 1:
        return None, "published_snapshot_unavailable" if not snapshots else "published_snapshot_ambiguous"
    snapshot_seq, units, packaging_id, packaging_version = snapshots[0]
    if isinstance(units, bool) or not isinstance(units, int) or units < 1:
        return None, "published_snapshot_invalid"
    legacy_packaging = packaging_id is None and packaging_version is None
    configured_packaging = (isinstance(packaging_id, str) and bool(packaging_id.strip())
                            and isinstance(packaging_version, int) and not isinstance(packaging_version, bool)
                            and packaging_version >= 1)
    if not (legacy_packaging or configured_packaging):
        return None, "packaging_snapshot_invalid"
    mapping = {"internal_sku": str(member[2]), "units_per_sale": units,
               "listing_key": listing_key, "member_key": str(member[0]),
               "packaging_id": packaging_id, "plan_id": plan_id,
               "snapshot_seq": snapshot_seq, "packaging_version": packaging_version}
    if binding_resolver is None:
        return mapping, None
    resolver = getattr(binding_resolver, "resolve_member", None)
    if not callable(resolver):
        return None, "binding_resolver_unavailable"
    if sale_time is None or sale_time.tzinfo is None or sale_time.utcoffset() is None:
        return None, "sale_time_unavailable"
    try:
        binding = resolver(account, listing_key, str(member[0]), as_of=sale_time)
    except Exception:
        return None, "listing_binding_unavailable"
    if binding is None:
        return mapping, None
    binding_identity = (
        getattr(binding, "channel_account_key", None) == account
        and getattr(binding, "listing_key", None) == listing_key
        and getattr(binding, "member_key", None) == str(member[0])
        and getattr(binding, "source_product_key", None) == source_product_key
        and getattr(binding, "source_internal_sku", None) == str(member[2])
        and getattr(binding, "source_variant_key", None) == str(member[1])
        and getattr(binding, "source_plan_id", None) == plan_id
        and getattr(binding, "source_snapshot_seq", None) == snapshot_seq
        and getattr(binding, "source_units_per_sale", None) == units
    )
    target_units = getattr(binding, "target_units_per_sale", None)
    target_packaging_version = getattr(binding, "target_packaging_version", None)
    binding_id = getattr(binding, "binding_version_id", None)
    effective_at = getattr(binding, "effective_at", None)
    if hasattr(binding, "target_kind"):
        target_kind = getattr(binding, "target_kind", None)
        if target_kind == "fixed_bundle":
            return None, "listing_binding_bundle_requires_atomic_path"
        target_sku = getattr(binding, "target_internal_sku", None)
        target_variant = getattr(binding, "target_variant_key", None)
        if (not binding_identity or target_kind != "single" or not isinstance(target_sku, str)
                or not target_sku or not isinstance(target_variant, str) or not target_variant
                or target_units != 1 or not isinstance(binding_id, str) or not binding_id
                or not isinstance(effective_at, datetime) or effective_at.tzinfo is None
                or effective_at.utcoffset() is None or effective_at > sale_time
                or getattr(binding, "target_product_key", None) is None):
            return None, "listing_binding_invalid"
        mapping.update({
            "internal_sku": target_sku, "units_per_sale": 1,
            "packaging_id": None, "packaging_version": None,
            "batch_binding_version_id": binding_id,
            "batch_binding_effective_at": encode_datetime(effective_at),
        })
        return mapping, None
    if (not binding_identity or isinstance(target_units, bool) or not isinstance(target_units, int)
            or target_units < 1 or isinstance(target_packaging_version, bool)
            or not isinstance(target_packaging_version, int) or target_packaging_version < 1
            or not isinstance(binding_id, str) or not binding_id.strip()
            or not isinstance(effective_at, datetime) or effective_at.tzinfo is None
            or effective_at.utcoffset() is None or effective_at > sale_time
            or getattr(binding, "target_product_key", None) is None
            or not isinstance(getattr(binding, "target_internal_sku", None), str)
            or not isinstance(getattr(binding, "target_variant_key", None), str)
            or not isinstance(getattr(binding, "target_packaging_id", None), str)
            or isinstance(getattr(binding, "remote_units_per_sale", None), bool)
            or not isinstance(getattr(binding, "remote_units_per_sale", None), int)
            or getattr(binding, "remote_units_per_sale", None) < 1):
        return None, "listing_binding_invalid"
    mapping.update({
        "internal_sku": binding.target_internal_sku,
        "units_per_sale": target_units,
        "packaging_id": binding.target_packaging_id,
        "packaging_version": target_packaging_version,
        "binding_version_id": binding_id,
        "binding_effective_at": encode_datetime(effective_at),
    })
    return mapping, None


def _sale_time(date_closed: object, date_created: object) -> str | None:
    value = date_closed or date_created
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return encode_datetime(parsed.astimezone(timezone.utc))


def _sale_cost(conn: sqlite3.Connection, sku: str, sale_time: str | None,
               issue_quantity: int) -> dict[str, Any]:
    unknown = {"cost_record_id": None, "unit_cost_amount": None,
               "cost_effective_at": None, "line_cost_amount": None,
               "cost_status": "unknown"}
    if sale_time is None:
        return unknown
    row = conn.execute(
        "SELECT cost_record_id,amount,effective_at FROM purchase_cost_records "
        "WHERE internal_sku=? AND effective_at<=? "
        "ORDER BY effective_at DESC,created_at DESC,cost_record_id DESC LIMIT 1",
        (sku, sale_time),
    ).fetchone()
    if row is None:
        return unknown
    amount = int(row[1])
    total = amount * issue_quantity
    if total > 9_223_372_036_854_775_807:
        return unknown
    return {"cost_record_id": str(row[0]), "unit_cost_amount": amount,
            "cost_effective_at": str(row[2]), "line_cost_amount": total,
            "cost_status": "known"}


def _inventory_sync_blocker(conn: sqlite3.Connection, sku: str) -> str | None:
    try:
        rows = conn.execute(
            "SELECT document_json FROM inventory_distributions WHERE status IN ('QUEUED','RUNNING','UNKNOWN')"
        ).fetchall()
        for row in rows:
            document = _strict_json(row[0])
            if not isinstance(document, dict) or not isinstance(document.get("items"), list):
                return "inventory_sync_unresolved"
            for item in document["items"]:
                if not isinstance(item, dict):
                    return "inventory_sync_unresolved"
                if item.get("internal_sku") == sku and item.get("status") in {"QUEUED", "RUNNING", "UNKNOWN"}:
                    return "inventory_sync_unresolved"
    except (sqlite3.Error, ValueError, TypeError):
        return "inventory_sync_unresolved"
    try:
        unresolved_job = conn.execute(
            "SELECT 1 FROM channel_jobs j JOIN submissions s ON s.submission_id=j.submission_id "
            "JOIN channel_listing_members m ON m.channel_account_key=s.channel_account_key "
            "AND m.listing_key=s.listing_key WHERE m.internal_sku=? "
            "AND j.status IN ('pending','running','unknown') LIMIT 1", (sku,)
        ).fetchone()
    except sqlite3.Error:
        return "channel_job_unresolved"
    if unresolved_job is not None:
        return "channel_job_unresolved"
    if any(row.unknown_exposure_quantity for row in _allocation_rows_for_sku(conn, sku)):
        return "unknown_channel_occupancy"
    return None


def _overall_status(counts: Mapping[str, int]) -> str:
    if counts["needs_review"]:
        return "needs_review"
    if counts["pending"]:
        return "pending"
    if not counts["applied"]:
        return "pending"
    return "applied"


def _overall_reason(counts: Mapping[str, int]) -> str:
    if counts["needs_review"]:
        return "item_needs_review"
    if counts["pending"]:
        return "item_pending"
    return "deducted"


__all__ = ["SQLiteSalesInventoryRepository"]
