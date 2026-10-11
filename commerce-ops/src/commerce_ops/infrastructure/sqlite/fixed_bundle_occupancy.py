"""SQLite helpers for fixed-bundle channel occupancy attribution.

The account/SKU aggregate in ``channel_allocations`` remains authoritative. These
rows retain the exact physical components behind a fixed-bundle reservation and
are always written in the same IMMEDIATE transaction as that aggregate.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Sequence

from commerce_ops.application.channel.listings import ChannelListing
from commerce_ops.application.channel.plans import ListingMode, ListingPlan, PlanMember
from commerce_ops.application.contracts import ConfigurationError, ConflictError, InvalidArgumentError
from commerce_ops.infrastructure.sqlite._time import encode_datetime


@dataclass(frozen=True, slots=True)
class InventoryComponent:
    """One frozen listing sale member's demand for one real stock SKU."""

    member_key: str
    sale_identity: str
    internal_sku: str
    component_quantity: int
    base_units: int
    is_fixed_bundle: bool


_STATES = frozenset({"reserved", "confirmed", "unknown", "released_no_side_effect"})


def _schema(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise InvalidArgumentError(
            "fixed-bundle occupancy must share the caller transaction",
            details={"reason": "transaction_required"},
        )
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
        "('fixed_bundle_channel_occupancy','fixed_bundle_channel_occupancy_effects',"
        "'fixed_bundle_listing_members','channel_allocations')"
    ).fetchall()
    if len(rows) != 4:
        raise ConfigurationError(
            "fixed-bundle occupancy storage is not initialized",
            details={"reason": "schema_not_initialized"},
        )


def inventory_components_for_listing(
    plan: ListingPlan, listing: ChannelListing,
) -> tuple[InventoryComponent, ...]:
    """Expand frozen plan members to physical SKU demand, preserving link identity.

    The caller must supply plan/listing objects read from storage in the current
    transaction. No component is synthesized from a sale identity.
    """
    if not isinstance(plan, ListingPlan) or not isinstance(listing, ChannelListing):
        raise InvalidArgumentError(
            "channel inventory binding is invalid",
            details={"reason": "inventory_binding_invalid"},
        )
    if (
        listing.created_from_plan_id != plan.plan_id
        or listing.product_key != plan.product_key
        or listing.channel_account_key != plan.channel_account_key
        or listing.channel is not plan.channel
    ):
        raise ConflictError(
            "channel listing does not match its frozen plan",
            details={"reason": "inventory_binding_mismatch"},
        )
    plans: dict[str, PlanMember] = {}
    for member in plan.members:
        key = member.sale_key
        if key in plans:
            raise ConflictError(
                "frozen channel plan has duplicate sale identities",
                details={"reason": "inventory_sale_identity_mismatch"},
            )
        plans[key] = member
    result: list[InventoryComponent] = []
    seen: set[str] = set()
    for listing_member in listing.members:
        key = listing_member.sale_key
        member = plans.get(key)
        if member is None or key in seen:
            raise ConflictError(
                "listing member does not match its frozen plan",
                details={"reason": "inventory_sale_identity_mismatch"},
            )
        seen.add(key)
        if (
            member.packaging_kind != listing_member.packaging_kind
            or member.components != listing_member.components
            or member.internal_sku != listing_member.internal_sku
            or member.variant_key != listing_member.variant_key
            or member.effective_seller_sku != listing_member.effective_seller_sku
        ):
            raise ConflictError(
                "listing member composition changed from its frozen plan",
                details={"reason": "inventory_component_snapshot_mismatch"},
            )
        required = member.required_inventory()
        quantities: dict[str, int] = {}
        for component in member.components:
            quantities[component.internal_sku] = (
                quantities.get(component.internal_sku, 0) + component.quantity
            )
        for sku, units in required.items():
            result.append(
                InventoryComponent(
                    member_key=listing_member.member_key,
                    sale_identity=key,
                    internal_sku=sku,
                    component_quantity=quantities.get(sku, member.units_per_sale),
                    base_units=units,
                    is_fixed_bundle=member.packaging_kind == "fixed_bundle",
                )
            )
    expected_keys = set(plans) if plan.listing_mode is ListingMode.ONE_LISTING_WITH_VARIATIONS else seen
    if (
        not seen
        or (plan.listing_mode is ListingMode.ONE_LISTING_WITH_VARIATIONS and seen != expected_keys)
        or (plan.listing_mode is not ListingMode.ONE_LISTING_WITH_VARIATIONS and len(seen) != 1)
    ):
        raise ConflictError(
            "frozen plan members do not match the listing",
            details={"reason": "inventory_sale_identity_mismatch"},
        )
    return tuple(sorted(result, key=lambda item: (item.internal_sku, item.member_key)))


