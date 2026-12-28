"""单 Worker 渠道执行循环 + 发送前安全门禁（S6-04B，V2 13.x）。

``ChannelWorker`` 是**唯一执行渠道写**的进程内引擎：逐 Job 领取（原子 CAS）、
发送前安全门禁（只检查、不修改）、渠道写（publish/update）、只读对账
（reconcile）、崩溃恢复。边界（本模块 docstring 即契约）：

- **只经 Port**：``ChannelStore``（Repository Port，见
  ``application.channel.services``）、``ChannelAdapter``（冻结 S6-01 Port）、
  ``InventoryAvailabilityPort``（S6-01 冻结；**只读**发送前检查）、维护只读门禁。
  成功/不确定/对账确认所需占用写全部构造成**不可变批次**
  （``SkuOccupancyEffect``），作为 ``ChannelStore.finalize_execution`` 的原子参数
  与 Submission/Job/Listing/Attempt 同事务提交——Worker 在 finalize 之前**不产生
  任何占用写副作用**，实现层全有或全无、失败零部分占用。**不直接操作 Repository、
  不导入渠道 SDK、不做文件 IO**。
- **无自动重试**：每次人工确认只触发一次渠道写；超时/断线/响应解析失败/响应
  丢失 → Submission UNKNOWN（保留安全占用、禁止自动重发），只能显式只读对账；
  明确失败（已分类 ``ChannelError``）→ FAILED；FAILED 只能用户显式重提生成新
  Submission（V2 13.2）。Worker 崩溃/重启对**未确认发送** fail-safe 为 UNKNOWN，
  **不把不确定写重放**。
- **发送前只检查**（不重编译、不修改冻结 payload）：账号启用、credential 引用
  可用、Submission 未执行、payload 与计划冻结内容一致（单文档计划字节/hash 全
  等；整组清单计划按 Submission 归属的 SKU 条目判等，见
  ``submission_matches_plan_freeze``）、每 SKU 可分配基础件数 ≥ 计划确认值、售
  价未变化。门禁使用**计划内用户确认值**（V2 13.3），失败进入 BLOCKED（不发送、
  不占用）。
- **每 SKU 串行**：单 Worker 逐 Job 串行执行；发送成功/不确定后才写回占用，后序
  同 SKU 的发送前检查看到更新后的可用量，天然串行。
- **取消边界**：取消只影响未发送（confirmed/queued/blocked）；SENDING/UNKNOWN/
  SUCCEEDED 不可取消（由 Submission 状态机 fail-closed 保证）。
- 时间由调用方显式传入（``at``）或经注入 ``clock`` 读取（默认 utc_now）；Attempt
  记录不读时钟。

Adapter 失败接缝（Worker ↔ Adapter 的执行契约，本模块为唯一解释处）：

- **已分类失败**：Adapter 抛出异常携带安全 ``ChannelError``（``exc.channel_error``
  属性为合同 ``ChannelError``，或异常自身暴露 kind/message/code/details/occurred_at
  的等价镜像形态）→ FAILED（kind → scope 局部/全局见 ``channel.errors``）。
- **不确定传输**：Adapter 抛出异常携带 ``reason``/``uncertain_reason`` 属性，值
  为冻结 ``UncertainReason`` token（兼容厂商镜像 token：``disconnect`` →
  ``connection_dropped``、``malformed_response`` → ``response_parse_failed``）→
  UNKNOWN。
- 其余按确定性内建映射（``TimeoutError``/``ConnectionError``/``OSError``/
  JSON 解析错误）；无法识别一律 fail-safe 为 UNKNOWN（``response_lost``），
  **绝不自动重发**。
"""

from __future__ import annotations
from commerce_ops.application.api_usage import metered, mark_failure

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum

from commerce_ops.application.contracts import (
    ConflictError,
    ExecutionContext,
    InvalidStateError,
    Source,
)
from commerce_ops.application.contracts.dto import utc_now
from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.application.channel.adapter import (
    ChannelAdapter,
    ListingPublishResult,
    ListingStatusResult,
    ListingUpdateResult,
)
from commerce_ops.application.channel.attempts import (
    AttemptKind,
    AttemptOutcome,
    SubmissionAttempt,
    UncertainReason,
)
from commerce_ops.application.channel.descriptions import (
    JOB_TYPE_DESCRIPTION,
    DescriptionStatusResult,
    DescriptionWriteResult,
    build_description_payload,
    build_description_step,
    description_plain_text,
    is_description_payload,
    normalize_description_plain_text,
    plan_description_source_text,
)
from commerce_ops.application.channel.errors import ChannelError, ChannelFailureKind
from commerce_ops.application.channel.exchange import SanitizedExchange, sanitize_body
from commerce_ops.application.channel.inventory_port import (
    InventoryAvailability,
    InventoryAvailabilityPort,
    ProductSkuEligibilityPort,
    availability_has_enough,
)
from commerce_ops.application.channel.jobs import Job, JobStatus
from commerce_ops.application.channel.listings import ChannelListing
from commerce_ops.application.channel.payload import FrozenPayload, canonical_json_bytes
from commerce_ops.application.channel.plans import InventoryPolicy, ListingMode, ListingPlan, ListingPlanStatus
from commerce_ops.application.channel.prices import ChannelPriceRecord
from commerce_ops.application.channel.services import (
    CHANNEL_WRITE_OPERATION,
    JOB_TYPE_PUBLISH,
    JOB_TYPE_RECONCILE,
    JOB_TYPE_UPDATE,
    FORBIDDEN_DELETE_PAYLOAD_SCHEMA,
    ChannelStore,
    ChannelWriteGate,
    OccupancyEffectKind,
    SkuOccupancyEffect,
    _members_for_submission_listing,
)
from commerce_ops.application.channel.submissions import (
    Submission,
    SubmissionOperation,
    SubmissionStatus,
    has_ambiguous_latest_send_failure,
)
from commerce_ops.application.channel.listings import ListingLifecycleStatus

__all__ = [
    "ChannelWorker",
    "SendGateBlock",
    "SendGateScope",
    "SendBlockReason",
    "ExecutionDecision",
    "build_attempt_exchange",
    "build_occupancy_effects",
    "classify_execution_failure",
    "evaluate_send_gate",
]


# ---------------------------------------------------------------------------
# 发送前门禁 token（稳定机器码；blocked_reason 保存安全中文说明）
# ---------------------------------------------------------------------------


class SendBlockReason(StrEnum):
    """发送前门禁失败原因（稳定 token；只检查、不修改 payload/库存）。"""

    ACCOUNT_DISABLED = "account_disabled"
    CREDENTIAL_MISSING = "credential_missing"
    PAYLOAD_HASH_MISMATCH = "payload_hash_mismatch"
    PRICE_CHANGED = "price_changed"
    PRICE_MISSING = "price_missing"
    STOCK_UNAVAILABLE = "stock_unavailable"
    INVENTORY_UNAVAILABLE = "inventory_unavailable"
    DESCRIPTION_INVALID = "description_invalid"


class SendGateScope(StrEnum):
    """门禁失败的影响范围：只停当前 Submission / 停同计划 / 停同账号。"""

    SUBMISSION = "submission"
    PLAN = "plan"
    ACCOUNT = "account"


#: 门禁失败的安全说明（中文界面文案；blocked_reason 保存这些固定文本）。
GATE_BLOCK_LABELS: Mapping[SendBlockReason, str] = {
    SendBlockReason.ACCOUNT_DISABLED: "渠道账号已停用；请启用账号后重新检查并执行",
    SendBlockReason.CREDENTIAL_MISSING: "账号缺少有效凭证引用；请管理员配置凭证后重试",
    SendBlockReason.PAYLOAD_HASH_MISMATCH: "冻结 payload 与计划不一致（数据完整性异常）；请重新创建计划",
    SendBlockReason.PRICE_CHANGED: "确认后售价发生变化；原计划不执行，请克隆为新草稿重新确认",
    SendBlockReason.PRICE_MISSING: "缺少渠道售价记录；请先设置售价",
    SendBlockReason.STOCK_UNAVAILABLE: "可分配库存不足；请补充库存后重新检查并执行",
    SendBlockReason.INVENTORY_UNAVAILABLE: "库存可用性查询失败，无法确认库存；请稍后重新检查",
    SendBlockReason.DESCRIPTION_INVALID: (
        "已确认描述无法编译为渠道纯文本（本地护栏）；请修正描述后重新确认计划"
    ),
}

_SCOPE_BY_REASON: Mapping[SendBlockReason, SendGateScope] = {
    SendBlockReason.ACCOUNT_DISABLED: SendGateScope.ACCOUNT,
    SendBlockReason.CREDENTIAL_MISSING: SendGateScope.ACCOUNT,
    SendBlockReason.PAYLOAD_HASH_MISMATCH: SendGateScope.PLAN,
    SendBlockReason.PRICE_CHANGED: SendGateScope.PLAN,
    SendBlockReason.PRICE_MISSING: SendGateScope.PLAN,
    SendBlockReason.STOCK_UNAVAILABLE: SendGateScope.SUBMISSION,
    SendBlockReason.INVENTORY_UNAVAILABLE: SendGateScope.SUBMISSION,
    # 描述不可编译是计划内容问题：同计划全部未发送项都不可执行。
    SendBlockReason.DESCRIPTION_INVALID: SendGateScope.PLAN,
}


@dataclass(frozen=True, slots=True)
class SendGateBlock:
    """一条发送前门禁失败（不可变）：稳定 reason + 安全说明 + 影响范围。"""

    reason: SendBlockReason
    label: str
    scope: SendGateScope

    def __post_init__(self) -> None:
        if not isinstance(self.reason, SendBlockReason):
            raise TypeError("reason must be a SendBlockReason")
        if not isinstance(self.label, str) or not self.label:
            raise TypeError("label must be a non-empty string")
        if not isinstance(self.scope, SendGateScope):
            raise TypeError("scope must be a SendGateScope")


def _block(reason: SendBlockReason) -> SendGateBlock:
    return SendGateBlock(
        reason=reason,
        label=GATE_BLOCK_LABELS[reason],
        scope=_SCOPE_BY_REASON[reason],
    )


#: 整组冻结清单的 envelope 键（与 ``channel.payload.compose_plan_freeze_document``
#: 的 ``listing_payloads`` 键一致；见 S7-01w 整组冻结语义）。
_PLAN_FREEZE_LISTINGS_KEY: str = "listing_payloads"

#: 哨兵：清单中不存在 / 不唯一 / 结构异常的 SKU 条目。整组清单的合法条目
#: payload 必为 JSON **object**（见 ``_entry_payload_document`` 的合同引用），
#: 因此用哨兵而非 ``None`` 表达“无有效条目”——``None`` 在该判定里不再参与，
#: 不存在“缺失 vs 合法 null”的歧义。
_MISSING_ENTRY = object()


def _payload_frozen_equals(
    frozen: FrozenPayload, submission: Submission
) -> bool:
    """Submission 冻结 payload 与一个期望冻结快照是否逐字节/哈希/schema 一致。"""
    return (
        submission.payload.payload_schema_version == frozen.payload_schema_version
        and submission.payload.payload_sha256 == frozen.payload_sha256
        and submission.payload.payload_bytes == frozen.payload_bytes
    )


def _plan_freeze_entries(frozen: FrozenPayload) -> list[dict] | None:
    """解析整组冻结清单为条目列表；结构不符/解析失败 → None（fail-closed）。"""
    try:
        document = json.loads(frozen.payload_bytes)
    except Exception:  # noqa: BLE001 —— 数据完整性异常按不一致处理
        return None
    if not isinstance(document, dict):
        return None
    entries = document.get(_PLAN_FREEZE_LISTINGS_KEY)
    if not isinstance(entries, list):
        return None
    result: list[dict] = []
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        result.append(entry)
    return result


