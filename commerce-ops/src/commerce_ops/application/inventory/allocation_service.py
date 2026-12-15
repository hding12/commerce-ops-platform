"""库存可用量 / 渠道占用查询与安全重分配 Application Service（S5-02C）。

在已冻结 S5-02A 合同（``inventory.allocation``：ChannelAllocation /
AvailabilitySnapshot / OccupancyChange / ReallocationPlan 状态机 + 纯校验推导 +
``ChannelAllocationRepository`` / ``ReconciliationRepository`` /
``ChannelMutationPort`` Port）之上，冻结 **Web/CLI/Worker 唯一可消费**的窄查询服务
与命令服务；三个入口只经本服务使用存储，从不直接操作 Repository、也不直接调用具体
渠道 Adapter（V2 2.2）。本模块**不复制、不重写**任何已冻结的合同校验/推导逻辑，
不做任何存储/渠道/网络 IO：

- 依赖只包括：S5-02A/S5-01A 冻结合同与 Port、S5-01C 已冻结的
  ``InventoryWriteGate`` 等价窄 Port（``inventory.service``）、既有
  ``SkuRegistryPort`` / ``InventoryLedgerRepository``、以及**本模块声明的窄存储
  Port ``ReallocationStore``**（真实实现 = S5-02B 统一 SQLite Repository，实现层
  必须同时满足冻结的 ``ChannelAllocationRepository`` 合同语义；本模块只依赖
  Protocol，不导入 SQLite / Files / FastAPI / Web / CLI / AI / 渠道 Adapter / 锁 /
  时钟 / 路径 / 环境变量）。
- **渠道 IO 纪律**：本服务**永不调用 ``ChannelMutationPort``**、不在任何调用中持锁
  或同步等待渠道。每步执行只经 ``ReallocationStore.enqueue_step`` 持久化一条
  QUEUED ``OccupancyChange`` 命令（含确定性 ``change_id``），由后续 Worker/渠道
  Job 机制领取发送（S6），结果再经 ``record_step_outcome`` / 显式对账回灌。
- **AI 不参与数量/成本/分配/执行决定**（V2 18.2）；所有数量、目标与结果都来自
  请求/渠道结果/纯函数推导，服务不推断数值、不读时钟、不生成随机/时间 ID。
- 公开错误纪律与 S5-01C 一致：message 静态文本、details 只含固定 ``field`` +
  稳定 ``reason``，**永不回显输入值**（身份/数量/原因都不进公开输出）。

角色与边界（全部继承 S5-02A 语义，见 ``inventory.allocation`` docstring）：

- 只读查询要求 ``Capability.READ``（Viewer 可调用），按 Product/SKU 返回当前
  总库存（账本余额缓存；未开户 = 0 库存语义）、confirmed / unknown 占用、剩余
  可发布、缺口、是否 BLOCKED、涉及渠道账号与各账号的对账历史时间；不做任何写。
- 创建/批准/推进/取消重分配计划与显式对账是**写**：要求 ``product.write`` 能力、
  维护只读门禁经 operation token ``inventory.write`` 通过（该 token **不在**
  MAINTENANCE_READ_ONLY_ALLOWLIST 内，维护期由门禁一律拒绝）；请求 ``actor_id`` /
  ``idempotency_key`` 必须与 ``ExecutionContext`` 一致；``reason`` 必填。
- 计划创建/批准前都以**当前**占用行与总库存重新校验目标（冻结
  ``validate_reallocation_targets``）：纯减量/先减后增是 BLOCKED（已超额）的修复
  入口，只要重分配后 confirmed+unknown ≤ on_hand；容量不足（重分配后仍将超额）在
  create/approve 返回**结构化 ``ReallocationBlockedResult``**（非异常），携带当前
  总库存/confirmed/unknown/remaining/本次需要/shortage 与三种确定性修复语义
  （增加总库存 / 降低数量 / 取消计划）。
- 步骤严格先减后增串行：每步只持久化 QUEUED 命令；结果 CONFIRMED 才改变本地
  confirmed；FAILED 保留原占用（零漂移）；UNKNOWN 立即停止后续步骤并禁止释放，
  只能显式 reconcile 继续或进入 NEEDS_REVIEW；任何路径不存在自动重发/自动释放。
- 所有命令方法都是**确定性的、可重放**的：同一输入在已提交状态下重放返回既有
  状态/结果（store 按 plan_id/change_id/内容幂等；冲突/漂移稳定报错），不产生
  重复命令、不重复施加占用效应（**无隐式增量**）。

本模块导出（详见各符号 docstring）：固定 operation token ``ALLOCATION_WRITE_OPERATION``、
修复语义 token ``AllocationRepairOption``、请求/结果 DTO（``CreateReallocationRequest`` /
``ReallocationPlanOperationRequest`` / ``ReconcileReallocationRequest`` /
``ReallocationBlockedResult`` / ``AdvanceReallocationResult`` /
``ReallocationStepOutcomeResult`` / ``ReallocationReconcileResult``）、查询视图
（``SkuAllocationView`` / ``SkuAllocationDetailView``）、存储 Port
``ReallocationStore``、查询/命令服务（``AllocationQueryService`` /
``AllocationCommandService``）。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final, Protocol, runtime_checkable

from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.inventory.allocation import (
    AvailabilitySnapshot,
    ChannelAllocation,
    ChannelMutationOutcome,
    ChannelQuantityChangeResult,
    OccupancyChange,
    OccupancyChangeStatus,
    ReallocationPlan,
    ReallocationStatus,
    ReallocationStep,
    ReconcileEvidence,
    ReconciliationRepository,
    apply_outcome,
    derive_availability_snapshot,
    reconcile_change,
    reconcile_reallocation_step,
    record_reallocation_step_outcome,
    transition_reallocation,
    validate_reallocation_targets,
)
from commerce_ops.application.inventory.contracts import (
    InventoryBalance,
    InventoryLedgerRepository,
    _clean_identity_token,
    _clean_required_reason,
    _invalid,
    _normalize_datetime,
    _require_int,
)
from commerce_ops.application.inventory.service import InventoryWriteGate
from commerce_ops.application.product.sku import (
    SkuAllocationResult,
    SkuAssignment,
    SkuRegistryPort,
)

__all__ = [
    "ALLOCATION_WRITE_OPERATION",
    "AllocationRepairOption",
    "CreateReallocationRequest",
    "ReallocationPlanOperationRequest",
    "ReconcileReallocationRequest",
    "ReallocationBlockedResult",
    "AdvanceReallocationResult",
    "ReallocationStepOutcomeResult",
    "ReallocationReconcileResult",
    "SkuAllocationView",
    "SkuAllocationDetailView",
    "ReallocationStore",
    "AllocationQueryService",
    "AllocationCommandService",
]


# ---------------------------------------------------------------------------
# 固定 operation token（维护只读门禁共用机器码；不在 MAINTENANCE_READ_ONLY_ALLOWLIST
# 内，维护只读下由门禁一律拒绝）。本服务所有写命令共用同一 token（等价 service 面
# operation 族，非 per-command；与任务合同「创建/批准/推进重分配要求 inventory.write」
# 一致）。
# ---------------------------------------------------------------------------

#: 库存可用量/渠道占用写命令（创建/批准/推进/取消重分配、步骤结果回灌、显式对账）的固定 token。
ALLOCATION_WRITE_OPERATION: Final[str] = "inventory.write"


# ---------------------------------------------------------------------------
# 稳定 reason / 静态 message（追加须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

#: 请求/上下文类型违约。
_REASON_REQUEST_INVALID: Final[str] = "request_invalid"
#: 缺少 read 能力（查询唯一授权基础）。
_REASON_READ_REQUIRED: Final[str] = "read_required"
#: 缺少 product.write 能力（占用写唯一授权基础）。
_REASON_PRODUCT_WRITE_REQUIRED: Final[str] = "product_write_required"
#: 请求 actor 与执行上下文 actor 不一致（伪造身份）。
_REASON_ACTOR_MISMATCH: Final[str] = "actor_mismatch"
#: 幂等键必须由执行上下文显式提供。
_REASON_IDEMPOTENCY_KEY_REQUIRED: Final[str] = "idempotency_key_required"
#: 请求幂等键与执行上下文幂等键不一致。
_REASON_IDEMPOTENCY_KEY_MISMATCH: Final[str] = "idempotency_key_mismatch"
#: SKU 不在 SkuRegistryPort（稳定 not_found，不回显 SKU）。
_REASON_SKU_NOT_FOUND: Final[str] = "sku_not_found"
#: SKU 属于其它 Product（跨 Product；拒绝但不回显 SKU/Product）。
_REASON_SKU_PRODUCT_MISMATCH: Final[str] = "sku_product_mismatch"
#: 查询的 Product 无 SKU 分配（Registry 返回 None）。
_REASON_PRODUCT_ALLOCATION_MISSING: Final[str] = "product_allocation_missing"
#: SkuRegistryPort 返回类型/归属违约（fail-closed）。
_REASON_REGISTRY_INVALID: Final[str] = "registry_invalid"
#: 存储（ReallocationStore / ReconciliationRepository / Ledger）返回违约（fail-closed）。
_REASON_STORE_INVALID: Final[str] = "store_invalid"
#: 计划不存在（稳定 not_found，不回显 plan_id）。
_REASON_PLAN_NOT_FOUND: Final[str] = "plan_not_found"
#: 同一计划已由其它 operation 占用（plan_id 身份冲突）。
_REASON_PLAN_OPERATION_CONFLICT: Final[str] = "plan_operation_conflict"
#: 同 operation 重放但计划内容漂移。
_REASON_PLAN_CONTENT_CONFLICT: Final[str] = "plan_content_conflict"
#: 只有 DRAFT 计划可批准。
_REASON_NOT_APPROVABLE: Final[str] = "plan_not_approvable"
#: DRAFT 计划不可推进（必须先批准）。
_REASON_NOT_APPROVED: Final[str] = "plan_not_approved"
#: UNKNOWN 计划必须显式对账后才能继续。
_REASON_UNKNOWN_REQUIRES_RECONCILE: Final[str] = "unknown_requires_reconcile"
#: FAILED / NEEDS_REVIEW / SUCCEEDED 为终止态，无待执行步骤。
_REASON_NO_PENDING_STEP: Final[str] = "no_pending_step"
#: 结果与计划 operation / 渠道不匹配（不属于该计划当前步骤）。
_REASON_RESULT_MISMATCH: Final[str] = "result_mismatch"
#: 步骤命令尚未入队（结果必须先于命令到达）。
_REASON_STEP_NOT_ENQUEUED: Final[str] = "step_not_enqueued"
#: 记录的步骤结果与本次回灌结果冲突（只允许同结果幂等重放）。
_REASON_OUTCOME_DRIFT: Final[str] = "outcome_drift"
#: UNKNOWN 步骤只能经显式对账离开。
_REASON_RECONCILE_REQUIRED: Final[str] = "explicit_reconcile_required"
#: 只有停在 UNKNOWN 的步骤命令才能被对账（QUEUED/其它状态拒绝）。
_REASON_RECONCILE_REQUIRES_UNKNOWN: Final[str] = "reconcile_requires_unknown"
#: NEEDS_REVIEW 为终止态，须人工处理。
_REASON_NEEDS_REVIEW_TERMINAL: Final[str] = "needs_review_terminal"
#: FAILED 为终止态。
_REASON_FAILED_TERMINAL: Final[str] = "failed_terminal"
#: 已启动/终止的计划不可取消（取消只对未启动 DRAFT/APPROVED 计划有效）。
_REASON_PLAN_NOT_CANCELLABLE: Final[str] = "plan_not_cancellable"
#: 只读视图/结果 DTO 形状违约（防御性；值不回显）。
_REASON_VIEW_INVALID: Final[str] = "view_invalid"
#: 构造期依赖注入不满足合同。
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
#: 存储状态内部不一致（计划/命令/占用行原子性违约，fail-closed）。
_REASON_DRIFT: Final[str] = "drift"


_MSG_CONTEXT_TYPE: Final[str] = "context must be an ExecutionContext"
_MSG_REQUEST_CREATE: Final[str] = "request must be a CreateReallocationRequest"
_MSG_REQUEST_PLAN_OPERATION: Final[str] = "request must be a ReallocationPlanOperationRequest"
_MSG_REQUEST_RECONCILE: Final[str] = "request must be a ReconcileReallocationRequest"
_MSG_REQUEST_RESULT: Final[str] = "result must be a ChannelQuantityChangeResult"
_MSG_READ_CAPABILITY: Final[str] = "actor lacks the read capability"
_MSG_PRODUCT_WRITE_CAPABILITY: Final[str] = "actor lacks the product.write capability"
_MSG_ACTOR_MISMATCH: Final[str] = (
    "the request actor must match the execution context actor"
)
_MSG_IDEMPOTENCY_REQUIRED: Final[str] = (
    "an idempotency key is required and must be provided by the execution context"
)
_MSG_IDEMPOTENCY_MISMATCH: Final[str] = (
    "the request idempotency key must match the execution context idempotency key"
)
_MSG_SKU_NOT_FOUND: Final[str] = "the requested internal sku is not registered"
_MSG_SKU_PRODUCT_MISMATCH: Final[str] = (
    "the requested internal sku does not belong to the requested product"
)
_MSG_PRODUCT_ALLOCATION_MISSING: Final[str] = (
    "the requested product has no sku allocation"
)
_MSG_PLAN_NOT_FOUND: Final[str] = "the reallocation plan does not exist"
_MSG_DEPENDENCY_INVALID: Final[str] = (
    "an allocation service requires a conforming dependency"
)


def _state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（依赖返回类型/归属/状态违约；只含固定 field+reason）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _require_dependency(value: object, protocol: type[Protocol], field: str) -> None:
    """构造期注入类型校验（runtime_checkable Protocol；稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise _invalid(field, _REASON_DEPENDENCY_INVALID,
                       _MSG_DEPENDENCY_INVALID)


