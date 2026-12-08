"""S6-04B 单 Worker 渠道执行循环测试（fake Adapter/Repository；无 IO / 无网络）。

覆盖（代表性正反例）：

- 成功发布：门禁通过 → 原子领取（Job RUNNING + Submission SENDING）→ Adapter
  收到**逐字节相同**的冻结 payload → SUCCEEDED + 外部 ID 回填 + 占用确认 + Job
  SUCCEEDED；不二次执行。
- 确定性执行顺序与每 SKU 串行（库存不足的后序同 SKU 提交被门禁阻断）。
- 更新（UPDATE）经 ``adapter.update`` 执行成功。
- 对账：found → SUCCEEDED（保留绑定身份 + 未知占用转确认）；无 external ID 的发布 →
  NEEDS_REVIEW 且不调用 Adapter；
  UNKNOWN 后 Worker 不再自动重发。
- 崩溃/重启恢复：对未确认发送 fail-safe 为 UNKNOWN（Attempt response_lost + 安全
  占用），不把不确定写重放；对账 Job 中断 → NEEDS_REVIEW。
- 发送前门禁：通过门禁不修改 payload；取消/非 QUEUED 的过期 PENDING Job 被取消
  且不触发渠道调用；维护只读门禁下 Worker 不领取。
- 发送 payload 与冻结一致、公开结构不含正文（attempt 脱敏快照）。

执行时间全部由调用方显式传入（``clock``/``at``），不做任何随机/时钟依赖。
"""

from __future__ import annotations

import datetime as dt

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.application.channel import services as svc_mod
from commerce_ops.application.channel.adapter import (
    ListingPublishResult,
    ListingStatusResult,
    ListingUpdateResult,
)
from commerce_ops.application.channel.services import ChannelCommandService
from commerce_ops.application.channel.plans import InventoryPolicy
from commerce_ops.adapters.channel.bridge import ChannelBridgeError
from commerce_ops.adapters.channel.mercado import MercadoChannelAdapterBridge
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidStateError,
    Role,
    Source,
    capabilities_for_role,
)
from commerce_ops.application.channel.services import OccupancyEffectKind
from commerce_ops.worker import ChannelWorker, build_occupancy_effects
from mercado_ops.adapters.v2 import MercadoChannelAdapter
from test_channel_services import (  # noqa: F401
    AllowWriteGate,
    DenyWriteGate,
    FakeAvailabilityPort,
    FakeChannelStore,
    LedgerInventory,
    confirm_scenario,
    ctx_for,
    ctx_with_capabilities,
    make_account,
    make_content,
    make_member,
    make_payload,
    make_store_with_account,
    t,
)

_PUBLISHER = "publisher-1"


def _publisher_ctx() -> ExecutionContext:
    return ctx_for(Role.PUBLISHER, actor=_PUBLISHER)


def _editor_ctx() -> ExecutionContext:
    return ctx_for(Role.EDITOR, actor="editor-1")


def _viewer_ctx() -> ExecutionContext:
    return ctx_for(Role.VIEWER, actor="viewer-1")


# ---------------------------------------------------------------------------
# Fake ChannelAdapter（可注入行为；记录每次调用）
# ---------------------------------------------------------------------------


class AdapterHarness:
    """内存版 ``ChannelAdapter``：逐方法记录调用并可注入成功/失败行为。

    - ``on_publish``/``on_update``/``on_status``：None = 默认成功结果；可抛出的
      异常实例、固定结果对象或 ``(account, listing, payload/…)`` 调用函数。
    """

    def __init__(
        self,
        *,
        on_publish: object = None,
        on_update: object = None,
        on_status: object = None,
    ) -> None:
        self.calls: list[tuple[str, str, str, object]] = []
        self.on_publish = on_publish
        self.on_update = on_update
        self.on_status = on_status

    # -- 记录 --
    def _record(self, name: str, account: ch.ChannelAccount, listing: ch.ChannelListing,
                payload: object | None) -> None:
        self.calls.append((name, account.channel_account_key, listing.listing_key, payload))

    def _dispatch(self, behavior: object, *args: object) -> object:
        if isinstance(behavior, BaseException):
            raise behavior
        if callable(behavior):
            return behavior(*args)
        return behavior

    # -- Port 方法 --
    def check_account(self, account: ch.ChannelAccount) -> object:
        self.calls.append(("check_account", account.channel_account_key, "", None))
        from commerce_ops.application.channel.adapter import AccountCheckResult

        return AccountCheckResult(ok=True, authorized=True)

    def search_categories(self, account: ch.ChannelAccount, search_term: str) -> object:
        raise NotImplementedError("not used in worker tests")

    def get_attribute_schema(self, account: ch.ChannelAccount, category_id: str) -> object:
        raise NotImplementedError("not used in worker tests")

    def preflight(self, account: ch.ChannelAccount, plan: ch.ListingPlan) -> object:
        raise NotImplementedError("not used in worker tests")

    def publish(self, account: ch.ChannelAccount, listing: ch.ChannelListing,
                payload: ch.FrozenPayload) -> ListingPublishResult:
        self._record("publish", account, listing, payload)
        if self.on_publish is None:
            return ListingPublishResult(
                external_listing_id="EXT-1",
                external_variant_ids={m.member_key: f"EV-{m.member_key}" for m in listing.members},
                platform_status="active",
            )
        result = self._dispatch(self.on_publish, account, listing, payload)
        if isinstance(result, ListingPublishResult):
            return result
        raise TypeError(f"adapter publish returned an invalid result: {type(result).__name__}")

    def update(self, account: ch.ChannelAccount, listing: ch.ChannelListing,
               payload: ch.FrozenPayload) -> ListingUpdateResult:
        self._record("update", account, listing, payload)
        if self.on_update is None:
            return ListingUpdateResult(external_listing_id=listing.external_listing_id or "EXT-1")
        result = self._dispatch(self.on_update, account, listing, payload)
        if isinstance(result, ListingUpdateResult):
            return result
        raise TypeError(f"adapter update returned an invalid result: {type(result).__name__}")

    def sync_status(self, account: ch.ChannelAccount, listing: ch.ChannelListing) -> ListingStatusResult:
        self._record("status", account, listing, None)
        if self.on_status is None:
            return ListingStatusResult(
                found=True,
                external_listing_id=listing.external_listing_id or "EXT-1",
                observed_at=t(9),
                values={"channel_status": "active"},
            )
        result = self._dispatch(self.on_status, account, listing)
        if isinstance(result, ListingStatusResult):
            return result
        raise TypeError(f"adapter status returned an invalid result: {type(result).__name__}")

    def read_listing(self, account: ch.ChannelAccount, listing: ch.ChannelListing) -> ListingStatusResult:
        return self.sync_status(account, listing)


