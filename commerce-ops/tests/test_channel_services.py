"""S6-04B 渠道 Application Service 测试（fake Ports；无 IO / 无网络）。

覆盖（代表性正反例，不做 fuzz）：

- 能力门禁：Viewer 只读 / sync 可对账但不可发布；Editor 可草稿+售价但不可
  confirm/cancel/requeue/resubmit/clone；Publisher/Admin 可全部生产动作；
  缺 channel.sync 的上下文不可对账（后端强制 Capability）。
- 维护只读门禁：全部写命令在**任何 store IO 前**被 ``DenyWriteGate`` 拒绝。
- 创建/编辑草稿：持久化、同 plan_id 同内容幂等重放、内容漂移 Conflict。
- 确认发布：Plan → CONFIRMED + Listing（按组合方式派生）+ QUEUED Submission +
  PENDING Job 全部持久化（两组合方式）；同 payload 重放幂等（不产生第二个 Job）、
  payload 漂移 Conflict。
- 逐 Listing payload 集（S7-01w）：per-sku 多成员确认整组冻结清单 + 每 Submission
  只冻结自己的文档；同整组重放幂等、任一子文档/SKU 归属/顺序漂移 fail-closed（不
  产生半批 Job）；多成员 per-sku 单文档旧调用 fail-closed（绝不复制到多 Submission）；
  单 Listing 语义冻结 hash 向后兼容。
- 取消：Submission 取消只允许 confirmed/queued/blocked（→ canceled + PENDING Job
  取消）；sending/unknown/succeeded 不可取消；多 Submission 计划 PARTIALLY_CANCELED。
- requeue/resubmit/reconcile：BLOCKED→QUEUED + 新 Job；FAILED/NEEDS_REVIEW →
  新 Submission + Job（旧记录保持终态）；UNKNOWN→RECONCILING + reconcile Job。
- 查询服务：只读、NotFound、坏 store 行 fail-closed。

本文件同时提供 worker 测试复用的 fake 存储/Port/夹具（``FakeChannelStore`` /
``LedgerInventory`` / ``FakeAvailabilityPort`` / ``AllowWriteGate`` /
``DenyWriteGate`` 及 DTO 构建 helper），供 ``test_channel_worker.py`` /
``test_channel_worker_faults.py`` 导入。``FakeChannelStore`` 持有
``LedgerInventory`` 台账，占用只经 ``finalize_execution`` 的原子占用批次落账
（全有或全无；见类 docstring），与 Worker 生产代码语义一致。
"""

from __future__ import annotations

import datetime as dt
import itertools
import dataclasses
import json
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from collections.abc import Sequence

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.application.channel.fixed_bundle import BundleComponent
from commerce_ops.application.channel.plans import InventoryPolicy
from commerce_ops.application.channel import services as svc_mod
from commerce_ops.application.channel.services import (
    CHANNEL_WRITE_OPERATION,
    ChannelCommandService,
    ChannelQueryService,
    ChannelWriteGate,
)
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    Role,
    Source,
    capabilities_for_role,
)
from commerce_ops.application.contracts.errors import (
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.channel.services import (
    OccupancyEffectKind,
    SkuOccupancyEffect,
)
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelStore
from commerce_ops.infrastructure.sqlite.size_grid_management import SQLiteSizeGridManagementStore

# ---------------------------------------------------------------------------
# 时间 / 上下文 / DTO 夹具
# ---------------------------------------------------------------------------


def t(seconds: int = 0) -> dt.datetime:
    base = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    return base + dt.timedelta(seconds=seconds)


_context_key_counter = itertools.count(1)


def ctx_for(role: Role, actor: str = "actor-1") -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=Source.WEB,
        capabilities=capabilities_for_role(role),
        idempotency_key=f"idem-{actor}-{next(_context_key_counter)}",
    )


def ctx_with_capabilities(*capabilities: Capability, actor: str = "actor-2") -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=Source.WEB,
        capabilities=frozenset(capabilities),
        idempotency_key=f"idem-{actor}-{next(_context_key_counter)}",
    )


def make_account(
    channel: ch.Channel = ch.Channel.MERCADO_LIBRE,
    key: str = "ml-main-01",
    status: ch.ChannelAccountStatus = ch.ChannelAccountStatus.ENABLED,
) -> ch.ChannelAccount:
    return ch.ChannelAccount(
        channel=channel,
        channel_account_key=key,
        display_name="Tienda Principal",
        credential_ref="cred-ref-001",
        status=status,
        config_profile={"listing_type_id": "gold_pro"},
        created_at=t(0),
    )


def make_payload(doc: object | None = None) -> ch.FrozenPayload:
    if doc is None:
        doc = {"title": "Polerón Azul", "price_clp": 10990, "publish": True}
    return ch.freeze_payload(doc, payload_schema_version="mercado.publish.v1", frozen_at=t(1))


def make_content(**overrides: object) -> ch.ListingContent:
    defaults: dict[str, object] = {
        "category_id": "MLU465187",
        "title": "Polerón Niño Azul",
        "description": "Polerón de algodón",
        "attributes": {"color": "azul"},
    }
    defaults.update(overrides)
    return ch.ListingContent(**defaults)  # type: ignore[arg-type]


def make_member(sku: str = "sku-1", price: int = 10990, quantity: int = 5, **kw: object) -> ch.PlanMember:
    defaults: dict[str, object] = {
        "internal_sku": sku,
        "variant_key": f"var-{sku}",
        "price_clp": price,
        "publish_quantity": quantity,
        "units_per_sale": 1,
    }
    defaults.update(kw)
    return ch.PlanMember(**defaults)  # type: ignore[arg-type]


def validated_plan(
    plan_id: str = "plan-1",
    mode: ch.ListingMode = ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
    account_key: str = "ml-main-01",
    members: Sequence[ch.PlanMember] | None = None,
    **overrides: object,
) -> ch.ListingPlan:
    kwargs: dict[str, object] = {
        "plan_id": plan_id,
        "channel": ch.Channel.MERCADO_LIBRE,
        "channel_account_key": account_key,
        "product_key": "prod-1",
        "source_revision_id": "rev-9",
        "listing_mode": mode,
        "members": tuple(members) if members is not None else (make_member(),),
        "content": make_content(),
        "hero_version_refs": ("hero-v1",),
        "account_config_snapshot": {"listing_type_id": "gold_pro"},
        "adapter_version": "mercado.adapter.v1",
        "rules_version": "rules.v3",
        "schema_version": "mercado.publish.v1",
        "inventory_policy": InventoryPolicy.LEGACY_LOCAL,
        "created_by": "alice",
        "created_at": t(1),
    }
    kwargs.update(overrides)
    plan = ch.ListingPlan(**kwargs)  # type: ignore[arg-type]
    return plan.update_draft(
        validation=ch.PlanValidation()
        .append(ch.PlanCheck(check="category_schema", ok=True, checked_at=t(3)))
        .append(ch.PlanCheck(check="prices_set", ok=True, checked_at=t(3)))
        .append(ch.PlanCheck(check="final_preflight", ok=True, checked_at=t(3))),
        at=t(4),
    )


# ---------------------------------------------------------------------------
# FakeChannelStore（ChannelStore 的内存实现；含 CAS / 幂等语义）
# ---------------------------------------------------------------------------


class FakeChannelStore:
    """内存版 ``ChannelStore``：确定性排序 + 单行 CAS + 原子领取/终态方法。

    语义与 Port docstring 一致（幂等重放、内容漂移 Conflict、expected_* 乐观
    CAS）；占用/库存行由 ``LedgerInventory`` 单独维护（见 worker 测试）。
    """

    def __init__(self, ledger: "LedgerInventory | None" = None) -> None:
        self._accounts: dict[str, ch.ChannelAccount] = {}
        self._plans: dict[str, ch.ListingPlan] = {}
        self._listings: dict[tuple[str, str], ch.ChannelListing] = {}
        self._submissions: dict[str, ch.Submission] = {}
        self._jobs: dict[str, ch.Job] = {}
        self._prices: dict[tuple[str, str], list[ch.ChannelPriceRecord]] = {}
        self._command_receipts: dict[tuple[str, str, str], tuple[str, object]] = {}
        # 库存/占用台账：finalize_execution 的占用批次只经它落账（原子）。
        self.ledger = ledger if ledger is not None else LedgerInventory()
        # 测试注入：非 None 时 finalize_execution 模拟事务提交失败（先于任何写入抛出）。
        self.finalize_failure: BaseException | None = None
        # 记录每次 finalize 的占用批次（断言批次内容用；内存副作用不入账）。
        self.finalize_calls: list[tuple[str, tuple[SkuOccupancyEffect, ...]]] = []

    # ---------------- 只读 ----------------
    def list_accounts(self) -> Sequence[ch.ChannelAccount]:
        return tuple(sorted(self._accounts.values(), key=lambda a: (a.channel.value, a.channel_account_key)))

    def get_account(self, channel_account_key: str) -> ch.ChannelAccount | None:
        return self._accounts.get(channel_account_key)

    def get_plan(self, plan_id: str) -> ch.ListingPlan | None:
        return self._plans.get(plan_id)

    def list_plans_for_account(self, channel_account_key: str) -> Sequence[ch.ListingPlan]:
        rows = [p for p in self._plans.values() if p.channel_account_key == channel_account_key]
        return tuple(sorted(rows, key=lambda p: (p.created_at, p.plan_id)))

    def get_listing(self, channel_account_key: str, listing_key: str) -> ch.ChannelListing | None:
        return self._listings.get((channel_account_key, listing_key))

    def list_listings_for_account(self, channel_account_key: str) -> Sequence[ch.ChannelListing]:
        rows = [v for (acct, _), v in self._listings.items() if acct == channel_account_key]
        return tuple(sorted(rows, key=lambda v: (v.created_at, v.listing_key)))

    def list_listings_for_plan(self, plan_id: str) -> Sequence[ch.ChannelListing]:
        rows = [v for v in self._listings.values() if v.created_from_plan_id == plan_id]
        return tuple(sorted(rows, key=lambda v: (v.created_at, v.listing_key)))

    def get_submission(self, submission_id: str) -> ch.Submission | None:
        return self._submissions.get(submission_id)

    def list_submissions_for_account(self, channel_account_key: str) -> Sequence[ch.Submission]:
        rows = [s for s in self._submissions.values() if s.channel_account_key == channel_account_key]
        return tuple(sorted(rows, key=lambda s: (s.created_at, s.submission_id)))

    def list_submissions_for_plan(self, plan_id: str) -> Sequence[ch.Submission]:
        rows = [s for s in self._submissions.values() if s.plan_id == plan_id]
        return tuple(sorted(rows, key=lambda s: (s.created_at, s.submission_id)))

    def list_submissions_for_listing(
        self, channel_account_key: str, listing_key: str
    ) -> Sequence[ch.Submission]:
        rows = [
            s for s in self._submissions.values()
            if s.channel_account_key == channel_account_key and s.listing_key == listing_key
        ]
        return tuple(sorted(rows, key=lambda s: (s.created_at, s.submission_id)))

    def list_jobs_for_submission(self, submission_id: str) -> Sequence[ch.Job]:
        rows = [j for j in self._jobs.values() if j.submission_id == submission_id]
        return tuple(sorted(rows, key=lambda j: (j.created_at, j.job_id)))

    def list_jobs_for_account(self, channel_account_key: str) -> Sequence[ch.Job]:
        submissions = {s.submission_id for s in self._submissions.values()
                       if s.channel_account_key == channel_account_key}
        rows = [j for j in self._jobs.values() if j.submission_id in submissions]
        return tuple(sorted(rows, key=lambda j: (j.created_at, j.job_id)))

    def get_job(self, job_id: str) -> ch.Job | None:
        return self._jobs.get(job_id)

    def list_price_records(
        self, channel_account_key: str, internal_sku: str
    ) -> Sequence[ch.ChannelPriceRecord]:
        return tuple(self._prices.get((channel_account_key, internal_sku), ()))

    def list_prices_for_account(
        self, channel_account_key: str
    ) -> Sequence[ch.ChannelPriceRecord]:
        rows = [r for (acct, _), recs in self._prices.items() if acct == channel_account_key
                for r in recs]
        return tuple(sorted(rows, key=lambda r: (r.occurred_at, r.internal_sku)))

    def next_pending_job(self) -> ch.Job | None:
        rows = [j for j in self._jobs.values() if j.status is ch.JobStatus.PENDING]
        if not rows:
            return None
        return min(rows, key=lambda j: (j.created_at, j.job_id))

    def list_running_jobs(self) -> Sequence[ch.Job]:
        return tuple(
            sorted(
                (j for j in self._jobs.values() if j.status is ch.JobStatus.RUNNING),
                key=lambda j: (j.created_at, j.job_id),
            )
        )

    # ---------------- 实体写 ----------------
    def save_account(self, account: ch.ChannelAccount) -> None:
        current = self._accounts.get(account.channel_account_key)
        if current is not None and current != account:
            raise ConflictError(
                "account drift",
                details={"field": "channel_account_key", "reason": "content_drift"},
            )
        self._accounts[account.channel_account_key] = account

    def save_plan(
        self, plan: ch.ListingPlan, *, expected_status: ch.ListingPlanStatus | None = None,
        size_grid_guard: object | None = None,
    ) -> None:
        if size_grid_guard is not None:
            size_grid_guard(SimpleNamespace(in_transaction=True))
        current = self._plans.get(plan.plan_id)
        if current is not None and expected_status is not None and current.status is not expected_status:
            raise ConflictError(
                "stale plan write",
                details={"field": "plan", "reason": "stale_write"},
            )
        self._plans[plan.plan_id] = plan

    def delete_draft_plan(self, plan_id: str) -> None:
        plan = self._plans.get(plan_id)
        if plan is None:
            return
        if plan.status is not ch.ListingPlanStatus.DRAFT:
            raise InvalidStateError(
                "only drafts may be deleted",
                details={"field": "status", "reason": "not_a_draft"},
            )
        del self._plans[plan_id]

    def save_listing(self, listing: ch.ChannelListing) -> None:
        key = (listing.channel_account_key, listing.listing_key)
        current = self._listings.get(key)
        if current is not None and current == listing:
            return
        self._listings[key] = listing

    def save_submission(
        self, submission: ch.Submission, *, expected_status: ch.SubmissionStatus | None = None
    ) -> None:
        current = self._submissions.get(submission.submission_id)
        if current is not None:
            if expected_status is not None and current.status is not expected_status:
                raise ConflictError(
                    "stale submission write",
                    details={"field": "submission", "reason": "stale_write"},
                )
            if current == submission:
                return
        self._submissions[submission.submission_id] = submission

    def append_price_record(self, record: ch.ChannelPriceRecord) -> None:
        key = (record.channel_account_key, record.internal_sku)
        rows = self._prices.setdefault(key, [])
        if any(row == record for row in rows):
            return
        rows.append(record)

    def _receipt_replay(self, actor, operation, key, fingerprint):
        receipt = self._command_receipts.get((actor, operation, key))
        if receipt is None:
            return None
        if receipt[0] != fingerprint:
            raise ConflictError("idempotency key reused", details={"reason": "idempotency_key_reused"})
        return receipt[1]

    def get_plan_command_replay(self, actor, operation, key, fingerprint):
        value = self._receipt_replay(actor, operation, key, fingerprint)
        if value is not None and not isinstance(value, ch.ListingPlan):
            raise AssertionError("invalid fake plan receipt")
        return value

    def get_price_command_replay(self, actor, operation, key, fingerprint):
        value = self._receipt_replay(actor, operation, key, fingerprint)
        if value is not None and not isinstance(value, ch.ChannelPriceRecord):
            raise AssertionError("invalid fake price receipt")
        return value

    def create_plan_command(self, plan, actor, operation, key, fingerprint, *, size_grid_guard=None):
        replay = self.get_plan_command_replay(actor, operation, key, fingerprint)
        if replay is not None:
            return replay
        self.save_plan(plan, size_grid_guard=size_grid_guard)
        self._command_receipts[(actor, operation, key)] = (fingerprint, plan)
        return plan

    def update_plan_command(self, previous, current, actor, operation, key, fingerprint, *, size_grid_guard=None):
        replay = self.get_plan_command_replay(actor, operation, key, fingerprint)
        if replay is not None:
            return replay
        if self.get_plan(current.plan_id) != previous:
            raise ConflictError("stale plan", details={"reason": "stale_write"})
        self.save_plan(
            current, expected_status=ch.ListingPlanStatus.DRAFT,
            size_grid_guard=size_grid_guard,
        )
        self._command_receipts[(actor, operation, key)] = (fingerprint, current)
        return current

    def append_price_command(self, record, actor, operation, key, fingerprint):
        replay = self.get_price_command_replay(actor, operation, key, fingerprint)
        if replay is not None:
            return replay
        self.append_price_record(record)
        self._command_receipts[(actor, operation, key)] = (fingerprint, record)
        return record
        rows.sort(key=lambda r: (r.occurred_at, r.amount))

    def create_job(self, job: ch.Job) -> None:
        current = self._jobs.get(job.job_id)
        if current is not None:
            if current == job:
                return
            raise ConflictError(
                "job identity drift",
                details={"field": "job", "reason": "content_drift"},
            )
        for row in self._jobs.values():
            if (
                row.submission_id == job.submission_id
                and row.status in (ch.JobStatus.PENDING, ch.JobStatus.RUNNING)
                and row.job_id != job.job_id
            ):
                raise ConflictError(
                    "a submission already has an open job",
                    details={"field": "job", "reason": "duplicate_open_job"},
                )
        self._jobs[job.job_id] = job

    def save_job(self, job: ch.Job, *, expected_status: ch.JobStatus | None = None) -> None:
        current = self._jobs.get(job.job_id)
        if current is not None:
            if expected_status is not None and current.status is not expected_status:
                raise ConflictError(
                    "stale job write",
                    details={"field": "job", "reason": "stale_write"},
                )
            if current == job:
                return
        self._jobs[job.job_id] = job

    # ---------------- Worker 原子方法 ----------------
    def claim_job(self, job: ch.Job) -> None:
        current = self._jobs.get(job.job_id)
        if current is None or current.status is not ch.JobStatus.PENDING:
            raise ConflictError(
                "job is not claimable",
                details={"field": "job", "reason": "stale_write"},
            )
        self._jobs[job.job_id] = job

    def claim_send(self, job: ch.Job, submission: ch.Submission) -> None:
        current_job = self._jobs.get(job.job_id)
        current_sub = self._submissions.get(submission.submission_id)
        if (
            current_job is None
            or current_job.status is not ch.JobStatus.PENDING
            or current_sub is None
            or current_sub.status is not ch.SubmissionStatus.QUEUED
        ):
            raise ConflictError(
                "send claim requires a pending job and a queued submission",
                details={"field": "job", "reason": "stale_write"},
            )
        self._jobs[job.job_id] = job
        self._submissions[submission.submission_id] = submission

    def block_before_send(
        self,
        job: ch.Job,
        submission: ch.Submission,
        plan: ch.ListingPlan | None = None,
    ) -> None:
        current_job = self._jobs.get(job.job_id)
        current_sub = self._submissions.get(submission.submission_id)
        if (
            current_job is None
            or current_job.status is not ch.JobStatus.PENDING
            or current_sub is None
            or current_sub.status not in (ch.SubmissionStatus.QUEUED, ch.SubmissionStatus.CONFIRMED)
        ):
            raise ConflictError(
                "block requires a pending job and an unsent submission",
                details={"field": "job", "reason": "stale_write"},
            )
        self._jobs[job.job_id] = job
        self._submissions[submission.submission_id] = submission
        if plan is not None:
            current_plan = self._plans.get(plan.plan_id)
            if current_plan is None or current_plan.status is not ch.ListingPlanStatus.CONFIRMED:
                raise ConflictError(
                    "plan is not confirmable for this block transition",
                    details={"field": "plan", "reason": "stale_write"},
                )
            self._plans[plan.plan_id] = plan

    def finalize_execution(
        self,
        submission: ch.Submission,
        job: ch.Job,
        *,
        plan: ch.ListingPlan | None = None,
        listing: ch.ChannelListing | None = None,
        occupancy_effects: Sequence[SkuOccupancyEffect] = (),
        description_submission: ch.Submission | None = None,
        description_job: ch.Job | None = None,
    ) -> None:
        """终态 + 占用批次**同一事务全有或全无**（事务模拟）。

        1) 只读 CAS 校验（失败先抛，无任何写入）；2) 占用批次在**投影副本**上
        校验并计算（容量/暴露量违规先抛，零写入）；3) 模拟事务提交失败点
        （``finalize_failure``）先抛；4) 全部通过后才一次性写入实体与台账。
        不存在部分写入路径，也无补偿写/吞异常。
        """
        current_job = self._jobs.get(job.job_id)
        current_sub = self._submissions.get(submission.submission_id)
        if current_job is None or current_job.status is not ch.JobStatus.RUNNING:
            raise ConflictError(
                "finalize requires a running job",
                details={"field": "job", "reason": "stale_write"},
            )
        if current_sub is None or current_sub.status not in (
            ch.SubmissionStatus.SENDING,
            ch.SubmissionStatus.RECONCILING,
        ):
            raise ConflictError(
                "finalize requires an executing submission",
                details={"field": "submission", "reason": "stale_write"},
            )
        if isinstance(occupancy_effects, (str, bytes)) or not isinstance(
            occupancy_effects, Sequence
        ):
            raise TypeError("occupancy_effects must be a sequence")
        effects = tuple(occupancy_effects)
        for effect in effects:
            if not isinstance(effect, SkuOccupancyEffect):
                raise TypeError("occupancy_effects must contain SkuOccupancyEffect")
        # 占用投影校验（违规先抛 → 零部分占用）。
        projection = self.ledger.project_effects(effects)
        if self.finalize_failure is not None:
            failure = self.finalize_failure
            raise failure
        # 事务提交：实体 + 台账一次性生效。
        self._jobs[job.job_id] = job
        self._submissions[submission.submission_id] = submission
        if plan is not None:
            self._plans[plan.plan_id] = plan
        if listing is not None:
            self._listings[(listing.channel_account_key, listing.listing_key)] = listing
        if description_submission is not None and description_job is not None:
            # 同一事务内植入独立描述步骤（幂等重放 no-op）。
            self._insert_description_step(description_submission, description_job)
        self.ledger.commit_projection(projection)
        self.finalize_calls.append((job.job_id, effects))

    def create_description_step(
        self, submission: ch.Submission, job: ch.Job
    ) -> None:
        """原子创建显式补齐的独立描述步骤（内存模拟：两行同事务）。"""
        self._insert_description_step(submission, job)

    def _insert_description_step(
        self, submission: ch.Submission, job: ch.Job
    ) -> None:
        current = self._submissions.get(submission.submission_id)
        if current is not None:
            if current != submission:
                raise ConflictError(
                    "description step drift",
                    details={"field": "submission", "reason": "content_drift"},
                )
            existing = self._jobs.get(job.job_id)
            if existing is not None and existing != job:
                raise ConflictError(
                    "description step drift",
                    details={"field": "job", "reason": "content_drift"},
                )
            self._jobs.setdefault(job.job_id, job)
            return
        if job.job_id in self._jobs:
            raise ConflictError(
                "description step drift",
                details={"field": "job", "reason": "content_drift"},
            )
        self._submissions[submission.submission_id] = submission
        self._jobs[job.job_id] = job

    # ---------------- 测试便利 ----------------
    def seed(self, account: ch.ChannelAccount) -> "FakeChannelStore":
        self.save_account(account)
        return self

    @property
    def ledger(self) -> "LedgerInventory":
        return self._ledger

    @ledger.setter
    def ledger(self, value: "LedgerInventory") -> None:
        self._ledger = value