# ---------------------------------------------------------------------------
# 修复语义 token
# ---------------------------------------------------------------------------


class AllocationRepairOption(StrEnum):
    """BLOCKED（容量不足/超额）时三种**确定性修复语义**（稳定机器 token）。

    - ``increase_on_hand``：增加总库存（先经 S5-01C 库存入库/盘点补充
      ``ReallocationBlockedResult.required_additional`` 件，再重新批准/创建）。
    - ``reduce_target``：把本次请求的净占用目标**降低**至少
      ``required_additional`` 件（缩小/取消部分增量后重新创建计划）。
    - ``cancel_plan``：取消未启动计划（对已持久化 DRAFT/APPROVED 计划 =
      ``cancel_reallocation``；对尚未创建的计划 = 不创建，零占用效应）。

    三者都是确定性可执行语义，机器不自动选择——由操作者据业务事实决定，本 token
    只描述合法修复方向与数量语义。
    """

    INCREASE_ON_HAND = "increase_on_hand"
    REDUCE_TARGET = "reduce_target"
    CANCEL_PLAN = "cancel_plan"

    @classmethod
    def parse(cls, token: object) -> "AllocationRepairOption":
        """解析修复语义 token（精确匹配；不回显输入值）。"""
        if isinstance(token, cls):
            return token
        if not isinstance(token, str):
            raise _invalid("repair_option", "invalid_type",
                           "repair_option must be an AllocationRepairOption member or value string")
        try:
            return cls(token)
        except ValueError as exc:
            raise _invalid("repair_option", "unknown_repair_option",
                           "unknown allocation repair option") from exc


# ---------------------------------------------------------------------------
# 确定性派生：步骤归一（先减后增）+ 步骤命令 change_id
# ---------------------------------------------------------------------------


def _normalize_steps_decrease_first(value: object, *, field: str = "steps") -> tuple[ReallocationStep, ...]:
    """请求步骤防御归一为 tuple（拒绝文本/空）；渠道唯一；**先减后增稳定排序**。

    排序规则：全部负 delta 步骤保持请求相对顺序在前，随后全部正 delta 步骤保持
    请求相对顺序在后——结果只依赖请求内容，**确定**（重放内容一致）。渠道重复 /
    空序列 → ``InvalidArgumentError``（reason ``duplicate_channel`` / ``empty``）。
    """
    if isinstance(value, (str, bytes, bytearray)):
        raise _invalid(field, "invalid_type", f"{field} must be a sequence of steps")
    if not isinstance(value, Sequence):
        raise _invalid(field, "invalid_type", f"{field} must be a sequence of steps")
    items = tuple(value)
    if not items:
        raise _invalid(field, "empty", f"{field} must not be empty")
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, ReallocationStep):
            raise _invalid(field, "invalid_type", f"{field} must only contain ReallocationStep values")
        if item.channel_account_key in seen:
            raise _invalid(field, "duplicate_channel", "a channel account may appear at most once per plan")
        seen.add(item.channel_account_key)
    decreases = tuple(step for step in items if step.quantity_delta < 0)
    increases = tuple(step for step in items if step.quantity_delta > 0)
    return decreases + increases


def _build_draft_plan(
    *,
    plan_id: str,
    operation_id: str,
    internal_sku: str,
    steps: Sequence[ReallocationStep],
) -> ReallocationPlan:
    """从请求步骤构造 DRAFT ``ReallocationPlan``（先减后增已由归一化保证）。

    ``ReallocationPlan`` 构造器会再次校验渠道唯一 / 排序 / step_index 自洽；
    delta 非零由 ``ReallocationStep`` 构造器保证。本函数纯派生，无副作用。
    """
    ordered = _normalize_steps_decrease_first(steps)
    return ReallocationPlan(
        plan_id=plan_id,
        operation_id=operation_id,
        internal_sku=internal_sku,
        steps=ordered,
        status=ReallocationStatus.DRAFT,
        step_index=0,
    )


def _step_change_id(plan_id: str, step_index: int) -> str:
    """步骤命令的**确定性** change_id：由 (plan_id, step_index) 稳定派生。

    同一步骤在任何进程/重放中派生同一 change_id → ``ReallocationStore`` 按
    change_id 幂等，崩溃后重放不会产生重复命令。plan_id 为已清洗身份 token（无
    空白/控制字符），结果仍是合法身份 token。不同计划的派生结果不可能撞同一
    change_id（各自前缀不同），存储层仍按内容幂等兜底。
    """
    return f"{plan_id}.step.{step_index}"


def _plan_step_index_for_channel(plan: ReallocationPlan, channel_account_key: str) -> int | None:
    """返回某渠道在计划步骤中的下标；渠道不属于该计划时返回 None。"""
    for index, step in enumerate(plan.steps):
        if step.channel_account_key == channel_account_key:
            return index
    return None


# ---------------------------------------------------------------------------
# 请求 DTO（构造即校验；身份/原因/时间规则与 S5-01A 完全一致）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CreateReallocationRequest:
    """创建一次 SKU 渠道占用重分配计划的请求（不可变；构造即校验）。

    携带操作级身份（``operation_id`` / ``actor_id`` / ``reason`` 必填 /
    ``idempotency_key`` / ``occurred_at``）与计划身份（``plan_id`` /
    ``internal_sku``）。``steps`` 为该 SKU 的目标**占用增量**列表
    （``ReallocationStep``，delta 非零；渠道唯一；顺序任意——服务确定性归一为
    **先减后增**）。``reason`` 必填；所有字段清洗/校验失败只给 field+稳定 reason，
    不回显输入值。时间只接受 timezone-aware datetime（naive 属编程错误）。
    """

    operation_id: str
    plan_id: str
    actor_id: str
    reason: str
    idempotency_key: str
    occurred_at: datetime
    internal_sku: str
    steps: tuple[ReallocationStep, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "operation_id", _clean_identity_token(self.operation_id, field="operation_id"))
        object.__setattr__(self, "plan_id", _clean_identity_token(self.plan_id, field="plan_id"))
        object.__setattr__(self, "actor_id", _clean_identity_token(self.actor_id, field="actor_id"))
        object.__setattr__(self, "reason", _clean_required_reason(self.reason))
        object.__setattr__(
            self, "idempotency_key", _clean_identity_token(self.idempotency_key, field="idempotency_key")
        )
        object.__setattr__(self, "occurred_at", _normalize_datetime(self.occurred_at, field="occurred_at"))
        object.__setattr__(self, "internal_sku", _clean_identity_token(self.internal_sku, field="internal_sku"))
        object.__setattr__(self, "steps", _normalize_steps_decrease_first(self.steps))


