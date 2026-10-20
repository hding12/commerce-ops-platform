"""SQLite 持久化：渠道库存分配同步与原子占用/审计。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import replace
from datetime import datetime
from typing import Sequence

from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.contracts.errors import ConfigurationError, ConflictError, InvalidArgumentError, InvalidStateError
from commerce_ops.application.inventory.allocation import ChannelAllocation, ChannelMutationOutcome, OccupancyChange, OccupancyChangeStatus, apply_outcome
from commerce_ops.application.inventory.distribution import (
    BundleDistributionComponent, BundleDistributionTarget, DistributionItem, DistributionLink, DistributionStatus, DistributionStep,
    DistributionStepStatus, InventoryDistribution,
)
from commerce_ops.infrastructure.audit.sqlite_repository import SQLiteAuditEventRepository

from .allocation_repository import (
    _assert_no_over_allocation, _change_fingerprint, _clean_key, _insert_change_history,
    _read_allocation_row, _read_strict_balance, _require_assigned, _require_schema,
    _storage_error, _write_allocation_row, _WRITER_CHANGE,
)
from .database import SQLiteDatabase
from ._time import encode_datetime
from .packaging_occupancy import apply_packaging_occupancy_effect_locked
from .fixed_bundle_occupancy import apply_fixed_bundle_distribution_effect_locked


def _document(plan: InventoryDistribution) -> str:
    return json.dumps({
        "distribution_id": plan.distribution_id, "operation_id": plan.operation_id,
        "product_key": plan.product_key, "actor_id": plan.actor_id,
        "idempotency_key": plan.idempotency_key, "reason": plan.reason,
        "created_at": plan.created_at.isoformat(), "status": plan.status.value,
        "balance_revisions": dict(plan.balance_revisions),
        "allocation_fingerprints": dict(plan.allocation_fingerprints),
        "allocation_snapshots": {
            sku: [{"channel_account_key": row.channel_account_key,
                   "confirmed_quantity": row.confirmed_quantity,
                   "unknown_exposure_quantity": row.unknown_exposure_quantity}
                  for row in rows]
            for sku, rows in plan.allocation_snapshots.items()
        },
        "bundle_target": ({
            "channel_account_key": plan.bundle_target.channel_account_key,
            "listing_key": plan.bundle_target.listing_key,
            "member_key": plan.bundle_target.member_key,
            "external_listing_id": plan.bundle_target.external_listing_id,
            "sale_identity": plan.bundle_target.sale_identity,
            "plan_id": plan.bundle_target.plan_id,
            "snapshot_seq": plan.bundle_target.snapshot_seq,
            "packaging_id": plan.bundle_target.packaging_id,
            "packaging_name": plan.bundle_target.packaging_name,
            "observed_quantity": plan.bundle_target.observed_quantity,
            "target_quantity": plan.bundle_target.target_quantity,
            "max_available_sets": plan.bundle_target.max_available_sets,
            "components": [{
                "internal_sku": row.internal_sku, "variant_id": row.variant_id,
                "quantity_per_set": row.quantity_per_set, "on_hand": row.on_hand,
                "balance_revision": row.balance_revision,
                "current_link_occupation": row.current_link_occupation,
                "target_required": row.target_required, "available": row.available,
                "reserve_delta": row.reserve_delta,
            } for row in plan.bundle_target.components],
        } if plan.bundle_target is not None else None),
        "items": [{
            "internal_sku": item.internal_sku, "status": item.status.value, "reason": item.reason,
            "steps": [{
                "step_index": step.step_index,
                "link": {"internal_sku": step.link.internal_sku,
                         "channel_account_key": step.link.channel_account_key,
                         "listing_key": step.link.listing_key,
                         "external_listing_id": step.link.external_listing_id,
                         "external_member_id": step.link.external_member_id,
                         "variant_id": step.link.variant_id,
                         "observed_quantity": step.link.observed_quantity,
                         "queried_at": step.link.queried_at.isoformat(),
                         "member_key": step.link.member_key,
                         "packaging_id": step.link.packaging_id,
                         "plan_id": step.link.plan_id,
                         "snapshot_seq": step.link.snapshot_seq,
                         "units_per_sale": step.link.units_per_sale,
                         "legacy_backfill_base_units": step.link.legacy_backfill_base_units,
                         "binding_version_id": step.link.binding_version_id,
                         "binding_effective_at": (step.link.binding_effective_at.isoformat()
                                                   if step.link.binding_effective_at is not None else None)},
                "target_quantity": step.target_quantity, "quantity_delta": step.quantity_delta,
                "status": step.status.value, "observed_after": step.observed_after,
                "reason": step.reason, "reconcile_only": step.reconcile_only,
            } for step in item.steps],
        } for item in plan.items],
    }, sort_keys=True, separators=(",", ":"))


def _decode(raw: str) -> InventoryDistribution:
    try:
        doc = json.loads(raw)
        items = []
        for item in doc["items"]:
            steps = []
            for step in item["steps"]:
                link = step["link"]
                steps.append(DistributionStep(
                    step_index=step["step_index"],
                    link=DistributionLink(
                        internal_sku=link["internal_sku"], channel_account_key=link["channel_account_key"],
                        listing_key=link["listing_key"], external_listing_id=link["external_listing_id"],
                        external_member_id=link["external_member_id"], observed_quantity=link["observed_quantity"],
                        variant_id=link["variant_id"],
                        queried_at=datetime.fromisoformat(link["queried_at"]),
                        member_key=link.get("member_key"), packaging_id=link.get("packaging_id"),
                        plan_id=link.get("plan_id"), snapshot_seq=link.get("snapshot_seq"),
                        units_per_sale=link.get("units_per_sale", 1),
                        legacy_backfill_base_units=link.get("legacy_backfill_base_units", 0),
                        binding_version_id=link.get("binding_version_id"),
                        binding_effective_at=(datetime.fromisoformat(link["binding_effective_at"])
                                              if link.get("binding_effective_at") is not None else None),
                    ), target_quantity=step["target_quantity"], quantity_delta=step["quantity_delta"],
                    status=DistributionStepStatus(step["status"]), observed_after=step["observed_after"],
                    reason=step["reason"], reconcile_only=bool(step.get("reconcile_only", False)),
                ))
            items.append(DistributionItem(item["internal_sku"], DistributionStatus(item["status"]), tuple(steps), item["reason"]))
        bundle_doc = doc.get("bundle_target")
        bundle_target = None
        if isinstance(bundle_doc, dict):
            bundle_target = BundleDistributionTarget(
                channel_account_key=bundle_doc["channel_account_key"], listing_key=bundle_doc["listing_key"],
                member_key=bundle_doc["member_key"], external_listing_id=bundle_doc["external_listing_id"],
                sale_identity=bundle_doc["sale_identity"], plan_id=bundle_doc["plan_id"],
                snapshot_seq=bundle_doc["snapshot_seq"], packaging_id=bundle_doc.get("packaging_id"),
                packaging_name=bundle_doc.get("packaging_name"),
                observed_quantity=bundle_doc["observed_quantity"], target_quantity=bundle_doc["target_quantity"],
                max_available_sets=bundle_doc["max_available_sets"],
                components=tuple(BundleDistributionComponent(**row) for row in bundle_doc["components"]),
            )
        return InventoryDistribution(
            distribution_id=doc["distribution_id"], operation_id=doc["operation_id"], product_key=doc["product_key"],
            actor_id=doc["actor_id"], idempotency_key=doc["idempotency_key"], reason=doc["reason"],
            created_at=datetime.fromisoformat(doc["created_at"]), status=DistributionStatus(doc["status"]),
            balance_revisions=doc["balance_revisions"], allocation_fingerprints=doc["allocation_fingerprints"],
            allocation_snapshots={sku: tuple(ChannelAllocation(
                sku, row["channel_account_key"], row["confirmed_quantity"],
                row["unknown_exposure_quantity"]
            ) for row in rows) for sku, rows in doc["allocation_snapshots"].items()},
            items=tuple(items), bundle_target=bundle_target,
        )
    except Exception as exc:  # noqa: BLE001 - persisted row corruption is one safe failure
        raise ConfigurationError("a stored inventory distribution is corrupt", details={"reason": "corrupt_distribution"}) from exc


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _same_request(left: InventoryDistribution, right: InventoryDistribution) -> bool:
    """幂等重放比较请求语义，忽略重试时变化的远端观测时间戳。"""
    if (left.distribution_id, left.operation_id, left.product_key, left.actor_id,
            left.idempotency_key, left.reason) != (
            right.distribution_id, right.operation_id, right.product_key, right.actor_id,
            right.idempotency_key, right.reason):
        return False
    if left.bundle_target != right.bundle_target:
        return False
    def targets(plan: InventoryDistribution) -> dict[str, dict[tuple[str, str, str], int]]:
        return {item.internal_sku: {(step.link.channel_account_key, step.link.listing_key,
                                    step.link.member_key or ""): step.target_quantity
                                    for step in item.steps} for item in plan.items}
    return targets(left) == targets(right)


def _pending_channel_job_blocks_sku(conn: sqlite3.Connection, internal_sku: str) -> bool:
    """Treat unresolved fixed-bundle jobs as blockers for each real component SKU."""
    return conn.execute(
        "SELECT 1 FROM channel_jobs j "
        "JOIN submissions s ON s.submission_id=j.submission_id "
        "LEFT JOIN channel_listing_members m ON m.channel_account_key=s.channel_account_key "
        "AND m.listing_key=s.listing_key "
        "LEFT JOIN fixed_bundle_listing_members bm ON bm.channel_account_key=s.channel_account_key "
        "AND bm.listing_key=s.listing_key "
        "WHERE j.status IN ('pending','running','unknown') AND (m.internal_sku=? OR EXISTS ("
        "SELECT 1 FROM json_each(bm.components_json) c "
        "WHERE json_extract(c.value,'$.internal_sku')=?)) LIMIT 1",
        (internal_sku, internal_sku),
    ).fetchone() is not None


class SQLiteInventoryDistributionStore:
    """分配同步 Store；计划、步骤、占用历史和 audit_events 共用一个 SQLite 事务。"""

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase")
        self._database = database
        self._audit = SQLiteAuditEventRepository(database)

    def create(self, distribution: InventoryDistribution, event: AuditEvent) -> None:
        if not isinstance(distribution, InventoryDistribution) or not isinstance(event, AuditEvent):
            raise TypeError("create requires an InventoryDistribution and AuditEvent")
        document = _document(distribution)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                existing = conn.execute("SELECT document_json FROM inventory_distributions WHERE distribution_id=?", (distribution.distribution_id,)).fetchone()
                if existing is not None:
                    prior = _decode(existing[0])
                    if not _same_request(prior, distribution):
                        raise ConflictError("the distribution identity already has different content", details={"reason": "content_conflict"})
                    return
                conn.execute("INSERT INTO inventory_distributions VALUES (?,?,?,?,?,?,?,?,?,?)", (
                    distribution.distribution_id, distribution.operation_id, distribution.product_key,
                    distribution.actor_id, distribution.idempotency_key, distribution.reason,
                    distribution.status.value, document, encode_datetime(distribution.created_at),
                    encode_datetime(distribution.created_at),
                ))
                conn.execute("INSERT INTO inventory_distribution_history VALUES (?,?,?,?,?)", (
                    distribution.distribution_id, 1, distribution.status.value, _sha256(document),
                    encode_datetime(distribution.created_at),
                ))
                self._audit.append_locked(conn, event)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get(self, distribution_id: str) -> InventoryDistribution | None:
        key = _clean_key(distribution_id, field="distribution_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = conn.execute("SELECT document_json FROM inventory_distributions WHERE distribution_id=?", (key,)).fetchone()
            return _decode(row[0]) if row else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_version(self, distribution_id: str) -> int:
        key = _clean_key(distribution_id, field="distribution_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = conn.execute("SELECT coalesce(max(sequence),0) FROM inventory_distribution_history WHERE distribution_id=?", (key,)).fetchone()
            return int(row[0]) if row is not None else 0
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_recent(self, product_key: str, limit: int = 20) -> Sequence[InventoryDistribution]:
        key = _clean_key(product_key, field="product_key")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise InvalidArgumentError("invalid distribution query", details={"field": "limit", "reason": "invalid_limit"})
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute("SELECT document_json FROM inventory_distributions WHERE product_key=? ORDER BY created_at DESC, distribution_id DESC LIMIT ?", (key, limit)).fetchall()
            return tuple(_decode(row[0]) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_pending(self, product_key: str) -> Sequence[InventoryDistribution]:
        """返回所有仍需执行/核对的计划，不按近期历史分页截断。"""
        key = _clean_key(product_key, field="product_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                "SELECT document_json FROM inventory_distributions "
                "WHERE product_key=? AND status IN ('QUEUED','RUNNING','UNKNOWN') "
                "ORDER BY created_at DESC, distribution_id DESC", (key,),
            ).fetchall()
            plans = tuple(_decode(row[0]) for row in rows)
            return tuple(plan for plan in plans if any(
                item.status in (DistributionStatus.QUEUED, DistributionStatus.RUNNING,
                                DistributionStatus.UNKNOWN)
                for item in plan.items
            ))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def peek_next(self) -> InventoryDistribution | None:
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute("SELECT document_json FROM inventory_distributions WHERE status IN ('QUEUED','RUNNING','UNKNOWN') ORDER BY created_at,distribution_id").fetchall()
            for row in rows:
                plan = _decode(row[0])
                if any(item.status in (DistributionStatus.QUEUED, DistributionStatus.RUNNING)
                       and any(step.status is DistributionStepStatus.QUEUED for step in item.steps)
                       for item in plan.items):
                    return plan
            return None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def confirm(self, distribution: InventoryDistribution, *, expected_status: DistributionStatus,
                actor_id: str, idempotency_key: str, event: AuditEvent) -> None:
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                if self._is_idempotent_replay(conn, actor_id, "confirm", idempotency_key,
                                              distribution.distribution_id):
                    return
                row = conn.execute("SELECT document_json,status FROM inventory_distributions WHERE distribution_id=?", (distribution.distribution_id,)).fetchone()
                if row is None:
                    raise InvalidStateError("the distribution was not found", details={"reason": "distribution_not_found"})
                current = _decode(row[0])
                if current.status is not expected_status or current != distribution:
                    raise ConflictError("the distribution changed before confirmation", details={"reason": "stale_distribution"})
                self._assert_snapshot_locked(conn, current)
                for item in current.items:
                    for step in item.steps:
                        self._assert_link_binding_locked(conn, step)
                if current.bundle_target is not None:
                    self._assert_bundle_occupancy_locked(conn, current)
                # A preview is non-blocking; confirmation serializes same-SKU
                # plans and existing publisher jobs under this SQLite write tx.
                for item in current.items:
                    active = conn.execute(
                        "SELECT document_json FROM inventory_distributions "
                        "WHERE product_key=? AND status IN ('QUEUED','RUNNING','UNKNOWN') "
                        "AND distribution_id<>?",
                        (current.product_key, current.distribution_id),
                    ).fetchall()
                    for active_row in active:
                        other = _decode(active_row[0])
                        if any(other_item.internal_sku == item.internal_sku and
                               other_item.status in (DistributionStatus.QUEUED, DistributionStatus.RUNNING, DistributionStatus.UNKNOWN)
                               for other_item in other.items):
                            raise ConflictError("another distribution is unresolved for this sku",
                                                details={"field": "internal_sku", "reason": "distribution_pending"})
                    for step in item.steps:
                        if _pending_channel_job_blocks_sku(conn, item.internal_sku):
                            raise ConflictError("an existing channel job is unresolved for this sku",
                                                details={"field": "internal_sku", "reason": "channel_job_pending"})
                for item_index, item in enumerate(current.items):
                    for step in item.steps:
                        if step.link.legacy_backfill_base_units:
                            self._apply_link_effect(conn, current, item_index, step, "legacy-backfill",
                                "BACKFILL_CONFIRMED", step.link.legacy_backfill_base_units,
                                event.occurred_at)
                queued_items = tuple(
                    replace(item, status=DistributionStatus.QUEUED)
                    if item.status is DistributionStatus.PREVIEW else item
                    for item in current.items
                )
                queued = replace(current, status=DistributionStatus.QUEUED, items=queued_items)
                self._persist_locked(conn, queued, event)
                self._record_idempotency(conn, actor_id, "confirm", idempotency_key,
                                         distribution.distribution_id)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _assert_snapshot_locked(self, conn: sqlite3.Connection, plan: InventoryDistribution) -> None:
        for sku, expected_revision in plan.balance_revisions.items():
            _require_assigned(conn, sku)
            balance = _read_strict_balance(conn, sku)
            actual = balance.revision if balance is not None else 0
            if actual != expected_revision:
                raise ConflictError("the inventory changed after preview", details={"field": "internal_sku", "reason": "balance_revision_conflict"})
            rows = conn.execute("SELECT channel_account_key,confirmed_quantity,unknown_exposure_quantity FROM channel_allocations WHERE internal_sku=? ORDER BY channel_account_key", (sku,)).fetchall()
            body = [{"account": str(r[0]), "confirmed": int(r[1]), "unknown": int(r[2])} for r in rows]
            if _sha256(json.dumps(body, sort_keys=True, separators=(",", ":"))) != plan.allocation_fingerprints[sku]:
                raise ConflictError("the allocation changed after preview", details={"field": "internal_sku", "reason": "allocation_revision_conflict"})

    @staticmethod
    def _assert_bundle_occupancy_locked(conn: sqlite3.Connection, plan: InventoryDistribution) -> None:
        target = plan.bundle_target
        if target is None:
            return
        for component in target.components:
            row = conn.execute(
                "SELECT sale_identity,plan_id,snapshot_seq,component_quantity,base_units,state "
                "FROM fixed_bundle_channel_occupancy WHERE channel_account_key=? AND listing_key=? "
                "AND member_key=? AND internal_sku=?",
                (target.channel_account_key, target.listing_key, target.member_key, component.internal_sku),
            ).fetchone()
            if row is None:
                raise ConflictError("fixed-bundle occupancy is missing", details={"reason": "fixed_bundle_occupancy_conflict"})
            elif (tuple(row[:4]) != (target.sale_identity, target.plan_id, target.snapshot_seq, component.quantity_per_set)
                  or int(row[4]) != component.current_link_occupation or str(row[5]) != "confirmed"):
                raise ConflictError("fixed-bundle occupancy changed after preview", details={"reason": "fixed_bundle_occupancy_conflict"})

    def claim_next(self, *, event_factory: object) -> tuple[InventoryDistribution, DistributionItem, DistributionStep] | None:
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                candidates = conn.execute("SELECT distribution_id,document_json FROM inventory_distributions WHERE status IN ('QUEUED','RUNNING','UNKNOWN') ORDER BY created_at,distribution_id").fetchall()
                for candidate in candidates:
                    plan = _decode(candidate[1])
                    found = None
                    for item_index, item in enumerate(plan.items):
                        if item.status not in (DistributionStatus.QUEUED, DistributionStatus.RUNNING):
                            continue
                        step = next((s for s in item.steps if s.status is DistributionStepStatus.QUEUED), None)
                        if step is not None:
                            found = (item_index, item, step)
                            break
                    if found is None:
                        continue
                    item_index, item, step = found
                    if plan.bundle_target is not None:
                        claimed = self._claim_bundle_locked(conn, plan, event_factory)
                        if claimed is not None:
                            return claimed
                        continue
                    self._assert_link_binding_locked(
                        conn, step,
                        expected_unknown=(step.quantity_delta if step.reconcile_only and step.quantity_delta > 0 else 0),
                    )
                    balance = _read_strict_balance(conn, step.link.internal_sku)
                    actual_revision = balance.revision if balance is not None else 0
                    expected_revision = plan.balance_revisions[step.link.internal_sku]
                    allocation_matches = self._allocation_matches_plan(conn, plan, item)
                    revision_changed = actual_revision != expected_revision
                    if step.reconcile_only and not allocation_matches:
                        self._mark_item_unknown(conn, plan, item_index, item, event_factory,
                                                "allocation_changed_during_reconciliation")
                        continue
                    if (revision_changed and not step.reconcile_only) or not allocation_matches:
                        self._mark_item_needs_review(conn, plan, item_index, item, event_factory,
                                                     "inventory_or_allocation_changed")
                        continue
                    base = _read_allocation_row(conn, step.link.internal_sku, step.link.channel_account_key)
                    base = base or ChannelAllocation(step.link.internal_sku, step.link.channel_account_key, 0, 0)
                    if step.quantity_delta < 0 and base.confirmed_quantity < abs(step.quantity_delta):
                        self._mark_item_needs_review(conn, plan, item_index, item, event_factory,
                                                     "allocation_revision_conflict")
                        continue
                    resulting = base
                    status = OccupancyChangeStatus.QUEUED
                    if step.quantity_delta > 0 and not step.reconcile_only:
                        resulting = ChannelAllocation(base.internal_sku, base.channel_account_key, base.confirmed_quantity, base.unknown_exposure_quantity + step.quantity_delta)
                        try:
                            _assert_no_over_allocation(conn, internal_sku=base.internal_sku, affected_channel=base.channel_account_key, base=base, resulting=resulting)
                        except ConflictError:
                            self._mark_item_needs_review(conn, plan, item_index, item, event_factory,
                                                         "would_over_allocate")
                            continue
                        status = OccupancyChangeStatus.UNKNOWN  # reserved safety exposure before the external write
                        change = self._change(plan, item_index, step, status)
                        _insert_change_history(conn, change=change, resulting=resulting, fingerprint=_change_fingerprint(change, resulting))
                        _write_allocation_row(conn, allocation=resulting, writer_type=_WRITER_CHANGE, writer_id=change.change_id, writer_state=status.value)
                        claim_event = event_factory(plan, item, step)
                        self._apply_link_effect(conn, plan, item_index, step, "reserve", "RESERVE_UNKNOWN",
                                                step.quantity_delta, claim_event.occurred_at)
                    else:
                        claim_event = event_factory(plan, item, step)
                    running_step = replace(step, status=DistributionStepStatus.RUNNING)
                    running_item = replace(item, status=DistributionStatus.RUNNING, steps=tuple(running_step if s.step_index == step.step_index else s for s in item.steps))
                    items = tuple(running_item if idx == item_index else other for idx, other in enumerate(plan.items))
                    running_plan = replace(plan, status=DistributionStatus.RUNNING, items=items)
                    self._persist_locked(conn, running_plan, claim_event)
                    return running_plan, running_item, running_step
                return None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _claim_bundle_locked(self, conn: sqlite3.Connection, plan: InventoryDistribution,
                             event_factory: object):
        target = plan.bundle_target
        if target is None:
            return None
        self._assert_bundle_occupancy_locked(conn, plan)
        steps_by_sku = {item.internal_sku: (index, item, item.steps[0]) for index, item in enumerate(plan.items)}
        for component in target.components:
            item_index, item, step = steps_by_sku[component.internal_sku]
            balance = _read_strict_balance(conn, component.internal_sku)
            revision_changed = ((balance.revision if balance is not None else 0)
                                != plan.balance_revisions[component.internal_sku])
            allocation_matches = self._allocation_matches_plan(conn, plan, item)
            if step.reconcile_only and not allocation_matches:
                # Reconciliation is a read-only proof of a prior remote write.
                # A changed stock balance does not invalidate that proof, but an
                # allocation change means another writer owns part of the exposure.
                self._mark_bundle_unknown(conn, plan, event_factory,
                                          "allocation_changed_during_reconciliation")
                return None
            if (revision_changed and not step.reconcile_only) or not allocation_matches:
                self._mark_bundle_needs_review(conn, plan, event_factory, "inventory_or_allocation_changed")
                return None
            if step.quantity_delta > 0 and not step.reconcile_only:
                current = _read_allocation_row(conn, component.internal_sku, target.channel_account_key)
                current = current or ChannelAllocation(component.internal_sku, target.channel_account_key, 0, 0)
                resulting = ChannelAllocation(component.internal_sku, target.channel_account_key,
                    current.confirmed_quantity, current.unknown_exposure_quantity + step.quantity_delta)
                try:
                    _assert_no_over_allocation(conn, internal_sku=component.internal_sku,
                        affected_channel=target.channel_account_key, base=current, resulting=resulting)
                except ConflictError:
                    self._mark_bundle_needs_review(conn, plan, event_factory, "would_over_allocate")
                    return None
        claim_event = event_factory(plan, plan.items[0], plan.items[0].steps[0])
        for component in target.components:
            item_index, item, step = steps_by_sku[component.internal_sku]
            if step.quantity_delta > 0 and not step.reconcile_only:
                current = _read_allocation_row(conn, component.internal_sku, target.channel_account_key)
                current = current or ChannelAllocation(component.internal_sku, target.channel_account_key, 0, 0)
                resulting = ChannelAllocation(component.internal_sku, target.channel_account_key,
                    current.confirmed_quantity, current.unknown_exposure_quantity + step.quantity_delta)
                change = self._change(plan, item_index, step, OccupancyChangeStatus.UNKNOWN)
                _insert_change_history(conn, change=change, resulting=resulting,
                    fingerprint=_change_fingerprint(change, resulting))
                _write_allocation_row(conn, allocation=resulting, writer_type=_WRITER_CHANGE,
                    writer_id=change.change_id, writer_state=OccupancyChangeStatus.UNKNOWN.value)
            apply_fixed_bundle_distribution_effect_locked(conn, plan=plan, component=component,
                outcome="reserved", occurred_at=claim_event.occurred_at)
        updated_items = []
        for item in plan.items:
            step = item.steps[0]
            running_step = replace(step, status=DistributionStepStatus.RUNNING)
            updated_items.append(replace(item, status=DistributionStatus.RUNNING, steps=(running_step,)))
        running = replace(plan, status=DistributionStatus.RUNNING, items=tuple(updated_items))
        first_item, first_step = running.items[0], running.items[0].steps[0]
        self._persist_locked(conn, running, claim_event)
        return running, first_item, first_step

    def _mark_bundle_needs_review(self, conn: sqlite3.Connection, plan: InventoryDistribution,
                                  event_factory: object, reason: str) -> None:
        updated_items = []
        for item in plan.items:
            step = replace(item.steps[0], status=DistributionStepStatus.NEEDS_REVIEW, reason=reason)
            updated_items.append(replace(item, status=DistributionStatus.NEEDS_REVIEW,
                                         steps=(step,), reason=reason))
        updated = replace(plan, status=DistributionStatus.NEEDS_REVIEW, items=tuple(updated_items))
        self._persist_locked(conn, updated, event_factory(updated, updated.items[0], updated.items[0].steps[0]))

    def _mark_bundle_unknown(self, conn: sqlite3.Connection, plan: InventoryDistribution,
                             event_factory: object, reason: str) -> None:
        """Keep every component retryable as UNKNOWN when reconciliation is inconclusive."""
        updated_items = []
        for item in plan.items:
            step = replace(item.steps[0], status=DistributionStepStatus.UNKNOWN, reason=reason)
            updated_items.append(replace(item, status=DistributionStatus.UNKNOWN,
                                         steps=(step,), reason=reason))
        updated = replace(plan, status=DistributionStatus.UNKNOWN, items=tuple(updated_items))
        self._persist_locked(conn, updated, event_factory(updated, updated.items[0], updated.items[0].steps[0]))

    @staticmethod
    def _allocation_matches_plan(conn: sqlite3.Connection, plan: InventoryDistribution,
                                 item: DistributionItem) -> bool:
        expected = {row.channel_account_key: [row.confirmed_quantity, row.unknown_exposure_quantity]
                    for row in plan.allocation_snapshots[item.internal_sku]}
        for step in item.steps:
            if step.status is not DistributionStepStatus.SUCCEEDED:
                if step.reconcile_only and step.quantity_delta > 0:
                    row = expected.setdefault(step.link.channel_account_key, [0, 0])
                    row[1] += step.quantity_delta
                continue
            row = expected.setdefault(step.link.channel_account_key, [0, 0])
            if step.quantity_delta > 0:
                row[0] += step.quantity_delta
            else:
                row[0] += step.quantity_delta
        rows = conn.execute("SELECT channel_account_key,confirmed_quantity,unknown_exposure_quantity "
                            "FROM channel_allocations WHERE internal_sku=?",
                            (item.internal_sku,)).fetchall()
        actual = {str(row[0]): [int(row[1]), int(row[2])] for row in rows}
        expected = {key: value for key, value in expected.items() if value != [0, 0]}
        actual = {key: value for key, value in actual.items() if value != [0, 0]}
        return actual == expected

    def _mark_item_needs_review(self, conn: sqlite3.Connection, plan: InventoryDistribution,
                                item_index: int, item: DistributionItem, event_factory: object,
                                reason: str) -> None:
        steps = tuple(replace(step, status=DistributionStepStatus.NEEDS_REVIEW, reason=reason)
                      if step.status in (DistributionStepStatus.QUEUED, DistributionStepStatus.RUNNING)
                      else step for step in item.steps)
        failed_item = replace(item, status=DistributionStatus.NEEDS_REVIEW, steps=steps, reason=reason)
        items = tuple(failed_item if index == item_index else other
                      for index, other in enumerate(plan.items))
        overall = self._overall_status(items)
        updated = replace(plan, status=overall, items=items)
        event_step = next((step for step in steps if step.status is DistributionStepStatus.NEEDS_REVIEW), item.steps[0])
        self._persist_locked(conn, updated, event_factory(updated, failed_item, event_step))

    def _mark_item_unknown(self, conn: sqlite3.Connection, plan: InventoryDistribution,
                           item_index: int, item: DistributionItem, event_factory: object,
                           reason: str) -> None:
        steps = tuple(
            replace(step, status=DistributionStepStatus.UNKNOWN, reason=reason)
            if step.status is DistributionStepStatus.UNKNOWN
            or step.status is DistributionStepStatus.RUNNING
            or (step.status is DistributionStepStatus.QUEUED and step.reconcile_only)
            else replace(step, status=DistributionStepStatus.NEEDS_REVIEW,
                         reason="prior_step_incomplete")
            if step.status is DistributionStepStatus.QUEUED
            else step
            for step in item.steps
        )
        unknown_item = replace(item, status=DistributionStatus.UNKNOWN, steps=steps, reason=reason)
        items = tuple(unknown_item if index == item_index else other
                      for index, other in enumerate(plan.items))
        updated = replace(plan, status=self._overall_status(items), items=items)
        event_step = next((step for step in steps if step.status is DistributionStepStatus.UNKNOWN), item.steps[0])
        self._persist_locked(conn, updated, event_factory(updated, unknown_item, event_step))

    @staticmethod
    def _overall_status(items: Sequence[DistributionItem]) -> DistributionStatus:
        if any(item.status in (DistributionStatus.QUEUED, DistributionStatus.RUNNING) for item in items):
            return DistributionStatus.RUNNING
        if any(item.status is DistributionStatus.UNKNOWN for item in items):
            return DistributionStatus.UNKNOWN
        if any(item.status in (DistributionStatus.FAILED, DistributionStatus.NEEDS_REVIEW) for item in items):
            return DistributionStatus.FAILED
        return DistributionStatus.SUCCEEDED

    @staticmethod
    def _item_status_from_steps(steps: Sequence[DistributionStep]) -> DistributionStatus:
        statuses = {step.status for step in steps}
        if statuses & {DistributionStepStatus.QUEUED, DistributionStepStatus.RUNNING}:
            return DistributionStatus.RUNNING
        if DistributionStepStatus.UNKNOWN in statuses:
            return DistributionStatus.UNKNOWN
        if DistributionStepStatus.NEEDS_REVIEW in statuses:
            return DistributionStatus.NEEDS_REVIEW
        if DistributionStepStatus.FAILED in statuses:
            return DistributionStatus.FAILED
        return DistributionStatus.SUCCEEDED

    def settle_step(self, distribution: InventoryDistribution, item: DistributionItem, step: DistributionStep, allocation: ChannelAllocation, *, expected_balance_revision: int, outcome: str, reason: str | None, event: AuditEvent) -> None:
        if outcome not in {"succeeded", "failed", "unknown", "needs_review"}:
            raise InvalidArgumentError("invalid distribution outcome", details={"field": "outcome", "reason": "invalid_outcome"})
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                row = conn.execute("SELECT document_json FROM inventory_distributions WHERE distribution_id=?", (distribution.distribution_id,)).fetchone()
                if row is None:
                    raise InvalidStateError("the distribution was not found", details={"reason": "distribution_not_found"})
                stored = _decode(row[0])
                stored_item = next((x for x in stored.items if x.internal_sku == item.internal_sku), None)
                stored_step = next((x for x in stored_item.steps if x.step_index == step.step_index), None) if stored_item else None
                if stored_step is None or stored_step.status not in (DistributionStepStatus.RUNNING, DistributionStepStatus.UNKNOWN) or stored_step != step:
                    raise ConflictError("the distribution step changed concurrently", details={"reason": "stale_step"})
                if stored.bundle_target is not None:
                    self._settle_bundle_locked(conn, stored, outcome=outcome, reason=reason,
                                               observed_after=allocation.confirmed_quantity,
                                               event=event)
                    return
                current = _read_allocation_row(conn, step.link.internal_sku, step.link.channel_account_key)
                current = current or ChannelAllocation(step.link.internal_sku, step.link.channel_account_key, 0, 0)
                resulting = current
                terminal = DistributionStepStatus(outcome.upper())
                if outcome == "succeeded":
                    if step.quantity_delta > 0:
                        if current.unknown_exposure_quantity < step.quantity_delta:
                            raise InvalidStateError("the pending exposure is missing", details={"reason": "allocation_state_invalid"})
                        resulting = ChannelAllocation(current.internal_sku, current.channel_account_key, current.confirmed_quantity + step.quantity_delta, current.unknown_exposure_quantity - step.quantity_delta)
                    else:
                        if current.confirmed_quantity < abs(step.quantity_delta):
                            raise ConflictError("the allocation changed before confirmation", details={"reason": "allocation_revision_conflict"})
                        resulting = ChannelAllocation(current.internal_sku, current.channel_account_key, current.confirmed_quantity + step.quantity_delta, current.unknown_exposure_quantity)
                    _assert_no_over_allocation(conn, internal_sku=current.internal_sku, affected_channel=current.channel_account_key, base=current, resulting=resulting)
                elif outcome == "failed" and step.quantity_delta > 0 and current.unknown_exposure_quantity >= step.quantity_delta:
                    resulting = ChannelAllocation(current.internal_sku, current.channel_account_key, current.confirmed_quantity, current.unknown_exposure_quantity - step.quantity_delta)
                if resulting != current:
                    status = OccupancyChangeStatus.SUCCEEDED if outcome == "succeeded" else OccupancyChangeStatus.FAILED
                    change = self._change(stored, stored.items.index(stored_item), stored_step, status)
                    _insert_change_history(conn, change=change, resulting=resulting, fingerprint=_change_fingerprint(change, resulting))
                    _write_allocation_row(conn, allocation=resulting, writer_type=_WRITER_CHANGE, writer_id=change.change_id, writer_state=status.value)
                    if outcome == "succeeded":
                        effect_kind = "CONFIRM_DISTRIBUTION" if step.quantity_delta > 0 else "RELEASE_DISTRIBUTION"
                        effect_amount = abs(step.quantity_delta)
                    elif outcome == "failed" and step.quantity_delta > 0:
                        effect_kind, effect_amount = "RELEASE_UNKNOWN", step.quantity_delta
                    else:
                        effect_kind = None
                        effect_amount = 0
                    if effect_kind is not None:
                        self._apply_link_effect(conn, stored, stored.items.index(stored_item), stored_step,
                                                outcome, effect_kind, effect_amount, event.occurred_at)
                next_step = replace(stored_step, status=terminal, observed_after=allocation.confirmed_quantity if outcome == "succeeded" else allocation.confirmed_quantity if outcome in ("unknown", "needs_review") else stored_step.observed_after, reason=None if outcome == "succeeded" else reason or outcome)
                next_steps = tuple(next_step if s.step_index == stored_step.step_index else s for s in stored_item.steps)
                # A failed or uncertain step blocks later steps for this SKU, while other SKUs continue.
                if outcome in ("failed", "unknown", "needs_review"):
                    next_steps = tuple(s if s.step_index <= stored_step.step_index or s.status is not DistributionStepStatus.QUEUED else replace(s, status=DistributionStepStatus.NEEDS_REVIEW, reason="prior_step_incomplete") for s in next_steps)
                item_status = self._item_status_from_steps(next_steps)
                item_after = replace(stored_item, status=item_status, steps=next_steps,
                                     reason=None if item_status is DistributionStatus.SUCCEEDED else reason or stored_item.reason)
                items = tuple(item_after if i.internal_sku == stored_item.internal_sku else i for i in stored.items)
                overall = self._overall_status(items)
                final = replace(stored, status=overall, items=items)
                self._persist_locked(conn, final, event)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _settle_bundle_locked(self, conn: sqlite3.Connection, plan: InventoryDistribution, *,
                              outcome: str, reason: str | None, observed_after: int,
                              event: AuditEvent) -> None:
        target = plan.bundle_target
        if target is None:
            raise InvalidStateError("fixed-bundle plan is missing", details={"reason": "invalid_distribution"})
        terminal = (DistributionStepStatus.SUCCEEDED if outcome == "succeeded" else
                    DistributionStepStatus.FAILED if outcome == "failed" else
                    DistributionStepStatus.UNKNOWN)
        for index, item in enumerate(plan.items):
            step = item.steps[0]
            component = next((row for row in target.components if row.internal_sku == item.internal_sku), None)
            if component is None:
                raise InvalidStateError("fixed-bundle component is missing", details={"reason": "component_mismatch"})
            current = _read_allocation_row(conn, item.internal_sku, target.channel_account_key)
            current = current or ChannelAllocation(item.internal_sku, target.channel_account_key, 0, 0)
            resulting = current
            if outcome == "succeeded":
                if step.quantity_delta > 0:
                    if current.unknown_exposure_quantity < step.quantity_delta:
                        raise InvalidStateError("the fixed-bundle reserve is missing", details={"reason": "allocation_state_invalid"})
                    resulting = ChannelAllocation(item.internal_sku, target.channel_account_key,
                        current.confirmed_quantity + step.quantity_delta,
                        current.unknown_exposure_quantity - step.quantity_delta)
                else:
                    if current.confirmed_quantity < abs(step.quantity_delta):
                        raise ConflictError("the fixed-bundle occupancy changed before settlement", details={"reason": "allocation_revision_conflict"})
                    resulting = ChannelAllocation(item.internal_sku, target.channel_account_key,
                        current.confirmed_quantity + step.quantity_delta, current.unknown_exposure_quantity)
                _assert_no_over_allocation(conn, internal_sku=item.internal_sku,
                    affected_channel=target.channel_account_key, base=current, resulting=resulting)
            elif outcome == "failed" and step.quantity_delta > 0:
                if current.unknown_exposure_quantity < step.quantity_delta:
                    raise InvalidStateError("the fixed-bundle reserve is missing", details={"reason": "allocation_state_invalid"})
                resulting = ChannelAllocation(item.internal_sku, target.channel_account_key,
                    current.confirmed_quantity, current.unknown_exposure_quantity - step.quantity_delta)
            if resulting != current:
                status = OccupancyChangeStatus.SUCCEEDED if outcome == "succeeded" else OccupancyChangeStatus.FAILED
                change = self._change(plan, index, step, status)
                _insert_change_history(conn, change=change, resulting=resulting,
                    fingerprint=_change_fingerprint(change, resulting))
                _write_allocation_row(conn, allocation=resulting, writer_type=_WRITER_CHANGE,
                    writer_id=change.change_id, writer_state=status.value)
            effect_outcome = "confirmed" if outcome == "succeeded" else "failed" if outcome == "failed" else "unknown"
            apply_fixed_bundle_distribution_effect_locked(conn, plan=plan, component=component,
                outcome=effect_outcome, occurred_at=event.occurred_at)

        updated_items = []
        for item in plan.items:
            old = item.steps[0]
            new_step = replace(old, status=terminal,
                observed_after=observed_after if outcome != "failed" else old.observed_after,
                reason=None if outcome == "succeeded" else reason or outcome)
            updated_items.append(replace(item,
                status=DistributionStatus.SUCCEEDED if outcome == "succeeded" else
                       DistributionStatus.FAILED if outcome == "failed" else DistributionStatus.UNKNOWN,
                steps=(new_step,), reason=None if outcome == "succeeded" else reason or outcome))
        final = replace(plan,
            status=DistributionStatus.SUCCEEDED if outcome == "succeeded" else
                   DistributionStatus.FAILED if outcome == "failed" else DistributionStatus.UNKNOWN,
            items=tuple(updated_items))
        self._persist_locked(conn, final, event)

    def queue_reconcile(self, distribution: InventoryDistribution, *, actor_id: str,
                        idempotency_key: str, event: AuditEvent) -> None:
        if not idempotency_key:
            raise InvalidArgumentError("an idempotency key is required", details={"field": "idempotency_key", "reason": "required"})
        # Reconciliation is a durable read-only job. The worker will retain UNKNOWN unless exact frozen link and quantity evidence exists.
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                if self._is_idempotent_replay(conn, actor_id, "reconcile", idempotency_key,
                                              distribution.distribution_id):
                    return
                current_row = conn.execute("SELECT document_json FROM inventory_distributions WHERE distribution_id=?", (distribution.distribution_id,)).fetchone()
                if current_row is None:
                    raise InvalidStateError("the distribution was not found", details={"reason": "distribution_not_found"})
                current = _decode(current_row[0])
                if current.status is not DistributionStatus.UNKNOWN:
                    raise ConflictError("only an unknown distribution may be reconciled", details={"reason": "distribution_not_unknown"})
                queued_items = tuple(replace(i, status=DistributionStatus.QUEUED) if i.status is DistributionStatus.UNKNOWN else i for i in current.items)
                queued_steps = tuple(replace(s, status=DistributionStepStatus.QUEUED, reconcile_only=True) if s.status is DistributionStepStatus.UNKNOWN else s for i in queued_items for s in i.steps)
                rebuilt = []
                cursor = 0
                for i in queued_items:
                    n = len(i.steps)
                    rebuilt.append(replace(i, steps=queued_steps[cursor:cursor+n]))
                    cursor += n
                queued = replace(current, status=DistributionStatus.QUEUED, items=tuple(rebuilt))
                self._persist_locked(conn, queued, event)
                self._record_idempotency(conn, actor_id, "reconcile", idempotency_key,
                                         distribution.distribution_id)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def recover_running(self, *, event_factory: object) -> int:
        conn = self._database.connect()
        recovered = 0
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                rows = conn.execute("SELECT document_json FROM inventory_distributions WHERE status='RUNNING' ORDER BY created_at,distribution_id").fetchall()
                for row in rows:
                    plan = _decode(row[0])
                    items = []
                    changed = False
                    for item in plan.items:
                        running_indices = [step.step_index for step in item.steps
                                           if step.status is DistributionStepStatus.RUNNING]
                        interrupted_at = min(running_indices) if running_indices else None
                        steps = tuple(
                            replace(step, status=DistributionStepStatus.UNKNOWN, reason="worker_interrupted")
                            if step.status is DistributionStepStatus.RUNNING
                            else replace(step, status=DistributionStepStatus.NEEDS_REVIEW,
                                         reason="prior_step_interrupted")
                            if interrupted_at is not None and step.step_index > interrupted_at
                            and step.status is DistributionStepStatus.QUEUED
                            else step for step in item.steps
                        )
                        if steps != item.steps:
                            changed = True
                            item = replace(item, status=self._item_status_from_steps(steps),
                                           steps=steps, reason="worker_interrupted")
                        items.append(item)
                    if changed:
                        final_items = tuple(items)
                        final = replace(plan, status=self._overall_status(final_items), items=final_items)
                        self._persist_locked(conn, final, event_factory(final))
                        recovered += 1
            return recovered
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _change(plan: InventoryDistribution, item_index: int, step: DistributionStep, status: OccupancyChangeStatus) -> OccupancyChange:
        change_id = _sha256(f"inventory-distribution-step\n{plan.distribution_id}\n{item_index}\n{step.step_index}")
        return OccupancyChange(change_id, plan.operation_id, step.link.internal_sku, step.link.channel_account_key, step.quantity_delta, status=status)

    @staticmethod
    def _apply_link_effect(conn: sqlite3.Connection, plan: InventoryDistribution, item_index: int,
                           step: DistributionStep, phase: str, kind: str, base_units: int,
                           occurred_at: datetime) -> None:
        link = step.link
        if link.binding_version_id is not None:
            from .existing_listing_binding import append_binding_occupancy_effect_locked

            effects = {
                "RESERVE_UNKNOWN": ("RESERVE_UNKNOWN", 0, base_units),
                "CONFIRM_DISTRIBUTION": ("CONFIRM_UNKNOWN", base_units, -base_units),
                "RELEASE_DISTRIBUTION": ("RELEASE_CONFIRMED", -base_units, 0),
                "RELEASE_UNKNOWN": ("RELEASE_UNKNOWN", 0, -base_units),
            }
            effect = effects.get(kind)
            if effect is None:
                raise InvalidStateError("unsupported binding occupancy transition",
                                        details={"reason": "binding_occupancy_effect_invalid"})
            binding_kind, confirmed_delta, unknown_delta = effect
            effect_id = _sha256(f"{plan.distribution_id}\n{item_index}\n{step.step_index}\n{phase}")
            facts = json.dumps({
                "effect_id": effect_id,
                "binding_version_id": link.binding_version_id,
                "binding_effective_at": link.binding_effective_at.isoformat(),
                "effect_kind": binding_kind,
                "confirmed_delta": confirmed_delta,
                "unknown_delta": unknown_delta,
            }, sort_keys=True, separators=(",", ":"))
            append_binding_occupancy_effect_locked(
                conn, effect_id=effect_id, binding_version_id=link.binding_version_id,
                effect_kind=binding_kind, confirmed_delta=confirmed_delta,
                unknown_delta=unknown_delta, fingerprint=_sha256(facts),
                occurred_at=encode_datetime(occurred_at), internal_sku=link.internal_sku,
            )
            return
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_link_occupancy'").fetchone() is None:
            if link.units_per_sale > 1:
                raise InvalidStateError("packaging occupancy schema is unavailable", details={"reason": "schema_not_initialized"})
            return
        if link.member_key is None or link.plan_id is None or link.snapshot_seq is None:
            if link.units_per_sale > 1:
                raise InvalidStateError("packaging occupancy identity is incomplete", details={"reason": "packaging_snapshot_unavailable"})
            return  # legacy single-unit jobs remain on the aggregate ledger only
        apply_packaging_occupancy_effect_locked(
            conn, effect_id=_sha256(f"{plan.distribution_id}\n{item_index}\n{step.step_index}\n{phase}"),
            account_key=link.channel_account_key, listing_key=link.listing_key,
            member_key=link.member_key, internal_sku=link.internal_sku,
            packaging_id=link.packaging_id, plan_id=link.plan_id, snapshot_seq=link.snapshot_seq,
            units_per_sale=link.units_per_sale, effect_kind=kind, base_units=base_units,
            occurred_at=occurred_at,
        )

    @staticmethod
    def _assert_link_binding_locked(conn: sqlite3.Connection, step: DistributionStep,
                                    *, expected_unknown: int = 0) -> None:
        link = step.link
        if link.member_key is None:
            if link.binding_version_id is not None:
                raise ConflictError("the binding member identity is incomplete", details={"reason": "binding_version_conflict"})
            return
        binding_schema = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='existing_listing_binding_versions'"
        ).fetchone()
        if binding_schema is None:
            if link.binding_version_id is not None:
                raise InvalidStateError("listing binding storage is unavailable",
                                        details={"reason": "binding_schema_unavailable"})
            return
        from .existing_listing_binding import get_effective_link_occupancy

        occupancy = get_effective_link_occupancy(
            conn, link.channel_account_key, link.listing_key, link.member_key,
            internal_sku=link.internal_sku,
        )
        if link.binding_version_id is None:
            if occupancy is not None:
                raise ConflictError("the listing binding changed after distribution preview", details={"reason": "binding_version_conflict"})
            return
        expected = {
            "binding_version_id": link.binding_version_id,
            "internal_sku": link.internal_sku,
            "confirmed_base_units": link.confirmed_base_quantity,
            "unknown_base_units": expected_unknown,
        }
        expected.update({"plan_id": link.plan_id, "snapshot_seq": link.snapshot_seq})
        if occupancy is not None and occupancy.get("target_kind") in {"single", "fixed_bundle"}:
            expected["quantity_per_sale"] = link.units_per_sale
        else:
            expected.update({"packaging_id": link.packaging_id, "units_per_sale": link.units_per_sale})
        if not isinstance(occupancy, dict) or any(occupancy.get(key) != value for key, value in expected.items()):
            raise ConflictError("the effective binding occupancy changed after distribution preview",
                                details={"reason": "binding_version_conflict"})

    def _persist_locked(self, conn: sqlite3.Connection, plan: InventoryDistribution, event: AuditEvent) -> None:
        document = _document(plan)
        row = conn.execute("SELECT status,document_json FROM inventory_distributions WHERE distribution_id=?", (plan.distribution_id,)).fetchone()
        sequence = 1
        if row is not None:
            sequence = int(conn.execute("SELECT coalesce(max(sequence),0)+1 FROM inventory_distribution_history WHERE distribution_id=?", (plan.distribution_id,)).fetchone()[0])
            conn.execute("UPDATE inventory_distributions SET status=?,document_json=?,updated_at=? WHERE distribution_id=? AND status=?", (plan.status.value, document, encode_datetime(event.occurred_at), plan.distribution_id, row[0]))
            if conn.execute("SELECT changes()").fetchone()[0] != 1:
                raise ConflictError("the distribution changed concurrently", details={"reason": "stale_distribution"})
        else:
            raise InvalidStateError("the distribution was not found", details={"reason": "distribution_not_found"})
        conn.execute("INSERT INTO inventory_distribution_history VALUES (?,?,?,?,?)", (plan.distribution_id, sequence, plan.status.value, _sha256(document), encode_datetime(event.occurred_at)))
        self._audit.append_locked(conn, event)

    @staticmethod
    def _is_idempotent_replay(conn: sqlite3.Connection, actor_id: str, operation: str,
                              idempotency_key: str, distribution_id: str) -> bool:
        row = conn.execute(
            "SELECT distribution_id FROM inventory_distribution_idempotency "
            "WHERE actor_id=? AND operation=? AND idempotency_key=?",
            (actor_id, operation, idempotency_key),
        ).fetchone()
        if row is None:
            return False
        if row[0] != distribution_id:
            raise ConflictError("the idempotency key was already used for another distribution",
                                details={"reason": "idempotency_conflict"})
        return True

    @staticmethod
    def _record_idempotency(conn: sqlite3.Connection, actor_id: str, operation: str,
                            idempotency_key: str, distribution_id: str) -> None:
        conn.execute(
            "INSERT INTO inventory_distribution_idempotency "
            "(actor_id,operation,idempotency_key,distribution_id) VALUES (?,?,?,?)",
            (actor_id, operation, idempotency_key, distribution_id),
        )
