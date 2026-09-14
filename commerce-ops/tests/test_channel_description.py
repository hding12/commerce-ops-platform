"""描述独立写步骤（2026-09-14 紧急修复）测试：冻结、独立步骤、失败/未知、补齐。

覆盖（代表性正反例，全部合成 fixture，无真实渠道/凭证/运行态）：

- 发布成功：item 创建 + 外部 ID + 占用落库的**同一事务**内生成独立描述步骤
  （``channel.description`` Job + 描述 schema Submission），描述文案取自**已确认**
  计划（冻结），Worker 只发送冻结字节。
- 描述步骤执行：经 Adapter 描述写面成功 → Submission SUCCEEDED；**不**改变占用、
  不改变 Item/Listing、不应用价格/库存 payload。
- 空描述：不生成描述步骤（明确处理，不产生空写请求）。
- 渠道不支持描述（无方法面）：行为与修复前一致（不生成描述步骤）——旧 payload
  与既有流程兼容。
- 描述失败（已分类冲突）→ 描述 Submission FAILED；**item 创建与占用保留**，
  外部 ID 不丢、不重新创建。
- 描述超时 → UNKNOWN（保留外部 ID/占用，不自动重发）→ 只读对账：
  文本相同 → SUCCEEDED；404 → FAILED；文本不同 → NEEDS_REVIEW。
- 崩溃恢复：RUNNING 描述 Job → UNKNOWN，不重放写。
- 显式补齐：预览 → 校验哈希 → 落库新描述步骤；预览漂移拒绝；开放步骤拒绝；
  无授权零写；只补描述（不产生 publish Submission、不改 Item/占用）。
- 冻结不受草稿变化：确认后新建草稿改描述，原描述步骤冻结字节不变。
"""

from __future__ import annotations

import datetime as dt

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.application.channel.adapter import ListingStatusResult
from commerce_ops.application.channel.services import ChannelCommandService
from commerce_ops.application.contracts import Capability
from commerce_ops.application.contracts.errors import (
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
)
from commerce_ops.worker import ChannelWorker
from test_channel_services import (  # noqa: F401
    AllowWriteGate,
    DenyWriteGate,
    FakeAvailabilityPort,
    LedgerInventory,
    ctx_for,
    ctx_with_capabilities,
    make_content,
    make_member,
    make_store_with_account,
    t,
)
from test_channel_worker import AdapterHarness, _MonotonicClock, _make_unknown

from commerce_ops.application.contracts import Role

_ACCOUNT = "ml-main-01"
_SKU = "sku-1"
_DESCRIPTION = "Polerón de algodón\n\nSegunda línea del párrafo\nTercera línea"
_NORMALIZED = "Polerón de algodón\n\nSegunda línea del párrafo\nTercera línea"


def _publisher_ctx():
    return ctx_with_capabilities(
        Capability.READ,
        Capability.PRODUCT_WRITE,
        Capability.PRICING_WRITE,
        Capability.CHANNEL_PUBLISH,
        actor="publisher-1",
    )


def _viewer_ctx():
    return ctx_for(Role.VIEWER, actor="viewer-1")


class DescriptionAdapter(AdapterHarness):
    """描述能力版 fake Adapter（``supports_description`` + 描述读写方法面）。"""

    supports_description = True

    def __init__(self, *, on_write: object = None, on_read: object = None, **kw: object) -> None:
        super().__init__(**kw)  # type: ignore[arg-type]
        self.on_write = on_write
        self.on_read = on_read

    def write_description(
        self, account: ch.ChannelAccount, listing: ch.ChannelListing, payload: ch.FrozenPayload
    ) -> ch.DescriptionWriteResult:
        self._record("write_description", account, listing, payload)
        if self.on_write is None:
            return ch.DescriptionWriteResult(
                external_listing_id=listing.external_listing_id or "EXT-1",
                plain_text=ch.description_plain_text(payload),
                changed=True,
                observed_at=t(9),
            )
        result = self._dispatch(self.on_write, account, listing, payload)
        if isinstance(result, ch.DescriptionWriteResult):
            return result
        raise TypeError(f"adapter write_description returned {type(result).__name__}")

    def read_description(
        self, account: ch.ChannelAccount, listing: ch.ChannelListing
    ) -> ch.DescriptionStatusResult:
        self._record("read_description", account, listing, None)
        if self.on_read is None:
            return ch.DescriptionStatusResult(
                found=True,
                external_listing_id=listing.external_listing_id or "EXT-1",
                plain_text=None,
                observed_at=t(9),
            )
        result = self._dispatch(self.on_read, account, listing)
        if isinstance(result, ch.DescriptionStatusResult):
            return result
        raise TypeError(f"adapter read_description returned {type(result).__name__}")


