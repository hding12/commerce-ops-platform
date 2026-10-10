"""S6-04B Worker 故障矩阵测试（fake Adapter/Repository；禁止真实 API）。

覆盖（代表性正反例，不做 fuzz）：

- 已分类明确失败：4xx（SKU/Listing 局部）→ Submission FAILED（Attempt 携带安全
  ChannelError）、占用/Listing 零变化；全局失败（鉴权/限流/5xx channel_unavailable）
  → 当前 FAILED 且同计划其它未发送项 BLOCKED（Job 取消）。
- 不确定传输 → UNKNOWN（安全占用保留、不自动重发）：超时 / 连接断开 / 响应解析
  失败 / 响应丢失；Adapter 异常携带 ``reason`` token 与厂商镜像 token
  （disconnect / malformed_response）；无法识别异常 fail-safe UNKNOWN。
- Adapter 返回非法结果（契约违约）→ UNKNOWN（response_parse_failed）。
- 发送前门禁阻断（零渠道调用）：账号停用（含同账号其它 QUEUED 项 BLOCKED）、
  售价变化（计划 → blocked_price_changed、同计划 QUEUED 项 BLOCKED）、库存不足、
  库存来源不可用、payload 哈希不一致。
- 整组冻结（S7 whole-group，多成员 per-sku）：有效冻结 payload 通过门禁后失败链
  到渠道层（首项 FAILED / 兄弟 BLOCKED 可恢复）；行级 payload 漂移与跨 SKU 交换
  → BLOCKED（零渠道调用；按 SKU 条目绑定判等，不只集合成员）。
- 崩溃恢复：SENDING 未确认写不重放 → UNKNOWN + 安全占用；恢复后无自动发送。
- ``classify_execution_failure`` 纯分类矩阵（Worker ↔ Adapter 接缝）。
"""

from __future__ import annotations

import json

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.application.channel.adapter import ListingPublishResult, ListingStatusResult
from commerce_ops.application.channel.attempts import UncertainReason
from commerce_ops.application.channel.errors import ChannelError, ChannelFailureKind
from commerce_ops.application.channel.services import ChannelCommandService
from commerce_ops.application.contracts.errors import (
    ConflictError,
    InvalidStateError,
    PermissionDeniedError,
)
from commerce_ops.worker import (
    ExecutionDecision,
    SendBlockReason,
    classify_execution_failure,
)
from commerce_ops.worker.channel import (
    AttemptOutcome,
    build_attempt_exchange,
    evaluate_send_gate,
)
from commerce_ops.application.contracts import Capability, Role, Source, capabilities_for_role
from test_channel_services import (
    AllowWriteGate,
    FakeAvailabilityPort,
    FakeChannelStore,
    LedgerInventory,
    ctx_with_capabilities,
    make_account,
    make_content,
    make_member,
    make_payload,
    make_store_with_account,
    validated_plan,
    t,
)
from test_channel_worker import (
    AdapterHarness,
    ChannelWorker,
    Harness,
    _PUBLISHER,
    _viewer_ctx,
)


# ---------------------------------------------------------------------------
# 1. 已分类明确失败 → FAILED
# ---------------------------------------------------------------------------


def _local_failure(kind: ch.ChannelFailureKind = ch.ChannelFailureKind.LISTING) -> Exception:
    return _RaisedFailure(ChannelError(kind=kind, message="channel rejected the item",
                                       code="ERR-4xx", occurred_at=t(7)))


class _RaisedFailure(Exception):
    """Adapter 抛出的已分类失败：携带合同 ``ChannelError``（Paris 风格接缝）。"""

    def __init__(self, channel_error: ChannelError) -> None:
        super().__init__("channel failure")
        self.channel_error = channel_error


def test_adapter_failure_without_no_side_effect_proof_keeps_unknown_occupancy() -> None:
    env = Harness(on_hand={"sku-1": 10},
                  adapter=AdapterHarness(on_publish=_local_failure(ChannelFailureKind.SKU)))
    result = env.confirm(plan_id="plan-f1")
    submission_id = result.submissions[0].submission_id
    env.worker.run_once()
    submission = env.store.get_submission(submission_id)
    job = env.store.get_job(result.jobs[0].job_id)
    assert submission.status is ch.SubmissionStatus.FAILED
    assert submission.attempts[-1].outcome is AttemptOutcome.FAILED
    assert submission.attempts[-1].error.kind is ChannelFailureKind.SKU
    assert job.status is ch.JobStatus.FAILED
    # Adapter 分类错误本身不证明渠道无副作用；保留安全占用等待对账。
    assert env.ledger.exposure("sku-1") == (0, 5)
    assert env.store.get_listing("ml-main-01", submission.listing_key).external_listing_id is None
    # 系统不自动重试（FAILED 只能显式重提生成新 Submission）。
    assert env.worker.run_once() is False