# ---------------------------------------------------------------------------
# 库存 / 占用 fake（供 worker 测试）
# ---------------------------------------------------------------------------


class LedgerInventory:
    """SKU 库存台账：on_hand + 逐 (sku, account) confirmed/unknown 占用行。

    与 S5 语义一致：可用量 = on_hand − 全账号 confirmed − unknown；占用行只能经
    ``project_effects``（校验）＋ ``commit_projection``（落账）成对更新——先投影
    后提交使事务**全有或全无**：投影阶段任何容量/暴露量违规都在零写入下抛出。
    """

    def __init__(self, on_hand: dict[str, int] | None = None) -> None:
        self.on_hand: dict[str, int] = dict(on_hand or {})
        self.rows: dict[tuple[str, str], list[int]] = {}

    def exposure(self, sku: str) -> tuple[int, int]:
        confirmed = sum(row[0] for (s, _), row in self.rows.items() if s == sku)
        unknown = sum(row[1] for (s, _), row in self.rows.items() if s == sku)
        return confirmed, unknown

    def available(self, sku: str) -> int:
        confirmed, unknown = self.exposure(sku)
        return self.on_hand.get(sku, 0) - confirmed - unknown

    def _project_effect(
        self,
        rows: dict[tuple[str, str], list[int]],
        effect: SkuOccupancyEffect,
    ) -> None:
        """把单条效果投影到行集合副本上（违规先抛、不落账）。"""
        key = (effect.internal_sku, effect.channel_account_key)
        row = rows.setdefault(key, [0, 0])
        on_hand = self.on_hand.get(effect.internal_sku, 0)
        if effect.kind is OccupancyEffectKind.CONFIRM:
            row[0] += effect.base_units
        elif effect.kind is OccupancyEffectKind.MARK_UNKNOWN:
            row[1] += effect.base_units
        elif effect.kind is OccupancyEffectKind.CONFIRM_UNKNOWN:
            if row[1] < effect.base_units:
                raise InvalidStateError(
                    "exposure mismatch",
                    details={"field": "unknown_exposure", "reason": "exposure_mismatch"},
                )
            row[1] -= effect.base_units
            row[0] += effect.base_units
        else:
            raise TypeError("unsupported occupancy effect kind")
        if row[0] < 0 or row[1] < 0:
            raise InvalidStateError(
                "negative occupancy",
                details={"field": "occupancy", "reason": "negative_exposure"},
            )
        # 容量 CAS：confirmed + unknown 不得超过总库存（任何方向都一样 fail-closed）。
        if row[0] + row[1] > on_hand:
            raise ConflictError(
                "occupancy exceeds on-hand",
                details={"field": "inventory", "reason": "capacity_exceeded"},
            )

    def project_effects(
        self, effects: Sequence[SkuOccupancyEffect]
    ) -> dict[tuple[str, str], list[int]]:
        """在行集合副本上应用整批效果并全量校验（任何违规先抛，零写入）。"""
        rows: dict[tuple[str, str], list[int]] = {
            key: list(values) for key, values in self.rows.items()
        }
        for effect in effects:
            self._project_effect(rows, effect)
        return rows

    def commit_projection(self, projection: dict[tuple[str, str], list[int]]) -> None:
        """提交已校验的投影（只替换行集合，无校验失败路径）。"""
        self.rows = projection


class FakeAvailabilityPort:
    """实现冻结 ``InventoryAvailabilityPort``（读取 ``LedgerInventory`` 可用量）。"""

    def __init__(self, ledger: LedgerInventory, *, checked_at: dt.datetime | None = None) -> None:
        self.ledger = ledger
        self.checked_at = checked_at
        self.calls: list[str] = []

    def check_available_units(self, internal_sku: str) -> ch.InventoryAvailability:
        self.calls.append(internal_sku)
        return ch.InventoryAvailability(
            internal_sku=internal_sku,
            available_base_units=self.ledger.available(internal_sku),
            checked_at=self.checked_at or t(9),
        )


class AllowWriteGate:
    """维护门禁放行（测试默认）。"""

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        return None


class DenyWriteGate:
    """维护只读门禁拒绝（全部 channel.write 操作；任何 store IO 前）。"""

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        raise PermissionDeniedError(
            "maintenance read-only",
            details={"field": "operation", "reason": "maintenance_read_only"},
        )


# ---------------------------------------------------------------------------
# 场景 helper
# ---------------------------------------------------------------------------


def make_store_with_account(
    status: ch.ChannelAccountStatus = ch.ChannelAccountStatus.ENABLED,
    ledger: LedgerInventory | None = None,
) -> FakeChannelStore:
    return FakeChannelStore(ledger=ledger).seed(make_account(status=status))


def service_pair(
    store: FakeChannelStore | None = None,
    gate: ChannelWriteGate | None = None,
) -> tuple[ChannelCommandService, ChannelQueryService, FakeChannelStore]:
    store = store if store is not None else make_store_with_account()
    command = ChannelCommandService(store=store, write_gate=gate or AllowWriteGate())
    query = ChannelQueryService(store=store)
    return command, query, store


def create_validated_draft(
    svc: ChannelCommandService,
    ctx: ExecutionContext,
    plan_id: str = "plan-1",
    account_key: str = "ml-main-01",
    mode: ch.ListingMode = ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
    members: Sequence[ch.PlanMember] | None = None,
    validation: ch.PlanValidation | None = None,
    inventory_policy: InventoryPolicy = InventoryPolicy.LEGACY_LOCAL,
) -> ch.ListingPlan:
    """经服务创建 DRAFT 计划并写入全绿验证（旧 worker 合同显式 legacy）。"""
    draft = svc.create_plan_draft(
        ctx,
        plan_id=plan_id,
        channel_account_key=account_key,
        product_key="prod-1",
        source_revision_id="rev-9",
        listing_mode=mode,
        members=members if members is not None else (make_member(),),
        content=make_content(),
        adapter_version="mercado.adapter.v1",
        rules_version="rules.v3",
        schema_version="mercado.publish.v1",
        hero_version_refs=("hero-v1",),
        created_at=t(1),
    )
    if draft.inventory_policy is not inventory_policy:
        # 该测试 helper 的旧 worker 场景验证本地库存/占用合同。生产新草稿的
        # 默认策略仍固定为 CHANNEL_DIRECT。
        draft = dataclasses.replace(draft, inventory_policy=inventory_policy)
        svc._store.save_plan(draft)
    checks = validation or ch.PlanValidation()
    if not checks.all_ok:
        checks = (
            ch.PlanValidation()
            .append(ch.PlanCheck(check="category_schema", ok=True, checked_at=t(3)))
            .append(ch.PlanCheck(check="prices_set", ok=True, checked_at=t(3)))
            .append(ch.PlanCheck(check="final_preflight", ok=True, checked_at=t(3)))
        )
    return svc.update_plan_draft(ctx, plan_id=plan_id, validation=checks, at=t(4))


def set_price(
    svc: ChannelCommandService,
    ctx: ExecutionContext,
    sku: str = "sku-1",
    amount: int = 10990,
    account_key: str = "ml-main-01",
    at: dt.datetime | None = None,
) -> ch.ChannelPriceRecord:
    # Each helper invocation models a separate HTTP request unless a test invokes
    # the application command directly with a deliberately reused context.
    request_ctx = dataclasses.replace(
        ctx, idempotency_key=f"test-price-{next(_context_key_counter)}"
    )
    return svc.set_channel_price(
        request_ctx,
        channel_account_key=account_key,
        internal_sku=sku,
        amount=amount,
        occurred_at=at or t(5),
    )


def _legacy_confirm_doc(members: Sequence[ch.PlanMember]) -> dict[str, object]:
    """单 Listing 语义的旧默认 payload 文档（与既有测试断言字节一致）。"""
    return {
        "title": "Polerón Azul",
        "members": [{"sku": m.internal_sku, "price_clp": m.price_clp} for m in members],
        "publish": True,
    }


def _per_member_payload(member: ch.PlanMember) -> dict[str, object]:
    """按 member 合成独立的逐 Listing 默认渠道文档（含 SKU 归属、价格与数量）。"""
    return {
        "title": f"Polerón {member.internal_sku}",
        "internal_sku": member.internal_sku,
        "price_clp": member.price_clp,
        "publish_quantity": member.publish_quantity,
        "publish": True,
    }


def confirm_scenario(
    store: FakeChannelStore,
    ctx: ExecutionContext,
    *,
    plan_id: str = "plan-1",
    account_key: str = "ml-main-01",
    mode: ch.ListingMode = ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
    members: Sequence[ch.PlanMember] | None = None,
    payload_doc: object | None = None,
    payloads: ch.ComposedPlanPayloads | None = None,
    price_amount: int = 10990,
    inventory_policy: InventoryPolicy = InventoryPolicy.LEGACY_LOCAL,
) -> tuple[svc_mod.PlanConfirmResult, ChannelCommandService]:
    """经服务完成 草稿→验证→售价→确认发布 全流程；返回 (确认结果, 命令服务)。

    逐 Listing payload 集（``payloads``）优先；缺省时：单 Listing 语义走旧单文档
    调用（``payload_document``），多成员 ``one_listing_per_sku`` 自动为每个 member
    合成独立子文档（单文档在此语义下 fail-closed，绝不复制到多个 Submission）。
    """
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    ctx_writer = ctx_with_capabilities(
        Capability.READ, Capability.PRODUCT_WRITE, Capability.PRICING_WRITE,
        Capability.CHANNEL_PUBLISH, actor=ctx.actor,
    )
    members = members if members is not None else (make_member(),)
    for member in members:
        set_price(svc, ctx_writer, sku=member.internal_sku, amount=price_amount,
                  account_key=account_key, at=t(5))
    draft = create_validated_draft(svc, ctx_writer, plan_id=plan_id, account_key=account_key,
                                   mode=mode, members=members,
                                   inventory_policy=inventory_policy)
    assert draft.status is ch.ListingPlanStatus.DRAFT
    if payloads is None and mode is ch.ListingMode.ONE_LISTING_PER_SKU and len(members) > 1:
        if payload_doc is not None:
            raise AssertionError(
                "per-sku multi-member plans require an explicit per-member payload set"
            )
        payloads = ch.ComposedPlanPayloads.per_sku(
            [(member.internal_sku, _per_member_payload(member)) for member in members]
        )
    if payloads is not None:
        result = svc.confirm_plan(ctx_writer, plan_id=plan_id, payloads=payloads, at=t(6))
    else:
        result = svc.confirm_plan(
            ctx_writer,
            plan_id=plan_id,
            payload_document=payload_doc or _legacy_confirm_doc(members),
            at=t(6),
        )
    return result, svc