class NoNetworkTransport:
    """真实 Mercado Adapter 的网络接缝；该用例必须在 adapter 前置守卫处停止。"""

    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []

    def request(self, *args: object, **kwargs: object) -> object:
        self.calls.append(args)
        raise AssertionError("unexpected network request in the no-ID reconcile case")


class _MonotonicClock:
    """确定性递增时钟：每次读取比上次晚 1 秒（杜绝时间回退/与 created_at 冲突）。"""

    def __init__(self, start: int) -> None:
        self._next = t(start)

    def __call__(self) -> dt.datetime:
        now = self._next
        self._next = now + dt.timedelta(seconds=1)
        return now


class FakeProductSkuEligibility:
    """Direct publish 的商品 Revision / SKU 身份检查 fake。"""

    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error
        self.calls: list[tuple[str, str, frozenset[str]]] = []

    def require_product_skus(
        self, product_key: str, source_revision_id: str, sku_set: object
    ) -> None:
        self.calls.append((product_key, source_revision_id, frozenset(sku_set)))  # type: ignore[arg-type]
        if self.error is not None:
            raise self.error


class Harness:
    """一次发布场景的完整装配：store / ledger / ports / svc / adapter / worker。"""

    def __init__(
        self,
        *,
        on_hand: dict[str, int] | None = None,
        adapter: AdapterHarness | None = None,
        gate: object = None,
        sku_eligibility: FakeProductSkuEligibility | None = None,
        clock_at: int = 1000,
    ) -> None:
        # store 与台账共享同一 LedgerInventory：占用只经 store.finalize_execution
        # 的原子批次落账（与 Availability 只读查询同台账）。
        self.ledger = LedgerInventory(on_hand=on_hand or {})
        self.store = make_store_with_account(ledger=self.ledger)
        self.adapter = adapter or AdapterHarness()
        self.svc = ChannelCommandService(store=self.store, write_gate=AllowWriteGate())
        self.availability = FakeAvailabilityPort(self.ledger)
        self.worker = ChannelWorker(
            store=self.store,
            adapters={ch.Channel.MERCADO_LIBRE: self.adapter},
            availability=self.availability,
            sku_eligibility=sku_eligibility,
            write_gate=gate if gate is not None else AllowWriteGate(),
            clock=_MonotonicClock(clock_at),
        )

    def seed_price(self, sku: str = "sku-1", amount: int = 10990) -> None:
        self.svc.set_channel_price(_editor_ctx(), channel_account_key="ml-main-01",
                                   internal_sku=sku, amount=amount, occurred_at=t(5))

    def confirm(self, plan_id: str = "plan-1", sku: str = "sku-1", quantity: int = 5,
                price: int = 10990, doc: object | None = None,
                inventory_policy: InventoryPolicy = InventoryPolicy.LEGACY_LOCAL) -> svc_mod.PlanConfirmResult:
        """草稿 → 售价 → 确认发布（单 Listing；可显式传该 Listing 的渠道文档）。"""
        return confirm_scenario(
            self.store,
            _publisher_ctx(),
            plan_id=plan_id,
            members=(make_member(sku, price=price, publish_quantity=quantity),),
            payload_doc=doc,
            price_amount=price,
            inventory_policy=inventory_policy,
        )[0]


def _queued_env(**kw: object) -> tuple[Harness, svc_mod.PlanConfirmResult]:
    env = Harness(**kw)  # type: ignore[arg-type]
    result = env.confirm()
    return env, result


# ---------------------------------------------------------------------------
# 1. 成功发布
# ---------------------------------------------------------------------------


