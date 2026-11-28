"""Deterministic transaction coverage using the existing real publish Worker fixture."""
from commerce_ops.application.channel.closed_listing_release import ClosedListingReleaseService
from commerce_ops.application.channel.services import ChannelCommandService, ChannelQueryService
from commerce_ops.application.contracts import Role

from test_channel_store_sqlite import (
    AllowWriteGate,
    _ACCOUNT,
    _SKU,
    build_env,
    confirm_scenario,
    ctx_for,
    ctx_writer,
    make_worker,
    occupancy,
    SqliteAvailabilityPort,
    make_member,
    per_sku_confirm_scenario,
    _per_sku_docs,
)


class _Gate:
    def require_write_allowed_in_transaction(self, _context, _operation, _connection):
        return None


class _Gateway:
    def inspect(self, _account, external_id, seller_sku):
        return {"item_id": external_id, "seller_sku": seller_sku, "status": "closed",
                "sold_quantity": 0, "member_item_ids": [external_id], "fingerprint": "f" * 64}


def test_successful_publish_can_be_released_after_source_plan_partial_cancel(tmp_path):
    db_path = str(tmp_path / "closed-release.sqlite")
    db, store = build_env(db_path, on_hand={_SKU: 10})
    command = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    worker = make_worker(db, store)
    result = per_sku_confirm_scenario(store, command, plan_id="release-source-plan",
        members=(make_member(_SKU, price=10990, quantity=5),), docs=_per_sku_docs())
    assert worker.worker.run_once() is True
    assert worker.worker.run_once() is False
    listing = store.get_listing(_ACCOUNT, result.submissions[0].listing_key)
    assert listing is not None

    # Cancel after successful publish: the plan is partially_canceled, but its immutable
    # successful Submission and confirmed occupancy remain the provenance for release.
    command.cancel_plan(ctx_writer(), plan_id=result.plan.plan_id, reason="retire source plan")
    assert store.get_plan(result.plan.plan_id).status.value == "partially_canceled"
    service = ClosedListingReleaseService(query=ChannelQueryService(store=store), gateway=_Gateway(),
        store=store, write_gate=_Gate())
    context = ctx_for(Role.ADMIN, actor="admin-release")
    preview = service.preview(context, _ACCOUNT, listing.listing_key)
    assert preview["release_quantity"] == result.plan.members[0].required_base_units
    assert preview["remote_status"] == "closed" and preview["sold_quantity"] == 0
    assert occupancy(db_path) == (result.plan.members[0].required_base_units, 0)

    receipt = service.confirm(context, _ACCOUNT, listing.listing_key,
                              preview["expected_fingerprint"], "Confirmed remotely closed")
    assert receipt["status"] == "released" and receipt["replayed"] is False
    assert occupancy(db_path) == (0, 0)
    assert store.get_listing(_ACCOUNT, listing.listing_key).lifecycle_status.value == "stopped"
    assert store.is_closed_listing_release_proven(_ACCOUNT, listing.listing_key)
    # Only channel occupancy changed; the unchanged on-hand is fully available again.
    assert SqliteAvailabilityPort(db).check_available_units(_SKU).available_base_units == 10
    before_history = db.connect().execute(
        "SELECT COUNT(*) FROM occupancy_change_history WHERE internal_sku=? AND channel_account_key=?",
        (_SKU, _ACCOUNT),
    ).fetchone()[0]
    replay = service.confirm(context, _ACCOUNT, listing.listing_key,
                             preview["expected_fingerprint"], "Confirmed remotely closed")
    after_history = db.connect().execute(
        "SELECT COUNT(*) FROM occupancy_change_history WHERE internal_sku=? AND channel_account_key=?",
        (_SKU, _ACCOUNT),
    ).fetchone()[0]
    assert replay["replayed"] is True and before_history == after_history

    replacement = per_sku_confirm_scenario(store, command, plan_id="replacement-after-close",
        members=(make_member(_SKU, price=10990, quantity=5),), docs=_per_sku_docs())
    new_listing = store.get_listing(_ACCOUNT, replacement.submissions[0].listing_key)
    assert new_listing is not None and new_listing.listing_key != listing.listing_key
    assert new_listing.supersedes_listing_key == listing.listing_key