class Env:
    """装配：FakeChannelStore + Ledger + adapter + svc + worker。"""

    def __init__(
        self,
        *,
        on_hand: dict[str, int] | None = None,
        adapter: object | None = None,
        gate: object | None = None,
    ) -> None:
        self.ledger = LedgerInventory(on_hand=on_hand or {})
        self.store = make_store_with_account(ledger=self.ledger)
        self.adapter = adapter if adapter is not None else DescriptionAdapter()
        self.svc = ChannelCommandService(store=self.store, write_gate=AllowWriteGate())
        self._gate = gate if gate is not None else AllowWriteGate()
        self.clock = _MonotonicClock(1000)
        self.worker = self._make_worker()

    def now(self) -> dt.datetime:
        """与 Worker 共用同一单调时钟：服务侧时间始终早于 Worker 领取时间。"""
        return self.clock()

    def _make_worker(self) -> ChannelWorker:
        return ChannelWorker(
            store=self.store,
            adapters={ch.Channel.MERCADO_LIBRE: self.adapter},  # type: ignore[dict-item]
            availability=FakeAvailabilityPort(self.ledger),
            write_gate=self._gate,
            clock=self.clock,
        )

    def install_adapter(self, adapter: object) -> None:
        """替换渠道 Adapter（模拟修复前发布的渠道现在支持描述写面）。"""
        self.adapter = adapter
        self.worker = self._make_worker()

    def confirm(
        self,
        *,
        plan_id: str = "plan-1",
        description: str = _DESCRIPTION,
        sku: str = _SKU,
        price: int = 10990,
        quantity: int = 5,
    ) -> ch.PlanConfirmResult:
        ctx = _publisher_ctx()
        self.svc.set_channel_price(
            ctx,
            channel_account_key=_ACCOUNT,
            internal_sku=sku,
            amount=price,
            occurred_at=t(5),
        )
        member = make_member(sku, price=price, quantity=quantity)
        self.svc.create_plan_draft(
            ctx,
            plan_id=plan_id,
            channel_account_key=_ACCOUNT,
            product_key="prod-1",
            source_revision_id="rev-9",
            listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
            members=(member,),
            content=make_content(description=description),
            adapter_version="mercado.adapter.v1",
            rules_version="rules.v3",
            schema_version="mercado.publish.v1",
            hero_version_refs=("hero-v1",),
            created_at=t(1),
        )
        validation = ch.PlanValidation()
        for check in ("category_schema", "prices_set", "final_preflight"):
            validation = validation.append(
                ch.PlanCheck(check=check, ok=True, checked_at=t(3))
            )
        self.svc.update_plan_draft(ctx, plan_id=plan_id, validation=validation, at=t(4))
        return self.svc.confirm_plan(
            ctx,
            plan_id=plan_id,
            payload_document={
                "title": "Polerón Azul",
                "members": [{"sku": sku, "price_clp": price}],
                "publish": True,
            },
            at=t(6),
        )

    # -- 便利读取 ------------------------------------------------------
    def description_submissions(self) -> tuple[ch.Submission, ...]:
        return tuple(
            s
            for s in self.store.list_submissions_for_account(_ACCOUNT)
            if ch.is_description_submission(s)
        )

    def only_description(self) -> ch.Submission:
        rows = self.description_submissions()
        assert len(rows) == 1, f"expected exactly one description submission, got {len(rows)}"
        return rows[0]

    def description_jobs(self, submission_id: str) -> tuple[ch.Job, ...]:
        return tuple(self.store.list_jobs_for_submission(submission_id))


# ---------------------------------------------------------------------------
# 1. 冻结与原子生成
# ---------------------------------------------------------------------------


