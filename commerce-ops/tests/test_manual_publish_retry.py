"""Admin-confirmed, one-shot publish recovery; all state uses isolated SQLite fixtures."""
from __future__ import annotations

import sqlite3
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.application.channel.manual_publish_retry import ManualPublishRetryService
from commerce_ops.application.channel.services import ChannelCommandService
from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.channel.errors import ChannelFailureKind
from commerce_ops.application.contracts.errors import (
    ConfigurationError, ConflictError, InvalidArgumentError, InvalidStateError,
    PermissionDeniedError,
)
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite import SQLiteChannelStore
from commerce_ops.worker import ChannelWorker
from test_channel_store_sqlite import (
    _ACCOUNT, _SKU, AdapterHarness, AllowWriteGate, SqliteAvailabilityPort,
    _MonotonicClock, build_env, confirm_scenario, green_validation, make_attempt,
    make_content, make_member, occupancy, t,
)

_PARIS_ACCOUNT = "paris-manual-retry-test"


@pytest.fixture(autouse=True)
def _isolated_roots(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(tmp_path / "secrets"))


class TransactionalGate(AllowWriteGate):
    def require_write_allowed_in_transaction(self, context, operation, conn):
        assert operation == "channel.publish"


class DescriptionAdapter(AdapterHarness):
    supports_description = True

    def write_description(self, account, listing, payload):
        raise AssertionError("description is queued separately")

    def read_description(self, account, listing):
        raise AssertionError("description is queued separately")


class ExplicitNoSideEffectFailure(RuntimeError):
    kind = ChannelFailureKind.LISTING
    code = "rejected"
    message = "request rejected"
    no_remote_side_effect = True


def _admin(key="manual-retry-1"):
    return ExecutionContext(actor="admin:test", source=Source.CLI,
                            capabilities=capabilities_for_role(Role.ADMIN), idempotency_key=key)


def _prepare_unknown(db_path):
    db, store = build_env(db_path, on_hand={_SKU: 20})
    gate = TransactionalGate()
    commands = ChannelCommandService(store=store, write_gate=gate)
    original = confirm_scenario(store, commands, plan_id="plan-manual-retry")
    first_adapter = AdapterHarness(on_publish=TimeoutError("synthetic lost response"))
    first_worker = ChannelWorker(
        store=store, adapters={ch.Channel.MERCADO_LIBRE: first_adapter},
        availability=SqliteAvailabilityPort(db), write_gate=gate,
        clock=_MonotonicClock(1000),
    )
    assert first_worker.run_once() is True
    source = store.get_submission(original.submissions[0].submission_id)
    assert source.status is ch.SubmissionStatus.UNKNOWN
    return db, store, gate, source


def _prepare_needs_review(db_path):
    db, store, gate, unknown = _prepare_unknown(db_path)
    commands = ChannelCommandService(store=store, write_gate=gate)
    viewer = ExecutionContext(actor="viewer:test", source=Source.WEB,
                              capabilities=capabilities_for_role(Role.VIEWER))
    commands.reconcile_submission(viewer, submission_id=unknown.submission_id, at=t(210))
    reconcile_adapter = AdapterHarness(on_status=TimeoutError("synthetic read uncertainty"))
    worker = ChannelWorker(
        store=store, adapters={ch.Channel.MERCADO_LIBRE: reconcile_adapter},
        availability=SqliteAvailabilityPort(db), write_gate=gate,
        clock=_MonotonicClock(2200),
    )
    assert worker.run_once() is True
    source = store.get_submission(unknown.submission_id)
    assert source.status is ch.SubmissionStatus.NEEDS_REVIEW
    assert len(source.attempts) == 2
    return db, store, gate, source


