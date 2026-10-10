"""Worker deletion evidence, occupancy release, and replacement publish path."""

from __future__ import annotations

import datetime as dt

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.application.channel.adapter import ListingPublishResult, ListingUpdateResult
from commerce_ops.application.channel.services import OccupancyEffectKind, SkuOccupancyEffect
from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import InvalidStateError
from commerce_ops.infrastructure.sqlite import SQLiteChannelAllocationRepository
from commerce_ops.infrastructure.sqlite import packaging_occupancy
from test_channel_replacement_sqlite import _prepare_fixture, _admin
from test_channel_store_sqlite import (
    _ACCOUNT,
    _SKU,
    ctx_writer,
    green_validation,
)


class _FutureClock:
    def __init__(self, start: dt.datetime) -> None:
        self.current = start

    def __call__(self) -> dt.datetime:
        value = self.current
        self.current += dt.timedelta(seconds=1)
        return value


def _allocation(db):
    return SQLiteChannelAllocationRepository(db).get_allocation(_SKU, _ACCOUNT)


class _DeleteAdapter:
    def __init__(self, *, deletion_status: str = "deleted", response_external_id: str | None = None) -> None:
        self.deletion_status = deletion_status
        self.response_external_id = response_external_id
        self.calls: list[str] = []

    def _external_id(self, listing):
        return self.response_external_id or listing.external_listing_id or "EXT-1"

    def check_account(self, account):
        from commerce_ops.application.channel.adapter import AccountCheckResult
        return AccountCheckResult(ok=True, authorized=True)

    def delete_forbidden_listing(self, account, listing, payload):
        self.calls.append("delete")
        return ListingUpdateResult(
            external_listing_id=self._external_id(listing),
            platform_status=self.deletion_status,
        )

    def read_listing_deletion(self, account, listing):
        self.calls.append("read-delete")
        return ListingUpdateResult(
            external_listing_id=self._external_id(listing),
            platform_status=self.deletion_status,
        )

    def publish(self, account, listing, payload):
        self.calls.append("publish")
        return ListingPublishResult(
            external_listing_id="EXT-2",
            external_variant_ids={member.member_key: "EV-2" for member in listing.members},
            platform_status="active",
        )

    def update(self, account, listing, payload):
        raise AssertionError("ordinary update must never be used for deletion")

    def sync_status(self, account, listing):
        raise AssertionError("forbidden deletion must use its read-only deletion endpoint")


def _queue_delete(tmp_path, adapter: _DeleteAdapter):
    db, store, commands, worker_bundle, audit, replacement, preview, old_key = _prepare_fixture(tmp_path)
    prepared = replacement.prepare_replacement(
        _admin(), plan_id="plan-new", previous_listing_keys=(old_key,),
        expected_fingerprint=preview["fingerprint"], reason="replace forbidden listing",
    )
    worker_bundle.worker._adapters[ch.Channel.MERCADO_LIBRE] = adapter
    worker_bundle.worker._clock = _FutureClock(
        dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=1)
    )
    return db, store, commands, worker_bundle.worker, prepared, old_key