def _single_listing_sku(listing: ChannelListing) -> str | None:
    """per-sku Listing 的唯一成员 SKU；行结构异常（非单成员）→ None。"""
    if not isinstance(listing, ChannelListing):
        return None
    if len(listing.members) != 1:
        return None
    return listing.members[0].internal_sku


def _entry_payload_document(entries: Sequence[Mapping], sku: str) -> object:
    """整组清单中归属 ``sku`` 的唯一条目 payload 文档；无有效条目 → ``_MISSING_ENTRY``。

    payload 合同（``application/channel/payload.py``）：逐 Listing 的渠道文档顶层
    必须是 JSON **object** —— ``ListingPayload.__post_init__`` 经
    ``_canonical_payload_document_copy`` 拒绝非 object 文档（reason
    ``not_json_object``），``FrozenPayload``/``freeze_payload`` 同样要求顶层
    object（``_parse_strict_json_document``）。因此合法 envelope 条目的 payload 必
    为 JSON object；``null``/标量/数组/缺失/重复 SKU 条目都不可能由 ``confirm_plan``
    合法产生（服务层在 ``confirm_plan`` 冻结前逐条 ``freeze_payload`` 校验），只能
    是篡改/损坏 → 一律返回哨兵（上游 fail-closed 判不一致）。JSON ``null`` 只允许
    出现在 object **内部**（canonical 序列化支持），由 ``_payload_doc_equals`` 的
    逐字节 canonical 判等处理，不受本函数影响。
    """
    matched = [entry for entry in entries if entry.get("internal_sku") == sku]
    if len(matched) != 1:
        return _MISSING_ENTRY
    document = matched[0].get("payload")
    if not isinstance(document, dict):
        return _MISSING_ENTRY
    return document


def _payload_doc_equals(
    document: object, plan: ListingPlan, submission: Submission
) -> bool:
    """Submission 冻结 payload 与给定文档的 canonical 冻结结果是否一致。

    canonical 判等（键序无关、与冻结时逐字节一致）；schema 版本必须与计划一致；
    文档非 canonical 可序列化（篡改/结构异常）→ False（fail-closed）。
    """
    if submission.payload.payload_schema_version != plan.schema_version:
        return False
    try:
        expected_bytes = canonical_json_bytes(document)
    except Exception:  # noqa: BLE001 —— 非 JSON 安全文档按不一致处理
        return False
    return submission.payload.payload_bytes == expected_bytes


def submission_matches_plan_freeze(
    plan: ListingPlan,
    submission: Submission,
    listing: ChannelListing | None = None,
) -> bool:
    """Submission 待发送的冻结 payload 与计划冻结内容的一致性（只读纯判定）。

    S7-01w 起 ``confirm_plan`` 的整组冻结语义（``payload.compose_plan_freeze_document``）：

    - 单文档冻结（``one_listing_with_variations`` 任意成员数、单成员
      ``one_listing_per_sku``）：计划冻结清单即该 Listing 文档本身 → 与
      ``plan.frozen_payload`` 字节/哈希/schema 全等（S6 门禁语义不变）。
    - 整组冻结（多成员 ``one_listing_per_sku``：清单为含 SKU 归属的 envelope）：
      每个 Submission 只携带自己 Listing 的子文档，因此**不能**与整组 envelope
      字节比较——必须按 ``listing`` 成员唯一 SKU 在清单中定位本 Submission 的
      条目并与其子文档 canonical 判等。**无 ``listing`` 绑定上下文时 fail-closed
      判不一致**（不猜测归属，绝不因“内容属于清单任一成员”放行）；Worker 执行
      路径总是传入已加载的 Listing 以做精确 SKU 绑定。

    任何解析失败、结构不符、条目缺失/重复或非 object 条目 → False（fail-closed，
    绝不误放行）；本函数不发送、不重编译、不修改任何 payload。
    """
    frozen = plan.frozen_payload
    if frozen is None or not isinstance(frozen, FrozenPayload):
        return False
    if (
        plan.listing_mode is not ListingMode.ONE_LISTING_PER_SKU
        or len(plan.members) <= 1
    ):
        return _payload_frozen_equals(frozen, submission)
    entries = _plan_freeze_entries(frozen)
    if entries is None:
        return False
    if listing is None:
        return False  # 整组冻结必须绑定 Listing/SKU；无绑定不猜测、不放行。
    sku = _single_listing_sku(listing)
    if sku is None:
        return False
    document = _entry_payload_document(entries, sku)
    if document is _MISSING_ENTRY:
        return False
    return _payload_doc_equals(document, plan, submission)


def _is_forbidden_delete_submission(submission: Submission) -> bool:
    """Recognize only the exact dedicated deletion schema and payload bytes."""
    return (
        submission.operation is SubmissionOperation.UPDATE
        and submission.payload.payload_schema_version == FORBIDDEN_DELETE_PAYLOAD_SCHEMA
        and submission.payload.payload_bytes == b'{"deleted":"true"}'
    )


def _is_paris_review_repair_submission(submission: Submission) -> bool:
    """Recognize the single dedicated Paris review-repair schema, never generic UPDATE."""
    return (
        submission.channel is Channel.PARIS
        and submission.operation is SubmissionOperation.UPDATE
        and submission.payload.payload_schema_version == _PARIS_REVIEW_REPAIR_SCHEMA
        and submission.resubmits_submission_id is not None
    )


def _payload_has_deleted_field(submission: Submission) -> bool:
    try:
        document = json.loads(submission.payload.payload_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(document, dict) and "deleted" in document


def evaluate_send_gate(
    *,
    account: ChannelAccount,
    submission: Submission,
    plan: ListingPlan | None = None,
    listing: ChannelListing | None = None,
    enforce_plan_checks: bool = False,
    price_latest: Mapping[str, ChannelPriceRecord] | None = None,
    availability: Mapping[str, InventoryAvailability] | None = None,
) -> SendGateBlock | None:
    """发送前安全门禁的**纯评估**（只读；返回第一条失败的稳定原因，None = 通过）。

    检查顺序固定（确定性，任一失败即停）：

    1. 账号启用（本地静态状态）；
    2. credential 引用可用（不透明引用存在；真实凭证有效性由渠道在写时裁决）；
    3. payload 与计划冻结内容一致（``enforce_plan_checks`` 时；单文档计划字节/
       hash 全等，整组清单计划按本 Submission 归属的 SKU 条目判等，见
       ``submission_matches_plan_freeze``；整组判定必须经 ``listing`` 提供 SKU
       绑定，无绑定上下文 fail-closed 判不一致）；
    4. 每 SKU 当前售价 == 计划确认售价（缺失记录 = 阻止）；
    5. 每 SKU 可分配基础件数 ≥ 计划确认的基础件数（``availability`` 结果必须
       已由调用方经 ``InventoryAvailabilityPort`` 取得；本函数不做 IO）。

    本函数**不修改** payload / 库存 / 任何状态；数量一律使用计划内用户确认值
    （V2 13.1/13.3），不读取最新总库存替换。
    """
    if not isinstance(account, ChannelAccount):
        raise TypeError("account must be a ChannelAccount")
    if not isinstance(submission, Submission):
        raise TypeError("submission must be a Submission")
    if not account.enabled:
        return _block(SendBlockReason.ACCOUNT_DISABLED)
    if not account.credential_ref:
        return _block(SendBlockReason.CREDENTIAL_MISSING)
    if enforce_plan_checks and plan is not None:
        if not isinstance(plan, ListingPlan):
            raise TypeError("plan must be a ListingPlan")
        if not submission_matches_plan_freeze(plan, submission, listing):
            return _block(SendBlockReason.PAYLOAD_HASH_MISMATCH)
        members = (
            _members_for_submission_listing(plan, submission, listing)
            if listing is not None
            else None
        )
        if members is None:
            # A multi-listing plan cannot be safely evaluated without its
            # authoritative Listing binding.  Preserve the existing stable
            # plan-integrity block rather than guessing a SKU.
            if (
                listing is None
                and plan.listing_mode is ListingMode.ONE_LISTING_WITH_VARIATIONS
            ):
                members = plan.members
            else:
                return _block(SendBlockReason.PAYLOAD_HASH_MISMATCH)
        prices = price_latest or {}
        for member in members:
            if member.packaging_kind == "fixed_bundle":
                # Manual bundle price belongs to this confirmed, immutable plan;
                # there is no scalar physical-SKU price record for a bundle.
                if type(member.price_clp) is not int or member.price_clp <= 0:
                    return _block(SendBlockReason.PRICE_MISSING)
                try:
                    document = json.loads(submission.payload.payload_bytes)
                except (ValueError, TypeError):
                    return _block(SendBlockReason.PAYLOAD_HASH_MISMATCH)
                if document.get("price") != member.price_clp:
                    return _block(SendBlockReason.PRICE_CHANGED)
                continue
            record = prices.get(member.internal_sku)
            if record is None:
                return _block(SendBlockReason.PRICE_MISSING)
            if record.amount != member.price_clp:
                return _block(SendBlockReason.PRICE_CHANGED)
            if record.packaging_id != plan.packaging_id:
                return _block(SendBlockReason.PRICE_CHANGED)
        if plan.inventory_policy is InventoryPolicy.LEGACY_LOCAL:
            available = availability or {}
            for member in members:
                for internal_sku, required_units in member.required_inventory().items():
                    result = available.get(internal_sku)
                    if result is None:
                        return _block(SendBlockReason.INVENTORY_UNAVAILABLE)
                    if not availability_has_enough(result, required_units):
                        return _block(SendBlockReason.STOCK_UNAVAILABLE)
    return None


# ---------------------------------------------------------------------------
# 占用效果批次构造（finalize 的原子参数；本模块唯一解释处）
# ---------------------------------------------------------------------------


def build_occupancy_effects(
    submission: Submission,
    plan: ListingPlan | None,
    effect: OccupancyEffectKind,
    listing: ChannelListing | None = None,
) -> tuple[SkuOccupancyEffect, ...]:
    """为 publish 计划按 member 顺序构造同一种占用效果的**不可变批次**。

    - 只对 ``operation=PUBLISH`` 且存在来源计划时产生效果（update/stop 不改变
      数量 → 空批次）；``base_units`` 使用计划内用户确认值
      （``PlanMember.required_base_units``），不读取/替换为最新库存。
    - 语义绑定：成功 → ``CONFIRM``；结果不确定（超时/断线/崩溃恢复）→
      ``MARK_UNKNOWN``（保留安全占用）；对账确认目标存在 → ``CONFIRM_UNKNOWN``
      （未知占用转移为确认占用）。
    - 批次随 ``ChannelStore.finalize_execution`` **同一原子事务**提交；本函数
      纯派生、无副作用（Worker 在 finalize 前不写占用）。
    """
    if submission.operation is not SubmissionOperation.PUBLISH or plan is None:
        return ()
    if not isinstance(effect, OccupancyEffectKind):
        raise TypeError("effect must be an OccupancyEffectKind")
    if listing is None:
        # Keep the pure helper backwards compatible for a variations Listing.
        # Any per-SKU plan requires the authoritative Listing and therefore
        # cannot silently expand to all plan members.
        if plan.listing_mode is ListingMode.ONE_LISTING_PER_SKU:
            raise InvalidStateError(
                "a multi-SKU submission requires its Listing binding",
                details={"field": "listing_key", "reason": "submission_listing_binding"},
            )
        members = plan.members
    else:
        members = _members_for_submission_listing(plan, submission, listing)
        if members is None:
            raise InvalidStateError(
                "submission listing does not match its plan",
                details={"field": "listing_key", "reason": "submission_listing_binding"},
            )
    if plan.inventory_policy is InventoryPolicy.CHANNEL_DIRECT:
        return ()
    by_sku: dict[str, int] = {}
    for member in members:
        for internal_sku, base_units in member.required_inventory().items():
            by_sku[internal_sku] = by_sku.get(internal_sku, 0) + base_units
    return tuple(
        SkuOccupancyEffect(
            internal_sku=internal_sku,
            channel_account_key=submission.channel_account_key,
            base_units=base_units,
            kind=effect,
        )
        for internal_sku, base_units in sorted(by_sku.items())
    )


# ---------------------------------------------------------------------------
# 执行失败/结果分类（纯函数；Worker ↔ Adapter 接缝唯一解释处）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExecutionDecision:
    """一次渠道执行结果的确定性分类（供终态落库与测试）。"""

    outcome: AttemptOutcome
    error: ChannelError | None = None
    uncertain_reason: UncertainReason | None = None
    note: str | None = None
    no_remote_side_effect_proven: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.outcome, AttemptOutcome):
            raise TypeError("outcome must be an AttemptOutcome")
        if type(self.no_remote_side_effect_proven) is not bool:
            raise TypeError("no_remote_side_effect_proven must be a bool")
        if self.no_remote_side_effect_proven and self.outcome is not AttemptOutcome.FAILED:
            raise TypeError("side effect release proof requires a failed decision")
        if self.outcome is AttemptOutcome.FAILED and not isinstance(self.error, ChannelError):
            raise TypeError("failed decision requires a ChannelError")
        if self.outcome is AttemptOutcome.UNKNOWN and not isinstance(
            self.uncertain_reason, UncertainReason
        ):
            raise TypeError("unknown decision requires an UncertainReason")
        if self.outcome is AttemptOutcome.SUCCEEDED and (self.error is not None
                                                         or self.uncertain_reason is not None):
            raise TypeError("succeeded decision must not carry error or uncertain reason")