# ---------------------------------------------------------------------------
# 1. 能力门禁
# ---------------------------------------------------------------------------


def test_capabilities_viewer_read_and_sync_but_no_publish() -> None:
    command, query, store = service_pair()
    viewer = ctx_for(Role.VIEWER)
    with pytest.raises(NotFoundError):
        query.get_plan(viewer, "missing")
    # 草稿/价格（Editor+）与发布动作（Publisher+）都被拒绝：
    with pytest.raises(PermissionDeniedError):
        command.create_plan_draft(
            viewer, plan_id="p1", channel_account_key="ml-main-01", product_key="p",
            source_revision_id="r", listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
            members=(make_member(),), content=make_content(), adapter_version="a",
            rules_version="r", schema_version="s", hero_version_refs=("h",), created_at=t(1),
        )
    with pytest.raises(PermissionDeniedError):
        command.confirm_plan(viewer, plan_id="p1", payload_document={}, at=t(1))
    with pytest.raises(PermissionDeniedError):
        command.set_channel_price(viewer, channel_account_key="ml-main-01",
                                  internal_sku="sku-1", amount=10990, occurred_at=t(1))


def test_capabilities_editor_draft_and_price_but_no_publish() -> None:
    command, query, store = service_pair()
    editor = ctx_for(Role.EDITOR)
    draft = create_validated_draft(command, editor, plan_id="plan-e")
    assert draft.status is ch.ListingPlanStatus.DRAFT
    set_price(command, editor)
    with pytest.raises(PermissionDeniedError):
        command.confirm_plan(editor, plan_id="plan-e", payload_document={}, at=t(9))
    with pytest.raises(PermissionDeniedError):
        command.cancel_submission(editor, submission_id="sub-x", reason="r", at=t(9))
    with pytest.raises(PermissionDeniedError):
        command.resubmit_submission(editor, submission_id="sub-x", at=t(9))


def test_capabilities_publisher_and_admin_can_confirm() -> None:
    for role in (Role.PUBLISHER, Role.ADMIN):
        command, _, store = service_pair()
        ctx = ctx_for(role)
        result, _ = confirm_scenario(store, ctx, plan_id=f"plan-{role.value}")
        assert result.plan.status is ch.ListingPlanStatus.CONFIRMED
        assert result.submissions[0].status is ch.SubmissionStatus.QUEUED


def test_reconcile_requires_channel_sync_capability() -> None:
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)  # 含 channel.sync（viewer 集合超集）
    result, _ = confirm_scenario(store, publisher, plan_id="plan-rec")
    submission_id = result.submissions[0].submission_id
    # 只有 channel.publish、没有 channel.sync 的上下文 → 拒绝对账。
    no_sync = ctx_with_capabilities(Capability.READ, Capability.CHANNEL_PUBLISH)
    with pytest.raises(PermissionDeniedError):
        command.reconcile_submission(no_sync, submission_id=submission_id, at=t(9))
    # Viewer（channel.sync）也无法 confirm（无 publish）。
    viewer = ctx_for(Role.VIEWER)
    with pytest.raises(PermissionDeniedError):
        command.confirm_plan(viewer, plan_id="plan-rec", payload_document={}, at=t(9))


def test_maintenance_read_only_gate_denies_all_writes_before_store_io() -> None:
    store = make_store_with_account()
    command = ChannelCommandService(store=store, write_gate=DenyWriteGate())
    publisher = ctx_for(Role.PUBLISHER)
    with pytest.raises(PermissionDeniedError):
        command.create_plan_draft(
            publisher, plan_id="p-m", channel_account_key="ml-main-01", product_key="p",
            source_revision_id="r", listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
            members=(make_member(),), content=make_content(), adapter_version="a",
            rules_version="r", schema_version="s", hero_version_refs=("h",), created_at=t(1),
        )
    with pytest.raises(PermissionDeniedError):
        command.set_channel_price(publisher, channel_account_key="ml-main-01",
                                  internal_sku="sku-1", amount=10990, occurred_at=t(1))
    with pytest.raises(PermissionDeniedError):
        command.confirm_plan(publisher, plan_id="p-m", payload_document={}, at=t(1))
    with pytest.raises(PermissionDeniedError):
        command.cancel_submission(publisher, submission_id="s", reason="r", at=t(1))
    assert store._plans == {} and store._submissions == {} and store._prices == {}  # 零 IO


def test_lifecycle_guard_serializes_and_blocks_new_plan_and_confirm() -> None:
    """Production composition injects the same global lock used by product archive."""
    class TrackingLock:
        def __init__(self) -> None:
            self._lock = threading.Lock()
            self.entries = 0

        def __enter__(self):
            self._lock.acquire()
            self.entries += 1
            return self

        def __exit__(self, *_args):
            self._lock.release()

    lock = TrackingLock()
    calls: list[str] = []
    product_statuses = {
        "prod-archived": "archived",
        "prod-stopping": "stopping",
        "prod-1": "stopping",
        "prod-active": "active",
    }

    def active_product_guard(product_key: str) -> None:
        calls.append(product_key)
        if product_statuses.get(product_key) == "active":
            return
        raise InvalidStateError(
            "only active products can be published",
            details={"field": "product_key", "reason": "product_not_publishable"},
        )

    store = make_store_with_account()
    guarded = ChannelCommandService(
        store=store,
        write_gate=AllowWriteGate(),
        write_lock=lock,
        product_status_guard=active_product_guard,
    )
    editor = ctx_for(Role.EDITOR)
    with pytest.raises(InvalidStateError, match="only active products"):
        guarded.create_plan_draft(
            ctx_for(Role.EDITOR), plan_id="blocked-plan", channel_account_key="ml-main-01",
            product_key="prod-archived", source_revision_id="rev-1",
            listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
            members=(make_member(),), content=make_content(), adapter_version="a",
            rules_version="r", schema_version="s", hero_version_refs=("h",), created_at=t(1),
        )
    assert store.get_plan("blocked-plan") is None

    with pytest.raises(InvalidStateError, match="only active products"):
        guarded.create_plan_draft(
            ctx_for(Role.EDITOR), plan_id="stopping-plan", channel_account_key="ml-main-01",
            product_key="prod-stopping", source_revision_id="rev-1",
            listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
            members=(make_member(),), content=make_content(), adapter_version="a",
            rules_version="r", schema_version="s", hero_version_refs=("h",), created_at=t(1),
        )
    assert store.get_plan("stopping-plan") is None

    accepted = guarded.create_plan_draft(
        ctx_for(Role.EDITOR), plan_id="active-plan", channel_account_key="ml-main-01",
        product_key="prod-active", source_revision_id="rev-1",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(make_member(),), content=make_content(), adapter_version="a",
        rules_version="r", schema_version="s", hero_version_refs=("h",), created_at=t(1),
    )
    assert accepted.product_key == "prod-active"

    # A plan drafted before archiving is still checked in the lock immediately before confirm.
    draft_service, _, existing_store = service_pair(store=store)
    draft = create_validated_draft(draft_service, editor, plan_id="before-archive")
    with pytest.raises(InvalidStateError, match="only active products"):
        guarded.confirm_plan(
            ctx_for(Role.PUBLISHER), plan_id=draft.plan_id,
            payload_document={"title": "example"}, at=t(7),
        )
    assert existing_store.get_plan(draft.plan_id).status is ch.ListingPlanStatus.DRAFT
    assert lock.entries == 4
    assert calls == ["prod-archived", "prod-stopping", "prod-active", "prod-1"]


def test_invalid_context_is_rejected() -> None:
    command, _, store = service_pair()
    with pytest.raises(InvalidArgumentError):
        command.confirm_plan(object(), plan_id="p", payload_document={}, at=t(1))  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. 草稿 创建/编辑/克隆
# ---------------------------------------------------------------------------


def test_create_plan_draft_persists_and_replays() -> None:
    command, query, store = service_pair()
    ctx = ctx_for(Role.EDITOR)
    draft = command.create_plan_draft(
        ctx, plan_id="plan-d1", channel_account_key="ml-main-01", product_key="prod-1",
        source_revision_id="rev-9", listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(make_member(),), content=make_content(), adapter_version="mercado.adapter.v1",
        rules_version="rules.v3", schema_version="mercado.publish.v1",
        hero_version_refs=("hero-v1",), created_at=t(1),
    )
    assert store.get_plan("plan-d1") == draft
    assert draft.inventory_policy is InventoryPolicy.CHANNEL_DIRECT
    # 相同内容重放 → 返回既有草稿（幂等）。
    replay = command.create_plan_draft(
        ctx, plan_id="plan-d1", channel_account_key="ml-main-01", product_key="prod-1",
        source_revision_id="rev-9", listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(make_member(),), content=make_content(), adapter_version="mercado.adapter.v1",
        rules_version="rules.v3", schema_version="mercado.publish.v1",
        hero_version_refs=("hero-v1",), created_at=t(1),
    )
    assert replay == draft
    create_validated_draft(command, ctx, plan_id="plan-d1")
    # 同 plan_id 内容漂移（与既有验证内容不一致）→ Conflict（fail-closed）。
    with pytest.raises(ConflictError):
        command.create_plan_draft(
            ctx, plan_id="plan-d1", channel_account_key="ml-main-01", product_key="other",
            source_revision_id="rev-9", listing_mode=ch.ListingMode.ONE_LISTING_PER_SKU,
            members=draft.members, content=draft.content, adapter_version="mercado.adapter.v1",
            rules_version="rules.v3", schema_version="mercado.publish.v1",
            hero_version_refs=("hero-v1",), created_at=t(2),
        )


@pytest.mark.parametrize('channel', [ch.Channel.MERCADO_LIBRE, ch.Channel.PARIS])
def test_packaging_plan_preserves_user_buyer_facing_copy(channel) -> None:
    class SalesPackaging:
        def list(self, product_key: str, context: object) -> object:
            assert product_key == "prod-1"
            return {
                "items": [{
                    "packaging_id": "pack-6", "product_key": "prod-1",
                    "units_per_sale": 6, "internal_skus": ["sku-1"],
                    "hero_version_id": "hero-v1", "active": True, "version": 3,
                    "unit_basis_revision_id": "rev-9",
                    "basis_evidence": {
                        "basis": "one inventory unit represents one item",
                        "source": "user_confirmation", "actor": "alice",
                        "product_revision_id": "rev-9",
                        "confirmed_at": "2026-10-10T10:00:00+00:00",
                    },
                }],
                "current_product_revision_id": "rev-9",
                "unit_basis_blocked_reason": "unit_basis_unknown",
                "unit_basis_confirmation_required": True,
            }

    command = ChannelCommandService(
        store=FakeChannelStore().seed(make_account(channel=channel)), write_gate=AllowWriteGate(),
        sales_packaging=SalesPackaging(),
    )
    original = make_content()
    draft = command.create_plan_draft(
        ctx_for(Role.EDITOR), plan_id="plan-copy-pack", channel_account_key="ml-main-01",
        product_key="prod-1", source_revision_id="rev-9",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(make_member("sku-1", units_per_sale=6),), content=original,
        adapter_version="a", rules_version="r", schema_version="mercado.publish.v1",
        hero_version_refs=("hero-v1",), packaging_id="pack-6", packaging_version=3,
        created_at=t(1),
    )
    assert draft.content.title == original.title
    assert draft.content.description == original.description
    assert draft.to_public()["content"]["title"] == draft.content.title
    assert draft.to_public()["content"]["description"] == draft.content.description
    assert original.title == "Polerón Niño Azul"
    assert original.description == "Polerón de algodón"
    with pytest.raises(InvalidArgumentError) as clear_error:
        command.update_plan_draft(
            ctx_for(Role.EDITOR), plan_id=draft.plan_id,
            packaging_id=None, packaging_version=None,
            members=(make_member("sku-1", units_per_sale=1),),
            hero_version_refs=("hero-v1",),
            content=dataclasses.replace(draft.content, title="Polerón | Pack de 6 unidades"), at=t(2),
        )
    assert clear_error.value.details["reason"] == "packaging_label_not_cleared"