def test_global_failure_blocks_plan_siblings_but_keeps_them_recoverable() -> None:
    # 双 SKU 每 SKU 独立 Listing（同计划多 Submission）——全局失败停止全部未发送项。
    from test_channel_services import confirm_scenario

    ledger = LedgerInventory({"sku-1": 20, "sku-2": 20})
    store = make_store_with_account(ledger=ledger)
    pub = ctx_with_capabilities(
        Capability.READ, Capability.CHANNEL_SYNC, Capability.PRODUCT_WRITE,
        Capability.PRICING_WRITE, Capability.CHANNEL_PUBLISH, actor=_PUBLISHER,
    )
    confirmed = confirm_scenario(
        store, pub, plan_id="plan-g1", mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        members=(make_member("sku-1"), make_member("sku-2")),
    )[0]
    subs = {s.listing_key: s for s in confirmed.submissions}
    adapter = AdapterHarness(on_publish=_local_failure(ChannelFailureKind.CHANNEL_UNAVAILABLE))
    worker = ChannelWorker(
        store=store,
        adapters={ch.Channel.MERCADO_LIBRE: adapter},
        availability=FakeAvailabilityPort(ledger),
        write_gate=AllowWriteGate(),
        clock=lambda: t(6),
    )
    assert worker.run_once() is True  # 第一个 Submission：全局失败 → FAILED
    first = store.get_submission(subs["lst-plan-g1-sku-1"].submission_id)
    assert first.status is ch.SubmissionStatus.FAILED
    # 同计划第二个 QUEUED 项被全局失败 BLOCKED（保留历史，用户可决定继续/取消）。
    second = store.get_submission(subs["lst-plan-g1-sku-2"].submission_id)
    assert second.status is ch.SubmissionStatus.BLOCKED
    assert second.blocked_reason and "channel" in second.blocked_reason
    second_jobs = [j for j in store.list_jobs_for_submission(second.submission_id)]
    assert any(j.status is ch.JobStatus.CANCELED for j in second_jobs)
    assert len(adapter.calls) == 1  # 未对第二个 Submission 发任何渠道写


def test_exception_carries_paris_style_channel_error() -> None:
    error = ChannelError(kind=ChannelFailureKind.AUTHENTICATION,
                         message="credential rejected", code="401", occurred_at=t(7))
    decision = classify_execution_failure(_RaisedFailure(error))
    assert decision.outcome is AttemptOutcome.FAILED
    assert decision.error is not None and decision.error.kind is ChannelFailureKind.AUTHENTICATION
    assert decision.error.is_global


# ---------------------------------------------------------------------------
# 2. 不确定传输 → UNKNOWN（不自动重发，保留安全占用）
# ---------------------------------------------------------------------------


class _MarketMirrorFailure(Exception):
    """厂商镜像形态：异常自身直接暴露 kind/message（Mercado 风格接缝）。"""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message


class _ReasonCarrying(Exception):
    """不确定传输：携带 ``reason`` token 的异常。"""

    def __init__(self, reason: str) -> None:
        super().__init__(f"uncertain: {reason}")
        self.reason = reason


@pytest.mark.parametrize(
    "exc,expected_reason",
    [
        (TimeoutError("timeout"), UncertainReason.TIMEOUT),
        (ConnectionResetError("dropped"), UncertainReason.CONNECTION_DROPPED),
        (_ReasonCarrying("timeout"), UncertainReason.TIMEOUT),
        (_ReasonCarrying("connection_dropped"), UncertainReason.CONNECTION_DROPPED),
        # 厂商镜像 token 映射到冻结 token：
        (_ReasonCarrying("disconnect"), UncertainReason.CONNECTION_DROPPED),
        (_ReasonCarrying("malformed_response"), UncertainReason.RESPONSE_PARSE_FAILED),
        (_ReasonCarrying("response_lost"), UncertainReason.RESPONSE_LOST),
        (json.JSONDecodeError("bad json", "doc", 0), UncertainReason.RESPONSE_PARSE_FAILED),
        (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"), UncertainReason.RESPONSE_PARSE_FAILED),
        # 无法识别 → fail-safe UNKNOWN（response_lost）：
        (RuntimeError("boom"), UncertainReason.RESPONSE_LOST),
        (ValueError("weird"), UncertainReason.RESPONSE_LOST),
    ],
)
def test_classify_execution_failure_matrix(
    exc: BaseException, expected_reason: UncertainReason
) -> None:
    decision = classify_execution_failure(exc)
    assert decision.outcome is AttemptOutcome.UNKNOWN
    assert decision.uncertain_reason is expected_reason
    assert decision.error is None


def test_unknown_outcome_keeps_safe_occupancy_and_no_auto_resend() -> None:
    env = Harness(on_hand={"sku-1": 10},
                  adapter=AdapterHarness(on_publish=TimeoutError("timed out")))
    result = env.confirm(plan_id="plan-u1")
    submission_id = result.submissions[0].submission_id
    env.worker.run_once()
    submission = env.store.get_submission(submission_id)
    job = env.store.get_job(result.jobs[0].job_id)
    assert submission.status is ch.SubmissionStatus.UNKNOWN
    assert submission.attempts[-1].uncertain_reason is UncertainReason.TIMEOUT
    assert job.status is ch.JobStatus.UNKNOWN
    # 不确定结果保留安全占用（未知暴露，禁止自动释放/自动重发）。
    assert env.ledger.exposure("sku-1") == (0, 5)
    assert env.worker.run_once() is False  # 不自动重试
    assert len(env.adapter.calls) == 1


def test_connection_dropped_and_parse_failed_end_to_end() -> None:
    for exc in (ConnectionResetError("reset"), json.JSONDecodeError("x", "y", 0)):
        env = Harness(on_hand={"sku-1": 10}, adapter=AdapterHarness(on_publish=exc))
        result = env.confirm(plan_id=f"plan-{type(exc).__name__}")
        env.worker.run_once()
        submission = env.store.get_submission(result.submissions[0].submission_id)
        assert submission.status is ch.SubmissionStatus.UNKNOWN
        assert submission.attempts[-1].outcome is AttemptOutcome.UNKNOWN
        assert submission.attempts[-1].uncertain_reason is not None


def test_adapter_invalid_result_is_uncertain() -> None:
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="plan-badret")
    submission_id = result.submissions[0].submission_id

    class WrongResultAdapter(AdapterHarness):
        def publish(self, account: object, listing: object, payload: object) -> object:
            self.calls.append(("publish", "ml-main-01", "badret", payload))
            return {"not": "a publish result"}  # 契约违约：非法返回形态

    adapter = WrongResultAdapter()
    worker = ChannelWorker(
        store=env.store,
        adapters={ch.Channel.MERCADO_LIBRE: adapter},
        availability=FakeAvailabilityPort(env.ledger),
        write_gate=AllowWriteGate(),
        clock=lambda: t(60),
    )
    worker.run_once()
    submission = env.store.get_submission(submission_id)
    assert submission.status is ch.SubmissionStatus.UNKNOWN
    assert submission.attempts[-1].uncertain_reason is UncertainReason.RESPONSE_PARSE_FAILED
    assert env.ledger.exposure("sku-1") == (0, 5)  # 非法结果同样保留安全占用


