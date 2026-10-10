"""Conn-level helpers for proven per-listing/member stock exposure.

Callers first update the legacy aggregate allocation/history in the same SQLite
transaction, then apply its equivalent link-scoped effect here. This ordering
lets the helper verify that attributed exposure never exceeds the aggregate;
any failure rolls the complete caller transaction back.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime

from commerce_ops.application.contracts import ConflictError, ConfigurationError, InvalidArgumentError
from commerce_ops.infrastructure.sqlite._time import encode_datetime

_KINDS = frozenset({
    "CONFIRM", "MARK_UNKNOWN", "CONFIRM_UNKNOWN", "RELEASE_CONFIRMED",
    "RESERVE_UNKNOWN", "CONFIRM_DISTRIBUTION", "RELEASE_DISTRIBUTION", "RELEASE_UNKNOWN",
    "BACKFILL_CONFIRMED",
})


def _positive_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > 2_147_483_647:
        raise InvalidArgumentError("packaging occupancy input is invalid", details={"field": field, "reason": "invalid_value"})
    return value


def _token(value: object, field: str, *, optional: bool = False) -> str | None:
    if optional and value is None:
        return None
    if not isinstance(value, str) or not value.strip() or any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise InvalidArgumentError("packaging occupancy identity is invalid", details={"field": field, "reason": "invalid_token"})
    return value.strip()


def _schema(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise InvalidArgumentError("packaging occupancy must share the caller transaction", details={"reason": "transaction_required"})
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
        "('channel_link_occupancy','channel_link_occupancy_effects','channel_allocations','channel_listing_members')"
    ).fetchall()
    if len(rows) != 4:
        raise ConfigurationError("packaging occupancy storage is not initialized", details={"reason": "schema_not_initialized"})


def _fingerprint(facts: tuple[object, ...]) -> str:
    raw = json.dumps(facts, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def apply_packaging_occupancy_effect_locked(
    conn: sqlite3.Connection,
    *,
    effect_id: str,
    account_key: str,
    listing_key: str,
    member_key: str,
    internal_sku: str,
    packaging_id: str | None,
    plan_id: str,
    snapshot_seq: int,
    units_per_sale: int,
    effect_kind: str,
    base_units: int,
    occurred_at: datetime,
) -> None:
    """Apply one exact member exposure transition inside the caller's transaction.

    Existing aggregate occupancy not represented in this detail table is treated
    as reserved/unattributed. It remains part of the account+SKU floor and is
    never assigned to this or another listing by inference.
    """
    _schema(conn)
    values = {
        "effect_id": _token(effect_id, "effect_id"),
        "account_key": _token(account_key, "account_key"),
        "listing_key": _token(listing_key, "listing_key"),
        "member_key": _token(member_key, "member_key"),
        "internal_sku": _token(internal_sku, "internal_sku"),
        "packaging_id": _token(packaging_id, "packaging_id", optional=True),
        "plan_id": _token(plan_id, "plan_id"),
        "snapshot_seq": _positive_int(snapshot_seq, "snapshot_seq"),
        "units_per_sale": _positive_int(units_per_sale, "units_per_sale"),
        "effect_kind": effect_kind,
        "base_units": _positive_int(base_units, "base_units"),
    }
    if effect_kind not in _KINDS or base_units % units_per_sale:
        raise InvalidArgumentError("packaging occupancy effect is invalid", details={"field": "effect_kind", "reason": "invalid_effect"})
    try:
        occurred_at_text = encode_datetime(occurred_at)
    except (TypeError, ValueError) as exc:
        raise InvalidArgumentError("packaging occupancy time is invalid", details={"field": "occurred_at", "reason": "invalid_datetime"}) from exc
    # Store the first timestamp for each stage. Retries are idempotent on their
    # frozen business facts even when a caller's current clock has advanced.
    fingerprint = _fingerprint(tuple(values.values()))
    prior_rows = conn.execute(
        "SELECT effect_kind,fingerprint,channel_account_key,listing_key,member_key,internal_sku,packaging_id,plan_id,snapshot_seq,units_per_sale,base_units "
        "FROM channel_link_occupancy_effects WHERE effect_id=? ORDER BY effect_kind",
        (values["effect_id"],),
    ).fetchall()
    prior_by_kind = {str(row[0]): row for row in prior_rows}
    if values["effect_kind"] in prior_by_kind:
        if prior_by_kind[values["effect_kind"]][1] != fingerprint:
            raise ConflictError("packaging occupancy effect identity has different content", details={"reason": "packaging_occupancy_effect_conflict"})
        return
    if values["effect_kind"] == "CONFIRM_UNKNOWN" and not prior_rows:
        raise ConflictError("unknown occupancy cannot be confirmed without its originating event", details={"reason": "packaging_occupancy_effect_transition_invalid"})
    if prior_rows:
        expected_facts = (values["account_key"], values["listing_key"], values["member_key"],
                          values["internal_sku"], values["packaging_id"], values["plan_id"],
                          values["snapshot_seq"], values["units_per_sale"], values["base_units"])
        same_facts = all(tuple(row[2:]) == expected_facts for row in prior_rows)
        prior_kinds = set(prior_by_kind)
        allowed_followup = (
            same_facts
            and prior_kinds in ({"MARK_UNKNOWN"}, {"RESERVE_UNKNOWN"}, {"RESERVE_UNKNOWN", "MARK_UNKNOWN"})
            and values["effect_kind"] in ("MARK_UNKNOWN", "CONFIRM", "CONFIRM_UNKNOWN", "RELEASE_UNKNOWN")
        )
        if not allowed_followup:
            raise ConflictError("packaging occupancy effect transition is invalid", details={"reason": "packaging_occupancy_effect_transition_invalid"})

    member = conn.execute(
        "SELECT internal_sku FROM channel_listing_members WHERE channel_account_key=? AND listing_key=? AND member_key=?",
        (values["account_key"], values["listing_key"], values["member_key"]),
    ).fetchone()
    if member is None or str(member[0]) != values["internal_sku"]:
        raise ConflictError("packaging occupancy member identity changed", details={"reason": "packaging_occupancy_member_mismatch"})

    identity = (values["account_key"], values["listing_key"], values["member_key"])
    row = conn.execute(
        "SELECT internal_sku,packaging_id,plan_id,snapshot_seq,units_per_sale,confirmed_base_units,unknown_base_units "
        "FROM channel_link_occupancy WHERE channel_account_key=? AND listing_key=? AND member_key=?", identity,
    ).fetchone()
    if row is None:
        sku, pack, plan, snapshot, units, confirmed, unknown = (
            values["internal_sku"], values["packaging_id"], values["plan_id"],
            values["snapshot_seq"], values["units_per_sale"], 0, 0,
        )
    else:
        sku, pack, plan, snapshot, units, confirmed, unknown = row
        if (sku, pack, plan, snapshot, units) != (
            values["internal_sku"], values["packaging_id"], values["plan_id"],
            values["snapshot_seq"], values["units_per_sale"],
        ):
            raise ConflictError("packaging occupancy snapshot identity changed", details={"reason": "packaging_occupancy_snapshot_mismatch"})
        confirmed, unknown = int(confirmed), int(unknown)

    amount = values["base_units"]
    kind = values["effect_kind"]
    if kind == "CONFIRM":
        if "RESERVE_UNKNOWN" in prior_by_kind:
            if unknown < amount:
                raise ConflictError("packaging reservation is missing", details={"reason": "packaging_occupancy_exposure_mismatch"})
            unknown -= amount
        confirmed += amount
    elif kind == "BACKFILL_CONFIRMED":
        # The aggregate predates link attribution. A caller may seed this only
        # after proving a unique legacy link and exact aggregate/read agreement.
        confirmed += amount
    elif kind in ("MARK_UNKNOWN", "RESERVE_UNKNOWN"):
        if not (kind == "MARK_UNKNOWN" and "RESERVE_UNKNOWN" in prior_by_kind):
            unknown += amount
    elif kind == "CONFIRM_UNKNOWN":
        if unknown < amount:
            raise ConflictError("packaging unknown exposure is missing", details={"reason": "packaging_occupancy_exposure_mismatch"})
        unknown -= amount
        confirmed += amount
    elif kind == "RELEASE_UNKNOWN":
        if unknown < amount:
            raise ConflictError("packaging unknown exposure is missing", details={"reason": "packaging_occupancy_exposure_mismatch"})
        unknown -= amount
    elif kind == "RELEASE_CONFIRMED":
        if confirmed < amount:
            raise ConflictError("packaging confirmed exposure is missing", details={"reason": "packaging_occupancy_confirmed_mismatch"})
        confirmed -= amount
    elif kind == "CONFIRM_DISTRIBUTION":
        # Distribution effects reserve positive changes as UNKNOWN before I/O;
        # a positive settle confirms that reservation, while a negative settle
        # releases only the exact selected member's confirmed exposure.
        if unknown < amount:
            raise ConflictError("packaging distribution reservation is missing", details={"reason": "packaging_occupancy_exposure_mismatch"})
        unknown -= amount
        confirmed += amount
    elif kind == "RELEASE_DISTRIBUTION":
        if confirmed < amount:
            raise ConflictError("packaging confirmed exposure is missing", details={"reason": "packaging_occupancy_confirmed_mismatch"})
        confirmed -= amount
    if min(confirmed, unknown) < 0:
        raise ConflictError("packaging occupancy cannot be negative", details={"reason": "packaging_occupancy_underflow"})

    aggregate = conn.execute(
        "SELECT confirmed_quantity,unknown_exposure_quantity FROM channel_allocations "
        "WHERE internal_sku=? AND channel_account_key=?",
        (values["internal_sku"], values["account_key"]),
    ).fetchone()
    if aggregate is None:
        raise ConflictError("aggregate channel allocation is missing", details={"reason": "packaging_occupancy_aggregate_missing"})
    other = conn.execute(
        "SELECT coalesce(sum(confirmed_base_units),0),coalesce(sum(unknown_base_units),0) "
        "FROM channel_link_occupancy WHERE internal_sku=? AND channel_account_key=? "
        "AND NOT (listing_key=? AND member_key=?)",
        (values["internal_sku"], values["account_key"], values["listing_key"], values["member_key"]),
    ).fetchone()
    if confirmed + int(other[0]) > int(aggregate[0]) or unknown + int(other[1]) > int(aggregate[1]):
        raise ConflictError("link occupancy exceeds aggregate allocation", details={"reason": "packaging_occupancy_aggregate_mismatch"})

    now = occurred_at_text
    conn.execute(
        "INSERT INTO channel_link_occupancy(channel_account_key,listing_key,member_key,internal_sku,packaging_id,plan_id,snapshot_seq,units_per_sale,confirmed_base_units,unknown_base_units,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(channel_account_key,listing_key,member_key) DO UPDATE SET "
        "confirmed_base_units=excluded.confirmed_base_units,unknown_base_units=excluded.unknown_base_units,updated_at=excluded.updated_at",
        (*identity, values["internal_sku"], values["packaging_id"], values["plan_id"],
         values["snapshot_seq"], values["units_per_sale"], confirmed, unknown, now),
    )
    conn.execute(
        "INSERT INTO channel_link_occupancy_effects(effect_id,channel_account_key,listing_key,member_key,internal_sku,packaging_id,plan_id,snapshot_seq,units_per_sale,effect_kind,base_units,fingerprint,occurred_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (values["effect_id"], values["account_key"], values["listing_key"], values["member_key"],
         values["internal_sku"], values["packaging_id"], values["plan_id"], values["snapshot_seq"],
         values["units_per_sale"], kind, amount, fingerprint, now),
    )


def get_packaging_link_occupancy_locked(
    conn: sqlite3.Connection, *, account_key: str, listing_key: str, member_key: str,
) -> tuple[int, int] | None:
    """Return (confirmed, unknown) base units for one link; missing stays unknown to caller."""
    _schema(conn)
    row = conn.execute(
        "SELECT confirmed_base_units,unknown_base_units FROM channel_link_occupancy "
        "WHERE channel_account_key=? AND listing_key=? AND member_key=?",
        (account_key, listing_key, member_key),
    ).fetchone()
    return None if row is None else (int(row[0]), int(row[1]))


__all__ = ["apply_packaging_occupancy_effect_locked", "get_packaging_link_occupancy_locked"]
