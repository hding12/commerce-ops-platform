from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.attempts import (
    AttemptKind,
    AttemptOutcome,
    SubmissionAttempt,
    UncertainReason,
)
from commerce_ops.application.channel.errors import ChannelError, ChannelFailureKind
from commerce_ops.application.channel.exchange import SanitizedExchange
from commerce_ops.application.channel.payload import freeze_payload
from commerce_ops.application.channel.paris_publish_policy import (
    paris_publish_group_key,
    paris_publish_schedule_reasons,
)
from commerce_ops.application.channel.submissions import Submission, SubmissionOperation
from commerce_ops.worker.publish_scheduler import ChannelPublishScheduler


@dataclass(frozen=True)
class _Job:
    job_id: str
    lane: str
    skus: tuple[str, ...]
    submission_id: str | None = None
    result: str = "success"


class _Store:
    def __init__(self, jobs: list[_Job], submissions: dict[str, Submission] | None = None) -> None:
        self.jobs = jobs
        self.submissions = submissions or {}

    def list_pending_jobs(self) -> tuple[_Job, ...]:
        return tuple(self.jobs)

    def get_submission(self, submission_id: str) -> Submission | None:
        return self.submissions.get(submission_id)

    def list_submissions_for_account(self, account_key: str) -> tuple[Submission, ...]:
        return tuple(row for row in self.submissions.values()
                     if row.channel_account_key == account_key)


class _Worker:
    def __init__(self, jobs: list[_Job], submissions: dict[str, Submission] | None = None) -> None:
        self._store = _Store(jobs, submissions)
        self.started: list[str] = []
        self.serial_calls: list[str] = []
        self._lock = threading.Lock()
        self._paris_active = 0
        self.max_paris_active = 0
        self.release_paris = threading.Event()
        self.release_by_job: dict[str, threading.Event] = {}
        self.started_three = threading.Event()

    def recover(self) -> int:
        return 0

    def run_once(self) -> bool:
        return False

    def publish_job_skus(self, job: _Job) -> tuple[str, ...] | None:
        return job.skus if job.lane == "paris" else None

    def job_skus(self, job: _Job) -> tuple[str, ...]:
        return job.skus

    def paris_publish_policy_context(self, job: _Job) -> Submission | None:
        if job.lane != "paris" or job.submission_id is None:
            return None
        return self._store.get_submission(job.submission_id)

    def paris_publish_policy_history(self, account_key: str) -> tuple[Submission, ...]:
        return self._store.list_submissions_for_account(account_key)

    def paris_publish_policy_submission(self, submission_id: str) -> Submission | None:
        return self._store.get_submission(submission_id)

    def run_job(self, job: _Job) -> bool:
        if job.lane == "paris":
            with self._lock:
                self.started.append(job.job_id)
                self._paris_active += 1
                self.max_paris_active = max(self.max_paris_active, self._paris_active)
                if self._paris_active == 3:
                    self.started_three.set()
            self.release_by_job.get(job.job_id, self.release_paris).wait(timeout=5)
            with self._lock:
                self._paris_active -= 1
                self._store.jobs.remove(job)
                if job.submission_id is not None:
                    self._store.submissions[job.submission_id] = _finish_submission(
                        self._store.submissions[job.submission_id], job.result
                    )
            return True
        with self._lock:
            self.serial_calls.append(job.job_id)
            self._store.jobs.remove(job)
        return True


def test_dispatches_three_independent_paris_publishes_and_caps_at_three() -> None:
    jobs = [_Job(f"p-{i}", "paris", (f"sku-{i}",)) for i in range(4)]
    worker = _Worker(jobs)
    scheduler = ChannelPublishScheduler(worker)
    try:
        assert scheduler.run_once() is True
        assert worker.started_three.wait(timeout=2)
        assert len(worker.started) == 3
        assert worker.max_paris_active == 3
        assert "p-3" not in worker.started
    finally:
        worker.release_paris.set()
        scheduler.close()