#: 厂商 Adapter 镜像 token → 冻结 UncertainReason token（确定性映射）。
_UNCERTAIN_TOKEN_ALIASES: Mapping[str, UncertainReason] = {
    "timeout": UncertainReason.TIMEOUT,
    "connection_dropped": UncertainReason.CONNECTION_DROPPED,
    "disconnect": UncertainReason.CONNECTION_DROPPED,
    "response_parse_failed": UncertainReason.RESPONSE_PARSE_FAILED,
    "malformed_response": UncertainReason.RESPONSE_PARSE_FAILED,
    "response_lost": UncertainReason.RESPONSE_LOST,
}

_VALID_FAILURE_KIND_VALUES = frozenset(item.value for item in ChannelFailureKind)
_PARIS_REVIEW_REPAIR_SCHEMA = "paris.review_resubmit.v1"


def _as_token(value: object) -> str | None:
    """把可能为镜像枚举/字符串的 token 归一为普通字符串。"""
    if isinstance(value, str):
        return value
    if hasattr(value, "value") and isinstance(value.value, str):
        return value.value
    return None


def _duck_channel_error(exc: BaseException) -> ChannelError | None:
    """从异常中解码已分类失败（``channel_error`` 属性 或 异常自身镜像形态）。"""
    candidate: object | None = getattr(exc, "channel_error", None)
    if candidate is None:
        candidate = exc
    kind = _as_token(getattr(candidate, "kind", None))
    message = getattr(candidate, "message", None)
    if kind not in _VALID_FAILURE_KIND_VALUES or not isinstance(message, str) or not message:
        return None
    try:
        code = _as_token(getattr(candidate, "code", None))
        details = getattr(candidate, "details", None)
        if details is not None and not isinstance(details, Mapping):
            details = None
        occurred_at = getattr(candidate, "occurred_at", None)
        if not isinstance(occurred_at, datetime):
            occurred_at = None
        return ChannelError(
            kind=kind,
            message=message,
            code=code,
            details=dict(details) if details is not None else None,
            occurred_at=occurred_at,
            no_remote_side_effect=getattr(candidate, "no_remote_side_effect", False),
        )
    except Exception:  # noqa: BLE001 —— 镜像形态不完整时按无法分类处理
        return None


def _duck_uncertain_reason(exc: BaseException) -> UncertainReason | None:
    """从异常中解码不确定传输原因（``reason``/``uncertain_reason`` 属性）。"""
    raw: object = getattr(exc, "reason", None)
    if raw is None:
        raw = getattr(exc, "uncertain_reason", None)
    if raw is None:
        return None
    if isinstance(raw, UncertainReason):
        return raw
    token = _as_token(raw)
    if token is None:
        return None
    return _UNCERTAIN_TOKEN_ALIASES.get(token)


def classify_execution_failure(exc: BaseException) -> ExecutionDecision:
    """把 Adapter 异常确定性分类为 FAILED / UNKNOWN（Worker 接缝唯一解释处）。

    顺序固定：已分类失败（携带安全 ChannelError 的异常）→ 不确定传输（携带
    reason token 的异常）→ 内建传输异常族 → **fail-safe UNKNOWN**（``response_lost``
    + note，禁止自动重发）。公开错误永不回显异常内部值。
    """
    if not isinstance(exc, BaseException):
        raise TypeError("exc must be an exception")
    error = _duck_channel_error(exc)
    if error is not None:
        return ExecutionDecision(outcome=AttemptOutcome.FAILED, error=error)
    reason = _duck_uncertain_reason(exc)
    if reason is not None:
        return ExecutionDecision(outcome=AttemptOutcome.UNKNOWN, uncertain_reason=reason)
    if isinstance(exc, TimeoutError):
        return ExecutionDecision(
            outcome=AttemptOutcome.UNKNOWN, uncertain_reason=UncertainReason.TIMEOUT
        )
    if isinstance(exc, (ConnectionError, OSError)):
        return ExecutionDecision(
            outcome=AttemptOutcome.UNKNOWN,
            uncertain_reason=UncertainReason.CONNECTION_DROPPED,
        )
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        return ExecutionDecision(
            outcome=AttemptOutcome.UNKNOWN,
            uncertain_reason=UncertainReason.RESPONSE_PARSE_FAILED,
        )
    return ExecutionDecision(
        outcome=AttemptOutcome.UNKNOWN,
        uncertain_reason=UncertainReason.RESPONSE_LOST,
        note="unclassified adapter exception; treated as an uncertain transport outcome",
    )


# ---------------------------------------------------------------------------
# Attempt 记录构造（只保存脱敏快照）
# ---------------------------------------------------------------------------


def build_attempt_exchange(
    payload: FrozenPayload | None,
    *,
    at: datetime,
    request_id: str | None = None,
) -> SanitizedExchange:
    """为一次发送构造脱敏交互快照（只含 payload 脱敏正文；无响应正文捕获）。"""
    request_body = sanitize_body(payload.payload_bytes) if payload is not None else None
    return SanitizedExchange(
        request_headers={},
        request_body=request_body,
        response_headers=None,
        response_body=None,
        occurred_at=at,
        request_id=request_id,
    )


def _build_attempt(
    submission: Submission,
    kind: AttemptKind,
    outcome: AttemptOutcome,
    *,
    started_at: datetime,
    finished_at: datetime,
    error: ChannelError | None = None,
    uncertain_reason: UncertainReason | None = None,
    note: str | None = None,
) -> SubmissionAttempt:
    sequence = len(submission.attempts) + 1
    exchange = build_attempt_exchange(
        submission.payload if kind is AttemptKind.SEND else None,
        at=finished_at,
        request_id=submission.submission_id,
    )
    return SubmissionAttempt(
        attempt_id=f"{submission.submission_id}.att.{sequence}",
        submission_id=submission.submission_id,
        sequence=sequence,
        kind=kind,
        outcome=outcome,
        started_at=started_at,
        finished_at=finished_at,
        exchange=exchange,
        error=error,
        uncertain_reason=uncertain_reason,
        note=note,
    )


def _reconcile_interrupted_label() -> str:
    return "对账任务中断，结果未确认；请人工核对渠道后台后重新发起对账"


def _needs_review_unresolved_label() -> str:
    return "只读对账仍无法确认目标状态；请人工核对渠道后台"


def _reconcile_target_missing_message() -> str:
    return "channel does not report the target listing; the send did not land"


def _description_missing_message() -> str:
    return "channel reports no description for the created listing"


def _description_conflict_label() -> str:
    return "channel description differs from the confirmed text; human decision required"


# ---------------------------------------------------------------------------
# ChannelWorker
# ---------------------------------------------------------------------------


