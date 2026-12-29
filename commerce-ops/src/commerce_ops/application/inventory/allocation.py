"""渠道占用、不确定结果与对账合同。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

from commerce_ops.application.contracts import InvalidStateError

from .contracts import (
    _clean_identity_token,
    _clean_reference_pair,
    _clean_required_reason,
    _invalid,
    _normalize_datetime,
    _require_int,
)


def _state(field: str, reason: str, message: str) -> InvalidStateError:
    """状态不变量失败：只携带 field + 稳定 reason，不回显输入值。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _require_nonzero_int(value: object, *, field: str) -> int:
    """整数归一化且不得为 0（拒绝 bool；变更/步骤必须真的改变数量）。"""
    number = _require_int(value, field=field)
    if number == 0:
        raise _invalid(field, "zero_delta", f"{field} must not be zero")
    return number


def _clean_allocation_rows(value: object, *, internal_sku: str, field: str = "allocations") -> tuple[ChannelAllocation, ...]:
    """把某 SKU 的占用行集合防御复制为 tuple（允许空；拒绝文本/字节序列）。

    每一行必须是 ``ChannelAllocation`` 且 ``internal_sku`` 与本 SKU 一致；
    同一 (sku, channel_account_key) 不得重复出现（身份唯一）。
    """
    if isinstance(value, (str, bytes, bytearray)):
        raise _invalid(field, "invalid_type", f"{field} must be a sequence of allocations")
    if not isinstance(value, Sequence):
        raise _invalid(field, "invalid_type", f"{field} must be a sequence of allocations")
    items = tuple(value)
    for item in items:
        if not isinstance(item, ChannelAllocation):
            raise _invalid(field, "invalid_type", f"{field} must only contain ChannelAllocation values")
        if item.internal_sku != internal_sku:
            raise _invalid(field, "sku_mismatch", "every allocation must belong to the same internal_sku")
    seen: set[str] = set()
    for item in items:
        if item.channel_account_key in seen:
            raise _invalid(field, "duplicate_channel", "a channel account may appear at most once per SKU")
        seen.add(item.channel_account_key)
    return items


# --------------------------------------------------------------------------
# 固定枚举 token（只增不改；首版只启用下列成员；parse 精确匹配）
# --------------------------------------------------------------------------


class ChannelMutationOutcome(StrEnum):
    """渠道平台对一次占用变更请求的结果（稳定机器 token，只增不改）。

    - ``confirmed``：平台确认按请求应用（本地 confirmed 才可改变）。
    - ``unknown``：结果不确定（超时/断线/响应丢失/无法解析），本地按安全占用
      处理，禁止自动释放/自动重发，只能显式对账。
    - ``failed``：平台明确拒绝/失败，占用零变化（失败保留原占用）。
    """

    CONFIRMED = "confirmed"
    UNKNOWN = "unknown"
    FAILED = "failed"

    @classmethod
    def parse(cls, token: object) -> "ChannelMutationOutcome":
        """解析结果 token（精确匹配，不 trim、不归一化；不回显输入值）。"""
        if isinstance(token, cls):
            return token
        if not isinstance(token, str):
            raise _invalid(
                "outcome", "invalid_type", "outcome must be a ChannelMutationOutcome member or value string"
            )
        try:
            return cls(token)
        except ValueError as exc:
            raise _invalid("outcome", "invalid_outcome", "unknown channel mutation outcome") from exc


class OccupancyChangeStatus(StrEnum):
    """单渠道占用变更计划的状态（稳定机器 token，只增不改）。

    占用语义：**DRAFT / CONFIRMED / QUEUED / CANCELLED 不占用库存**；只有平台
    确认成功后（``apply_outcome``，结果 CONFIRMED）才改变本地 confirmed。
    结果 UNKNOWN / FAILED 也是"计划状态"，不承载占用数值本身——占用数值由
    ``occupancy_effect_for_outcome`` 独立、确定性地推导。
    """

    DRAFT = "draft"
    CONFIRMED = "confirmed"
    QUEUED = "queued"
    RESERVED = "reserved"
    CANCELLED = "cancelled"
    SUCCEEDED = "succeeded"
    UNKNOWN = "unknown"
    FAILED = "failed"
    NEEDS_REVIEW = "needs_review"
    RELEASED_NO_SIDE_EFFECT = "released_no_side_effect"

    @classmethod
    def parse(cls, token: object) -> "OccupancyChangeStatus":
        """解析计划状态 token（精确匹配；不回显输入值）。"""
        if isinstance(token, cls):
            return token
        if not isinstance(token, str):
            raise _invalid(
                "status", "invalid_type", "status must be an OccupancyChangeStatus member or value string"
            )
        try:
            return cls(token)
        except ValueError as exc:
            raise _invalid("status", "invalid_change_status", "unknown occupancy change status") from exc