def test_worker_publishes_frozen_payload_and_confirms_everything() -> None:
    env, result = _queued_env(on_hand={"sku-1": 10})
    submission_id = result.submissions[0].submission_id
    env.ledger.on_hand["sku-1"] = 10
    assert env.worker.run_once() is True
    submission = env.store.get_submission(submission_id)
    job = env.store.get_job(result.jobs[0].job_id)
    listing = env.store.get_listing("ml-main-01", submission.listing_key)
    assert submission.status is ch.SubmissionStatus.SUCCEEDED
    assert len(submission.attempts) == 1
    attempt = submission.attempts[0]
    assert attempt.kind is ch.AttemptKind.SEND
    assert attempt.outcome is ch.AttemptOutcome.SUCCEEDED
    assert job.status is ch.JobStatus.SUCCEEDED
    # 成功后才确认占用与 Listing 外部 ID：
    assert listing is not None
    assert listing.external_listing_id == "EXT-1"
    assert listing.members[0].external_variant_id == "EV-lst-plan-1-sku-1"
    assert env.ledger.exposure("sku-1") == (5, 0)
    # Adapter 收到与冻结完全一致的 payload（不重编译、不修改冻结 payload）：
    name, acct, key, payload = env.adapter.calls[0]
    assert name == "publish"
    assert payload is not None and payload.payload_bytes == submission.payload.payload_bytes
    # 不二次执行：
    assert env.worker.run_once() is False
    assert len(env.adapter.calls) == 1


def test_direct_worker_requires_current_sku_identity_without_balance_or_occupancy() -> None:
    checker = FakeProductSkuEligibility()
    env = Harness(on_hand={}, sku_eligibility=checker)
    result = env.confirm(inventory_policy=InventoryPolicy.CHANNEL_DIRECT)

    assert env.worker.run_once() is True

    submission = env.store.get_submission(result.submissions[0].submission_id)
    assert submission.status is ch.SubmissionStatus.SUCCEEDED
    assert checker.calls == [("prod-1", "rev-9", frozenset({"sku-1"}))]
    assert env.availability.calls == []  # 未查询余额或占用
    assert env.ledger.exposure("sku-1") == (0, 0)  # direct 不新增本地占用
    assert env.adapter.calls[0][0] == "publish"


def test_direct_worker_blocks_product_binding_drift_before_channel_send() -> None:
    checker = FakeProductSkuEligibility(
        InvalidStateError("product sku identity drift", details={"reason": "product_sku_mismatch"})
    )
    env = Harness(on_hand={}, sku_eligibility=checker)
    result = env.confirm(inventory_policy=InventoryPolicy.CHANNEL_DIRECT)

    assert env.worker.run_once() is True

    submission = env.store.get_submission(result.submissions[0].submission_id)
    assert submission.status is ch.SubmissionStatus.BLOCKED
    assert "库存可用性查询失败" in submission.blocked_reason
    assert checker.calls == [("prod-1", "rev-9", frozenset({"sku-1"}))]
    assert env.availability.calls == []
    assert env.adapter.calls == []


def test_worker_attempt_exchange_is_sanitized_public_structure() -> None:
    env, result = _queued_env(on_hand={"sku-1": 10})
    env.worker.run_once()
    submission = env.store.get_submission(result.submissions[0].submission_id)
    attempt = submission.attempts[0]
    public = attempt.to_public()
    # 公开结构不暴露 payload 正文，只给长度/哈希元数据。
    assert "payload_bytes" not in public["exchange"]
    body_public = public["exchange"]["request_body"]
    assert body_public is not None and body_public["stored_sha256"] is not None
    assert attempt.exchange.request_body is not None
    assert submission.payload.payload_sha256  # hash 由内容计算


def test_worker_sends_serial_per_sku_and_blocks_second_when_stock_runs_out() -> None:
    env = Harness(on_hand={"sku-1": 8})
    a = env.confirm(plan_id="plan-a")
    b = env.confirm(plan_id="plan-b")
    assert env.worker.run_once() is True  # A 成功（占用 5）
    assert env.store.get_submission(a.submissions[0].submission_id).status \
        is ch.SubmissionStatus.SUCCEEDED
    assert env.ledger.exposure("sku-1") == (5, 0)
    assert env.worker.run_once() is True  # B 门禁阻断（可分配 3 < 5）
    b_sub = env.store.get_submission(b.submissions[0].submission_id)
    assert b_sub.status is ch.SubmissionStatus.BLOCKED
    assert "库存不足" in b_sub.blocked_reason
    assert env.store.get_job(b.jobs[0].job_id).status is ch.JobStatus.CANCELED
    # 只发出一次渠道写（B 未发送）。
    assert len(env.adapter.calls) == 1


def test_worker_update_operation_executes_via_adapter_update() -> None:
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="plan-up")
    # 先完成一次成功发布以取得带外部 ID 的 Listing。
    assert env.worker.run_once() is True
    original = env.store.get_submission(result.submissions[0].submission_id)
    listing = env.store.get_listing("ml-main-01", original.listing_key)
    assert listing is not None and listing.external_listing_id == "EXT-1"
    # 播种 UPDATE Submission + channel.update Job（走 store；无 Service 入口）。
    payload = make_payload({"title": "Nuevo", "price_clp": 11990, "update": True})
    draft = ch.Submission(
        submission_id="sub-update-1",
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01",
        operation=ch.SubmissionOperation.UPDATE,
        listing_key=original.listing_key,
        payload=payload,
        created_by=_PUBLISHER,
        created_at=t(10),
        plan_id=None,
    )
    queued = draft.queue(at=t(10))
    env.store.save_submission(queued)
    update_job = ch.Job(
        job_id="sub-update-1.job.1",
        job_type="channel.update",
        submission_id="sub-update-1",
        created_by=_PUBLISHER,
        created_at=t(10),
        status=ch.JobStatus.PENDING,
    )
    env.store.create_job(update_job)
    assert env.worker.run_once() is True
    updated = env.store.get_submission("sub-update-1")
    assert updated.status is ch.SubmissionStatus.SUCCEEDED
    call_names = [c[0] for c in env.adapter.calls]
    assert "update" in call_names
    # 更新不改变库存占用（没有额外占用写）。
    assert env.ledger.exposure("sku-1") == (5, 0)
    # Listing 外部 ID 未被覆盖。
    assert env.store.get_listing("ml-main-01", original.listing_key).external_listing_id == "EXT-1"


