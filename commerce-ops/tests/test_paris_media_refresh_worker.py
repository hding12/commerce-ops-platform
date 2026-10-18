"""Refresh UNKNOWN reconciliation requires content proof and never calls a write port."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from commerce_ops.application.channel.attempts import AttemptKind, AttemptOutcome, SubmissionAttempt, UncertainReason
from commerce_ops.application.channel.exchange import SanitizedExchange
from commerce_ops.application.channel.jobs import Job
from commerce_ops.application.channel.payload import FrozenPayload, canonical_json_bytes
from commerce_ops.application.channel.submissions import SubmissionOperation, SubmissionStatus
from commerce_ops.worker.channel import ChannelWorker
from test_paris_review_repair_application import _source, T


def _reconciling():
    source = _source()
    repair = replace(source, submission_id='refresh-1', operation=SubmissionOperation.UPDATE,
        status=SubmissionStatus.DRAFT, attempts=(), resubmits_submission_id=source.submission_id,
        payload=FrozenPayload(canonical_json_bytes({
            'repair': {'publish_submission_id': source.submission_id, 'pre_approval': 'rejected', 'refresh_media': True},
            'document': {'product': {'id': 'remote-1'}, 'variants': []},
        }), 'paris.review_resubmit.v1', frozen_at=T))
    attempt = SubmissionAttempt(attempt_id='unknown-1', submission_id=repair.submission_id,
        sequence=1, kind=AttemptKind.SEND, outcome=AttemptOutcome.UNKNOWN,
        started_at=T, finished_at=T, uncertain_reason=UncertainReason.TIMEOUT,
        exchange=SanitizedExchange(request_headers={}, occurred_at=T))
    repair = repair.queue(at=T).send_started(at=T).mark_unknown(attempt).reconcile_start(at=T)
    job = Job(job_id='reconcile-1', job_type='channel.reconcile', submission_id=repair.submission_id,
              created_by='admin', created_at=T).start(at=T)
    return source, repair, job


@pytest.mark.parametrize('override,success', [
    ({}, True), ({'approval': 'approved'}, True), ({'approval': 'rejected'}, False),
    ({'media_verified': False}, False), ({'external_listing_id': 'other'}, False),
    ({'outcome': 'unresolved'}, False), ({'media_verified': 1}, False),
])
def test_refresh_reconciliation_requires_all_evidence(override, success):
    source, repair, job = _reconciling()
    result = dict(outcome='confirmed', media_verified=True, approval='pending', external_listing_id='remote-1')
    result.update(override)
    calls, final = [], []
    def read(account, listing, payload):
        calls.append(payload)
        return result
    worker = object.__new__(ChannelWorker)
    worker._store = SimpleNamespace(get_submission=lambda _: source, finalize_execution=lambda **kw: final.append(kw))
    adapter = SimpleNamespace(review_repair_reconcile=read)
    worker._reconcile_paris_review_repair(repair, job, object(),
        SimpleNamespace(external_listing_id='remote-1'), adapter, at=T)
    assert calls == [repair.payload]
    assert len(final) == 1
    assert final[0]['submission'].status is (SubmissionStatus.SUCCEEDED if success else SubmissionStatus.NEEDS_REVIEW)
    if success:
        assert 'media_verified=true' in final[0]['job'].note


def test_refresh_read_exception_stays_unknown_without_update():
    source, repair, job = _reconciling()
    final = []
    def unavailable(*args):
        raise TimeoutError()
    worker = object.__new__(ChannelWorker)
    worker._store = SimpleNamespace(get_submission=lambda _: source, finalize_execution=lambda **kw: final.append(kw))
    worker._reconcile_paris_review_repair(repair, job, object(),
        SimpleNamespace(external_listing_id='remote-1'),
        SimpleNamespace(review_repair_reconcile=unavailable), at=T)
    assert final[0]['submission'].status is SubmissionStatus.NEEDS_REVIEW
