"""Application gates and preview shape for one-shot Paris review repair."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.attempts import AttemptKind, AttemptOutcome, SubmissionAttempt
from commerce_ops.application.channel.exchange import SanitizedExchange
from commerce_ops.application.channel.jobs import Job
from commerce_ops.application.channel.paris_review_repair import ParisReviewRepairService
from commerce_ops.application.channel.payload import FrozenPayload, canonical_json_bytes
from commerce_ops.application.channel.submissions import Submission, SubmissionOperation
from commerce_ops.application.channel.services import ChannelCommandService
from commerce_ops.application.channel.media_preparation import MediaRole
from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import InvalidStateError


T = datetime(2026, 10, 17, tzinfo=timezone.utc)
FINGERPRINT = "a" * 64


def _source():
    payload = FrozenPayload(
        canonical_json_bytes({"product": {"sellerSku": "seller-sku"}, "variants": [{"skuSeller": "sku"}]}),
        "paris.publish.v2", frozen_at=T,
    )
    draft = Submission(
        submission_id="source-publish", channel=Channel.PARIS,
        channel_account_key="paris-main", operation=SubmissionOperation.PUBLISH,
        listing_key="listing-1", payload=payload, created_by="admin", created_at=T,
        plan_id="plan-1", source_revision_id="revision-1", idempotency_key="source-idem",
    )
    sending = draft.queue(at=T).send_started(at=T)
    attempt = SubmissionAttempt(
        attempt_id="source-attempt-1", submission_id=draft.submission_id,
        sequence=1, kind=AttemptKind.SEND, outcome=AttemptOutcome.SUCCEEDED,
        started_at=T, finished_at=T, exchange=SanitizedExchange(request_headers={}, occurred_at=T),
    )
    return sending.succeed(attempt)


class Store:
    def __init__(self):
        self.source = _source()
        self.account = SimpleNamespace(channel=Channel.PARIS, channel_account_key="paris-main")
        self.listing = SimpleNamespace(
            channel=Channel.PARIS, channel_account_key="paris-main", listing_key="listing-1",
            external_listing_id="external-1", created_from_plan_id="plan-1",
        )
        job = Job(job_id="source-job", job_type="channel.publish", submission_id=self.source.submission_id,
                  created_by="admin", created_at=T)
        self.jobs = (job.start(at=T).succeed(at=T),)
        self.claimed = False
        self.created_submission = None
        self.created_job = None
        self.plan = SimpleNamespace(plan_id="plan-1", source_revision_id="revision-1", channel_account_key="paris-main")

    def get_submission(self, submission_id):
        if submission_id == self.source.submission_id:
            return self.source
        if self.created_submission is not None and submission_id == self.created_submission.submission_id:
            return self.created_submission
        return None

    def get_listing(self, account_key, listing_key):
        return self.listing

    def get_account(self, account_key):
        return self.account

    def get_plan(self, plan_id):
        return self.plan if plan_id == self.plan.plan_id else None

    def list_jobs_for_submission(self, submission_id):
        if submission_id == self.source.submission_id:
            return self.jobs
        return (self.created_job,) if self.created_job is not None and submission_id == self.created_job.submission_id else ()

    def list_submissions_for_listing(self, account_key, listing_key):
        return (self.created_submission,) if self.created_submission is not None else ()

    def create_paris_review_repair_step(self, submission, job, *args):
        self.claimed = True
        self.created_submission, self.created_job = submission, job
        return True


class Gateway:
    def __init__(self, *, repair_supported=False, approval="rejected"):
        self.repair_supported = repair_supported
        self.approval = approval
        self.calls = []

    def review_repair_snapshot(self, account, listing, source_payload):
        self.calls.append((account, listing, source_payload))
        return {
            "fingerprint": FINGERPRINT,
            "document": {"id": "external-1", "variants": [{"id": "variant-1", "medias": [{"position": 1, "src": "https://cdn.example.test/1.jpg"}]}]},
            "status": "DISABLED", "approval": self.approval, "rejection_reasons": ["AMR_medias_MIN_2"],
            "repair_supported": self.repair_supported,
            "bff_diagnostic": {"shape": {"publish": "dict"}},
            "frozen_document": ({
                "repair": {"expected_remote_fingerprint": FINGERPRINT,
                           "pre_status": "DISABLED", "pre_approval": "rejected"},
                "document": {"product": {"id": "external-1"}, "variants": [
                    {"id": "variant-1", "medias": [{"position": 1, "src": "https://cdn.example.test/1.jpg"}]}
                ]},
            } if self.repair_supported else None),
        }


class AllowWriteGate:
    def require_write_allowed(self, context, operation):
        return None


def _context(*, idem=None):
    return ExecutionContext(actor="synthetic-admin", source=Source.CLI,
                            capabilities=capabilities_for_role(Role.ADMIN), idempotency_key=idem)


def test_preview_uses_only_bound_successful_source_and_returns_safe_facts():
    store, gateway = Store(), Gateway()
    service = ParisReviewRepairService(store=store, gateway=gateway, write_gate=AllowWriteGate(), audit_repository=object())
    result = service.preview(_context(), publish_submission_id="source-publish")
    assert result["remote_fingerprint"] == FINGERPRINT
    assert result["external_listing_id"] == "external-1"
    assert result["approval"] == "rejected"
    assert result["variant_count"] == 1 and result["media_count"] == 1
    assert result["repair_supported"] is False
    assert gateway.calls[0][2] is store.source.payload


def test_preview_accepts_only_a_proven_completed_manual_publish_recovery():
    from dataclasses import replace
    from commerce_ops.application.channel.attempts import AttemptOutcome, UncertainReason
    from commerce_ops.application.channel.manual_publish_retry import ManualPublishRetryService
    store, gateway = Store(), Gateway()
    parent = replace(store.source, status=__import__('commerce_ops.application.channel.submissions', fromlist=['SubmissionStatus']).SubmissionStatus.NEEDS_REVIEW,
        needs_review_reason='synthetic ambiguous publish',
        attempts=(replace(store.source.attempts[-1], outcome=AttemptOutcome.UNKNOWN,
                          uncertain_reason=UncertainReason.RESPONSE_PARSE_FAILED),))
    retry_key = 'approved-retry-key'
    retry_id = ManualPublishRetryService._retry_id(parent.submission_id, store.source.created_by, retry_key)
    child = replace(store.source,
        submission_id=retry_id,
        attempts=tuple(replace(a, submission_id=retry_id) for a in store.source.attempts),
        resubmits_submission_id=parent.submission_id, idempotency_key=retry_key)
    store.source, store.parent = child, parent
    get_submission = store.get_submission
    store.get_submission = lambda sid: parent if sid == parent.submission_id else get_submission(sid)
    service = ParisReviewRepairService(store=store, gateway=gateway, write_gate=AllowWriteGate(), audit_repository=object())
    assert service.preview(_context(), publish_submission_id=child.submission_id)['publish_submission_id'] == child.submission_id
    forged = replace(child, submission_id='forged-retry', idempotency_key='forged',
                     attempts=tuple(replace(a, submission_id='forged-retry') for a in child.attempts))
    store.source = forged
    with pytest.raises(InvalidStateError) as error:
        service.preview(_context(), publish_submission_id=forged.submission_id)
    assert 'completed manual publish recovery binding is invalid' in str(error.value)




def test_confirm_fails_closed_until_bff_full_context_is_verified():
    store, gateway = Store(), Gateway(repair_supported=False)
    service = ParisReviewRepairService(store=store, gateway=gateway, write_gate=AllowWriteGate(), audit_repository=object())
    with pytest.raises(InvalidStateError) as error:
        service.confirm(_context(idem="repair-idem"), publish_submission_id="source-publish",
                        expected_remote_fingerprint=FINGERPRINT, reason="user approved")
    assert error.value.details["reason"] == "bff_shape_unverified"
    assert store.claimed is False


def test_confirm_refuses_listing_that_is_no_longer_rejected():
    store, gateway = Store(), Gateway(approval="pending")
    service = ParisReviewRepairService(store=store, gateway=gateway, write_gate=AllowWriteGate(), audit_repository=object())
    with pytest.raises(InvalidStateError) as error:
        service.confirm(_context(idem="repair-idem"), publish_submission_id="source-publish",
                        expected_remote_fingerprint=FINGERPRINT, reason="user approved")
    assert error.value.details["reason"] == "listing_not_rejected"
    assert store.claimed is False


def test_confirm_freezes_remote_bound_repair_once_and_links_source_id():
    store, gateway = Store(), Gateway(repair_supported=True)
    service = ParisReviewRepairService(store=store, gateway=gateway, write_gate=AllowWriteGate(), audit_repository=object())
    result = service.confirm(_context(idem="repair-idem"), publish_submission_id="source-publish",
                             expected_remote_fingerprint=FINGERPRINT, reason="operator confirmed")
    stored = store.created_submission
    assert result["replayed"] is False
    assert stored.resubmits_submission_id == "source-publish"
    assert stored.payload.payload_schema_version == "paris.review_resubmit.v1"
    frozen = json.loads(stored.payload.payload_bytes)
    assert frozen["repair"]["publish_submission_id"] == "source-publish"
    assert frozen["repair"]["expected_remote_fingerprint"] == FINGERPRINT
    assert frozen["document"]["variants"][0]["medias"][0]["position"] == 1


def test_generic_resubmit_cannot_repeat_one_shot_repair():
    store = Store()
    store.source = Submission(
        submission_id="repair-source", channel=Channel.PARIS,
        channel_account_key="paris-main", operation=SubmissionOperation.UPDATE,
        listing_key="listing-1", payload=FrozenPayload(
            canonical_json_bytes({"repair": {}, "document": {"product": {"id": "external-1"}, "variants": []}}),
            "paris.review_resubmit.v1", frozen_at=T,
        ), created_by="admin", created_at=T, plan_id="plan-1",
        source_revision_id="revision-1", idempotency_key="repair-idem",
        resubmits_submission_id="source-publish",
    ).queue(at=T)
    service = object.__new__(ChannelCommandService)
    service._store = store
    service._write_gate = AllowWriteGate()
    with pytest.raises(InvalidStateError) as error:
        service.resubmit_submission(_context(idem="generic-resubmit"), submission_id="repair-source", at=T)
    assert error.value.details["reason"] == "paris_review_repair_requires_admin_workflow"


def test_refresh_media_freezes_only_bound_original_revision_assets():
    store, gateway = Store(), Gateway(repair_supported=True)
    store.listing.members = (SimpleNamespace(
        internal_sku="source-sku", external_variant_id="variant-1",
    ),)
    resolver = SimpleNamespace(resolve_media_selection=lambda plan: SimpleNamespace(
        plan_id="plan-1", source_revision_id="revision-1", channel_account_key="paris-main",
        assets=(
            SimpleNamespace(internal_sku="source-sku", media_id="a" * 64, sha256="a" * 64, role=MediaRole.HERO, ordinal=1),
            SimpleNamespace(internal_sku="source-sku", media_id="b" * 64, sha256="b" * 64, role=MediaRole.DETAIL, ordinal=2),
            SimpleNamespace(internal_sku="other-sku", media_id="c" * 64, sha256="c" * 64, role=MediaRole.HERO),
        ),
    ))
    service = ParisReviewRepairService(store=store, gateway=gateway, write_gate=AllowWriteGate(),
                                       audit_repository=object(), media_selection_resolver=resolver)
    preview = service.preview(_context(), publish_submission_id="source-publish", refresh_media=True)
    assert preview["refresh_media"] is True and preview["source_media_count"] == 2
    service.confirm(_context(idem="refresh-idem"), publish_submission_id="source-publish",
                    expected_remote_fingerprint=FINGERPRINT, reason="refresh original media",
                    refresh_media=True)
    frozen = json.loads(store.created_submission.payload.payload_bytes)
    assert frozen["repair"]["refresh_media"] is True
    assert frozen["repair"]["source_media"] == [
        {"media_id": "a" * 64, "sha256": "a" * 64, "variant_sku": "source-sku",
         "variant_id": "variant-1", "position": 1, "role": "hero", "ordinal": 1},
        {"media_id": "b" * 64, "sha256": "b" * 64, "variant_sku": "source-sku",
         "variant_id": "variant-1", "position": 2, "role": "detail", "ordinal": 2},
    ]


def test_refresh_media_rejects_listing_without_bound_external_variant_id():
    store, gateway = Store(), Gateway(repair_supported=True)
    store.listing.members = (SimpleNamespace(internal_sku="source-sku", external_variant_id=None),)
    resolver = SimpleNamespace(resolve_media_selection=lambda plan: SimpleNamespace(
        plan_id="plan-1", source_revision_id="revision-1", channel_account_key="paris-main", assets=(),
    ))
    service = ParisReviewRepairService(store=store, gateway=gateway, write_gate=AllowWriteGate(),
                                       audit_repository=object(), media_selection_resolver=resolver)
    with pytest.raises(InvalidStateError) as error:
        service.preview(_context(), publish_submission_id="source-publish", refresh_media=True)
    assert error.value.details["reason"] == "multi_member_refresh_unsupported"