@dataclass(frozen=True, slots=True)
class ChannelAllocation:
    """渠道占用行（frozen+slots 不可变 DTO；构造即校验）。

    ``(internal_sku, channel_account_key)`` 是唯一身份：同一对只能存在一行，不随
    quantity 变化产生新身份。``confirmed_quantity`` = 渠道平台**已确认**的占用；
    ``unknown_exposure_quantity`` = 结果未确认的**安全暴露**占用（如发布请求超时/
    响应丢失，渠道可能已生效）。两者都是非负整数（拒绝 bool 冒充）。

    语义约束（由本模块纯校验函数与后续 Repository 保证）：

    - UNKNOWN 暴露量**不是可释放库存**：本地释放只能针对 ``confirmed``，且只有
      渠道确认后才改变本地 ``confirmed``（``validate_release_quantity``）。
    - ``unknown_exposure_quantity`` 只能因增方向 UNKNOWN 结果增加，或因显式
      reconcile 转入确定结果 / NEEDS_REVIEW 后由人工动作减少；不存在自动释放路径。
    - 占用行本身不承载价格/成本/商品 Revision，也不解析 ``internal_sku``。
    """

    internal_sku: str
    channel_account_key: str
    confirmed_quantity: int = 0
    unknown_exposure_quantity: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "internal_sku", _clean_identity_token(self.internal_sku, field="internal_sku")
        )
        object.__setattr__(
            self, "channel_account_key", _clean_identity_token(self.channel_account_key, field="channel_account_key")
        )
        object.__setattr__(
            self,
            "confirmed_quantity",
            _require_int(self.confirmed_quantity, field="confirmed_quantity", minimum=0),
        )
        object.__setattr__(
            self,
            "unknown_exposure_quantity",
            _require_int(self.unknown_exposure_quantity, field="unknown_exposure_quantity", minimum=0),
        )

    @property
    def total_exposure_quantity(self) -> int:
        """confirmed + unknown 的总占用暴露（非负整数；UNKNOWN 部分不可释放）。"""
        return self.confirmed_quantity + self.unknown_exposure_quantity


@dataclass(frozen=True, slots=True, init=False)
class AvailabilitySnapshot:
    """SKU 可用量快照（不可变；只经确定性推导构造，构造即校验）。

    由 ``derive_availability_snapshot``（或显式四元组）确定性得到六个值：

    - ``on_hand``：总库存（来自库存账本余额缓存，本模块不承载其来源）。
    - ``confirmed_allocated``：全部渠道行 confirmed 之和。
    - ``unknown_exposure``：全部渠道行 unknown 之和（安全占用，不可发布/不可释放）。
    - ``remaining_publishable``：可继续发布的余量 = ``max(on_hand - confirmed -
      unknown, 0)``。
    - ``shortage``：缺口 = ``max(confirmed + unknown - on_hand, 0)``。
    - ``blocked``：``shortage > 0``（BLOCKED）。历史余额低于占用时超额事实可保存
      并进入 BLOCKED；此后新增/增量占用一律拒绝，但**渠道减量
      是允许的修复路径**。

    一致性不变量（构造器交叉校验，保证派生字段互相自洽）：``blocked`` 当且仅当
    ``shortage > 0``；``shortage == 0`` 时 ``remaining_publishable == on_hand -
    confirmed_allocated - unknown_exposure``；``shortage > 0`` 时
    ``remaining_publishable == 0``。
    """

    internal_sku: str
    on_hand: int
    confirmed_allocated: int
    unknown_exposure: int
    remaining_publishable: int
    shortage: int
    blocked: bool

    def __init__(
        self,
        internal_sku: object,
        on_hand: object,
        confirmed_allocated: object,
        unknown_exposure: object,
    ) -> None:
        sku = _clean_identity_token(internal_sku, field="internal_sku")
        on_hand_int = _require_int(on_hand, field="on_hand", minimum=0)
        confirmed_int = _require_int(confirmed_allocated, field="confirmed_allocated", minimum=0)
        unknown_int = _require_int(unknown_exposure, field="unknown_exposure", minimum=0)
        exposure_total = confirmed_int + unknown_int
        shortage = exposure_total - on_hand_int if exposure_total > on_hand_int else 0
        remaining = on_hand_int - exposure_total if exposure_total <= on_hand_int else 0
        blocked = shortage > 0
        object.__setattr__(self, "internal_sku", sku)
        object.__setattr__(self, "on_hand", on_hand_int)
        object.__setattr__(self, "confirmed_allocated", confirmed_int)
        object.__setattr__(self, "unknown_exposure", unknown_int)
        object.__setattr__(self, "remaining_publishable", remaining)
        object.__setattr__(self, "shortage", shortage)
        object.__setattr__(self, "blocked", blocked)