def apply_fixed_bundle_occupancy_effect_locked(
    conn: sqlite3.Connection,
    *,
    effect_id: str,
    submission_id: str,
    account_key: str,
    listing_key: str,
    plan_id: str,
    snapshot_seq: int,
    component: InventoryComponent,
    effect_kind: str,
    occurred_at: datetime,
) -> None:
    """Append one component state transition; non-bundle members are ignored."""
    if not component.is_fixed_bundle:
        return
    _schema(conn)
    if effect_kind not in {"reserve", "confirm", "mark_unknown", "confirm_unknown", "release_no_side_effect"}:
        raise InvalidArgumentError(
            "fixed-bundle occupancy effect is invalid",
            details={"field": "effect_kind", "reason": "invalid_effect"},
        )
    try:
        occurred_at_text = encode_datetime(occurred_at)
    except (TypeError, ValueError) as exc:
        raise InvalidArgumentError(
            "fixed-bundle occupancy time is invalid",
            details={"field": "occurred_at", "reason": "invalid_datetime"},
        ) from exc
    facts = (
        submission_id, account_key, listing_key, component.member_key,
        component.sale_identity, component.internal_sku, plan_id, snapshot_seq,
        component.component_quantity, component.base_units, effect_kind,
    )
    fingerprint = hashlib.sha256(
        json.dumps(facts, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    prior = conn.execute(
        "SELECT fingerprint FROM fixed_bundle_channel_occupancy_effects WHERE effect_id=?",
        (effect_id,),
    ).fetchone()
    if prior is not None:
        if str(prior[0]) != fingerprint:
            raise ConflictError(
                "fixed-bundle occupancy effect identity has different content",
                details={"reason": "fixed_bundle_occupancy_effect_conflict"},
            )
        return

    identity = (account_key, listing_key, component.member_key, component.internal_sku)
    row = conn.execute(
        "SELECT sale_identity,plan_id,snapshot_seq,component_quantity,base_units,state "
        "FROM fixed_bundle_channel_occupancy WHERE channel_account_key=? AND listing_key=? "
        "AND member_key=? AND internal_sku=?",
        identity,
    ).fetchone()
    if effect_kind == "reserve":
        if row is None:
            state = "reserved"
            conn.execute(
                "INSERT INTO fixed_bundle_channel_occupancy "
                "(channel_account_key,listing_key,member_key,internal_sku,sale_identity,plan_id,"
                "snapshot_seq,component_quantity,base_units,state,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (*identity, component.sale_identity, plan_id, snapshot_seq,
                 component.component_quantity, component.base_units, state, occurred_at_text),
            )
        elif tuple(row[:5]) == (
            component.sale_identity, plan_id, snapshot_seq,
            component.component_quantity, component.base_units,
        ) and str(row[5]) == "released_no_side_effect":
            # Explicit resubmission may reserve the same frozen component again
            # after a prior attempt was proven to have had no remote side effect.
            state = "reserved"
            conn.execute(
                "UPDATE fixed_bundle_channel_occupancy SET state=?,updated_at=? "
                "WHERE channel_account_key=? AND listing_key=? AND member_key=? AND internal_sku=?",
                (state, occurred_at_text, *identity),
            )
        else:
            raise ConflictError(
                "fixed-bundle component reservation already exists",
                details={"reason": "fixed_bundle_reservation_exists"},
            )
    else:
        if row is None or tuple(row[:5]) != (
            component.sale_identity, plan_id, snapshot_seq,
            component.component_quantity, component.base_units,
        ):
            raise ConflictError(
                "fixed-bundle component reservation is missing or changed",
                details={"reason": "fixed_bundle_reservation_mismatch"},
            )
        current = str(row[5])
        transitions = {
            ("reserved", "confirm"): "confirmed",
            ("reserved", "mark_unknown"): "unknown",
            ("reserved", "release_no_side_effect"): "released_no_side_effect",
            ("unknown", "confirm_unknown"): "confirmed",
            ("confirmed", "confirm"): "confirmed",
            ("unknown", "mark_unknown"): "unknown",
        }
        state = transitions.get((current, effect_kind))
        if state is None:
            raise ConflictError(
                "fixed-bundle occupancy transition is invalid",
                details={"reason": "fixed_bundle_occupancy_transition_invalid"},
            )
        conn.execute(
            "UPDATE fixed_bundle_channel_occupancy SET state=?,updated_at=? "
            "WHERE channel_account_key=? AND listing_key=? AND member_key=? AND internal_sku=?",
            (state, occurred_at_text, *identity),
        )
    aggregate = conn.execute(
        "SELECT confirmed_quantity,unknown_exposure_quantity FROM channel_allocations "
        "WHERE internal_sku=? AND channel_account_key=?",
        (component.internal_sku, account_key),
    ).fetchone()
    if aggregate is None:
        raise ConflictError(
            "fixed-bundle occupancy aggregate is missing",
            details={"reason": "fixed_bundle_occupancy_aggregate_missing"},
        )
    attributed = conn.execute(
        "SELECT coalesce(sum(CASE WHEN state='confirmed' THEN base_units ELSE 0 END),0), "
        "coalesce(sum(CASE WHEN state IN ('reserved','unknown') THEN base_units ELSE 0 END),0) "
        "FROM fixed_bundle_channel_occupancy WHERE internal_sku=? AND channel_account_key=?",
        (component.internal_sku, account_key),
    ).fetchone()
    if int(attributed[0]) > int(aggregate[0]) or int(attributed[1]) > int(aggregate[1]):
        raise ConflictError(
            "fixed-bundle component occupancy exceeds its aggregate",
            details={"reason": "fixed_bundle_occupancy_aggregate_mismatch"},
        )
    conn.execute(
        "INSERT INTO fixed_bundle_channel_occupancy_effects "
        "(effect_id,submission_id,channel_account_key,listing_key,member_key,sale_identity,"
        "internal_sku,plan_id,snapshot_seq,component_quantity,base_units,effect_kind,"
        "resulting_state,fingerprint,occurred_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (effect_id, submission_id, account_key, listing_key, component.member_key,
         component.sale_identity, component.internal_sku, plan_id, snapshot_seq,
         component.component_quantity, component.base_units, effect_kind, state,
         fingerprint, occurred_at_text),
    )