def test_fixed_bundle_plan_uses_trusted_configuration_and_manual_price(tmp_path: Path) -> None:
    hero_sha, detail_sha = "a" * 64, "b" * 64
    components = (BundleComponent("sku-blue-m", 2), BundleComponent("sku-red-s", 1))
    package = {
        "packaging_id": "bundle-7", "kind": "fixed_bundle", "name": "Pack mixto",
        "product_key": "prod-1", "active": True, "version": 4,
        "unit_basis_revision_id": "rev-9", "units_per_sale": 3,
        "components": [component.to_public() for component in reversed(components)],
        "hero_sha256": hero_sha, "detail_sha256s": [detail_sha],
        "publish_readiness": {"ready": True, "issues": []},
    }
    packaging_calls = 0

    class SalesPackaging:
        def list(self, product_key: str, context: object) -> object:
            nonlocal packaging_calls
            packaging_calls += 1
            assert product_key == "prod-1"
            return {
                "items": [package],
                "current_product_revision_id": "rev-9",
                "unit_basis_blocked_reason": "unit_basis_unknown",
                "unit_basis_confirmation_required": True,
            }

    current_labels = {
        "sku-blue-m": "Chaqueta, color azul, talla M",
        "sku-red-s": "Chaqueta, color rojo, talla S",
    }

    class BundleLabels:
        def labels(self, product_key: str, revision_id: str, internal_skus: tuple[str, ...]) -> object:
            assert (product_key, revision_id) == ("prod-1", "rev-9")
            assert set(internal_skus) == {"sku-blue-m", "sku-red-s"}
            return current_labels

    store = make_store_with_account()
    command = ChannelCommandService(
        store=store, write_gate=AllowWriteGate(), sales_packaging=SalesPackaging(),
        fixed_bundle_labels=BundleLabels(),
    )
    node = shutil.which("node")
    if node is None:
        pytest.skip("node unavailable for fixed-bundle browser-to-Application identity check")
    channel_js = tmp_path / "channel.mjs"
    js_root = Path(__file__).resolve().parents[1] / "src" / "commerce_ops" / "web" / "static" / "js"
    channel_js.write_text(
        (js_root / "channel.js").read_text().replace('"/static/js/', '"' + js_root.as_uri() + '/'),
        encoding="utf-8",
    )
    driver = tmp_path / "bundle_member.mjs"
    driver.write_text(
        "import * as m from './channel.mjs';\n"
        "const dto = {kind:'fixed_bundle', packaging_id:'bundle-7', version:4, name:'Pack mixto', "
        "units_per_sale:3, components:[{internal_sku:'sku-red-s',quantity:1},"
        "{internal_sku:'sku-blue-m',quantity:2}]};\n"
        "const member = m.fixedBundleMemberFromPackaging(dto,{price:'27990',qty:'2'});\n"
        "const body = m.planDraftBody({channel_account_key:'ml-main-01', product_key:'prod-1', "
        "source_revision_id:'rev-9', listing_mode:'one_listing_per_sku', packaging_id:dto.packaging_id, "
        "packaging_version:dto.version, hero_version_refs:[], members:[{...member, price_clp:member.price, "
        "publish_quantity:member.qty, units_per_sale:member.units}], content:{category_id:'MLC1051', "
        "title:'Pack mixto', description:'', attributes:{}}});\n"
        "console.log(JSON.stringify({dto,body}));\n",
        encoding="utf-8",
    )
    proc = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    browser_result = json.loads(proc.stdout)
    assert "sale_identity" not in browser_result["dto"]
    browser_member = browser_result["body"]["members"][0]
    assert browser_member["sale_identity"] == "bundle-7-v4"
    browser_components = tuple(
        BundleComponent(item["internal_sku"], item["quantity"])
        for item in browser_member["components"]
    )
    assert tuple(sorted(browser_components, key=lambda item: item.internal_sku)) == components
    client_member = ch.PlanMember(
        internal_sku=browser_member["internal_sku"], variant_key=browser_member["variant_key"],
        price_clp=27990, publish_quantity=2,
        # The browser builds identity/components from a query DTO without sale_identity;
        # Application independently reassigns both from its trusted configuration.
        units_per_sale=browser_member["units_per_sale"], sale_identity=browser_member["sale_identity"],
        components=browser_components,
        packaging_kind="fixed_bundle", packaging_name="Pack mixto",
    )
    editor = ctx_for(Role.EDITOR)
    request_content = make_content(description="Texto del vendedor.")
    draft = command.create_plan_draft(
        editor, plan_id="plan-fixed-bundle", channel_account_key="ml-main-01",
        product_key="prod-1", source_revision_id="rev-9",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS, members=(client_member,),
        content=request_content,
        adapter_version="a", rules_version="r",
        schema_version="mercado.publish.v1", hero_version_refs=(),
        packaging_id="bundle-7", packaging_version=4, created_at=t(1),
    )
    member = draft.members[0]
    assert member.internal_sku is None and member.variant_key is None
    assert member.sale_key == "bundle-7-v4"
    assert member.components == components
    assert member.price_clp == 27990 and member.publish_quantity == 2
    assert member.hero_sha256 == hero_sha and member.detail_sha256s == (detail_sha,)
    assert draft.content.title == request_content.title
    assert draft.content.description == request_content.description
    assert "Pack mixto" not in draft.content.description
    assert draft.to_public()["members"][0]["price_clp"] == 27990
    command._verify_plan_packaging(draft, editor)
    current_labels["sku-blue-m"] = "Chaqueta, color azul, talla L"
    # Optional buyer copy is not a second authoritative composition snapshot.
    command._verify_plan_packaging(draft, editor)
    current_labels["sku-blue-m"] = "Chaqueta, color azul, talla M"
    assert command.create_plan_draft(
        editor, plan_id="plan-fixed-bundle", channel_account_key="ml-main-01",
        product_key="prod-1", source_revision_id="rev-9",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS, members=(client_member,),
        content=request_content, adapter_version="a", rules_version="r",
        schema_version="mercado.publish.v1", hero_version_refs=(),
        packaging_id="bundle-7", packaging_version=4, created_at=t(1),
    ) == draft
    assert packaging_calls == 3

    # A previously successful request replays from its original request fingerprint,
    # even if current packaging was later edited/deactivated.
    package.update({"active": False, "version": 5, "hero_sha256": "c" * 64})
    assert command.create_plan_draft(
        editor, plan_id="plan-fixed-bundle", channel_account_key="ml-main-01",
        product_key="prod-1", source_revision_id="rev-9",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS, members=(client_member,),
        content=request_content, adapter_version="a", rules_version="r",
        schema_version="mercado.publish.v1", hero_version_refs=(),
        packaging_id="bundle-7", packaging_version=4, created_at=t(1),
    ) == draft
    assert packaging_calls == 3
    changed_request = dataclasses.replace(client_member, price_clp=28990)
    with pytest.raises(ConflictError):
        command.create_plan_draft(
            editor, plan_id="plan-fixed-bundle", channel_account_key="ml-main-01",
            product_key="prod-1", source_revision_id="rev-9",
            listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS, members=(changed_request,),
            content=request_content, adapter_version="a", rules_version="r",
            schema_version="mercado.publish.v1", hero_version_refs=(),
            packaging_id="bundle-7", packaging_version=4, created_at=t(1),
        )
    assert packaging_calls == 3

    package.update({"active": True, "version": 4, "hero_sha256": hero_sha})
    generated = svc_mod._fixed_bundle_copy_block(member, current_labels).split("\n", 1)[1]
    edited = command.update_plan_draft(
        ctx_for(Role.EDITOR), plan_id=draft.plan_id,
        content=dataclasses.replace(
            draft.content,
            description=f"Texto actualizado.\n\nComposición fija seleccionada:\n{generated}",
        ),
    )
    assert edited.content.description.count("Composición fija seleccionada:") == 1
    assert edited.content.description.startswith("Texto actualizado.")

    cleared = command.update_plan_draft(
        ctx_for(Role.EDITOR), plan_id=draft.plan_id,
        content=make_content(title="Poncho", description=edited.content.description),
        members=(make_member("sku-blue-m"),), hero_version_refs=(),
        packaging_id=None, packaging_version=None,
    )
    assert "Composición fija seleccionada:" not in cleared.content.description
    assert "Total por venta: Pack de 3 unidades." not in cleared.content.description

    # Exercise the real production media gate + payload composer + Application
    # confirmation path. Media and payload keys must use the sale identity, while
    # confirmation still creates one Listing with no scalar component SKU.
    from commerce_ops.adapters.channel import ProductionPlanPayloadComposer
    from commerce_ops.application.channel.media_preparation import (
        ChannelMediaPreparationStatus,
        ExternalPictureMapping,
    )

    validated = command.create_plan_draft(
        ctx_for(Role.EDITOR), plan_id="plan-fixed-bundle-confirm",
        channel_account_key="ml-main-01", product_key="prod-1",
        source_revision_id="rev-9",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(client_member,), content=request_content,
        adapter_version="a", rules_version="r", schema_version="mercado.publish.v1",
        hero_version_refs=(), packaging_id="bundle-7", packaging_version=4,
        created_at=t(5),
    )
    validated = command.update_plan_draft(
        ctx_for(Role.EDITOR), plan_id=validated.plan_id,
        validation=ch.PlanValidation(checks=(
            ch.PlanCheck(check="category_schema", ok=True, checked_at=t(5)),
            ch.PlanCheck(check="prices_set", ok=True, checked_at=t(5)),
            ch.PlanCheck(check="hero_selected", ok=True, checked_at=t(5)),
            ch.PlanCheck(check="final_preflight", ok=True, checked_at=t(5)),
        )),
        at=t(5),
    )
    mapping = ExternalPictureMapping(
        plan_id=validated.plan_id,
        channel_account_key=validated.channel_account_key,
        source_revision_id=validated.source_revision_id,
        pictures_by_sku={validated.members[0].sale_key: ("PIC-bundle-hero", "PIC-bundle-detail")},
    )
    status = ChannelMediaPreparationStatus(
        plan_id=validated.plan_id,
        source_revision_id=validated.source_revision_id,
        channel_account_key=validated.channel_account_key,
        total=1, missing=0, pending=0, ready=1, failed=0, unknown=0,
        mapping=mapping,
    )

    class ReadyMedia:
        def inspect(self, plan: object) -> ChannelMediaPreparationStatus:
            assert plan is validated
            return status

    composed = ProductionPlanPayloadComposer(media=ReadyMedia()).compose(validated)  # type: ignore[arg-type]
    assert len(composed.items) == 1 and composed.items[0].internal_sku is None
    publisher = ctx_with_capabilities(
        Capability.READ, Capability.CHANNEL_PUBLISH, actor="bundle-publisher",
    )
    confirmed = command.confirm_plan(
        publisher, plan_id=validated.plan_id, payloads=composed, at=t(6),
    )
    assert confirmed.plan.status is ch.ListingPlanStatus.CONFIRMED
    assert len(confirmed.submissions) == 1 and len(confirmed.jobs) == 1
    listings = store.list_listings_for_account("ml-main-01")
    listing = next(item for item in listings if item.created_from_plan_id == validated.plan_id)
    assert len(listing.members) == 1
    assert listing.members[0].internal_sku is None
    assert listing.members[0].sale_key == "bundle-7-v4"


def test_fixed_bundle_plan_rejects_client_composition_drift() -> None:
    class SalesPackaging:
        def list(self, product_key: str, context: object) -> object:
            return {
                "items": [{
                    "packaging_id": "bundle-7", "kind": "fixed_bundle", "name": "Pack mixto",
                    "product_key": "prod-1", "active": True, "version": 4,
                    "unit_basis_revision_id": "rev-9", "units_per_sale": 3,
                    "components": [
                        {"internal_sku": "sku-blue-m", "quantity": 2},
                        {"internal_sku": "sku-red-s", "quantity": 1},
                    ],
                    "hero_sha256": "a" * 64, "detail_sha256s": ["b" * 64],
                    "publish_readiness": {"ready": True, "issues": []},
                }],
                "current_product_revision_id": "rev-9",
                "unit_basis_blocked_reason": "unit_basis_unknown",
                "unit_basis_confirmation_required": True,
            }

    command = ChannelCommandService(
        store=make_store_with_account(), write_gate=AllowWriteGate(), sales_packaging=SalesPackaging(),
    )
    member = ch.PlanMember(
        internal_sku=None, variant_key=None, price_clp=27990, publish_quantity=2,
        units_per_sale=3, sale_identity="bundle-7-v4",
        components=(BundleComponent("sku-red-s", 2), BundleComponent("sku-blue-m", 1)),
        packaging_kind="fixed_bundle", packaging_name="Pack mixto",
    )
    with pytest.raises(InvalidArgumentError) as error:
        command.create_plan_draft(
            ctx_for(Role.EDITOR), plan_id="plan-fixed-bundle-drift", channel_account_key="ml-main-01",
            product_key="prod-1", source_revision_id="rev-9",
            listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS, members=(member,),
            content=make_content(), adapter_version="a", rules_version="r",
            schema_version="mercado.publish.v1", hero_version_refs=(),
            packaging_id="bundle-7", packaging_version=4, created_at=t(1),
        )
    assert error.value.details["reason"] == "fixed_bundle_selection_mismatch"


def test_fixed_bundle_label_dependency_fails_closed_when_unavailable() -> None:
    command = ChannelCommandService(
        store=make_store_with_account(), write_gate=AllowWriteGate(),
    )
    member = ch.PlanMember(
        internal_sku=None, variant_key=None, price_clp=27990,
        units_per_sale=3, sale_identity="bundle-7-v4",
        components=(BundleComponent("sku-blue-m", 2), BundleComponent("sku-red-s", 1)),
        packaging_kind="fixed_bundle", packaging_name="Pack interno",
    )

    with pytest.raises(InvalidStateError) as error:
        command._fixed_bundle_labels_for("prod-1", "rev-9", member)

    assert error.value.details["reason"] == "fixed_bundle_labels_unavailable"


def test_fixed_bundle_generated_copy_can_be_resaved_without_user_prefix() -> None:
    member = ch.PlanMember(
        internal_sku=None, variant_key=None, price_clp=27990,
        units_per_sale=3, sale_identity="bundle-7-v4",
        components=(BundleComponent("sku-blue-m", 2), BundleComponent("sku-red-s", 1)),
        packaging_kind="fixed_bundle", packaging_name="Pack interno",
    )
    labels = {
        "sku-blue-m": "Chaqueta, color azul, talla M",
        "sku-red-s": "Chaqueta, color rojo, talla S",
    }
    generated = svc_mod._fixed_bundle_copy_block(member, labels)

    assert svc_mod._strip_fixed_bundle_copy(generated) == ""
    resaved = svc_mod._with_fixed_bundle_copy(
        make_content(title="Chaqueta | Pack de 3 unidades", description=generated),
        member,
        labels,
    )
    assert resaved.description == generated


@pytest.mark.parametrize("units", [10, 12, 100])
def test_fixed_bundle_copy_resave_supports_multi_digit_unit_totals(units: int) -> None:
    member = ch.PlanMember(
        internal_sku=None, variant_key=None, price_clp=27990,
        units_per_sale=units, sale_identity="bundle-7-v4",
        components=(BundleComponent("sku-blue-m", units - 1), BundleComponent("sku-red-s", 1)),
        packaging_kind="fixed_bundle", packaging_name="Pack interno",
    )
    labels = {"sku-blue-m": "Chaqueta azul", "sku-red-s": "Chaqueta roja"}
    generated = svc_mod._fixed_bundle_copy_block(member, labels)

    assert svc_mod._strip_fixed_bundle_copy(generated) == ""


def test_fixed_bundle_payload_allows_categories_without_packaging_attributes() -> None:
    member = ch.PlanMember(
        internal_sku=None, variant_key=None, price_clp=27990, publish_quantity=2,
        units_per_sale=3, sale_identity="bundle-7-v4",
        components=(BundleComponent("sku-blue-m", 2), BundleComponent("sku-red-s", 1)),
        packaging_kind="fixed_bundle", packaging_name="Pack mixto",
        hero_sha256="a" * 64, detail_sha256s=("b" * 64,),
    )
    content = make_content(
        title="Poncho | Pack de 3 unidades",
        description=(
            "Texto del vendedor.\n\nComposición fija seleccionada:\n"
            "- 2 unidades: Poncho, color azul, talla M.\n"
            "- 1 unidad: Poncho, color rojo, talla S.\n"
            "Total por venta: Pack de 3 unidades."
        ),
    )
    plan = validated_plan(
        "plan-fixed-copy", members=(member,), hero_version_refs=(),
        packaging_id="bundle-7", packaging_version=4, content=content,
    )
    # The category preflight succeeded but reported no supported packaging attrs.
    assert not plan.validation.checks[0].supported_packaging_attributes
    svc_mod._validate_packaging_payloads(
        plan,
        (ch.ListingPayload(internal_sku=None, document={"family_name": content.title, "attributes": []}),),
    )


def test_update_draft_only_allows_drafts() -> None:
    command, _, store = service_pair()
    editor = ctx_for(Role.EDITOR)
    draft = create_validated_draft(command, editor, plan_id="plan-u")
    updated = command.update_plan_draft(
        editor, plan_id="plan-u",
        validation=ch.PlanValidation()
        .append(ch.PlanCheck(check="category_schema", ok=True, checked_at=t(5)))
        .append(ch.PlanCheck(check="final_preflight", ok=False, message="schema changed",
                             checked_at=t(5))),
        at=t(5),
    )
    assert updated.validation.failed_checks[0].check == "final_preflight"


def test_disabled_size_grid_blocks_new_create_update_and_clone_selection() -> None:
    class Guard:
        disabled = {"grid-disabled"}

        def assert_selection_enabled_in_transaction(self, connection, account_key, grid_id):
            assert connection.in_transaction
            if grid_id in self.disabled:
                raise ConflictError(
                    "disabled grid", details={"field": "SIZE_GRID_ID", "reason": "size_grid_disabled"}
                )

    guard = Guard()
    store = make_store_with_account()
    command = ChannelCommandService(
        store=store, write_gate=AllowWriteGate(), size_grid_guard=guard
    )
    editor = ctx_for(Role.EDITOR)
    with pytest.raises(ConflictError) as create_error:
        command.create_plan_draft(
            editor, plan_id="disabled-create", channel_account_key="ml-main-01",
            product_key="prod-1", source_revision_id="rev-9",
            listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
            members=(make_member(),),
            content=make_content(attributes={"SIZE_GRID_ID": "grid-disabled"}),
            adapter_version="mercado.adapter.v1", rules_version="rules.v3",
            schema_version="mercado.publish.v1", created_at=t(1),
        )
    assert create_error.value.details["reason"] == "size_grid_disabled"
    assert store.get_plan("disabled-create") is None

    # A draft may keep an existing selection while editing unrelated content,
    # but switching to a disabled grid is rejected.
    draft = command.create_plan_draft(
        ctx_for(Role.EDITOR), plan_id="switch-grid", channel_account_key="ml-main-01",
        product_key="prod-1", source_revision_id="rev-9",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(make_member(),), content=make_content(),
        adapter_version="mercado.adapter.v1", rules_version="rules.v3",
        schema_version="mercado.publish.v1", created_at=t(1),
    )
    with pytest.raises(ConflictError) as update_error:
        command.update_plan_draft(
            ctx_for(Role.EDITOR), plan_id=draft.plan_id,
            content=make_content(attributes={"SIZE_GRID_ID": "grid-disabled"}), at=t(2),
        )
    assert update_error.value.details["reason"] == "size_grid_disabled"
    assert store.get_plan(draft.plan_id) == draft

    # Cloning is a new plan selection and receives the same check.
    confirmed = validated_plan(
        "confirmed-grid-source",
        content=make_content(attributes={"SIZE_GRID_ID": "grid-disabled"}),
    ).confirm(make_payload(), by="alice", at=t(5))
    store.save_plan(confirmed)
    with pytest.raises(ConflictError) as clone_error:
        command.clone_plan(
            ctx_for(Role.PUBLISHER), plan_id=confirmed.plan_id,
            new_plan_id="disabled-clone", at=t(3),
        )
    assert clone_error.value.details["reason"] == "size_grid_disabled"
    assert store.get_plan("disabled-clone") is None
    publisher = ctx_for(Role.PUBLISHER)
    result, _ = confirm_scenario(store, publisher, plan_id="plan-u2")
    with pytest.raises(InvalidStateError):
        command.update_plan_draft(publisher, plan_id=result.plan.plan_id, at=t(8))