def test_confirmed_delete_releases_only_old_allocation_then_publish_supersedes(tmp_path) -> None:
    adapter = _DeleteAdapter()
    db, store, commands, worker, prepared, old_key = _queue_delete(tmp_path, adapter)
    assert _allocation(db).confirmed_quantity == 5

    assert worker.run_once() is True
    delete = store.get_submission(prepared["submissions"][0]["submission_id"])
    old_listing = store.get_listing(_ACCOUNT, old_key)
    assert delete.status is ch.SubmissionStatus.SUCCEEDED
    assert old_listing.lifecycle_status is ch.ListingLifecycleStatus.EXTERNAL_DELETED
    assert _allocation(db).confirmed_quantity == 0
    assert adapter.calls == ["delete"]

    future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=2)
    commands.update_plan_draft(
        ctx_writer(), plan_id="plan-new", validation=green_validation(), at=future
    )
    doc = {"title": "Replacement", "price_clp": 10990, "quantity": 5}
    result = commands.confirm_plan(
        ctx_writer(), plan_id="plan-new",
        payloads=ch.ComposedPlanPayloads.per_sku([(_SKU, doc)]),
        at=future + dt.timedelta(seconds=10),
    )
    assert len(result.submissions) == 1
    worker._clock = _FutureClock(future + dt.timedelta(minutes=1))
    assert worker.run_once() is True
    new_listing = store.get_listing(_ACCOUNT, result.submissions[0].listing_key)
    assert new_listing.external_listing_id == "EXT-2"
    assert new_listing.supersedes_listing_key == old_key
    assert _allocation(db).confirmed_quantity == 5
    assert adapter.calls == ["delete", "publish"]

    audit_count = len(_worker_audit_rows(db))
    release_effect = SkuOccupancyEffect(
        internal_sku=_SKU, channel_account_key=_ACCOUNT, base_units=5,
        kind=OccupancyEffectKind.RELEASE_CONFIRMED_DELETE,
    )
    worker._store.finalize_execution(
        submission=delete, job=store.get_job(prepared["jobs"][0]["job_id"]),
        listing=old_listing,
        occupancy_effects=(release_effect,),
    )
    assert _allocation(db).confirmed_quantity == 5
    assert len(_worker_audit_rows(db)) == audit_count