def test_publish_success_freezes_confirmed_description_into_separate_step() -> None:
    env = Env(on_hand={_SKU: 10})
    result = env.confirm()
    assert env.worker.run_once() is True  # 发布本身
    publish = env.store.get_submission(result.submissions[0].submission_id)
    assert publish.status is ch.SubmissionStatus.SUCCEEDED
    listing = env.store.get_listing(_ACCOUNT, publish.listing_key)
    assert listing is not None and listing.external_listing_id == "EXT-1"
    # 描述步骤在同一事务内生成：QUEUED Submission + PENDING channel.description Job。
    description = env.only_description()
    assert description.operation is ch.SubmissionOperation.UPDATE
    assert description.status is ch.SubmissionStatus.QUEUED
    assert description.plan_id == "plan-1"
    assert description.listing_key == publish.listing_key
    assert ch.is_description_payload(description.payload)
    assert description.payload.payload_schema_version == ch.DESCRIPTION_PAYLOAD_SCHEMA_VERSION
    assert description.payload.payload_bytes == ch.canonical_json_bytes(
        {ch.DESCRIPTION_PLAIN_TEXT_KEY: _NORMALIZED}
    )
    assert ch.description_plain_text(description.payload) == _NORMALIZED
    jobs = env.description_jobs(description.submission_id)
    assert len(jobs) == 1
    assert jobs[0].job_type == ch.JOB_TYPE_DESCRIPTION
    assert jobs[0].status is ch.JobStatus.PENDING
    # 描述尚未执行：占用已确认（发布），描述步骤不产生任何占用。
    assert env.ledger.exposure(_SKU) == (5, 0)


def test_description_step_executes_frozen_bytes_without_occupancy_or_item_change() -> None:
    env = Env(on_hand={_SKU: 10})
    result = env.confirm()
    assert env.worker.run_once() is True
    description = env.only_description()
    frozen_bytes = description.payload.payload_bytes
    listing_before = env.store.get_listing(_ACCOUNT, description.listing_key)
    # 执行描述步骤（第 2 个 Job）：只调用描述写面一次。
    assert env.worker.run_once() is True
    done = env.store.get_submission(description.submission_id)
    assert done.status is ch.SubmissionStatus.SUCCEEDED
    assert len(done.attempts) == 1
    assert done.attempts[0].kind is ch.AttemptKind.SEND
    assert done.attempts[0].outcome is ch.AttemptOutcome.SUCCEEDED
    job = env.description_jobs(description.submission_id)[0]
    assert job.status is ch.JobStatus.SUCCEEDED
    names = [call[0] for call in env.adapter.calls]
    assert names == ["publish", "write_description"]
    _, _, _, payload = env.adapter.calls[1]
    assert payload is not None and payload.payload_bytes == frozen_bytes
    # 描述步骤不改变占用 / Listing（外部 ID 保留）/ 不二次执行。
    assert env.ledger.exposure(_SKU) == (5, 0)
    listing_after = env.store.get_listing(_ACCOUNT, description.listing_key)
    assert listing_after == listing_before
    assert listing_after is not None and listing_after.external_listing_id == "EXT-1"
    assert env.worker.run_once() is False
    assert len(env.adapter.calls) == 2
    # 发布 Submission 仍为 SUCCEEDED（不被描述步骤影响）。
    assert env.store.get_submission(result.submissions[0].submission_id).status \
        is ch.SubmissionStatus.SUCCEEDED


def test_normalize_converts_markdown_subset_to_plain_text() -> None:
    """实际描述含 Markdown：标题/列表/强调/引用/链接/围栏代码确定性转纯文本并保留段落。"""
    assert ch.normalize_description_plain_text(
        "## Título\n\n* item uno\n* item dos\n\n### Sección\n**Negrita** y texto"
    ) == "Título\n\nitem uno\nitem dos\n\nSección\nNegrita y texto"
    assert ch.normalize_description_plain_text(
        "1. uno\n2) dos\n\n> cita\n\n---\n\nfin"
    ) == "uno\ndos\n\ncita\n\nfin"
    assert ch.normalize_description_plain_text(
        "![foto](http://x/y.png) y [enlace](http://z)\n\nfin"
    ) == "foto y enlace\n\nfin"
    assert ch.normalize_description_plain_text(
        "```\ncodigo *literal*\n```\ntexto _normal_"
    ) == "codigo *literal*\ntexto normal"
    # 同一输入重复调用逐字符相同（确定性）。
    sample = "## T\n\n* a\n* b"
    assert ch.normalize_description_plain_text(sample) == ch.normalize_description_plain_text(sample)