@dataclass(frozen=True, slots=True)
class ReallocationPlanOperationRequest:
    """对**既有计划**的一次操作请求（批准/推进/取消共用；不可变；构造即校验）。

    字段语义与 ``CreateReallocationRequest`` 的操作级身份一致（``reason`` 必填）；
    ``plan_id`` 引用既有计划。操作效果确定性且可重放：批准/推进/取消的幂等性由
    计划状态与 store 幂等保证（见各命令方法 docstring），本请求只提供操作级
    身份/原因/时间。
    """

    operation_id: str
    plan_id: str
    actor_id: str
    reason: str
    idempotency_key: str
    occurred_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "operation_id", _clean_identity_token(self.operation_id, field="operation_id"))
        object.__setattr__(self, "plan_id", _clean_identity_token(self.plan_id, field="plan_id"))
        object.__setattr__(self, "actor_id", _clean_identity_token(self.actor_id, field="actor_id"))
        object.__setattr__(self, "reason", _clean_required_reason(self.reason))
        object.__setattr__(
            self, "idempotency_key", _clean_identity_token(self.idempotency_key, field="idempotency_key")
        )
        object.__setattr__(self, "occurred_at", _normalize_datetime(self.occurred_at, field="occurred_at"))


@dataclass(frozen=True, slots=True)
class ReconcileReallocationRequest:
    """对停在 UNKNOWN 的重分配步骤的**显式对账**请求（不可变；构造即校验）。

    ``plan_id`` + ``channel_account_key`` 确定被对账步骤；``outcome`` 复用
    ``ChannelMutationOutcome``：``confirmed`` = 对账确认按计划生效（继续主链）；
    ``unknown`` / ``failed`` = 仍无法确定/确认未按计划生效（→ NEEDS_REVIEW，
    人工处理，机器不自动重发/释放）。``reconcile_id`` 为该次对账证据的唯一身份
    （``ReconciliationRepository.append`` 幂等键）；``reason`` 必填；``actor_id``
    必须与 ``context.actor`` 一致（证据 ``actor_id`` 记录执行者）。
    """

    operation_id: str
    plan_id: str
    channel_account_key: str
    reconcile_id: str
    actor_id: str
    reason: str
    idempotency_key: str
    occurred_at: datetime
    outcome: ChannelMutationOutcome

    def __post_init__(self) -> None:
        object.__setattr__(self, "operation_id", _clean_identity_token(self.operation_id, field="operation_id"))
        object.__setattr__(self, "plan_id", _clean_identity_token(self.plan_id, field="plan_id"))
        object.__setattr__(
            self, "channel_account_key", _clean_identity_token(self.channel_account_key, field="channel_account_key")
        )
        object.__setattr__(self, "reconcile_id", _clean_identity_token(self.reconcile_id, field="reconcile_id"))
        object.__setattr__(self, "actor_id", _clean_identity_token(self.actor_id, field="actor_id"))
        object.__setattr__(self, "reason", _clean_required_reason(self.reason))
        object.__setattr__(
            self, "idempotency_key", _clean_identity_token(self.idempotency_key, field="idempotency_key")
        )
        object.__setattr__(self, "occurred_at", _normalize_datetime(self.occurred_at, field="occurred_at"))
        object.__setattr__(self, "outcome", ChannelMutationOutcome.parse(self.outcome))


# ---------------------------------------------------------------------------
# 命令结果 DTO
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReallocationBlockedResult:
    """容量不足时 create/approve 的**结构化 BLOCKED 结果**（非异常；不落库）。

    携带当前可用量快照（``snapshot``：on_hand / confirmed / unknown /
    remaining_publishable / shortage / blocked）、本次请求净 delta
    （``requested_net_delta``）、若放行将出现的总占用（``projected_total`` =
    当前总占用 + requested_net_delta > on_hand）与需要的额外容量
    （``required_additional`` = projected_total - on_hand > 0）。``repair_options``
    提供三种确定性修复语义（``AllocationRepairOption``）：增加总库存 /
    降低数量 / 取消计划。数值是确定性推导（当前占用 + 请求），不是任意输入回显；
    message/repr 不含输入正文。
    """

    plan_id: str
    operation_id: str
    internal_sku: str
    snapshot: AvailabilitySnapshot
    requested_net_delta: int
    projected_total: int
    required_additional: int
    repair_options: tuple[AllocationRepairOption, ...] = (
        AllocationRepairOption.INCREASE_ON_HAND,
        AllocationRepairOption.REDUCE_TARGET,
        AllocationRepairOption.CANCEL_PLAN,
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "plan_id", _clean_identity_token(self.plan_id, field="plan_id"))
        object.__setattr__(self, "operation_id", _clean_identity_token(self.operation_id, field="operation_id"))
        object.__setattr__(self, "internal_sku", _clean_identity_token(self.internal_sku, field="internal_sku"))
        if not isinstance(self.snapshot, AvailabilitySnapshot):
            raise _invalid("snapshot", _REASON_VIEW_INVALID, "blocked result requires an AvailabilitySnapshot")
        if self.snapshot.internal_sku != self.internal_sku:
            raise _invalid("snapshot", _REASON_VIEW_INVALID, "snapshot must belong to the plan internal_sku")
        requested = _require_int(self.requested_net_delta, field="requested_net_delta")
        projected = _require_int(self.projected_total, field="projected_total", minimum=0)
        required = _require_int(self.required_additional, field="required_additional", minimum=1)
        if projected != self.snapshot.confirmed_allocated + self.snapshot.unknown_exposure + requested:
            raise _invalid("projected_total", _REASON_VIEW_INVALID,
                           "projected_total must equal current exposure plus the requested net delta")
        if required != projected - self.snapshot.on_hand:
            raise _invalid("required_additional", _REASON_VIEW_INVALID,
                           "required_additional must be the projected over-allocation above on-hand")
        options = tuple(self.repair_options)
        for option in options:
            AllocationRepairOption.parse(option)
        if len(set(options)) != len(options) or not options:
            raise _invalid("repair_options", _REASON_VIEW_INVALID,
                           "repair_options must be non-empty and unique")
        object.__setattr__(self, "requested_net_delta", requested)
        object.__setattr__(self, "projected_total", projected)
        object.__setattr__(self, "required_additional", required)
        object.__setattr__(self, "repair_options", options)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True)
class AdvanceReallocationResult:
    """``advance_reallocation`` 的结果（不可变）：推进后的计划 + 已持久化命令。

    ``plan`` 为推进后的计划（首次推进时 APPROVED → DECREASING/INCREASING）；
    ``command`` 为该步**已持久化**的 QUEUED ``OccupancyChange``（确定性
    change_id = ``{plan_id}.step.{step_index}``）——Application 层只生成持久化
    命令，**不等待渠道**。重复推进同一步骤（崩溃重放）返回内容一致的结果。
    """

    plan: ReallocationPlan
    command: OccupancyChange

    def __post_init__(self) -> None:
        if not isinstance(self.plan, ReallocationPlan):
            raise _invalid("plan", _REASON_VIEW_INVALID, "advance result requires a ReallocationPlan")
        if not isinstance(self.command, OccupancyChange):
            raise _invalid("command", _REASON_VIEW_INVALID, "advance result requires an OccupancyChange")
        plan = self.plan
        command = self.command
        index = plan.step_index
        if plan.status in (ReallocationStatus.SUCCEEDED,):
            raise _invalid("plan", _REASON_VIEW_INVALID, "a succeeded plan has no pending step command")
        if index >= len(plan.steps):
            raise _invalid("plan", _REASON_VIEW_INVALID, "the plan has no pending step command")
        pending = plan.steps[index]
        if command.operation_id != plan.operation_id or command.internal_sku != plan.internal_sku:
            raise _invalid("command", _REASON_VIEW_INVALID, "the command must belong to the plan")
        if command.channel_account_key != pending.channel_account_key:
            raise _invalid("command", _REASON_VIEW_INVALID, "the command must match the pending step channel")
        if command.quantity_delta != pending.quantity_delta:
            raise _invalid("command", _REASON_VIEW_INVALID, "the command must match the pending step delta")
        if command.status is not OccupancyChangeStatus.QUEUED:
            raise _invalid("command", _REASON_VIEW_INVALID, "an advanced step command must be QUEUED")
        if command.change_id != _step_change_id(plan.plan_id, index):
            raise _invalid("command", _REASON_VIEW_INVALID, "the command change_id must derive from the plan step")

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True)
class ReallocationStepOutcomeResult:
    """``record_step_outcome`` 的结果（不可变）：结果施加后的计划/命令/占用行。

    ``plan`` = 结果推进后的计划（CONFIRMED → 下标 +1 并重算主链；UNKNOWN → 计划
    停在 UNKNOWN；FAILED → 计划 FAILED 且占用零变化）；``change`` = 该步骤命令的
    新状态（SUCCEEDED / UNKNOWN / FAILED）；``allocation`` = 该渠道的新占用行
    （FAILED/减方向 UNKNOWN 时与结果前完全一致——失败保留原占用）。幂等重放返回
    当前已记录状态。
    """

    plan: ReallocationPlan
    change: OccupancyChange
    allocation: ChannelAllocation

    def __post_init__(self) -> None:
        if not isinstance(self.plan, ReallocationPlan):
            raise _invalid("plan", _REASON_VIEW_INVALID, "an outcome result requires a ReallocationPlan")
        if not isinstance(self.change, OccupancyChange):
            raise _invalid("change", _REASON_VIEW_INVALID, "an outcome result requires an OccupancyChange")
        if not isinstance(self.allocation, ChannelAllocation):
            raise _invalid("allocation", _REASON_VIEW_INVALID, "an outcome result requires a ChannelAllocation")
        plan, change, row = self.plan, self.change, self.allocation
        if change.internal_sku != plan.internal_sku or change.operation_id != plan.operation_id:
            raise _invalid("change", _REASON_VIEW_INVALID, "the change must belong to the plan")
        if row.internal_sku != plan.internal_sku or row.channel_account_key != change.channel_account_key:
            raise _invalid("allocation", _REASON_VIEW_INVALID,
                           "the allocation row must match the change identity")

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True)
class ReallocationReconcileResult:
    """``reconcile_reallocation`` 的结果（不可变）：对账后的计划/命令/占用行 + 证据。

    ``evidence`` 为已追加的 ``ReconcileEvidence``（reconcile_id 幂等重放安全）。
    结果 confirmed → 计划继续主链（可能推进/完成）；结果 unknown/failed → 计划与
    命令都进入 NEEDS_REVIEW（占用不变，无自动重发/释放）。
    """

    plan: ReallocationPlan
    change: OccupancyChange
    allocation: ChannelAllocation
    evidence: ReconcileEvidence

    def __post_init__(self) -> None:
        if not isinstance(self.plan, ReallocationPlan):
            raise _invalid("plan", _REASON_VIEW_INVALID, "a reconcile result requires a ReallocationPlan")
        if not isinstance(self.change, OccupancyChange):
            raise _invalid("change", _REASON_VIEW_INVALID, "a reconcile result requires an OccupancyChange")
        if not isinstance(self.allocation, ChannelAllocation):
            raise _invalid("allocation", _REASON_VIEW_INVALID, "a reconcile result requires a ChannelAllocation")
        if not isinstance(self.evidence, ReconcileEvidence):
            raise _invalid("evidence", _REASON_VIEW_INVALID, "a reconcile result requires ReconcileEvidence")
        plan, change, row, evidence = self.plan, self.change, self.allocation, self.evidence
        if change.internal_sku != plan.internal_sku or change.operation_id != plan.operation_id:
            raise _invalid("change", _REASON_VIEW_INVALID, "the change must belong to the plan")
        if row.internal_sku != plan.internal_sku or row.channel_account_key != change.channel_account_key:
            raise _invalid("allocation", _REASON_VIEW_INVALID,
                           "the allocation row must match the change identity")
        if (
            evidence.internal_sku != plan.internal_sku
            or evidence.channel_account_key != change.channel_account_key
        ):
            raise _invalid("evidence", _REASON_VIEW_INVALID,
                           "the evidence must match the reconciled step identity")

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# 查询视图 DTO
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, repr=False)
class SkuAllocationView:
    """单个 SKU 的**可用量/占用查询视图**（不可变；构造即校验；值不回显正文）。

    ``snapshot`` = 冻结 ``AvailabilitySnapshot``（on_hand / confirmed_allocated /
    unknown_exposure / remaining_publishable / shortage / blocked 六值，确定性推导）；
    ``accounts`` = 该 SKU 的全部占用行（``ChannelAllocation``，存储返回升序，
    覆盖 confirmed 与 unknown 暴露——**涉及账号**）。Viewer 只读可调用。
    """

    internal_sku: str
    snapshot: AvailabilitySnapshot
    accounts: tuple[ChannelAllocation, ...]

    def __post_init__(self) -> None:
        sku = _clean_identity_token(self.internal_sku, field="internal_sku")
        object.__setattr__(self, "internal_sku", sku)
        if not isinstance(self.snapshot, AvailabilitySnapshot):
            raise _invalid("snapshot", _REASON_VIEW_INVALID, "a view requires an AvailabilitySnapshot")
        if self.snapshot.internal_sku != sku:
            raise _invalid("snapshot", _REASON_VIEW_INVALID, "the snapshot must belong to the view SKU")
        accounts = tuple(self.accounts)
        for row in accounts:
            if not isinstance(row, ChannelAllocation):
                raise _invalid("accounts", _REASON_VIEW_INVALID, "accounts must only contain ChannelAllocation rows")
            if row.internal_sku != sku:
                raise _invalid("accounts", _REASON_VIEW_INVALID, "every row must belong to the view SKU")
        object.__setattr__(self, "accounts", accounts)


