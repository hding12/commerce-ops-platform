"""SQLite adapter for the historical per-SKU occupancy repair use case.

The adapter deliberately reads only channel plan/submission/listing/history tables and
uses ``SQLiteChannelAllocationRepository._commit_change_locked`` for every correction.
It never updates an allocation cache or source history directly.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass

from commerce_ops.application.channel.occupancy_repair import (
    OccupancyRepairPreview,
    OccupancyRepairRepository,
    OccupancyRepairSku,
)
from commerce_ops.application.channel.plans import ListingPlan
from commerce_ops.application.channel.services import _derive_listing_keys
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.inventory.allocation import (
    ChannelAllocation,
    OccupancyChange,
    OccupancyChangeStatus,
)

from .allocation_repository import (
    SQLiteChannelAllocationRepository,
)
from .allocation_repository import (
    _read_allocation_row,
    _require_schema as _require_allocation_schema,
)
from .channel_repository import (
    _load_latest_plan_snapshot,
    _load_listing,
    _load_submission,
    _require_schema as _require_channel_schema,
    _store_occupancy_change_id,
)
from .database import SQLiteDatabase

_TABLES = (
    "listing_plans",
    "listing_plan_snapshots",
    "listing_plan_members",
    "submissions",
    "submission_attempts",
    "channel_jobs",
    "channel_listings",
    "channel_listing_members",
    "occupancy_change_history",
    "channel_allocations",
)
_UNSAFE_SUBMISSION_STATUSES = frozenset({"sending", "unknown", "reconciling", "needs_review"})
_UNSAFE_JOB_STATUSES = frozenset({"running", "unknown"})


def _storage_error() -> ConfigurationError:
    return ConfigurationError(
        "channel occupancy repair storage is not available",
        details={"reason": "storage_failure"},
    )


def _corrupt() -> ConfigurationError:
    return ConfigurationError(
        "channel occupancy repair data is inconsistent",
        details={"reason": "corrupt_stored_record"},
    )


def _clean_token(value: object, *, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
    ):
        raise InvalidArgumentError(
            f"{field} must be a non-empty token",
            details={"field": field, "reason": "invalid_token"},
        )
    return value.strip()


def _require_tables(conn: sqlite3.Connection) -> None:
    placeholders = ", ".join("?" for _ in _TABLES)
    row = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        f" AND name IN ({placeholders})",
        _TABLES,
    ).fetchone()
    if row is None or int(row[0]) != len(_TABLES):
        raise ConfigurationError(
            "database schema is not initialized",
            details={"reason": "schema_not_initialized"},
        )


def _fingerprint(preview: OccupancyRepairPreview) -> str:
    body = {
        "plan_id": preview.plan_id,
        "operation_id": preview.operation_id,
        "skus": [
            {
                "internal_sku": row.internal_sku,
                "original": row.original,
                "current": row.current,
                "correction": row.correction,
                "after": row.after,
                "error_change_ids": list(row.error_change_ids),
            }
            for row in preview.skus
        ],
    }
    return hashlib.sha256(
        ("occupancy-repair-preview\n" + json.dumps(body, sort_keys=True, separators=(",", ":"))).encode()
    ).hexdigest()


@dataclass(frozen=True, slots=True)
class _Plan:
    plan_id: str
    account: str
    channel: str
    listing_mode: str
    product_key: str
    source_revision_id: str
    snapshot_seq: int
    members: tuple[tuple[str, int], ...]
    decoded: ListingPlan


class SQLiteChannelOccupancyRepairRepository(OccupancyRepairRepository):
    """Connection-level historical repair adapter.

    ``preview`` uses a read transaction. ``apply`` re-runs the complete proof under
    ``BEGIN IMMEDIATE`` and then appends only deterministic negative changes.
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise InvalidArgumentError(
                "repair repository requires a SQLiteDatabase",
                details={"field": "database", "reason": "invalid_type"},
            )
        self._database = database
        self._allocations = SQLiteChannelAllocationRepository(database)

    def preview(self, plan_id: str) -> OccupancyRepairPreview:
        cleaned = _clean_token(plan_id, field="plan_id")
        conn = self._database.connect()
        try:
            self._require_schema(conn)
            conn.execute("BEGIN")
            try:
                result = self._inspect_locked(conn, cleaned)
            finally:
                conn.execute("ROLLBACK")
            return result
        except (ConfigurationError, ConflictError, InvalidArgumentError, InvalidStateError, NotFoundError):
            raise
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def apply(
        self,
        plan_id: str,
        *,
        expected_fingerprint: str | None,
        actor: str,
        reason: str,
    ) -> OccupancyRepairPreview:
        cleaned = _clean_token(plan_id, field="plan_id")
        _clean_token(actor, field="actor")
        if not isinstance(reason, str) or not reason.strip():
            raise InvalidArgumentError(
                "reason must be non-empty",
                details={"field": "reason", "reason": "empty"},
            )
        conn = self._database.connect()
        try:
            self._require_schema(conn)
            with self._database.transaction(conn):
                before = self._inspect_locked(conn, cleaned)
                if expected_fingerprint is not None and before.fingerprint != expected_fingerprint:
                    raise ConflictError(
                        "the occupancy repair preview is stale",
                        details={"reason": "preview_fingerprint_mismatch"},
                    )
                self._apply_locked(conn, before, actor=actor, reason=reason.strip())
                return self._inspect_locked(conn, cleaned)
        except (ConfigurationError, ConflictError, InvalidArgumentError, InvalidStateError, NotFoundError):
            raise
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _require_schema(self, conn: sqlite3.Connection) -> None:
        _require_tables(conn)
        _require_channel_schema(conn)
        _require_allocation_schema(conn)

    def _load_plan(self, conn: sqlite3.Connection, plan_id: str) -> _Plan:
        plan = _load_latest_plan_snapshot(conn, plan_id)
        if plan is None:
            raise NotFoundError("the listing plan does not exist", details={"field": "plan_id", "reason": "not_found"})
        if plan.status.value == "draft":
            raise InvalidStateError("the listing plan is not confirmed", details={"field": "plan_id", "reason": "plan_not_confirmed"})
        members = tuple((member.internal_sku, member.required_base_units) for member in plan.members)
        if not members or plan.listing_mode.value != "one_listing_per_sku":
            raise InvalidStateError("historical repair only supports per-SKU listings", details={"field": "listing_mode", "reason": "unsupported_listing_mode"})
        return _Plan(
            plan_id=plan.plan_id,
            account=plan.channel_account_key,
            channel=plan.channel.value,
            listing_mode=plan.listing_mode.value,
            product_key=plan.product_key,
            source_revision_id=plan.source_revision_id,
            snapshot_seq=0,
            members=tuple(members),
            decoded=plan,
        )

    def _inspect_locked(self, conn: sqlite3.Connection, plan_id: str) -> OccupancyRepairPreview:
        plan = self._load_plan(conn, plan_id)
        member_units = dict(plan.members)
        submissions = conn.execute(
            "SELECT submission_id FROM submissions WHERE plan_id = ? ORDER BY submission_id",
            (plan_id,),
        ).fetchall()
        corrections: dict[str, int] = {sku: 0 for sku, _ in plan.members}
        refs: dict[str, list[str]] = {sku: [] for sku, _ in plan.members}
        expected_listing_by_sku = {
            member.internal_sku: listing_key
            for listing_key, member in _derive_listing_keys(plan.decoded)
            if member is not None
        }
        for sub in submissions:
            submission = _load_submission(conn, _clean_token(sub["submission_id"], field="submission_id"))
            if submission is None:
                raise _corrupt()
            status = submission.status.value
            if status in _UNSAFE_SUBMISSION_STATUSES:
                raise InvalidStateError("submission state is not safe for historical repair", details={"field": "submission", "reason": "in_flight_submission"})
            if submission.channel_account_key != plan.account:
                raise _corrupt()
            jobs = conn.execute(
                "SELECT status FROM channel_jobs WHERE submission_id = ?",
                (submission.submission_id,),
            ).fetchall()
            if any(_clean_token(row["status"], field="status") in _UNSAFE_JOB_STATUSES for row in jobs):
                raise InvalidStateError("a related channel job is still in flight", details={"field": "job", "reason": "in_flight_job"})
            if status != "succeeded":
                continue
            if submission.operation.value != "publish":
                raise _corrupt()
            if not submission.attempts or submission.attempts[-1].outcome.value != "succeeded":
                raise _corrupt()
            attempt_kind = submission.attempts[-1].kind.value
            if attempt_kind not in {"send", "reconcile"}:
                raise _corrupt()
            listing = _load_listing(conn, plan.account, submission.listing_key)
            if listing is None or len(listing.members) != 1:
                raise InvalidStateError("a successful submission has no unique SKU listing owner", details={"field": "listing", "reason": "ambiguous_listing_owner"})
            owner = listing.members[0].internal_sku
            if owner not in member_units:
                raise _corrupt()
            expected_listing = expected_listing_by_sku.get(owner)
            if (
                expected_listing is None
                or listing.listing_key != expected_listing
                or listing.channel.value != plan.channel
                or listing.listing_mode != plan.listing_mode
                or listing.product_key != plan.product_key
                or listing.source_revision_id != plan.source_revision_id
                or listing.created_from_plan_id != plan.plan_id
            ):
                raise InvalidStateError(
                    "the successful listing is not the deterministic plan listing",
                    details={"field": "listing", "reason": "listing_plan_mismatch"},
                )
            for sku, units in plan.members:
                change_id, operation_id = _store_occupancy_change_id(
                    submission.submission_id, sku, plan.account
                )
                rows = conn.execute(
                    "SELECT rowid, status, operation_id, internal_sku, channel_account_key,"
                    " quantity_delta, confirmed_after, unknown_after"
                    " FROM occupancy_change_history WHERE change_id = ? ORDER BY rowid",
                    (change_id,),
                ).fetchall()
                expected_statuses = ("unknown", "succeeded") if attempt_kind == "reconcile" else ("succeeded",)
                if sku == owner and tuple(str(row["status"]) for row in rows) != expected_statuses:
                    raise InvalidStateError("successful submission owner history is incomplete or uncertain", details={"field": "history", "reason": "history_not_provable"})
                if sku != owner and not rows:
                    # New, correctly scoped per-SKU submissions have no sibling
                    # change at all; only an existing sibling success is evidence
                    # of the historical fan-out defect.
                    continue
                if sku != owner and tuple(str(row["status"]) for row in rows) != expected_statuses:
                    raise InvalidStateError("successful submission sibling history is incomplete or uncertain", details={"field": "history", "reason": "history_not_provable"})
                for history_row in rows:
                    try:
                        history_operation = _clean_token(
                            history_row["operation_id"], field="operation_id"
                        )
                        history_sku = _clean_token(
                            history_row["internal_sku"], field="internal_sku"
                        )
                        history_account = _clean_token(
                            history_row["channel_account_key"],
                            field="channel_account_key",
                        )
                    except InvalidArgumentError as exc:
                        raise _corrupt() from exc
                    if (
                        history_operation != operation_id
                        or history_sku != sku
                        or history_account != plan.account
                        or not isinstance(history_row["quantity_delta"], int)
                        or isinstance(history_row["quantity_delta"], bool)
                        or history_row["quantity_delta"] != units
                    ):
                        raise _corrupt()
                final = rows[-1]
                if (
                    _clean_token(final["operation_id"], field="operation_id") != operation_id
                    or _clean_token(final["internal_sku"], field="internal_sku") != sku
                    or _clean_token(final["channel_account_key"], field="channel_account_key") != plan.account
                    or final["quantity_delta"] != units
                ):
                    raise _corrupt()
                if sku == owner:
                    continue
                correction_id = self._correction_change_id(plan_id, change_id)
                correction_rows = conn.execute(
                    "SELECT status, operation_id, quantity_delta, internal_sku, channel_account_key"
                    " FROM occupancy_change_history WHERE change_id = ? ORDER BY rowid",
                    (correction_id,),
                ).fetchall()
                if correction_rows:
                    if len(correction_rows) != 1 or str(correction_rows[0]["status"]) != "succeeded":
                        raise InvalidStateError("a repair history chain is uncertain", details={"field": "history", "reason": "repair_history_uncertain"})
                    row = correction_rows[0]
                    if (
                        _clean_token(row["operation_id"], field="operation_id") != self._correction_operation_id(plan_id, change_id)
                        or row["quantity_delta"] != -units
                        or _clean_token(row["internal_sku"], field="internal_sku") != sku
                        or _clean_token(row["channel_account_key"], field="channel_account_key") != plan.account
                    ):
                        raise _corrupt()
                else:
                    corrections[sku] += units
                refs[sku].append(change_id)
        rows_out: list[OccupancyRepairSku] = []
        for sku, _units in plan.members:
            allocation = _read_allocation_row(conn, sku, plan.account)
            current = 0 if allocation is None else allocation.confirmed_quantity
            if allocation is not None and allocation.unknown_exposure_quantity:
                raise InvalidStateError("unknown occupancy cannot be safely repaired", details={"field": "allocation", "reason": "unknown_exposure"})
            correction = -corrections[sku]
            if current + correction < 0:
                raise InvalidStateError("confirmed occupancy is smaller than proven correction", details={"field": "allocation", "reason": "confirmed_mismatch"})
            rows_out.append(
                OccupancyRepairSku(
                    internal_sku=sku,
                    original=current,
                    current=current,
                    correction=correction,
                    after=current + correction,
                    error_change_ids=tuple(sorted(set(refs[sku]))),
                )
            )
        base = OccupancyRepairPreview(
            plan_id=plan_id,
            operation_id=f"occupancy-repair:{plan_id}",
            skus=tuple(rows_out),
            fingerprint="0" * 64,
        )
        return OccupancyRepairPreview(
            plan_id=base.plan_id,
            operation_id=base.operation_id,
            skus=base.skus,
            fingerprint=_fingerprint(base),
        )

    @staticmethod
    def _correction_change_id(plan_id: str, original_change_id: str) -> str:
        digest = hashlib.sha256(
            f"occupancy-repair-change\nplan={plan_id}\noriginal={original_change_id}".encode()
        ).hexdigest()
        return f"repair-{digest}"

    @staticmethod
    def _correction_operation_id(plan_id: str, original_change_id: str) -> str:
        digest = hashlib.sha256(
            f"occupancy-repair-operation\nplan={plan_id}\noriginal={original_change_id}".encode()
        ).hexdigest()
        return f"occupancy-repair:{digest}"

    def _apply_locked(
        self, conn: sqlite3.Connection, preview: OccupancyRepairPreview, *, actor: str, reason: str
    ) -> None:
        """Apply rows recomputed by ``_inspect_locked``; all calls share one transaction."""
        for row in preview.skus:
            if row.correction == 0:
                continue
            for original_change_id in row.error_change_ids:
                correction_id = self._correction_change_id(preview.plan_id, original_change_id)
                correction_operation = self._correction_operation_id(preview.plan_id, original_change_id)
                already = conn.execute(
                    "SELECT status FROM occupancy_change_history WHERE change_id = ?",
                    (correction_id,),
                ).fetchall()
                if already:
                    # _inspect_locked already validated this immutable chain and
                    # marked the row as paid; never replay a known correction.
                    continue
                # The source delta is re-read and validated by _inspect_locked.  The
                # preview row only supplies the bounded amount; no payload is trusted.
                source = conn.execute(
                    "SELECT quantity_delta FROM occupancy_change_history"
                    " WHERE change_id = ? AND status = 'succeeded' LIMIT 1",
                    (original_change_id,),
                ).fetchone()
                if source is None or not isinstance(source[0], int) or source[0] <= 0:
                    raise InvalidStateError("source history is no longer provable", details={"field": "history", "reason": "history_drift"})
                current = _read_allocation_row(conn, row.internal_sku, self._plan_account(conn, preview.plan_id))
                current_row = current or ChannelAllocation(
                    internal_sku=row.internal_sku,
                    channel_account_key=self._plan_account(conn, preview.plan_id),
                )
                if current_row.unknown_exposure_quantity or current_row.confirmed_quantity < source[0]:
                    raise InvalidStateError("confirmed occupancy is not safely available for correction", details={"field": "allocation", "reason": "confirmed_mismatch"})
                change = OccupancyChange(
                    change_id=correction_id,
                    operation_id=correction_operation,
                    internal_sku=row.internal_sku,
                    channel_account_key=current_row.channel_account_key,
                    quantity_delta=-int(source[0]),
                    status=OccupancyChangeStatus.SUCCEEDED,
                )
                resulting = ChannelAllocation(
                    internal_sku=row.internal_sku,
                    channel_account_key=current_row.channel_account_key,
                    confirmed_quantity=current_row.confirmed_quantity - int(source[0]),
                    unknown_exposure_quantity=0,
                )
                # Explicitly call the existing repository primitive: this appends the
                # correction history and updates the cache atomically with CAS checks.
                self._allocations._commit_change_locked(conn, change, resulting)

    @staticmethod
    def _plan_account(conn: sqlite3.Connection, plan_id: str) -> str:
        row = conn.execute(
            "SELECT channel_account_key FROM listing_plans WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError("the listing plan does not exist", details={"field": "plan_id", "reason": "not_found"})
        return _clean_token(row[0], field="channel_account_key")