def test_legacy_confirmed_delete_releases_proven_aggregate_without_attribution(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy published rows with exact aggregate evidence remain deletable after upgrade."""
    real_apply = packaging_occupancy.apply_packaging_occupancy_effect_locked
    monkeypatch.setattr(
        packaging_occupancy,
        "apply_packaging_occupancy_effect_locked",
        lambda *args, **kwargs: None,
    )
    adapter = _DeleteAdapter()
    db, store, commands, worker, prepared, old_key = _queue_delete(tmp_path, adapter)
    listing = store.get_listing(_ACCOUNT, old_key)
    assert listing is not None and len(listing.members) == 1
    assert _allocation(db).confirmed_quantity == 5
    assert store.get_link_occupancy(_ACCOUNT, old_key, listing.members[0].member_key) is None

    monkeypatch.setattr(packaging_occupancy, "apply_packaging_occupancy_effect_locked", real_apply)
    assert worker.run_once() is True
    deletion = store.get_submission(prepared["submissions"][0]["submission_id"])
    assert deletion.status is ch.SubmissionStatus.SUCCEEDED
    assert _allocation(db).confirmed_quantity == 0
    assert store.get_link_occupancy(_ACCOUNT, old_key, listing.members[0].member_key) is None


def test_unconfirmed_delete_response_keeps_original_occupancy(tmp_path) -> None:
    adapter = _DeleteAdapter(deletion_status="under_review")
    db, store, commands, worker, prepared, old_key = _queue_delete(tmp_path, adapter)
    assert worker.run_once() is True
    deletion = store.get_submission(prepared["submissions"][0]["submission_id"])
    job = store.get_job(prepared["jobs"][0]["job_id"])
    listing = store.get_listing(_ACCOUNT, old_key)
    assert deletion.status is ch.SubmissionStatus.UNKNOWN
    assert job.status is ch.JobStatus.UNKNOWN
    assert listing.lifecycle_status is ch.ListingLifecycleStatus.ACTIVE
    assert _allocation(db).confirmed_quantity == 5


def test_deleted_response_for_different_external_id_is_not_confirmed(tmp_path) -> None:
    adapter = _DeleteAdapter(response_external_id="EXT-WRONG")
    db, store, commands, worker, prepared, old_key = _queue_delete(tmp_path, adapter)
    assert worker.run_once() is True
    deletion = store.get_submission(prepared["submissions"][0]["submission_id"])
    assert deletion.status is ch.SubmissionStatus.UNKNOWN
    assert store.get_listing(_ACCOUNT, old_key).lifecycle_status is ch.ListingLifecycleStatus.ACTIVE
    assert _allocation(db).confirmed_quantity == 5


def _worker_audit_rows(db):
    from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
    return SQLiteAuditEventRepository(db).list(limit=100)


def test_finalize_failure_recovers_as_unknown_then_read_only_reconcile_releases(tmp_path, monkeypatch) -> None:
    adapter = _DeleteAdapter()
    db, store, commands, worker, prepared, old_key = _queue_delete(tmp_path, adapter)
    audit_before = len(_worker_audit_rows(db))
    allocation_repo = store._allocations
    commit_change = allocation_repo._commit_change_locked

    def fail_after_release_write(conn, change, resulting):
        commit_change(conn, change, resulting)
        if change.quantity_delta < 0:
            raise RuntimeError("injected finalize failure after occupancy write")

    monkeypatch.setattr(allocation_repo, "_commit_change_locked", fail_after_release_write)
    with pytest.raises(RuntimeError, match="injected finalize failure"):
        worker.run_once()
    monkeypatch.setattr(allocation_repo, "_commit_change_locked", commit_change)

    deletion_id = prepared["submissions"][0]["submission_id"]
    job_id = prepared["jobs"][0]["job_id"]
    assert store.get_submission(deletion_id).status is ch.SubmissionStatus.SENDING
    assert store.get_job(job_id).status is ch.JobStatus.RUNNING
    assert store.get_listing(_ACCOUNT, old_key).lifecycle_status is ch.ListingLifecycleStatus.ACTIVE
    assert _allocation(db).confirmed_quantity == 5
    assert len(_worker_audit_rows(db)) == audit_before

    now = dt.datetime.now(dt.timezone.utc)
    assert worker.recover(at=now + dt.timedelta(minutes=2)) == 1
    assert store.get_submission(deletion_id).status is ch.SubmissionStatus.UNKNOWN
    assert _allocation(db).confirmed_quantity == 5
    viewer = ExecutionContext(
        actor="viewer:test", source=Source.WEB,
        capabilities=capabilities_for_role(Role.VIEWER),
    )
    commands.reconcile_submission(
        viewer, submission_id=deletion_id, at=now + dt.timedelta(minutes=3)
    )
    worker._clock = _FutureClock(now + dt.timedelta(minutes=4))
    assert worker.run_once() is True
    assert store.get_submission(deletion_id).status is ch.SubmissionStatus.SUCCEEDED
    assert store.get_listing(_ACCOUNT, old_key).lifecycle_status is ch.ListingLifecycleStatus.EXTERNAL_DELETED
    assert _allocation(db).confirmed_quantity == 0
    assert len(_worker_audit_rows(db)) == audit_before + 1
    assert adapter.calls == ["delete", "read-delete"]


def test_worker_fails_closed_if_atomic_occupancy_source_guard_is_missing(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _DeleteAdapter()
    db, store, commands, worker, prepared, old_key = _queue_delete(tmp_path, adapter)
    monkeypatch.setattr(type(store), "validate_replacement_delete_before_send", None)
    assert worker.run_once() is True
    deletion = store.get_submission(prepared["submissions"][0]["submission_id"])
    job = store.get_job(prepared["jobs"][0]["job_id"])
    assert deletion.status is ch.SubmissionStatus.BLOCKED
    assert job.status is ch.JobStatus.CANCELED
    assert adapter.calls == []
    assert store.get_listing(_ACCOUNT, old_key).lifecycle_status is ch.ListingLifecycleStatus.ACTIVE
    assert _allocation(db).confirmed_quantity == 5

    submission_id = prepared["submissions"][0]["submission_id"]
    with pytest.raises(InvalidStateError):
        commands.requeue_submission(ctx_writer(), submission_id=submission_id)
    with pytest.raises(InvalidStateError):
        commands.resubmit_submission(ctx_writer(), submission_id=submission_id)


def test_replacement_publish_cannot_be_confirmed_before_delete_succeeds(tmp_path) -> None:
    adapter = _DeleteAdapter()
    _db, _store, commands, _worker, _prepared, _old_key = _queue_delete(tmp_path, adapter)
    future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=2)
    commands.update_plan_draft(
        ctx_writer(), plan_id="plan-new", validation=green_validation(), at=future
    )
    doc = {"title": "Replacement", "price_clp": 10990, "quantity": 5}
    with pytest.raises(InvalidStateError):
        commands.confirm_plan(
            ctx_writer(), plan_id="plan-new",
            payloads=ch.ComposedPlanPayloads.per_sku([(_SKU, doc)]),
            at=future + dt.timedelta(seconds=10),
        )