@dataclass(frozen=True, slots=True, repr=False)
class SkuAllocationDetailView:
    """单个 SKU 的**详情查询视图**（不可变；构造即校验）：占用 + 对账历史时间。

    在 ``SkuAllocationView`` 之上追加 ``history``：该 SKU 全部渠道账号的**对账
    证据历史**（``ReconcileEvidence``，逐账号按 ``occurred_at`` 升序、同刻
    ``reconcile_id`` 升序；账号按 ``channel_account_key`` 升序展平）——每条证据
    携带 ``occurred_at``/``actor_id``/``reason``/``outcome``，构成“历史时间”。
    """

    internal_sku: str
    snapshot: AvailabilitySnapshot
    accounts: tuple[ChannelAllocation, ...]
    history: tuple[ReconcileEvidence, ...] = ()

    def __post_init__(self) -> None:
        sku = _clean_identity_token(self.internal_sku, field="internal_sku")
        object.__setattr__(self, "internal_sku", sku)
        if not isinstance(self.snapshot, AvailabilitySnapshot):
            raise _invalid("snapshot", _REASON_VIEW_INVALID, "a view requires an AvailabilitySnapshot")
        if self.snapshot.internal_sku != sku:
            raise _invalid("snapshot", _REASON_VIEW_INVALID, "the snapshot must belong to the view SKU")
        accounts = tuple(self.accounts)
        for row in accounts:
            if not isinstance(row, ChannelAllocation):
                raise _invalid("accounts", _REASON_VIEW_INVALID, "accounts must only contain ChannelAllocation rows")
            if row.internal_sku != sku:
                raise _invalid("accounts", _REASON_VIEW_INVALID, "every row must belong to the view SKU")
        history = tuple(self.history)
        for evidence in history:
            if not isinstance(evidence, ReconcileEvidence):
                raise _invalid("history", _REASON_VIEW_INVALID, "history must only contain ReconcileEvidence")
            if evidence.internal_sku != sku:
                raise _invalid("history", _REASON_VIEW_INVALID, "every evidence must belong to the view SKU")
        object.__setattr__(self, "accounts", accounts)
        object.__setattr__(self, "history", history)


# ---------------------------------------------------------------------------
# 存储 Port（S5-02B 统一 SQLite Repository 实现；本模块只依赖 Protocol）
# ---------------------------------------------------------------------------


@runtime_checkable
class ReallocationStore(Protocol):
    """重分配计划/步骤命令/占用行的**窄存储 Port**（服务唯一写面；无 delete 语义
    除 ``discard_plan``）。

    实现层（S5-02B 统一 SQLite Repository）必须**同时**满足冻结
    ``ChannelAllocationRepository`` 的行语义：占用行按 (internal_sku,
    channel_account_key) 唯一、confirmed/unknown 非负、增方向结果不得把
    confirmed+unknown 推过总库存（乐观 CAS 复核 ``validate_publish_increment``，
    同一 SKU 并发竞争最后库存最多一个成功，冲突抛 ``ConflictError``）、读取遇到
    损坏 fail-closed。所有写方法都必须**单事务原子**（相应多个实体要么全部写入、
    要么零变化）且**幂等重放**：同 ``plan_id``/``change_id`` + 同内容的重放返回
    成功不重复写；同身份但内容漂移 → ``ConflictError``；同一 SKU 的并发冲突 →
    ``ConflictError``。Port 不把 SQL/行锁细节暴露给入口（V2 2.2）。

    方法语义（供实现者核对的确定性契约）：

    - ``get_plan`` / ``get_change`` / ``get_allocation`` / ``get_allocations``：
      只读；缺失用 ``None`` / 空序列表示（非法键形态抛 ``InvalidArgumentError``）。
    - ``save_plan``：创建/推进计划记录（DRAFT 创建与 DRAFT→APPROVED 等纯迁移的
      持久化）；按 (plan_id, operation_id) 幂等，内容漂移 → ``ConflictError``。
    - ``enqueue_step``：原子写入推进后的计划（含 APPROVED→执行态的首步启动）与该
      步骤的 QUEUED ``OccupancyChange`` 命令；占用行不变；change 按
      (change_id, operation_id) 幂等。实现必须校验命令与计划待执行步骤一致
      （sku/channel/delta/status=QUEUED）。
    - ``apply_step_outcome``：原子写入结果推进后的计划 + 命令新状态
      （SUCCEEDED/UNKNOWN/FAILED）+ 结果占用行；对增方向 CONFIRMED 结果以乐观
      CAS 复核硬约束（越界 → ``ConflictError``）；按 change 身份幂等重放。
    - ``reconcile_step``：原子写入对账后的计划 + 命令（SUCCEEDED 或 NEEDS_REVIEW）
      + 占用行（结果 unknown/failed 时占用不变）；按 change 身份幂等重放。
    - ``discard_plan``：**只**丢弃未启动（DRAFT/APPROVED）且无任何已入队步骤命令
      的计划（幂等：记录不存在视为已丢弃）；已启动/终止计划 → ``InvalidStateError``。

    读取/写入口不得解析 ``internal_sku``/``plan_id``/``change_id``（一律当不透明
    键）；公开错误不含 SQL/路径/输入值。
    """

    def get_plan(self, plan_id: str) -> ReallocationPlan | None:
        """按 plan_id 精确返回计划；不存在返回 None（非法键形态抛 InvalidArgumentError）。"""
        ...

    def get_change(self, change_id: str) -> OccupancyChange | None:
        """按 change_id 精确返回占用变更命令；不存在返回 None（非法键形态抛错误）。"""
        ...

    def get_allocation(self, internal_sku: str, channel_account_key: str) -> ChannelAllocation | None:
        """按 (internal_sku, channel_account_key) 精确返回占用行；无行返回 None。"""
        ...

    def get_allocations(self, internal_sku: str) -> Sequence[ChannelAllocation]:
        """返回该 SKU 的全部占用行（按 channel_account_key 升序，确定性）。"""
        ...

    def save_plan(self, plan: ReallocationPlan) -> None:
        """创建/更新计划记录（幂等约定见类 docstring）。"""
        ...

    def enqueue_step(self, plan: ReallocationPlan, change: OccupancyChange) -> None:
        """原子持久化推进后的计划 + QUEUED 步骤命令（见类 docstring）。"""
        ...

    def apply_step_outcome(
        self,
        plan: ReallocationPlan,
        change: OccupancyChange,
        resulting: ChannelAllocation,
    ) -> None:
        """原子持久化结果推进（计划 + 命令 + 占用行；见类 docstring）。"""
        ...

    def reconcile_step(
        self,
        plan: ReallocationPlan,
        change: OccupancyChange,
        resulting: ChannelAllocation,
    ) -> None:
        """原子持久化显式对账（计划 + 命令 + 占用行；见类 docstring）。"""
        ...

    def discard_plan(self, plan_id: str) -> None:
        """丢弃未启动计划（幂等；见类 docstring）。"""
        ...


# ---------------------------------------------------------------------------
# AllocationQueryService（只读）
# ---------------------------------------------------------------------------