def test_worker_sends_each_job_its_own_frozen_payload_without_crossing() -> None:
    """Worker 按 Job 逐条发送**各自 Submission 的冻结文档**：两个 SKU 的 title/
    price/quantity/pictures 互不串线，Adapter 收到逐字节对应的原文档。"""
    env = Harness(on_hand={"sku-a": 10, "sku-b": 10})
    doc_a = {
        "title": "Polerón Azul Marino", "price_clp": 10990, "quantity": 5,
        "pictures": ["img-a-1", "img-a-2"],
    }
    doc_b = {
        "title": "Polerón Negro Rayado", "price_clp": 9990, "quantity": 2,
        "pictures": ["img-b-1"],
    }
    a = env.confirm(plan_id="plan-sa", sku="sku-a", quantity=5, price=10990, doc=doc_a)
    b = env.confirm(plan_id="plan-sb", sku="sku-b", quantity=2, price=9990, doc=doc_b)
    sub_a = env.store.get_submission(a.submissions[0].submission_id)
    sub_b = env.store.get_submission(b.submissions[0].submission_id)
    assert sub_a.payload.payload_bytes == ch.canonical_json_bytes(doc_a)
    assert sub_b.payload.payload_bytes == ch.canonical_json_bytes(doc_b)
    assert sub_a.payload.payload_bytes != sub_b.payload.payload_bytes
    # 两个 Job 依次执行（创建顺序 = 派生顺序，确定性）。
    assert env.worker.run_once() is True
    assert env.worker.run_once() is True
    assert env.worker.run_once() is False
    by_listing = {c[2]: c[3] for c in env.adapter.calls}
    assert len(by_listing) == 2
    # 每个 Job 发送的正是其 Submission 自己的冻结文档（不猜测、不互换、不重编译）：
    assert by_listing[sub_a.listing_key].payload_bytes == sub_a.payload.payload_bytes
    assert by_listing[sub_b.listing_key].payload_bytes == sub_b.payload.payload_bytes
    assert by_listing[sub_a.listing_key].payload_bytes == ch.canonical_json_bytes(doc_a)
    assert by_listing[sub_b.listing_key].payload_bytes == ch.canonical_json_bytes(doc_b)


# ---------------------------------------------------------------------------
# 2. 确定性顺序与取消/过期 Job
# ---------------------------------------------------------------------------


def test_worker_processes_pending_jobs_in_creation_order() -> None:
    env = Harness(on_hand={"sku-1": 20})
    a = env.confirm(plan_id="plan-1")
    b = env.confirm(plan_id="plan-2")
    assert env.worker.run_once() is True
    assert env.worker.run_once() is True
    keys = [c[2] for c in env.adapter.calls]
    assert keys == [
        env.store.get_submission(a.submissions[0].submission_id).listing_key,
        env.store.get_submission(b.submissions[0].submission_id).listing_key,
    ]
    assert len(env.adapter.calls) == 2
    assert env.worker.run_once() is False


def test_worker_cancels_stale_pending_job_without_channel_call() -> None:
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="plan-stale")
    submission = env.store.get_submission(result.submissions[0].submission_id)
    # 用户取消 Submission（其 Job 本应一并取消；模拟陈旧 PENDING Job 残留）。
    canceled = submission.cancel(reason="不再需要", by=_PUBLISHER, at=t(7))
    env.store.save_submission(canceled, expected_status=ch.SubmissionStatus.QUEUED)
    assert env.worker.run_once() is True
    job = env.store.get_job(result.jobs[0].job_id)
    assert job.status is ch.JobStatus.CANCELED
    assert len(env.adapter.calls) == 0


def test_worker_does_not_run_under_maintenance_read_only() -> None:
    env = Harness(on_hand={"sku-1": 10}, gate=DenyWriteGate())
    env.confirm(plan_id="plan-m")
    assert env.worker.run_once() is False  # 维护期不领取任何 Job
    assert env.store.next_pending_job() is not None  # Job 保持 PENDING
    assert len(env.adapter.calls) == 0


def test_worker_gate_does_not_modify_payload_or_plan_on_success() -> None:
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="plan-imm")
    before_bytes = env.store.get_plan("plan-imm").frozen_payload.payload_bytes
    submission_before = env.store.get_submission(result.submissions[0].submission_id)
    payload_before = submission_before.payload.payload_bytes
    env.worker.run_once()
    plan = env.store.get_plan("plan-imm")
    assert plan.status is ch.ListingPlanStatus.CONFIRMED
    assert plan.frozen_payload.payload_bytes == before_bytes
    assert env.store.get_submission(result.submissions[0].submission_id).payload.payload_bytes \
        == payload_before


