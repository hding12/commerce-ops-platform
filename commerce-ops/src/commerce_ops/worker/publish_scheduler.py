"""Bounded Paris publish lane around the single channel Worker engine."""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
import time
from typing import Any

from commerce_ops.application.channel.paris_publish_policy import (
    ParisPublishConclusion,
    paris_publish_conclusion,
    paris_publish_group_key,
)
from commerce_ops.application.channel.jobs import Job

PARIS_PUBLISH_CONCURRENCY = 3
_PARIS_POLICY_CACHE_LIMIT = 512
_PARIS_HISTORY_REFRESH_SECONDS = 10.0
_PARIS_ACCOUNT_CACHE_LIMIT = 32


@dataclass(frozen=True, slots=True)
class _ActiveParisSend:
    job_id: str
    skus: frozenset[str]
    group_key: str | None
    first_item: bool
    submission_id: str | None


class ChannelPublishScheduler:
    """Keep one serial lane while running independent Paris publishes in parallel.

    The scheduler owns one executor for the lifetime of the existing single Worker
    process. It only parallelizes Paris PUBLISH jobs with known, disjoint physical
    SKU sets. All other work stays on the caller thread. Durable claim/CAS and
    UNKNOWN recovery remain in ``ChannelWorker`` and ``ChannelStore``.
    """

    __slots__ = (
        "_worker", "_executor", "_active", "_closed", "_limit",
        "_loaded_accounts", "_conclusions", "_known_empty_groups",
        "_refreshed_blockers", "_market",
    )

    def __init__(
        self, worker: object, *, max_paris_publish: int = PARIS_PUBLISH_CONCURRENCY, market=None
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
        self._market = market
        self._worker = worker
        self._limit = max_paris_publish
        self._executor = ThreadPoolExecutor(
            max_workers=max_paris_publish, thread_name_prefix="paris-publish"
        )
        self._active: dict[Future[Any], _ActiveParisSend] = {}
        self._loaded_accounts: OrderedDict[str, float] = OrderedDict()
        self._conclusions: OrderedDict[str, ParisPublishConclusion] = OrderedDict()
        self._known_empty_groups: OrderedDict[str, None] = OrderedDict()
        self._refreshed_blockers: set[str] = set()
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
        busy = self._run_batch(max_paris_publish=PARIS_PUBLISH_CONCURRENCY)
        if not busy and self._market is not None and not self._closed:
            self._market.poll()
        return busy

    def run_once_only(self) -> bool:
        """CLI ``--once`` behavior: dispatch at most one job, then drain on close."""
        return self._run_batch(max_paris_publish=1, once=True)

    def _run_batch(self, *, max_paris_publish: int, once: bool = False) -> bool:
        if self._closed:
            raise RuntimeError("publish scheduler is closed")
        self._refreshed_blockers.clear()
        self._collect_finished()
        jobs = tuple(self._worker._store.list_pending_jobs())
        routing: dict[str, tuple[str, ...] | None] = {}
        policy: dict[str, tuple[str | None, bool]] = {}
        for job in jobs:
            routing[job.job_id] = self._worker.publish_job_skus(job)
            policy[job.job_id] = self._policy_for_job(job)

        if once:
            if jobs:
                job = jobs[0]
                skus = routing[job.job_id]
                group_key, first_item = policy[job.job_id]
                if group_key is not None:
                    conclusion = self._conclusions.get(group_key)
                    if conclusion is not None and conclusion.outcome in {
                        "configuration_failure", "unknown"
                    }:
                        context = self._worker.paris_publish_policy_context(job)
                        submission = context
                        if (submission is None
                                or submission.resubmits_submission_id != conclusion.submission_id):
                            return bool(self._active)
                        first_item = True
                    elif conclusion is None or conclusion.outcome != "success":
                        first_item = True
                    if first_item and any(
                        active.group_key == group_key for active in self._active.values()
                    ):
                        return True
                if skus:
                    future = self._executor.submit(self._worker.run_job, job)
                    self._active[future] = _ActiveParisSend(
                        job.job_id, frozenset(skus), group_key, first_item,
                        job.submission_id if group_key is not None else None,
                    )
                else:
                    self._worker.run_job(job)
                return True
            if not self._active:
                return bool(self._worker.run_once())
            return True

        active_skus = set().union(*(active.skus for active in self._active.values()))
        active_job_ids = {active.job_id for active in self._active.values()}
        active_first_groups = {
            active.group_key for active in self._active.values()
            if active.first_item and active.group_key is not None
        }
        active_groups = {active.group_key for active in self._active.values()
                         if active.group_key is not None}
        dispatched = 0
        for job in jobs:
            if job.job_id in active_job_ids:
                continue
            skus = routing[job.job_id]
            if skus is None or not skus or active_skus.intersection(skus):
                continue
            group_key, is_first = policy[job.job_id]
            if group_key is not None:
                conclusion = self._conclusions.get(group_key)
                if conclusion is not None and conclusion.outcome in {
                    "configuration_failure", "unknown"
                }:
                    # Only the explicit manual-retry relationship can recover a
                    # poisoned/uncertain group. A newer ordinary plan is not an
                    # authorization to repeat a create.
                    if job.submission_id == conclusion.submission_id:
                        continue
                    context = self._worker.paris_publish_policy_context(job)
                    submission = context
                    if (submission is None
                            or submission.resubmits_submission_id != conclusion.submission_id):
                        continue
                    is_first = True
                elif conclusion is None or conclusion.outcome != "success":
                    is_first = True
                if is_first and group_key in active_groups:
                    continue
                if not is_first and group_key in active_first_groups:
                    continue
            else:
                # Unreadable config identity cannot inherit historical success or
                # establish group disjointness. Keep it on a single serial lane.
                if self._active:
                    continue
                is_first = False
            if dispatched >= max_paris_publish or len(self._active) >= self._limit:
                continue
            frozen_skus = frozenset(skus)
            future = self._executor.submit(self._worker.run_job, job)
            self._active[future] = _ActiveParisSend(
                job.job_id, frozen_skus, group_key, is_first,
                job.submission_id if group_key is not None else None,
            )
            active_skus.update(frozen_skus)
            if group_key is not None:
                active_groups.add(group_key)
                if is_first:
                    active_first_groups.add(group_key)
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
            active = self._active.pop(future, None)
            try:
                future.result()
            except BaseException as exc:  # propagate worker failures to the process loop
                if first_error is None:
                    first_error = exc
            finally:
                if active is not None and active.submission_id is not None:
                    self._refresh_submission(active.submission_id)
        if first_error is not None:
            raise first_error

    def _policy_for_job(self, job: Job) -> tuple[str | None, bool]:
        context_method = getattr(self._worker, "paris_publish_policy_context", None)
        history_method = getattr(self._worker, "paris_publish_policy_history", None)
        if not callable(context_method) or not callable(history_method):
            return None, False
        context = context_method(job)
        if context is None:
            # Compatibility for the scheduler's legacy structural test doubles,
            # which deliberately model independent Paris jobs without Submissions.
            # Production Job always has a submission_id; missing durable context
            # there remains serial and cannot inherit config success.
            if getattr(job, "submission_id", None) is None:
                return f"legacy:{job.job_id}", False
            return None, False
        submission = context
        key = paris_publish_group_key(submission)
        if key is None:
            return None, False
        account_key = submission.channel_account_key
        self._load_account_history(account_key, key.fingerprint, history_method)
        self._refresh_group_blocker(key.fingerprint)
        conclusion = self._conclusions.get(key.fingerprint)
        is_first = conclusion is None or conclusion.outcome != "success"
        return key.fingerprint, is_first

    def _load_account_history(
        self, account_key: str, target_group_key: str, history_method: object
    ) -> None:
        now = time.monotonic()
        last_loaded = self._loaded_accounts.get(account_key)
        if (last_loaded is not None
                and (target_group_key in self._conclusions
                     or target_group_key in self._known_empty_groups)
                and now - last_loaded < _PARIS_HISTORY_REFRESH_SECONDS):
            return
        submissions = history_method(account_key)  # type: ignore[operator]
        conclusions: dict[str, ParisPublishConclusion] = {}
        for submission in submissions:
            conclusion = paris_publish_conclusion(submission)
            if conclusion is None:
                continue
            previous = conclusions.get(conclusion.key.fingerprint)
            if previous is None or (
                conclusion.finished_at, conclusion.created_at, conclusion.submission_id
            ) > (
                previous.finished_at, previous.created_at, previous.submission_id
            ):
                conclusions[conclusion.key.fingerprint] = conclusion
        for group_key, conclusion in sorted(
            conclusions.items(),
            key=lambda item: (item[1].finished_at, item[1].created_at, item[0]),
        ):
            self._remember(group_key, conclusion)
        target = conclusions.get(target_group_key)
        if target is None:
            if target_group_key not in self._conclusions:
                self._known_empty_groups[target_group_key] = None
                self._known_empty_groups.move_to_end(target_group_key)
                while len(self._known_empty_groups) > _PARIS_POLICY_CACHE_LIMIT:
                    self._known_empty_groups.popitem(last=False)
        else:
            self._known_empty_groups.pop(target_group_key, None)
            self._remember(target_group_key, target)
        self._loaded_accounts[account_key] = now
        self._loaded_accounts.move_to_end(account_key)
        while len(self._loaded_accounts) > _PARIS_ACCOUNT_CACHE_LIMIT:
            self._loaded_accounts.popitem(last=False)

    def _refresh_group_blocker(self, group_key: str) -> None:
        conclusion = self._conclusions.get(group_key)
        if conclusion is None or conclusion.outcome not in {"configuration_failure", "unknown"}:
            return
        if conclusion.submission_id in self._refreshed_blockers:
            return
        self._refreshed_blockers.add(conclusion.submission_id)
        refresh = getattr(self._worker, "paris_publish_policy_submission", None)
        if not callable(refresh):
            return
        submission = refresh(conclusion.submission_id)
        updated = paris_publish_conclusion(submission)
        if updated is not None and updated.key.fingerprint == group_key:
            self._remember(group_key, updated)

    def _refresh_submission(self, submission_id: str) -> None:
        refresh = getattr(self._worker, "paris_publish_policy_submission", None)
        if not callable(refresh):
            return
        submission = refresh(submission_id)
        conclusion = paris_publish_conclusion(submission)
        if conclusion is not None:
            self._remember(conclusion.key.fingerprint, conclusion)

    def _remember(self, group_key: str, conclusion: ParisPublishConclusion) -> None:
        previous = self._conclusions.get(group_key)
        if previous is None or (
            conclusion.finished_at, conclusion.created_at, conclusion.submission_id
        ) >= (
            previous.finished_at, previous.created_at, previous.submission_id
        ):
            self._conclusions[group_key] = conclusion
            self._known_empty_groups.pop(group_key, None)
            self._conclusions.move_to_end(group_key)
        while len(self._conclusions) > _PARIS_POLICY_CACHE_LIMIT:
            self._conclusions.popitem(last=False)

    def close(self) -> None:
        """Stop dispatch and wait for every claimed send before releasing process lock."""
        if self._closed:
            return
        self._closed = True
        self._executor.shutdown(wait=True, cancel_futures=False)
        if self._market is not None:
            self._market.close()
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