def test_configured_lower_limit_does_not_queue_hidden_workers() -> None:
    jobs = [_Job(f"p-{i}", "paris", (f"sku-{i}",)) for i in range(3)]
    worker = _Worker(jobs)
    scheduler = ChannelPublishScheduler(worker, max_paris_publish=2)
    try:
        assert scheduler.run_once() is True
        deadline = time.monotonic() + 2
        while len(worker.started) < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(worker.started) == 2
        assert worker.max_paris_active == 2
        assert "p-2" not in worker.started
    finally:
        worker.release_paris.set()
        scheduler.close()


def test_same_sku_candidates_do_not_run_together() -> None:
    jobs = [_Job("p-a", "paris", ("sku-shared",)), _Job("p-b", "paris", ("sku-shared",))]
    worker = _Worker(jobs)
    scheduler = ChannelPublishScheduler(worker)
    try:
        assert scheduler.run_once() is True
        deadline = time.monotonic() + 2
        while not worker.started and time.monotonic() < deadline:
            time.sleep(0.005)
        assert worker.started == ["p-a"]
        assert worker.max_paris_active == 1
    finally:
        worker.release_paris.set()
        scheduler.close()


def test_saturated_paris_lane_does_not_block_serial_channel_job() -> None:
    jobs = [_Job(f"p-{i}", "paris", (f"sku-{i}",)) for i in range(3)]
    jobs.append(_Job("ml-1", "ml", ("sku-ml-1",)))
    jobs.append(_Job("ml-2", "ml", ("sku-ml-2",)))
    worker = _Worker(jobs)
    scheduler = ChannelPublishScheduler(worker)
    try:
        assert scheduler.run_once() is True
        assert worker.started_three.wait(timeout=2)
        assert worker.serial_calls == ["ml-1"]
        assert scheduler.run_once() is True
        assert worker.serial_calls == ["ml-1", "ml-2"]
        assert worker.max_paris_active == 3
    finally:
        worker.release_paris.set()
        scheduler.close()


def test_cross_channel_same_sku_waits_for_paris_send() -> None:
    jobs = [_Job("p-a", "paris", ("sku-shared",)), _Job("ml-a", "ml", ("sku-shared",))]
    worker = _Worker(jobs)
    scheduler = ChannelPublishScheduler(worker)
    try:
        assert scheduler.run_once() is True
        deadline = time.monotonic() + 2
        while not worker.started and time.monotonic() < deadline:
            time.sleep(0.005)
        assert worker.started == ["p-a"]
        assert worker.serial_calls == []
    finally:
        worker.release_paris.set()
        scheduler.close()


def test_unknown_sku_candidate_waits_but_does_not_block_later_independent_work() -> None:
    jobs = [
        _Job("p-active", "paris", ("sku-a",)),
        _Job("p-unknown", "paris", ()),
        _Job("ml-independent", "ml", ("sku-b",)),
    ]
    worker = _Worker(jobs)
    scheduler = ChannelPublishScheduler(worker)
    try:
        assert scheduler.run_once() is True
        deadline = time.monotonic() + 2
        while not worker.started and time.monotonic() < deadline:
            time.sleep(0.005)
        assert worker.started == ["p-active"]
        assert worker.serial_calls == ["ml-independent"]
    finally:
        worker.release_paris.set()
        scheduler.close()


def test_close_waits_for_inflight_sends() -> None:
    worker = _Worker([_Job("p-a", "paris", ("sku-a",))])
    scheduler = ChannelPublishScheduler(worker)
    assert scheduler.run_once() is True
    deadline = time.monotonic() + 2
    while not worker.started and time.monotonic() < deadline:
        time.sleep(0.005)

    closed = threading.Event()
    closer = threading.Thread(target=lambda: (scheduler.close(), closed.set()))
    closer.start()
    assert not closed.wait(timeout=0.05)
    worker.release_paris.set()
    closer.join(timeout=2)
    assert closed.is_set()
    assert worker.started == ["p-a"]


def test_once_dispatches_at_most_one_job() -> None:
    jobs = [_Job(f"p-{i}", "paris", (f"sku-{i}",)) for i in range(3)]
    worker = _Worker(jobs)
    scheduler = ChannelPublishScheduler(worker)
    try:
        assert scheduler.run_once_only() is True
        deadline = time.monotonic() + 2
        while not worker.started and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(worker.started) == 1
    finally:
        worker.release_paris.set()
        scheduler.close()