def _prepare_paris_source(db_path, *, needs_review=False, no_remote_side_effect=False,
                          schema="paris.publish.v2", external_listing_id=None, variant_key=None):
    """Create a fully synthetic Paris listing and an ambiguous frozen SEND."""
    db, store = build_env(db_path, on_hand={_SKU: 20})
    gate = TransactionalGate()
    store.save_account(ch.ChannelAccount(
        channel=ch.Channel.PARIS,
        channel_account_key=_PARIS_ACCOUNT,
        display_name="Synthetic Paris account",
        credential_ref="synthetic-paris-reference",
        status=ch.ChannelAccountStatus.ENABLED,
        config_profile={},
        created_at=t(1),
    ))
    payload = ch.freeze_payload(
        {"product": {"sellerSku": "PCS-64hash"},
         "variants": [{"sellerSku": "GNR-0004-xxx-OS"}]},
        payload_schema_version=schema, frozen_at=t(4),
    )
    plan = ch.ListingPlan(
        plan_id="paris-manual-retry-plan",
        channel=ch.Channel.PARIS,
        channel_account_key=_PARIS_ACCOUNT,
        product_key="pkey-1",
        source_revision_id="rev-1",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(replace(make_member(), seller_sku="GNR-0004-xxx-OS", variant_key=variant_key or f"var-{_SKU}"),),
        content=make_content(),
        account_config_snapshot={},
        adapter_version="paris.adapter.v2",
        rules_version="paris.rules.v1",
        schema_version=schema,
        created_by="admin:test",
        created_at=t(2),
        hero_version_refs=("synthetic-hero-v1",),
        validation=green_validation(),
    )
    store.save_plan(plan)
    plan = plan.confirm(payload, by="admin:test", at=t(5))
    store.save_plan(plan, expected_status=ch.ListingPlanStatus.DRAFT)
    ChannelCommandService(store=store, write_gate=gate).set_channel_price(
        ExecutionContext(
            actor="admin:test", source=Source.CLI,
            capabilities=capabilities_for_role(Role.ADMIN),
            idempotency_key="paris-manual-retry-price",
        ),
        channel_account_key=_PARIS_ACCOUNT,
        internal_sku=_SKU,
        amount=10990,
        occurred_at=t(6),
    )
    listing = ch.ChannelListing(
        listing_key="paris-manual-retry-listing",
        channel=ch.Channel.PARIS,
        channel_account_key=_PARIS_ACCOUNT,
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(ch.ListingMember(
            member_key="paris-manual-retry-member",
            product_key="pkey-1",
            variant_key=variant_key or f"var-{_SKU}",
            internal_sku=_SKU,
            seller_sku="GNR-0004-xxx-OS",
        ),),
        product_key="pkey-1",
        source_revision_id="rev-1",
        created_from_plan_id=plan.plan_id,
        created_by="admin:test",
        created_at=t(2),
    )
    store.save_listing(listing)
    if external_listing_id is not None:
        store.save_listing(replace(listing, external_listing_id=external_listing_id))

    source_id = "paris-source-manual-retry"
    draft = ch.Submission(
        submission_id=source_id,
        channel=ch.Channel.PARIS,
        channel_account_key=_PARIS_ACCOUNT,
        operation=ch.SubmissionOperation.PUBLISH,
        listing_key=listing.listing_key,
        payload=payload,
        created_by="admin:test",
        created_at=t(3),
        plan_id=plan.plan_id,
        source_revision_id=plan.source_revision_id,
    )
    queued = draft.queue(at=t(5))
    store.save_submission(queued)
    sending = queued.send_started(at=t(6))
    store.save_submission(sending, expected_status=ch.SubmissionStatus.QUEUED)
    if needs_review:
        send_attempt = make_attempt(
            sending, ch.AttemptKind.SEND, ch.AttemptOutcome.UNKNOWN,
            sec=7, uncertain=ch.UncertainReason.RESPONSE_LOST,
        )
        unknown = sending.mark_unknown(send_attempt)
        store.save_submission(unknown, expected_status=ch.SubmissionStatus.SENDING)
        reconciling = unknown.reconcile_start(at=t(8))
        store.save_submission(reconciling, expected_status=ch.SubmissionStatus.UNKNOWN)
        reconcile_attempt = make_attempt(
            reconciling, ch.AttemptKind.RECONCILE, ch.AttemptOutcome.UNKNOWN,
            sec=9, uncertain=ch.UncertainReason.RECONCILE_UNRESOLVED,
        )
        reconcile_attempt = replace(
            reconcile_attempt, attempt_id=f"{source_id}.att.2", sequence=2,
        )
        source = reconciling.needs_review(
            reason="Synthetic read-only lookup did not resolve the listing",
            attempt=reconcile_attempt,
        )
        store.save_submission(source, expected_status=ch.SubmissionStatus.RECONCILING)
    else:
        send_attempt = make_attempt(
            sending, ch.AttemptKind.SEND, ch.AttemptOutcome.FAILED, sec=7,
            error=ch.ChannelError(
                kind=ChannelFailureKind.LISTING,
                code="http_400",
                message="HTTP 400",
                no_remote_side_effect=no_remote_side_effect,
                occurred_at=t(7),
            ),
        )
        source = sending.fail(send_attempt)
        store.save_submission(source, expected_status=ch.SubmissionStatus.SENDING)
    source = store.get_submission(source_id)
    assert source.payload.payload_schema_version == schema
    assert source.channel is ch.Channel.PARIS
    assert source.status is (ch.SubmissionStatus.NEEDS_REVIEW if needs_review
                             else ch.SubmissionStatus.FAILED)
    assert source.attempts[0].kind is ch.AttemptKind.SEND
    assert (source.attempts[0].outcome is ch.AttemptOutcome.UNKNOWN if needs_review
            else source.attempts[0].error.no_remote_side_effect is no_remote_side_effect)
    return db, store, gate, source