# ---------------------------------------------------------------------------
# 3. 发送前门禁阻断（零渠道调用）
# ---------------------------------------------------------------------------


def test_gate_account_disabled_blocks_submission_without_channel_call() -> None:
    # 账号停用后 Service 拒绝新建（此处直接播种既有已确认状态模拟存量数据）。
    ledger = LedgerInventory({"sku-1": 10})
    store = FakeChannelStore(ledger=ledger).seed(make_account(status=ch.ChannelAccountStatus.DISABLED))
    plan = validated_plan(plan_id="plan-dis")
    frozen = ch.freeze_payload({"title": "P", "price_clp": 10990, "publish": True},
                               payload_schema_version="mercado.publish.v1", frozen_at=t(1))
    confirmed = plan.confirm(frozen, by=_PUBLISHER, at=t(2))
    store.save_plan(confirmed, expected_status=ch.ListingPlanStatus.DRAFT)
    from commerce_ops.application.channel.listings import ListingMember

    store.save_listing(ch.ChannelListing(
        listing_key="lst-plan-dis",
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01",
        listing_mode=confirmed.listing_mode,
        members=(ListingMember(
            member_key="lst-plan-dis-sku-1",
            product_key=confirmed.product_key,
            variant_key="var-sku-1",
            internal_sku="sku-1",
        ),),
        product_key=confirmed.product_key,
        source_revision_id=confirmed.source_revision_id,
        created_from_plan_id="plan-dis",
        created_by=_PUBLISHER,
        created_at=t(1),
    ))
    submission = ch.Submission(
        submission_id="sub-dis",
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01",
        operation=ch.SubmissionOperation.PUBLISH,
        listing_key="lst-plan-dis",
        payload=frozen,
        created_by=_PUBLISHER,
        created_at=t(1),
        plan_id="plan-dis",
        source_revision_id=confirmed.source_revision_id,
    ).queue(at=t(2))
    store.save_submission(submission)
    store.create_job(ch.Job(
        job_id="sub-dis.job.1", job_type="channel.publish", submission_id="sub-dis",
        created_by=_PUBLISHER, created_at=t(2), status=ch.JobStatus.PENDING,
    ))
    adapter = AdapterHarness()
    worker = ChannelWorker(
        store=store,
        adapters={ch.Channel.MERCADO_LIBRE: adapter},
        availability=FakeAvailabilityPort(ledger),
        write_gate=AllowWriteGate(),
        clock=lambda: t(6),
    )
    assert worker.run_once() is True
    blocked = store.get_submission("sub-dis")
    assert blocked.status is ch.SubmissionStatus.BLOCKED
    assert "停用" in blocked.blocked_reason
    assert store.get_job("sub-dis.job.1").status is ch.JobStatus.CANCELED
    assert len(adapter.calls) == 0
    assert ledger.exposure("sku-1") == (0, 0)


def test_gate_stock_unavailable_blocks_without_channel_call() -> None:
    env = Harness(on_hand={"sku-1": 2})
    result = env.confirm(plan_id="plan-stock")
    submission_id = result.submissions[0].submission_id
    env.worker.run_once()
    submission = env.store.get_submission(submission_id)
    job = env.store.get_job(result.jobs[0].job_id)
    assert submission.status is ch.SubmissionStatus.BLOCKED
    assert submission.blocked_reason and "库存不足" in submission.blocked_reason
    assert job.status is ch.JobStatus.CANCELED
    assert len(env.adapter.calls) == 0
    assert env.ledger.exposure("sku-1") == (0, 0)


def test_gate_price_changed_blocks_submission_and_marks_plan() -> None:
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="plan-price")
    # Editor 改价（确认后售价变化）：
    from test_channel_worker import _editor_ctx

    env.svc.set_channel_price(_editor_ctx(), channel_account_key="ml-main-01",
                              internal_sku="sku-1", amount=12990, occurred_at=t(6))
    env.worker.run_once()
    submission = env.store.get_submission(result.submissions[0].submission_id)
    plan = env.store.get_plan("plan-price")
    assert submission.status is ch.SubmissionStatus.BLOCKED
    assert submission.blocked_reason and "售价发生变化" in submission.blocked_reason
    assert plan.status is ch.ListingPlanStatus.BLOCKED_PRICE_CHANGED
    assert len(env.adapter.calls) == 0
    # 原计划不被修改、不记为失败；可克隆为新草稿重新确认（服务层语义）。


def test_gate_inventory_unavailable_blocks_when_port_raises() -> None:
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="plan-avail")

    class BrokenAvailability(FakeAvailabilityPort):
        def check_available_units(self, internal_sku: str) -> object:
            raise RuntimeError("inventory source down")

    worker = ChannelWorker(
        store=env.store,
        adapters={ch.Channel.MERCADO_LIBRE: env.adapter},
        availability=BrokenAvailability(env.ledger),  # type: ignore[arg-type]
        write_gate=AllowWriteGate(),
        clock=lambda: t(6),
    )
    worker.run_once()
    submission = env.store.get_submission(result.submissions[0].submission_id)
    assert submission.status is ch.SubmissionStatus.BLOCKED
    assert submission.blocked_reason and "库存可用性查询失败" in submission.blocked_reason
    assert len(env.adapter.calls) == 0