# ---------------------------------------------------------------------------
# 3. 对账（只读）与崩溃恢复
# ---------------------------------------------------------------------------


def _make_unknown(env: Harness, submission: ch.Submission, at_claim: int, at_final: int) -> ch.Submission:
    """模拟 Worker 结果 UNKNOWN（SEND/UNKNOWN Attempt + 保留安全占用）并落库。"""
    sending = submission.send_started(at=t(at_claim))
    env.store.save_submission(sending, expected_status=ch.SubmissionStatus.QUEUED)
    (job,) = env.store.list_jobs_for_submission(submission.submission_id)
    env.store.save_job(job.start(at=t(at_claim)), expected_status=ch.JobStatus.PENDING)
    attempt = ch.SubmissionAttempt(
        attempt_id=f"{submission.submission_id}.att.1",
        submission_id=submission.submission_id,
        sequence=1,
        kind=ch.AttemptKind.SEND,
        outcome=ch.AttemptOutcome.UNKNOWN,
        started_at=t(at_claim),
        finished_at=t(at_final),
        exchange=ch.SanitizedExchange(request_headers={}, occurred_at=t(at_final)),
        uncertain_reason=ch.UncertainReason.TIMEOUT,
    )
    unknown = sending.mark_unknown(attempt)
    plan = env.store.get_plan(submission.plan_id) if submission.plan_id else None
    effects = (
        build_occupancy_effects(submission, plan, OccupancyEffectKind.MARK_UNKNOWN)
        if isinstance(plan, ch.ListingPlan)
        else ()
    )
    env.store.finalize_execution(
        submission=unknown,
        job=env.store.get_job(job.job_id).mark_unknown(at=t(at_final)),
        occupancy_effects=effects,
    )
    return env.store.get_submission(submission.submission_id)


def test_worker_never_auto_resends_unknown() -> None:
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="plan-un")
    submission = env.store.get_submission(result.submissions[0].submission_id)
    _make_unknown(env, submission, at_claim=6, at_final=7)
    assert env.store.get_submission(submission.submission_id).status is ch.SubmissionStatus.UNKNOWN
    # UNKNOWN 不自动重发：任何 run_once 都不再调用 Adapter。
    assert env.worker.run_once() is False
    assert len(env.adapter.calls) == 0
    # 只能显式只读对账（Viewer channel.sync）生成 reconcile Job：
    action = env.svc.reconcile_submission(_viewer_ctx(),
                                          submission_id=submission.submission_id, at=t(8))
    assert action.submission.status is ch.SubmissionStatus.RECONCILING
    assert any(j.job_type == "channel.reconcile" and j.status is ch.JobStatus.PENDING
               for j in action.jobs)


def test_worker_reconcile_found_confirms_and_backfills() -> None:
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="plan-rc")
    submission = env.store.get_submission(result.submissions[0].submission_id)
    _make_unknown(env, submission, at_claim=6, at_final=7)
    env.svc.reconcile_submission(_viewer_ctx(), submission_id=submission.submission_id, at=t(8))
    # 渠道查询确认目标存在 → SUCCEEDED；外部 ID 回填；未知占用转确认。
    env.worker.run_once()
    reconciled = env.store.get_submission(submission.submission_id)
    assert reconciled.status is ch.SubmissionStatus.SUCCEEDED
    assert reconciled.attempts[-1].kind is ch.AttemptKind.RECONCILE
    listing = env.store.get_listing("ml-main-01", submission.listing_key)
    assert listing is not None and listing.external_listing_id == "EXT-1"
    assert env.ledger.exposure("sku-1") == (5, 0)  # unknown 5 → confirmed 5
    # 对账后无新的 SEND 尝试：
    assert reconciled.attempts[-1].kind is ch.AttemptKind.RECONCILE


def test_ambiguous_failed_publish_without_id_skips_real_adapter_and_requires_review() -> None:
    transport = NoNetworkTransport()
    adapter = MercadoChannelAdapterBridge(
        adapter=MercadoChannelAdapter(transport=transport)
    )
    env = Harness(on_hand={"sku-1": 10}, adapter=adapter)  # type: ignore[arg-type]
    result = env.confirm(plan_id="plan-rc2")
    submission = env.store.get_submission(result.submissions[0].submission_id)
    account = env.store.get_account(submission.channel_account_key)
    listing = env.store.get_listing(submission.channel_account_key, submission.listing_key)
    with pytest.raises(ChannelBridgeError) as adapter_error:
        adapter.sync_status(account, listing)
    assert adapter_error.value.channel_error.code == "external_id_missing"
    assert transport.calls == []
    sending = submission.send_started(at=t(6))
    env.store.save_submission(sending, expected_status=ch.SubmissionStatus.QUEUED)
    (send_job,) = env.store.list_jobs_for_submission(submission.submission_id)
    env.store.save_job(send_job.start(at=t(6)), expected_status=ch.JobStatus.PENDING)
    failed = sending.fail(ch.SubmissionAttempt(
        attempt_id=f"{submission.submission_id}.att.1",
        submission_id=submission.submission_id,
        sequence=1,
        kind=ch.AttemptKind.SEND,
        outcome=ch.AttemptOutcome.FAILED,
        started_at=t(6),
        finished_at=t(7),
        exchange=ch.SanitizedExchange(request_headers={}, occurred_at=t(7)),
        error=ch.ChannelError(
            kind=ch.ChannelFailureKind.LISTING,
            message="internal error",
            code="internal_error",
            no_remote_side_effect=False,
        ),
    ))
    plan = env.store.get_plan(submission.plan_id)
    env.store.finalize_execution(
        submission=failed,
        job=env.store.get_job(send_job.job_id).fail(at=t(7)),
        occupancy_effects=build_occupancy_effects(
            submission, plan, OccupancyEffectKind.MARK_UNKNOWN, listing
        ),
    )
    env.svc.reconcile_submission(_viewer_ctx(), submission_id=submission.submission_id, at=t(8))
    env.worker.run_once()
    unresolved = env.store.get_submission(submission.submission_id)
    assert unresolved.status is ch.SubmissionStatus.NEEDS_REVIEW
    assert unresolved.attempts[-1].kind is ch.AttemptKind.RECONCILE
    assert unresolved.attempts[-1].outcome is ch.AttemptOutcome.UNKNOWN
    assert unresolved.attempts[-1].note == (
        "read not attempted: publish listing has no bound external id"
    )
    # 实际 Mercado Adapter 在无 external id 时会先抛 external_id_missing；
    # Worker 应更早进入人工复核，完全不调用 Adapter / 网络传输。
    assert transport.calls == []
    assert env.ledger.exposure("sku-1") == (0, 5)
    with pytest.raises(InvalidStateError):
        env.svc.resubmit_submission(_publisher_ctx(), submission_id=submission.submission_id, at=t(10))