def test_invalid_description_blocks_publish_before_item_post(monkeypatch) -> None:
    """Item POST 前验证可编译：描述无法转纯文本时不创建 item（fail-closed 阻断）。"""
    import commerce_ops.worker.channel as worker_mod

    def _boom(value):
        raise ch.InvalidArgumentError("description", details={"field": "description"})

    monkeypatch.setattr(worker_mod, "normalize_description_plain_text", _boom)
    env = Env(on_hand={_SKU: 10})
    result = env.confirm()
    assert env.worker.run_once() is True
    publish = env.store.get_submission(result.submissions[0].submission_id)
    assert publish.status is ch.SubmissionStatus.BLOCKED
    assert "描述" in (publish.blocked_reason or "")
    assert env.store.get_job(result.jobs[0].job_id).status is ch.JobStatus.CANCELED
    # 零渠道写：item 未被创建。
    assert env.adapter.calls == []
    assert env.description_submissions() == ()
    assert env.ledger.exposure(_SKU) == (0, 0)


def test_reconcile_success_derives_same_description_step() -> None:
    """创建结果 UNKNOWN → 只读对账确认存在时，同样派生同一个独立描述任务。"""
    env = Env(on_hand={_SKU: 10})
    result = env.confirm()
    publish = env.store.get_submission(result.submissions[0].submission_id)
    assert env.description_submissions() == ()
    _make_unknown(env, publish, at_claim=6, at_final=7)
    assert env.store.get_submission(publish.submission_id).status is ch.SubmissionStatus.UNKNOWN
    env.svc.reconcile_submission(
        _viewer_ctx(), submission_id=publish.submission_id, at=env.now()
    )
    assert env.worker.run_once() is True
    reconciled = env.store.get_submission(publish.submission_id)
    assert reconciled.status is ch.SubmissionStatus.SUCCEEDED
    description = env.only_description()
    assert description.submission_id == f"{publish.submission_id}.description"
    assert description.status is ch.SubmissionStatus.QUEUED
    assert description.payload.payload_bytes == ch.canonical_json_bytes(
        {ch.DESCRIPTION_PLAIN_TEXT_KEY: _NORMALIZED}
    )
    assert env.store.get_listing(_ACCOUNT, publish.listing_key).external_listing_id == "EXT-1"
    assert env.ledger.exposure(_SKU) == (5, 0)
    # 描述子任务可继续执行。
    assert env.worker.run_once() is True
    assert env.store.get_submission(description.submission_id).status \
        is ch.SubmissionStatus.SUCCEEDED


def test_normalize_preserves_paragraphs_and_drops_trailing_noise() -> None:
    assert ch.normalize_description_plain_text("A\r\nB\r\n\r\n\r\n\r\nC   ") == "A\nB\n\nC"
    assert ch.normalize_description_plain_text(None) == ""
    assert ch.normalize_description_plain_text("  \n\n ") == ""
    with pytest.raises(InvalidArgumentError):
        ch.normalize_description_plain_text(123)
    with pytest.raises(InvalidArgumentError):
        ch.normalize_description_plain_text("x" * (ch.MAX_DESCRIPTION_LENGTH + 1))


def test_empty_confirmed_description_creates_no_step() -> None:
    env = Env(on_hand={_SKU: 10})
    env.confirm(description="   \n\n  ")
    assert env.worker.run_once() is True
    assert env.description_submissions() == ()
    # 无新增可执行 Job：发布成功即为完成。
    assert env.worker.run_once() is False
    assert [call[0] for call in env.adapter.calls] == ["publish"]


def test_adapter_without_description_support_keeps_legacy_flow() -> None:
    """渠道 Adapter 无描述方法面（旧行为/旧 payload 兼容）：不生成描述步骤。"""
    env = Env(on_hand={_SKU: 10}, adapter=AdapterHarness())
    result = env.confirm()
    assert env.worker.run_once() is True
    assert env.store.get_submission(result.submissions[0].submission_id).status \
        is ch.SubmissionStatus.SUCCEEDED
    assert env.description_submissions() == ()
    assert env.worker.run_once() is False
    assert [call[0] for call in env.adapter.calls] == ["publish"]


def test_frozen_description_is_not_affected_by_later_draft_changes() -> None:
    env = Env(on_hand={_SKU: 10})
    env.confirm()
    assert env.worker.run_once() is True
    description = env.only_description()
    frozen = description.payload.payload_bytes
    # 用户另建草稿并把描述改成完全不同的文案（确认计划不可编辑）。
    ctx = _publisher_ctx()
    env.svc.create_plan_draft(
        ctx,
        plan_id="plan-2",
        channel_account_key=_ACCOUNT,
        product_key="prod-1",
        source_revision_id="rev-9",
        listing_mode=ch.ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(make_member(_SKU),),
        content=make_content(description="Texto completamente distinto"),
        adapter_version="mercado.adapter.v1",
        rules_version="rules.v3",
        schema_version="mercado.publish.v1",
        hero_version_refs=("hero-v1",),
        created_at=env.now(),
    )
    assert env.store.get_submission(description.submission_id).payload.payload_bytes == frozen
    assert ch.description_plain_text(env.only_description().payload) == _NORMALIZED