def test_clone_blocked_plan_creates_fresh_draft() -> None:
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    result, _ = confirm_scenario(store, publisher, plan_id="plan-cl")
    blocked = result.plan.mark_blocked_price_changed(at=t(7))
    store.save_plan(blocked, expected_status=ch.ListingPlanStatus.CONFIRMED)
    cloned = command.clone_plan(publisher, plan_id="plan-cl", new_plan_id="plan-cl-new", at=t(8))
    assert cloned.status is ch.ListingPlanStatus.DRAFT
    assert cloned.frozen_payload is None
    assert cloned.plan_id == "plan-cl-new"
    assert store.get_plan("plan-cl").status is ch.ListingPlanStatus.BLOCKED_PRICE_CHANGED
    assert command.clone_plan(
        publisher, plan_id="plan-cl", new_plan_id="plan-cl-new", at=t(9)
    ) == cloned


def _svc_va_content(**overrides: object) -> ch.ListingContent:
    defaults: dict[str, object] = {
        "category_id": "MLU465187",
        "title": "Polerón Niño Azul",
        "description": "Polerón de algodón",
        "attributes": {"color": "azul"},
        "variation_attributes": {
            "sku-1": {"COLOR": "Azul Marino", "SIZE": "Talle 10"},
            "sku-2": {"COLOR": "Negro", "SIZE": "Talle 12"},
        },
    }
    defaults.update(overrides)
    return ch.ListingContent(**defaults)  # type: ignore[arg-type]


def test_create_and_update_draft_preserve_variation_attributes() -> None:
    """服务创建/编辑草稿原样保留每 SKU 变体组合；未知 SKU 引用在持久化前拒绝。"""
    command, query, store = service_pair()
    editor = ctx_for(Role.EDITOR)
    members = (make_member("sku-1"), make_member("sku-2"))
    draft = command.create_plan_draft(
        editor, plan_id="plan-va", channel_account_key="ml-main-01", product_key="prod-1",
        source_revision_id="rev-9", listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=members, content=_svc_va_content(), adapter_version="mercado.adapter.v1",
        rules_version="rules.v3", schema_version="mercado.publish.v1",
        hero_version_refs=("hero-v1",), created_at=t(1),
    )
    assert store.get_plan("plan-va") == draft
    assert draft.content.variation_attributes == {
        "sku-1": {"COLOR": "Azul Marino", "SIZE": "Talle 10"},
        "sku-2": {"COLOR": "Negro", "SIZE": "Talle 12"},
    }
    # 只改验证（不动内容）→ 组合原样保留。
    checks = ch.PlanValidation()
    for name in ("category_schema", "prices_set", "final_preflight"):
        checks = checks.append(ch.PlanCheck(check=name, ok=True, checked_at=t(3)))
    updated = command.update_plan_draft(editor, plan_id="plan-va", validation=checks, at=t(4))
    assert updated.content.variation_attributes == draft.content.variation_attributes
    assert query.get_plan(editor, "plan-va") == updated
    # 全量替换内容（新组合）→ 持久化为新草稿内容。
    replaced = command.update_plan_draft(
        editor, plan_id="plan-va",
        content=_svc_va_content(
            title="Polerón Azul Marino",
            variation_attributes={"sku-1": {"COLOR": "Verde"}, "sku-2": {"COLOR": "Negro"}},
        ),
        at=t(5),
    )
    assert store.get_plan("plan-va") == replaced
    assert replaced.content.variation_attributes == {
        "sku-1": {"COLOR": "Verde"}, "sku-2": {"COLOR": "Negro"}
    }


def test_create_plan_draft_rejects_variation_attributes_outside_members() -> None:
    """引用非 member SKU 的组合在服务持久化前被领域校验拒绝（零写入）。"""
    command, _, store = service_pair()
    editor = ctx_for(Role.EDITOR)
    with pytest.raises(InvalidArgumentError) as exc:
        command.create_plan_draft(
            editor, plan_id="plan-bad-va", channel_account_key="ml-main-01",
            product_key="prod-1", source_revision_id="rev-9",
            listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
            members=(make_member("sku-1"),),
            content=_svc_va_content(variation_attributes={
                "sku-1": {"COLOR": "Azul"}, "sku-9": {"SIZE": "M"}
            }),
            adapter_version="mercado.adapter.v1", rules_version="rules.v3",
            schema_version="mercado.publish.v1", hero_version_refs=("hero-v1",),
            created_at=t(1),
        )
    assert exc.value.details == {
        "field": "variation_attributes", "reason": "unknown_internal_sku"
    }
    assert store.get_plan("plan-bad-va") is None  # 零写入


def test_confirm_and_clone_keep_variation_attributes() -> None:
    """确认冻结与克隆保留变体组合；确认后内容冻结不可改写（服务层）。"""
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    members = (make_member("sku-1"), make_member("sku-2"))
    draft = command.create_plan_draft(
        publisher, plan_id="plan-vac", channel_account_key="ml-main-01", product_key="prod-1",
        source_revision_id="rev-9", listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=members, content=_svc_va_content(), adapter_version="mercado.adapter.v1",
        rules_version="rules.v3", schema_version="mercado.publish.v1",
        hero_version_refs=("hero-v1",), created_at=t(1),
    )
    checks = ch.PlanValidation()
    for name in ("category_schema", "prices_set", "final_preflight"):
        checks = checks.append(ch.PlanCheck(check=name, ok=True, checked_at=t(3)))
    command.update_plan_draft(publisher, plan_id="plan-vac", validation=checks, at=t(4))
    payload_doc = {"title": "Polerón Azul", "members": [m.internal_sku for m in members],
                   "publish": True}
    result = command.confirm_plan(publisher, plan_id="plan-vac", payload_document=payload_doc, at=t(6))
    assert result.plan.status is ch.ListingPlanStatus.CONFIRMED
    assert result.plan.content.variation_attributes == draft.content.variation_attributes
    assert store.get_plan("plan-vac").content.variation_attributes == draft.content.variation_attributes
    # 确认后内容冻结（update 拒绝）。
    with pytest.raises(InvalidStateError):
        command.update_plan_draft(
            publisher, plan_id="plan-vac",
            content=_svc_va_content(variation_attributes={
                "sku-1": {"COLOR": "Rojo"}, "sku-2": {"COLOR": "Negro"}
            }),
            at=t(7),
        )
    # 克隆保留组合；克隆为新草稿且内容一致。
    clone = command.clone_plan(publisher, plan_id="plan-vac", new_plan_id="plan-vac-clone", at=t(8))
    assert clone.content.variation_attributes == draft.content.variation_attributes
    assert clone.frozen_payload is None
    assert store.get_plan("plan-vac").content.variation_attributes == draft.content.variation_attributes


# ---------------------------------------------------------------------------
# 3. 确认并发布（持久化 Submission + Job；幂等）
# ---------------------------------------------------------------------------


def _assert_per_listing_documents(
    plan: ch.ListingPlan,
    submissions: Sequence[ch.Submission],
    *,
    members: Sequence[ch.PlanMember],
    docs: dict[str, dict[str, object]],
) -> None:
    """断言逐 Listing 冻结：每个 Submission 只携带自己的子文档，不串线。"""
    by_listing = {s.listing_key: s for s in submissions}
    # 计划冻结的是**整组清单**（含 SKU 归属 + 顺序；多 Listing 时不是任何单文档）。
    expected_manifest = ch.ComposedPlanPayloads.per_sku(
        [(m.internal_sku, docs[m.internal_sku]) for m in members]
    )
    assert plan.frozen_payload is not None
    assert plan.frozen_payload.payload_bytes == ch.canonical_json_bytes(
        ch.compose_plan_freeze_document(expected_manifest.items)
    )
    for member in members:
        listing_key = f"lst-{plan.plan_id}-{member.internal_sku}"
        submission = by_listing[listing_key]
        assert submission.payload.payload_bytes == ch.canonical_json_bytes(
            docs[member.internal_sku]
        )


def test_confirm_plan_persists_plan_listing_submission_job() -> None:
    command, query, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    result, _ = confirm_scenario(store, publisher, plan_id="plan-c1")
    plan = result.plan
    assert plan.status is ch.ListingPlanStatus.CONFIRMED
    assert plan.frozen_payload is not None
    (submission,) = result.submissions
    (job,) = result.jobs
    assert submission.status is ch.SubmissionStatus.QUEUED
    assert submission.operation is ch.SubmissionOperation.PUBLISH
    assert submission.payload.payload_sha256 == plan.frozen_payload.payload_sha256
    assert job.job_type == "channel.publish" and job.status is ch.JobStatus.PENDING
    listing = store.get_listing("ml-main-01", submission.listing_key)
    assert listing is not None
    assert listing.created_from_plan_id == "plan-c1"
    assert listing.external_listing_id is None
    assert store.get_submission(submission.submission_id) == submission
    assert store.get_job(job.job_id) == job
    # Browser/CLI 不等待平台 IO：只有持久化状态，无任何渠道调用。


def test_confirm_per_sku_mode_creates_one_submission_per_member() -> None:
    """多成员 per-sku 计划：每个 Listing/Submission/Job 一份，且每个 Submission
    冻结并携带自己的渠道文档（两个 SKU 的 title/price/quantity 不串线）。"""
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    members = (make_member("sku-a"), make_member("sku-b", price=9990))
    docs = {
        "sku-a": {
            "title": "Polerón Azul Marino", "price_clp": 10990,
            "quantity": 5, "pictures": ["img-a-1", "img-a-2"],
        },
        "sku-b": {
            "title": "Polerón Negro Rayado", "price_clp": 9990,
            "quantity": 2, "pictures": ["img-b-1"],
        },
    }
    result, _ = confirm_scenario(
        store, publisher, plan_id="plan-multi",
        mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        members=members,
        payloads=ch.ComposedPlanPayloads.per_sku(
            [(member.internal_sku, docs[member.internal_sku]) for member in members]
        ),
        price_amount=10990,
    )
    assert len(result.submissions) == 2 and len(result.jobs) == 2
    assert {s.listing_key for s in result.submissions} == {
        "lst-plan-multi-sku-a", "lst-plan-multi-sku-b"
    }
    for submission in result.submissions:
        listing = store.get_listing("ml-main-01", submission.listing_key)
        assert listing is not None and len(listing.members) == 1
        assert submission.status is ch.SubmissionStatus.QUEUED
    _assert_per_listing_documents(
        result.plan, result.submissions, members=members, docs=docs
    )
    # 两个子文档逐字节不同（不再复用同一 payload），且与整组清单不同：
    sub_a = next(s for s in result.submissions if s.listing_key.endswith("sku-a"))
    sub_b = next(s for s in result.submissions if s.listing_key.endswith("sku-b"))
    assert sub_a.payload.payload_bytes != sub_b.payload.payload_bytes
    assert sub_a.payload.payload_bytes != result.plan.frozen_payload.payload_bytes
    # 每个 Job 只引用自己的 Submission（其携带该 SKU 的冻结文档）：
    for submission, job in zip(result.submissions, result.jobs):
        assert job.submission_id == submission.submission_id


def test_confirm_plan_replay_is_idempotent_single_job() -> None:
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    result, _ = confirm_scenario(store, publisher, plan_id="plan-dup")
    doc = {"title": "Polerón Azul", "members": [{"sku": "sku-1", "price_clp": 10990}], "publish": True}
    replay = command.confirm_plan(publisher, plan_id="plan-dup", payload_document=doc, at=t(9))
    assert replay.submissions[0].submission_id == result.submissions[0].submission_id
    assert replay.jobs[0].job_id == result.jobs[0].job_id
    pending = [j for j in store.list_jobs_for_submission(result.submissions[0].submission_id)
               if j.status is ch.JobStatus.PENDING]
    assert len(pending) == 1  # 重复点击/重放只保留一个 Job
    # payload 漂移 → Conflict（禁止覆盖已冻结 payload）。
    with pytest.raises(ConflictError):
        command.confirm_plan(publisher, plan_id="plan-dup",
                             payload_document={"title": "Changed", "publish": True}, at=t(9))


def test_confirm_requires_validated_plan() -> None:
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    # 未含全绿验证的计划不可确认（冻结合同在 confirm 处 fail-closed）。
    draft = command.create_plan_draft(
        publisher, plan_id="plan-nv", channel_account_key="ml-main-01", product_key="prod-1",
        source_revision_id="rev-9", listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(make_member(),), content=make_content(), adapter_version="a",
        rules_version="r", schema_version="mercado.publish.v1", hero_version_refs=("hero-v1",),
        created_at=t(1),
    )
    assert draft.status is ch.ListingPlanStatus.DRAFT
    with pytest.raises(InvalidStateError):
        command.confirm_plan(publisher, plan_id="plan-nv", payload_document={"x": 1}, at=t(2))


# ---------------------------------------------------------------------------
# 4. 取消
# ---------------------------------------------------------------------------


def test_cancel_submission_cancels_pending_jobs_only_for_unsent() -> None:
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    result, _ = confirm_scenario(store, publisher, plan_id="plan-x1")
    submission_id = result.submissions[0].submission_id
    action = command.cancel_submission(publisher, submission_id=submission_id,
                                       reason="user decision", at=t(7))
    assert action.submission.status is ch.SubmissionStatus.CANCELED
    assert action.submission.canceled_by == publisher.actor
    (job,) = action.jobs
    assert job.status is ch.JobStatus.CANCELED
    assert store.get_submission(submission_id).status is ch.SubmissionStatus.CANCELED
    # 二次取消 → InvalidStateError（终态）。
    with pytest.raises(InvalidStateError):
        command.cancel_submission(publisher, submission_id=submission_id, reason="again", at=t(8))


def test_sending_unknown_succeeded_not_cancellable() -> None:
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    result, _ = confirm_scenario(store, publisher, plan_id="plan-x2")
    base = result.submissions[0]
    # 直接构造已发送/已成功状态的 Submission（模拟 Worker 结果）：
    sending = base.send_started(at=t(6))
    store.save_submission(sending, expected_status=ch.SubmissionStatus.QUEUED)
    with pytest.raises(InvalidStateError):
        command.cancel_submission(publisher, submission_id=base.submission_id,
                                  reason="late", at=t(7))
    unknown = sending.mark_unknown(_make_unknown_attempt(sending, t(6), t(7)))
    store.save_submission(unknown, expected_status=ch.SubmissionStatus.SENDING)
    with pytest.raises(InvalidStateError):
        command.cancel_submission(publisher, submission_id=base.submission_id,
                                  reason="late", at=t(8))
    succeeded = unknown.reconcile_start(at=t(8)).reconcile_succeeded(
        _make_reconcile_success_attempt(unknown, t(8), t(9))
    )
    store.save_submission(succeeded, expected_status=ch.SubmissionStatus.UNKNOWN)
    with pytest.raises(InvalidStateError):
        command.cancel_submission(publisher, submission_id=base.submission_id,
                                  reason="late", at=t(10))


def _make_unknown_attempt(submission: ch.Submission, started: dt.datetime, finished: dt.datetime) -> ch.SubmissionAttempt:
    return ch.SubmissionAttempt(
        attempt_id=f"{submission.submission_id}.att.1",
        submission_id=submission.submission_id,
        sequence=1,
        kind=ch.AttemptKind.SEND,
        outcome=ch.AttemptOutcome.UNKNOWN,
        started_at=started,
        finished_at=finished,
        exchange=ch.SanitizedExchange(request_headers={}, occurred_at=finished),
        uncertain_reason=ch.UncertainReason.RESPONSE_LOST,
    )


def _make_reconcile_success_attempt(submission: ch.Submission, started: dt.datetime, finished: dt.datetime) -> ch.SubmissionAttempt:
    return ch.SubmissionAttempt(
        attempt_id=f"{submission.submission_id}.att.2",
        submission_id=submission.submission_id,
        sequence=2,
        kind=ch.AttemptKind.RECONCILE,
        outcome=ch.AttemptOutcome.SUCCEEDED,
        started_at=started,
        finished_at=finished,
        exchange=ch.SanitizedExchange(request_headers={}, occurred_at=finished),
    )