def derive_availability_snapshot(
    internal_sku: object,
    on_hand: object,
    allocations: object,
) -> AvailabilitySnapshot:
    """从总库存与该 SKU 的全部占用行**确定性**推导可用量快照。

    ``allocations`` 内每一行必须属于同一 ``internal_sku`` 且 (sku, channel) 对
    唯一（否则 ``InvalidArgumentError``，reason ``sku_mismatch``/``duplicate_channel``）；
    允许空序列（SKU 尚无任何渠道占用）。求和与行顺序无关，结果完全确定；纯函数，
    不读状态、无副作用，Repository 读取侧与服务查询共用。
    """
    sku = _clean_identity_token(internal_sku, field="internal_sku")
    on_hand_int = _require_int(on_hand, field="on_hand", minimum=0)
    rows = _clean_allocation_rows(allocations, internal_sku=sku)
    confirmed = sum(row.confirmed_quantity for row in rows)
    unknown = sum(row.unknown_exposure_quantity for row in rows)
    return AvailabilitySnapshot(sku, on_hand_int, confirmed, unknown)


def validate_publish_increment(
    on_hand: object,
    confirmed_allocated: object,
    unknown_exposure: object,
    increment: object,
) -> None:
    """硬约束：新发布/增量不得把 confirmed + unknown 推过总库存。

    参数先做严格整数归一化（拒绝 bool/float/字符串；各量非负、``increment`` 非负）。
    若 ``confirmed_allocated + unknown_exposure + increment > on_hand`` 抛
    ``InvalidStateError``（details ``{field: "increment", reason:
    "would_over_allocate"}``，不回显数值）。发布/占用的 Application Service 与
    Repository 提交（乐观 CAS 复核）共用本函数；**超额的存量事实**（如盘点后
    总库存下降）由快照进入 BLOCKED，但后续任何增量在本函数处一律拒绝；减量/
    释放不经过本函数——走 ``validate_release_quantity``，是 BLOCKED
    的修复入口。
    """
    on_hand_int = _require_int(on_hand, field="on_hand", minimum=0)
    confirmed_int = _require_int(confirmed_allocated, field="confirmed_allocated", minimum=0)
    unknown_int = _require_int(unknown_exposure, field="unknown_exposure", minimum=0)
    increment_int = _require_int(increment, field="increment", minimum=0)
    if confirmed_int + unknown_int + increment_int > on_hand_int:
        raise _state(
            "increment",
            "would_over_allocate",
            "publishing this increment would over-allocate the total inventory",
        )


def validate_release_quantity(allocation: object, release_quantity: object) -> None:
    """本地释放校验：只能释放 ``confirmed``，UNKNOWN 暴露量不是可释放库存。

    - ``release_quantity`` 必须是非负整数（``0`` 为无操作，允许）。
    - 释放量超过 ``confirmed`` 但不超过 ``confirmed + unknown`` →
      ``InvalidStateError``（reason ``unknown_not_releasable``）：请求已经伸入
      UNKNOWN 暴露量，**不得把 UNKNOWN 当可释放库存**。
    - 释放量超过总占用暴露 → ``InvalidStateError``（reason
      ``release_exceeds_allocation``）。
    - 释放量 ≤ ``confirmed`` 时通过：UNKNOWN 存在与否不影响从 confirmed 内释放。
    """
    if not isinstance(allocation, ChannelAllocation):
        raise _invalid("allocation", "invalid_type", "allocation must be a ChannelAllocation")
    amount = _require_int(release_quantity, field="release_quantity", minimum=0)
    if amount <= allocation.confirmed_quantity:
        return
    if amount <= allocation.total_exposure_quantity:
        raise _state(
            "release_quantity",
            "unknown_not_releasable",
            "unknown exposure is not releasable inventory; release may only come from confirmed",
        )
    raise _state(
        "release_quantity",
        "release_exceeds_allocation",
        "release_quantity exceeds the channel allocation total exposure",
    )


# --------------------------------------------------------------------------
# 占用变更（单渠道计划：DRAFT/CONFIRMED/QUEUED 不占用）
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OccupancyEffect:
    """一次渠道结果要求施加到本地占用行的数量效应（不可变；构造即校验）。

    ``confirmed_delta`` 可为负（已确认的释放）；``unknown_delta`` **必须非负**
    （UNKNOWN 暴露量只能增加或经显式 reconcile 减少，不存在普通释放路径——
    reconcile 的算术不经过本 DTO）。本 DTO 由 ``occupancy_effect_for_outcome``
    确定性推导，也允许测试/实现直接构造（仍严格校验类型）。
    """

    confirmed_delta: int
    unknown_delta: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "confirmed_delta", _require_int(self.confirmed_delta, field="confirmed_delta"))
        object.__setattr__(
            self, "unknown_delta", _require_int(self.unknown_delta, field="unknown_delta", minimum=0)
        )