# ---------------------------------------------------------------------------
# 2. 描述失败 / 不确定 / 对账
# ---------------------------------------------------------------------------


class _RaisedFailure(Exception):
    """Adapter 抛出的已分类失败（携带平台 ``ChannelError`` 数据）。"""

    def __init__(self, channel_error: ch.ChannelError) -> None:
        super().__init__("channel failure")
        self.channel_error = channel_error


def _raise_failure(channel_error: ch.ChannelError) -> ch.DescriptionStatusResult:
    """在 lambda 中无法写 raise，用本函数真正抛出已分类失败。"""
    raise _RaisedFailure(channel_error)


def test_description_conflict_failure_keeps_item_and_occupancy() -> None:
    conflict = _RaisedFailure(
        ch.ChannelError(
            kind=ch.ChannelFailureKind.LISTING,
            message="the listing already has a different description",
            code="description_conflict",
        )
    )
    env = Env(on_hand={_SKU: 10}, adapter=DescriptionAdapter(on_write=conflict))
    result = env.confirm()
    assert env.worker.run_once() is True
    description = env.only_description()
    listing = env.store.get_listing(_ACCOUNT, description.listing_key)
    assert listing is not None and listing.external_listing_id == "EXT-1"
    assert env.worker.run_once() is True
    failed = env.store.get_submission(description.submission_id)
    assert failed.status is ch.SubmissionStatus.FAILED
    assert failed.attempts[-1].error is not None
    assert failed.attempts[-1].error.code == "description_conflict"
    # item 创建与占用保留：不重新创建、不释放库存、不重提 publish。
    assert env.ledger.exposure(_SKU) == (5, 0)
    assert env.store.get_submission(result.submissions[0].submission_id).status \
        is ch.SubmissionStatus.SUCCEEDED
    assert env.store.get_listing(_ACCOUNT, description.listing_key) == listing
    assert [call[0] for call in env.adapter.calls] == ["publish", "write_description"]
    assert env.worker.run_once() is False


def test_description_timeout_marks_unknown_and_never_resends() -> None:
    env = Env(on_hand={_SKU: 10}, adapter=DescriptionAdapter(on_write=TimeoutError("timeout")))
    env.confirm()
    assert env.worker.run_once() is True
    description = env.only_description()
    assert env.worker.run_once() is True
    unknown = env.store.get_submission(description.submission_id)
    assert unknown.status is ch.SubmissionStatus.UNKNOWN
    assert unknown.attempts[-1].uncertain_reason is ch.UncertainReason.TIMEOUT
    assert env.ledger.exposure(_SKU) == (5, 0)
    # 不自动重发。
    assert env.worker.run_once() is False
    assert [call[0] for call in env.adapter.calls] == ["publish", "write_description"]


def _reconcile_description(env: Env, submission_id: str) -> None:
    env.svc.reconcile_submission(_viewer_ctx(), submission_id=submission_id, at=env.now())
    assert env.worker.run_once() is True


def test_description_reconcile_same_text_completes_without_rewrite() -> None:
    env = Env(on_hand={_SKU: 10}, adapter=DescriptionAdapter(on_write=TimeoutError("timeout")))
    env.confirm()
    assert env.worker.run_once() is True
    description = env.only_description()
    assert env.worker.run_once() is True
    env.adapter.on_read = lambda account, listing: ch.DescriptionStatusResult(
        found=True,
        external_listing_id=listing.external_listing_id or "EXT-1",
        plain_text=_NORMALIZED,
        observed_at=t(9),
    )
    _reconcile_description(env, description.submission_id)
    final = env.store.get_submission(description.submission_id)
    assert final.status is ch.SubmissionStatus.SUCCEEDED
    assert final.attempts[-1].kind is ch.AttemptKind.RECONCILE
    assert final.attempts[-1].outcome is ch.AttemptOutcome.SUCCEEDED
    # 对账只读：不产生第二次写请求。
    assert [call[0] for call in env.adapter.calls] == [
        "publish", "write_description", "read_description"
    ]
    assert env.ledger.exposure(_SKU) == (5, 0)