def test_cancel_plan_full_and_partial() -> None:
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    # 单 Submission（全部未发送）→ 计划 CANCELED。
    result, _ = confirm_scenario(store, publisher, plan_id="plan-cc1")
    plan = command.cancel_plan(publisher, plan_id="plan-cc1", reason="change of plan", at=t(8))
    assert plan.status is ch.ListingPlanStatus.CANCELED
    assert store.get_submission(result.submissions[0].submission_id).status is ch.SubmissionStatus.CANCELED
    # 多 Submission 且有一个已进入 SENDING → PARTIALLY_CANCELED（不可取消项保留）。
    store2 = make_store_with_account()
    svc2 = ChannelCommandService(store=store2, write_gate=AllowWriteGate())
    ctx2 = ctx_with_capabilities(
        Capability.READ, Capability.PRODUCT_WRITE, Capability.PRICING_WRITE,
        Capability.CHANNEL_PUBLISH, actor="alice",
    )
    result2, _ = confirm_scenario(
        store2, ctx2, plan_id="plan-cc2", mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        members=(make_member("sku-a"), make_member("sku-b", price=9990)),
    )
    subs = {s.listing_key: s for s in result2.submissions}
    in_flight = subs["lst-plan-cc2-sku-a"].send_started(at=t(7))
    store2.save_submission(in_flight, expected_status=ch.SubmissionStatus.QUEUED)
    job_a = next(j for j in store2.list_jobs_for_submission(in_flight.submission_id))
    store2.save_job(job_a.start(at=t(7)), expected_status=ch.JobStatus.PENDING)
    plan2 = svc2.cancel_plan(ctx2, plan_id="plan-cc2", reason="stop the rest", at=t(8))
    assert plan2.status is ch.ListingPlanStatus.PARTIALLY_CANCELED
    assert store2.get_submission(subs["lst-plan-cc2-sku-b"].submission_id).status \
        is ch.SubmissionStatus.CANCELED
    assert store2.get_submission(in_flight.submission_id).status is ch.SubmissionStatus.SENDING
    # 再次取消（已发送项收敛为终态后可全量取消）。
    done = in_flight.succeed(
        ch.SubmissionAttempt(
            attempt_id=f"{in_flight.submission_id}.att.1", submission_id=in_flight.submission_id,
            sequence=1, kind=ch.AttemptKind.SEND, outcome=ch.AttemptOutcome.SUCCEEDED,
            started_at=t(7), finished_at=t(9),
            exchange=ch.SanitizedExchange(request_headers={}, occurred_at=t(9)),
        )
    )
    job_running = store2.get_job(job_a.job_id)
    store2.finalize_execution(submission=done, job=job_running.succeed(at=t(9)))
    plan3 = svc2.cancel_plan(ctx2, plan_id="plan-cc2", reason="wrap up", at=t(10))
    assert plan3.status is ch.ListingPlanStatus.CANCELED


def test_confirm_plan_replay_after_terminal_publish_creates_no_second_job() -> None:
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    result, _ = confirm_scenario(store, publisher, plan_id="plan-done")
    base = result.submissions[0]
    # 模拟该 Submission 已成功（终态 + Job 终态）。
    sending = base.send_started(at=t(6))
    store.save_submission(sending, expected_status=ch.SubmissionStatus.QUEUED)
    (job,) = store.list_jobs_for_submission(base.submission_id)
    store.save_job(job.start(at=t(6)), expected_status=ch.JobStatus.PENDING)
    done = sending.succeed(
        ch.SubmissionAttempt(
            attempt_id=f"{base.submission_id}.att.1", submission_id=base.submission_id,
            sequence=1, kind=ch.AttemptKind.SEND, outcome=ch.AttemptOutcome.SUCCEEDED,
            started_at=t(6), finished_at=t(7),
            exchange=ch.SanitizedExchange(request_headers={}, occurred_at=t(7)),
        )
    )
    store.finalize_execution(submission=done, job=store.get_job(job.job_id).succeed(at=t(7)))
    # 已执行后的重复确认（同 payload 幂等）不产生第二个 Job/不二次发送。
    doc = {"title": "Polerón Azul", "members": [{"sku": "sku-1", "price_clp": 10990}],
           "publish": True}
    replay = command.confirm_plan(publisher, plan_id="plan-done", payload_document=doc, at=t(9))
    assert replay.submissions[0].submission_id == base.submission_id
    assert replay.submissions[0].status is ch.SubmissionStatus.SUCCEEDED
    jobs = store.list_jobs_for_submission(base.submission_id)
    assert len(jobs) == 1
    assert jobs[0].status is ch.JobStatus.SUCCEEDED


# ---------------------------------------------------------------------------
# 3b. 逐 Listing payload 集合（S7-01w）：整组冻结 / 重放幂等 / 漂移 fail-closed
# ---------------------------------------------------------------------------


def _confirm_per_sku_pair(
    command: ChannelCommandService,
    publisher: ExecutionContext,
    *,
    plan_id: str,
    docs: dict[str, dict[str, object]],
) -> tuple[ch.ListingPlan, tuple[ch.Submission, ...], tuple[ch.Job, ...]]:
    """创建 2 成员 per-sku 草稿并确认（逐 Listing payload 集）；返回 (plan, submissions, jobs)。"""
    members = (make_member("sku-a", price=10990), make_member("sku-b", price=9990))
    for member in members:
        set_price(command, publisher, sku=member.internal_sku, amount=member.price_clp, at=t(5))
    create_validated_draft(
        command, publisher, plan_id=plan_id,
        mode=ch.ListingMode.ONE_LISTING_PER_SKU, members=members,
    )
    result = command.confirm_plan(
        publisher, plan_id=plan_id,
        payloads=ch.ComposedPlanPayloads.per_sku(
            [(m.internal_sku, docs[m.internal_sku]) for m in members]
        ),
        at=t(6),
    )
    return result.plan, result.submissions, result.jobs


def test_confirm_payload_set_replay_is_idempotent_within_group() -> None:
    """同一计划 + 同一整组重放 → 返回既有 Submission/Job，不产生第二个 Job。"""
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    docs = {
        "sku-a": {"title": "Azul", "price_clp": 10990, "quantity": 5},
        "sku-b": {"title": "Negro", "price_clp": 9990, "quantity": 2},
    }
    plan, submissions, jobs = _confirm_per_sku_pair(
        command, publisher, plan_id="plan-set-idem", docs=docs
    )
    assert len(submissions) == 2 and len(jobs) == 2
    replay = command.confirm_plan(
        publisher, plan_id="plan-set-idem",
        payloads=ch.ComposedPlanPayloads.per_sku(
            [(m.internal_sku, docs[m.internal_sku]) for m in plan.members]
        ),
        at=t(9),
    )
    assert [s.submission_id for s in replay.submissions] == [s.submission_id for s in submissions]
    assert [j.job_id for j in replay.jobs] == [j.job_id for j in jobs]
    pending_total = sum(
        1 for s in store.list_submissions_for_plan("plan-set-idem")
        for j in store.list_jobs_for_submission(s.submission_id)
        if j.status is ch.JobStatus.PENDING
    )
    assert pending_total == 2  # 重放不产生第三个/第四个 Job


def test_confirm_payload_set_subdocument_drift_conflicts_without_partial_jobs() -> None:
    """整组中任一子文档漂移 → Conflict（计划冻结清单 hash 不同）；任何已存在行
    与开放 Job 保持原样，绝不产生半批新 Job。"""
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    docs = {
        "sku-a": {"title": "Azul", "price_clp": 10990, "quantity": 5},
        "sku-b": {"title": "Negro", "price_clp": 9990, "quantity": 2},
    }
    plan, submissions, _ = _confirm_per_sku_pair(
        command, publisher, plan_id="plan-set-drift", docs=docs
    )
    before_submissions = [s.submission_id for s in submissions]
    before_jobs = sorted(j.job_id for s in submissions
                         for j in store.list_jobs_for_submission(s.submission_id))
    drifted = {
        "sku-a": {"title": "Azul Marino", "price_clp": 10990, "quantity": 5},
        "sku-b": docs["sku-b"],
    }
    with pytest.raises(ConflictError) as exc:
        command.confirm_plan(
            publisher, plan_id="plan-set-drift",
            payloads=ch.ComposedPlanPayloads.per_sku(
                [(m.internal_sku, drifted[m.internal_sku]) for m in plan.members]
            ),
            at=t(9),
        )
    assert exc.value.details == {"field": "payloads", "reason": "content_drift"}
    # 零新增：行身份与 Job 数量不变（任一漂移都不能产生半批）。
    assert [s.submission_id for s in store.list_submissions_for_plan("plan-set-drift")] == \
        before_submissions
    assert sorted(j.job_id for s in store.list_submissions_for_plan("plan-set-drift")
                  for j in store.list_jobs_for_submission(s.submission_id)) == before_jobs


def _snapshot_confirm_rows(
    store: FakeChannelStore, plan_id: str, account_key: str = "ml-main-01"
) -> tuple[frozenset[tuple[str, str]], frozenset[tuple[str, str]], frozenset[tuple[str, str]]]:
    """确认路径行快照（身份集合）：(Listings, Submissions, Jobs)，用于原子性比对。"""
    listings = frozenset(
        (row.channel_account_key, row.listing_key)
        for row in store.list_listings_for_account(account_key)
    )
    plan_submissions = store.list_submissions_for_plan(plan_id)
    submissions = frozenset(
        (row.submission_id, row.listing_key) for row in plan_submissions
    )
    jobs = frozenset(
        (job.job_id, job.submission_id)
        for row in plan_submissions
        for job in store.list_jobs_for_submission(row.submission_id)
    )
    return listings, submissions, jobs


def test_confirm_payload_set_drift_fails_before_filling_missing_listing() -> None:
    """原子性定向反例：第一个派生 Listing/Submission 缺失、第二个既有 Submission
    payload 漂移 → 预检先失败，零新增 Listing/Submission/Job（绝不先补齐前项再
    抛错成半批）。"""
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    docs = {
        "sku-a": {"title": "Azul", "price_clp": 10990, "quantity": 5},
        "sku-b": {"title": "Negro", "price_clp": 9990, "quantity": 2},
    }
    plan, submissions, jobs = _confirm_per_sku_pair(
        command, publisher, plan_id="plan-atom", docs=docs
    )
    assert len(submissions) == 2 and len(jobs) == 2
    listing_a, listing_b = (s.listing_key for s in submissions)  # 派生顺序：sku-a 在前
    sub_a_id = submissions[0].submission_id
    sub_b = store.get_submission(submissions[1].submission_id)
    job_a = store.get_job(jobs[0].job_id)
    # 制造崩溃收敛现场：第一个（sku-a）Listing/Submission/Job 全部缺失；第二个
    # （sku-b）既有 Submission 的 payload 被污染（数据完整性异常）。
    store._listings.pop(("ml-main-01", listing_a))
    store._submissions.pop(sub_a_id)
    store._jobs.pop(job_a.job_id)
    drifted = ch.Submission(
        submission_id=sub_b.submission_id,
        channel=sub_b.channel,
        channel_account_key=sub_b.channel_account_key,
        operation=sub_b.operation,
        listing_key=sub_b.listing_key,
        payload=make_payload({"title": "Drifted", "publish": True}),
        created_by=sub_b.created_by,
        created_at=sub_b.created_at,
        plan_id=sub_b.plan_id,
        source_revision_id=sub_b.source_revision_id,
    ).queue(at=t(7))
    store._submissions[sub_b.submission_id] = drifted
    before = _snapshot_confirm_rows(store, plan.plan_id)
    with pytest.raises(InvalidStateError) as exc:
        command.confirm_plan(
            publisher, plan_id="plan-atom",
            payloads=ch.ComposedPlanPayloads.per_sku(
                [(m.internal_sku, docs[m.internal_sku]) for m in plan.members]
            ),
            at=t(9),
        )
    assert exc.value.details == {
        "field": "submission", "reason": "submission_payload_drift"
    }
    # 集合完全不变：sku-a 未被打补、无任何新增 Listing/Submission/Job。
    assert _snapshot_confirm_rows(store, plan.plan_id) == before
    assert store.get_listing("ml-main-01", listing_a) is None
    assert store.get_submission(sub_a_id) is None
    assert store.get_job(job_a.job_id) is None


def test_confirm_payload_set_rejects_plan_submission_outside_derived() -> None:
    """计划既有 Submission 不归属任何派生 Listing → 预检 fail-closed、零写入。"""
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    docs = {
        "sku-a": {"title": "Azul", "price_clp": 10990},
        "sku-b": {"title": "Negro", "price_clp": 9990},
    }
    plan, submissions, _ = _confirm_per_sku_pair(
        command, publisher, plan_id="plan-rogue", docs=docs
    )
    base = submissions[0]
    rogue = ch.Submission(
        submission_id="sub-rogue",
        channel=base.channel,
        channel_account_key=base.channel_account_key,
        operation=ch.SubmissionOperation.PUBLISH,
        listing_key="lst-plan-rogue-outside",
        payload=make_payload({"title": "Rogue", "publish": True}),
        created_by=base.created_by,
        created_at=t(5),
        plan_id=plan.plan_id,
        source_revision_id=plan.source_revision_id,
    ).queue(at=t(6))
    store._submissions["sub-rogue"] = rogue
    before = _snapshot_confirm_rows(store, plan.plan_id)
    with pytest.raises(InvalidStateError) as exc:
        command.confirm_plan(
            publisher, plan_id="plan-rogue",
            payloads=ch.ComposedPlanPayloads.per_sku(
                [(m.internal_sku, docs[m.internal_sku]) for m in plan.members]
            ),
            at=t(9),
        )
    assert exc.value.details == {"field": "submission", "reason": "submission_not_derived"}
    assert _snapshot_confirm_rows(store, plan.plan_id) == before
    assert store.get_submission("sub-rogue") == rogue  # 原样保留（含失败前快照行）


def test_confirm_draft_payload_drift_keeps_plan_draft_and_zero_rows() -> None:
    """第二轮原子性反例：整组只读预检在**计划状态迁移之前**执行 —— DRAFT 计划
    第一个派生项（sku-a）缺失、第二个既有项（sku-b）payload 漂移时，失败调用后
    plan 仍为 DRAFT 且 Listing/Submission/Job 集合完全不变（绝不先把 DRAFT 改成
    CONFIRMED 再抛错、绝不补齐）。"""
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    members = (make_member("sku-a", price=10990), make_member("sku-b", price=9990))
    docs = {
        "sku-a": {"title": "Azul", "price_clp": 10990, "quantity": 5},
        "sku-b": {"title": "Negro", "price_clp": 9990, "quantity": 2},
    }
    plan = create_validated_draft(
        command, publisher, plan_id="plan-draft-atom",
        mode=ch.ListingMode.ONE_LISTING_PER_SKU, members=members,
    )
    assert plan.status is ch.ListingPlanStatus.DRAFT
    # 污染现场：sku-a（派生第一项）无任何行；sku-b 存在既有 Listing + QUEUED
    # Submission，但其 payload 与整组文档漂移（数据完整性异常）。
    listing_key_b = f"lst-{plan.plan_id}-sku-b"
    member_b = plan.members[1]
    existing_listing = ch.ChannelListing(
        listing_key=listing_key_b,
        channel=plan.channel,
        channel_account_key=plan.channel_account_key,
        listing_mode=plan.listing_mode,
        members=(
            ch.ListingMember(
                member_key=f"{listing_key_b}-{member_b.internal_sku}",
                product_key=plan.product_key,
                variant_key=member_b.variant_key,
                internal_sku=member_b.internal_sku,
                seller_sku=member_b.seller_sku,
            ),
        ),
        product_key=plan.product_key,
        source_revision_id=plan.source_revision_id,
        created_from_plan_id=plan.plan_id,
        created_by=publisher.actor,
        created_at=t(1),
    )
    store.save_listing(existing_listing)
    drifted = ch.Submission(
        submission_id=f"sub-{listing_key_b}",
        channel=plan.channel,
        channel_account_key=plan.channel_account_key,
        operation=ch.SubmissionOperation.PUBLISH,
        listing_key=listing_key_b,
        payload=make_payload({"title": "Drifted", "publish": True}),
        created_by=publisher.actor,
        created_at=t(2),
        plan_id=plan.plan_id,
        source_revision_id=plan.source_revision_id,
    ).queue(at=t(3))
    store.save_submission(drifted)
    before = _snapshot_confirm_rows(store, plan.plan_id)
    with pytest.raises(InvalidStateError) as exc:
        command.confirm_plan(
            publisher, plan_id=plan.plan_id,
            payloads=ch.ComposedPlanPayloads.per_sku(
                [(m.internal_sku, docs[m.internal_sku]) for m in members]
            ),
            at=t(6),
        )
    assert exc.value.details == {
        "field": "submission", "reason": "submission_payload_drift"
    }
    # 失败调用零变化：plan 仍 DRAFT；行集与调用前完全一致（sku-a 未补齐、无新 Job）。
    assert store.get_plan(plan.plan_id).status is ch.ListingPlanStatus.DRAFT
    assert _snapshot_confirm_rows(store, plan.plan_id) == before
    assert store.get_listing("ml-main-01", f"lst-{plan.plan_id}-sku-a") is None