def occupancy_effect_for_outcome(quantity_delta: object, outcome: object) -> OccupancyEffect:
    """结果 → 本地占用效应的**确定性规则**（纯函数，单一事实来源）。

    设 ``d = quantity_delta``（非零整数；正=增占用/发布，负=释放）：

    - 结果 ``confirmed``（平台确认成功）：效应 = ``(d, 0)``——只有渠道确认后才
      改变本地 confirmed（增/减同规则）。
    - 结果 ``unknown`` 且 ``d > 0``：效应 = ``(0, d)``——增方向 UNKNOWN 增加
      安全占用（``unknown_exposure``），**禁止自动释放**。
    - 结果 ``unknown`` 且 ``d < 0``：效应 = ``(0, 0)``——减方向（释放）UNKNOWN
      时本地 confirmed **不变**（渠道可能尚未释放，绝不自动释放），该变更留在
      UNKNOWN 等待显式对账。
    - 结果 ``failed``：效应 = ``(0, 0)``——失败保留原占用（零漂移）。

    任何结果都不会凭空增加总量：增方向必须命中已释放容量（由
    ``validate_reallocation_targets`` / ``validate_publish_increment`` 事前静态
    校验与 Repository 乐观 CAS 保证）。``quantity_delta == 0`` 属编程错误。
    """
    delta = _require_nonzero_int(quantity_delta, field="quantity_delta")
    resolved = ChannelMutationOutcome.parse(outcome)
    if resolved is ChannelMutationOutcome.CONFIRMED:
        return OccupancyEffect(delta, 0)
    if resolved is ChannelMutationOutcome.UNKNOWN and delta > 0:
        return OccupancyEffect(0, delta)
    return OccupancyEffect(0, 0)


def apply_occupancy_effect(allocation: object, effect: object) -> ChannelAllocation:
    """把数量效应施加到占用行，返回新行（原行不可变）。

    - ``effect`` 必须是 ``OccupancyEffect``；行与效应是纯数量运算，身份不变。
    - 结果 confirmed / unknown 不得为负（``InvalidStateError``，reason
      ``negative_confirmed`` / ``negative_unknown_exposure``）。
    - ``unknown_delta < 0`` 一律拒绝（reason ``unknown_cannot_be_released``）：
      UNKNOWN 暴露量只能经显式 reconcile 减少，普通效应不得携带负 unknown。
    - 本函数只保证行内非负；confirmed+unknown ≤ 总库存的硬约束由
      ``validate_publish_increment`` 与 Repository CAS 在提交侧保证。
    """
    if not isinstance(allocation, ChannelAllocation):
        raise _invalid("allocation", "invalid_type", "allocation must be a ChannelAllocation")
    if not isinstance(effect, OccupancyEffect):
        raise _invalid("effect", "invalid_type", "effect must be an OccupancyEffect")
    confirmed = allocation.confirmed_quantity + effect.confirmed_delta
    unknown = allocation.unknown_exposure_quantity + effect.unknown_delta
    if unknown < allocation.unknown_exposure_quantity:
        raise _state(
            "unknown_exposure_quantity",
            "unknown_cannot_be_released",
            "unknown exposure may only be reduced by an explicit reconcile",
        )
    if confirmed < 0:
        raise _state(
            "confirmed_quantity",
            "negative_confirmed",
            "an occupancy effect must not drive confirmed_quantity negative",
        )
    if unknown < 0:
        raise _state(
            "unknown_exposure_quantity",
            "negative_unknown_exposure",
            "an occupancy effect must not drive unknown exposure negative",
        )
    return ChannelAllocation(
        internal_sku=allocation.internal_sku,
        channel_account_key=allocation.channel_account_key,
        confirmed_quantity=confirmed,
        unknown_exposure_quantity=unknown,
    )


@dataclass(frozen=True, slots=True)
class OccupancyChange:
    """单渠道占用变更计划/记录（frozen+slots 不可变 DTO；构造即校验）。

    语义：对 ``(internal_sku, channel_account_key)`` 的一次**目标数量变更**
    （``quantity_delta`` 非零：正=增占用，负=释放）。``status`` 描述计划生命周期
    （见 ``OccupancyChangeStatus``）；**占用数值不受计划状态影响**，只由渠道结果
    经 ``occupancy_effect_for_outcome`` 推导、``apply_outcome`` 一次性施加。
    ``operation_id`` 供与所属业务操作（如人工发布）共享幂等身份。

    未生效状态（DRAFT/CONFIRMED/QUEUED）与 CANCELLED **不占用也不释放**库存；
    取消只能发生在三态未发送前（``cancel_change``），已产生结果的计划不可取消。
    """

    change_id: str
    operation_id: str
    internal_sku: str
    channel_account_key: str
    quantity_delta: int
    status: OccupancyChangeStatus = OccupancyChangeStatus.DRAFT

    def __post_init__(self) -> None:
        object.__setattr__(self, "change_id", _clean_identity_token(self.change_id, field="change_id"))
        object.__setattr__(self, "operation_id", _clean_identity_token(self.operation_id, field="operation_id"))
        object.__setattr__(self, "internal_sku", _clean_identity_token(self.internal_sku, field="internal_sku"))
        object.__setattr__(
            self, "channel_account_key", _clean_identity_token(self.channel_account_key, field="channel_account_key")
        )
        object.__setattr__(self, "quantity_delta", _require_nonzero_int(self.quantity_delta, field="quantity_delta"))
        object.__setattr__(self, "status", OccupancyChangeStatus.parse(self.status))