class AllocationQueryService:
    """库存可用量/渠道占用**只读**查询服务（Viewer 可调用；无写方法）。

    依赖全部为最小注入 Port（构造期 runtime_checkable 校验）：``skus``
    （SkuRegistryPort：SKU 归属/顺序唯一来源，本服务不解析 internal_sku）、
    ``ledger``（InventoryLedgerRepository：总库存只读余额缓存；未开户 = 0 库存）、
    ``store``（ReallocationStore：占用行只读）、``reconciliations``
    （ReconciliationRepository：对账证据只读历史）。

    所有读取都在调用时刻重新读取（无缓存状态）：当前总库存 + 当前占用行 →
    冻结 ``derive_availability_snapshot`` 确定性推导六值。存储返回逐项核验（坏
    类型/SKU 归属漂移 → 固定 ``InvalidStateError``，fail-closed）：Product 无 SKU
    分配 → 稳定 ``NotFoundError``；SKU 未注册/跨 Product → ``NotFoundError`` /
    ``InvalidArgumentError``（不回显键值）。
    """

    __slots__ = ("_skus", "_ledger", "_store", "_reconciliations")

    def __init__(
        self,
        *,
        skus: SkuRegistryPort,
        ledger: InventoryLedgerRepository,
        store: ReallocationStore,
        reconciliations: ReconciliationRepository,
    ) -> None:
        _require_dependency(skus, SkuRegistryPort, "sku_registry")
        _require_dependency(ledger, InventoryLedgerRepository, "ledger")
        _require_dependency(store, ReallocationStore, "store")
        _require_dependency(reconciliations, ReconciliationRepository, "reconciliations")
        self._skus = skus
        self._ledger = ledger
        self._store = store
        self._reconciliations = reconciliations

    # ------------------------------------------------------------ 查询

    def get_product_availability(
        self, product_key: object, context: object,
    ) -> tuple[SkuAllocationView, ...]:
        """返回指定 Product 的逐 SKU 可用量/占用视图（Registry 分配顺序）。

        先清洗 ``product_key``、要求 ``Capability.READ``，经
        ``SkuRegistryPort.get_product_allocation`` 取回整批分配（无分配 →
        稳定 ``NotFoundError``）；对每个 SKU（保持分配顺序）重新读取占用行与总
        库存并确定性推导快照。返回视图顺序 = Registry 分配顺序（确定性）。
        """
        key = clean_product_key(product_key)
        self._require_read(context)
        internal_skus = self._load_ordered_skus(key)
        on_hand_by_sku = self._load_on_hand_map(internal_skus)
        views: list[SkuAllocationView] = []
        for internal_sku in internal_skus:
            rows = self._load_rows(internal_sku)
            snapshot = derive_availability_snapshot(
                internal_sku, on_hand_by_sku[internal_sku], rows
            )
            views.append(
                SkuAllocationView(internal_sku=internal_sku, snapshot=snapshot, accounts=rows)
            )
        return tuple(views)

    def get_sku_availability(
        self, product_key: object, internal_sku: object, context: object,
    ) -> SkuAllocationDetailView:
        """返回指定 Product 下单个 SKU 的详情视图（快照 + 涉及账号 + 对账历史）。

        要求 ``Capability.READ``；``internal_sku`` 必须已注册且属于指定
        ``product_key``（未知 → ``NotFoundError``；跨 Product →
        ``InvalidArgumentError``）。``history`` 逐账号读取对账证据并确定性展平
        （账号按 ``channel_account_key`` 升序；每账号内按 ``occurred_at``、
        同刻 ``reconcile_id`` 升序），构成带时间的占用相关历史。
        """
        key = clean_product_key(product_key)
        sku = clean_sku_key(internal_sku)
        self._require_read(context)
        require_registered_sku(self._skus, key, sku)
        rows = self._load_rows(sku)
        on_hand = self._load_single_on_hand(sku)
        snapshot = derive_availability_snapshot(sku, on_hand, rows)
        history: list[ReconcileEvidence] = []
        for row in rows:
            history.extend(self._load_evidence(sku, row.channel_account_key))
        return SkuAllocationDetailView(
            internal_sku=sku, snapshot=snapshot, accounts=rows, history=tuple(history)
        )

    # ------------------------------------------------------------ 校验/读取

    @staticmethod
    def _require_read(context: object) -> ExecutionContext:
        """固定要求 Capability.READ（查询的唯一授权基础）。"""
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, _MSG_CONTEXT_TYPE)
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError(
                _MSG_READ_CAPABILITY,
                details={"reason": _REASON_READ_REQUIRED},
            )
        return context

    def _load_ordered_skus(self, product_key: str) -> tuple[str, ...]:
        """经 SkuRegistryPort 取回 Product 整批 SKU（Registry 分配顺序）。"""
        allocation = self._skus.get_product_allocation(product_key)
        if allocation is None:
            raise NotFoundError(
                _MSG_PRODUCT_ALLOCATION_MISSING,
                details={"field": "product_key",
                         "reason": _REASON_PRODUCT_ALLOCATION_MISSING},
            )
        if not isinstance(allocation, SkuAllocationResult):
            raise _state("sku_registry", _REASON_REGISTRY_INVALID,
                         "the sku registry returned an invalid allocation")
        for assignment in allocation.assignments:
            if not isinstance(assignment, SkuAssignment):
                raise _state("sku_registry", _REASON_REGISTRY_INVALID,
                             "the sku registry returned an invalid assignment")
        return tuple(assignment.internal_sku for assignment in allocation.assignments)

    def _load_on_hand_map(self, internal_skus: tuple[str, ...]) -> dict[str, int]:
        """批量读取余额缓存：要求与输入同序等长；类型/SKU 漂移 fail-closed。"""
        balances = self._ledger.get_balances(internal_skus)
        if isinstance(balances, (str, bytes, bytearray)) or not isinstance(balances, Sequence):
            raise _state("ledger", _REASON_STORE_INVALID,
                         "the inventory ledger returned an invalid balances result")
        items = tuple(balances)
        if len(items) != len(internal_skus):
            raise _state("ledger", _REASON_STORE_INVALID,
                         "the inventory ledger returned a mismatched balances result")
        result: dict[str, int] = {}
        for sku, item in zip(internal_skus, items):
            result[sku] = _on_hand_from_balance(sku, item, field="ledger")
        return result

    def _load_single_on_hand(self, internal_sku: str) -> int:
        """读取单 SKU 总库存（余额缓存；未开户 = 0 库存语义）。"""
        return self._load_on_hand_map((internal_sku,))[internal_sku]

    def _load_rows(self, internal_sku: str) -> tuple[ChannelAllocation, ...]:
        """读取并核验某 SKU 全部占用行（类型/SKU 归属/渠道唯一，fail-closed）。"""
        rows = self._store.get_allocations(internal_sku)
        return _validate_rows(internal_sku, rows)

    def _load_evidence(self, internal_sku: str, channel_account_key: str) -> tuple[ReconcileEvidence, ...]:
        """读取并核验某 SKU+渠道的对账证据历史（occurred_at 升序，确定性）。"""
        history = self._reconciliations.list(internal_sku, channel_account_key)
        if isinstance(history, (str, bytes, bytearray)) or not isinstance(history, Sequence):
            raise _state("reconciliations", _REASON_STORE_INVALID,
                         "the reconciliation repository returned an invalid history")
        items = tuple(history)
        for evidence in items:
            if not isinstance(evidence, ReconcileEvidence):
                raise _state("reconciliations", _REASON_STORE_INVALID,
                             "the reconciliation repository returned an invalid evidence row")
            if evidence.internal_sku != internal_sku or evidence.channel_account_key != channel_account_key:
                raise _state("reconciliations", _REASON_STORE_INVALID,
                             "the reconciliation repository returned a drifted evidence row")
        return items


# ---------------------------------------------------------------------------
# AllocationCommandService（写）
# ---------------------------------------------------------------------------