def _service(store, gate):
    return ManualPublishRetryService(store=store, write_gate=gate)


def _confirm(service, source, *, context=None, key="manual-retry-1"):
    preview = service.preview(_admin(key), source.submission_id)
    return _confirm_snapshot(service, source, preview, context=context, key=key)


def _confirm_snapshot(service, source, preview, *, context=None, key="manual-retry-1"):
    return service.confirm(
        context or _admin(key), source.submission_id,
        expected_source_fingerprint=preview["source_fingerprint"],
        expected_payload_sha256=preview["payload_sha256"],
        expected_status=preview["status"], manual_not_found=True,
        duplicate_risk_acknowledged=True,
        reason="Seller backend checked; no matching item found; duplicate risk accepted.",
        at=t(200),
    )


def test_needs_review_source_requires_admin_attestations_and_keeps_original_occupancy(tmp_path):
    db_path = str(tmp_path / "retry.sqlite")
    _db, _store, _gate, unknown = _prepare_unknown(db_path)
    service = _service(_store, _gate)
    with pytest.raises(InvalidStateError):
        service.preview(_admin(), unknown.submission_id)
    db, store, gate, source = _prepare_needs_review(str(tmp_path / "retry-needs-review.sqlite"))
    service = _service(store, gate)
    preview = service.preview(_admin(), source.submission_id)
    assert preview["payload_sha256"] == source.payload.payload_sha256
    assert preview["external_listing_id"] is None
    assert preview["manual_not_found_required"] is True

    with pytest.raises(PermissionDeniedError):
        service.preview(ExecutionContext(actor="alice", source=Source.WEB,
                                        capabilities=capabilities_for_role(Role.ADMIN)), source.submission_id)
    with pytest.raises(InvalidArgumentError):
        service.confirm(
            _admin(), source.submission_id,
            expected_source_fingerprint=preview["source_fingerprint"],
            expected_payload_sha256=preview["payload_sha256"], expected_status=preview["status"],
            manual_not_found=True, duplicate_risk_acknowledged=False,
            reason="risk declined",
        )

    result = service.confirm(
        _admin(), source.submission_id,
        expected_source_fingerprint=preview["source_fingerprint"],
        expected_payload_sha256=preview["payload_sha256"], expected_status=preview["status"],
        manual_not_found=True, duplicate_risk_acknowledged=True,
        reason="Seller backend checked; no matching item found; duplicate risk accepted.", at=t(200),
    )
    new = store.get_submission(result["submission"]["submission_id"])
    assert result["replayed"] is False
    assert new.payload.payload_bytes == source.payload.payload_bytes
    assert new.resubmits_submission_id == source.submission_id
    assert store.get_submission(source.submission_id) == source
    assert occupancy(str(tmp_path / "retry-needs-review.sqlite")) == (0, 5)
    assert len(SQLiteAuditEventRepository(db).list(limit=10)) == 1