# 单渠道占用变更计划状态迁移全表（只增不改；部分边只能由专用函数触发）：
#   DRAFT → CONFIRMED / CANCELLED
#   CONFIRMED → QUEUED / CANCELLED
#   QUEUED → SUCCEEDED / UNKNOWN / FAILED / CANCELLED（结果边只能经 apply_outcome）
#   UNKNOWN → SUCCEEDED / FAILED / NEEDS_REVIEW（只能经显式 reconcile_change）
#   其余（SUCCEEDED / FAILED / CANCELLED / NEEDS_REVIEW）为终止态，无出边；
#   UNKNOWN → QUEUED 等任何“重发”边**不存在**（禁止自动重发）。
_OCCUPANCY_CHANGE_TRANSITIONS: dict[OccupancyChangeStatus, frozenset[OccupancyChangeStatus]] = {
    OccupancyChangeStatus.DRAFT: frozenset(
        {OccupancyChangeStatus.CONFIRMED, OccupancyChangeStatus.CANCELLED}
    ),
    OccupancyChangeStatus.CONFIRMED: frozenset(
        {OccupancyChangeStatus.QUEUED, OccupancyChangeStatus.CANCELLED}
    ),
    OccupancyChangeStatus.QUEUED: frozenset(
        {
            OccupancyChangeStatus.SUCCEEDED,
            OccupancyChangeStatus.UNKNOWN,
            OccupancyChangeStatus.FAILED,
            OccupancyChangeStatus.CANCELLED,
            OccupancyChangeStatus.RESERVED,
        }
    ),
    OccupancyChangeStatus.RESERVED: frozenset({
        OccupancyChangeStatus.SUCCEEDED,
        OccupancyChangeStatus.UNKNOWN,
        OccupancyChangeStatus.RELEASED_NO_SIDE_EFFECT,
    }),
    OccupancyChangeStatus.UNKNOWN: frozenset(
        {
            OccupancyChangeStatus.SUCCEEDED,
            OccupancyChangeStatus.FAILED,
            OccupancyChangeStatus.NEEDS_REVIEW,
        }
    ),
    OccupancyChangeStatus.SUCCEEDED: frozenset(),
    OccupancyChangeStatus.FAILED: frozenset(),
    OccupancyChangeStatus.CANCELLED: frozenset(),
    OccupancyChangeStatus.NEEDS_REVIEW: frozenset(),
    OccupancyChangeStatus.RELEASED_NO_SIDE_EFFECT: frozenset(),
}


def validate_occupancy_change_transition(current: object, target: object) -> None:
    """占用变更计划状态迁移校验（纯函数；全表见模块常量）。

    合法边之外一律 ``InvalidStateError``（reason ``invalid_transition``）。注意
    UNKNOWN 的三个出边只能由 ``reconcile_change`` 触发（reconcile 会同时处理
    占用算术）；QUEUED 的三个结果边只能由 ``apply_outcome`` 触发。
    """
    resolved_current = OccupancyChangeStatus.parse(current)
    resolved_target = OccupancyChangeStatus.parse(target)
    if resolved_target not in _OCCUPANCY_CHANGE_TRANSITIONS[resolved_current]:
        raise _state(
            "status",
            "invalid_transition",
            "this occupancy change status transition is not allowed",
        )


def transition_change(change: object, target: object) -> OccupancyChange:
    """执行**占用中性**的迁移（确认/入队/取消），返回新计划（原计划不可变）。

    支持：``DRAFT → CONFIRMED``、``CONFIRMED → QUEUED``、
    ``DRAFT/CONFIRMED/QUEUED → CANCELLED``。其余合法但需专用函数的边
    （QUEUED 结果边、UNKNOWN reconcile 边）经本函数调用一律
    ``InvalidStateError``（reason ``dedicated_transition_required``）；
    表外非法迁移 reason ``invalid_transition``。这些状态迁移本身**不占用也不释放**
    库存（未生效态不占用；取消未发送请求不产生占用）。
    """
    if not isinstance(change, OccupancyChange):
        raise _invalid("change", "invalid_type", "change must be an OccupancyChange")
    resolved_target = OccupancyChangeStatus.parse(target)
    resolved_current = change.status
    if resolved_target not in _OCCUPANCY_CHANGE_TRANSITIONS[resolved_current]:
        raise _state(
            "status",
            "invalid_transition",
            "this occupancy change status transition is not allowed",
        )
    if resolved_current in (OccupancyChangeStatus.UNKNOWN,):
        raise _state(
            "status",
            "reconcile_required",
            "an UNKNOWN change can only move through an explicit reconcile",
        )
    if resolved_target in (
        OccupancyChangeStatus.SUCCEEDED,
        OccupancyChangeStatus.UNKNOWN,
        OccupancyChangeStatus.FAILED,
        OccupancyChangeStatus.NEEDS_REVIEW,
    ):
        raise _state(
            "status",
            "dedicated_transition_required",
            "outcome and reconcile transitions must go through apply_outcome or reconcile_change",
        )
    return replace(change, status=resolved_target)