class AllocationCommandService:
    """库存可用量/渠道占用**写**服务：重分配计划编排（渠道无关、无同步 IO）。

    依赖全部为最小注入 Port（构造期 runtime_checkable 校验）：``store``
    （ReallocationStore：计划/命令/占用行唯一写面）、``reconciliations``
    （ReconciliationRepository：对账证据追加）、``skus``（SkuRegistryPort：创建时
    SKU 归属校验）、``ledger``（InventoryLedgerRepository：批准前总库存重新核验）、
    ``maintenance_gate``（InventoryWriteGate：真实对象 MaintenanceWriteGate，全部
    写命令在**任何 store IO 前**实时过门禁）。

    本服务**永不调用 ``ChannelMutationPort``、不等待渠道**：每步执行只生成持久化
    QUEUED 命令（``enqueue_step``）；结果回灌与显式对账由调用方（Worker/受控入口）
    经本服务入口提交。授权：写命令要求 ``product.write`` 能力 + 维护门禁 operation
    token ``inventory.write`` 通过；请求 ``actor_id``/``idempotency_key`` 与
    ``ExecutionContext`` 一致（防伪造）；``reason`` 必填。

    方法固定执行顺序（不可调换；任一校验失败在任何 store IO 前抛出）：

    1. 请求/上下文类型（fail-closed）；2. Capability（product.write）；3. 注入
    维护只读门禁；4. 调用者身份边界（actor/幂等键只取自执行上下文）；5. 领域校验
    （计划状态/步骤/归属/重新校验目标）；6. **恰一次** store 原子提交并返回确定性
    结果（幂等重放返回既有状态/结果，不重复写）。

    错误纪律：公开错误与 repr 永不回显输入值（message 静态、details 只含
    field+稳定 reason）；store/依赖返回类型或归属漂移 fail-closed
    （``InvalidStateError``）。
    """

    __slots__ = ("_store", "_reconciliations", "_skus", "_ledger", "_maintenance_gate", "_allow_new_allocations")

    def __init__(
        self,
        *,
        store: ReallocationStore,
        reconciliations: ReconciliationRepository,
        skus: SkuRegistryPort,
        ledger: InventoryLedgerRepository,
        maintenance_gate: InventoryWriteGate,
        allow_new_allocations: bool = True,
    ) -> None:
        _require_dependency(store, ReallocationStore, "store")
        _require_dependency(reconciliations, ReconciliationRepository, "reconciliations")
        _require_dependency(skus, SkuRegistryPort, "sku_registry")
        _require_dependency(ledger, InventoryLedgerRepository, "ledger")
        _require_dependency(maintenance_gate, InventoryWriteGate, "maintenance_gate")
        if not isinstance(allow_new_allocations, bool):
            raise TypeError("allow_new_allocations must be boolean")
        self._allow_new_allocations = allow_new_allocations
        self._store = store
        self._reconciliations = reconciliations
        self._skus = skus
        self._ledger = ledger
        self._maintenance_gate = maintenance_gate

    # ------------------------------------------------------------ create

    def create_reallocation(
        self, context: object, product_key: object, request: object,
    ) -> ReallocationPlan | ReallocationBlockedResult:
        """创建一次 SKU 重分配计划（DRAFT；纯派生，容量不足返回 BLOCKED 结果）。

        1. 全部请求 SKU 归属校验（已注册且属于指定 product_key）。
        2. 以**当前**占用行与总库存重新校验目标（冻结
           ``validate_reallocation_targets``）：重分配后占用合计 ≤ on_hand 才创建
           （BLOCKED 已超额时纯减量/先减后增修复计划可通过）；**容量不足** → 返回
           ``ReallocationBlockedResult``（不落库，含快照/本次需要/修复语义）；
           结构性违约（渠道无占用行、释放伸入 UNKNOWN 等）→ 稳定错误。
        3. 计划持久化为 DRAFT；同 (plan_id, operation_id) 同内容重放返回既有计划，
           内容漂移 / plan_id 被其它 operation 占用 → ``ConflictError``。

        返回 ``ReallocationPlan``（DRAFT）或 ``ReallocationBlockedResult``。
        """
        if not isinstance(request, CreateReallocationRequest):
            raise _invalid("request", _REASON_REQUEST_INVALID, _MSG_REQUEST_CREATE)
        context = self._require_command_context(context)
        self._require_capability(context)
        self._maintenance_gate.require_write_allowed(context, ALLOCATION_WRITE_OPERATION)
        if not self._allow_new_allocations:
            raise InvalidStateError("Local stock allocation is retired; use channel stock",
                                    details={"reason": "local_inventory_retired"})
        self._require_operation_identity(context, request.actor_id, request.idempotency_key)
        key = clean_product_key(product_key)
        require_registered_sku(self._skus, key, request.internal_sku)
        plan = _build_draft_plan(
            plan_id=request.plan_id,
            operation_id=request.operation_id,
            internal_sku=request.internal_sku,
            steps=request.steps,
        )
        existing = self._load_existing_plan(request.plan_id)
        if existing is not None:
            # 重放判定先于可行性：先前已提交的计划在重放时原样返回（批准时才重新
            # 校验目标，状态漂移由 approve 的 BLOCKED 结果/取消计划语义处理）。
            self._assert_create_replay(existing, plan)
            return existing
        rows = self._load_rows(request.internal_sku)
        on_hand = self._load_single_on_hand(request.internal_sku)
        blocked = self._blocked_result_if_infeasible(plan, rows, on_hand)
        if blocked is not None:
            return blocked
        self._store.save_plan(plan)
        return plan

    # ------------------------------------------------------------ approve

    def approve_reallocation(
        self, context: object, request: object,
    ) -> ReallocationPlan | ReallocationBlockedResult:
        """批准重分配计划（DRAFT → APPROVED）；批准前**重新校验目标合计**。

        - 计划不存在 → ``NotFoundError``；已 APPROVED → 幂等重放直接返回（批准无
          副作用，重复批准无害）；非 DRAFT（已启动/终止/UNKNOWN）→ 稳定错误。
        - 以**批准时刻的当前**占用行与总库存重新校验（并发陈旧读防护：创建后
          库存/占用变化会在此被发现）：容量不足 → 返回 ``ReallocationBlockedResult``
          （计划保持 DRAFT，可经增加总库存后重新批准 / 取消重建）；结构性违约 →
          稳定错误。
        - 通过后 DRAFT → APPROVED 并恰一次持久化（``save_plan``）。

        返回 ``ReallocationPlan``（APPROVED）或 ``ReallocationBlockedResult``。
        """
        if not isinstance(request, ReallocationPlanOperationRequest):
            raise _invalid("request", _REASON_REQUEST_INVALID, _MSG_REQUEST_PLAN_OPERATION)
        context = self._require_command_context(context)
        self._require_capability(context)
        self._maintenance_gate.require_write_allowed(context, ALLOCATION_WRITE_OPERATION)
        self._require_operation_identity(context, request.actor_id, request.idempotency_key)
        plan = self._require_plan(request.plan_id)
        if plan.status is ReallocationStatus.APPROVED:
            return plan  # 幂等重放：批准无副作用，直接返回既有已批准计划
        if plan.status is not ReallocationStatus.DRAFT:
            raise _state("status", _REASON_NOT_APPROVABLE,
                         "only a DRAFT reallocation plan may be approved")
        rows = self._load_rows(plan.internal_sku)
        on_hand = self._load_single_on_hand(plan.internal_sku)
        blocked = self._blocked_result_if_infeasible(plan, rows, on_hand)
        if blocked is not None:
            return blocked
        approved = transition_reallocation(plan, ReallocationStatus.APPROVED)
        self._store.save_plan(approved)
        return approved

    # ------------------------------------------------------------ advance

    def advance_reallocation(
        self, context: object, request: object,
    ) -> AdvanceReallocationResult:
        """启动/推进重分配计划：为**当前待执行步骤**只生成一条持久化命令。

        - DRAFT → 稳定错误（须先批准）；APPROVED → 按首步方向启动
          （DECREASING/INCREASING，冻结 ``transition_reallocation``）；执行态
          （DECREASING/INCREASING）→ 继续推进下一步；UNKNOWN → 稳定错误（只能
          显式对账后继续）；FAILED / NEEDS_REVIEW / SUCCEEDED → 终止态稳定错误。
        - 步骤命令 = QUEUED ``OccupancyChange``，change_id 由 (plan_id,
          step_index) **确定性派生**；经 ``ReallocationStore.enqueue_step`` 与
          推进后的计划**原子持久化**。Application 层**不调用渠道、不等待结果**。
        - 同一步骤重复推进（崩溃重放/双调用）内容一致 → store 幂等返回，不产生
          重复命令。

        返回 ``AdvanceReallocationResult``（推进后计划 + 已持久化命令）。
        """
        if not isinstance(request, ReallocationPlanOperationRequest):
            raise _invalid("request", _REASON_REQUEST_INVALID, _MSG_REQUEST_PLAN_OPERATION)
        context = self._require_command_context(context)
        self._require_capability(context)
        self._maintenance_gate.require_write_allowed(context, ALLOCATION_WRITE_OPERATION)
        self._require_operation_identity(context, request.actor_id, request.idempotency_key)
        plan = self._require_plan(request.plan_id)
        started = self._plan_to_start(plan)
        index = started.step_index
        pending = started.steps[index]
        change = OccupancyChange(
            change_id=_step_change_id(started.plan_id, index),
            operation_id=started.operation_id,
            internal_sku=started.internal_sku,
            channel_account_key=pending.channel_account_key,
            quantity_delta=pending.quantity_delta,
            status=OccupancyChangeStatus.QUEUED,
        )
        self._store.enqueue_step(started, change)
        return AdvanceReallocationResult(plan=started, command=change)

    # ------------------------------------------------------------ cancel

    def cancel_reallocation(self, context: object, request: object) -> ReallocationPlan:
        """取消**未启动**的重分配计划（DRAFT/APPROVED → 丢弃；占用零变化）。

        取消只对从未入队任何步骤命令的未启动计划有效（与 S5-02A“取消未发送请求
        不产生占用”一致）：经 ``ReallocationStore.discard_plan`` 幂等丢弃。已启动
        （执行中/UNKNOWN）或已终止（FAILED/NEEDS_REVIEW/SUCCEEDED）的计划不可取消
        ——FAILED/NEEDS_REVIEW 的人工修复应通过新的减量重分配表达，不得借取消抹掉
        历史。计划不存在 → ``NotFoundError``（本命令不隐式“成功”）。返回被丢弃的
        计划快照供调用方展示。
        """
        if not isinstance(request, ReallocationPlanOperationRequest):
            raise _invalid("request", _REASON_REQUEST_INVALID, _MSG_REQUEST_PLAN_OPERATION)
        context = self._require_command_context(context)
        self._require_capability(context)
        self._maintenance_gate.require_write_allowed(context, ALLOCATION_WRITE_OPERATION)
        self._require_operation_identity(context, request.actor_id, request.idempotency_key)
        plan = self._require_plan(request.plan_id)
        if plan.status not in (ReallocationStatus.DRAFT, ReallocationStatus.APPROVED):
            raise _state("status", _REASON_PLAN_NOT_CANCELLABLE,
                         "only an unstarted DRAFT or APPROVED reallocation plan may be cancelled")
        self._store.discard_plan(request.plan_id)
        return plan

    # ------------------------------------------------------------ record_step_outcome

    def record_step_outcome(
        self, context: object, plan_id: object, result: object,
    ) -> ReallocationStepOutcomeResult:
        """记录某执行中步骤的**渠道结果**（Worker/受控入口回灌；不等待渠道）。

        ``result`` = 冻结 ``ChannelQuantityChangeResult``（渠道侧身份 + outcome +
        ``occurred_at``），必须匹配该计划的 ``operation_id`` 且渠道属于计划某步骤
        （否则稳定错误，不回显身份/引用）。命令必须先已入队（QUEUED）：

        - 结果 ``confirmed`` → 冻结 ``record_reallocation_step_outcome`` 施加
          ``(delta, 0)`` 并推进计划（下标 +1/主链重算）；``apply_outcome`` 同步
          推进命令 → SUCCEEDED。
        - 结果 ``unknown`` → 增方向施加 ``(0, delta)`` 安全占用 / 减方向本地不变，
          计划**立即停止**在 UNKNOWN，后续步骤不执行（禁止自动释放/自动重发）。
        - 结果 ``failed`` → 占用**零变化**（失败保留原确认占用），计划 → FAILED。

        幂等重放：命令已处于与结果一致的终止状态（SUCCEEDED↔confirmed、
        UNKNOWN↔unknown、FAILED↔failed）→ 直接返回当前状态（不重复施加）；
        不一致（如已 SUCCEEDED 收到 failed）→ 稳定漂移错误；UNKNOWN 只能经显式
        对账离开（confirmed/failed → 稳定错误）。
        """
        if not isinstance(result, ChannelQuantityChangeResult):
            raise _invalid("result", _REASON_REQUEST_INVALID, _MSG_REQUEST_RESULT)
        context = self._require_command_context(context)
        self._require_capability(context)
        self._maintenance_gate.require_write_allowed(context, ALLOCATION_WRITE_OPERATION)
        key = clean_plan_id(plan_id)
        plan = self._require_plan(key)
        if result.operation_id != plan.operation_id:
            raise _invalid("result", _REASON_RESULT_MISMATCH,
                           "the channel result does not belong to this reallocation plan")
        step_index = _plan_step_index_for_channel(plan, result.channel_account_key)
        if step_index is None:
            raise _invalid("result", _REASON_RESULT_MISMATCH,
                           "the channel result does not match any step of this reallocation plan")
        change = self._store.get_change(_step_change_id(plan.plan_id, step_index))
        if change is None:
            raise _state("status", _REASON_STEP_NOT_ENQUEUED,
                         "a step outcome may only be recorded after its command has been enqueued")
        if not isinstance(change, OccupancyChange):
            raise _state("store", _REASON_STORE_INVALID, "the store returned an invalid change record")
        if change.status is OccupancyChangeStatus.QUEUED:
            return self._apply_first_step_outcome(plan, step_index, change, result.outcome)
        return self._replay_step_outcome(plan, step_index, change, result.outcome)

    # ------------------------------------------------------------ reconcile

    def reconcile_reallocation(
        self, context: object, plan_id: object, request: object,
    ) -> ReallocationReconcileResult:
        """**显式对账**停在 UNKNOWN 的重分配步骤（唯一合法离开计划 UNKNOWN 的入口）。

        ``plan_id`` + ``request.channel_account_key`` 确定被对账步骤；请求
        ``actor_id``/``idempotency_key`` 与执行上下文一致、``reason`` 必填。

        - 结果 ``confirmed``（对账确认按计划生效）→ 冻结
          ``reconcile_reallocation_step`` / ``reconcile_change`` 把该步转入确定
          结果（增方向 unknown→confirmed / 减方向释放 confirmed）并继续主链。
        - 结果 ``unknown``/``failed``（仍无法确定 / 确认未按计划生效）→ 占用行
          **不变**，计划与命令 → NEEDS_REVIEW（人工决定，无自动重发/释放/改目标）。
        - 每次对账追加一条 ``ReconcileEvidence``（``reconcile_id`` 幂等；actor =
          context.actor；reference 指向该计划），先 store 原子对账、后证据追加，
          两者都幂等 → 崩溃后重放收敛一致。
        """
        if not isinstance(request, ReconcileReallocationRequest):
            raise _invalid("request", _REASON_REQUEST_INVALID, _MSG_REQUEST_RECONCILE)
        context = self._require_command_context(context)
        self._require_capability(context)
        self._maintenance_gate.require_write_allowed(context, ALLOCATION_WRITE_OPERATION)
        self._require_operation_identity(context, request.actor_id, request.idempotency_key)
        key = clean_plan_id(plan_id)
        plan = self._require_plan(key)
        step_index = _plan_step_index_for_channel(plan, request.channel_account_key)
        if step_index is None:
            raise _invalid("request", _REASON_RESULT_MISMATCH,
                           "the reconcile target does not match any step of this reallocation plan")
        change = self._store.get_change(_step_change_id(plan.plan_id, step_index))
        if change is None:
            raise _state("status", _REASON_STEP_NOT_ENQUEUED,
                         "a step outcome may only be reconciled after its command has been enqueued")
        if not isinstance(change, OccupancyChange):
            raise _state("store", _REASON_STORE_INVALID, "the store returned an invalid change record")
        if change.status is OccupancyChangeStatus.UNKNOWN:
            return self._apply_first_reconcile(context, plan, step_index, change, request)
        return self._replay_reconcile(context, plan, change, request)

    # ------------------------------------------------------------ 内部：结果/对账

    def _apply_first_step_outcome(
        self,
        plan: ReallocationPlan,
        step_index: int,
        change: OccupancyChange,
        outcome: ChannelMutationOutcome,
    ) -> ReallocationStepOutcomeResult:
        """首次结果回灌：冻结纯函数推导后经 store 原子施加。"""
        if plan.status not in (ReallocationStatus.DECREASING, ReallocationStatus.INCREASING):
            raise _state("status", _REASON_STORE_INVALID,
                         "a QUEUED step command requires an executing reallocation plan")
        if plan.step_index != step_index:
            raise _state("status", _REASON_STORE_INVALID,
                         "the QUEUED step command does not match the plan pending step")
        row = self._store.get_allocation(plan.internal_sku, change.channel_account_key)
        if row is None:
            raise _state("allocation", _REASON_STORE_INVALID,
                         "the allocation row for the step channel is missing")
        row = _validate_row(plan.internal_sku, change.channel_account_key, row)
        plan_after, row_after = record_reallocation_step_outcome(plan, row, outcome)
        change_after, row_from_change = apply_outcome(change, row, outcome)
        if row_after != row_from_change:
            raise _state("allocation", _REASON_DRIFT,
                         "the pure step outcome derivation produced inconsistent rows")
        self._store.apply_step_outcome(plan_after, change_after, row_after)
        return ReallocationStepOutcomeResult(plan=plan_after, change=change_after, allocation=row_after)

    def _replay_step_outcome(
        self,
        plan: ReallocationPlan,
        step_index: int,
        change: OccupancyChange,
        outcome: ChannelMutationOutcome,
    ) -> ReallocationStepOutcomeResult:
        """终止/UNKNOWN 命令上的结果回灌：只允许同结果幂等重放，否则稳定漂移错误。"""
        recorded = change.status
        if recorded is OccupancyChangeStatus.SUCCEEDED:
            if outcome is not ChannelMutationOutcome.CONFIRMED:
                raise _state("status", _REASON_OUTCOME_DRIFT,
                             "the recorded step outcome is already confirmed; a different outcome cannot be applied")
            return self._current_outcome_state(plan, change)
        if recorded is OccupancyChangeStatus.UNKNOWN:
            if outcome is not ChannelMutationOutcome.UNKNOWN:
                raise _state("status", _REASON_RECONCILE_REQUIRED,
                             "an UNKNOWN step can only be resolved by an explicit reconcile")
            return self._current_outcome_state(plan, change)
        if recorded is OccupancyChangeStatus.FAILED:
            if outcome is not ChannelMutationOutcome.FAILED:
                raise _state("status", _REASON_FAILED_TERMINAL,
                             "the reallocation plan already failed and cannot accept another outcome")
            return self._current_outcome_state(plan, change)
        if recorded is OccupancyChangeStatus.NEEDS_REVIEW:
            raise _state("status", _REASON_NEEDS_REVIEW_TERMINAL,
                         "a needs-review step can only be handled by an explicit manual action")
        # DRAFT/CONFIRMED/CANCELLED 不可能成为计划步骤命令状态。
        raise _state("status", _REASON_STORE_INVALID,
                     "the store returned an invalid step command status")

    def _current_outcome_state(
        self, plan: ReallocationPlan, change: OccupancyChange,
    ) -> ReallocationStepOutcomeResult:
        """幂等重放：返回当前已记录状态（不重复施加、不重复写）。"""
        current_plan = self._store.get_plan(plan.plan_id)
        if current_plan is None:
            raise _state("plan", _REASON_DRIFT,
                         "the recorded step outcome lost its reallocation plan")
        current_plan = _validate_plan(current_plan)
        row = self._store.get_allocation(current_plan.internal_sku, change.channel_account_key)
        if row is None:
            raise _state("allocation", _REASON_STORE_INVALID,
                         "the allocation row for the step channel is missing")
        row = _validate_row(current_plan.internal_sku, change.channel_account_key, row)
        return ReallocationStepOutcomeResult(plan=current_plan, change=change, allocation=row)

    def _apply_first_reconcile(
        self,
        context: ExecutionContext,
        plan: ReallocationPlan,
        step_index: int,
        change: OccupancyChange,
        request: ReconcileReallocationRequest,
    ) -> ReallocationReconcileResult:
        """首次显式对账：冻结纯函数推导 + store 原子对账 + 证据追加。"""
        if plan.status is not ReallocationStatus.UNKNOWN:
            raise _state("status", _REASON_STORE_INVALID,
                         "an UNKNOWN step command requires a plan halted on UNKNOWN")
        if plan.step_index != step_index:
            raise _state("status", _REASON_STORE_INVALID,
                         "the UNKNOWN step command does not match the halted plan step")
        row = self._store.get_allocation(plan.internal_sku, change.channel_account_key)
        if row is None:
            raise _state("allocation", _REASON_STORE_INVALID,
                         "the allocation row for the step channel is missing")
        row = _validate_row(plan.internal_sku, change.channel_account_key, row)
        plan_after, row_after = reconcile_reallocation_step(plan, row, request.outcome)
        change_after, row_from_change = reconcile_change(change, row, request.outcome)
        if row_after != row_from_change:
            raise _state("allocation", _REASON_DRIFT,
                         "the pure reconcile derivation produced inconsistent rows")
        self._store.reconcile_step(plan_after, change_after, row_after)
        evidence = self._build_evidence(context, plan, change, request)
        self._reconciliations.append(evidence)
        return ReallocationReconcileResult(
            plan=plan_after, change=change_after, allocation=row_after, evidence=evidence
        )

    def _replay_reconcile(
        self,
        context: ExecutionContext,
        plan: ReallocationPlan,
        change: OccupancyChange,
        request: ReconcileReallocationRequest,
    ) -> ReallocationReconcileResult:
        """对账重放：只允许与已记录结果一致的同内容重放；否则稳定漂移错误。"""
        recorded = change.status
        if recorded is OccupancyChangeStatus.SUCCEEDED:
            if request.outcome is not ChannelMutationOutcome.CONFIRMED:
                raise _state("status", _REASON_OUTCOME_DRIFT,
                             "the recorded reconcile outcome is already confirmed")
        elif recorded is OccupancyChangeStatus.NEEDS_REVIEW:
            if request.outcome not in (ChannelMutationOutcome.UNKNOWN, ChannelMutationOutcome.FAILED):
                raise _state("status", _REASON_OUTCOME_DRIFT,
                             "the recorded reconcile outcome already sent the step to needs review")
        else:
            raise _state("status", _REASON_RECONCILE_REQUIRES_UNKNOWN,
                         "only an UNKNOWN step command may be reconciled")
        evidence = self._build_evidence(context, plan, change, request)
        self._reconciliations.append(evidence)
        current = self._current_outcome_state(plan, change)
        return ReallocationReconcileResult(
            plan=current.plan, change=current.change, allocation=current.allocation, evidence=evidence
        )

    def _build_evidence(
        self,
        context: ExecutionContext,
        plan: ReallocationPlan,
        change: OccupancyChange,
        request: ReconcileReallocationRequest,
    ) -> ReconcileEvidence:
        """构造对账证据（追加式不可变；引用指向该计划，reconcile_id 幂等）。"""
        return ReconcileEvidence(
            reconcile_id=request.reconcile_id,
            internal_sku=plan.internal_sku,
            channel_account_key=change.channel_account_key,
            outcome=request.outcome,
            reason=request.reason,
            actor_id=context.actor,
            occurred_at=request.occurred_at,
            reference_type="reallocation.plan",
            reference_id=plan.plan_id,
        )

    # ------------------------------------------------------------ 内部：命令校验

    @staticmethod
    def _require_command_context(context: object) -> ExecutionContext:
        """命令/上下文类型 fail-closed（先于一切授权与 IO）。"""
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, _MSG_CONTEXT_TYPE)
        return context

    @staticmethod
    def _require_capability(context: ExecutionContext) -> None:
        """固定 Capability 判定：占用写 = product.write（V2 5.2 后端唯一判定基础）。"""
        if not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                _MSG_PRODUCT_WRITE_CAPABILITY,
                details={"reason": _REASON_PRODUCT_WRITE_REQUIRED},
            )

    @staticmethod
    def _require_operation_identity(
        context: ExecutionContext, actor_id: str, idempotency_key: str,
    ) -> None:
        """调用者身份边界（防伪造）：actor 与幂等键**只**由执行上下文决定。"""
        if context.actor != actor_id:
            raise PermissionDeniedError(
                _MSG_ACTOR_MISMATCH,
                details={"field": "actor_id", "reason": _REASON_ACTOR_MISMATCH},
            )
        if context.idempotency_key is None:
            raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_REQUIRED,
                           _MSG_IDEMPOTENCY_REQUIRED)
        if context.idempotency_key != idempotency_key:
            raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_MISMATCH,
                           _MSG_IDEMPOTENCY_MISMATCH)

    # ------------------------------------------------------------ 内部：计划/占用读取

    def _require_plan(self, plan_id: str) -> ReallocationPlan:
        """读取并核验计划；缺失 → NotFoundError（不回显 plan_id）。"""
        plan = self._store.get_plan(plan_id)
        if plan is None:
            raise NotFoundError(
                _MSG_PLAN_NOT_FOUND,
                details={"field": "plan_id", "reason": _REASON_PLAN_NOT_FOUND},
            )
        return _validate_plan(plan)

    def _load_existing_plan(self, plan_id: str) -> ReallocationPlan | None:
        """创建前检查既有计划（幂等重放判定用）。"""
        plan = self._store.get_plan(plan_id)
        if plan is None:
            return None
        return _validate_plan(plan)

    def _assert_create_replay(
        self, existing: ReallocationPlan, derived: ReallocationPlan,
    ) -> None:
        """创建重放判定：同 plan_id + 同 operation_id 且**核心内容一致** → 重放；
        否则稳定冲突。状态迁移（DRAFT→APPROVED 等）不改 steps，故只比核心内容。"""
        if existing.operation_id != derived.operation_id:
            raise ConflictError(
                "the plan id is already used by a different operation",
                details={"field": "plan_id", "reason": _REASON_PLAN_OPERATION_CONFLICT},
            )
        if (
            existing.internal_sku != derived.internal_sku
            or existing.steps != derived.steps
        ):
            raise ConflictError(
                "the operation is already committed with a different reallocation content",
                details={"field": "plan_id", "reason": _REASON_PLAN_CONTENT_CONFLICT},
            )
        return None

    def _load_rows(self, internal_sku: str) -> tuple[ChannelAllocation, ...]:
        """读取并核验某 SKU 全部占用行（类型/SKU 归属/渠道唯一，fail-closed）。"""
        rows = self._store.get_allocations(internal_sku)
        return _validate_rows(internal_sku, rows)

    def _load_single_on_hand(self, internal_sku: str) -> int:
        """读取单 SKU 当前总库存（余额缓存；未开户 = 0 库存语义）。"""
        balances = self._ledger.get_balances((internal_sku,))
        if isinstance(balances, (str, bytes, bytearray)) or not isinstance(balances, Sequence):
            raise _state("ledger", _REASON_STORE_INVALID,
                         "the inventory ledger returned an invalid balances result")
        items = tuple(balances)
        if len(items) != 1:
            raise _state("ledger", _REASON_STORE_INVALID,
                         "the inventory ledger returned a mismatched balances result")
        return _on_hand_from_balance(internal_sku, items[0], field="ledger")

    def _blocked_result_if_infeasible(
        self, plan: ReallocationPlan, rows: tuple[ChannelAllocation, ...], on_hand: int,
    ) -> ReallocationBlockedResult | None:
        """批准/创建前可行性校验：冻结 ``validate_reallocation_targets``。

        结构性违约（渠道无行 / 释放伸入 UNKNOWN 等）原样抛稳定错误；只有
        **重分配后仍超额**（reason ``targets_exceed_on_hand``）映射为结构化
        ``ReallocationBlockedResult``（当前快照 + 本次需要 + 修复语义）。
        """
        try:
            validate_reallocation_targets(plan, rows, on_hand)
        except InvalidStateError as exc:
            if exc.details.get("reason") == "targets_exceed_on_hand":
                return self._build_blocked_result(plan, rows, on_hand)
            raise
        return None

    def _build_blocked_result(
        self, plan: ReallocationPlan, rows: tuple[ChannelAllocation, ...], on_hand: int,
    ) -> ReallocationBlockedResult:
        """构造 BLOCKED 结果（确定性推导；重分配后总占用必 > on_hand）。"""
        current_total = sum(row.total_exposure_quantity for row in rows)
        net_delta = sum(step.quantity_delta for step in plan.steps)
        projected_total = current_total + net_delta
        snapshot = derive_availability_snapshot(plan.internal_sku, on_hand, rows)
        required = projected_total - on_hand
        return ReallocationBlockedResult(
            plan_id=plan.plan_id,
            operation_id=plan.operation_id,
            internal_sku=plan.internal_sku,
            snapshot=snapshot,
            requested_net_delta=net_delta,
            projected_total=projected_total,
            required_additional=required,
        )

    @staticmethod
    def _plan_to_start(plan: ReallocationPlan) -> ReallocationPlan:
        """把计划推进到“待执行步骤”对应的启动状态（不变时返回原计划）。"""
        if plan.status is ReallocationStatus.DRAFT:
            raise _state("status", _REASON_NOT_APPROVED,
                         "a reallocation plan must be approved before it can advance")
        if plan.status is ReallocationStatus.APPROVED:
            first_delta = plan.steps[0].quantity_delta
            phase = (
                ReallocationStatus.DECREASING if first_delta < 0 else ReallocationStatus.INCREASING
            )
            return transition_reallocation(plan, phase)
        if plan.status in (ReallocationStatus.DECREASING, ReallocationStatus.INCREASING):
            if plan.step_index >= len(plan.steps):
                raise _state("status", _REASON_NO_PENDING_STEP,
                             "the reallocation plan has no pending step to execute")
            return plan
        if plan.status is ReallocationStatus.UNKNOWN:
            raise _state("status", _REASON_UNKNOWN_REQUIRES_RECONCILE,
                         "a plan halted on an UNKNOWN step must be reconciled before it can advance")
        if plan.status is ReallocationStatus.SUCCEEDED:
            raise _state("status", _REASON_NO_PENDING_STEP,
                         "the reallocation plan has already succeeded")
        if plan.status is ReallocationStatus.FAILED:
            raise _state("status", _REASON_FAILED_TERMINAL,
                         "the reallocation plan already failed and cannot advance")
        raise _state("status", _REASON_NEEDS_REVIEW_TERMINAL,
                     "a plan in needs review must be handled by an explicit manual action")