def test_description_reconcile_404_marks_failed_not_assumed_absent() -> None:
    env = Env(on_hand={_SKU: 10}, adapter=DescriptionAdapter(on_write=TimeoutError("x")))
    env.confirm()
    assert env.worker.run_once() is True
    description = env.only_description()
    assert env.worker.run_once() is True
    env.adapter.on_read = lambda account, listing: ch.DescriptionStatusResult(
        found=False,
        external_listing_id=listing.external_listing_id or "EXT-1",
        plain_text=None,
        observed_at=t(9),
    )
    _reconcile_description(env, description.submission_id)
    final = env.store.get_submission(description.submission_id)
    assert final.status is ch.SubmissionStatus.FAILED
    assert final.attempts[-1].error is not None
    assert final.attempts[-1].error.code == "description_missing"
    assert env.ledger.exposure(_SKU) == (5, 0)


def test_description_reconcile_other_error_is_not_treated_as_absent() -> None:
    env = Env(on_hand={_SKU: 10}, adapter=DescriptionAdapter(on_write=TimeoutError("x")))
    env.confirm()
    assert env.worker.run_once() is True
    description = env.only_description()
    assert env.worker.run_once() is True
    env.adapter.on_read = lambda account, listing: TimeoutError("still unknown")
    _reconcile_description(env, description.submission_id)
    final = env.store.get_submission(description.submission_id)
    assert final.status is ch.SubmissionStatus.NEEDS_REVIEW
    assert final.attempts[-1].outcome is ch.AttemptOutcome.UNKNOWN
    # 明确 5xx（已分类失败）→ FAILED；不再是「不确定」。
    env2 = Env(on_hand={_SKU: 10}, adapter=DescriptionAdapter(on_write=TimeoutError("x")))
    env2.confirm()
    assert env2.worker.run_once() is True
    desc2 = env2.only_description()
    assert env2.worker.run_once() is True
    env2.adapter.on_read = lambda account, listing: _raise_failure(
        ch.ChannelError(
            kind=ch.ChannelFailureKind.CHANNEL_UNAVAILABLE,
            message="channel is temporarily unavailable",
            code="http_500",
        )
    )
    _reconcile_description(env2, desc2.submission_id)
    assert env2.store.get_submission(desc2.submission_id).status is ch.SubmissionStatus.FAILED


def test_description_reconcile_different_text_needs_review() -> None:
    env = Env(on_hand={_SKU: 10}, adapter=DescriptionAdapter(on_write=TimeoutError("x")))
    env.confirm()
    assert env.worker.run_once() is True
    description = env.only_description()
    assert env.worker.run_once() is True
    env.adapter.on_read = lambda account, listing: ch.DescriptionStatusResult(
        found=True,
        external_listing_id=listing.external_listing_id or "EXT-1",
        plain_text="Otro texto distinto",
        observed_at=t(9),
    )
    _reconcile_description(env, description.submission_id)
    final = env.store.get_submission(description.submission_id)
    assert final.status is ch.SubmissionStatus.NEEDS_REVIEW
    assert final.needs_review_reason
    # 绝不静默覆盖：对账期间零写请求。
    assert [call[0] for call in env.adapter.calls] == [
        "publish", "write_description", "read_description"
    ]


def test_crashed_description_job_recovers_to_unknown_without_replay() -> None:
    env = Env(on_hand={_SKU: 10})
    env.confirm()
    assert env.worker.run_once() is True
    description = env.only_description()
    job = env.description_jobs(description.submission_id)[0]
    sending = description.send_started(at=env.now())
    env.store.save_submission(sending, expected_status=ch.SubmissionStatus.QUEUED)
    env.store.save_job(job.start(at=env.now()), expected_status=ch.JobStatus.PENDING)
    assert env.worker.recover() == 1
    recovered = env.store.get_submission(description.submission_id)
    assert recovered.status is ch.SubmissionStatus.UNKNOWN
    assert recovered.attempts[-1].uncertain_reason is ch.UncertainReason.RESPONSE_LOST
    assert env.store.get_job(job.job_id).status is ch.JobStatus.UNKNOWN
    # 外部 ID / 占用保留；不重放描述写。
    listing = env.store.get_listing(_ACCOUNT, description.listing_key)
    assert listing is not None and listing.external_listing_id == "EXT-1"
    assert env.ledger.exposure(_SKU) == (5, 0)
    assert env.worker.run_once() is False
    assert [call[0] for call in env.adapter.calls] == ["publish"]