def cancel_change(change: object) -> OccupancyChange:
    """取消**未发送**的占用变更计划（DRAFT/CONFIRMED/QUEUED → CANCELLED）。

    取消不产生任何占用变化（未生效态本来就不占用）。已产生结果
    （SUCCEEDED/UNKNOWN/FAILED）或已进入 NEEDS_REVIEW 的计划不可取消
    （``InvalidStateError``，reason ``invalid_transition``）——UNKNOWN 只能经
    reconcile，不能被“取消”掉。
    """
    return transition_change(change, OccupancyChangeStatus.CANCELLED)


def apply_outcome(
    change: object,
    allocation: object,
    outcome: object,
) -> tuple[OccupancyChange, ChannelAllocation]:
    """渠道平台结果 → 施加本地占用效应并推进计划状态（一次性、纯函数）。

    前置：计划必须处于 ``QUEUED``（已发出等待结果）；行身份必须与计划一致。

    - 结果 ``confirmed`` → 施加 ``(d, 0)``，计划 → SUCCEEDED（只有平台确认成功
      后才增加/减少本地 confirmed）。
    - 结果 ``unknown`` → ``d > 0`` 施加 ``(0, d)``（安全占用），``d < 0`` 施加
      ``(0, 0)``（本地不变）；计划 → UNKNOWN（禁止自动释放/自动重发）。
    - 结果 ``failed`` → 施加 ``(0, 0)``（失败保留原占用），计划 → FAILED。

    返回 ``(新计划, 新占用行)``；调用方随后把两者原子落库（Repository CAS）。
    """
    if not isinstance(change, OccupancyChange):
        raise _invalid("change", "invalid_type", "change must be an OccupancyChange")
    if not isinstance(allocation, ChannelAllocation):
        raise _invalid("allocation", "invalid_type", "allocation must be a ChannelAllocation")
    resolved = ChannelMutationOutcome.parse(outcome)
    if change.status is not OccupancyChangeStatus.QUEUED:
        raise _state(
            "status",
            "outcome_requires_queued",
            "a channel outcome may only be applied to a QUEUED occupancy change",
        )
    if (
        allocation.internal_sku != change.internal_sku
        or allocation.channel_account_key != change.channel_account_key
    ):
        raise _state(
            "allocation",
            "row_identity_mismatch",
            "the allocation row must match the occupancy change identity",
        )
    effect = occupancy_effect_for_outcome(change.quantity_delta, resolved)
    resulting_row = apply_occupancy_effect(allocation, effect)
    status = {
        ChannelMutationOutcome.CONFIRMED: OccupancyChangeStatus.SUCCEEDED,
        ChannelMutationOutcome.UNKNOWN: OccupancyChangeStatus.UNKNOWN,
        ChannelMutationOutcome.FAILED: OccupancyChangeStatus.FAILED,
    }[resolved]
    return replace(change, status=status), resulting_row


def reconcile_change(
    change: object,
    allocation: object,
    outcome: object,
) -> tuple[OccupancyChange, ChannelAllocation]:
    """**显式对账** UNKNOWN 占用变更（唯一合法离开 UNKNOWN 的入口之一）。

    前置：计划状态必须是 ``UNKNOWN``（否则 ``InvalidStateError``，reason
    ``reconcile_requires_unknown``）；行身份与计划一致。对账是显式人工/受控同步
    动作，**机器内不存在自动重发或自动释放**：

    - 结果 ``confirmed``（对账确认按计划生效）：``d > 0`` 把同量安全占用转入
      confirmed（``unknown -= d, confirmed += d``，要求现有 unknown ≥ d，否则
      reason ``exposure_mismatch``）；``d < 0`` 释放已确认占用
      （``confirmed += d``，要求 confirmed ≥ -d，否则 reason ``confirmed_mismatch``）。
      计划 → SUCCEEDED（确定结果）。
    - 结果 ``unknown`` / ``failed``（仍无法确定 / 确认未按计划生效）：占用行
      **不变**（保守保留，绝不自动释放、绝不自动重发），计划 → NEEDS_REVIEW
      等待人工决定（修改目标/补货/取消由后续 Service 提供确定性语义）。
    """
    if not isinstance(change, OccupancyChange):
        raise _invalid("change", "invalid_type", "change must be an OccupancyChange")
    if not isinstance(allocation, ChannelAllocation):
        raise _invalid("allocation", "invalid_type", "allocation must be a ChannelAllocation")
    resolved = ChannelMutationOutcome.parse(outcome)
    if change.status is not OccupancyChangeStatus.UNKNOWN:
        raise _state(
            "status",
            "reconcile_requires_unknown",
            "only an UNKNOWN occupancy change may be reconciled",
        )
    if (
        allocation.internal_sku != change.internal_sku
        or allocation.channel_account_key != change.channel_account_key
    ):
        raise _state(
            "allocation",
            "row_identity_mismatch",
            "the allocation row must match the occupancy change identity",
        )
    delta = change.quantity_delta
    if resolved is ChannelMutationOutcome.UNKNOWN or resolved is ChannelMutationOutcome.FAILED:
        return replace(change, status=OccupancyChangeStatus.NEEDS_REVIEW), allocation
    # 结果 confirmed：按方向把该变更转入确定结果。
    if delta > 0:
        if allocation.unknown_exposure_quantity < delta:
            raise _state(
                "unknown_exposure_quantity",
                "exposure_mismatch",
                "reconcile cannot confirm more than the recorded unknown exposure",
            )
        resulting_row = ChannelAllocation(
            internal_sku=allocation.internal_sku,
            channel_account_key=allocation.channel_account_key,
            confirmed_quantity=allocation.confirmed_quantity + delta,
            unknown_exposure_quantity=allocation.unknown_exposure_quantity - delta,
        )
    else:
        if allocation.confirmed_quantity < -delta:
            raise _state(
                "confirmed_quantity",
                "confirmed_mismatch",
                "reconcile cannot release more than the recorded confirmed quantity",
            )
        resulting_row = ChannelAllocation(
            internal_sku=allocation.internal_sku,
            channel_account_key=allocation.channel_account_key,
            confirmed_quantity=allocation.confirmed_quantity + delta,
            unknown_exposure_quantity=allocation.unknown_exposure_quantity,
        )
    return replace(change, status=OccupancyChangeStatus.SUCCEEDED), resulting_row


# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class ChannelQuantityChangeRequest:
    """发给渠道平台的一次占用数量变更请求（不可变；构造即校验）。

    只携带渠道侧身份：``channel_account_key``（账号）+ ``channel_reference``
    （渠道对外引用，如 Listing/Item，由账号/适配器映射到内部占用；本模块不解析、
    不承载 ``internal_sku``——内部键绝不外发）。``quantity_delta`` 非零（正=增
    占用，负=释放）；``operation_id`` / ``idempotency_key`` / ``occurred_at`` /
    ``reason`` 提供操作级幂等与审计身份。
    """

    operation_id: str
    channel_account_key: str
    channel_reference: str
    quantity_delta: int
    idempotency_key: str
    occurred_at: datetime
    reason: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "operation_id", _clean_identity_token(self.operation_id, field="operation_id"))
        object.__setattr__(
            self, "channel_account_key", _clean_identity_token(self.channel_account_key, field="channel_account_key")
        )
        object.__setattr__(
            self, "channel_reference", _clean_identity_token(self.channel_reference, field="channel_reference")
        )
        object.__setattr__(self, "quantity_delta", _require_nonzero_int(self.quantity_delta, field="quantity_delta"))
        object.__setattr__(
            self, "idempotency_key", _clean_identity_token(self.idempotency_key, field="idempotency_key")
        )
        object.__setattr__(self, "occurred_at", _normalize_datetime(self.occurred_at, field="occurred_at"))
        object.__setattr__(self, "reason", _clean_required_reason(self.reason))


@dataclass(frozen=True, slots=True)
class ChannelQuantityChangeResult:
    """渠道平台对占用变更请求的结果（不可变；构造即校验）。

    ``outcome`` ∈ {``confirmed``, ``unknown``, ``failed``}（见
    ``ChannelMutationOutcome``）；结果回显请求的渠道侧身份与幂等键供关联，**不**
    携带内部 SKU、价格、payload 或 secret。
    """

    operation_id: str
    channel_account_key: str
    channel_reference: str
    idempotency_key: str
    outcome: ChannelMutationOutcome
    occurred_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "operation_id", _clean_identity_token(self.operation_id, field="operation_id"))
        object.__setattr__(
            self, "channel_account_key", _clean_identity_token(self.channel_account_key, field="channel_account_key")
        )
        object.__setattr__(
            self, "channel_reference", _clean_identity_token(self.channel_reference, field="channel_reference")
        )
        object.__setattr__(
            self, "idempotency_key", _clean_identity_token(self.idempotency_key, field="idempotency_key")
        )
        object.__setattr__(self, "outcome", ChannelMutationOutcome.parse(self.outcome))
        object.__setattr__(self, "occurred_at", _normalize_datetime(self.occurred_at, field="occurred_at"))


@dataclass(frozen=True, slots=True)
class ReconcileEvidence:
    """一次显式对账的证据记录（追加式；不可变；构造即校验）。

    对账是人工/受控渠道同步对 UNKNOWN 的显式处理，本证据行供 Repository 追加
    持久化与审计。``outcome`` 复用 ``ChannelMutationOutcome``：``confirmed`` =
    确认按计划生效；``unknown`` = 仍无法确定（→ NEEDS_REVIEW）；``failed`` =
    确认未按计划生效（→ NEEDS_REVIEW，人工决定）。``reference_type`` /
    ``reference_id`` 可选引用（成对出现，如指向某 ``OccupancyChange``）。本 DTO 不承载价格/成本/商品 Revision，也不解析 ``internal_sku``。
    """

    reconcile_id: str
    internal_sku: str
    channel_account_key: str
    outcome: ChannelMutationOutcome
    reason: str
    actor_id: str
    occurred_at: datetime
    reference_type: str | None = None
    reference_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reconcile_id", _clean_identity_token(self.reconcile_id, field="reconcile_id"))
        object.__setattr__(self, "internal_sku", _clean_identity_token(self.internal_sku, field="internal_sku"))
        object.__setattr__(
            self, "channel_account_key", _clean_identity_token(self.channel_account_key, field="channel_account_key")
        )
        object.__setattr__(self, "outcome", ChannelMutationOutcome.parse(self.outcome))
        object.__setattr__(self, "reason", _clean_required_reason(self.reason))
        object.__setattr__(self, "actor_id", _clean_identity_token(self.actor_id, field="actor_id"))
        object.__setattr__(self, "occurred_at", _normalize_datetime(self.occurred_at, field="occurred_at"))
        ref_type, ref_id = _clean_reference_pair(self.reference_type, self.reference_id)
        object.__setattr__(self, "reference_type", ref_type)
        object.__setattr__(self, "reference_id", ref_id)


