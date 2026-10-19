"""SQLite readers for append-only existing-listing packaging bindings."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from contextlib import nullcontext
from typing import Any
from uuid import uuid4

from commerce_ops.application.channel.existing_listing_binding import (
    AllocationFact, BindingLocalFacts, BindingMemberFact, BindingMigrationRequest,
    BindingRemoteLinkFact, ExistingListingRemoteFactsReader, ListingBindingVersion,
    SkuBalanceFact, build_binding_preview,
)
from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, InvalidStateError
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.allocation_repository import _allocation_rows_for_sku


def _time(value: datetime) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise InvalidArgumentError("a timezone-aware binding time is required", details={"field": "as_of", "reason": "invalid_value"})
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def get_effective_link_occupancy(conn: object, channel_account_key: str, listing_key: str, member_key: str,
                                 *, as_of: datetime | None = None) -> dict[str, object] | None:
    """Read migrated base occupancy plus append-only effects for the effective binding."""
    execute = getattr(conn, "execute", None)
    if not callable(execute):
        raise TypeError("conn must be a sqlite connection")
    effective = _time(as_of or datetime.now(timezone.utc))
    binding = execute(
        """SELECT * FROM existing_listing_binding_versions
           WHERE channel_account_key=? AND listing_key=? AND member_key=? AND effective_at<=?
           ORDER BY effective_at DESC LIMIT 1""",
        (channel_account_key, listing_key, member_key, effective),
    ).fetchone()
    if binding is None:
        return None
    base = execute(
        """SELECT * FROM existing_listing_binding_occupancy
           WHERE migration_id=? AND channel_account_key=? AND listing_key=? AND member_key=?""",
        (binding["migration_id"], channel_account_key, listing_key, member_key),
    ).fetchone()
    if base is None or str(base["binding_version_id"]) != str(binding["binding_version_id"]):
        raise InvalidStateError("binding occupancy evidence is missing or inconsistent", details={"reason": "binding_occupancy_missing"})
    totals = [int(base["confirmed_base_units"]), int(base["unknown_base_units"])]
    rows = execute(
        "SELECT effect_kind,confirmed_delta,unknown_delta FROM existing_listing_binding_occupancy_effects WHERE binding_version_id=?",
        (binding["binding_version_id"],),
    ).fetchall()
    for row in rows:
        totals[0] += int(row["confirmed_delta"])
        totals[1] += int(row["unknown_delta"])
    if min(totals) < 0:
        raise InvalidStateError("binding occupancy effects produce a negative balance", details={"reason": "binding_occupancy_corrupt"})
    return {
        "binding_version_id": str(binding["binding_version_id"]),
        "internal_sku": str(base["internal_sku"]),
        "packaging_id": str(base["packaging_id"]),
        "plan_id": str(base["plan_id"]),
        "snapshot_seq": int(base["snapshot_seq"]),
        "units_per_sale": int(base["units_per_sale"]),
        "confirmed_base_units": totals[0],
        "unknown_base_units": totals[1],
    }


def append_binding_occupancy_effect_locked(conn: object, *, effect_id: str, binding_version_id: str,
                                            effect_kind: str, confirmed_delta: int, unknown_delta: int,
                                            fingerprint: str, occurred_at: str) -> dict[str, object]:
    """Append a binding-scoped inventory effect inside the caller's IMMEDIATE txn."""
    execute = getattr(conn, "execute", None)
    if not callable(execute) or not bool(getattr(conn, "in_transaction", False)):
        raise InvalidStateError("binding occupancy effect requires an active write transaction", details={"reason": "transaction_required"})
    if effect_kind not in {"CONFIRM", "MARK_UNKNOWN", "CONFIRM_UNKNOWN", "RELEASE_CONFIRMED", "RESERVE_UNKNOWN", "RELEASE_UNKNOWN"}:
        raise InvalidArgumentError("binding occupancy effect kind is invalid", details={"field": "effect_kind", "reason": "invalid_value"})
    if any(isinstance(value, bool) or not isinstance(value, int) for value in (confirmed_delta, unknown_delta)):
        raise InvalidArgumentError("binding occupancy deltas must be integers", details={"reason": "invalid_delta"})
    if not isinstance(fingerprint, str) or len(fingerprint) != 64 or any(ch not in "0123456789abcdef" for ch in fingerprint):
        raise InvalidArgumentError("binding occupancy fingerprint is invalid", details={"reason": "invalid_fingerprint"})
    direction_valid = {
        "CONFIRM": confirmed_delta > 0 and unknown_delta == 0,
        "MARK_UNKNOWN": confirmed_delta == 0 and unknown_delta > 0,
        "CONFIRM_UNKNOWN": confirmed_delta > 0 and unknown_delta < 0,
        "RELEASE_CONFIRMED": confirmed_delta < 0 and unknown_delta == 0,
        "RESERVE_UNKNOWN": confirmed_delta == 0 and unknown_delta > 0,
        "RELEASE_UNKNOWN": confirmed_delta == 0 and unknown_delta < 0,
    }[effect_kind]
    if not direction_valid:
        raise InvalidArgumentError("binding occupancy deltas do not match effect kind", details={"reason": "invalid_delta_direction"})
    existing = execute("SELECT * FROM existing_listing_binding_occupancy_effects WHERE effect_id=?", (effect_id,)).fetchone()
    if existing is not None:
        same = (str(existing["binding_version_id"]) == binding_version_id and str(existing["effect_kind"]) == effect_kind
                and int(existing["confirmed_delta"]) == confirmed_delta and int(existing["unknown_delta"]) == unknown_delta
                and str(existing["fingerprint"]) == fingerprint and str(existing["occurred_at"]) == occurred_at)
        if not same:
            raise ConflictError("binding occupancy effect id was reused with different facts", details={"reason": "effect_id_conflict"})
            return get_effective_link_occupancy_for_binding(conn, binding_version_id, as_of=datetime.fromisoformat(occurred_at))
    base = execute("SELECT * FROM existing_listing_binding_occupancy WHERE binding_version_id=?", (binding_version_id,)).fetchone()
    if base is None:
        raise InvalidStateError("binding occupancy evidence is missing", details={"reason": "binding_occupancy_missing"})
    current = get_effective_link_occupancy(conn, str(base["channel_account_key"]), str(base["listing_key"]),
                                           str(base["member_key"]), as_of=datetime.fromisoformat(occurred_at))
    if current is None or current["binding_version_id"] != binding_version_id:
        raise ConflictError("binding version is no longer effective", details={"reason": "binding_version_conflict"})
    after_confirmed = int(current["confirmed_base_units"]) + confirmed_delta
    after_unknown = int(current["unknown_base_units"]) + unknown_delta
    if after_confirmed < 0 or after_unknown < 0:
        raise ConflictError("binding occupancy effect exceeds current exposure", details={"reason": "occupancy_underflow"})
    execute(
        """INSERT INTO existing_listing_binding_occupancy_effects
           (effect_id,binding_version_id,effect_kind,confirmed_delta,unknown_delta,fingerprint,occurred_at)
           VALUES (?,?,?,?,?,?,?)""",
        (effect_id, binding_version_id, effect_kind, confirmed_delta, unknown_delta, fingerprint, occurred_at),
    )
    return {**current, "confirmed_base_units": after_confirmed, "unknown_base_units": after_unknown}


