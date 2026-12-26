"""Atomic SQLite preparation and rollback for forbidden listing replacement."""

from __future__ import annotations

import datetime as dt

import pytest

import commerce_ops.infrastructure.sqlite.channel_repository as channel_repository
import commerce_ops.application.channel as ch
from commerce_ops.application.channel.adapter import ListingPublishResult, ListingUpdateResult
from commerce_ops.application.channel.replacements import ChannelReplacementService
from commerce_ops.application.channel.services import ChannelCommandService
from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import ConflictError
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite import SQLiteChannelStore
from test_channel_store_sqlite import (
    _ACCOUNT,
    _SKU,
    _SKU2,
    AdapterHarness,
    AllowWriteGate,
    build_env,
    ctx_writer,
    make_content,
    make_member,
    make_worker, create_policy_fixture, InventoryPolicy, green_validation,
    per_sku_confirm_scenario,
    t,
)


@pytest.fixture(autouse=True)
def _isolated_roots(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(tmp_path / "secrets"))


def _admin() -> ExecutionContext:
    return ExecutionContext(actor="admin:test", source=Source.CLI,
                            capabilities=capabilities_for_role(Role.ADMIN))


def _prepare_fixture(tmp_path, *, direct=False, changed=False):
    policy = InventoryPolicy.CHANNEL_DIRECT if direct else InventoryPolicy.LEGACY_LOCAL
    db, store = build_env(str(tmp_path / "replacement.db"), on_hand={_SKU: 20})
    commands = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    member = make_member(_SKU, price=10990, quantity=5)
    old = per_sku_confirm_scenario(
        store, commands, inventory_policy=policy, plan_id="plan-old", members=(member,),
        docs={_SKU: {"title": "Original", "price_clp": 10990, "quantity": 5}},
    )
    assert len(old.jobs) == 1
    worker_bundle = make_worker(db, store)
    if direct:
        class Eligibility:
            def require_product_skus(self, product_key, source_revision_id, sku_set):
                assert sku_set == frozenset({_SKU})
        worker_bundle.worker._sku_eligibility = Eligibility()
    assert worker_bundle.worker.run_once() is True
    old_listing_key = old.submissions[0].listing_key
    old_listing = store.get_listing(_ACCOUNT, old_listing_key)
    assert old_listing is not None and old_listing.external_listing_id == "EXT-1"

    create_policy_fixture(
        commands, ctx_writer(), inventory_policy=policy, plan_id="plan-new", channel_account_key=_ACCOUNT,
        product_key="pkey-1", source_revision_id="rev-1",
        listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU, members=(member,),
        content=make_content(title="Replacement", **({"category_id": "MLC76543"} if changed else {})), adapter_version="mercado.adapter.v1",
        rules_version="rules.v3", schema_version="mercado.publish.v1",
        hero_version_refs=("hero-v2",), created_at=t(50),
    )
    audit = SQLiteAuditEventRepository(db)
    replacement = ChannelReplacementService(
        store=store, write_gate=AllowWriteGate(), audit_repository=audit,
        authorized_targets=((_ACCOUNT, old_listing.external_listing_id),),
    )
    preview = replacement.preview_replacement(
        _admin(), plan_id="plan-new", previous_listing_keys=(old_listing_key,),
    )
    return db, store, commands, worker_bundle, audit, replacement, preview, old_listing_key


def test_prepare_replacement_is_exactly_idempotent_and_audited(tmp_path) -> None:
    (_db, store, _commands, _worker, audit, replacement,
     preview, old_key) = _prepare_fixture(tmp_path)
    result = replacement.prepare_replacement(
        _admin(), plan_id="plan-new", previous_listing_keys=(old_key,),
        expected_fingerprint=preview["fingerprint"], reason="replace forbidden listing",
    )
    assert result["plan_id"] == "plan-new"
    assert len(result["submissions"]) == len(result["jobs"]) == 1
    assert result["submissions"][0]["status"] == ch.SubmissionStatus.QUEUED.value
    assert result["jobs"][0]["status"] == ch.JobStatus.PENDING.value
    assert len(audit.list(limit=20)) == 1
    assert len(store.list_submissions_for_listing(_ACCOUNT, old_key)) == 2

    replay = replacement.prepare_replacement(
        _admin(), plan_id="plan-new", previous_listing_keys=(old_key,),
        expected_fingerprint=preview["fingerprint"], reason="replace forbidden listing",
    )
    assert replay == result
    assert len(audit.list(limit=20)) == 1
    assert len(store.list_submissions_for_listing(_ACCOUNT, old_key)) == 2
    assert len(store.list_jobs_for_submission(result["submissions"][0]["submission_id"])) == 1