# ---------------------------------------------------------------------------
# 模块级共享清洗/核验助手（不回显输入值）
# ---------------------------------------------------------------------------


def require_registered_sku(
    skus: SkuRegistryPort, product_key: str, internal_sku: str,
) -> None:
    """SKU 归属：SKU 必须已注册且属于指定 product_key（写前拒绝；不解析 SKU）。"""
    assignment = skus.get_by_internal_sku(internal_sku)
    if assignment is None:
        raise NotFoundError(
            _MSG_SKU_NOT_FOUND,
            details={"field": "internal_sku", "reason": _REASON_SKU_NOT_FOUND},
        )
    if not isinstance(assignment, SkuAssignment):
        raise _state("sku_registry", _REASON_REGISTRY_INVALID,
                     "the sku registry returned an invalid assignment")
    if assignment.product_key != product_key:
        raise _invalid("internal_sku", _REASON_SKU_PRODUCT_MISMATCH,
                       _MSG_SKU_PRODUCT_MISMATCH)


def clean_product_key(value: object) -> str:
    """清洗必填 product_key（不解析；失败只给 field+稳定 reason）。"""
    return _clean_identity_token(value, field="product_key")


def clean_sku_key(value: object) -> str:
    """清洗必填 internal_sku（当不透明键使用，不解析）。"""
    return _clean_identity_token(value, field="internal_sku")