def test_confirm_payload_set_sku_attribution_drift_rejected() -> None:
    """SKU 归属/顺序/覆盖漂移（换序、缺项、多成员混入）→ 稳定 invalid_argument，
    零 store IO（计划保持草稿）。"""
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    docs = {
        "sku-a": {"title": "Azul", "price_clp": 10990},
        "sku-b": {"title": "Negro", "price_clp": 9990},
    }
    members = (make_member("sku-a", price=10990), make_member("sku-b", price=9990))
    for member in members:
        set_price(command, publisher, sku=member.internal_sku, amount=member.price_clp, at=t(5))
    create_validated_draft(
        command, publisher, plan_id="plan-set-sku",
        mode=ch.ListingMode.ONE_LISTING_PER_SKU, members=members,
    )
    bad_inputs = [
        # 换序：sku-b 文档被归属到 sku-a 位置（跨 SKU 串线形态）
        [(m.internal_sku, docs[m.internal_sku]) for m in reversed(members)],
        # 缺一个成员
        [("sku-a", docs["sku-a"])],
        # 多一个未知成员
        [("sku-a", docs["sku-a"]), ("sku-b", docs["sku-b"]), ("sku-c", {"x": 1})],
        # 单文档旧调用（多 Listing 语义）
        None,
    ]
    for index, bad in enumerate(bad_inputs):
        with pytest.raises(InvalidArgumentError):
            if bad is None:
                command.confirm_plan(publisher, plan_id="plan-set-sku",
                                     payload_document={"title": "Unico"}, at=t(9))
            else:
                command.confirm_plan(publisher, plan_id="plan-set-sku",
                                     payloads=ch.ComposedPlanPayloads.per_sku(bad), at=t(9))
    assert store.get_plan("plan-set-sku").status is ch.ListingPlanStatus.DRAFT  # 零写入
    assert store.list_submissions_for_plan("plan-set-sku") == ()


def test_confirm_single_document_fail_closed_for_multi_member_per_sku() -> None:
    """多成员 one_listing_per_sku 传单文档 → fail-closed（绝不复制到多个 Submission）。"""
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    members = (make_member("sku-a"), make_member("sku-b", price=9990))
    for member in members:
        set_price(command, publisher, sku=member.internal_sku, amount=10990, at=t(5))
    create_validated_draft(
        command, publisher, plan_id="plan-single-doc",
        mode=ch.ListingMode.ONE_LISTING_PER_SKU, members=members,
    )
    with pytest.raises(InvalidArgumentError) as exc:
        command.confirm_plan(
            publisher, plan_id="plan-single-doc",
            payload_document={"title": "Una sola", "publish": True},
            at=t(6),
        )
    assert exc.value.details == {"field": "payload_document", "reason": "payload_set_required"}
    assert store.get_plan("plan-single-doc").status is ch.ListingPlanStatus.DRAFT
    assert store.list_submissions_for_plan("plan-single-doc") == ()
    # 同一计划改用逐 Listing payload 集 → 正常确认（每个 SKU 一份）。
    result = command.confirm_plan(
        publisher, plan_id="plan-single-doc",
        payloads=ch.ComposedPlanPayloads.per_sku(
            [(m.internal_sku, {"title": f"Doc-{m.internal_sku}", "publish": True})
             for m in members]
        ),
        at=t(7),
    )
    assert len(result.submissions) == 2
    assert [s.listing_key for s in result.submissions] == [
        "lst-plan-single-doc-sku-a", "lst-plan-single-doc-sku-b"
    ]


def test_confirm_variations_payload_set_and_single_listing_hash_compat() -> None:
    """payload 集形式与旧单文档调用在单 Listing 语义下互相兼容：
    - variations：恰好一项且无 SKU；计划冻结 == Submission 文档 == freeze(doc)。
    - per-sku 单成员旧调用：冻结 hash 语义不变（plan.frozen_payload == 子文档）。"""
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    # variations + payload 集（单一项无归属）。
    members = (make_member("sku-1"), make_member("sku-2", price=11990))
    for member in members:
        set_price(command, publisher, sku=member.internal_sku, amount=10990, at=t(5))
    create_validated_draft(
        command, publisher, plan_id="plan-var-set",
        mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS, members=members,
    )
    doc = {"title": "Polerón con Variaciones", "publish": True}
    result = command.confirm_plan(
        publisher, plan_id="plan-var-set", payloads=ch.ComposedPlanPayloads.single(doc), at=t(6)
    )
    (submission,) = result.submissions
    assert result.plan.frozen_payload is not None
    assert submission.payload.payload_bytes == ch.canonical_json_bytes(doc)
    assert result.plan.frozen_payload.payload_bytes == ch.canonical_json_bytes(doc)
    # variations payload 集不允许 SKU 归属 / 多项。
    create_validated_draft(
        command, ctx_for(Role.PUBLISHER), plan_id="plan-var-bad",
        mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS, members=members,
    )
    with pytest.raises(InvalidArgumentError) as exc:
        command.confirm_plan(
            publisher, plan_id="plan-var-bad",
            payloads=ch.ComposedPlanPayloads([
                ch.ListingPayload(internal_sku="sku-1", document={"x": 1}),
            ]),
            at=t(6),
        )
    assert exc.value.details["reason"] == "payload_sku_mismatch"
    with pytest.raises(InvalidArgumentError) as exc:
        command.confirm_plan(
            publisher, plan_id="plan-var-bad",
            payloads=ch.ComposedPlanPayloads.per_sku(
                [("sku-1", {"x": 1}), ("sku-2", {"y": 2})]
            ),
            at=t(6),
        )
    assert exc.value.details["reason"] == "payload_count_mismatch"
    assert store.get_plan("plan-var-bad").status is ch.ListingPlanStatus.DRAFT
    # per-sku 单成员旧单文档调用：计划冻结与 Submission 文档一致（hash 兼容）。
    result2, _ = confirm_scenario(
        store, publisher, plan_id="plan-per-sku-one",
        mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        members=(make_member("sku-1"),),
    )
    (sub2,) = result2.submissions
    assert result2.plan.frozen_payload is not None
    assert sub2.payload.payload_bytes == result2.plan.frozen_payload.payload_bytes


def test_confirm_requires_exactly_one_payload_input() -> None:
    """payload_document 与 payloads 必须二选一（都不给或都给 → invalid_argument）。"""
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    confirm_scenario(store, publisher, plan_id="plan-one-input")
    with pytest.raises(InvalidArgumentError) as exc:
        command.confirm_plan(publisher, plan_id="plan-one-input", at=t(7))
    assert exc.value.details == {"field": "payloads", "reason": "one_payload_input_expected"}
    with pytest.raises(InvalidArgumentError):
        command.confirm_plan(
            publisher, plan_id="plan-one-input",
            payload_document={"title": "A"}, payloads=ch.ComposedPlanPayloads.single({"title": "A"}),
            at=t(7),
        )


# ---------------------------------------------------------------------------
# 5. requeue / resubmit / reconcile
# ---------------------------------------------------------------------------


def test_requeue_blocked_submission_creates_new_job() -> None:
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    result, _ = confirm_scenario(store, publisher, plan_id="plan-rq")
    submission_id = result.submissions[0].submission_id
    submission = store.get_submission(submission_id)
    blocked = submission.block(reason="可分配库存不足", at=t(7))
    store.save_submission(blocked, expected_status=ch.SubmissionStatus.QUEUED)
    (old_job,) = store.list_jobs_for_submission(submission_id)
    store.save_job(old_job.cancel(by=publisher.actor, at=t(7)),
                   expected_status=ch.JobStatus.PENDING)
    action = command.requeue_submission(publisher, submission_id=submission_id, at=t(8))
    assert action.submission.status is ch.SubmissionStatus.QUEUED
    new_jobs = [j for j in action.jobs if j.status is ch.JobStatus.PENDING]
    assert len(new_jobs) == 1
    assert new_jobs[0].job_id != old_job.job_id
    # 重复 requeue（已 QUEUED + 开放 Job）幂等。
    replay = command.requeue_submission(publisher, submission_id=submission_id, at=t(9))
    assert len([j for j in replay.jobs if j.status is ch.JobStatus.PENDING]) == 1


def test_requeue_only_from_blocked() -> None:
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    result, _ = confirm_scenario(store, publisher, plan_id="plan-rq2")
    # 已取消（终态）不可 requeue；其它非 BLOCKED 状态一律拒绝（fail-closed）。
    canceled = command.cancel_submission(publisher,
                                         submission_id=result.submissions[0].submission_id,
                                         reason="r", at=t(7)).submission
    assert canceled.status is ch.SubmissionStatus.CANCELED
    with pytest.raises(InvalidStateError):
        command.requeue_submission(publisher, submission_id=canceled.submission_id, at=t(8))


def test_resubmit_only_from_failed_or_needs_review() -> None:
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    result, _ = confirm_scenario(store, publisher, plan_id="plan-rs")
    original = store.get_submission(result.submissions[0].submission_id)
    # 非终态不可重提。
    with pytest.raises(InvalidStateError):
        command.resubmit_submission(publisher, submission_id=original.submission_id, at=t(8))
    # FAILED → 新 Submission + Job；旧记录保持终态。
    sending = original.send_started(at=t(6))
    store.save_submission(sending, expected_status=ch.SubmissionStatus.QUEUED)
    failed = sending.fail(
        ch.SubmissionAttempt(
            attempt_id=f"{original.submission_id}.att.1", submission_id=original.submission_id,
            sequence=1, kind=ch.AttemptKind.SEND, outcome=ch.AttemptOutcome.FAILED,
            started_at=t(6), finished_at=t(7),
            exchange=ch.SanitizedExchange(request_headers={}, occurred_at=t(7)),
            error=ch.ChannelError(
                kind=ch.ChannelFailureKind.LISTING, message="validated no-side-effect rejection",
                no_remote_side_effect=True,
            ),
        )
    )
    (job,) = store.list_jobs_for_submission(original.submission_id)
    store.save_job(job.start(at=t(6)), expected_status=ch.JobStatus.PENDING)
    store.finalize_execution(submission=failed, job=store.get_job(job.job_id).fail(at=t(7)))
    with pytest.raises(InvalidStateError):
        command.reconcile_submission(publisher, submission_id=original.submission_id, at=t(8))
    action = command.resubmit_submission(publisher, submission_id=original.submission_id, at=t(9))
    renewed = action.submission
    assert renewed.submission_id != original.submission_id
    assert renewed.resubmits_submission_id == original.submission_id
    assert renewed.status is ch.SubmissionStatus.QUEUED
    assert renewed.payload == original.payload
    assert any(j.status is ch.JobStatus.PENDING for j in action.jobs)
    assert store.get_submission(original.submission_id).status is ch.SubmissionStatus.FAILED


def test_resubmit_rejects_unproven_send_failure() -> None:
    command, _, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    result, _ = confirm_scenario(store, publisher, plan_id="plan-rs-unproven")
    original = store.get_submission(result.submissions[0].submission_id)
    sending = original.send_started(at=t(6))
    store.save_submission(sending, expected_status=ch.SubmissionStatus.QUEUED)
    (job,) = store.list_jobs_for_submission(original.submission_id)
    store.save_job(job.start(at=t(6)), expected_status=ch.JobStatus.PENDING)
    failed = sending.fail(
        ch.SubmissionAttempt(
            attempt_id=f"{original.submission_id}.att.1", submission_id=original.submission_id,
            sequence=1, kind=ch.AttemptKind.SEND, outcome=ch.AttemptOutcome.FAILED,
            started_at=t(6), finished_at=t(7),
            exchange=ch.SanitizedExchange(request_headers={}, occurred_at=t(7)),
            error=ch.ChannelError(kind=ch.ChannelFailureKind.LISTING, message="unproven rejection"),
        )
    )
    store.finalize_execution(submission=failed, job=store.get_job(job.job_id).fail(at=t(7)))
    with pytest.raises(InvalidStateError, match="proven absence"):
        command.resubmit_submission(publisher, submission_id=original.submission_id, at=t(8))
    assert len(store.list_submissions_for_listing(original.channel_account_key, original.listing_key)) == 1


def test_reconcile_unknown_only_and_creates_reconcile_job() -> None:
    command, _, store = service_pair()
    ctx = ctx_with_capabilities(
        Capability.READ, Capability.CHANNEL_SYNC, Capability.PRODUCT_WRITE,
        Capability.PRICING_WRITE, Capability.CHANNEL_PUBLISH, actor="alice",
    )
    result, _ = confirm_scenario(store, ctx, plan_id="plan-rx")
    submission = store.get_submission(result.submissions[0].submission_id)
    # 只有 UNKNOWN 可发起对账。
    with pytest.raises(InvalidStateError):
        command.reconcile_submission(ctx, submission_id=submission.submission_id, at=t(8))
    sending = submission.send_started(at=t(6))
    store.save_submission(sending, expected_status=ch.SubmissionStatus.QUEUED)
    (job,) = store.list_jobs_for_submission(submission.submission_id)
    store.save_job(job.start(at=t(6)), expected_status=ch.JobStatus.PENDING)
    unknown = sending.mark_unknown(_make_unknown_attempt(sending, t(6), t(7)))
    store.finalize_execution(submission=unknown, job=store.get_job(job.job_id).mark_unknown(at=t(7)))
    viewer = ctx_for(Role.VIEWER)  # Viewer（channel.sync）可只读对账
    action = command.reconcile_submission(viewer, submission_id=submission.submission_id, at=t(9))
    assert action.submission.status is ch.SubmissionStatus.RECONCILING
    reconcile_jobs = [j for j in action.jobs if j.job_type == "channel.reconcile"
                      and j.status is ch.JobStatus.PENDING]
    assert len(reconcile_jobs) == 1


# ---------------------------------------------------------------------------
# 6. 售价与查询服务
# ---------------------------------------------------------------------------


def test_set_price_appends_and_dedupes() -> None:
    command, _, store = service_pair()
    editor = ctx_for(Role.EDITOR)
    set_price(command, editor, amount=10990, at=t(5))
    set_price(command, editor, amount=10990, at=t(5))  # 同内容幂等去重
    assert len(store.list_price_records("ml-main-01", "sku-1")) == 1
    set_price(command, ctx_for(Role.EDITOR), amount=11990, at=t(6))
    assert len(store.list_price_records("ml-main-01", "sku-1")) == 2
    assert store.list_price_records("ml-main-01", "sku-1")[-1].amount == 11990


@pytest.mark.parametrize('channel', [ch.Channel.MERCADO_LIBRE, ch.Channel.PARIS])
def test_packaging_price_uses_packaging_sku_validation_and_is_idempotent(channel) -> None:
    class SalesPackaging:
        def __init__(self, *, sku: str = "sku-1", active: bool = True,
                     revision: str = "rev-9") -> None:
            self.sku, self.active, self.revision = sku, active, revision

        def list(self, product_key: str, context: object) -> object:
            assert product_key == "prod-1"
            return {
                "items": [{
                    "packaging_id": "pack-6", "product_key": "prod-1", "units_per_sale": 6,
                    "internal_skus": [self.sku], "active": self.active, "version": 3,
                    "unit_basis_revision_id": self.revision,
                    "basis_evidence": {
                        "basis": "one inventory unit represents one item", "source": "user_confirmation",
                        "actor": "alice", "product_revision_id": "rev-9",
                        "confirmed_at": "2026-10-10T10:00:00+00:00",
                    },
                }],
                "current_product_revision_id": "rev-9",
                "unit_basis_blocked_reason": "unit_basis_unknown",
                "unit_basis_confirmation_required": True,
            }

    store = FakeChannelStore().seed(make_account(channel=channel))
    command = ChannelCommandService(
        store=store, write_gate=AllowWriteGate(), sales_packaging=SalesPackaging(),
    )
    editor = ctx_for(Role.EDITOR)
    kwargs = {
        "channel_account_key": "ml-main-01", "internal_sku": "sku-1", "amount": 9990,
        "occurred_at": t(5), "product_key": "prod-1", "packaging_id": "pack-6",
    }
    first = command.set_channel_price(editor, **kwargs)
    replay = command.set_channel_price(editor, **kwargs)
    assert first == replay
    assert first.amount == 9990 and first.packaging_id == "pack-6"
    assert store.list_price_records("ml-main-01", "sku-1") == (first,)
    assert store.list_plans_for_account("ml-main-01") == ()