def test_confirm_is_one_shot_idempotent_and_normal_worker_keeps_both_exposures(tmp_path):
    db_path = str(tmp_path / "retry-worker.sqlite")
    db, store, gate, source = _prepare_needs_review(db_path)
    service = _service(store, gate)
    result = _confirm(service, source)
    new_id = result["submission"]["submission_id"]
    assert result["replayed"] is False
    assert store.get_submission(source.submission_id) == source

    replay = _confirm(service, source)
    assert replay["submission"]["submission_id"] == new_id
    assert replay["replayed"] is True
    with pytest.raises(ConflictError):
        _confirm(service, source, key="different-key")

    adapter = DescriptionAdapter()
    worker = ChannelWorker(
        store=store, adapters={ch.Channel.MERCADO_LIBRE: adapter},
        availability=SqliteAvailabilityPort(db), write_gate=gate,
        clock=_MonotonicClock(3000),
    )
    assert worker.run_once() is True
    recovered = store.get_submission(new_id)
    assert recovered.status is ch.SubmissionStatus.SUCCEEDED, (
        f"status={recovered.status}, blocked_reason={recovered.blocked_reason}, "
        f"jobs={store.list_jobs_for_submission(retry_id)}"
    )
    assert recovered.payload.payload_bytes == source.payload.payload_bytes
    assert store.get_submission(source.submission_id) == source
    assert occupancy(db_path) == (5, 5)
    assert store.get_listing(_ACCOUNT, source.listing_key).external_listing_id == "EXT-1"
    assert len([call for call in adapter.calls if call[0] == "publish"]) == 1
    # Existing Worker owns description backfill; when present it remains a separate step.
    descriptions = [submission for submission in store.list_submissions_for_listing(_ACCOUNT, source.listing_key)
                    if submission.payload.payload_schema_version == ch.DESCRIPTION_PAYLOAD_SCHEMA_VERSION]
    assert len(descriptions) == 1
    description_jobs = store.list_jobs_for_submission(descriptions[0].submission_id)
    assert len(description_jobs) == 1 and description_jobs[0].status is ch.JobStatus.PENDING


def test_confirm_rejects_stale_preview_and_preserves_definitive_failed_gate(tmp_path):
    db_path = str(tmp_path / "retry-stale.sqlite")
    _db, store, gate, source = _prepare_needs_review(db_path)
    service = _service(store, gate)
    preview = service.preview(_admin(), source.submission_id)
    with pytest.raises(ConflictError):
        service.confirm(
            _admin(), source.submission_id,
            expected_source_fingerprint="0" * 64,
            expected_payload_sha256=preview["payload_sha256"], expected_status=preview["status"],
            manual_not_found=True, duplicate_risk_acknowledged=True,
            reason="operator accepted risk", at=t(220),
        )

    # A separately executed, explicitly side-effect-free failed SEND is not eligible.
    failed_db, failed_store = build_env(str(tmp_path / "definitive.sqlite"), on_hand={_SKU: 20})
    failed_gate = TransactionalGate()
    commands = ChannelCommandService(store=failed_store, write_gate=failed_gate)
    original = confirm_scenario(failed_store, commands, plan_id="plan-definitive-failure")
    rejected = AdapterHarness(on_publish=ExplicitNoSideEffectFailure("synthetic rejection"))
    failed_worker = ChannelWorker(
        store=failed_store, adapters={ch.Channel.MERCADO_LIBRE: rejected},
        availability=SqliteAvailabilityPort(failed_db), write_gate=failed_gate,
        clock=_MonotonicClock(5000),
    )
    assert failed_worker.run_once() is True
    failed = failed_store.get_submission(original.submissions[0].submission_id)
    assert failed.status is ch.SubmissionStatus.FAILED
    assert failed.attempts[-1].error.no_remote_side_effect is True
    failed_service = _service(failed_store, failed_gate)
    with pytest.raises(InvalidStateError):
        failed_service.preview(_admin(), failed.submission_id)


def test_needs_review_with_original_send_evidence_can_be_manually_retried(tmp_path):
    db_path = str(tmp_path / "retry-needs-review-again.sqlite")
    db, store, gate, needs_review = _prepare_needs_review(db_path)
    source = store.get_submission(needs_review.submission_id)
    assert needs_review.status is ch.SubmissionStatus.NEEDS_REVIEW
    assert len(needs_review.attempts) == 2
    assert needs_review.attempts[0].kind is ch.AttemptKind.SEND
    assert needs_review.attempts[1].kind is ch.AttemptKind.RECONCILE

    result = _confirm(_service(store, gate), needs_review, key="review-retry")
    retried = store.get_submission(result["submission"]["submission_id"])
    assert retried.payload.payload_bytes == needs_review.payload.payload_bytes
    assert retried.resubmits_submission_id == needs_review.submission_id
    assert store.get_submission(needs_review.submission_id) == needs_review