def clean_plan_id(value: object) -> str:
    """清洗必填 plan_id（当不透明键使用，不解析）。"""
    return _clean_identity_token(value, field="plan_id")


def _validate_plan(plan: object) -> ReallocationPlan:
    """计划类型核验（store 返回漂移 fail-closed）。"""
    if not isinstance(plan, ReallocationPlan):
        raise _state("plan", _REASON_STORE_INVALID, "the store returned an invalid reallocation plan")
    return plan


def _on_hand_from_balance(internal_sku: str, item: object, *, field: str) -> int:
    """余额缓存归一：None（未开户）= 0 库存；坏类型/SKU 漂移 fail-closed。"""
    if item is None:
        return 0
    if not isinstance(item, InventoryBalance):
        raise _state(field, _REASON_STORE_INVALID,
                     "the inventory ledger returned an invalid balance row")
    if item.internal_sku != internal_sku:
        raise _state(field, _REASON_STORE_INVALID,
                     "the inventory ledger returned a drifted balance row")
    return item.on_hand


def _validate_rows(
    internal_sku: str, rows: object,
) -> tuple[ChannelAllocation, ...]:
    """占用行批量核验：Sequence/类型/SKU 归属/渠道唯一（fail-closed，不回显值）。"""
    if isinstance(rows, (str, bytes, bytearray)) or not isinstance(rows, Sequence):
        raise _state("allocations", _REASON_STORE_INVALID, "the store returned invalid allocation rows")
    items = tuple(rows)
    seen: set[str] = set()
    for row in items:
        if not isinstance(row, ChannelAllocation):
            raise _state("allocations", _REASON_STORE_INVALID, "the store returned invalid allocation rows")
        if row.internal_sku != internal_sku:
            raise _state("allocations", _REASON_STORE_INVALID,
                         "the store returned an allocation row for another internal sku")
        if row.channel_account_key in seen:
            raise _state("allocations", _REASON_STORE_INVALID,
                         "the store returned duplicate allocation rows for one channel")
        seen.add(row.channel_account_key)
    return items


def _validate_row(internal_sku: str, channel_account_key: str, row: object) -> ChannelAllocation:
    """单行占用核验（类型/SKU/渠道身份；fail-closed）。"""
    if not isinstance(row, ChannelAllocation):
        raise _state("allocation", _REASON_STORE_INVALID, "the store returned an invalid allocation row")
    if row.internal_sku != internal_sku or row.channel_account_key != channel_account_key:
        raise _state("allocation", _REASON_STORE_INVALID,
                     "the store returned an allocation row with a mismatched identity")
    return row