def test_prepare_replacement_rolls_back_submission_job_and_audit_together(tmp_path, monkeypatch) -> None:
    (_db, store, _commands, _worker, audit, replacement,
     preview, old_key) = _prepare_fixture(tmp_path)
    before_events = audit.list(limit=20)
    real_insert_job = channel_repository._insert_job_row

    def fail_after_submission(conn, job):
        raise RuntimeError("injected job insert failure")

    monkeypatch.setattr(channel_repository, "_insert_job_row", fail_after_submission)
    with pytest.raises(RuntimeError, match="injected job insert failure"):
        replacement.prepare_replacement(
            _admin(), plan_id="plan-new", previous_listing_keys=(old_key,),
            expected_fingerprint=preview["fingerprint"], reason="replace forbidden listing",
        )
    monkeypatch.setattr(channel_repository, "_insert_job_row", real_insert_job)
    assert len(store.list_submissions_for_listing(_ACCOUNT, old_key)) == 1
    assert audit.list(limit=20) == before_events


def test_preview_rejects_changed_replacement_quantity(tmp_path) -> None:
    (_db, _store, commands, _worker, _audit, replacement,
     preview, old_key) = _prepare_fixture(tmp_path)
    commands.update_plan_draft(
        ctx_writer(), plan_id="plan-new", members=(make_member(_SKU, price=10990, quantity=4),),
        at=t(100),
    )
    with pytest.raises(ConflictError):
        replacement.preview_replacement(
            _admin(), plan_id="plan-new", previous_listing_keys=(old_key,),
        )
    assert len(preview["fingerprint"]) == 64


def test_preview_rejects_another_non_deleted_listing_for_same_sku(tmp_path) -> None:
    (db, store, commands, _worker, _audit, replacement,
     _preview, old_key) = _prepare_fixture(tmp_path)
    member = make_member(_SKU, price=10990, quantity=5)
    extra = per_sku_confirm_scenario(
        store, commands, plan_id="plan-extra", members=(member,),
        docs={_SKU: {"title": "Extra listing", "price_clp": 10990, "quantity": 5}},
    )
    extra_worker = make_worker(db, store)
    assert extra_worker.worker.run_once() is True
    assert store.get_listing(_ACCOUNT, extra.submissions[0].listing_key).external_listing_id
    with pytest.raises(ConflictError):
        replacement.preview_replacement(
            _admin(), plan_id="plan-new", previous_listing_keys=(old_key,),
        )


class _MultiAdapter(AdapterHarness):
    def __init__(self) -> None:
        super().__init__()
        self.publish_count = 0

    def publish(self, account, listing, payload):
        self.publish_count += 1
        self.calls.append(("publish", account.channel_account_key, listing.listing_key, payload))
        return ListingPublishResult(
            external_listing_id=f"EXT-{self.publish_count}",
            external_variant_ids={member.member_key: f"EV-{self.publish_count}"
                                  for member in listing.members},
            platform_status="active",
        )

    def delete_forbidden_listing(self, account, listing, payload):
        self.calls.append(("delete", account.channel_account_key, listing.listing_key, payload))
        return ListingUpdateResult(
            external_listing_id=listing.external_listing_id or "",
            platform_status="deleted",
        )

    def read_listing_deletion(self, account, listing):
        self.calls.append(("read-delete", account.channel_account_key, listing.listing_key, None))
        return ListingUpdateResult(
            external_listing_id=listing.external_listing_id or "",
            platform_status="deleted",
        )


def _prepare_two_sku_fixture(tmp_path):
    db, store = build_env(
        str(tmp_path / "replacement-two.db"), on_hand={_SKU: 20, _SKU2: 20}
    )
    commands = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    members = (make_member(_SKU, price=10990, quantity=5),
               make_member(_SKU2, price=10990, quantity=5))
    old = per_sku_confirm_scenario(
        store, commands, plan_id="plan-old-two", members=members,
        docs={_SKU: {"title": "Original A", "price_clp": 10990, "quantity": 5},
              _SKU2: {"title": "Original B", "price_clp": 10990, "quantity": 5}},
    )
    worker_bundle = make_worker(db, store)
    adapter = _MultiAdapter()
    worker_bundle.worker._adapters[ch.Channel.MERCADO_LIBRE] = adapter
    assert worker_bundle.worker.run_once() is True
    assert worker_bundle.worker.run_once() is True
    old_keys = tuple(row.listing_key for row in old.submissions)
    old_listings = tuple(store.get_listing(_ACCOUNT, key) for key in old_keys)
    assert all(row is not None and row.external_listing_id for row in old_listings)

    commands.create_plan_draft(
        ctx_writer(), plan_id="plan-new-two", channel_account_key=_ACCOUNT,
        product_key="pkey-1", source_revision_id="rev-1",
        listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU, members=members,
        content=make_content(title="Replacement"), adapter_version="mercado.adapter.v1",
        rules_version="rules.v3", schema_version="mercado.publish.v1",
        hero_version_refs=("hero-v2",), created_at=t(50),
    )
    audit = SQLiteAuditEventRepository(db)
    replacement = ChannelReplacementService(
        store=store, write_gate=AllowWriteGate(), audit_repository=audit,
        authorized_targets=tuple((_ACCOUNT, row.external_listing_id) for row in old_listings),
    )
    preview = replacement.preview_replacement(
        _admin(), plan_id="plan-new-two", previous_listing_keys=old_keys,
    )
    worker_bundle.worker._clock = lambda: dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=1)
    return db, store, commands, worker_bundle.worker, adapter, audit, replacement, preview, old_keys