def test_new_config_sends_one_complete_listing_then_releases_three() -> None:
    submissions = {
        f"sub-{i}": _new_submission(f"sub-{i}", f"listing-{i}", "family-a", "category-a")
        for i in range(4)
    }
    jobs = [_Job(f"p-{i}", "paris", (f"sku-{i}",), f"sub-{i}") for i in range(4)]
    worker = _Worker(jobs, submissions)
    release_first = threading.Event()
    worker.release_by_job["p-0"] = release_first
    scheduler = ChannelPublishScheduler(worker)
    try:
        assert scheduler.run_once() is True
        deadline = time.monotonic() + 2
        while not worker.started and time.monotonic() < deadline:
            time.sleep(0.005)
        assert worker.started == ["p-0"]
        release_first.set()
        deadline = time.monotonic() + 2
        while not worker.started_three.is_set() and time.monotonic() < deadline:
            scheduler.run_once()
            time.sleep(0.005)
        assert worker.started_three.is_set()
        assert len(worker.started) == 4
        assert worker.max_paris_active == 3
    finally:
        worker.release_paris.set()
        scheduler.close()


def test_new_configuration_failure_blocks_siblings_but_other_group_runs() -> None:
    submissions = {
        "bad-1": _new_submission("bad-1", "listing-bad-1", "family-bad", "category-bad"),
        "bad-2": _new_submission("bad-2", "listing-bad-2", "family-bad", "category-bad"),
        "good-1": _new_submission("good-1", "listing-good-1", "family-good", "category-good"),
    }
    jobs = [
        _Job("bad-1", "paris", ("sku-bad-1",), "bad-1", "configuration_failure"),
        _Job("bad-2", "paris", ("sku-bad-2",), "bad-2"),
        _Job("good-1", "paris", ("sku-good-1",), "good-1"),
    ]
    worker = _Worker(jobs, submissions)
    scheduler = ChannelPublishScheduler(worker)
    try:
        scheduler.run_once()
        assert worker.started_three.wait(timeout=2) is False
        deadline = time.monotonic() + 2
        while "bad-1" not in worker.started and time.monotonic() < deadline:
            time.sleep(0.005)
        assert set(worker.started) == {"bad-1", "good-1"}
        worker.release_paris.set()
        scheduler.run_once()
        assert "bad-2" not in worker.started
    finally:
        worker.release_paris.set()
        scheduler.close()


def test_matching_historical_success_allows_parallelism_after_restart() -> None:
    history = _new_submission("history", "historical-listing", "family-old", "category-old")
    history = _finish_submission(history, "success")
    submissions = {
        "history": history,
        "next-1": _new_submission("next-1", "listing-next-1", "family-old", "category-old"),
        "next-2": _new_submission("next-2", "listing-next-2", "family-old", "category-old"),
    }
    jobs = [_Job(f"p-{i}", "paris", (f"sku-{i}",), f"next-{i}") for i in (1, 2)]
    worker = _Worker(jobs, submissions)
    scheduler = ChannelPublishScheduler(worker, max_paris_publish=2)
    try:
        scheduler.run_once()
        assert worker.started_three.wait(timeout=0.02) is False
        deadline = time.monotonic() + 2
        while len(worker.started) < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert set(worker.started) == {"p-1", "p-2"}
        assert worker.max_paris_active == 2
    finally:
        worker.release_paris.set()
        scheduler.close()


def test_same_group_manual_retry_can_be_first_item_after_blocker() -> None:
    blocker = _finish_submission(
        _new_submission("blocker", "listing-blocker", "family-retry", "category-retry"),
        "configuration_failure",
    )
    retry = _new_submission(
        "retry", "listing-retry", "family-retry", "category-retry",
        resubmits_submission_id="blocker",
    )
    sibling = _new_submission("sibling", "listing-sibling", "family-retry", "category-retry")
    submissions = {"blocker": blocker, "retry": retry, "sibling": sibling}
    jobs = [
        _Job("sibling", "paris", ("sku-sibling",), "sibling"),
        _Job("retry", "paris", ("sku-retry",), "retry"),
    ]
    worker = _Worker(jobs, submissions)
    scheduler = ChannelPublishScheduler(worker)
    try:
        scheduler.run_once()
        deadline = time.monotonic() + 2
        while not worker.started and time.monotonic() < deadline:
            time.sleep(0.005)
        assert worker.started == ["retry"]
    finally:
        worker.release_paris.set()
        scheduler.close()