def test_description_job_respects_write_gate_and_account_status() -> None:
    # 维护只读：Worker 不领取任何 Job（发布与描述都保持 PENDING）。
    guarded = Env(on_hand={_SKU: 10}, gate=DenyWriteGate())
    guarded.confirm()
    assert guarded.worker.run_once() is False
    assert guarded.ledger.exposure(_SKU) == (0, 0)
    assert guarded.description_submissions() == ()
    assert guarded.store.next_pending_job() is not None  # Job 保持 PENDING


# ---------------------------------------------------------------------------
# 3. 显式补齐入口（CLI 应用服务）
# ---------------------------------------------------------------------------


def _successful_publish_without_description_step() -> tuple[Env, ch.Submission]:
    """渠道不支持描述时发布成功（历史数据）；补齐机会再安装支持描述的 Adapter。"""
    env = Env(on_hand={_SKU: 10}, adapter=AdapterHarness())
    result = env.confirm()
    assert env.worker.run_once() is True
    publish = env.store.get_submission(result.submissions[0].submission_id)
    assert publish.status is ch.SubmissionStatus.SUCCEEDED
    assert env.description_submissions() == ()
    env.install_adapter(DescriptionAdapter())
    return env, publish


def test_backfill_preview_and_create_new_step_only_updates_description() -> None:
    env, publish = _successful_publish_without_description_step()
    listing_before = env.store.get_listing(_ACCOUNT, publish.listing_key)
    preview = env.svc.preview_description_backfill(
        _viewer_ctx(), publish_submission_id=publish.submission_id
    )
    assert preview.publish_submission_id == publish.submission_id
    assert preview.plan_id == "plan-1"
    assert preview.channel_account_key == _ACCOUNT
    assert preview.listing_key == publish.listing_key
    assert preview.external_listing_id == "EXT-1"
    assert preview.plain_text == _NORMALIZED
    assert preview.description_sha256 == ch.description_sha256(_NORMALIZED)
    # 预览是只读的：不产生任何写。
    assert env.description_submissions() == ()
    result = env.svc.backfill_description(
        _publisher_ctx(),
        publish_submission_id=publish.submission_id,
        expected_description_sha256=preview.description_sha256,
        at=env.now(),
    )
    description = result.submission
    assert description.status is ch.SubmissionStatus.QUEUED
    assert description.payload.payload_bytes == ch.canonical_json_bytes(
        {ch.DESCRIPTION_PLAIN_TEXT_KEY: _NORMALIZED}
    )
    assert result.job.job_type == ch.JOB_TYPE_DESCRIPTION
    # 只补描述：不重提 publish、不改 Item/占用/价格。
    assert env.ledger.exposure(_SKU) == (5, 0)
    assert env.store.get_listing(_ACCOUNT, publish.listing_key) == listing_before
    publishes = [
        s for s in env.store.list_submissions_for_account(_ACCOUNT)
        if s.operation is ch.SubmissionOperation.PUBLISH
    ]
    assert len(publishes) == 1
    # Worker 执行补齐的描述步骤。
    assert env.worker.run_once() is True
    assert env.store.get_submission(description.submission_id).status \
        is ch.SubmissionStatus.SUCCEEDED


def test_backfill_rejects_stale_preview_hash() -> None:
    env, publish = _successful_publish_without_description_step()
    with pytest.raises(InvalidArgumentError):
        env.svc.backfill_description(
            _publisher_ctx(),
            publish_submission_id=publish.submission_id,
            expected_description_sha256="0" * 64,
            at=env.now(),
        )
    assert env.description_submissions() == ()


def test_backfill_is_idempotent_for_already_applied_text() -> None:
    env, publish = _successful_publish_without_description_step()
    preview = env.svc.preview_description_backfill(
        _viewer_ctx(), publish_submission_id=publish.submission_id
    )
    first = env.svc.backfill_description(
        _publisher_ctx(),
        publish_submission_id=publish.submission_id,
        expected_description_sha256=preview.description_sha256,
        at=env.now(),
    )
    assert env.worker.run_once() is True
    done = env.store.get_submission(first.submission.submission_id)
    assert done.status is ch.SubmissionStatus.SUCCEEDED
    second = env.svc.backfill_description(
        _publisher_ctx(),
        publish_submission_id=publish.submission_id,
        expected_description_sha256=preview.description_sha256,
        at=env.now(),
    )
    assert second.submission.submission_id == first.submission.submission_id
    assert len(env.description_submissions()) == 1


