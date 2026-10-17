"""Admin-confirmed, one-shot publish recovery; all state uses isolated SQLite fixtures."""
from __future__ import annotations

import sqlite3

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
    _MonotonicClock, build_env, confirm_scenario, occupancy, t,
)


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


def _service(store, gate):
    return ManualPublishRetryService(store=store, write_gate=gate)


def _confirm(service, source, *, context=None, key="manual-retry-1"):
    preview = service.preview(_admin(key), source.submission_id)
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
    assert recovered.status is ch.SubmissionStatus.SUCCEEDED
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