def test_local_sku_failure_keeps_next_same_group_listing_as_serial_first() -> None:
    submissions = {
        f"sub-{i}": _new_submission(f"sub-{i}", f"listing-{i}", "family-local", "category-local")
        for i in range(2)
    }
    jobs = [
        _Job("first", "paris", ("sku-first",), "sub-0", "local_failure"),
        _Job("second", "paris", ("sku-second",), "sub-1"),
    ]
    worker = _Worker(jobs, submissions)
    first_gate = threading.Event()
    worker.release_by_job["first"] = first_gate
    scheduler = ChannelPublishScheduler(worker)
    try:
        scheduler.run_once()
        deadline = time.monotonic() + 2
        while not worker.started and time.monotonic() < deadline:
            time.sleep(0.005)
        assert worker.started == ["first"]
        first_gate.set()
        deadline = time.monotonic() + 2
        while len(worker.started) < 2 and time.monotonic() < deadline:
            scheduler.run_once()
            time.sleep(0.005)
        assert worker.started == ["first", "second"]
        assert worker.max_paris_active == 1
    finally:
        worker.release_paris.set()
        scheduler.close()


def test_unknown_holds_group_until_refreshed_reconciliation_success() -> None:
    uncertain = _finish_submission(
        _new_submission("unknown", "listing-unknown", "family-unknown", "category-unknown"),
        "unknown",
    )
    pending = _new_submission("pending", "listing-pending", "family-unknown", "category-unknown")
    worker = _Worker([_Job("pending", "paris", ("sku-pending",), "pending")], {
        "unknown": uncertain,
        "pending": pending,
    })
    scheduler = ChannelPublishScheduler(worker)
    try:
        assert scheduler.run_once() is False
        assert worker.started == []
        worker._store.submissions["unknown"] = _reconcile_succeeded(uncertain)
        assert scheduler.run_once() is True
        deadline = time.monotonic() + 2
        while not worker.started and time.monotonic() < deadline:
            time.sleep(0.005)
        assert worker.started == ["pending"]
    finally:
        worker.release_paris.set()
        scheduler.close()


def test_group_key_includes_schema_site_targets_and_attribute_shape() -> None:
    baseline = _new_submission("base", "listing-base", "family", "category")
    base_key = paris_publish_group_key(baseline)
    assert base_key is not None
    assert paris_publish_group_key(_new_submission(
        "schema", "listing-schema", "family", "category", schema="paris.publish.v3"
    )) != base_key
    assert paris_publish_group_key(_new_submission(
        "category", "listing-category", "family", "other-category"
    )) != base_key
    assert paris_publish_group_key(_new_submission(
        "family", "listing-family", "other-family", "category"
    )) != base_key
    assert paris_publish_group_key(_new_submission(
        "site", "listing-site", "family", "category", store_price="store-easy"
    )) != base_key
    assert paris_publish_group_key(_new_submission(
        "attribute", "listing-attribute", "family", "category", product_attribute_id="SIZE"
    )) != base_key


def test_schedule_projection_explains_configuration_block_and_explicit_recovery() -> None:
    blocker = _finish_submission(
        _new_submission("blocker-ui", "listing-blocker-ui", "family-ui", "category-ui"),
        "configuration_failure",
    )
    ordinary = _new_submission(
        "ordinary-ui", "listing-ordinary-ui", "family-ui", "category-ui"
    )
    retry = _new_submission(
        "retry-ui", "listing-retry-ui", "family-ui", "category-ui",
        resubmits_submission_id=blocker.submission_id,
    )
    reasons = paris_publish_schedule_reasons((blocker, ordinary, retry))
    assert reasons == {
        ordinary.submission_id: "同组共享配置校验失败；请修正配置并明确重试首项。"
    }