def get_effective_link_occupancy_for_binding(conn: object, binding_version_id: str, *, as_of: datetime | None = None) -> dict[str, object]:
    execute = getattr(conn, "execute", None)
    if not callable(execute):
        raise TypeError("conn must be a sqlite connection")
    row = execute("SELECT channel_account_key,listing_key,member_key FROM existing_listing_binding_occupancy WHERE binding_version_id=?", (binding_version_id,)).fetchone()
    if row is None:
        raise InvalidStateError("binding occupancy evidence is missing", details={"reason": "binding_occupancy_missing"})
    result = get_effective_link_occupancy(conn, str(row["channel_account_key"]), str(row["listing_key"]),
                                          str(row["member_key"]), as_of=as_of)
    if result is None or result["binding_version_id"] != binding_version_id:
        raise ConflictError("binding version is no longer effective", details={"reason": "binding_version_conflict"})
    return result


class SQLiteExistingListingBindingRepository:
    """Read the effective binding; callers fall back to the frozen plan on None."""

    def __init__(self, database: SQLiteDatabase, *, remote_facts: ExistingListingRemoteFactsReader | None = None,
                 now: object | None = None, write_lock: object | None = None) -> None:
        self._database = database
        self._remote_facts = remote_facts
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._write_lock = write_lock

    @staticmethod
    def _load_local_facts(conn: object, request: BindingMigrationRequest) -> BindingLocalFacts:
        execute = getattr(conn, "execute", None)
        if not callable(execute):
            raise TypeError("conn must be a sqlite connection")
        revisions: list[str] = []
        for product_key in (request.source_product_key, request.target_product_key):
            row = execute("SELECT revision_id FROM product_revisions WHERE product_key=? ORDER BY revision_number DESC LIMIT 1", (product_key,)).fetchone()
            if row is None:
                raise InvalidStateError("product revision is missing", details={"reason": "product_revision_missing"})
            revisions.append(str(row["revision_id"]))
        members: list[BindingMemberFact] = []
        rows = execute(
            """SELECT l.channel_account_key,l.listing_key,l.product_key,m.member_key,m.internal_sku,m.variant_key,
                      l.created_from_plan_id,
                      (SELECT MAX(s.snapshot_seq) FROM listing_plan_snapshots s
                       WHERE s.plan_id=l.created_from_plan_id AND s.frozen_payload_bytes IS NOT NULL) AS snapshot_seq
               FROM channel_listings l JOIN channel_listing_members m
                 ON m.channel_account_key=l.channel_account_key AND m.listing_key=l.listing_key
               WHERE l.product_key IN (?,?) ORDER BY l.channel_account_key,l.listing_key,m.member_key""",
            (request.source_product_key, request.target_product_key),
        ).fetchall()
        if not rows:
            raise InvalidStateError("products have no existing listing members", details={"reason": "listing_members_missing"})
        for row in rows:
            snapshot_seq = row["snapshot_seq"]
            plan_id = row["created_from_plan_id"]
            if snapshot_seq is None or plan_id is None:
                raise InvalidStateError("listing member has no frozen plan snapshot", details={"reason": "frozen_plan_missing"})
            plan_member = execute(
                """SELECT units_per_sale FROM listing_plan_members
                   WHERE plan_id=? AND snapshot_seq=? AND internal_sku=? AND variant_key=?""",
                (plan_id, snapshot_seq, row["internal_sku"], row["variant_key"]),
            ).fetchall()
            if len(plan_member) != 1:
                raise InvalidStateError("listing member does not resolve to exactly one frozen plan member", details={"reason": "frozen_plan_member_ambiguous"})
            members.append(BindingMemberFact(
                str(row["channel_account_key"]), str(row["listing_key"]), str(row["member_key"]),
                str(row["product_key"]), str(row["internal_sku"]), str(row["variant_key"]),
                str(plan_id), int(snapshot_seq), int(plan_member[0]["units_per_sale"]),
            ))
        if len({(row.channel_account_key,row.listing_key,row.member_key) for row in members}) != len(members):
            raise InvalidStateError("listing member identities are duplicated", details={"reason": "duplicate_listing_member"})
        skus = {row.source_internal_sku for row in members}
        expected_target_skus = {
            row.target_internal_sku for row in request.sku_mappings
        } | {
            row.source_internal_sku for row in members
            if row.source_product_key == request.target_product_key
        }
        package_facts: list[tuple[object, ...]] = []
        for package in request.target_packaging_versions:
            package_row = execute(
                """SELECT i.product_key AS identity_product_key,i.units_per_sale AS identity_units,
                          i.current_version,v.product_key AS version_product_key,v.version,
                          v.internal_skus_json,v.active
                   FROM sales_packaging_identities i LEFT JOIN sales_packaging_versions v
                     ON v.packaging_id=i.packaging_id AND v.version=?
                   WHERE i.packaging_id=?""",
                (package.version, package.packaging_id),
            ).fetchone()
            if (package_row is None or str(package_row["identity_product_key"]) != request.target_product_key
                    or str(package_row["version_product_key"] or "") != request.target_product_key
                    or int(package_row["identity_units"]) != package.units_per_sale
                    or int(package_row["version"] or 0) != package.version
                    or int(package_row["current_version"]) != package.version
                    or int(package_row["active"] or 0) != 1):
                raise InvalidStateError("target package must be the active current version", details={"reason": "target_package_not_current"})
            try:
                package_skus = json.loads(str(package_row["internal_skus_json"]))
            except (TypeError, ValueError) as exc:
                raise InvalidStateError("target package SKU list is invalid", details={"reason": "target_package_skus_invalid"}) from exc
            if (not isinstance(package_skus, list)
                    or any(not isinstance(value, str) or not value for value in package_skus)
                    or len(package_skus) != len(set(package_skus))
                    or not expected_target_skus.issubset(set(package_skus))):
                raise InvalidStateError("target package does not cover every bound target SKU", details={"reason": "target_package_sku_coverage"})
            package_facts.append((package.packaging_id, package.version, package.units_per_sale,
                                  int(package_row["current_version"]), tuple(sorted(package_skus))))
        assignments = {str(row["internal_sku"]): str(row["product_key"]) for row in execute(
            """SELECT s.internal_sku,p.product_key FROM sku_assignments s
               JOIN sku_product_allocations p USING(product_id)"""
        ).fetchall() if str(row["internal_sku"]) in skus}
        if any(assignments.get(row.source_internal_sku) != row.source_product_key for row in members):
            raise InvalidStateError("listing member SKU belongs to a different product", details={"reason": "listing_sku_product_mismatch"})
        balance_rows = execute(
            "SELECT internal_sku,on_hand,revision FROM inventory_balances WHERE internal_sku IN (" + ",".join("?" for _ in skus) + ")",
            tuple(sorted(skus)),
        ).fetchall()
        inventory = tuple(SkuBalanceFact(str(row["internal_sku"]), int(row["on_hand"]), int(row["revision"])) for row in balance_rows)
        allocation_facts: list[AllocationFact] = []
        for sku in sorted(skus):
            for allocation in _allocation_rows_for_sku(conn, sku):
                allocation_facts.append(AllocationFact(allocation.channel_account_key, allocation.internal_sku,
                                                        allocation.confirmed_quantity, allocation.unknown_exposure_quantity))
        unresolved = 0
        for member in members:
            unresolved += int(execute(
                """SELECT count(*) FROM channel_jobs j JOIN submissions s ON s.submission_id=j.submission_id
                   WHERE s.channel_account_key=? AND s.listing_key=? AND j.status IN ('pending','running','unknown')""",
                (member.channel_account_key, member.listing_key),
            ).fetchone()[0])
        member_predicates = " OR ".join("(listing_key=? AND member_key=?)" for _ in members)
        listing_params = tuple(value for member in members for value in (member.listing_key, member.member_key))
        order_rows = execute(
            """SELECT account_key,order_id,item_id,variation_id,source_fingerprint,internal_sku,units_per_sale,
                      source_quantity,issue_quantity,status,operation_id,idempotency_key,applied_at,updated_at,
                      binding_version_id,binding_effective_at
               FROM sales_inventory_order_items WHERE internal_sku IN (""" + ",".join("?" for _ in skus) + ") OR "
               + member_predicates + " ORDER BY account_key,order_id,item_id,variation_id",
            (*tuple(sorted(skus)), *listing_params),
        ).fetchall()
        order_digest = hashlib.sha256(json.dumps([tuple(row) for row in order_rows], ensure_ascii=False,
                                                 separators=(",", ":"), default=str).encode()).hexdigest()
        unresolved_orders = int(execute(
            """SELECT count(*) FROM sales_inventory_order_items WHERE status IN ('pending','needs_review') AND ("""
            + " OR ".join("(listing_key=? AND member_key=?)" for _ in members) + ")",
            listing_params,
        ).fetchone()[0])
        plan_rows = execute(
            "SELECT plan_id,product_key,source_revision_id,created_at FROM listing_plans WHERE product_key IN (?,?) ORDER BY product_key,plan_id",
            (request.source_product_key, request.target_product_key),
        ).fetchall()
        state_fingerprint = hashlib.sha256(json.dumps({"orders": order_digest, "plans": [tuple(row) for row in plan_rows],
                                                       "packages": package_facts},
                                                       ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
        return BindingLocalFacts(revisions[0], revisions[1], tuple(members), inventory, tuple(allocation_facts),
                                 unresolved, unresolved_orders, state_fingerprint)

    def preview(self, *, request: BindingMigrationRequest):
        if self._remote_facts is None:
            raise InvalidStateError("trusted binding facts reader is not configured", details={"reason": "binding_facts_unavailable"})
        conn = self._database.connect()
        try:
            local = self._load_local_facts(conn, request)
            remote = self._remote_facts(request, local.members)
            return build_binding_preview(request, remote, local)
        finally:
            conn.close()

    def confirm(self, *, context: ExecutionContext, request: BindingMigrationRequest,
                expected_fingerprint: str, write_gate: object, migration_id: str,
                idempotency_key: str, clock: object) -> dict[str, object]:
        """Re-fetch remote facts, CAS local facts under BEGIN IMMEDIATE, then append atomically."""
        if self._remote_facts is None:
            raise InvalidStateError("trusted binding facts reader is not configured", details={"reason": "binding_facts_unavailable"})
        request_fingerprint = hashlib.sha256(
            f"{request.fingerprint()}\0{expected_fingerprint}".encode("utf-8")
        ).hexdigest()
        conn = self._database.connect()
        try:
            existing = conn.execute(
                """SELECT i.request_fingerprint,i.migration_id,m.effective_at,m.evidence_fingerprint
                   FROM existing_listing_binding_idempotency i JOIN existing_listing_binding_migrations m USING(migration_id)
                   WHERE i.actor=? AND i.idempotency_key=?""", (context.actor, idempotency_key),
            ).fetchone()
            if existing is not None:
                if str(existing["request_fingerprint"]) != request_fingerprint:
                    raise ConflictError("binding migration idempotency key was reused", details={"reason": "idempotency_conflict"})
                return {"migration_id": str(existing["migration_id"]), "effective_at": str(existing["effective_at"]),
                        "request_fingerprint": request.fingerprint(), "evidence_fingerprint": str(existing["evidence_fingerprint"]),
                        "status": "completed"}
        finally:
            conn.close()
        lock_scope = self._write_lock if self._write_lock is not None else nullcontext()
        with lock_scope:
            # Obtain owner-verified remote facts from the trusted adapter before the
            # local write txn; all local facts are reloaded under BEGIN IMMEDIATE.
            read_conn = self._database.connect()
            try:
                read_local = self._load_local_facts(read_conn, request)
            finally:
                read_conn.close()
            remote = self._remote_facts(request, read_local.members)
            conn = self._database.connect()
            try:
                with self._database.transaction(conn):
                    write_gate.require_write_allowed_in_transaction(context, "channel.listing.binding_migrate", conn)
                    existing = conn.execute(
                        """SELECT i.request_fingerprint,i.migration_id,m.effective_at,m.evidence_fingerprint
                           FROM existing_listing_binding_idempotency i JOIN existing_listing_binding_migrations m USING(migration_id)
                           WHERE i.actor=? AND i.idempotency_key=?""", (context.actor, idempotency_key),
                    ).fetchone()
                    if existing is not None:
                        if str(existing["request_fingerprint"]) != request_fingerprint:
                            raise ConflictError("binding migration idempotency key was reused", details={"reason": "idempotency_conflict"})
                        return {"migration_id": str(existing["migration_id"]), "effective_at": str(existing["effective_at"]),
                                "request_fingerprint": request.fingerprint(), "evidence_fingerprint": str(existing["evidence_fingerprint"]),
                                "status": "completed"}
                    try:
                        local = self._load_local_facts(conn, request)
                    except InvalidStateError as exc:
                        reason = getattr(exc, "details", {}).get("reason")
                        if reason in {"target_package_not_current", "target_package_sku_coverage", "target_package_skus_invalid"}:
                            raise ConflictError("target packaging facts changed after preview", details={"reason": "binding_fingerprint_conflict", "blocker": reason}) from exc
                        raise
                    try:
                        preview = build_binding_preview(request, remote, local)
                    except InvalidArgumentError as exc:
                        blocker = getattr(exc, "details", {}).get("reason", "preconditions_changed")
                        raise ConflictError("binding migration facts changed after preview", details={"reason": "binding_preconditions_changed", "blocker": blocker}) from exc
                    if preview.expected_fingerprint != expected_fingerprint:
                        raise ConflictError("binding migration facts changed after preview", details={"reason": "binding_fingerprint_conflict"})
                    if not callable(clock):
                        raise InvalidStateError("trusted cutover clock is unavailable", details={"reason": "cutover_clock_unavailable"})
                    # Read the timestamp only after remote verification and the final local CAS,
                    # while the write transaction holds its lock.
                    effective_at = _time(clock())
                    now = effective_at
                    conn.execute(
                        """INSERT INTO existing_listing_binding_migrations
                           (migration_id,actor,source_product_key,target_product_key,source_revision_id,target_revision_id,
                            request_fingerprint,evidence_fingerprint,effective_at,created_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (migration_id, context.actor, request.source_product_key, request.target_product_key,
                         request.expected_source_revision_id, request.expected_target_revision_id,
                         request.fingerprint(), preview.evidence_fingerprint, effective_at, now),
                    )
                    remote_by_key = {(row.channel_account_key, row.listing_key, row.member_key): row for row in remote}
                    sku_mapping = {row.source_internal_sku: row.target_internal_sku for row in request.sku_mappings}
                    packages = {row.units_per_sale: row for row in request.target_packaging_versions}
                    affected: dict[tuple[str, str], list[int]] = {}
                    binding_ids: list[str] = []
                    for member in local.members:
                        key = (member.channel_account_key, member.listing_key, member.member_key)
                        remote_fact = remote_by_key[key]
                        target_sku = (sku_mapping[member.source_internal_sku]
                                       if member.source_product_key == request.source_product_key
                                       else member.source_internal_sku)
                        package = packages[remote_fact.remote_units_per_sale]
                        variant = conn.execute(
                            """SELECT s.variant_key,p.product_key FROM sku_assignments s
                               JOIN sku_product_allocations p USING(product_id) WHERE s.internal_sku=?""", (target_sku,)
                        ).fetchone()
                        if variant is None or str(variant["product_key"]) != request.target_product_key:
                            raise InvalidStateError("target SKU assignment is missing", details={"reason": "target_sku_missing"})
                        package_row = conn.execute(
                            """SELECT i.units_per_sale,v.product_key,v.active FROM sales_packaging_identities i
                               JOIN sales_packaging_versions v USING(packaging_id)
                               WHERE i.packaging_id=? AND v.version=?""", (package.packaging_id, package.version)
                        ).fetchone()
                        if (package_row is None or str(package_row["product_key"]) != request.target_product_key
                                or int(package_row["units_per_sale"]) != package.units_per_sale or int(package_row["active"]) != 1):
                            raise InvalidStateError("target package version is missing or inactive", details={"reason": "target_package_mismatch"})
                        version_id = "blv-" + uuid4().hex
                        binding_ids.append(version_id)
                        conn.execute(
                            """INSERT INTO existing_listing_binding_versions
                               (binding_version_id,migration_id,channel_account_key,listing_key,member_key,
                                source_product_key,source_internal_sku,source_variant_key,source_plan_id,source_snapshot_seq,
                                source_units_per_sale,target_product_key,target_internal_sku,target_variant_key,
                                target_packaging_id,target_packaging_version,target_units_per_sale,remote_units_per_sale,
                                remote_fingerprint,effective_at)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (version_id, migration_id, member.channel_account_key, member.listing_key, member.member_key,
                             member.source_product_key, member.source_internal_sku, member.source_variant_key,
                             member.source_plan_id, member.source_snapshot_seq, member.frozen_units_per_sale,
                             request.target_product_key, target_sku, str(variant["variant_key"]), package.packaging_id,
                             package.version, package.units_per_sale, remote_fact.remote_units_per_sale,
                             remote_fact.remote_fingerprint, effective_at),
                        )
                        confirmed = remote_fact.remote_sets * package.units_per_sale
                        conn.execute(
                            """INSERT INTO existing_listing_binding_occupancy
                               (migration_id,binding_version_id,channel_account_key,listing_key,member_key,internal_sku,
                                packaging_id,plan_id,snapshot_seq,units_per_sale,confirmed_base_units,unknown_base_units)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,0)""",
                            (migration_id, version_id, member.channel_account_key, member.listing_key, member.member_key,
                             target_sku, package.packaging_id, member.source_plan_id, member.source_snapshot_seq,
                             package.units_per_sale, confirmed),
                        )
                        source_key = (member.channel_account_key, member.source_internal_sku)
                        target_key = (member.channel_account_key, target_sku)
                        old_quantity = remote_fact.remote_sets * member.frozen_units_per_sale
                        affected.setdefault(source_key, [0, 0])[0] += old_quantity
                        affected.setdefault(target_key, [0, 0])[1] += confirmed
                        conn.execute(
                            """INSERT INTO existing_listing_binding_effects
                               (effect_id,migration_id,channel_account_key,source_internal_sku,target_internal_sku,
                                old_confirmed_units,old_unknown_units,new_confirmed_units,new_unknown_units,occurred_at)
                               VALUES (?,?,?,?,?,?,0,?,0,?)""",
                            ("ble-" + uuid4().hex, migration_id, member.channel_account_key, member.source_internal_sku,
                             target_sku, old_quantity, confirmed, effective_at),
                        )
                    allocations = {(row.channel_account_key, row.internal_sku): row for row in local.allocations}
                    for account_sku in sorted(set(affected) | {(row.channel_account_key, row.internal_sku) for row in local.allocations}):
                        row = allocations.get(account_sku)
                        before_confirmed = 0 if row is None else row.confirmed
                        before_unknown = 0 if row is None else row.unknown
                        if before_unknown != 0:
                            raise ConflictError("unknown exposure blocks listing binding migration", details={"reason": "unknown_exposure"})
                        old, new = affected.get(account_sku, [0, 0])
                        after_confirmed = before_confirmed - old + new
                        if after_confirmed < 0:
                            raise ConflictError("listing allocation would become negative", details={"reason": "allocation_underflow"})
                        if before_confirmed == after_confirmed:
                            continue
                        account, sku = account_sku
                        change_id = "binding-change-" + uuid4().hex
                        delta = after_confirmed - before_confirmed
                        conn.execute(
                            """INSERT INTO occupancy_change_history
                               (change_id,status,operation_id,internal_sku,channel_account_key,quantity_delta,
                                confirmed_after,unknown_after,request_fingerprint)
                               VALUES (?,'confirmed',?,?,?,?,?,?,?)""",
                            (change_id, migration_id, sku, account, delta, after_confirmed, before_unknown, request_fingerprint),
                        )
                        if row is None:
                            conn.execute(
                                """INSERT INTO channel_allocations
                                   (internal_sku,channel_account_key,confirmed_quantity,unknown_exposure_quantity,
                                    writer_type,writer_id,writer_state) VALUES (?,?,?,?,'change',?,'confirmed')""",
                                (sku, account, after_confirmed, before_unknown, change_id),
                            )
                        else:
                            conn.execute(
                                """UPDATE channel_allocations SET confirmed_quantity=?,unknown_exposure_quantity=?,
                                   writer_type='change',writer_id=?,writer_state='confirmed'
                                   WHERE internal_sku=? AND channel_account_key=?""",
                                (after_confirmed, before_unknown, change_id, sku, account),
                            )
                    summary = json.dumps({"binding_count": len(binding_ids), "source_product_key": request.source_product_key,
                                          "target_product_key": request.target_product_key,
                                          "request_fingerprint": request.fingerprint(),
                                          "evidence_fingerprint": preview.evidence_fingerprint}, sort_keys=True, separators=(",", ":"))
                    conn.execute(
                        """INSERT INTO audit_events(event_id,actor,source,request_id,triggered_by,action,object_type,
                           object_id,change_summary,result,reason,occurred_at) VALUES (?,?,?,?,?,?,?,?,?,'success',NULL,?)""",
                        ("listing-binding-" + migration_id, context.actor, context.source.value, context.request_id,
                         context.triggered_by, "channel.listing.binding_migrate", "existing_listing_binding_migration",
                         migration_id, summary, effective_at),
                    )
                    conn.execute(
                        """INSERT INTO existing_listing_binding_idempotency
                           (actor,idempotency_key,request_fingerprint,migration_id,created_at) VALUES (?,?,?,?,?)""",
                        (context.actor, idempotency_key, request_fingerprint, migration_id, effective_at),
                    )
                return {"migration_id": migration_id, "effective_at": effective_at,
                        "binding_version_ids": tuple(binding_ids), "request_fingerprint": request.fingerprint(),
                        "evidence_fingerprint": preview.evidence_fingerprint, "status": "completed"}
            finally:
                conn.close()

    @staticmethod
    def _dto(row: object) -> ListingBindingVersion:
        return ListingBindingVersion(
            binding_version_id=str(row["binding_version_id"]), migration_id=str(row["migration_id"]),
            channel_account_key=str(row["channel_account_key"]), listing_key=str(row["listing_key"]),
            member_key=str(row["member_key"]), source_product_key=str(row["source_product_key"]),
            source_internal_sku=str(row["source_internal_sku"]), source_variant_key=str(row["source_variant_key"]),
            source_plan_id=str(row["source_plan_id"]), source_snapshot_seq=int(row["source_snapshot_seq"]),
            source_units_per_sale=int(row["source_units_per_sale"]), target_product_key=str(row["target_product_key"]),
            target_internal_sku=str(row["target_internal_sku"]), target_variant_key=str(row["target_variant_key"]),
            target_packaging_id=str(row["target_packaging_id"]), target_packaging_version=int(row["target_packaging_version"]),
            target_units_per_sale=int(row["target_units_per_sale"]), remote_units_per_sale=int(row["remote_units_per_sale"]),
            remote_fingerprint=str(row["remote_fingerprint"]),
            effective_at=datetime.fromisoformat(str(row["effective_at"])),
        )

    def resolve_member(self, channel_account_key: str, listing_key: str, member_key: str, *, as_of: datetime) -> ListingBindingVersion | None:
        effective = _time(as_of)
        conn = self._database.connect()
        try:
            row = conn.execute(
                """SELECT * FROM existing_listing_binding_versions
                   WHERE channel_account_key=? AND listing_key=? AND member_key=? AND effective_at<=?
                   ORDER BY effective_at DESC LIMIT 1""",
                (channel_account_key, listing_key, member_key, effective),
            ).fetchone()
            return None if row is None else self._dto(row)
        finally:
            conn.close()

    def list_for_product(self, product_key: str, *, as_of: datetime) -> tuple[ListingBindingVersion, ...]:
        effective = _time(as_of)
        conn = self._database.connect()
        try:
            rows = conn.execute(
                """SELECT b.* FROM existing_listing_binding_versions b
                   WHERE b.target_product_key=? AND b.effective_at<=?
                     AND b.effective_at=(SELECT MAX(latest.effective_at) FROM existing_listing_binding_versions latest
                         WHERE latest.channel_account_key=b.channel_account_key AND latest.listing_key=b.listing_key
                           AND latest.member_key=b.member_key AND latest.effective_at<=?)
                   ORDER BY b.channel_account_key,b.listing_key,b.member_key""",
                (product_key, effective, effective),
            ).fetchall()
            return tuple(self._dto(row) for row in rows)
        finally:
            conn.close()

    def canonical_product_key(self, product_key: str, *, as_of: datetime | None = None) -> str:
        conn = self._database.connect()
        try:
            effective = _time(as_of or datetime.now(timezone.utc))
            current = product_key
            seen: set[str] = set()
            while True:
                if current in seen:
                    raise InvalidStateError("listing binding product mapping contains a cycle", details={"reason": "binding_cycle"})
                seen.add(current)
                rows = conn.execute(
                    """SELECT DISTINCT target_product_key FROM existing_listing_binding_migrations
                       WHERE source_product_key=? AND effective_at<=? ORDER BY target_product_key""", (current, effective)
                ).fetchall()
                targets = {str(row[0]) for row in rows}
                if not targets:
                    return current
                if len(targets) != 1:
                    raise InvalidStateError("listing binding product mapping is ambiguous", details={"reason": "binding_ambiguous"})
                current = next(iter(targets))
        finally:
            conn.close()

    def archive_proof(self, product_key: str) -> dict[str, object] | None:
        """Return a narrowly scoped source-archive proof only after full cutover.

        The historical occupancy rows remain untouched. Source allocation must
        be zero in the current aggregate, and every frozen listing member must
        have a current binding to one canonical target.
        """
        now = _time(datetime.now(timezone.utc))
        conn = self._database.connect()
        try:
            migrations = conn.execute(
                """SELECT migration_id,target_product_key,created_at FROM existing_listing_binding_migrations
                   WHERE source_product_key=? ORDER BY effective_at DESC""", (product_key,)
            ).fetchall()
            if not migrations:
                return None
            targets = {str(row["target_product_key"]) for row in migrations}
            if len(targets) != 1:
                return None
            target_product_key = next(iter(targets))
            source_listing_rows = conn.execute(
                """SELECT l.channel_account_key,l.listing_key,l.created_from_plan_id,l.created_at
                   FROM channel_listings l WHERE l.product_key=? ORDER BY l.channel_account_key,l.listing_key""",
                (product_key,),
            ).fetchall()
            if not source_listing_rows:
                return None
            latest_created_at = str(migrations[0]["created_at"])
            if conn.execute(
                "SELECT 1 FROM listing_plans WHERE product_key=? AND created_at>? LIMIT 1",
                (product_key, latest_created_at),
            ).fetchone() is not None:
                return None
            all_source_plans = {str(row[0]) for row in conn.execute(
                "SELECT plan_id FROM listing_plans WHERE product_key=?", (product_key,)
            ).fetchall()}
            covered_listing_keys: set[str] = set()
            covered_plan_ids: set[str] = set()
            source_skus: set[str] = set()
            for listing in source_listing_rows:
                account = str(listing["channel_account_key"])
                listing_key = str(listing["listing_key"])
                members = conn.execute(
                    """SELECT m.member_key,m.internal_sku,
                              (SELECT b.target_product_key FROM existing_listing_binding_versions b
                               WHERE b.channel_account_key=m.channel_account_key AND b.listing_key=m.listing_key
                                 AND b.member_key=m.member_key AND b.effective_at<=?
                               ORDER BY b.effective_at DESC LIMIT 1) AS target_product_key,
                              (SELECT b.source_plan_id FROM existing_listing_binding_versions b
                               WHERE b.channel_account_key=m.channel_account_key AND b.listing_key=m.listing_key
                                 AND b.member_key=m.member_key AND b.effective_at<=?
                               ORDER BY b.effective_at DESC LIMIT 1) AS source_plan_id
                       FROM channel_listing_members m WHERE m.channel_account_key=? AND m.listing_key=?""",
                    (now, now, account, listing_key),
                ).fetchall()
                if not members:
                    return None
                for member in members:
                    if member["target_product_key"] != target_product_key:
                        return None
                    source_skus.add(str(member["internal_sku"]))
                    if member["source_plan_id"]:
                        covered_plan_ids.add(str(member["source_plan_id"]))
                covered_listing_keys.add(listing_key)
            if len(covered_listing_keys) != len(source_listing_rows):
                return None
            if all_source_plans != covered_plan_ids:
                return None
            for listing in source_listing_rows:
                job = conn.execute(
                    """SELECT 1 FROM channel_jobs j JOIN submissions s ON s.submission_id=j.submission_id
                       WHERE s.channel_account_key=? AND s.listing_key=?
                         AND j.status IN ('pending','running','unknown') LIMIT 1""",
                    (str(listing["channel_account_key"]), str(listing["listing_key"])),
                ).fetchone()
                if job is not None:
                    return None
            for sku in source_skus:
                allocations = conn.execute(
                    "SELECT confirmed_quantity,unknown_exposure_quantity FROM channel_allocations WHERE internal_sku=?",
                    (sku,),
                ).fetchall()
                if any(int(row["confirmed_quantity"]) != 0 or int(row["unknown_exposure_quantity"]) != 0 for row in allocations):
                    return None
            return {
                "product_key": product_key,
                "target_product_key": target_product_key,
                "covered_plan_ids": tuple(sorted(covered_plan_ids)),
                "covered_listing_keys": tuple(sorted(covered_listing_keys)),
            }
        finally:
            conn.close()


__all__ = ["SQLiteExistingListingBindingRepository", "append_binding_occupancy_effect_locked",
           "get_effective_link_occupancy", "get_effective_link_occupancy_for_binding"]