# --------------------------------------------------------------------------
# Repository / ChannelMutation Port（只冻结契约；无任何实现/IO）
# --------------------------------------------------------------------------


@runtime_checkable
class ChannelAllocationRepository(Protocol):
    """渠道占用行存储 Port（窄最小面；无 update/delete/overwrite）。

    读取侧：按 (internal_sku, channel_account_key) 精确读取与按 SKU 批量读取
    （返回按 ``channel_account_key`` 升序的确定性序列；缺失行用 None/空表示）。
    写入侧：``commit_change`` 原子地把一次占用变更记录（追加/状态迁移）与结果
    占用行落为同一事务；幂等（同 ``change_id`` + ``operation_id`` 且内容一致的重放
    返回成功不重复写，身份漂移稳定冲突）。实现层必须以乐观 CAS 复核
    ``validate_publish_increment`` 的硬约束：同一 SKU 的并发增量竞争最后库存时
    最多一个成功，冲突抛 ``ConflictError``；读取遇到损坏枚举/负数/余额不一致
    fail-closed，不泄露 SQL/路径。本 Port 不暴露事务细节给 Web/CLI（V2 2.2）。
    """

    def get_allocation(self, internal_sku: str, channel_account_key: str) -> ChannelAllocation | None:
        """按 (internal_sku, channel_account_key) 精确返回占用行；无行返回 None。

        读取把 internal_sku 当不透明键使用，不解析 SKU 字符串；非法键形态抛
        ``InvalidArgumentError``。
        """
        ...

    def get_allocations(self, internal_sku: str) -> Sequence[ChannelAllocation]:
        """返回该 SKU 的全部占用行（按 ``channel_account_key`` 升序，确定性）。

        SKU 无任何占用行时返回空序列；非法键形态抛 ``InvalidArgumentError``。
        """
        ...

    def commit_change(self, change: OccupancyChange, resulting: ChannelAllocation) -> None:
        """原子提交一次占用变更（记录 + 结果占用行，见类 docstring 约定）。

        ``resulting`` 为调用方经纯函数（``apply_outcome`` / ``reconcile_change``）
        计算好的目标行；实现按 (internal_sku, channel_account_key) 幂等落库并校验
        硬约束与并发冲突。同 ``change_id`` 内容不同/身份漂移 → ``ConflictError``。
        """
        ...


@runtime_checkable
class ReconciliationRepository(Protocol):
    """对账证据存储 Port（**纯追加式**；无 update/delete/overwrite）。

    ``append`` 追加一条不可变证据；同 ``reconcile_id`` 且内容一致的重放幂等返回，
    内容不同 → ``ConflictError``。``list`` 返回该 SKU+渠道的证据历史，按
    ``occurred_at`` 升序、同刻按 ``reconcile_id`` 升序（确定性）；读取不修改任何行。
    """

    def append(self, evidence: ReconcileEvidence) -> None:
        """追加一条对账证据（追加式；幂等约定见类 docstring）。"""
        ...

    def list(self, internal_sku: str, channel_account_key: str) -> Sequence[ReconcileEvidence]:
        """返回该 SKU+渠道的对账证据历史（occurred_at 升序，确定性排序）。"""
        ...


@runtime_checkable
class ChannelMutationPort(Protocol):
    """渠道数量变更 Port（由渠道 Adapter 实现，Application 依赖本 Protocol）。

    把一次占用数量变更请求发给对应渠道平台并返回确定性结果；**实现不得解析
    internal_sku**（请求内本就不含内部键），不得把 secret/内部 payload 写回结果。
    结果语义见 ``ChannelMutationOutcome``：超时/断线/响应丢失/解析失败 → ``unknown``
    （禁止自动重发，由上层显式对账）。具体渠道 SDK/HTTP 属于 Adapter 层（S6），
    本模块只冻结形状与错误边界。
    """

    def request_quantity_change(
        self, request: ChannelQuantityChangeRequest
    ) -> ChannelQuantityChangeResult:
        """发送一次占用数量变更并返回平台结果（可能抛渠道映射后的领域错误）。"""
        ...
