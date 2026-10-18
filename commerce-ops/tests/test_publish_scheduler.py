from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from commerce_ops.worker.publish_scheduler import ChannelPublishScheduler


@dataclass(frozen=True)
class _Job:
    job_id: str
    lane: str
    skus: tuple[str, ...]


class _Store:
    def __init__(self, jobs: list[_Job]) -> None:
        self.jobs = jobs

    def list_pending_jobs(self) -> tuple[_Job, ...]:
        return tuple(self.jobs)


class _Worker:
    def __init__(self, jobs: list[_Job]) -> None:
        self._store = _Store(jobs)
        self.started: list[str] = []
        self.serial_calls: list[str] = []
        self._lock = threading.Lock()
        self._paris_active = 0
        self.max_paris_active = 0
        self.release_paris = threading.Event()
        self.started_three = threading.Event()

    def recover(self) -> int:
        return 0

    def run_once(self) -> bool:
        return False

    def publish_job_skus(self, job: _Job) -> tuple[str, ...] | None:
        return job.skus if job.lane == "paris" else None

    def job_skus(self, job: _Job) -> tuple[str, ...]:
        return job.skus

    def run_job(self, job: _Job) -> bool:
        if job.lane == "paris":
            with self._lock:
                self.started.append(job.job_id)
                self._paris_active += 1
                self.max_paris_active = max(self.max_paris_active, self._paris_active)
                if self._paris_active == 3:
                    self.started_three.set()
            self.release_paris.wait(timeout=5)
            with self._lock:
                self._paris_active -= 1
                self._store.jobs.remove(job)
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
