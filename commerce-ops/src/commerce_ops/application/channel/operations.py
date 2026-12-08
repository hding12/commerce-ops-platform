"""渠道动作级操作 helper（S6-01）——capability 门禁 + 纯迁移的组合层。

每个 helper 先以 ``ExecutionContext`` 显式校验能力（``permissions.py``），再调用
领域纯函数/迁移（返回**新不可变 DTO**，原对象不变）。**UI 不做授权**：任何入口要
执行以下动作必须经过本层（或其等价的显式能力校验）。

动作 → 能力映射（与 V2 5.2 角色能力一致）：

- ``set_channel_price``：``pricing.write``（Editor+）；AI 上下文（只有 ai.invoke）
  无法通过 —— AI 不得生成/修改价格。
- ``create_plan_draft``/``update_plan_draft``/``delete_draft_submission``：
  ``product.write``（Editor+ 可建/改草稿，无 channel.publish）。
- ``confirm_listing_plan``/``cancel_listing_plan``/``create_listing``/
  ``supersede_listing``/``create_submission``/``queue_submission``/
  ``cancel_submission``/``resubmit_submission``：``channel.publish``
  （仅 Publisher/Admin）。

数值纪律：售价/发布数量/``units_per_sale`` 等数值只来自**调用方显式提供**的用户
输入或确定性正式数据；本层不做任何数值推导/建议。payload 文档在
``confirm_listing_plan`` 处冻结（严格 canonical JSON bytes + SHA-256）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime

from commerce_ops.application.contracts.context import ExecutionContext
from commerce_ops.application.contracts.errors import InvalidArgumentError

from ._common import _invalid, clean_identity_token
from .accounts import ChannelAccount
from .listings import (
    ChannelListing,
    ListingLifecycleStatus,
    ListingMember,
)
from .payload import FrozenPayload, freeze_payload
from .permissions import require_listing_editor, require_price_editor, require_publisher
from .plans import ListingContent, ListingPlan, ListingMode, PlanMember, PlanValidation, InventoryPolicy
from .prices import ChannelPriceRecord, PriceHistory
from .submissions import Submission, SubmissionOperation


def set_channel_price(
    ctx: ExecutionContext,
    *,
    account: ChannelAccount,
    internal_sku: str,
    amount: int,
    occurred_at: datetime | None = None,
    note: str | None = None,
    packaging_id: str | None = None,
) -> ChannelPriceRecord:
    """录入一条渠道售价（追加式；CLP 正整数；AI 不得生成/修改价格）。

    需要 ``pricing.write``（Editor+）。返回新 ``ChannelPriceRecord``；
    历史追加由调用方经 ``PriceHistory.append`` 完成（无 update/delete）。
    """
    require_price_editor(ctx)
    return ChannelPriceRecord(
        channel=account.channel,
        channel_account_key=account.channel_account_key,
        internal_sku=internal_sku,
        amount=amount,
        set_by=ctx.actor,
        occurred_at=occurred_at,
        note=note,
        packaging_id=packaging_id,
    )


def append_price_history(
    history: PriceHistory, record: ChannelPriceRecord
) -> PriceHistory:
    """把价格记录追加进历史（返回新 ``PriceHistory``；仅限同 SKU/账号）。

    只做同账号/同 SKU 的一致性校验（防止误把别处记录混入）；历史**只增不改**。
    """
    if not isinstance(history, PriceHistory) or not isinstance(record, ChannelPriceRecord):
        raise _invalid("history", "invalid_type", "history and record types mismatch")
    if history.records:
        last = history.records[-1]
        if record.channel_account_key != last.channel_account_key:
            raise InvalidArgumentError(
                "price record account mismatch",
                details={"field": "channel_account_key", "reason": "account_mismatch"},
            )
        if record.internal_sku != last.internal_sku:
            raise InvalidArgumentError(
                "price record sku mismatch",
                details={"field": "internal_sku", "reason": "sku_mismatch"},
            )
        if record.packaging_id != last.packaging_id:
            raise InvalidArgumentError(
                "price record packaging mismatch",
                details={"field": "packaging_id", "reason": "packaging_mismatch"},
            )
    return history.append(record)


def create_plan_draft(
    ctx: ExecutionContext,
    *,
    plan_id: str,
    account: ChannelAccount,
    product_key: str,
    source_revision_id: str,
    listing_mode: ListingMode,
    members: Sequence[PlanMember],
    content: ListingContent,
    account_config_snapshot: Mapping[str, object],
    adapter_version: str,
    rules_version: str,
    schema_version: str,
    hero_version_refs: Sequence[str] = (),
    packaging_id: str | None = None,
    packaging_version: int | None = None,
    created_at: datetime | None = None,
) -> ListingPlan:
    """创建 Listing Plan 草稿（需要 ``product.write``，Editor+）。

    一个 Plan 只针对一个 Product、单一账号；组合方式由用户选择
    （``listing_mode``）。``account_config_snapshot`` 由账号默认发布配置在新建时
    确定性复制为显式字段（V2 12.1：确认后冻结实际值、无隐式继承）。
    """
    require_listing_editor(ctx)
    if not isinstance(content, ListingContent):
        raise _invalid("content", "invalid_content", "content must be a ListingContent")
    if not isinstance(account, ChannelAccount):
        raise _invalid("account", "invalid_account", "account must be a ChannelAccount")
    if not account.enabled:
        raise InvalidArgumentError(
            "account is disabled",
            details={"field": "status", "reason": "account_disabled"},
        )
    return ListingPlan(
        plan_id=plan_id,
        channel=account.channel,
        channel_account_key=account.channel_account_key,
        product_key=product_key,
        source_revision_id=source_revision_id,
        listing_mode=listing_mode,
        members=tuple(members),
        content=content,
        hero_version_refs=tuple(hero_version_refs),
        account_config_snapshot=dict(account_config_snapshot),
        adapter_version=adapter_version,
        rules_version=rules_version,
        schema_version=schema_version,
        created_by=ctx.actor,
        created_at=created_at,
        packaging_id=packaging_id,
        packaging_version=packaging_version,
        inventory_policy=InventoryPolicy.CHANNEL_DIRECT,
    )


def update_plan_draft(
    ctx: ExecutionContext,
    plan: ListingPlan,
    *,
    content: ListingContent | None = None,
    members: Sequence[PlanMember] | None = None,
    hero_version_refs: Sequence[str] | None = None,
    validation: PlanValidation | None = None,
    packaging_id: object = ...,
    packaging_version: object = ...,
    at: datetime | None = None,
) -> ListingPlan:
    """编辑草稿内容（需要 ``product.write``；只允许 draft；返回新 DTO）。"""
    require_listing_editor(ctx)
    return plan.update_draft(
        content=content,
        members=members,
        hero_version_refs=hero_version_refs,
        validation=validation,
        packaging_id=packaging_id,
        packaging_version=packaging_version,
        at=at,
    )


def confirm_listing_plan(
    ctx: ExecutionContext,
    plan: ListingPlan,
    *,
    payload_document: object,
    at: datetime | None = None,
) -> ListingPlan:
    """确认 Listing Plan 并**冻结**最终渠道 payload（需要 ``channel.publish``）。

    只允许 Publisher/Admin。payload 由调用方文档经严格 canonical JSON + SHA-256
    冻结；冻结后计划不可变（Worker 只能发送该 payload，V2 13.1）。payload 的
    schema 版本必须与计划一致。
    """
    require_publisher(ctx)
    if not isinstance(plan, ListingPlan):
        raise _invalid("plan", "invalid_plan", "plan must be a ListingPlan")
    payload = freeze_payload(
        payload_document,
        payload_schema_version=plan.schema_version,
        frozen_at=at,
    )
    return plan.confirm(payload, by=ctx.actor, at=at)


def cancel_listing_plan(
    ctx: ExecutionContext,
    plan: ListingPlan,
    *,
    reason: str,
    at: datetime | None = None,
    partial: bool = False,
) -> ListingPlan:
    """取消已确认计划（需要 ``channel.publish``；V2 13.4 保留历史）。"""
    require_publisher(ctx)
    return plan.cancel(reason=reason, by=ctx.actor, at=at, partial=partial)


def create_listing(
    ctx: ExecutionContext,
    *,
    listing_key: str,
    plan: ListingPlan,
    member_keys: Mapping[str, str] | None = None,
    supersedes_listing_key: str | None = None,
    created_at: datetime | None = None,
) -> ChannelListing:
    """为已确认计划创建本地 Channel Listing 身份（需要 ``channel.publish``）。

    ``member_keys``：internal_sku → member_key 映射（默认确定性派生
    ``<listing_key>-<internal_sku>``）；发布成功后外部 ID 经
    ``ChannelListing.record_external_ids`` 回填。``supersedes_listing_key``
    表示外部删除后的重新发布（不覆盖旧记录身份）。
    """
    require_publisher(ctx)
    if not isinstance(plan, ListingPlan):
        raise _invalid("plan", "invalid_plan", "plan must be a ListingPlan")
    if plan.status.value not in ("confirmed", "blocked_price_changed", "partially_canceled"):
        raise InvalidArgumentError(
            "listing creation requires a frozen plan",
            details={"field": "plan", "reason": "plan_not_confirmed"},
        )
    listing_key_text = clean_identity_token(listing_key, field="listing_key")
    resolved_keys: dict[str, str] = {}
    if member_keys is not None:
        if not isinstance(member_keys, Mapping):
            raise _invalid("member_keys", "not_a_mapping", "member_keys must be a mapping")
        for sku, key in member_keys.items():
            resolved_keys[clean_identity_token(sku, field="member_keys")] = clean_identity_token(
                key, field="member_keys"
            )
    seen: set[str] = set()
    members: list[ListingMember] = []
    for member in plan.members:
        member_key = resolved_keys.get(member.internal_sku, f"{listing_key_text}-{member.internal_sku}")
        if member_key in seen:
            raise _invalid("member_keys", "duplicate_member_key", "member keys must be unique")
        seen.add(member_key)
        members.append(
            ListingMember(
                member_key=member_key,
                product_key=plan.product_key,
                variant_key=member.variant_key,
                internal_sku=member.internal_sku,
                seller_sku=member.seller_sku,
            )
        )
    return ChannelListing(
        listing_key=listing_key_text,
        channel=plan.channel,
        channel_account_key=plan.channel_account_key,
        listing_mode=plan.listing_mode,
        members=tuple(members),
        product_key=plan.product_key,
        source_revision_id=plan.source_revision_id,
        created_from_plan_id=plan.plan_id,
        created_by=ctx.actor,
        created_at=created_at,
        lifecycle_status=ListingLifecycleStatus.ACTIVE,
        external_listing_id=None,
        supersedes_listing_key=supersedes_listing_key,
    )


def supersede_listing(
    ctx: ExecutionContext,
    previous_listing: ChannelListing,
    *,
    new_listing_key: str,
    created_at: datetime | None = None,
) -> ChannelListing:
    """外部删除后的重新发布：创建**新** Listing（需要 ``channel.publish``）。

    旧记录保留终态、外部 ID 不覆盖；新记录经 ``supersedes_listing_key`` 引用旧
    ``listing_key`` 建立替代关系，且其外部 ID 尚未回填。
    """
    require_publisher(ctx)
    if not isinstance(previous_listing, ChannelListing):
        raise _invalid(
            "previous_listing",
            "invalid_listing",
            "previous_listing must be a ChannelListing",
        )
    if previous_listing.external_listing_id is None:
        raise InvalidArgumentError(
            "supersede requires the previous listing to have been published",
            details={"field": "external_listing_id", "reason": "not_published"},
        )
    return previous_listing.supersede(
        new_listing_key=new_listing_key,
        by=ctx.actor,
        at=created_at,
    )


def create_submission(
    ctx: ExecutionContext,
    *,
    submission_id: str,
    operation: SubmissionOperation,
    listing: ChannelListing,
    payload: FrozenPayload,
    plan: ListingPlan | None = None,
    source_revision_id: str | None = None,
    resubmits_submission_id: str | None = None,
    created_at: datetime | None = None,
) -> Submission:
    """为一次渠道写操作创建 Submission 草稿（需要 ``channel.publish``）。

    payload 必须是已冻结的最终 payload（与计划/Listing 关联）；Submission 冻结
    payload 与哈希、不可覆盖；之后经 ``queue_submission`` 单次入队执行。
    """
    require_publisher(ctx)
    if not isinstance(listing, ChannelListing):
        raise _invalid("listing", "invalid_listing", "listing must be a ChannelListing")
    if not isinstance(payload, FrozenPayload):
        raise _invalid("payload", "invalid_payload", "payload must be a FrozenPayload")
    if plan is not None and not isinstance(plan, ListingPlan):
        raise _invalid("plan", "invalid_plan", "plan must be a ListingPlan")
    return Submission(
        submission_id=submission_id,
        channel=listing.channel,
        channel_account_key=listing.channel_account_key,
        operation=operation,
        listing_key=listing.listing_key,
        payload=payload,
        created_by=ctx.actor,
        created_at=created_at,
        plan_id=plan.plan_id if plan is not None else None,
        source_revision_id=source_revision_id,
        idempotency_key=None,
        resubmits_submission_id=resubmits_submission_id,
    )


def queue_submission(
    ctx: ExecutionContext, submission: Submission, *, at: datetime | None = None
) -> Submission:
    """把 Submission 入队（draft/confirmed → queued；需要 ``channel.publish``）。

    每次**人工确认**只触发一次渠道写请求（V2 12.5）：入队后由 Worker 领取执行，
    系统不自动重试。
    """
    require_publisher(ctx)
    if not isinstance(submission, Submission):
        raise _invalid("submission", "invalid_submission", "submission must be a Submission")
    return submission.queue(at=at)


def cancel_submission(
    ctx: ExecutionContext,
    submission: Submission,
    *,
    reason: str,
    at: datetime | None = None,
) -> Submission:
    """取消 Submission（需要 ``channel.publish``；V2 13.4）。

    只允许 ``confirmed``/``queued``/``blocked`` → ``canceled``；
    ``sending``/``unknown``/``succeeded`` 不可取消（fail-closed）。
    """
    require_publisher(ctx)
    if not isinstance(submission, Submission):
        raise _invalid("submission", "invalid_submission", "submission must be a Submission")
    return submission.cancel(reason=reason, by=ctx.actor, at=at)


def delete_draft_submission(
    ctx: ExecutionContext, submission: Submission
) -> None:
    """删除 Draft Submission 记录（需要 ``product.write``，Editor+；V2 13.4）。

    只有 ``draft`` 可删除；其余状态（含 confirmed）一律拒绝。
    """
    require_listing_editor(ctx)
    if not isinstance(submission, Submission):
        raise _invalid("submission", "invalid_submission", "submission must be a Submission")
    if not submission.can_delete:
        from commerce_ops.application.contracts.errors import InvalidStateError

        raise InvalidStateError(
            "only draft submissions may be deleted",
            details={"field": "status", "reason": "not_a_draft"},
        )


def resubmit_submission(
    ctx: ExecutionContext,
    submission: Submission,
    *,
    new_submission_id: str,
    payload: FrozenPayload | None = None,
    created_at: datetime | None = None,
) -> Submission:
    """显式「重新提交」（需要 ``channel.publish``；仅 Publisher/Admin）。

    只允许从**终态** ``failed``/``needs_review`` 发起；生成**新** Submission
    （新 id、新幂等键），经 ``resubmits_submission_id`` 引用原记录；payload 默认
    复用原冻结 payload（用户修正数据时自行提供新 payload）。旧记录保持终态。
    """
    require_publisher(ctx)
    if not isinstance(submission, Submission):
        raise _invalid("submission", "invalid_submission", "submission must be a Submission")
    from .submissions import SubmissionStatus

    if submission.status not in (SubmissionStatus.FAILED, SubmissionStatus.NEEDS_REVIEW):
        raise InvalidArgumentError(
            "resubmit requires a terminal failed or needs_review submission",
            details={"field": "status", "reason": "not_resubmittable"},
        )
    new_id = clean_identity_token(new_submission_id, field="new_submission_id")
    if new_id == submission.submission_id:
        raise InvalidArgumentError(
            "new submission id must differ from the original",
            details={"field": "new_submission_id", "reason": "same_submission_id"},
        )
    frozen = payload if payload is not None else submission.payload
    if not isinstance(frozen, FrozenPayload):
        raise _invalid("payload", "invalid_payload", "payload must be a FrozenPayload")
    return Submission(
        submission_id=new_id,
        channel=submission.channel,
        channel_account_key=submission.channel_account_key,
        operation=submission.operation,
        listing_key=submission.listing_key,
        payload=frozen,
        created_by=ctx.actor,
        created_at=created_at,
        plan_id=submission.plan_id,
        source_revision_id=submission.source_revision_id,
        idempotency_key=None,
        resubmits_submission_id=submission.submission_id,
    )