def test_failed_unproven_send_can_read_reconcile_but_not_resubmit() -> None:
    env = Harness(on_hand={"sku-1": 10}, adapter=AdapterHarness(on_status=ListingStatusResult(
        found=False, external_listing_id="EXT-1", observed_at=t(9)
    )))
    result = env.confirm(plan_id="plan-failed-reconcile")
    submission = env.store.get_submission(result.submissions[0].submission_id)
    listing = env.store.get_listing(submission.channel_account_key, submission.listing_key)
    bound = listing.record_external_ids(
        external_listing_id="EXT-1", external_variant_ids={}, recorded_at=t(5)
    )
    env.store.save_listing(bound)
    sending = submission.send_started(at=t(6))
    env.store.save_submission(sending, expected_status=ch.SubmissionStatus.QUEUED)
    (job,) = env.store.list_jobs_for_submission(submission.submission_id)
    env.store.save_job(job.start(at=t(6)), expected_status=ch.JobStatus.PENDING)
    failed = sending.fail(ch.SubmissionAttempt(
        attempt_id=f"{submission.submission_id}.att.1",
        submission_id=submission.submission_id,
        sequence=1,
        kind=ch.AttemptKind.SEND,
        outcome=ch.AttemptOutcome.FAILED,
        started_at=t(6),
        finished_at=t(7),
        exchange=ch.SanitizedExchange(request_headers={}, occurred_at=t(7)),
        error=ch.ChannelError(
            kind=ch.ChannelFailureKind.LISTING,
            message="internal error",
            code="internal_error",
            no_remote_side_effect=False,
        ),
    ))
    plan = env.store.get_plan(submission.plan_id)
    env.store.finalize_execution(
        submission=failed,
        job=env.store.get_job(job.job_id).fail(at=t(7)),
        occupancy_effects=build_occupancy_effects(
            submission, plan, OccupancyEffectKind.MARK_UNKNOWN, bound
        ),
    )

    action = env.svc.reconcile_submission(
        _viewer_ctx(), submission_id=submission.submission_id, at=t(8)
    )
    assert action.submission.status is ch.SubmissionStatus.RECONCILING
    assert env.worker.run_once() is True
    reconciled = env.store.get_submission(submission.submission_id)
    assert reconciled.status is ch.SubmissionStatus.FAILED
    assert reconciled.attempts[-1].kind is ch.AttemptKind.RECONCILE
    assert reconciled.attempts[-1].outcome is ch.AttemptOutcome.FAILED
    assert [call[0] for call in env.adapter.calls] == ["status"]

    # Read-only status cannot retroactively prove the earlier SEND had no effect.
    with pytest.raises(InvalidStateError):
        env.svc.resubmit_submission(
            _publisher_ctx(), submission_id=submission.submission_id, at=t(10)
        )
    assert len([call for call in env.adapter.calls if call[0] == "publish"]) == 0


def test_worker_recovery_fails_safe_to_unknown_and_never_replays_write() -> None:
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="plan-crash")
    submission = env.store.get_submission(result.submissions[0].submission_id)
    # 崩溃现场：Job RUNNING + Submission SENDING（渠道写结果未知）。
    sending = submission.send_started(at=t(6))
    env.store.save_submission(sending, expected_status=ch.SubmissionStatus.QUEUED)
    (job,) = env.store.list_jobs_for_submission(submission.submission_id)
    env.store.save_job(job.start(at=t(6)), expected_status=ch.JobStatus.PENDING)
    # 重启恢复：不重放发送，fail-safe 为 UNKNOWN + 安全占用。
    assert env.worker.recover() == 1
    recovered_sub = env.store.get_submission(submission.submission_id)
    recovered_job = env.store.get_job(job.job_id)
    assert recovered_sub.status is ch.SubmissionStatus.UNKNOWN
    assert recovered_sub.attempts[-1].uncertain_reason is ch.UncertainReason.RESPONSE_LOST
    assert recovered_job.status is ch.JobStatus.UNKNOWN
    assert env.ledger.exposure("sku-1") == (0, 5)
    assert len(env.adapter.calls) == 0
    # 恢复后 run_once 不会再次发送：
    assert env.worker.run_once() is False