def test_gate_payload_hash_mismatch_blocks_without_send() -> None:
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="plan-ph")
    submission = env.store.get_submission(result.submissions[0].submission_id)
    # 数据完整性漂移：Submission payload 与计划冻结内容不一致（只读播种）。
    drifted = ch.Submission(
        submission_id=submission.submission_id,
        channel=submission.channel,
        channel_account_key=submission.channel_account_key,
        operation=submission.operation,
        listing_key=submission.listing_key,
        payload=make_payload({"title": "Drifted", "publish": True}),
        created_by=submission.created_by,
        created_at=submission.created_at,
        plan_id=submission.plan_id,
        source_revision_id=submission.source_revision_id,
        status=ch.SubmissionStatus.QUEUED,
        queued_at=t(3),
    )
    env.store.save_submission(drifted)  # 直接覆盖（测试播种）
    env.worker.run_once()
    final_sub = env.store.get_submission(submission.submission_id)
    assert final_sub.status is ch.SubmissionStatus.BLOCKED
    assert "payload" in final_sub.blocked_reason
    assert len(env.adapter.calls) == 0


def _whole_group_scenario(plan_id: str) -> tuple[FakeChannelStore, dict[str, ch.Submission]]:
    """播种一个双 SKU（多成员 per-sku）整组冻结计划并返回 (store, {listing_key: 行})。"""
    from test_channel_services import confirm_scenario

    ledger = LedgerInventory({"sku-1": 20, "sku-2": 20})
    store = make_store_with_account(ledger=ledger)
    pub = ctx_with_capabilities(
        Capability.READ, Capability.CHANNEL_SYNC, Capability.PRODUCT_WRITE,
        Capability.PRICING_WRITE, Capability.CHANNEL_PUBLISH, actor=_PUBLISHER,
    )
    confirmed = confirm_scenario(
        store, pub, plan_id=plan_id, mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        members=(make_member("sku-1"), make_member("sku-2")),
    )[0]
    return store, {s.listing_key: store.get_submission(s.submission_id) for s in confirmed.submissions}


def _whole_group_worker(store: FakeChannelStore) -> tuple[ChannelWorker, AdapterHarness]:
    adapter = AdapterHarness()  # 默认成功；本组反例要求零渠道调用
    worker = ChannelWorker(
        store=store,
        adapters={ch.Channel.MERCADO_LIBRE: adapter},
        availability=FakeAvailabilityPort(store.ledger),
        write_gate=AllowWriteGate(),
        clock=lambda: t(6),
    )
    return worker, adapter


def test_per_sku_unknown_and_reconcile_do_not_touch_sibling() -> None:
    """UNKNOWN 与只读对账只转移当前 Listing 的占用。"""
    store, subs = _whole_group_scenario("plan-occ-unknown")

    def publish_result(_account: object, listing: ch.ChannelListing, _payload: object) -> object:
        if listing.member_skus == ("sku-1",):
            raise TimeoutError("synthetic timeout")
        return ListingPublishResult(
            external_listing_id="EXT-2",
            external_variant_ids={member.member_key: "EV-2" for member in listing.members},
            platform_status="active",
        )

    adapter = AdapterHarness(
        on_publish=publish_result,
        on_status=ListingStatusResult(
            found=True, external_listing_id="EXT-1", observed_at=t(9)
        ),
    )
    worker = ChannelWorker(
        store=store,
        adapters={ch.Channel.MERCADO_LIBRE: adapter},
        availability=FakeAvailabilityPort(store.ledger),
        write_gate=AllowWriteGate(),
        clock=lambda: t(6),
    )
    assert worker.run_once() is True
    first = store.get_submission(subs["lst-plan-occ-unknown-sku-1"].submission_id)
    assert first.status is ch.SubmissionStatus.UNKNOWN
    assert store.ledger.exposure("sku-1") == (0, 5)
    assert store.ledger.exposure("sku-2") == (0, 0)
    assert worker.run_once() is True
    assert store.ledger.exposure("sku-2") == (5, 0)

    service = ChannelCommandService(store=store, write_gate=AllowWriteGate())
    service.reconcile_submission(_viewer_ctx(), submission_id=first.submission_id, at=t(8))
    assert worker.run_once(at=t(10)) is True
    assert store.ledger.exposure("sku-1") == (5, 0)
    assert store.ledger.exposure("sku-2") == (5, 0)


def test_gate_whole_group_payload_drift_blocks_without_send() -> None:
    """整组冻结（多成员 per-sku）行级漂移反例：篡改某一 SKU 的 Submission payload
    必须发送前 BLOCKED（零渠道调用），同计划未发送兄弟一并 BLOCKED（完整性范围 =
    PLAN，绝不半批）。"""
    store, subs = _whole_group_scenario("plan-gd")
    submission = subs["lst-plan-gd-sku-1"]
    drifted = ch.Submission(
        submission_id=submission.submission_id,
        channel=submission.channel,
        channel_account_key=submission.channel_account_key,
        operation=submission.operation,
        listing_key=submission.listing_key,
        payload=make_payload({"title": "Drifted", "publish": True}),
        created_by=submission.created_by,
        created_at=submission.created_at,
        plan_id=submission.plan_id,
        source_revision_id=submission.source_revision_id,
        status=ch.SubmissionStatus.QUEUED,
        queued_at=t(3),
    )
    store.save_submission(drifted)  # 行级覆盖（模拟完整性漂移）
    worker, adapter = _whole_group_worker(store)
    assert worker.run_once() is True  # 领取第一个 Job：门禁 BLOCKED（执行了一个 Job）
    first = store.get_submission(subs["lst-plan-gd-sku-1"].submission_id)
    second = store.get_submission(subs["lst-plan-gd-sku-2"].submission_id)
    assert first.status is ch.SubmissionStatus.BLOCKED
    assert "payload" in first.blocked_reason
    assert second.status is ch.SubmissionStatus.BLOCKED  # 计划级完整性阻断（不半批）
    assert len(adapter.calls) == 0
    assert worker.run_once() is False