def apply_fixed_bundle_distribution_effect_locked(
    conn: sqlite3.Connection,
    *,
    plan: object,
    component: object,
    outcome: str,
    occurred_at: datetime,
) -> None:
    """Persist one adjustment audit effect and settle the current occupancy atomically.

    Pending/unknown exposure remains in ``channel_allocations`` and the immutable
    distribution snapshot. The published occupancy row remains the prior confirmed
    value until exact remote readback succeeds.
    """
    from commerce_ops.application.inventory.distribution import InventoryDistribution

    if not isinstance(plan, InventoryDistribution) or plan.bundle_target is None:
        raise InvalidArgumentError("fixed-bundle distribution is invalid", details={"reason": "invalid_distribution"})
    if outcome not in {"reserved", "confirmed", "failed", "unknown"}:
        raise InvalidArgumentError("fixed-bundle distribution outcome is invalid", details={"reason": "invalid_outcome"})
    target = plan.bundle_target
    if not any(row is component for row in target.components) and component not in target.components:
        raise InvalidArgumentError("fixed-bundle component is outside the frozen plan", details={"reason": "component_mismatch"})
    _schema(conn)
    occurred_at_text = encode_datetime(occurred_at)
    identity = (target.channel_account_key, target.listing_key, target.member_key, component.internal_sku)
    row = conn.execute(
        "SELECT sale_identity,plan_id,snapshot_seq,component_quantity,base_units,state "
        "FROM fixed_bundle_channel_occupancy WHERE channel_account_key=? AND listing_key=? "
        "AND member_key=? AND internal_sku=?", identity,
    ).fetchone()
    before = component.current_link_occupation
    if row is None:
        raise ConflictError("fixed-bundle occupancy is missing", details={"reason": "fixed_bundle_occupancy_conflict"})
    elif tuple(row[:4]) != (target.sale_identity, target.plan_id, target.snapshot_seq, component.quantity_per_set) or str(row[5]) != "confirmed" or int(row[4]) != before:
        raise ConflictError("fixed-bundle occupancy changed after preview", details={"reason": "fixed_bundle_occupancy_conflict"})

    after = component.target_required if outcome == "confirmed" else before
    facts = (plan.distribution_id, *identity, target.sale_identity, target.plan_id,
             target.snapshot_seq, component.quantity_per_set, before, after, outcome)
    fingerprint = hashlib.sha256(json.dumps(facts, separators=(",", ":"), ensure_ascii=True).encode("utf-8")).hexdigest()
    effect_id = hashlib.sha256(f"{plan.distribution_id}\n{component.internal_sku}\n{outcome}".encode()).hexdigest()
    prior = conn.execute("SELECT fingerprint FROM fixed_bundle_distribution_occupancy_effects WHERE effect_id=?", (effect_id,)).fetchone()
    if prior is not None:
        if str(prior[0]) != fingerprint:
            raise ConflictError("fixed-bundle distribution effect conflicts", details={"reason": "fixed_bundle_effect_conflict"})
        return

    if outcome == "confirmed":
        values = (target.channel_account_key, target.listing_key, target.member_key,
                  component.internal_sku, target.sale_identity, target.plan_id,
                  target.snapshot_seq, component.quantity_per_set, after, "confirmed", occurred_at_text)
        if row is None:
            conn.execute(
                "INSERT INTO fixed_bundle_channel_occupancy "
                "(channel_account_key,listing_key,member_key,internal_sku,sale_identity,plan_id,snapshot_seq,component_quantity,base_units,state,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)", values,
            )
        else:
            conn.execute(
                "UPDATE fixed_bundle_channel_occupancy SET plan_id=?,snapshot_seq=?,component_quantity=?,base_units=?,state='confirmed',updated_at=? "
                "WHERE channel_account_key=? AND listing_key=? AND member_key=? AND internal_sku=?",
                (target.plan_id, target.snapshot_seq, component.quantity_per_set, after, occurred_at_text, *identity),
            )
    conn.execute(
        "INSERT INTO fixed_bundle_distribution_occupancy_effects "
        "(effect_id,distribution_id,channel_account_key,listing_key,member_key,sale_identity,internal_sku,plan_id,snapshot_seq,component_quantity,before_base_units,after_base_units,outcome,fingerprint,occurred_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (effect_id, plan.distribution_id, target.channel_account_key, target.listing_key,
         target.member_key, target.sale_identity, component.internal_sku, target.plan_id,
         target.snapshot_seq, component.quantity_per_set, before, after, outcome,
         fingerprint, occurred_at_text),
    )


__all__ = [
    "InventoryComponent",
    "apply_fixed_bundle_occupancy_effect_locked",
    "inventory_components_for_listing",
]