def test_audit_failure_rolls_back_retry_claim_and_job(tmp_path, monkeypatch):
    db_path = str(tmp_path / "retry-audit-rollback.sqlite")
    db, store, gate, source = _prepare_needs_review(db_path)
    service = _service(store, gate)
    preview = service.preview(_admin(), source.submission_id)

    def fail_append(self, conn, event):
        raise sqlite3.IntegrityError("synthetic audit write failure")

    monkeypatch.setattr(SQLiteAuditEventRepository, "append_locked", fail_append)
    with pytest.raises(ConfigurationError):
        service.confirm(
            _admin(), source.submission_id,
            expected_source_fingerprint=preview["source_fingerprint"],
            expected_payload_sha256=preview["payload_sha256"], expected_status=preview["status"],
            manual_not_found=True, duplicate_risk_acknowledged=True,
            reason="operator checked seller backend and accepted duplicate risk", at=t(250),
        )
    assert store.get_submission(source.submission_id) == source
    assert len(store.list_submissions_for_listing(_ACCOUNT, source.listing_key)) == 1
    assert store.list_jobs_for_submission(source.submission_id)[0].status is ch.JobStatus.UNKNOWN
    assert SQLiteAuditEventRepository(db).list(limit=10) == []


@pytest.mark.parametrize("needs_review", [False, True])
def test_paris_ambiguous_v2_source_is_one_shot_and_worker_publishes_exact_payload_once(
    tmp_path, needs_review,
):
    db_path = str(tmp_path / f"paris-retry-{needs_review}.sqlite")
    db, store, gate, source = _prepare_paris_source(
        db_path, needs_review=needs_review,
    )
    service = _service(store, gate)
    result = _confirm(service, source, key=f"paris-retry-{needs_review}")
    retry_id = result["submission"]["submission_id"]
    retry = store.get_submission(retry_id)
    assert retry.payload.payload_bytes == source.payload.payload_bytes
    assert retry.resubmits_submission_id == source.submission_id
    assert store.get_submission(source.submission_id) == source
    assert len(store.list_jobs_for_submission(retry_id)) == 1
    assert len(SQLiteAuditEventRepository(db).list(limit=10)) == 1

    replay = _confirm(service, source, key=f"paris-retry-{needs_review}")
    assert replay["submission"]["submission_id"] == retry_id
    assert replay["replayed"] is True
    with pytest.raises(ConflictError):
        _confirm(service, source, key=f"paris-retry-other-{needs_review}")

    adapter = AdapterHarness()
    worker = ChannelWorker(
        store=store, adapters={ch.Channel.PARIS: adapter},
        availability=SqliteAvailabilityPort(db), write_gate=gate,
        clock=_MonotonicClock(3000),
    )
    assert worker.run_once() is True
    assert worker.run_once() is False
    recovered = store.get_submission(retry_id)
    assert recovered.status is ch.SubmissionStatus.SUCCEEDED, (
        f"status={recovered.status}, blocked_reason={recovered.blocked_reason}, "
        f"jobs={store.list_jobs_for_submission(retry_id)}"
    )
    assert recovered.payload.payload_bytes == source.payload.payload_bytes
    assert store.get_submission(source.submission_id) == source
    publish_calls = [call for call in adapter.calls if call[0] == "publish"]
    assert len(publish_calls) == 1
    assert publish_calls[0][3].payload_bytes == source.payload.payload_bytes


@pytest.mark.parametrize(
    ("needs_review", "no_remote_side_effect", "schema"),
    [(False, True, "paris.publish.v2"),
     (False, False, "paris.publish.v1")],
)
def test_paris_retry_rejects_definitive_failure_and_other_schema(
    tmp_path, needs_review, no_remote_side_effect, schema,
):
    _db, store, gate, source = _prepare_paris_source(
        str(tmp_path / f"paris-reject-{schema}-{no_remote_side_effect}.sqlite"),
        needs_review=needs_review,
        no_remote_side_effect=no_remote_side_effect,
        schema=schema,
    )
    with pytest.raises(InvalidStateError):
        _service(store, gate).preview(_admin(), source.submission_id)


def test_paris_retry_rejects_existing_external_binding(tmp_path):
    _db, store, gate, source = _prepare_paris_source(
        str(tmp_path / "paris-bound.sqlite"), external_listing_id="REMOTE-ITEM-1",
    )
    with pytest.raises(InvalidStateError):
        _service(store, gate).preview(_admin(), source.submission_id)