def test_gate_whole_group_sku_binding_rejects_cross_sku_swap() -> None:
    """整组冻结 SKU 绑定反例：把 sku-1 的 Submission payload 换成 sku-2 的**合法冻结
    子文档**也必须 BLOCKED（内容虽属清单集合，但不归属本 Listing）——门禁按 SKU
    条目绑定，不只做集合成员检查。"""
    store, subs = _whole_group_scenario("plan-gs")
    submission = subs["lst-plan-gs-sku-1"]
    swapped = ch.Submission(
        submission_id=submission.submission_id,
        channel=submission.channel,
        channel_account_key=submission.channel_account_key,
        operation=submission.operation,
        listing_key=submission.listing_key,
        payload=subs["lst-plan-gs-sku-2"].payload,  # 另一 SKU 的合法冻结文档
        created_by=submission.created_by,
        created_at=submission.created_at,
        plan_id=submission.plan_id,
        source_revision_id=submission.source_revision_id,
        status=ch.SubmissionStatus.QUEUED,
        queued_at=t(3),
    )
    store.save_submission(swapped)  # 行级覆盖（跨 SKU 交换）
    worker, adapter = _whole_group_worker(store)
    assert worker.run_once() is True
    first = store.get_submission(subs["lst-plan-gs-sku-1"].submission_id)
    assert first.status is ch.SubmissionStatus.BLOCKED
    assert "payload" in first.blocked_reason
    assert len(adapter.calls) == 0


def test_plan_freeze_consistency_pure_matrix() -> None:
    """``submission_matches_plan_freeze`` 纯判等矩阵：单文档全等；整组按 Listing SKU
    绑定；整组无 Listing 绑定上下文 → fail-closed False（不猜测归属、不做清单集合
    成员放行）。"""
    from commerce_ops.worker.channel import submission_matches_plan_freeze

    # 单文档计划（variations 单 Listing）：Submission == plan.frozen_payload 全等。
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="plan-pm")
    plan = env.store.get_plan("plan-pm")
    own = env.store.get_submission(result.submissions[0].submission_id)
    assert submission_matches_plan_freeze(plan, own) is True
    drifted = ch.Submission(
        submission_id=own.submission_id, channel=own.channel,
        channel_account_key=own.channel_account_key, operation=own.operation,
        listing_key=own.listing_key, payload=make_payload({"title": "Drifted", "publish": True}),
        created_by=own.created_by, created_at=own.created_at, plan_id=own.plan_id,
        source_revision_id=own.source_revision_id, status=ch.SubmissionStatus.QUEUED,
        queued_at=t(3),
    )
    assert submission_matches_plan_freeze(plan, drifted) is False

    # 整组计划（多成员 per-sku）：按 Listing 成员 SKU 绑定。
    store, subs = _whole_group_scenario("plan-pg")
    plan_g = store.get_plan("plan-pg")
    listing_one = store.get_listing("ml-main-01", "lst-plan-pg-sku-1")
    sub_one = subs["lst-plan-pg-sku-1"]
    sub_two = subs["lst-plan-pg-sku-2"]
    assert sub_one.payload.payload_bytes != sub_two.payload.payload_bytes
    # 有效冻结：有 Listing 绑定 → 一致；无绑定 → fail-closed 不一致（不猜测归属）。
    assert submission_matches_plan_freeze(plan_g, sub_one, listing_one) is True
    assert submission_matches_plan_freeze(plan_g, sub_one) is False
    # 有效冻结子文档仍必须归属本 Listing：与 sku-2 交换 → 有绑定拒绝；无绑定同样
    # 拒绝（绝不因“内容属清单任一成员”放行）。
    swapped = ch.Submission(
        submission_id=sub_one.submission_id, channel=sub_one.channel,
        channel_account_key=sub_one.channel_account_key, operation=sub_one.operation,
        listing_key=sub_one.listing_key, payload=sub_two.payload,
        created_by=sub_one.created_by, created_at=sub_one.created_at,
        plan_id=sub_one.plan_id, source_revision_id=sub_one.source_revision_id,
        status=ch.SubmissionStatus.QUEUED, queued_at=t(3),
    )
    assert submission_matches_plan_freeze(plan_g, swapped, listing_one) is False
    assert submission_matches_plan_freeze(plan_g, swapped) is False
    # 行级漂移（清单外内容）：两条路径都拒绝。
    group_drifted = ch.Submission(
        submission_id=sub_one.submission_id, channel=sub_one.channel,
        channel_account_key=sub_one.channel_account_key, operation=sub_one.operation,
        listing_key=sub_one.listing_key,
        payload=make_payload({"title": "Drifted", "publish": True}),
        created_by=sub_one.created_by, created_at=sub_one.created_at,
        plan_id=sub_one.plan_id, source_revision_id=sub_one.source_revision_id,
        status=ch.SubmissionStatus.QUEUED, queued_at=t(3),
    )
    assert submission_matches_plan_freeze(
        plan_g, group_drifted, listing_one
    ) is False
    assert submission_matches_plan_freeze(plan_g, group_drifted) is False