def test_worker_recovery_of_interrupted_reconcile_marks_needs_review() -> None:
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="plan-rc3")
    submission = env.store.get_submission(result.submissions[0].submission_id)
    _make_unknown(env, submission, at_claim=6, at_final=7)
    env.svc.reconcile_submission(_viewer_ctx(), submission_id=submission.submission_id, at=t(8))
    (reconcile_job,) = [j for j in env.store.list_jobs_for_submission(submission.submission_id)
                        if j.job_type == "channel.reconcile"]
    reconciling = env.store.get_submission(submission.submission_id)
    assert reconciling.status is ch.SubmissionStatus.RECONCILING
    env.store.save_job(reconcile_job.start(at=t(8)), expected_status=ch.JobStatus.PENDING)
    assert env.worker.recover() == 1
    final_sub = env.store.get_submission(submission.submission_id)
    final_job = env.store.get_job(reconcile_job.job_id)
    assert final_sub.status is ch.SubmissionStatus.NEEDS_REVIEW
    assert final_sub.needs_review_reason
    assert final_job.status is ch.JobStatus.UNKNOWN
    assert len(env.adapter.calls) == 0



def test_interrupted_reconcile_explicit_retry_preserves_send_and_is_idempotent() -> None:
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="interrupted-retry")
    sub = env.store.get_submission(result.submissions[0].submission_id)
    _make_unknown(env, sub, at_claim=6, at_final=7)
    action = env.svc.reconcile_submission(_viewer_ctx(), submission_id=sub.submission_id, at=t(8))
    job = action.jobs[-1]
    env.store.save_job(job.start(at=t(8)), expected_status=ch.JobStatus.PENDING)
    env.worker.recover()
    interrupted = env.store.get_submission(sub.submission_id)
    assert env.worker.run_once() is False
    retry = env.svc.reconcile_submission(_viewer_ctx(), submission_id=sub.submission_id, at=t(1002))
    replay = env.svc.reconcile_submission(_viewer_ctx(), submission_id=sub.submission_id, at=t(1003))
    assert retry.jobs == replay.jobs
    assert retry.submission.attempts == interrupted.attempts
    assert retry.submission.payload == interrupted.payload
    assert env.store.get_job(job.job_id).status is ch.JobStatus.UNKNOWN
    env.worker.run_once()
    final = env.store.get_submission(sub.submission_id)
    assert final.status is ch.SubmissionStatus.SUCCEEDED
    assert [a.kind for a in final.attempts] == [ch.AttemptKind.SEND, ch.AttemptKind.RECONCILE]
    assert final.attempts[0] == interrupted.attempts[0]
    assert env.ledger.exposure("sku-1") == (5, 0)
    assert all(call[0] != "publish" for call in env.adapter.calls)


def test_completed_unresolved_reconcile_cannot_use_interrupted_retry() -> None:
    env = Harness(on_hand={"sku-1": 10}, adapter=AdapterHarness(on_status=TimeoutError("unknown")))
    result = env.confirm(plan_id="completed-unresolved")
    sub = env.store.get_submission(result.submissions[0].submission_id)
    _make_unknown(env, sub, at_claim=6, at_final=7)
    env.svc.reconcile_submission(_viewer_ctx(), submission_id=sub.submission_id, at=t(8))
    env.worker.run_once()
    with pytest.raises(InvalidStateError):
        env.svc.reconcile_submission(_viewer_ctx(), submission_id=sub.submission_id, at=t(1002))

def test_worker_reconcile_unknown_result_needs_human_review() -> None:
    env = Harness(on_hand={"sku-1": 10},
                  adapter=AdapterHarness(on_status=TimeoutError("still unknown")))
    result = env.confirm(plan_id="plan-rc4")
    submission = env.store.get_submission(result.submissions[0].submission_id)
    _make_unknown(env, submission, at_claim=6, at_final=7)
    env.svc.reconcile_submission(_viewer_ctx(), submission_id=submission.submission_id, at=t(8))
    env.worker.run_once()
    final_sub = env.store.get_submission(submission.submission_id)
    assert final_sub.status is ch.SubmissionStatus.NEEDS_REVIEW
    assert final_sub.attempts[-1].kind is ch.AttemptKind.RECONCILE
    assert final_sub.attempts[-1].outcome is ch.AttemptOutcome.UNKNOWN
    assert final_sub.attempts[-1].uncertain_reason is ch.UncertainReason.RECONCILE_UNRESOLVED
    # 占用保留未知暴露（不自动释放/不自动重发）。
    assert env.ledger.exposure("sku-1") == (0, 5)


def test_worker_requeue_after_gate_fix_executes() -> None:
    env = Harness(on_hand={"sku-1": 2})
    result = env.confirm(plan_id="plan-rqfix")
    submission_id = result.submissions[0].submission_id
    env.worker.run_once()
    assert env.store.get_submission(submission_id).status is ch.SubmissionStatus.BLOCKED
    # 用户补充库存后显式「重新检查并执行」（生成新 Job；不自动重试）。
    env.ledger.on_hand["sku-1"] = 10
    action = env.svc.requeue_submission(_publisher_ctx(), submission_id=submission_id, at=t(8))
    assert action.submission.status is ch.SubmissionStatus.QUEUED
    assert any(j.status is ch.JobStatus.PENDING for j in action.jobs)
    assert env.worker.run_once() is True
    submission = env.store.get_submission(submission_id)
    assert submission.status is ch.SubmissionStatus.SUCCEEDED
    assert env.ledger.exposure("sku-1") == (5, 0)
    # payload 仍为冻结原样（门禁/重执行从不修改冻结 payload）。
    assert submission.payload.payload_sha256 == env.store.get_plan("plan-rqfix").frozen_payload.payload_sha256