def test_paris_retry_rechecks_active_and_competing_work_after_preview(tmp_path):
    db_path = str(tmp_path / "paris-active.sqlite")
    _db, store, gate, source = _prepare_paris_source(db_path)
    service = _service(store, gate)
    preview = service.preview(_admin("paris-active"), source.submission_id)
    store.create_job(ch.Job(
        job_id="paris-source-active-job",
        job_type="channel.publish",
        submission_id=source.submission_id,
        created_by="admin:test",
        created_at=t(10),
    ))
    with pytest.raises(InvalidStateError):
        _confirm_snapshot(service, source, preview, key="paris-active")
    assert len(store.list_submissions_for_listing(_PARIS_ACCOUNT, source.listing_key)) == 1

    _db, store, gate, source = _prepare_paris_source(
        str(tmp_path / "paris-competing.sqlite"),
    )
    service = _service(store, gate)
    preview = service.preview(_admin("paris-competing"), source.submission_id)
    competing = ch.Submission(
        submission_id="paris-competing-submission",
        channel=ch.Channel.PARIS,
        channel_account_key=_PARIS_ACCOUNT,
        operation=ch.SubmissionOperation.PUBLISH,
        listing_key=source.listing_key,
        payload=source.payload,
        created_by="admin:test",
        created_at=t(10),
        plan_id=source.plan_id,
        source_revision_id=source.source_revision_id,
    ).queue(at=t(11))
    store.save_submission(competing)
    with pytest.raises(ConflictError) as exc:
        _confirm_snapshot(service, source, preview, key="paris-competing")
    assert exc.value.details["reason"] == "manual_publish_retry_listing_has_competing_submission"
    assert len(store.list_submissions_for_listing(_PARIS_ACCOUNT, source.listing_key)) == 2


def test_paris_retry_concurrent_different_keys_have_one_atomic_winner(tmp_path):
    db_path = str(tmp_path / "paris-concurrent.sqlite")
    db, store, gate, source = _prepare_paris_source(db_path)
    service = _service(store, gate)
    previews = [
        service.preview(_admin(key), source.submission_id)
        for key in ("paris-race-a", "paris-race-b")
    ]
    barrier = Barrier(2)

    def confirm(key, preview):
        barrier.wait()
        try:
            return _confirm_snapshot(service, source, preview, key=key)
        except ConflictError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda pair: confirm(*pair),
            zip(("paris-race-a", "paris-race-b"), previews),
        ))
    winners = [result for result in results if result is not None]
    assert len(winners) == 1
    assert len(store.list_submissions_for_listing(_PARIS_ACCOUNT, source.listing_key)) == 2
    retry_id = winners[0]["submission"]["submission_id"]
    assert len(store.list_jobs_for_submission(retry_id)) == 1
    assert len(SQLiteAuditEventRepository(db).list(limit=10)) == 1


def test_paris_retry_compare_and_swap_rejects_changed_source(tmp_path):
    _db, store, gate, source = _prepare_paris_source(
        str(tmp_path / "paris-cas.sqlite"),
    )
    service = _service(store, gate)
    preview = service.preview(_admin("paris-cas"), source.submission_id)
    changed = source.reconcile_start(at=t(10))
    store.save_submission(changed, expected_status=ch.SubmissionStatus.FAILED)
    with pytest.raises(ConflictError) as exc:
        _confirm_snapshot(service, source, preview, key="paris-cas")
    assert exc.value.details["reason"] == "source_changed_since_preview"
    assert len(store.list_submissions_for_listing(_PARIS_ACCOUNT, source.listing_key)) == 1


def test_paris_retry_write_gate_and_audit_failures_leave_no_partial_claim(tmp_path, monkeypatch):
    db, store, gate, source = _prepare_paris_source(
        str(tmp_path / "paris-rollback.sqlite"),
    )
    preview = _service(store, gate).preview(_admin("paris-rollback"), source.submission_id)

    class RejectingGate(TransactionalGate):
        def require_write_allowed_in_transaction(self, context, operation, conn):
            raise PermissionDeniedError("synthetic write gate rejection")

    with pytest.raises(PermissionDeniedError):
        _confirm_snapshot(
            _service(store, RejectingGate()), source, preview, key="paris-rollback",
        )
    assert len(store.list_submissions_for_listing(_PARIS_ACCOUNT, source.listing_key)) == 1
    assert SQLiteAuditEventRepository(db).list(limit=10) == []

    def fail_append(self, conn, event):
        raise sqlite3.IntegrityError("synthetic audit write failure")

    monkeypatch.setattr(SQLiteAuditEventRepository, "append_locked", fail_append)
    with pytest.raises(ConfigurationError):
        _confirm_snapshot(
            _service(store, gate), source, preview, key="paris-rollback",
        )
    assert store.get_submission(source.submission_id) == source
    assert len(store.list_submissions_for_listing(_PARIS_ACCOUNT, source.listing_key)) == 1
    assert SQLiteAuditEventRepository(db).list(limit=10) == []