def test_whole_group_nested_null_payload_survives_gate_and_succeeds() -> None:
    """JSON ``null`` 在文档**内部**是合法值（canonical 序列化支持）：整组冻结文档含
    嵌套 null 时，Worker 门禁按 canonical 逐字节判等放行并成功发送（不被误判为结构
    异常）。"""
    from test_channel_services import confirm_scenario

    ledger = LedgerInventory({"sku-1": 20, "sku-2": 20})
    store = make_store_with_account(ledger=ledger)
    pub = ctx_with_capabilities(
        Capability.READ, Capability.CHANNEL_SYNC, Capability.PRODUCT_WRITE,
        Capability.PRICING_WRITE, Capability.CHANNEL_PUBLISH, actor=_PUBLISHER,
    )
    payloads = ch.ComposedPlanPayloads.per_sku([
        ("sku-1", {"internal_sku": "sku-1", "price_clp": 10990,
                    "publish_quantity": 5, "title": "A", "note": None}),
        ("sku-2", {"internal_sku": "sku-2", "price_clp": 10990,
                    "publish_quantity": 5, "title": "B", "extra": {"x": None}}),
    ])
    confirmed = confirm_scenario(
        store, pub, plan_id="plan-nl", mode=ch.ListingMode.ONE_LISTING_PER_SKU,
        members=(make_member("sku-1"), make_member("sku-2")), payloads=payloads,
    )[0]
    subs = {s.listing_key: s for s in confirmed.submissions}
    worker, adapter = _whole_group_worker(store)
    assert worker.run_once() is True
    assert worker.run_once() is True
    first = store.get_submission(subs["lst-plan-nl-sku-1"].submission_id)
    second = store.get_submission(subs["lst-plan-nl-sku-2"].submission_id)
    assert first.status is ch.SubmissionStatus.SUCCEEDED
    assert second.status is ch.SubmissionStatus.SUCCEEDED
    assert len(adapter.calls) == 2
    sent = {listing_key: payload for _n, _a, listing_key, payload in adapter.calls}
    assert sent[first.listing_key].payload_bytes == first.payload.payload_bytes
    assert sent[second.listing_key].payload_bytes == second.payload.payload_bytes


def test_gate_whole_group_null_payload_entry_is_structure_anomaly() -> None:
    """条目 payload **顶层** ``null`` 是结构异常：逐 Listing 渠道文档顶层必须为
    JSON object（``ListingPayload``/``FrozenPayload`` 冻结校验），合法 confirm 不可
    能产生 null 顶层条目；envelope 被篡改为 null → 发送前 BLOCKED（零渠道调用），
    同计划未发送兄弟一并 BLOCKED（绝不半批）。"""
    from dataclasses import replace

    store, subs = _whole_group_scenario("plan-null")
    plan = store.get_plan("plan-null")
    envelope = json.loads(plan.frozen_payload.payload_bytes)
    for entry in envelope["listing_payloads"]:
        if entry["internal_sku"] == "sku-1":
            entry["payload"] = None  # 顶层 null：非 object → 结构异常（篡改）
    tampered = ch.freeze_payload(
        envelope, payload_schema_version=plan.schema_version,
        frozen_at=plan.frozen_payload.frozen_at,
    )
    store.save_plan(replace(plan, frozen_payload=tampered))
    worker, adapter = _whole_group_worker(store)
    assert worker.run_once() is True
    first = store.get_submission(subs["lst-plan-null-sku-1"].submission_id)
    second = store.get_submission(subs["lst-plan-null-sku-2"].submission_id)
    assert first.status is ch.SubmissionStatus.BLOCKED
    assert "payload" in first.blocked_reason
    assert second.status is ch.SubmissionStatus.BLOCKED  # 计划级完整性阻断
    assert len(adapter.calls) == 0
    assert worker.run_once() is False


def test_gate_reasons_map_to_stable_scope_and_labels() -> None:
    from commerce_ops.worker import SendBlockReason, SendGateScope

    blocked = evaluate_send_gate(
        account=make_account(status=ch.ChannelAccountStatus.DISABLED),
        submission=ch.Submission(
            submission_id="s1", channel=ch.Channel.MERCADO_LIBRE,
            channel_account_key="ml-main-01", operation=ch.SubmissionOperation.PUBLISH,
            listing_key="lst", payload=make_payload(), created_by="a", created_at=t(1),
            status=ch.SubmissionStatus.QUEUED, queued_at=t(2),
        ),
    )
    assert blocked is not None
    assert blocked.reason is SendBlockReason.ACCOUNT_DISABLED
    assert blocked.scope is SendGateScope.ACCOUNT
    assert blocked.label  # 安全说明非空


# ---------------------------------------------------------------------------
# 4. 崩溃恢复 / 状态机护栏
# ---------------------------------------------------------------------------


def test_recovery_never_replays_unconfirmed_send() -> None:
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="plan-recover")
    submission = env.store.get_submission(result.submissions[0].submission_id)
    # 崩溃现场（claim 后、渠道结果未知）：
    sending = submission.send_started(at=t(6))
    env.store.save_submission(sending, expected_status=ch.SubmissionStatus.QUEUED)
    (job,) = env.store.list_jobs_for_submission(submission.submission_id)
    env.store.save_job(job.start(at=t(6)), expected_status=ch.JobStatus.PENDING)
    assert env.worker.recover() == 1
    recovered = env.store.get_submission(submission.submission_id)
    assert recovered.status is ch.SubmissionStatus.UNKNOWN
    assert recovered.attempts[-1].uncertain_reason is UncertainReason.RESPONSE_LOST
    assert env.ledger.exposure("sku-1") == (0, 5)
    assert len(env.adapter.calls) == 0
    # 恢复后不再产生任何新发送；UNKNOWN 只能走只读对账。
    assert env.worker.run_once() is False
    action = env.svc.reconcile_submission(_viewer_ctx(),
                                          submission_id=submission.submission_id, at=t(8))
    assert any(j.job_type == "channel.reconcile" for j in action.jobs)