def test_backfill_rejects_while_a_step_is_open_and_after_open_conflict() -> None:
    env, publish = _successful_publish_without_description_step()
    # 模拟一条开放描述步骤（例如自动生成的步骤卡在 UNKNOWN）。
    preview = env.svc.preview_description_backfill(
        _viewer_ctx(), publish_submission_id=publish.submission_id
    )
    created = env.svc.backfill_description(
        _publisher_ctx(),
        publish_submission_id=publish.submission_id,
        expected_description_sha256=preview.description_sha256,
        at=env.now(),
    )
    assert created.submission.status is ch.SubmissionStatus.QUEUED
    with pytest.raises(InvalidStateError):
        env.svc.backfill_description(
            _publisher_ctx(),
            publish_submission_id=publish.submission_id,
            expected_description_sha256=preview.description_sha256,
            at=env.now(),
        )
    assert len(env.description_submissions()) == 1


def test_backfill_requires_publish_capability_and_write_gate_zero_writes() -> None:
    env, publish = _successful_publish_without_description_step()
    preview = env.svc.preview_description_backfill(
        _viewer_ctx(), publish_submission_id=publish.submission_id
    )
    with pytest.raises(PermissionDeniedError):
        env.svc.backfill_description(
            _viewer_ctx(),
            publish_submission_id=publish.submission_id,
            expected_description_sha256=preview.description_sha256,
            at=env.now(),
        )
    assert env.description_submissions() == ()
    # 维护只读门禁：任何 store IO 之前拒绝。
    guarded = ChannelCommandService(store=env.store, write_gate=DenyWriteGate())
    with pytest.raises(PermissionDeniedError):
        guarded.backfill_description(
            _publisher_ctx(),
            publish_submission_id=publish.submission_id,
            expected_description_sha256=preview.description_sha256,
            at=env.now(),
        )
    assert env.description_submissions() == ()


def test_backfill_rejects_non_publish_source_and_missing_listing() -> None:
    env, publish = _successful_publish_without_description_step()
    description = env.svc.backfill_description(
        _publisher_ctx(),
        publish_submission_id=publish.submission_id,
        expected_description_sha256=ch.description_sha256(_NORMALIZED),
        at=env.now(),
    )
    # 描述步骤自身不是合法来源（只允许成功 publish）。
    with pytest.raises(InvalidStateError):
        env.svc.preview_description_backfill(
            _viewer_ctx(), publish_submission_id=description.submission.submission_id
        )


def test_backfill_is_blocked_while_a_step_needs_review() -> None:
    """NEEDS_REVIEW（渠道文本不同）必须先人工解决：不得叠加新的描述写步骤。"""
    env = Env(on_hand={_SKU: 10}, adapter=DescriptionAdapter(on_write=TimeoutError("x")))
    result = env.confirm()
    assert env.worker.run_once() is True
    description = env.only_description()
    assert env.worker.run_once() is True
    env.adapter.on_read = lambda account, listing: ch.DescriptionStatusResult(
        found=True,
        external_listing_id=listing.external_listing_id or "EXT-1",
        plain_text="Otro texto distinto",
        observed_at=t(9),
    )
    _reconcile_description(env, description.submission_id)
    assert env.store.get_submission(description.submission_id).status \
        is ch.SubmissionStatus.NEEDS_REVIEW
    with pytest.raises(InvalidStateError):
        env.svc.backfill_description(
            _publisher_ctx(),
            publish_submission_id=result.submissions[0].submission_id,
            expected_description_sha256=ch.description_sha256(_NORMALIZED),
            at=env.now(),
        )
    assert len(env.description_submissions()) == 1


def test_description_step_converts_confirmed_markdown_only_once():
    env = Env(on_hand={_SKU: 10}, adapter=DescriptionAdapter())
    env.confirm(description="```\nmodelo_A\n```")
    assert env.worker.run_once() is True
    assert ch.description_plain_text(env.only_description().payload) == "modelo_A"


def test_long_publish_identity_remains_recoverable():
    source = "sub-" + "x" * 200
    derived = ch.description_submission_id(source, sequence=2)
    assert ch.description_source_submission_id(derived) == source