class ChannelWorker:
    """单 Worker：渠道 Job 执行循环与崩溃恢复（只经 Port 依赖）。

    依赖注入（构造期 runtime_checkable 校验）：``store``（ChannelStore；含
    finalize 原子占用批次）、``adapters``（Channel → ChannelAdapter 映射；缺失
    渠道 = 配置错误）、``availability``（InventoryAvailabilityPort：发送前库存
    **只读**检查）、``write_gate``（维护只读门禁：维护期不领取新 Job）、
    ``clock``（可选；默认 utc_now）。

    占用纪律：Worker 在 ``ChannelStore.finalize_execution`` **之前不产生任何占用
    写副作用**——成功/不确定/对账确认所需的全部 SKU 占用效果在调用点构造成不可变
    批次（``build_occupancy_effects``）作为 finalize 的原子参数，与
    Submission/Job/Listing/Attempt 同事务全有或全无提交。

    使用方式：嵌入者先调用 ``recover()``（启动恢复），随后循环调用 ``run_once()``
    直到返回 False 并休眠轮询。
    """

    __slots__ = (
        "_store",
        "_adapters",
        "_availability",
        "_sku_eligibility",
        "_write_gate",
        "_clock",
        "_inventory_distribution_worker",
    )

    def __init__(
        self,
        *,
        store: ChannelStore,
        adapters: Mapping[Channel, ChannelAdapter],
        availability: InventoryAvailabilityPort,
        sku_eligibility: ProductSkuEligibilityPort | None = None,
        write_gate: ChannelWriteGate,
        clock: Callable[[], datetime] | None = None,
        inventory_distribution_worker: object | None = None,
    ) -> None:
        if not isinstance(store, ChannelStore):
            raise TypeError("worker requires a conforming ChannelStore")
        if not isinstance(availability, InventoryAvailabilityPort):
            raise TypeError("worker requires a conforming InventoryAvailabilityPort")
        if sku_eligibility is not None and not isinstance(
            sku_eligibility, ProductSkuEligibilityPort
        ):
            raise TypeError("worker requires a conforming ProductSkuEligibilityPort")
        if not isinstance(write_gate, ChannelWriteGate):
            raise TypeError("worker requires a conforming ChannelWriteGate")
        if not isinstance(adapters, Mapping):
            raise TypeError("adapters must be a mapping of Channel to ChannelAdapter")
        resolved: dict[Channel, ChannelAdapter] = {}
        for channel, adapter in adapters.items():
            if not isinstance(channel, Channel):
                raise TypeError("adapter keys must be Channel members")
            if not isinstance(adapter, ChannelAdapter):
                raise TypeError(f"no conforming ChannelAdapter for {channel.value}")
            resolved[channel] = adapter
        if not resolved:
            raise TypeError("at least one channel adapter must be provided")
        self._store = store
        self._adapters = resolved
        self._availability = availability
        self._sku_eligibility = sku_eligibility
        self._write_gate = write_gate
        self._clock = clock if clock is not None else utc_now
        if inventory_distribution_worker is not None and not all(
            callable(getattr(inventory_distribution_worker, name, None))
            for name in ("recover", "run_once")
        ):
            raise TypeError("inventory_distribution_worker must expose recover() and run_once()")
        self._inventory_distribution_worker = inventory_distribution_worker

    # ------------------------------------------------------------ 时间/上下文

    def _now(self, at: datetime | None) -> datetime:
        return at if isinstance(at, datetime) else self._clock()

    def _system_context(self, job: Job) -> ExecutionContext:
        return ExecutionContext(
            actor=f"system:{job.job_type}",
            source=Source.WORKER,
            capabilities=None,
            request_id=None,
            idempotency_key=None,
            triggered_by=job.created_by,
        )

    # ------------------------------------------------------------ 崩溃恢复

    def recover(self, *, at: datetime | None = None) -> int:
        """启动恢复：把所有遗留 RUNNING Job（上一次进程中断）按 fail-safe 落为
        UNKNOWN，不重放任何不确定写。

        - 发送 Job：其 Submission 处于 SENDING（渠道写已可能到达）→ Submission
          UNKNOWN（Attempt：SEND/UNKNOWN/``response_lost``），保留安全占用；Job
          → UNKNOWN。**不重发 payload。**
        - 对账 Job：其 Submission 处于 RECONCILING（只读对账被打断）→ Submission
          NEEDS_REVIEW（人工决定），Job → UNKNOWN。
        - 状态不一致（Submission 不在执行中状态）→ ``InvalidStateError``
          （fail-closed，提示数据漂移）。
        """
        at_time = self._now(at)
        recovered = 0
        for job in tuple(self._store.list_running_jobs()):
            if job.status is not JobStatus.RUNNING:
                continue
            self._recover_job(job, at=at_time)
            recovered += 1
        if self._inventory_distribution_worker is not None:
            recovered += self._inventory_distribution_worker.recover()
        return recovered

    def _recover_job(self, job: Job, *, at: datetime) -> None:
        submission = self._store.get_submission(job.submission_id)
        if submission is None or not isinstance(submission, Submission):
            raise InvalidStateError(
                "a running job references a missing submission",
                details={"field": "submission_id", "reason": "store_invalid"},
            )
        if job.job_type == JOB_TYPE_RECONCILE:
            if submission.status is not SubmissionStatus.RECONCILING:
                raise InvalidStateError(
                    "a running reconcile job references a non-reconciling submission",
                    details={"field": "status", "reason": "state_drift"},
                )
            final_submission = submission.needs_review(
                reason=_reconcile_interrupted_label(), at=at
            )
            final_job = job.mark_unknown(at=at)
            self._store.finalize_execution(submission=final_submission, job=final_job)
            return
        # 发送 Job：崩溃前写可能已到达渠道 → 不确定。
        if submission.status is not SubmissionStatus.SENDING:
            raise InvalidStateError(
                "a running send job references a non-sending submission",
                details={"field": "status", "reason": "state_drift"},
            )
        attempt = _build_attempt(
            submission,
            AttemptKind.SEND,
            AttemptOutcome.UNKNOWN,
            started_at=job.started_at if job.started_at is not None else at,
            finished_at=at,
            uncertain_reason=UncertainReason.RESPONSE_LOST,
            note="worker interrupted before a channel response was recorded",
        )
        final_submission = submission.mark_unknown(attempt)
        final_job = job.mark_unknown(at=at)
        plan = self._store.get_plan(submission.plan_id) if submission.plan_id else None
        listing = self._store.get_listing(
            submission.channel_account_key, submission.listing_key
        )
        effects = (
            build_occupancy_effects(
                submission, plan, OccupancyEffectKind.MARK_UNKNOWN, listing
            )
            if isinstance(plan, ListingPlan)
            else ()
        )
        self._store.finalize_execution(
            submission=final_submission, job=final_job, occupancy_effects=effects
        )

    # ------------------------------------------------------------ 执行循环

    def run_once(self, *, at: datetime | None = None) -> bool:
        """处理一个待执行 Job（PENDING）。返回是否处理了任何工作（False = 空闲）。

        顺序：取最早的 PENDING Job → 系统上下文 + 维护只读门禁（维护期不领取）→
        按类型执行（publish/update 发送；reconcile 只读对账；未知类型取消）。
        """
        at_time = self._now(at)
        job = self._store.next_pending_job()
        if job is None or not isinstance(job, Job):
            return (
                self._inventory_distribution_worker.run_once()
                if self._inventory_distribution_worker is not None
                else False
            )
        return self.run_job(job, at=at_time)

    def run_job(self, job: Job, *, at: datetime | None = None) -> bool:
        """Execute one selected pending job without falling back to another queue."""
        if not isinstance(job, Job):
            raise TypeError("job must be a Job")
        at_time = self._now(at)
        if job.status is not JobStatus.PENDING:
            return False
        ctx = self._system_context(job)
        try:
            self._write_gate.require_write_allowed(ctx, CHANNEL_WRITE_OPERATION)
        except Exception:  # noqa: BLE001 —— 维护只读：不领取任何新 Job（保持 PENDING）
            return False
        if job.job_type == JOB_TYPE_RECONCILE:
            self._execute_reconcile_job(job, ctx, at=at_time)
            return True
        if job.job_type in (JOB_TYPE_PUBLISH, JOB_TYPE_UPDATE, JOB_TYPE_DESCRIPTION):
            self._execute_send_job(job, ctx, at=at_time)
            return True
        # 未知 Job type：数据漂移/配置错误——取消 PENDING Job（不做渠道动作）。
        canceled = job.cancel(by=ctx.actor, at=at_time)
        self._store.save_job(canceled, expected_status=JobStatus.PENDING)
        return True

    def publish_job_skus(self, job: Job) -> tuple[str, ...] | None:
        """Return physical SKU keys for a Paris PUBLISH job, else ``None``.

        An empty tuple means the job is a Paris PUBLISH but its SKU set could not be
        established, so the scheduler must keep it on the serial lane.
        """
        if (
            not isinstance(job, Job)
            or job.status is not JobStatus.PENDING
            or job.job_type != JOB_TYPE_PUBLISH
        ):
            return None
        submission = self._store.get_submission(job.submission_id)
        if (not isinstance(submission, Submission)
                or submission.channel is not Channel.PARIS
                or submission.operation is not SubmissionOperation.PUBLISH):
            return None
        listing = self._store.get_listing(
            submission.channel_account_key, submission.listing_key
        )
        if not isinstance(listing, ChannelListing):
            return ()
        return listing.member_skus

    def paris_publish_policy_context(
        self, job: Job
    ) -> Submission | None:
        """Read frozen Paris publish identity for scheduler policy evaluation."""
        if not isinstance(job, Job) or job.job_type != JOB_TYPE_PUBLISH:
            return None
        submission = self._store.get_submission(job.submission_id)
        if (not isinstance(submission, Submission)
                or submission.channel is not Channel.PARIS
                or submission.operation is not SubmissionOperation.PUBLISH):
            return None
        return submission

    def paris_publish_policy_history(self, channel_account_key: str) -> tuple[Submission, ...]:
        """Load the complete durable account submission history for scheduler seeding."""
        return tuple(self._store.list_submissions_for_account(channel_account_key))

    def paris_publish_policy_submission(self, submission_id: str) -> Submission | None:
        """Refresh one scheduler-cached submission after reconciliation or retry."""
        submission = self._store.get_submission(submission_id)
        return submission if isinstance(submission, Submission) else None

    def job_skus(self, job: Job) -> tuple[str, ...] | None:
        """Return a selected job's physical SKU set when its listing can be read."""
        if not isinstance(job, Job):
            return None
        submission = self._store.get_submission(job.submission_id)
        if not isinstance(submission, Submission):
            return None
        listing = self._store.get_listing(
            submission.channel_account_key, submission.listing_key
        )
        if not isinstance(listing, ChannelListing):
            return None
        return listing.member_skus

    # ------------------------------------------------------------ 发送执行

    @metered("商品刊登", "执行刊登任务")
    def _execute_send_job(
        self, job: Job, ctx: ExecutionContext, *, at: datetime
    ) -> None:
        submission = self._store.get_submission(job.submission_id)
        if submission is None or not isinstance(submission, Submission):
            raise InvalidStateError(
                "a pending job references a missing submission",
                details={"field": "submission_id", "reason": "store_invalid"},
            )
        if submission.status is not SubmissionStatus.QUEUED:
            # Submission 已被取消/阻断/已执行：取消该 PENDING Job（幂等护栏：
            # 已执行的 Submission 绝不二次发送）。
            canceled = job.cancel(by=ctx.actor, at=at)
            self._store.save_job(canceled, expected_status=JobStatus.PENDING)
            return
        if submission.attempts:
            raise InvalidStateError(
                "an executed submission must never be sent again",
                details={"field": "attempts", "reason": "already_executed"},
            )
        if submission.operation not in (
            SubmissionOperation.PUBLISH,
            SubmissionOperation.UPDATE,
        ):
            # 无执行器的 operation（stop 等尚未冻结执行面）：取消 PENDING Job，
            # 保持 Submission 原状（fail-closed，绝不误发）。
            canceled = job.cancel(by=ctx.actor, at=at)
            self._store.save_job(canceled, expected_status=JobStatus.PENDING)
            return
        if (submission.payload.payload_schema_version == FORBIDDEN_DELETE_PAYLOAD_SCHEMA
                and not _is_forbidden_delete_submission(submission)):
            self._block_before_send(
                job, ctx, submission, None, self._store.get_account(submission.channel_account_key),
                _block(SendBlockReason.PAYLOAD_HASH_MISMATCH), at=at,
            )
            return
        account = self._store.get_account(submission.channel_account_key)
        listing = self._store.get_listing(
            submission.channel_account_key, submission.listing_key
        )
        if listing is None or not isinstance(listing, ChannelListing):
            raise InvalidStateError(
                "a queued submission references a missing listing",
                details={"field": "listing_key", "reason": "store_invalid"},
            )
        plan = self._load_send_plan(submission)
        if _is_forbidden_delete_submission(submission) and not self._forbidden_delete_binding_ok(
            submission, listing, plan
        ):
            self._block_before_send(
                job, ctx, submission, plan, account,
                _block(SendBlockReason.PAYLOAD_HASH_MISMATCH), at=at,
            )
            return
        # 只读门禁（任何发送/领取前）：
        gate_block = self._evaluate_gate(account, submission, listing, plan, at=at)
        if gate_block is not None:
            self._block_before_send(job, ctx, submission, plan, account, gate_block, at=at)
            return
        # 门禁通过：原子领取（Job RUNNING + Submission SENDING）。
        running = job.start(at=at)
        sending = submission.send_started(at=at)
        try:
            self._store.claim_send(running, sending)
        except ConflictError:
            return  # 并发领取冲突：什么都不做（另一执行者/取消已生效）
        self._run_send(running, sending, account, listing, plan, ctx, at=at)

    def _forbidden_delete_binding_ok(
        self, submission: Submission, listing: ChannelListing, plan: ListingPlan | None
    ) -> bool:
        """Repeat the exact old/new product, SKU, quantity, and history binding before send."""
        if (plan is None or submission.plan_id != plan.plan_id
                or plan.status is not ListingPlanStatus.DRAFT
                or plan.listing_mode is not ListingMode.ONE_LISTING_PER_SKU
                or listing.lifecycle_status is not ListingLifecycleStatus.ACTIVE
                or listing.external_listing_id is None
                or listing.channel is not plan.channel
                or listing.channel_account_key != plan.channel_account_key
                or listing.product_key != plan.product_key
                or listing.listing_mode != ListingMode.ONE_LISTING_PER_SKU.value
                or len(listing.members) != 1):
            return False
        old_member = listing.members[0]
        replacement_member = next(
            (item for item in plan.members if item.internal_sku == old_member.internal_sku), None
        )
        if replacement_member is None:
            return False
        original_plan = self._store.get_plan(listing.created_from_plan_id)
        if (original_plan is None or original_plan.product_key != plan.product_key
                or original_plan.channel_account_key != plan.channel_account_key
                or original_plan.listing_mode is not ListingMode.ONE_LISTING_PER_SKU):
            return False
        source_member = next(
            (item for item in original_plan.members if item.internal_sku == old_member.internal_sku), None
        )
        if source_member is None or source_member.required_base_units != replacement_member.required_base_units:
            return False
        rows = tuple(self._store.list_submissions_for_listing(
            submission.channel_account_key, submission.listing_key
        ))
        completed_descriptions = tuple(
            row for row in rows if is_description_payload(row.payload)
            and row.status is SubmissionStatus.SUCCEEDED and row.attempts
            and row.attempts[-1].outcome is AttemptOutcome.SUCCEEDED
            and all(job.status is JobStatus.SUCCEEDED
                    for job in self._store.list_jobs_for_submission(row.submission_id))
        )
        locally_valid = (
            len(rows) == 2 + len(completed_descriptions)
            and sum(1 for row in rows if row.operation is SubmissionOperation.PUBLISH
                    and row.status is SubmissionStatus.SUCCEEDED
                    and row.plan_id == listing.created_from_plan_id) == 1
            and sum(1 for row in rows if row.submission_id == submission.submission_id) == 1
        )
        if not locally_valid:
            return False
        source_guard = getattr(self._store, "validate_replacement_delete_before_send", None)
        if not callable(source_guard):
            return False
        try:
            source_guard(plan.plan_id, listing.listing_key)
        except Exception:  # noqa: BLE001 — stale source is a closed send gate
            return False
        return True

    @staticmethod
    def _deletion_result_confirmed(result: object, listing: ChannelListing) -> bool:
        """Require explicit deletion evidence bound to the exact old external ID."""
        status = getattr(result, "status", None) or getattr(result, "platform_status", None)
        external_id = getattr(result, "external_listing_id", None)
        return (
            status == "deleted"
            and listing.external_listing_id is not None
            and external_id == listing.external_listing_id
        )

    def _forbidden_delete_effects(
        self, submission: Submission, listing: ChannelListing, plan: ListingPlan | None
    ) -> tuple[SkuOccupancyEffect, ...]:
        if plan is None or len(listing.members) != 1:
            raise InvalidStateError(
                "forbidden deletion has no replacement SKU binding",
                details={"field": "plan_id", "reason": "forbidden_delete_binding_invalid"},
            )
        old_member = listing.members[0]
        replacement_member = next(
            (item for item in plan.members if item.internal_sku == old_member.internal_sku), None
        )
        original_plan = self._store.get_plan(listing.created_from_plan_id)
        # The deletion Submission is bound to the new plan. The old Listing retains
        # its immutable original plan id, which remains the release source of record.
        # Worker checks quantity equality before sending; SQLite repeats it in finalize.
        if replacement_member is None:
            raise InvalidStateError(
                "forbidden deletion SKU does not belong to replacement plan",
                details={"field": "listing_key", "reason": "forbidden_delete_binding_invalid"},
            )
        if original_plan is not None and original_plan.inventory_policy is InventoryPolicy.CHANNEL_DIRECT:
            return ()
        return (SkuOccupancyEffect(
            internal_sku=old_member.internal_sku,
            channel_account_key=listing.channel_account_key,
            base_units=replacement_member.required_base_units,
            kind=OccupancyEffectKind.RELEASE_CONFIRMED_DELETE,
        ),)

    def _load_send_plan(self, submission: Submission) -> ListingPlan | None:
        if submission.plan_id is None:
            return None
        plan = self._store.get_plan(submission.plan_id)
        if plan is None or not isinstance(plan, ListingPlan):
            if submission.operation is SubmissionOperation.PUBLISH:
                raise InvalidStateError(
                    "a publish submission must reference its listing plan",
                    details={"field": "plan_id", "reason": "store_invalid"},
                )
            return None
        return plan

    def _evaluate_gate(
        self,
        account: ChannelAccount | None,
        submission: Submission,
        listing: ChannelListing,
        plan: ListingPlan | None,
        *,
        at: datetime,
    ) -> SendGateBlock | None:
        """读取发送前所需事实并执行纯门禁（账号缺失按账号停用阻断）。"""
        if account is None or not isinstance(account, ChannelAccount):
            return _block(SendBlockReason.ACCOUNT_DISABLED)
        enforce_plan_checks = submission.operation is SubmissionOperation.PUBLISH
        if enforce_plan_checks and plan is not None and self._adapter_supports_description(
            self._adapters.get(submission.channel)
        ):
            # Item POST 前验证确认描述可编译为渠道纯文本：描述在 item 创建后由
            # 独立步骤补写，若此刻就不可编译则新 item 会缺描述，必须 fail-closed
            # 阻断（不创建 item）。渠道不支持描述时不阻塞既有发布。
            if not self._description_compilable(plan):
                return _block(SendBlockReason.DESCRIPTION_INVALID)
        prices: dict[str, ChannelPriceRecord] = {}
        availability: dict[str, InventoryAvailability] = {}
        if enforce_plan_checks and plan is not None:
            members = _members_for_submission_listing(plan, submission, listing)
            if members is None:
                return _block(SendBlockReason.PAYLOAD_HASH_MISMATCH)
            if plan.inventory_policy is InventoryPolicy.CHANNEL_DIRECT:
                if self._sku_eligibility is None:
                    return _block(SendBlockReason.INVENTORY_UNAVAILABLE)
                sku_set = frozenset(
                    internal_sku
                    for member in members
                    for internal_sku in member.required_inventory()
                )
                try:
                    if not sku_set:
                        return _block(SendBlockReason.INVENTORY_UNAVAILABLE)
                    self._sku_eligibility.require_product_skus(
                        plan.product_key,
                        plan.source_revision_id,
                        sku_set,
                    )
                except Exception:  # noqa: BLE001 —— 身份与 Revision 未证实时 fail-closed
                    return _block(SendBlockReason.INVENTORY_UNAVAILABLE)
            for member in members:
                if member.internal_sku is not None:
                    if plan.packaging_id is None:
                        records = tuple(self._store.list_price_records(
                            submission.channel_account_key, member.internal_sku
                        ))
                    else:
                        records = tuple(self._store.list_price_records(
                            submission.channel_account_key, member.internal_sku, plan.packaging_id
                        ))
                    if records:
                        prices[member.internal_sku] = records[-1]
                for internal_sku in (() if plan.inventory_policy is InventoryPolicy.CHANNEL_DIRECT else member.required_inventory()):
                    try:
                        result = self._availability.check_available_units(internal_sku)
                    except Exception:  # noqa: BLE001 —— fail-closed：来源不可用按阻止处理
                        return _block(SendBlockReason.INVENTORY_UNAVAILABLE)
                    if not isinstance(result, InventoryAvailability):
                        return _block(SendBlockReason.INVENTORY_UNAVAILABLE)
                    availability[internal_sku] = result
        return evaluate_send_gate(
            account=account,
            submission=submission,
            plan=plan,
            listing=listing,
            enforce_plan_checks=enforce_plan_checks,
            price_latest=prices,
            availability=availability,
        )

    def _block_before_send(
        self,
        job: Job,
        ctx: ExecutionContext,
        submission: Submission,
        plan: ListingPlan | None,
        account: ChannelAccount | None,
        gate_block: SendGateBlock,
        *,
        at: datetime,
    ) -> None:
        """门禁失败：Submission → BLOCKED、其 PENDING Job → CANCELED（未发送）。"""
        blocked = submission.block(reason=gate_block.label, at=at)
        canceled = job.cancel(by=ctx.actor, at=at)
        plan_after: ListingPlan | None = None
        if (
            gate_block.reason is SendBlockReason.PRICE_CHANGED
            and plan is not None
            and plan.status is ListingPlanStatus.CONFIRMED
        ):
            plan_after = plan.mark_blocked_price_changed(at=at)
        self._store.block_before_send(
            job=canceled,
            submission=blocked,
            plan=plan_after,
        )
        self._block_related_submissions(
            ctx,
            submission,
            plan,
            account,
            scope=gate_block.scope,
            label=gate_block.label,
            at=at,
        )

    def _block_related_submissions(
        self,
        ctx: ExecutionContext,
        current: Submission,
        plan: ListingPlan | None,
        account: ChannelAccount | None,
        *,
        scope: SendGateScope,
        label: str,
        at: datetime,
    ) -> None:
        """按影响范围把其它 QUEUED Submission 一并 BLOCKED（PENDING Job 取消）。

        范围：PLAN（同计划未发送项；价格/数据完整性阻断）、ACCOUNT（同账号全部
        未发送项；账号停用/凭证缺失阻断）、SUBMISSION（只当前项）。
        """
        targets: Sequence[Submission] = ()
        if scope is SendGateScope.PLAN and plan is not None:
            targets = tuple(
                row for row in self._store.list_submissions_for_plan(plan.plan_id)
                if row.submission_id != current.submission_id
            )
        elif scope is SendGateScope.ACCOUNT and account is not None:
            targets = tuple(
                row for row in self._store.list_submissions_for_account(
                    account.channel_account_key
                )
                if row.submission_id != current.submission_id
            )
        for row in targets:
            if row.status is not SubmissionStatus.QUEUED:
                continue
            blocked = row.block(reason=label, at=at)
            try:
                self._store.save_submission(blocked, expected_status=SubmissionStatus.QUEUED)
            except ConflictError:
                continue  # 并发已变化：跳过该行
            for job in self._store.list_jobs_for_submission(row.submission_id):
                if job.status is JobStatus.PENDING:
                    canceled = job.cancel(by=ctx.actor, at=at)
                    self._store.save_job(canceled, expected_status=JobStatus.PENDING)

    # ------------------------------------------------------------ 发送（已领取）

    def _run_send(
        self,
        job: Job,
        submission: Submission,
        account: ChannelAccount,
        listing: ChannelListing,
        plan: ListingPlan | None,
        ctx: ExecutionContext,
        *,
        at: datetime,
    ) -> None:
        adapter = self._adapter_for(submission.channel)
        started_at = at
        adapter_invoked = False
        try:
            if is_description_payload(submission.payload):
                adapter_invoked = True
                result = self._write_description(adapter, account, listing, submission)
            elif _is_forbidden_delete_submission(submission):
                delete_method = getattr(adapter, "delete_forbidden_listing", None)
                if not callable(delete_method):
                    raise InvalidStateError(
                        "the channel adapter does not support controlled forbidden deletion",
                        details={"field": "adapter", "reason": "forbidden_delete_unsupported"},
                    )
                adapter_invoked = True
                result = delete_method(account, listing, submission.payload)
            elif submission.operation is SubmissionOperation.PUBLISH:
                adapter_invoked = True
                result = adapter.publish(account, listing, submission.payload)
            elif submission.operation is SubmissionOperation.UPDATE:
                if _payload_has_deleted_field(submission):
                    raise InvalidStateError(
                        "ordinary listing updates cannot carry deletion fields",
                        details={"field": "payload", "reason": "forbidden_delete_requires_admin_workflow"},
                    )
                adapter_invoked = True
                result = adapter.update(account, listing, submission.payload)
            else:
                raise InvalidStateError(
                    "the worker has no executor for this submission operation",
                    details={"field": "operation", "reason": "unsupported_operation"},
                )
        except Exception as exc:  # noqa: BLE001 —— Adapter 接缝统一分类
            decision = classify_execution_failure(exc)
            if decision.outcome is AttemptOutcome.FAILED and decision.error is not None:
                proven = decision.error.no_remote_side_effect or not adapter_invoked
                if proven and not decision.error.no_remote_side_effect:
                    decision = replace(
                        decision,
                        error=replace(decision.error, no_remote_side_effect=True),
                        no_remote_side_effect_proven=True,
                    )
                elif proven:
                    decision = replace(decision, no_remote_side_effect_proven=True)
            self._finalize_send_decision(
                submission, job, listing, plan, ctx,
                started_at=started_at, finished_at=at, decision=decision,
            )
            return
        # 成功结果：校验 Adapter 返回形态（契约违约 = 不确定）。
        if _is_forbidden_delete_submission(submission):
            if not isinstance(result, ListingUpdateResult) or not self._deletion_result_confirmed(result, listing):
                decision = ExecutionDecision(
                    outcome=AttemptOutcome.UNKNOWN,
                    uncertain_reason=UncertainReason.RESPONSE_PARSE_FAILED,
                    note="adapter did not confirm the forbidden deletion",
                )
                self._finalize_send_decision(
                    submission, job, listing, plan, ctx,
                    started_at=started_at, finished_at=at, decision=decision,
                )
                return
            self._finalize_send_decision(
                submission, job,
                listing.with_lifecycle_status(ListingLifecycleStatus.EXTERNAL_DELETED),
                plan, ctx, started_at=started_at, finished_at=at,
                decision=ExecutionDecision(outcome=AttemptOutcome.SUCCEEDED),
            )
            return
        if is_description_payload(submission.payload):
            if not isinstance(result, DescriptionWriteResult):
                decision = ExecutionDecision(
                    outcome=AttemptOutcome.UNKNOWN,
                    uncertain_reason=UncertainReason.RESPONSE_PARSE_FAILED,
                    note="adapter returned an invalid description result",
                )
                self._finalize_send_decision(
                    submission, job, listing, plan, ctx,
                    started_at=started_at, finished_at=at, decision=decision,
                )
                return
            # 描述步骤：不改 Item/价格/图片，也不产生任何占用；Listing 不动。
            decision = ExecutionDecision(outcome=AttemptOutcome.SUCCEEDED)
            self._finalize_send_decision(
                submission, job, listing, plan, ctx,
                started_at=started_at, finished_at=at, decision=decision,
            )
            return
        if submission.operation is SubmissionOperation.PUBLISH:
            if not isinstance(result, ListingPublishResult):
                decision = ExecutionDecision(
                    outcome=AttemptOutcome.UNKNOWN,
                    uncertain_reason=UncertainReason.RESPONSE_PARSE_FAILED,
                    note="adapter returned an invalid publish result",
                )
                self._finalize_send_decision(
                    submission, job, listing, plan, ctx,
                    started_at=started_at, finished_at=at, decision=decision,
                )
                return
            listing_after = listing.record_external_ids(
                external_listing_id=result.external_listing_id,
                external_variant_ids=dict(result.external_variant_ids),
                recorded_at=at,
            )
        else:
            if not isinstance(result, ListingUpdateResult):
                decision = ExecutionDecision(
                    outcome=AttemptOutcome.UNKNOWN,
                    uncertain_reason=UncertainReason.RESPONSE_PARSE_FAILED,
                    note="adapter returned an invalid update result",
                )
                self._finalize_send_decision(
                    submission, job, listing, plan, ctx,
                    started_at=started_at, finished_at=at, decision=decision,
                )
                return
            listing_after = listing
        result_note = None
        if submission.payload.payload_schema_version in ('paris.public_media_repair.v1', 'paris.public_media_recovery.v1', 'paris.public_media_validation_recovery.v1', 'paris.derived_media_replace.v1', 'paris.stock_repair.v1'):
            result_note = ('paris_stock_repair_accepted; stock verification pending'
                           if submission.payload.payload_schema_version == 'paris.stock_repair.v1'
                           else 'paris_media_repair_accepted; image verification pending')
        if submission.operation is SubmissionOperation.PUBLISH and submission.channel is Channel.PARIS:
            observed = (result.platform_status or "").casefold()
            if observed in {"media_pending", "pending", "approved", "rejected"}:
                # Creation success is distinct from media readiness or review approval.
                # Never lose the known remote ID or resend creation for incomplete media.
                result_note = f"paris_publish_status={observed}"
        if submission.payload.payload_schema_version == "paris.public_review_resubmit.v1":
            if result.platform_status != "update_accepted":
                self._finalize_send_decision(
                    submission, job, listing_after, plan, ctx, started_at=started_at, finished_at=at,
                    decision=ExecutionDecision(outcome=AttemptOutcome.UNKNOWN,
                        uncertain_reason=UncertainReason.RESPONSE_PARSE_FAILED,
                        note="Public update receipt unconfirmed; approval not inferred"))
                return
            result_note = "paris_public_update_accepted; approval_not_confirmed; read_only_verification_required"
        if _is_paris_review_repair_submission(submission):
            observed = (result.platform_status or "").casefold()
            if observed not in {"approved", "pending"}:
                decision = ExecutionDecision(
                    outcome=AttemptOutcome.UNKNOWN,
                    uncertain_reason=UncertainReason.RESPONSE_PARSE_FAILED,
                    note="review repair write did not return an accepted or pending review state",
                )
                self._finalize_send_decision(
                    submission, job, listing_after, plan, ctx,
                    started_at=started_at, finished_at=at, decision=decision,
                )
                return
            result_note = f"paris_review_status={observed}"
        decision = ExecutionDecision(outcome=AttemptOutcome.SUCCEEDED, note=result_note)
        self._finalize_send_decision(
            submission, job, listing_after, plan, ctx,
            started_at=started_at, finished_at=at, decision=decision,
        )

    def _finalize_send_decision(
        self,
        submission: Submission,
        job: Job,
        listing: ChannelListing,
        plan: ListingPlan | None,
        ctx: ExecutionContext,
        *,
        started_at: datetime,
        finished_at: datetime,
        decision: ExecutionDecision,
    ) -> None:
        """按分类结果推进 Submission/Job 终态并原子落库（不自动重试）。"""
        if decision.outcome is AttemptOutcome.SUCCEEDED:
            attempt = _build_attempt(
                submission, AttemptKind.SEND, AttemptOutcome.SUCCEEDED,
                started_at=started_at, finished_at=finished_at, note=decision.note,
            )
            final_submission = submission.succeed(attempt)
            final_job = replace(job.succeed(at=finished_at), note=decision.note)
            if _is_forbidden_delete_submission(submission):
                effects = self._forbidden_delete_effects(submission, listing, plan)
                listing_after = listing
            else:
                effects = build_occupancy_effects(
                    submission, plan, OccupancyEffectKind.CONFIRM, listing
                )
                listing_after = listing if submission.operation is SubmissionOperation.PUBLISH else None
            # Item 创建成功：在同一原子事务内生成**独立**描述步骤（若已确认描述
            # 非空且渠道 Adapter 支持描述写）。描述步骤不改变 Item/价格/库存；
            # 生成失败绝不回滚 item 创建与外部 ID 落库（等价可靠小方案），
            # 失败/缺失时由显式补齐入口恢复。
            description_submission = description_job = None
            if (
                submission.operation is SubmissionOperation.PUBLISH
                and listing_after is not None
            ):
                step = self._build_description_step(
                    submission, plan, listing_after, ctx, at=finished_at
                )
                if step is not None:
                    description_submission, description_job = step
            self._store.finalize_execution(
                submission=final_submission,
                job=final_job,
                listing=listing_after,
                occupancy_effects=effects,
                description_submission=description_submission,
                description_job=description_job,
            )
            return
        if decision.outcome is AttemptOutcome.UNKNOWN:
            attempt = _build_attempt(
                submission, AttemptKind.SEND, AttemptOutcome.UNKNOWN,
                started_at=started_at, finished_at=finished_at,
                uncertain_reason=decision.uncertain_reason,
                note=decision.note,
            )
            final_submission = submission.mark_unknown(attempt)
            mark_failure(unknown=True)
            final_job = job.mark_unknown(at=finished_at)
            effects = build_occupancy_effects(
                submission, plan, OccupancyEffectKind.MARK_UNKNOWN, listing
            )
            self._store.finalize_execution(
                submission=final_submission, job=final_job, occupancy_effects=effects
            )
            return
        # FAILED（明确失败）：Attempt 携带已分类错误；失败不改变占用。
        attempt = _build_attempt(
            submission, AttemptKind.SEND, AttemptOutcome.FAILED,
            started_at=started_at, finished_at=finished_at,
            error=decision.error,
            note=decision.note,
        )
        final_submission = submission.fail(attempt)
        mark_failure(unknown=False)
        final_job = job.fail(at=finished_at)
        failed_effect = (
            OccupancyEffectKind.RELEASE_NO_SIDE_EFFECT
            if decision.no_remote_side_effect_proven
            else OccupancyEffectKind.MARK_UNKNOWN
        )
        effects = (
            build_occupancy_effects(submission, plan, failed_effect, listing)
            if submission.operation is SubmissionOperation.PUBLISH
            else ()
        )
        self._store.finalize_execution(
            submission=final_submission, job=final_job, occupancy_effects=effects
        )
        if decision.error is not None and decision.error.is_global:
            # 全局失败（账号/鉴权/限流/渠道不可用）：同计划其余未发送项保持 BLOCKED。
            self._block_plan_siblings(ctx, submission, plan, decision.error.message, at=finished_at)

    def _block_plan_siblings(
        self,
        ctx: ExecutionContext,
        current: Submission,
        plan: ListingPlan | None,
        label: str,
        *,
        at: datetime,
    ) -> None:
        if plan is None:
            return
        for row in self._store.list_submissions_for_plan(plan.plan_id):
            if row.submission_id == current.submission_id or row.status is not SubmissionStatus.QUEUED:
                continue
            blocked = row.block(reason=label, at=at)
            try:
                self._store.save_submission(blocked, expected_status=SubmissionStatus.QUEUED)
            except ConflictError:
                continue
            for job in self._store.list_jobs_for_submission(row.submission_id):
                if job.status is JobStatus.PENDING:
                    canceled = job.cancel(by=ctx.actor, at=at)
                    self._store.save_job(canceled, expected_status=JobStatus.PENDING)

    # ------------------------------------------------------------ 只读对账

    @metered("商品刊登", "刊登对账")
    def _execute_reconcile_job(
        self, job: Job, ctx: ExecutionContext, *, at: datetime
    ) -> None:
        submission = self._store.get_submission(job.submission_id)
        if submission is None or not isinstance(submission, Submission):
            raise InvalidStateError(
                "a pending reconcile job references a missing submission",
                details={"field": "submission_id", "reason": "store_invalid"},
            )
        if submission.status is not SubmissionStatus.RECONCILING:
            canceled = job.cancel(by=ctx.actor, at=at)
            self._store.save_job(canceled, expected_status=JobStatus.PENDING)
            return
        running = job.start(at=at)
        try:
            self._store.claim_job(running)
        except ConflictError:
            return  # 并发领取冲突：什么都不做
        job = running
        account = self._store.get_account(submission.channel_account_key)
        listing = self._store.get_listing(
            submission.channel_account_key, submission.listing_key
        )
        if account is None or listing is None:
            raise InvalidStateError(
                "a reconciling submission references a missing account or listing",
                details={"field": "listing_key", "reason": "store_invalid"},
            )
        adapter = self._adapter_for(submission.channel)
        if is_description_payload(submission.payload):
            # 描述步骤对账：只读描述资源（GET），不重发写请求。
            self._reconcile_description(submission, job, account, listing, adapter, at=at)
            return
        if submission.payload.payload_schema_version in ('paris.public_media_repair.v1', 'paris.public_media_recovery.v1', 'paris.public_media_validation_recovery.v1', 'paris.derived_media_replace.v1', 'paris.stock_repair.v1'):
            # A status or image count alone cannot prove which PATCH supplied the media.
            # Keep uncertain writes locked; never infer non-delivery or resend.
            self._finalize_reconcile_unknown(submission, job, at=at,
                note='controlled Paris repair remains uncertain; read-only verification required')
            return
        if _is_forbidden_delete_submission(submission):
            self._reconcile_forbidden_delete(submission, job, account, listing, adapter, at=at)
            return
        if submission.payload.payload_schema_version == "paris.public_review_resubmit.v1":
            self._reconcile_paris_public_review(submission, job, account, listing, adapter, at=at)
            return
        if _is_paris_review_repair_submission(submission):
            self._reconcile_paris_review_repair(submission, job, account, listing, adapter, at=at)
            return
        if (
            submission.operation is SubmissionOperation.PUBLISH
            and listing.external_listing_id is None
            and has_ambiguous_latest_send_failure(submission)
        ):
            self._finalize_reconcile_unknown(
                submission,
                job,
                at=at,
                note="read not attempted: publish listing has no bound external id",
            )
            return
        try:
            result = adapter.sync_status(account, listing)
        except Exception as exc:  # noqa: BLE001
            self._finalize_reconcile_failure(submission, job, at=at, exc=exc)
            return
        if not isinstance(result, ListingStatusResult):
            decision = ExecutionDecision(
                outcome=AttemptOutcome.UNKNOWN,
                uncertain_reason=UncertainReason.RECONCILE_UNRESOLVED,
                note="adapter returned an invalid listing status result",
            )
            self._finalize_reconcile_unknown(submission, job, at=at, note=decision.note)
            return
        # Reconciliation evidence must bind to the same remote listing identity.
        # A missing local ID (including an empty seller-SKU search) or a different
        # returned ID cannot prove that the earlier send was absent.
        if (
            listing.external_listing_id is not None
            and result.external_listing_id != listing.external_listing_id
        ):
            self._finalize_reconcile_unknown(
                submission, job, at=at, note="channel status refers to a different listing identity"
            )
            return
        if not result.found:
            if listing.external_listing_id is None:
                self._finalize_reconcile_unknown(
                    submission, job, at=at,
                    note="absence could not be bound to a known external listing identity",
                )
                return
            # The read result does not rewrite the earlier SEND attempt or grant
            # resubmission eligibility. Only the existing read-only reconcile path
            # records what this adapter observed.
            error = ChannelError(
                kind=ChannelFailureKind.LISTING,
                message=_reconcile_target_missing_message(),
                occurred_at=result.observed_at,
            )
            attempt = _build_attempt(
                submission, AttemptKind.RECONCILE, AttemptOutcome.FAILED,
                started_at=job.started_at if job.started_at is not None else at,
                finished_at=at,
                error=error,
            )
            final_submission = submission.reconcile_failed(attempt)
            mark_failure(unknown=False)
            final_job = job.fail(at=at)
            self._store.finalize_execution(submission=final_submission, job=final_job)
            return
        # 渠道确认目标存在：发布对账成功（回填外部 ID + 未知占用转确认）。
        listing_after: ChannelListing | None = None
        if (
            submission.operation is SubmissionOperation.PUBLISH
            and listing.external_listing_id is None
        ):
            listing_after = listing.record_external_ids(
                external_listing_id=result.external_listing_id,
                external_variant_ids={},
                recorded_at=at,
            )
        attempt = _build_attempt(
            submission, AttemptKind.RECONCILE, AttemptOutcome.SUCCEEDED,
            started_at=job.started_at if job.started_at is not None else at,
            finished_at=at,
        )
        final_submission = submission.reconcile_succeeded(attempt)
        final_job = job.succeed(at=at)
        effects = ()
        # 对账确认发布成立时，同样要派生**同一个**独立描述任务（id 确定性相同，
        # 重放走幂等植入）：创建 UNKNOWN 后对账成功与直接成功必须等价收敛到
        # 「item 已创建 + 描述步隤存在」。
        description_submission = description_job = None
        if submission.operation is SubmissionOperation.PUBLISH:
            plan = self._store.get_plan(submission.plan_id) if submission.plan_id else None
            if isinstance(plan, ListingPlan):
                effects = build_occupancy_effects(
                    submission, plan, OccupancyEffectKind.CONFIRM_UNKNOWN, listing
                )
                target_listing = listing_after if listing_after is not None else listing
                step = self._build_description_step(
                    submission, plan, target_listing, ctx, at=at
                )
                if step is not None:
                    description_submission, description_job = step
        self._store.finalize_execution(
            submission=final_submission,
            job=final_job,
            listing=listing_after,
            occupancy_effects=effects,
            description_submission=description_submission,
            description_job=description_job,
        )

    def _reconcile_forbidden_delete(
        self, submission: Submission, job: Job, account: ChannelAccount,
        listing: ChannelListing, adapter: ChannelAdapter, *, at: datetime,
    ) -> None:
        """Read-only deletion reconciliation; only explicit deleted evidence releases stock."""
        plan = self._store.get_plan(submission.plan_id) if submission.plan_id else None
        if not self._forbidden_delete_binding_ok(submission, listing, plan):
            self._finalize_reconcile_unknown(
                submission, job, at=at, note="forbidden deletion binding changed before reconciliation"
            )
            return
        read_method = getattr(adapter, "read_listing_deletion", None)
        if not callable(read_method):
            self._finalize_reconcile_unknown(
                submission, job, at=at, note="channel adapter does not support deletion reconciliation"
            )
            return
        try:
            result = read_method(account, listing)
        except Exception as exc:  # noqa: BLE001 — an unreadable status is never deletion evidence
            self._finalize_reconcile_failure(submission, job, at=at, exc=exc)
            return
        if self._deletion_result_confirmed(result, listing):
            attempt = _build_attempt(
                submission, AttemptKind.RECONCILE, AttemptOutcome.SUCCEEDED,
                started_at=job.started_at if job.started_at is not None else at,
                finished_at=at,
            )
            final_submission = submission.reconcile_succeeded(attempt)
            final_job = job.succeed(at=at)
            listing_after = listing.with_lifecycle_status(ListingLifecycleStatus.EXTERNAL_DELETED)
            effects = self._forbidden_delete_effects(submission, listing, plan)
            self._store.finalize_execution(
                submission=final_submission, job=final_job, listing=listing_after,
                occupancy_effects=effects,
            )
            return
        status = getattr(result, "status", None) or getattr(result, "platform_status", None)
        if status in ("not_deleted", "active", "under_review", "forbidden"):
            error = ChannelError(
                kind=ChannelFailureKind.LISTING,
                message=_reconcile_target_missing_message(),
                occurred_at=at,
            )
            attempt = _build_attempt(
                submission, AttemptKind.RECONCILE, AttemptOutcome.FAILED,
                started_at=job.started_at if job.started_at is not None else at,
                finished_at=at, error=error,
            )
            self._store.finalize_execution(
                submission=submission.reconcile_failed(attempt), job=job.fail(at=at)
            )
            return
        # 404/malformed/unavailable is not success and does not release occupancy.
        self._finalize_reconcile_unknown(
            submission, job, at=at, note="deletion status could not be confirmed"
        )

    def _reconcile_paris_public_review(self, submission, job, account, listing, adapter, *, at):
        try:
            envelope = json.loads(submission.payload.payload_bytes)
            if envelope.get("repair", {}).get("publish_submission_id") != submission.resubmits_submission_id:
                raise ValueError("source binding mismatch")
            evidence = adapter.public_review_repair_reconcile(account, listing, submission.payload)
        except Exception:  # Verification failure never authorizes another PATCH.
            evidence = None
        if (isinstance(evidence, Mapping) and evidence.get("outcome") == "confirmed"
                and evidence.get("approval") in {"pending", "approved"}
                and evidence.get("external_listing_id") == listing.external_listing_id
                and evidence.get("content_verified") is True):
            note = f"paris_public_review_status={evidence['approval']};content_verified=true"
            attempt = _build_attempt(submission, AttemptKind.RECONCILE, AttemptOutcome.SUCCEEDED,
                started_at=job.started_at if job.started_at is not None else at,
                finished_at=at, note=note)
            self._store.finalize_execution(submission=submission.reconcile_succeeded(attempt),
                job=replace(job.succeed(at=at), note=note))
        else:
            self._finalize_reconcile_unknown(submission, job, at=at,
                note="Public review content or approval unconfirmed; no PATCH repeated")

    def _reconcile_paris_review_repair(
        self, submission: Submission, job: Job, account: ChannelAccount,
        listing: ChannelListing, adapter: ChannelAdapter, *, at: datetime,
    ) -> None:
        """Reconcile only from explicit media and approval evidence, never listing presence."""
        try:
            envelope = json.loads(submission.payload.payload_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._finalize_reconcile_unknown(submission, job, at=at, note="review repair payload is unreadable")
            return
        if not isinstance(envelope, dict) or not isinstance(envelope.get("repair"), dict) or not isinstance(envelope.get("document"), dict):
            self._finalize_reconcile_unknown(submission, job, at=at, note="review repair payload lacks frozen reconciliation evidence")
            return
        source_id = submission.resubmits_submission_id
        source = self._store.get_submission(source_id) if source_id else None
        repair_meta = envelope["repair"]
        if (not isinstance(repair_meta.get("publish_submission_id"), str)
                or repair_meta.get("publish_submission_id") != source_id
                or str(repair_meta.get("pre_approval", "")).casefold() != "rejected"):
            self._finalize_reconcile_unknown(submission, job, at=at, note="review repair source binding is invalid")
            return
        if repair_meta.get("refresh_media") is True:
            read_refresh = getattr(adapter, "review_repair_reconcile", None)
            if not isinstance(source, Submission) or not callable(read_refresh):
                self._finalize_reconcile_unknown(submission, job, at=at, note="media refresh read-only evidence is unavailable")
                return
            try:
                evidence = read_refresh(account, listing, submission.payload)
            except Exception:  # noqa: BLE001 — verification failure must never repeat uploads
                evidence = None
            if (isinstance(evidence, Mapping) and evidence.get("outcome") == "confirmed"
                    and evidence.get("media_verified") is True
                    and evidence.get("external_listing_id") == listing.external_listing_id
                    and evidence.get("approval") in {"pending", "approved"}):
                note = f"paris_review_status={evidence['approval']};media_verified=true"
                attempt = _build_attempt(
                    submission, AttemptKind.RECONCILE, AttemptOutcome.SUCCEEDED,
                    started_at=job.started_at if job.started_at is not None else at,
                    finished_at=at, note=note,
                )
                self._store.finalize_execution(
                    submission=submission.reconcile_succeeded(attempt),
                    job=replace(job.succeed(at=at), note=note),
                )
            else:
                self._finalize_reconcile_unknown(
                    submission, job, at=at,
                    note="media refresh content or approval remains unconfirmed; no upload was repeated",
                )
            return
        read_method = getattr(adapter, "review_repair_snapshot", None)
        if not isinstance(source, Submission) or not callable(read_method):
            self._finalize_reconcile_unknown(submission, job, at=at, note="review repair read-only evidence is unavailable")
            return
        try:
            snapshot = read_method(account, listing, source.payload)
        except Exception:  # noqa: BLE001 — a failed read is not successful repair evidence
            self._finalize_reconcile_unknown(submission, job, at=at, note="review repair read-only evidence could not be read")
            return
        if not isinstance(snapshot, Mapping) or not isinstance(snapshot.get("document"), Mapping):
            self._finalize_reconcile_unknown(submission, job, at=at, note="review repair read-only evidence is malformed")
            return
        observed_context = snapshot.get("frozen_document")
        if (not isinstance(observed_context, Mapping)
                or not isinstance(observed_context.get("document"), Mapping)):
            self._finalize_reconcile_unknown(submission, job, at=at, note="review repair full BFF context is unavailable")
            return
        # snapshot rebuilds the exact writable projection from current BFF data;
        # equality covers product identity/name/attributes, price windows, variant
        # state and publish flags in addition to public media and approval below.
        context_matches = observed_context["document"] == envelope["document"]
        actual_variants = snapshot["document"].get("variants")
        expected_variants = envelope["document"].get("variants")
        if not isinstance(actual_variants, list) or not isinstance(expected_variants, list):
            self._finalize_reconcile_unknown(submission, job, at=at, note="review repair media evidence is incomplete")
            return

        def identity(variant: object) -> str | None:
            if not isinstance(variant, Mapping):
                return None
            value = variant.get("id")
            return value if isinstance(value, str) and value else None

        expected_by_id = {identity(item): item for item in expected_variants}
        actual_by_id = {identity(item): item for item in actual_variants}
        media_matches = (
            None not in expected_by_id and None not in actual_by_id
            and set(expected_by_id) == set(actual_by_id) and bool(expected_by_id)
        )
        if media_matches:
            for variant_id, expected in expected_by_id.items():
                actual = actual_by_id[variant_id]
                expected_media = expected.get("medias") if isinstance(expected, Mapping) else None
                actual_media = actual.get("medias") if isinstance(actual, Mapping) else None
                if not isinstance(expected_media, list) or not isinstance(actual_media, list):
                    media_matches = False
                    break
                expected_facts = sorted(
                    (item.get("position"), item.get("src"))
                    for item in expected_media if isinstance(item, Mapping)
                )
                actual_facts = sorted(
                    (item.get("position"), item.get("src"))
                    for item in actual_media if isinstance(item, Mapping)
                )
                if len(expected_facts) != len(expected_media) or expected_facts != actual_facts:
                    media_matches = False
                    break
        approval = snapshot.get("approval")
        approval = approval.casefold() if isinstance(approval, str) else None
        if context_matches and media_matches and approval in {"approved", "pending"}:
            note = f"paris_review_status={approval}"
            attempt = _build_attempt(
                submission, AttemptKind.RECONCILE, AttemptOutcome.SUCCEEDED,
                started_at=job.started_at if job.started_at is not None else at,
                finished_at=at, note=note,
            )
            self._store.finalize_execution(
                submission=submission.reconcile_succeeded(attempt),
                job=replace(job.succeed(at=at), note=note),
            )
            return
        if context_matches and media_matches and approval == "rejected":
            self._finalize_reconcile_unknown(
                submission, job, at=at,
                note="Paris still reports the listing as rejected after the one repair attempt",
            )
            return
        self._finalize_reconcile_unknown(
            submission, job, at=at,
            note="review repair media or approval state did not provide conclusive evidence",
        )

    def _reconcile_description(
        self,
        submission: Submission,
        job: Job,
        account: ChannelAccount,
        listing: ChannelListing,
        adapter: ChannelAdapter,
        *,
        at: datetime,
    ) -> None:
        """描述步骤只读对账（GET）：相同 → 成功；404 → 明确失败；不同 → 人工复核。

        - 渠道明确 404（无描述）→ ``reconcile_failed``（描述未生效，可经显式补齐
          入口重建；**不**自动重发）。
        - 读回文本与冻结文本逐字符相同 → ``reconcile_succeeded``（核验完成）。
        - 读回文本不同 → ``needs_review``（**绝不静默覆盖**，由用户决定）。
        - 其它错误/不确定/坏结果 → 沿用既有分类（FAILED 或 NEEDS_REVIEW）。
        描述步骤不产生任何占用效果、不修改 Listing。
        """
        started_at = job.started_at if job.started_at is not None else at
        if not self._adapter_supports_description(adapter):
            self._finalize_reconcile_unknown(
                submission, job, at=at,
                note="channel adapter does not support description reads",
            )
            return
        reader = getattr(adapter, "read_description", None)
        try:
            result = reader(account, listing)
        except Exception as exc:  # noqa: BLE001 —— Adapter 接缝统一分类
            self._finalize_reconcile_failure(submission, job, at=at, exc=exc)
            return
        if not isinstance(result, DescriptionStatusResult):
            self._finalize_reconcile_unknown(
                submission, job, at=at,
                note="adapter returned an invalid description status result",
            )
            return
        frozen_text = description_plain_text(submission.payload)
        if not result.found:
            error = ChannelError(
                kind=ChannelFailureKind.LISTING,
                message=_description_missing_message(),
                code="description_missing",
                occurred_at=result.observed_at,
            )
            attempt = _build_attempt(
                submission, AttemptKind.RECONCILE, AttemptOutcome.FAILED,
                started_at=started_at, finished_at=at,
                error=error,
            )
            final_submission = submission.reconcile_failed(attempt)
            mark_failure(unknown=False)
            final_job = job.fail(at=at)
            self._store.finalize_execution(submission=final_submission, job=final_job)
            return
        if result.plain_text != frozen_text:
            self._finalize_reconcile_unknown(
                submission, job, at=at, note=_description_conflict_label()
            )
            return
        attempt = _build_attempt(
            submission, AttemptKind.RECONCILE, AttemptOutcome.SUCCEEDED,
            started_at=started_at, finished_at=at,
        )
        final_submission = submission.reconcile_succeeded(attempt)
        final_job = job.succeed(at=at)
        self._store.finalize_execution(submission=final_submission, job=final_job)

    def _finalize_reconcile_failure(
        self, submission: Submission, job: Job, *, at: datetime, exc: BaseException
    ) -> None:
        """查询失败不能推翻原 UNKNOWN 发送；保留其未知占用。"""
        latest_send = next((row for row in reversed(submission.attempts)
                            if row.kind is AttemptKind.SEND), None)
        if latest_send is not None and latest_send.outcome is AttemptOutcome.UNKNOWN:
            self._finalize_reconcile_unknown(
                submission, job, at=at,
                note="read-only query failed; original send outcome remains unknown",
            )
            return
        decision = classify_execution_failure(exc)
        started_at = job.started_at if job.started_at is not None else at
        if decision.outcome is AttemptOutcome.FAILED:
            attempt = _build_attempt(
                submission, AttemptKind.RECONCILE, AttemptOutcome.FAILED,
                started_at=started_at, finished_at=at,
                error=decision.error, note=decision.note,
            )
            final_submission = submission.reconcile_failed(attempt)
            mark_failure(unknown=False)
            final_job = job.fail(at=at)
            self._store.finalize_execution(submission=final_submission, job=final_job)
            return
        # 不确定（超时/断线等）：无法确认 → 人工复核；Job UNKNOWN（不重试）。
        self._finalize_reconcile_unknown(submission, job, at=at, note=decision.note)

    def _finalize_reconcile_unknown(
        self, submission: Submission, job: Job, *, at: datetime, note: str | None
    ) -> None:
        attempt = _build_attempt(
            submission, AttemptKind.RECONCILE, AttemptOutcome.UNKNOWN,
            started_at=job.started_at if job.started_at is not None else at,
            finished_at=at,
            uncertain_reason=UncertainReason.RECONCILE_UNRESOLVED,
            note=note,
        )
        final_submission = submission.needs_review(
            reason=_needs_review_unresolved_label(), attempt=attempt, at=at
        )
        mark_failure(unknown=True)
        final_job = job.mark_unknown(at=at)
        self._store.finalize_execution(submission=final_submission, job=final_job)

    # ------------------------------------------------------------ 内部

    @staticmethod
    def _description_compilable(plan: ListingPlan) -> bool:
        """Item POST 前验证：已确认描述可否编译为渠道纯文本 / 冻结 payload。

        非空描述经 :func:`normalize_description_plain_text` + :func:
        `build_description_payload` 必须成功；空描述视为无需描述（可发布）。
        """
        try:
            source_text = plan_description_source_text(plan)
            # Keep this preflight normalization probe explicit: failures must stop the
            # item POST before the actual frozen description step is queued.
            text = normalize_description_plain_text(source_text)
            if not text:
                return True
            build_description_payload(source_text)
            return True
        except Exception:  # noqa: BLE001 —— 任何不可编译都 fail-closed
            return False

    @staticmethod
    def _adapter_supports_description(adapter: object) -> bool:
        """渠道 Adapter 是否支持描述独立读写（能力探测，不触发调用）。

        Bridge 暴露 ``supports_description`` 属性（转发被包装 Adapter 的能力）；
        裸 Adapter 直接用方法面探测。未声明的渠道（如 Paris、测试 fake）一律视为
        不支持：发布成功时**不**生成描述步骤，行为与修复前一致。
        """
        flag = getattr(adapter, "supports_description", None)
        if isinstance(flag, bool):
            return flag
        return all(
            callable(getattr(adapter, name, None))
            for name in ("write_description", "read_description")
        )

    def _write_description(
        self,
        adapter: ChannelAdapter,
        account: ChannelAccount,
        listing: ChannelListing,
        submission: Submission,
    ) -> DescriptionWriteResult:
        """执行描述写步骤（仅经 Adapter 描述方法面；不触 Item/价格/库存）。"""
        if not self._adapter_supports_description(adapter):
            raise InvalidStateError(
                "the channel adapter does not support description writes",
                details={"field": "adapter", "reason": "description_unsupported"},
            )
        writer = getattr(adapter, "write_description", None)
        return writer(account, listing, submission.payload)

    def _build_description_step(
        self,
        submission: Submission,
        plan: ListingPlan | None,
        listing: ChannelListing,
        ctx: ExecutionContext,
        *,
        at: datetime,
    ) -> tuple[Submission, Job] | None:
        """在 publish 成功时构建独立描述步骤（纯派生；失败返回 None 绝不回滚）。

        只采用**已确认计划**的冻结文案（计划仅在 draft 可编辑），Worker 不重读
        草稿；已确认为空描述 → 不生成写步骤（发布成功即完成）。构造校验失败（数据
        漂移、渠道不支持等）一律返回 ``None``：item 已创建，外部 ID/占用必须先安全
        落库，描述缺失由显式补齐入口恢复。
        """
        if submission.operation is not SubmissionOperation.PUBLISH:
            return None
        if not isinstance(plan, ListingPlan) or plan.status is not ListingPlanStatus.CONFIRMED:
            return None
        if not self._adapter_supports_description(self._adapters.get(submission.channel)):
            return None
        try:
            return build_description_step(
                publish_submission=submission,
                plan=plan,
                listing=listing,
                created_by=ctx.actor,
                at=at,
                sequence=0,
            )
        except Exception:  # noqa: BLE001 —— 描述步骤失败绝不影响 item 创建落库
            return None

    def _adapter_for(self, channel: Channel) -> ChannelAdapter:
        adapter = self._adapters.get(channel)
        if adapter is None:
            raise InvalidStateError(
                "no channel adapter is configured for this channel",
                details={"field": "channel", "reason": "configuration_error"},
            )
        return adapter