def test_two_sku_prepare_rolls_back_both_targets_when_second_job_insert_fails(
    tmp_path, monkeypatch
) -> None:
    (_db, store, _commands, _worker, _adapter, audit, replacement,
     preview, old_keys) = _prepare_two_sku_fixture(tmp_path)
    before_events = audit.list(limit=20)
    real_insert_job = channel_repository._insert_job_row
    calls = 0

    def fail_second_job(conn, job):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("injected second job insert failure")
        return real_insert_job(conn, job)

    monkeypatch.setattr(channel_repository, "_insert_job_row", fail_second_job)
    with pytest.raises(RuntimeError, match="second job insert failure"):
        replacement.prepare_replacement(
            _admin(), plan_id="plan-new-two", previous_listing_keys=old_keys,
            expected_fingerprint=preview["fingerprint"], reason="replace two forbidden listings",
        )
    assert all(len(store.list_submissions_for_listing(_ACCOUNT, key)) == 1 for key in old_keys)
    assert audit.list(limit=20) == before_events


def test_prepare_replay_after_first_delete_returns_the_original_two_jobs(tmp_path) -> None:
    (_db, store, _commands, worker, _adapter, audit, replacement,
     preview, old_keys) = _prepare_two_sku_fixture(tmp_path)
    original = replacement.prepare_replacement(
        _admin(), plan_id="plan-new-two", previous_listing_keys=old_keys,
        expected_fingerprint=preview["fingerprint"], reason="replace two forbidden listings",
    )
    assert len(original["jobs"]) == 2
    assert worker.run_once() is True
    after_one = replacement.prepare_replacement(
        _admin(), plan_id="plan-new-two", previous_listing_keys=old_keys,
        expected_fingerprint=preview["fingerprint"], reason="replace two forbidden listings",
    )
    assert [row["submission_id"] for row in after_one["submissions"]] == [
        row["submission_id"] for row in original["submissions"]
    ]
    assert [row["job_id"] for row in after_one["jobs"]] == [
        row["job_id"] for row in original["jobs"]
    ]
    assert len(after_one["jobs"]) == 2
    assert sorted(row["status"] for row in after_one["submissions"]) == [
        ch.SubmissionStatus.QUEUED.value, ch.SubmissionStatus.SUCCEEDED.value,
    ]
    assert len(audit.list(limit=20)) == 2  # prepare + one confirmed deletion; replay adds neither


@pytest.mark.parametrize("changed", [True, False])
def test_direct_replacement_zero_release(tmp_path, changed):
    if not changed:
        with pytest.raises(ConflictError) as exc:
            _prepare_fixture(tmp_path, direct=True)
        assert exc.value.details["reason"] == "replacement_direct_binding_mismatch"
        return
    db, store, commands, bundle, audit, service, preview, key = _prepare_fixture(
        tmp_path, direct=True, changed=True)
    worker = bundle.worker
    adapter = _MultiAdapter()
    adapter.publish_count = 1
    worker._adapters[ch.Channel.MERCADO_LIBRE] = adapter
    worker._clock = lambda: dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=1)
    service.prepare_replacement(_admin(), plan_id="plan-new", previous_listing_keys=(key,),
                                expected_fingerprint=preview["fingerprint"], reason="wrong category")
    assert worker.run_once()
    assert store.get_listing(_ACCOUNT, key).lifecycle_status.value == "external_deleted"
    events = [e for e in audit.list(limit=20) if e.action == "channel.replacement.delete.confirm"]
    assert len(events) == 1 and events[0].change_summary["released_units"] == 0

    future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=2)
    commands.update_plan_draft(ctx_writer(), plan_id="plan-new", validation=green_validation(), at=future)
    result = commands.confirm_plan(
        ctx_writer(), plan_id="plan-new", at=future + dt.timedelta(seconds=10),
        payloads=ch.ComposedPlanPayloads.per_sku([(_SKU, {"title":"Replacement","price_clp":10990,"quantity":5})]))
    worker._clock = lambda: future + dt.timedelta(minutes=1)
    assert worker.run_once()
    link = store.get_listing(_ACCOUNT, result.submissions[0].listing_key)
    assert link.external_listing_id == "EXT-2" and link.supersedes_listing_key == key
