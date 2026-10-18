"""Bounded Paris publish lane around the single channel Worker engine."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from commerce_ops.application.channel.jobs import Job

PARIS_PUBLISH_CONCURRENCY = 3


class ChannelPublishScheduler:
    """Keep one serial lane while running independent Paris publishes in parallel.

    The scheduler owns one executor for the lifetime of the existing single Worker
    process. It only parallelizes Paris PUBLISH jobs with known, disjoint physical
    SKU sets. All other work stays on the caller thread. Durable claim/CAS and
    UNKNOWN recovery remain in ``ChannelWorker`` and ``ChannelStore``.
    """

    __slots__ = ("_worker", "_executor", "_active", "_closed", "_limit")

    def __init__(
        self, worker: object, *, max_paris_publish: int = PARIS_PUBLISH_CONCURRENCY
    ) -> None:
        if isinstance(max_paris_publish, bool) or not isinstance(max_paris_publish, int):
            raise TypeError("max_paris_publish must be an integer")
        if not 1 <= max_paris_publish <= PARIS_PUBLISH_CONCURRENCY:
            raise ValueError("max_paris_publish must be between 1 and 3")
        for name in ("recover", "run_once", "run_job", "publish_job_skus", "job_skus"):
            if not callable(getattr(worker, name, None)):
                raise TypeError(f"worker must provide {name}(...)")
        store = getattr(worker, "_store", None)
        if not callable(getattr(store, "list_pending_jobs", None)):
            raise TypeError("worker store must provide list_pending_jobs(...)")
        self._worker = worker
        self._limit = max_paris_publish
        self._executor = ThreadPoolExecutor(
            max_workers=max_paris_publish, thread_name_prefix="paris-publish"
        )
        self._active: dict[Future[Any], tuple[str, frozenset[str]]] = {}
        self._closed = False

    @property
    def channel_worker(self) -> object:
        """Underlying single ChannelWorker for composition diagnostics and tests."""
        return self._worker

    def __getattr__(self, name: str) -> Any:
        # Keep the existing worker composition inspection surface while the CLI
        # receives this scheduling wrapper as its execution ring.
        return getattr(self._worker, name)

    def recover(self) -> int:
        return self._worker.recover()

    def run_once(self) -> bool:
        return self._run_batch(max_paris_publish=PARIS_PUBLISH_CONCURRENCY)

    def run_once_only(self) -> bool:
        """CLI ``--once`` behavior: dispatch at most one job, then drain on close."""
        return self._run_batch(max_paris_publish=1, once=True)

    def _run_batch(self, *, max_paris_publish: int, once: bool = False) -> bool:
        if self._closed:
            raise RuntimeError("publish scheduler is closed")
        self._collect_finished()
        jobs = tuple(self._worker._store.list_pending_jobs())
        routing: dict[str, tuple[str, ...] | None] = {}
        for job in jobs:
            routing[job.job_id] = self._worker.publish_job_skus(job)

        if once:
            if jobs:
                job = jobs[0]
                skus = routing[job.job_id]
                if skus:
                    future = self._executor.submit(self._worker.run_job, job)
                    self._active[future] = (job.job_id, frozenset(skus))
                else:
                    self._worker.run_job(job)
                return True
            if not self._active:
                return bool(self._worker.run_once())
            return True

        active_skus = set().union(*(skus for _, skus in self._active.values()))
        active_job_ids = {job_id for job_id, _ in self._active.values()}
        dispatched = 0
        for job in jobs:
            if job.job_id in active_job_ids:
                continue
            skus = routing[job.job_id]
            if skus is None or not skus or active_skus.intersection(skus):
                continue
            if dispatched >= max_paris_publish or len(self._active) >= self._limit:
                continue
            frozen_skus = frozenset(skus)
            future = self._executor.submit(self._worker.run_job, job)
            self._active[future] = (job.job_id, frozen_skus)
            active_skus.update(frozen_skus)
            dispatched += 1

        # One serial-lane job per scheduler tick. A selected Paris publish with an
        # unknown/empty SKU set also stays serial and waits until other sends drain.
        for job in jobs:
            if job.job_id in active_job_ids:
                continue
            if routing[job.job_id] is not None and routing[job.job_id]:
                continue
            skus = self._worker.job_skus(job)
            if not skus:
                # An empty/unavailable key set cannot establish disjointness.
                # Preserve ordering by waiting for all external sends to drain.
                if self._active:
                    continue
            elif active_skus.intersection(skus):
                continue
            self._worker.run_job(job)
            return True

        if not jobs and not self._active:
            # Preserve the legacy inventory worker fallback only when the channel
            # queue is empty and no Paris send is in flight.
            return bool(self._worker.run_once())
        return bool(dispatched or self._active)

    def _collect_finished(self) -> None:
        finished = [future for future in self._active if future.done()]
        first_error: BaseException | None = None
        for future in finished:
            self._active.pop(future, None)
            try:
                future.result()
            except BaseException as exc:  # propagate worker failures to the process loop
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

    def close(self) -> None:
        """Stop dispatch and wait for every claimed send before releasing process lock."""
        if self._closed:
            return
        self._closed = True
        self._executor.shutdown(wait=True, cancel_futures=False)
        first_error: BaseException | None = None
        for future in tuple(self._active):
            try:
                future.result()
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
        self._active.clear()
        if first_error is not None:
            raise first_error


__all__ = ["ChannelPublishScheduler", "PARIS_PUBLISH_CONCURRENCY"]