# ---------------------------------------------------------------------------
# 4. 取消竞态与状态机护栏
# ---------------------------------------------------------------------------


def test_canceled_queued_submission_is_not_sent() -> None:
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="plan-cx")
    submission = env.store.get_submission(result.submissions[0].submission_id)
    action = env.svc.cancel_submission(_publisher_ctx(),
                                       submission_id=submission.submission_id,
                                       reason="用户决定", at=t(7))
    assert action.submission.status is ch.SubmissionStatus.CANCELED
    assert all(j.status is ch.JobStatus.CANCELED for j in action.jobs)
    # 取消后 Worker 无任何可执行项：
    assert env.worker.run_once() is False
    assert len(env.adapter.calls) == 0


def test_worker_skips_sending_for_unknown_job_type_by_canceling() -> None:
    env = Harness(on_hand={"sku-1": 10})
    submission_id = "sub-unknown-type"
    draft = ch.Submission(
        submission_id=submission_id,
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01",
        operation=ch.SubmissionOperation.PUBLISH,
        listing_key="lst-x",
        payload=make_payload(),
        created_by=_PUBLISHER,
        created_at=t(1),
    )
    queued = draft.queue(at=t(1))
    env.store.save_submission(queued)
    weird = ch.Job(
        job_id=f"{submission_id}.job.1",
        job_type="channel.unknown",
        submission_id=submission_id,
        created_by=_PUBLISHER,
        created_at=t(1),
        status=ch.JobStatus.PENDING,
    )
    env.store.create_job(weird)
    assert env.worker.run_once() is True
    assert env.store.get_job(weird.job_id).status is ch.JobStatus.CANCELED
    assert len(env.adapter.calls) == 0


@pytest.mark.parametrize("fault", ["missing_job", "completed_job", "different_time", "ordinary_reason", "maintenance"])
def test_interrupted_reconcile_recovery_rejects_unproven_or_forbidden(fault: str) -> None:
    from dataclasses import replace
    from commerce_ops.application.contracts.errors import CommerceOpsError
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="recovery-boundary")
    sub = env.store.get_submission(result.submissions[0].submission_id)
    _make_unknown(env, sub, at_claim=6, at_final=7)
    action = env.svc.reconcile_submission(_viewer_ctx(), submission_id=sub.submission_id, at=t(8))
    job = action.jobs[-1]
    env.store.save_job(job.start(at=t(8)), expected_status=ch.JobStatus.PENDING)
    env.worker.recover()
    sub = env.store.get_submission(sub.submission_id)
    original_list = env.store.list_jobs_for_submission
    if fault == "missing_job":
        env.store.list_jobs_for_submission = lambda _: ()
    elif fault == "completed_job":
        env.store.list_jobs_for_submission = lambda key: tuple(
            replace(row, status=ch.JobStatus.SUCCEEDED) if row.job_id == job.job_id else row
            for row in original_list(key))
    elif fault == "different_time":
        env.store.list_jobs_for_submission = lambda key: tuple(
            replace(row, finished_at=t(900)) if row.job_id == job.job_id else row
            for row in original_list(key))
    elif fault == "ordinary_reason":
        original_get = env.store.get_submission
        env.store.get_submission = lambda key: replace(original_get(key), needs_review_reason="unresolved")
    else:
        env.svc = ChannelCommandService(store=env.store, write_gate=DenyWriteGate())
    with pytest.raises(CommerceOpsError):
        env.svc.reconcile_submission(_viewer_ctx(), submission_id=sub.submission_id, at=t(1002))
    assert env.adapter.calls == []
    assert env.ledger.exposure("sku-1") == (0, 5)


def test_direct_timeout_keeps_unknown_without_local_exposure_or_auto_resend() -> None:
    env = Harness(on_hand={}, sku_eligibility=FakeProductSkuEligibility(),
                  adapter=AdapterHarness(on_publish=TimeoutError("synthetic timeout")))
    result = env.confirm(inventory_policy=InventoryPolicy.CHANNEL_DIRECT)
    assert env.worker.run_once() is True
    submission = env.store.get_submission(result.submissions[0].submission_id)
    assert submission.status is ch.SubmissionStatus.UNKNOWN
    assert env.ledger.exposure("sku-1") == (0, 0)
    assert len(env.adapter.calls) == 1
    assert env.worker.run_once() is False
    assert len(env.adapter.calls) == 1


def test_direct_worker_missing_identity_dependency_fails_closed() -> None:
    env = Harness(on_hand={})
    result = env.confirm(inventory_policy=InventoryPolicy.CHANNEL_DIRECT)
    assert env.worker.run_once() is True
    assert env.store.get_submission(result.submissions[0].submission_id).status is ch.SubmissionStatus.BLOCKED
    assert env.adapter.calls == []
    assert env.availability.calls == []