@pytest.mark.parametrize(
    "sales, sku",
    [
        ("wrong_sku", "sku-1"),
        ("stale_revision", "sku-1"),
        ("inactive", "sku-1"),
    ],
)
@pytest.mark.parametrize('channel', [ch.Channel.MERCADO_LIBRE, ch.Channel.PARIS])
def test_packaging_price_rejects_wrong_sku_and_stale_or_inactive_packaging(sales: str, sku: str, channel) -> None:
    class SalesPackaging:
        def list(self, product_key: str, context: object) -> object:
            row_sku = "sku-other" if sales == "wrong_sku" else "sku-1"
            row_revision = "rev-8" if sales == "stale_revision" else "rev-9"
            return {
                "items": [{
                    "packaging_id": "pack-6", "product_key": "prod-1", "units_per_sale": 6,
                    "internal_skus": [row_sku], "active": sales != "inactive", "version": 3,
                    "unit_basis_revision_id": row_revision,
                    "basis_evidence": {
                        "basis": "one inventory unit represents one item", "source": "user_confirmation",
                        "actor": "alice", "product_revision_id": "rev-9",
                        "confirmed_at": "2026-10-10T10:00:00+00:00",
                    },
                }],
                "current_product_revision_id": "rev-9",
                "unit_basis_blocked_reason": "unit_basis_unknown",
                "unit_basis_confirmation_required": True,
            }

    store = FakeChannelStore().seed(make_account(channel=channel))
    command = ChannelCommandService(store=store, write_gate=AllowWriteGate(), sales_packaging=SalesPackaging())
    with pytest.raises(InvalidArgumentError) as error:
        command.set_channel_price(
            ctx_for(Role.EDITOR), channel_account_key="ml-main-01", internal_sku=sku,
            amount=9990, occurred_at=t(5), product_key="prod-1", packaging_id="pack-6",
        )
    assert error.value.details["reason"] == "packaging_sku_mismatch"
    assert store.list_price_records("ml-main-01", sku) == ()


def test_keyed_price_command_fails_closed_without_receipt_port() -> None:
    command, _, store = service_pair()
    store.get_price_command_replay = None  # type: ignore[method-assign]
    with pytest.raises(InvalidStateError) as exc:
        command.set_channel_price(
            ctx_for(Role.EDITOR), channel_account_key="ml-main-01",
            internal_sku="sku-1", amount=10990,
        )
    assert exc.value.details["reason"] == "idempotency_unavailable"


def test_set_price_requires_pricing_write_and_enabled_account() -> None:
    command, _, store = service_pair()
    viewer = ctx_for(Role.VIEWER)
    with pytest.raises(PermissionDeniedError):
        command.set_channel_price(viewer, channel_account_key="ml-main-01",
                                  internal_sku="sku-1", amount=100, occurred_at=t(1))
    store2 = make_store_with_account(status=ch.ChannelAccountStatus.DISABLED)
    command2 = ChannelCommandService(store=store2, write_gate=AllowWriteGate())
    with pytest.raises(InvalidArgumentError):
        command2.set_channel_price(ctx_for(Role.EDITOR), channel_account_key="ml-main-01",
                                   internal_sku="sku-1", amount=100, occurred_at=t(1))


def test_query_service_views_and_not_found() -> None:
    command, query, store = service_pair()
    viewer = ctx_for(Role.VIEWER)
    no_read = ctx_with_capabilities(Capability.CHANNEL_PUBLISH)
    with pytest.raises(PermissionDeniedError):
        query.list_accounts(no_read)
    assert query.list_accounts(viewer)[0].channel_account_key == "ml-main-01"
    assert query.get_account(viewer, "ml-main-01").display_name == "Tienda Principal"
    with pytest.raises(NotFoundError):
        query.get_plan(viewer, "nope")
    with pytest.raises(NotFoundError):
        query.list_submissions_for_plan(viewer, "nope")
    with pytest.raises(NotFoundError):
        query.get_listing(viewer, "ml-main-01", "nope")
    with pytest.raises(NotFoundError):
        query.get_submission(viewer, "nope")
    with pytest.raises(NotFoundError):
        query.get_job(viewer, "nope")
    assert query.list_plans_for_account(viewer, "ml-main-01") == ()


def test_query_plan_listing_member_projection_is_exact_and_read_scoped() -> None:
    command, query, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    members = (make_member("sku-a"), make_member("sku-b"))
    result, _ = confirm_scenario(
        store, publisher, plan_id="plan-members-map",
        mode=ch.ListingMode.ONE_LISTING_PER_SKU, members=members,
    )
    viewer = ctx_for(Role.VIEWER)

    expected = dict(query.expected_listing_members_for_plan(viewer, result.plan.plan_id))
    assert set(expected) == {submission.listing_key for submission in result.submissions}
    assert {member.internal_sku for member in expected.values() if member is not None} == {
        "sku-a", "sku-b",
    }
    assert all(member is not None for member in expected.values())

    with pytest.raises(NotFoundError):
        query.expected_listing_members_for_plan(viewer, "missing-plan")
    with pytest.raises(PermissionDeniedError):
        query.expected_listing_members_for_plan(
            ctx_with_capabilities(Capability.CHANNEL_PUBLISH), result.plan.plan_id
        )


def test_query_store_drift_fails_closed() -> None:
    store = FakeChannelStore()
    store._plans["bad"] = object()  # type: ignore[assignment]
    query = ChannelQueryService(store=store)  # type: ignore[arg-type]
    with pytest.raises(InvalidStateError):
        query.get_plan(ctx_for(Role.VIEWER), "bad")


# --- S6-05A1 账号级只读窄面：list_listings/submissions/jobs/prices_for_account ---


def test_query_account_detail_lists_are_read_scoped_and_account_limited() -> None:
    """确认发布后，账号级只读窄面能按账号聚合 Listing/Submission/Job；缺 READ、
    脏 key、不存在账号都稳定失败，且不写数据（store 不变）。"""
    command, query, store = service_pair()
    publisher = ctx_for(Role.PUBLISHER)
    result, _ = confirm_scenario(store, publisher, plan_id="plan-1")
    assert result.plan.channel_account_key == "ml-main-01"
    submission_ids = {s.submission_id for s in result.submissions}
    job_ids = {j.job_id for j in result.jobs}
    viewer = ctx_for(Role.VIEWER)

    listings = query.list_listings_for_account(viewer, "ml-main-01")
    submissions = query.list_submissions_for_account(viewer, "ml-main-01")
    jobs = query.list_jobs_for_account(viewer, "ml-main-01")
    assert len(listings) == len(result.submissions)
    assert {s.submission_id for s in submissions} == submission_ids
    assert {j.job_id for j in jobs} == job_ids
    assert all(l.channel_account_key == "ml-main-01" for l in listings)
    # 其它账号/不存在账号不越界返回本账号行：
    assert query.list_listings_for_account(viewer, "other-acct") == ()
    assert query.list_submissions_for_account(viewer, "other-acct") == ()
    assert query.list_jobs_for_account(viewer, "other-acct") == ()
    # 缺 READ 一律拒绝：
    no_read = ctx_with_capabilities(Capability.CHANNEL_PUBLISH)
    for call in (
        lambda: query.list_listings_for_account(no_read, "ml-main-01"),
        lambda: query.list_submissions_for_account(no_read, "ml-main-01"),
        lambda: query.list_jobs_for_account(no_read, "ml-main-01"),
        lambda: query.list_prices_for_account(no_read, "ml-main-01"),
    ):
        with pytest.raises(PermissionDeniedError):
            call()
    # 脏 key 清洗失败（fail-closed，不回显输入值）：
    for call in (
        lambda: query.list_listings_for_account(viewer, " bad key "),
        lambda: query.list_submissions_for_account(viewer, " bad key "),
        lambda: query.list_jobs_for_account(viewer, " bad key "),
        lambda: query.list_prices_for_account(viewer, " bad key "),
    ):
        with pytest.raises(InvalidArgumentError):
            call()


def test_query_prices_for_account_is_account_scoped_and_stable() -> None:
    """list_prices_for_account 返回该账号全部售价历史（occurred_at 稳定排序），
    跨 SKU 聚合但不改单 SKU 追加语义。"""
    command, query, store = service_pair()
    editor = ctx_for(Role.EDITOR)
    set_price(command, editor, sku="sku-1", amount=10000, at=t(5))
    set_price(command, editor, sku="sku-2", amount=11000, at=t(6))
    set_price(command, editor, sku="sku-1", amount=12000, at=t(7))
    viewer = ctx_for(Role.VIEWER)
    rows = query.list_prices_for_account(viewer, "ml-main-01")
    assert [(r.internal_sku, r.amount) for r in rows] == [
        ("sku-1", 10000), ("sku-2", 11000), ("sku-1", 12000),
    ]
    assert query.list_prices_for_account(viewer, "other-acct") == ()


def test_query_account_detail_store_drift_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """账号级窄面逐项核验：Store 返回坏类型行 fail-closed（不回显输入值）。"""
    store = FakeChannelStore()
    query = ChannelQueryService(store=store)  # type: ignore[arg-type]
    viewer = ctx_for(Role.VIEWER)
    bad = (object(),)  # 坏类型行：store 方法返回但逐项类型核验失败
    cases = [
        ("list_listings_for_account", "listing"),
        ("list_submissions_for_account", "submission"),
        ("list_jobs_for_account", "job"),
        ("list_prices_for_account", "price"),
    ]
    for method, _kind in cases:
        monkeypatch.setattr(store, method, lambda _key: bad)
        with pytest.raises(InvalidStateError):
            getattr(query, method)(viewer, "ml-main-01")
        monkeypatch.undo()


# ---------------------------------------------------------------------------
# 7. Worker 执行单元级（service/worker 共享纯函数）
# ---------------------------------------------------------------------------


def test_gate_reasons_are_exported_stable_tokens() -> None:
    from commerce_ops.worker import SendBlockReason, SendGateScope, evaluate_send_gate

    assert SendBlockReason.STOCK_UNAVAILABLE.value == "stock_unavailable"
    assert SendGateScope.PLAN.value == "plan"
    # 通过门禁：账号启用 + 数量与价格匹配。
    gate = evaluate_send_gate(
        account=make_account(),
        submission=ch.Submission(
            submission_id="s1", channel=ch.Channel.MERCADO_LIBRE,
            channel_account_key="ml-main-01", operation=ch.SubmissionOperation.PUBLISH,
            listing_key="lst-1", payload=make_payload(), created_by="a", created_at=t(1),
            status=ch.SubmissionStatus.QUEUED, queued_at=t(2),
        ),
    )
    assert gate is None


def test_disabled_managed_grid_is_checked_in_plan_write_transaction(tmp_path) -> None:
    database = SQLiteDatabase(tmp_path / "disabled-size-grid.sqlite")
    database.migrate()
    conn = database.connect()
    try:
        conn.execute(
            "INSERT INTO size_grid_managed VALUES(?,?,?,?,?,?,0,1,?,?)",
            ("ml-main-01", "grid-disabled", "MLC158467", "TSHIRTS", "Tallas",
             "a" * 64, "test", t(1).isoformat()),
        )
    finally:
        conn.close()

    channel_store = SQLiteChannelStore(database)
    size_grid_store = SQLiteSizeGridManagementStore(database, AllowWriteGate())
    plan = validated_plan(
        "blocked-by-disabled-grid",
        content=make_content(attributes={"SIZE_GRID_ID": "grid-disabled"}),
    )
    with pytest.raises(ConflictError) as exc:
        channel_store.save_plan(
            plan,
            size_grid_guard=lambda connection: size_grid_store.assert_selection_enabled_in_transaction(
                connection, plan.channel_account_key, "grid-disabled"
            ),
        )
    assert exc.value.details["reason"] == "size_grid_disabled"
    assert channel_store.get_plan(plan.plan_id) is None

    # Unmanaged grids remain selectable, and the guard callback runs under the
    # repository's transaction before the plan snapshot is inserted.
    unmanaged = validated_plan(
        "unmanaged-grid-remains-selectable",
        content=make_content(attributes={"SIZE_GRID_ID": "legacy-unmanaged"}),
    )
    checked = []

    def allow_unmanaged(connection):
        assert connection.in_transaction
        checked.append(True)
        size_grid_store.assert_selection_enabled_in_transaction(
            connection, unmanaged.channel_account_key, "legacy-unmanaged"
        )
        raise RuntimeError("stop after proving the unmanaged selection check passed")

    with pytest.raises(RuntimeError, match="unmanaged selection check passed"):
        channel_store.save_plan(unmanaged, size_grid_guard=allow_unmanaged)
    assert checked == [True]
    assert channel_store.get_plan(unmanaged.plan_id) is None


def test_official_validation_diagnostic_is_read_only_and_scopes_failures_to_plan_skus() -> None:
    class Validator:
        def __init__(self):
            self.calls = []

        def validate(self, account, document):
            self.calls.append((account.channel_account_key, document))
            return {
                "ok": False, "http_status": 403, "exception_type": "HttpFailure",
                "identifier": "req_123", "cause_codes": ["invalid_payload"],
                "debug": "secret response body",
            }

    store = make_store_with_account()
    validator = Validator()
    command = ChannelCommandService(
        store=store, write_gate=AllowWriteGate(), payload_validator=validator,
    )
    editor = ctx_with_capabilities(
        Capability.READ, Capability.PRODUCT_WRITE, Capability.PRICING_WRITE,
        Capability.CHANNEL_PUBLISH,
    )
    members = (make_member("sku-a"), make_member("sku-b"))
    plan = create_validated_draft(
        command, editor, plan_id="official-diag", mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        members=members,
    )
    before = store.get_plan(plan.plan_id)
    payloads = ch.ComposedPlanPayloads(items=(
        ch.ListingPayload(internal_sku="sku-a", document={"title": "Item A"}),
        ch.ListingPayload(internal_sku="sku-b", document={"title": "Item B"}),
    ))
    reader = ctx_with_capabilities(Capability.READ, Capability.CHANNEL_SYNC)

    result = command.validate_official_payloads(reader, plan_id=plan.plan_id, payloads=payloads)

    assert [row["internal_sku"] for row in result] == ["sku-a", "sku-b"]
    assert all(row["internal_skus"] == [row["internal_sku"]] for row in result)
    assert all(row["http_status"] == 403 for row in result)
    assert all(row["cause_codes"] == ["invalid_payload"] for row in result)
    assert all(row["identifier"] == "req_123" for row in result)
    assert "secret response body" not in repr(result)
    assert len(validator.calls) == 2
    assert store.get_plan(plan.plan_id) == before
    assert store.list_submissions_for_plan(plan.plan_id) == ()
    assert store.list_jobs_for_account(plan.channel_account_key) == ()


def test_official_validation_diagnostic_requires_sync_before_calling_validator() -> None:
    class Validator:
        called = False

        def validate(self, account, document):
            self.called = True
            return {"ok": True}

    store = make_store_with_account()
    validator = Validator()
    command = ChannelCommandService(
        store=store, write_gate=AllowWriteGate(), payload_validator=validator,
    )
    editor = ctx_with_capabilities(
        Capability.READ, Capability.PRODUCT_WRITE, Capability.PRICING_WRITE,
    )
    plan = create_validated_draft(command, editor, plan_id="official-diag-cap")
    reader = ctx_with_capabilities(Capability.READ)
    with pytest.raises(PermissionDeniedError):
        command.validate_official_payloads(
            reader, plan_id=plan.plan_id, payload_document={"title": "Item"},
        )
    assert validator.called is False
    assert store.get_plan(plan.plan_id) == plan


def test_official_validation_user_product_family_exception_is_sanitized() -> None:
    class FamilyValidator:
        def validate_family(self, account, documents):
            error = RuntimeError("secret response body")
            error.details = {"http_status": 503, "cause_codes": ["family.unavailable"]}
            raise error

        def validate(self, account, document):
            raise AssertionError("item validator must not run after family failure")

    store = make_store_with_account()
    command = ChannelCommandService(
        store=store, write_gate=AllowWriteGate(), payload_validator=FamilyValidator(),
    )
    writer = ctx_with_capabilities(
        Capability.READ, Capability.PRODUCT_WRITE, Capability.PRICING_WRITE,
    )
    plan = create_validated_draft(command, writer, plan_id="official-diag-family")
    user_product_plan = dataclasses.replace(
        plan, account_config_snapshot={"publishing_model": "user_product"},
    )
    store.save_plan(user_product_plan)
    reader = ctx_with_capabilities(Capability.READ, Capability.CHANNEL_SYNC)
    result = command.validate_official_payloads(
        reader, plan_id=plan.plan_id, payload_document={"family_name": "Family"},
    )
    assert result[0]["exception_type"] == "RuntimeError"
    assert result[0]["http_status"] == 503
    assert result[0]["cause_codes"] == ["family.unavailable"]
    assert "secret response body" not in repr(result)


def test_confirm_reuses_official_validation_and_accepts_204_success() -> None:
    class Validator:
        calls = 0

        def validate(self, account, document):
            self.calls += 1
            return {"ok": True, "warnings": [], "http_status": 204}

    store = make_store_with_account()
    validator = Validator()
    command = ChannelCommandService(
        store=store, write_gate=AllowWriteGate(), payload_validator=validator,
    )
    publisher = ctx_with_capabilities(
        Capability.READ, Capability.PRODUCT_WRITE, Capability.CHANNEL_PUBLISH,
    )
    draft = create_validated_draft(command, publisher, plan_id="confirm-204")
    result = command.confirm_plan(
        publisher, plan_id=draft.plan_id,
        payload_document=_legacy_confirm_doc(draft.members), at=t(5),
    )
    assert result.plan.status is ch.ListingPlanStatus.CONFIRMED
    assert validator.calls == 1