def test_attempt_exchange_never_carries_payload_content_publicly() -> None:
    payload = make_payload({"title": "Sensitive Title", "publish": True, "extra": 1})
    exchange = build_attempt_exchange(payload, at=t(5), request_id="req-1")
    assert exchange.request_body is not None
    public = exchange.to_public()
    serialized = str(public)
    assert "Sensitive Title" not in serialized
    # 公开结构只含 body 元数据（kind/长度/哈希），不含正文内容。
    body = public["request_body"]
    assert set(body) == {"original_byte_length", "kind", "redacted",
                         "stored_byte_length", "stored_sha256"}




# ---------------------------------------------------------------------------
# 5. 原子 finalize：占用批次全有或全无（Codex 高风险验收）
# ---------------------------------------------------------------------------


def _seed_claimed_send(
    store: FakeChannelStore,
    *,
    sku: str = "sku-1",
    quantity: int = 5,
) -> tuple[ch.Submission, ch.Job]:
    """播种一条已原子领取（SENDING + RUNNING）的发送现场（供 store 直测）。"""
    frozen = make_payload()
    draft = ch.Submission(
        submission_id=f"sub-atomic-{sku}",
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01",
        operation=ch.SubmissionOperation.PUBLISH,
        listing_key=f"lst-atomic-{sku}",
        payload=frozen,
        created_by=_PUBLISHER,
        created_at=t(1),
    )
    queued = draft.queue(at=t(2))
    store.save_submission(queued)
    job = ch.Job(
        job_id=f"sub-atomic-{sku}.job.1",
        job_type="channel.publish",
        submission_id=queued.submission_id,
        created_by=_PUBLISHER,
        created_at=t(2),
        status=ch.JobStatus.PENDING,
    )
    store.create_job(job)
    running = job.start(at=t(3))
    sending = queued.send_started(at=t(3))
    store.claim_send(running, sending)
    return store.get_submission(queued.submission_id), store.get_job(job.job_id)


def _terminal_success(submission: ch.Submission, job: ch.Job) -> tuple[ch.Submission, ch.Job]:
    attempt = ch.SubmissionAttempt(
        attempt_id=f"{submission.submission_id}.att.1",
        submission_id=submission.submission_id,
        sequence=1,
        kind=ch.AttemptKind.SEND,
        outcome=ch.AttemptOutcome.SUCCEEDED,
        started_at=t(3),
        finished_at=t(4),
        exchange=ch.SanitizedExchange(request_headers={}, occurred_at=t(4)),
    )
    return submission.succeed(attempt), job.succeed(at=t(4))


def _effect(kind: str, sku: str, units: int = 5) -> "ch.SkuOccupancyEffect":
    from commerce_ops.application.channel.services import SkuOccupancyEffect

    return SkuOccupancyEffect(
        internal_sku=sku, channel_account_key="ml-main-01", base_units=units, kind=kind
    )


def test_finalize_rolls_back_all_effects_when_second_sku_fails() -> None:
    """多 SKU 批次第 N 项容量违规 → 整个 finalize 回滚：零部分占用、实体不变。"""
    ledger = LedgerInventory({"sku-a": 10, "sku-b": 0})
    store = FakeChannelStore(ledger=ledger).seed(make_account())
    sub_a, job_a = _seed_claimed_send(store, sku="sku-a")
    terminal_a, terminal_job_a = _terminal_success(sub_a, job_a)
    effects = (_effect("confirm", "sku-a"), _effect("confirm", "sku-b", 5))
    with pytest.raises(ConflictError):
        store.finalize_execution(
            submission=terminal_a, job=terminal_job_a, occupancy_effects=effects
        )
    # 零部分占用（第一个 SKU 的效果也回滚）；Submission/Job 保持执行中。
    assert ledger.exposure("sku-a") == (0, 0)
    assert ledger.exposure("sku-b") == (0, 0)
    assert store.get_submission("sub-atomic-sku-a").status is ch.SubmissionStatus.SENDING
    assert store.get_job("sub-atomic-sku-a.job.1").status is ch.JobStatus.RUNNING
    # 合法批次（仅 sku-a）可提交成功 → 占用在同一次 finalize 生效。
    store.finalize_execution(
        submission=terminal_a, job=terminal_job_a,
        occupancy_effects=(_effect("confirm", "sku-a"),),
    )
    assert ledger.exposure("sku-a") == (5, 0)
    assert store.get_submission("sub-atomic-sku-a").status is ch.SubmissionStatus.SUCCEEDED


def test_finalize_failure_leaves_zero_partial_occupancy_then_recovery_applies_once() -> None:
    """finalize 事务失败（提交前抛出）→ 零部分占用；恢复路径单次幂等施加安全占用。"""
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="plan-atomic")
    submission_id = result.submissions[0].submission_id
    env.store.finalize_failure = ConflictError(
        "transaction aborted", details={"field": "db", "reason": "commit_failed"}
    )
    with pytest.raises(ConflictError):
        env.worker.run_once()
    # 失败零部分占用，且 Submission/Job 仍处于执行中（等待恢复判定）。
    assert env.store.get_submission(submission_id).status is ch.SubmissionStatus.SENDING
    assert env.store.get_job(result.jobs[0].job_id).status is ch.JobStatus.RUNNING
    assert env.ledger.exposure("sku-1") == (0, 0)
    assert len(env.store.finalize_calls) == 0
    assert len(env.adapter.calls) == 1  # 渠道写已成功，但本地未确认
    # 重启恢复：单次把该未确认发送 fail-safe 为 UNKNOWN + 安全占用（同一原子调用）。
    env.store.finalize_failure = None
    assert env.worker.recover() == 1
    recovered = env.store.get_submission(submission_id)
    assert recovered.status is ch.SubmissionStatus.UNKNOWN
    assert recovered.attempts[-1].uncertain_reason is ch.UncertainReason.RESPONSE_LOST
    assert env.ledger.exposure("sku-1") == (0, 5)
    # 恢复幂等：第二次无效果，安全占用不重复增加。
    assert env.worker.recover() == 0
    assert env.ledger.exposure("sku-1") == (0, 5)
    assert len(env.adapter.calls) == 1  # 不把不确定写重放