def test_schedule_projection_does_not_apply_across_different_configuration_keys() -> None:
    first = _new_submission("first-ui", "listing-first-ui", "family-ui", "category-ui")
    second = _new_submission(
        "second-ui", "listing-second-ui", "family-other-ui", "category-ui"
    )
    reasons = paris_publish_schedule_reasons((first, second))
    assert reasons == {}


def test_schedule_projection_uses_non_active_wording_for_unknown_first_item() -> None:
    blocker = _finish_submission(
        _new_submission("unknown-ui", "listing-unknown-ui", "family-unknown-ui", "category-unknown-ui"),
        "unknown",
    )
    pending = _new_submission(
        "pending-ui", "listing-pending-ui", "family-unknown-ui", "category-unknown-ui"
    )
    assert paris_publish_schedule_reasons((blocker, pending)) == {
        pending.submission_id: "同组首项结果待核对；核对前暂停后续发布。"
    }


def _new_submission(
    submission_id: str,
    listing_key: str,
    family_id: str,
    category_id: str,
    *,
    resubmits_submission_id: str | None = None,
    schema: str = "paris.publish.v2",
    store_price: str = "store-paris",
    product_attribute_id: str = "MATERIAL",
) -> Submission:
    at = datetime(2026, 10, 19, tzinfo=timezone.utc)
    return Submission(
        submission_id=submission_id,
        channel=Channel.PARIS,
        channel_account_key="paris-account",
        operation=SubmissionOperation.PUBLISH,
        listing_key=listing_key,
        payload=freeze_payload({
            "product": {"familyId": family_id, "category": category_id,
                         "attributes": [{"id": product_attribute_id, "value": "COTTON"}]},
            "variants": [{"skuSeller": f"seller-{submission_id}", "attributes": [
                {"id": "COLOR", "value": "RED"},
            ]}],
            "prices": [{"value": 1000, "storePrice": store_price, "type": "retail"}],
        }, payload_schema_version=schema, frozen_at=at),
        created_by="test-actor",
        created_at=at,
        resubmits_submission_id=resubmits_submission_id,
    ).queue(at=at)


def _finish_submission(submission: Submission, result: str) -> Submission:
    started = submission.created_at + timedelta(seconds=1)
    finished = started + timedelta(seconds=1)
    sending = submission.send_started(at=started)
    outcome = {
        "success": AttemptOutcome.SUCCEEDED,
        "configuration_failure": AttemptOutcome.FAILED,
        "local_failure": AttemptOutcome.FAILED,
        "unknown": AttemptOutcome.UNKNOWN,
    }[result]
    error = None
    uncertain = None
    if result == "configuration_failure":
        error = ChannelError(
            kind=ChannelFailureKind.LISTING,
            message="configuration rejected",
            details={"configuration_scope": "paris_listing_group"},
        )
    elif result == "local_failure":
        error = ChannelError(kind=ChannelFailureKind.SKU, message="sku rejected")
    elif result == "unknown":
        uncertain = UncertainReason.RESPONSE_LOST
    attempt = SubmissionAttempt(
        attempt_id=f"{submission.submission_id}.attempt",
        submission_id=submission.submission_id,
        sequence=1,
        kind=AttemptKind.SEND,
        outcome=outcome,
        started_at=started,
        finished_at=finished,
        exchange=SanitizedExchange(request_headers={}, occurred_at=finished),
        error=error,
        uncertain_reason=uncertain,
        note="paris_publish_status=pending" if result == "success" else None,
    )
    if result == "success":
        return sending.succeed(attempt)
    if result == "unknown":
        return sending.mark_unknown(attempt)
    return sending.fail(attempt)


def _reconcile_succeeded(submission: Submission) -> Submission:
    started = submission.attempts[-1].finished_at + timedelta(seconds=1)
    finished = started + timedelta(seconds=1)
    reconciling = submission.reconcile_start(at=started)
    attempt = SubmissionAttempt(
        attempt_id=f"{submission.submission_id}.reconcile",
        submission_id=submission.submission_id,
        sequence=len(submission.attempts) + 1,
        kind=AttemptKind.RECONCILE,
        outcome=AttemptOutcome.SUCCEEDED,
        started_at=started,
        finished_at=finished,
        exchange=SanitizedExchange(request_headers={}, occurred_at=finished),
    )
    return reconciling.reconcile_succeeded(attempt)
