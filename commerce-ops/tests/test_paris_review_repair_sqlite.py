"""SQLite claim atomicity for a single Paris review repair."""
from __future__ import annotations

import json

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.application.channel.paris_review_repair import ParisReviewRepairService
from commerce_ops.application.channel.services import ChannelCommandService
from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import ConflictError
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite import SQLiteChannelStore, SQLiteDatabase
from commerce_ops.worker import ChannelWorker
from test_channel_store_sqlite import (
    _ACCOUNT, _SKU, AdapterHarness, SqliteAvailabilityPort, _MonotonicClock,
    make_account, make_member, make_content, per_sku_confirm_scenario,
    seed_graph, set_on_hand, t,
)


@pytest.fixture(autouse=True)
def _isolated_roots(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(tmp_path / "secrets"))


class Gate:
    def require_write_allowed(self, context, operation):
        return None

    def require_write_allowed_in_transaction(self, context, operation, conn):
        return None


class Gateway:
    def __init__(self):
        self.envelope = None

    def review_repair_snapshot(self, account, listing, source_payload):
        return {
            "fingerprint": "a" * 64,
            "document": {"id": listing.external_listing_id, "variants": [
                {"id": "EV-lst-plan-paris-review-sku-1", "medias": [
                    {"position": 1, "src": "https://cdn.example.test/one.jpg"}
                ]}
            ]},
            "approval": "rejected", "status": "DISABLED",
            "repair_supported": True,
            "frozen_document": {
                "repair": {"expected_remote_fingerprint": "a" * 64,
                           "pre_status": "DISABLED", "pre_approval": "rejected"},
                "document": {"product": {"id": listing.external_listing_id}, "variants": [
                    {"id": "EV-lst-plan-paris-review-sku-1", "medias": [
                        {"position": 1, "src": "https://cdn.example.test/one.jpg"}
                    ]}
                ]},
            },
        }


def _admin(key="review-repair-1"):
    return ExecutionContext(actor="admin:test", source=Source.CLI,
                            capabilities=capabilities_for_role(Role.ADMIN), idempotency_key=key)


def _prepare(tmp_path):
    db_path = str(tmp_path / "paris-review-repair.sqlite")
    seed_graph(db_path)
    db = SQLiteDatabase(db_path)
    set_on_hand(db, _SKU, 20, suffix="paris-review")
    store = SQLiteChannelStore(db)
    store.save_account(make_account(channel=ch.Channel.PARIS, key=_ACCOUNT))
    gate = Gate()
    commands = ChannelCommandService(store=store, write_gate=gate)
    source_result = per_sku_confirm_scenario(
        store, commands, plan_id="plan-paris-review", members=(make_member(_SKU, quantity=5),),
        docs={_SKU: {"title": "Synthetic", "price_clp": 10990, "quantity": 5, "publish": True}},
    )
    adapter = AdapterHarness()
    worker = ChannelWorker(
        store=store, adapters={ch.Channel.PARIS: adapter},
        availability=SqliteAvailabilityPort(db), write_gate=gate,
        clock=_MonotonicClock(1000),
    )
    assert worker.run_once() is True
    source = store.get_submission(source_result.submissions[0].submission_id)
    assert source.status is ch.SubmissionStatus.SUCCEEDED
    listing = store.get_listing(_ACCOUNT, source.listing_key)
    assert listing is not None and listing.external_listing_id == "EXT-1"
    gateway = Gateway()
    audit = SQLiteAuditEventRepository(db)
    repair = ParisReviewRepairService(store=store, gateway=gateway, write_gate=gate, audit_repository=audit)
    return db, store, repair, audit, source, listing


def _confirm(repair, source, key="review-repair-1"):
    return repair.confirm(_admin(key), publish_submission_id=source.submission_id,
                          expected_remote_fingerprint="a" * 64, reason="synthetic operator confirmation")


def test_repair_claim_persists_submission_job_and_audit_atomically(tmp_path):
    _db, store, repair, audit, source, listing = _prepare(tmp_path)
    result = _confirm(repair, source)
    submission = store.get_submission(result["submission"]["submission_id"])
    jobs = store.list_jobs_for_submission(submission.submission_id)
    assert result["replayed"] is False
    assert submission.resubmits_submission_id == source.submission_id
    assert submission.operation is ch.SubmissionOperation.UPDATE
    assert len(jobs) == 1 and jobs[0].status is ch.JobStatus.PENDING
    assert len(audit.list(limit=20)) == 1
    envelope = json.loads(submission.payload.payload_bytes)
    assert envelope["document"]["product"]["id"] == listing.external_listing_id
    assert envelope["repair"]["publish_submission_id"] == source.submission_id


def test_repair_claim_refuses_another_unsettled_listing_submission(tmp_path):
    _db, store, repair, audit, source, listing = _prepare(tmp_path)
    payload = ch.freeze_payload({"title": "conflicting update"}, payload_schema_version="paris.bff_patch.v1", frozen_at=t(20))
    other = ch.Submission(
        submission_id="sub-paris-conflict", channel=ch.Channel.PARIS,
        channel_account_key=_ACCOUNT, operation=ch.SubmissionOperation.UPDATE,
        listing_key=listing.listing_key, payload=payload, created_by="admin:test",
        created_at=t(20), plan_id=source.plan_id, source_revision_id=source.source_revision_id,
        idempotency_key="other-update",
    ).queue(at=t(20))
    store.save_submission(other)
    store.create_job(ch.Job(job_id="sub-paris-conflict.job.1", job_type="channel.update",
                            submission_id=other.submission_id, created_by="admin:test", created_at=t(20)))
    with pytest.raises(ConflictError) as error:
        _confirm(repair, source)
    assert error.value.details["reason"] == "paris_review_repair_listing_has_unsettled_submission"
    assert len(store.list_submissions_for_listing(_ACCOUNT, listing.listing_key)) == 2
    assert audit.list(limit=20) == []


def test_sqlite_review_claim_accepts_proven_completed_manual_publish_recovery(tmp_path):
    from test_manual_publish_retry import (
        _prepare_paris_source, _service as retry_service, _confirm as confirm_retry,
    )
    db, store, gate, ambiguous = _prepare_paris_source(
        str(tmp_path / 'manual-recovery-review.sqlite'), needs_review=True)
    recovered = confirm_retry(retry_service(store, gate), ambiguous, key='review-source-retry')
    recovery_id = recovered['submission']['submission_id']
    worker = ChannelWorker(store=store, adapters={ch.Channel.PARIS: AdapterHarness()},
        availability=SqliteAvailabilityPort(db), write_gate=gate, clock=_MonotonicClock(3000))
    assert worker.run_once() is True
    source = store.get_submission(recovery_id)
    assert source.status is ch.SubmissionStatus.SUCCEEDED
    from commerce_ops.application.channel.paris_derived_media import _source_submission
    assert _source_submission(store, recovery_id)[0] == source
    repair = ParisReviewRepairService(store=store, gateway=Gateway(), write_gate=gate,
        audit_repository=SQLiteAuditEventRepository(db))
    assert repair.preview(_admin('review-from-recovery'), publish_submission_id=recovery_id)['publish_submission_id'] == recovery_id
    result = repair.confirm(_admin('review-from-recovery'), publish_submission_id=recovery_id,
        expected_remote_fingerprint='a'*64, reason='synthetic operator confirmation')
    claim = store.get_submission(result['submission']['submission_id'])
    assert claim.resubmits_submission_id == recovery_id
    assert claim.status is ch.SubmissionStatus.QUEUED