def test_worker_occupancy_batch_contents_success_unknown_reconcile() -> None:
    """success/unknown/reconcile 的占用批次内容确定性（只经一次 finalize 提交）。"""
    from test_channel_services import confirm_scenario

    # success：两成员（variations 单 Listing）→ 一次 CONFIRM 批次。
    store = make_store_with_account(ledger=LedgerInventory({"sku-1": 10, "sku-2": 10}))
    pub = ctx_with_capabilities(
        Capability.READ, Capability.CHANNEL_SYNC, Capability.PRODUCT_WRITE,
        Capability.PRICING_WRITE, Capability.CHANNEL_PUBLISH, actor=_PUBLISHER,
    )
    confirmed = confirm_scenario(
        store, pub, plan_id="plan-batch",
        members=(make_member("sku-1", quantity=5), make_member("sku-2", quantity=3)),
    )[0]
    adapter = AdapterHarness()
    worker = ChannelWorker(
        store=store,
        adapters={ch.Channel.MERCADO_LIBRE: adapter},
        availability=FakeAvailabilityPort(store.ledger),
        write_gate=AllowWriteGate(),
        clock=lambda: t(60),
    )
    worker.run_once()
    (_, effects) = store.finalize_calls[-1]
    assert [(e.kind.value, e.internal_sku, e.base_units) for e in effects] == [
        ("confirm", "sku-1", 5), ("confirm", "sku-2", 3),
    ]
    assert store.ledger.exposure("sku-1") == (5, 0)
    assert store.ledger.exposure("sku-2") == (3, 0)
    assert len(store.finalize_calls) == 1  # 占用只经一次原子 finalize 落账

    # unknown：Adapter 超时 → MARK_UNKNOWN 批次（安全占用）。
    store2 = make_store_with_account(ledger=LedgerInventory({"sku-1": 10}))
    pub2 = ctx_with_capabilities(
        Capability.READ, Capability.CHANNEL_SYNC, Capability.PRODUCT_WRITE,
        Capability.PRICING_WRITE, Capability.CHANNEL_PUBLISH, actor=_PUBLISHER,
    )
    confirmed2 = confirm_scenario(store2, pub2, plan_id="plan-batch2",
                                  members=(make_member("sku-1", quantity=5),))[0]
    worker2 = ChannelWorker(
        store=store2,
        adapters={ch.Channel.MERCADO_LIBRE: AdapterHarness(on_publish=TimeoutError("t"))},
        availability=FakeAvailabilityPort(store2.ledger),
        write_gate=AllowWriteGate(),
        clock=lambda: t(100),
    )
    worker2.run_once()
    (_, effects2) = store2.finalize_calls[-1]
    assert [(e.kind.value, e.internal_sku, e.base_units) for e in effects2] == [
        ("mark_unknown", "sku-1", 5),
    ]
    assert store2.ledger.exposure("sku-1") == (0, 5)

    # reconcile found：未知占用 → CONFIRM_UNKNOWN 批次（一次提交转移）。
    action = ChannelCommandService(store=store2, write_gate=AllowWriteGate()).reconcile_submission(
        _viewer_ctx(), submission_id=confirmed2.submissions[0].submission_id, at=t(61)
    )
    assert any(j.job_type == "channel.reconcile" for j in action.jobs)
    worker2.run_once()
    (_, effects3) = store2.finalize_calls[-1]
    assert [(e.kind.value, e.internal_sku, e.base_units) for e in effects3] == [
        ("confirm_unknown", "sku-1", 5),
    ]
    assert store2.ledger.exposure("sku-1") == (5, 0)


def test_update_success_finalizes_with_empty_occupancy_batch() -> None:
    """update 不改变数量 → finalize 占用批次为空（无占用副作用）。"""
    env = Harness(on_hand={"sku-1": 10})
    result = env.confirm(plan_id="plan-up2")
    assert env.worker.run_once() is True
    env.store.finalize_calls.clear()
    # 播种 UPDATE Submission + channel.update Job。
    from test_channel_worker import _PUBLISHER as _PUB  # noqa: F401

    listing = env.store.get_listing(
        "ml-main-01", env.store.get_submission(result.submissions[0].submission_id).listing_key
    )
    draft = ch.Submission(
        submission_id="sub-up2",
        channel=ch.Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01",
        operation=ch.SubmissionOperation.UPDATE,
        listing_key=listing.listing_key,
        payload=make_payload({"title": "Nuevo", "update": True}),
        created_by=_PUBLISHER,
        created_at=t(200),
        plan_id=None,
    ).queue(at=t(200))
    env.store.save_submission(draft)
    env.store.create_job(ch.Job(
        job_id="sub-up2.job.1", job_type="channel.update", submission_id="sub-up2",
        created_by=_PUBLISHER, created_at=t(200), status=ch.JobStatus.PENDING,
    ))
    assert env.worker.run_once() is True
    (_, effects) = env.store.finalize_calls[-1]
    assert effects == ()
    assert env.ledger.exposure("sku-1") == (5, 0)  # 不变

def test_classified_failure_never_leaks_exception_content() -> None:
    err = ChannelError(kind=ChannelFailureKind.RATE_LIMIT, message="too many requests",
                       code="429", details={"retry_after": 5}, occurred_at=t(7))
    decision = classify_execution_failure(_RaisedFailure(err))
    assert decision.outcome is AttemptOutcome.FAILED
    public = decision.error.to_public()
    assert public["kind"] == "rate_limit" and public["code"] == "429"
    assert "secret" not in str(public)
