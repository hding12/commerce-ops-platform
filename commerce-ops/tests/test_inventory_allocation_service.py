"""S5-02C 库存可用量/渠道占用查询与安全重分配 Application Service 测试
（fake Ports，无 IO / 无网络 / 无 fuzz）。

覆盖（代表性正反例）：

- 依赖面：服务模块只导入冻结合同/既有 contracts，不导入 SQLite/FastAPI/渠道
  client；构造期按 runtime_checkable Protocol 校验依赖。
- 查询：Viewer 只读可调用；按 Registry 分配顺序返回逐 SKU 视图（总库存 /
  confirmed / unknown / 剩余可发布 / 缺口 / BLOCKED / 涉及账号）；未开户 = 0 库存
  语义与超额 BLOCKED；SKU 详情含逐账号对账历史（时间升序）；无 SKU 分配 / 未注册 /
  跨 Product 稳定错误；依赖返回漂移 fail-closed。
- 授权与门禁：写命令要求 product.write + 维护只读门禁（operation token
  ``inventory.write``）在**任何 store IO 前**拒绝；actor/idempotency 只取执行
  上下文；错误不回显输入值。
- 创建：请求步骤先减后增确定性归一；结构性违约（渠道无行、释放伸入 UNKNOWN、
  渠道重复、空步骤）写前拒绝；容量不足返回结构化 BLOCKED 结果（当前快照 + 本次
  需要 + 三种修复语义，不落库）；BLOCKED 已超额时纯减量/先减后增修复计划可通过；
  幂等重放与 plan_id 冲突。
- 批准：批准前以**当前**总库存/占用重新校验目标（并发陈旧读：创建后降库存 →
  BLOCKED 结果，计划保持 DRAFT；补足库存后可再批准）；重复批准幂等。
- 推进：只生成持久化 QUEUED 命令（确定性 change_id），不调用渠道；崩溃重放不产生
  重复命令；DRAFT/UNKNOWN/FAILED/NEEDS_REVIEW/SUCCEEDED 的正确拒绝。
- 步骤结果：CONFIRMED 才改变本地 confirmed；FAILED 保留原确认占用；UNKNOWN 立即
  停止并禁止释放；同结果幂等重放不重复施加（无隐式增量）；结果与计划不匹配 /
  结果先于命令 / 状态漂移稳定错误。
- 显式对账：UNKNOWN 只能 reconcile 离开（confirmed 继续主链 / unknown・failed →
  NEEDS_REVIEW）；证据按 reconcile_id 幂等、actor=context.actor、引用该计划。
- 取消：只取消未启动 DRAFT/APPROVED 计划（占用零变化）；已启动/终止拒绝。
- 重启续跑：同一 fake store 上重建服务后按存储状态继续推进/对账收敛一致。
"""

from __future__ import annotations

import datetime as dt
import itertools
from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import pytest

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
)
from commerce_ops.application.inventory.allocation_service import (
    ALLOCATION_WRITE_OPERATION,
    AdvanceReallocationResult,
    AllocationCommandService,
    AllocationQueryService,
    AllocationRepairOption,
    CreateReallocationRequest,
    ReallocationBlockedResult,
    ReallocationPlanOperationRequest,
    ReallocationReconcileResult,
    ReallocationStepOutcomeResult,
    ReallocationStore,
    ReconcileReallocationRequest,
    SkuAllocationDetailView,
    SkuAllocationView,
)
from commerce_ops.application.inventory.contracts import InventoryBalance, InventoryLedgerRepository
from commerce_ops.application.inventory.service import InventoryWriteGate
from commerce_ops.application.product.sku import (
    SkuAllocationResult,
    SkuAssignment,
    SkuGenerationBasis,
    SkuRegistryPort,
    build_internal_sku,
)
from commerce_ops.application.system import MAINTENANCE_READ_ONLY_ALLOWLIST

_SKU_A = "CAL-0001-STD"
_SKU_B = "CAL-0001-ROJ"      # 与 _SKU_A 同一 Product（p-tshirt，product_number 1）
_SKU_C = "CAL-0002-STD"      # p-pants（另一个 Product）
_PRODUCT_A = "p-tshirt"
_PRODUCT_B = "p-pants"
_CHANNEL_A = "ml-acct-a"
_CHANNEL_B = "ml-acct-b"
_CHANNEL_C = "ml-acct-c"

_IDS = itertools.count(1)


def _next_token(prefix: str) -> str:
    return f"{prefix}-{next(_IDS):04d}"


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


# --------------------------------------------------------------------------
# ExecutionContext fixture 助手
# --------------------------------------------------------------------------


def _context(
    actor: str = "alice",
    *,
    capabilities: object | None = None,
    idempotency_key: str | None = "idem-0001",
    source: Source = Source.WEB,
    triggered_by: str | None = None,
) -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=source,
        capabilities=capabilities,
        idempotency_key=idempotency_key,
        triggered_by=triggered_by,
    )


def _viewer(actor: str = "alice", **kw: object) -> ExecutionContext:
    return _context(actor, capabilities=capabilities_for_role(Role.VIEWER), **kw)


def _editor(actor: str = "alice", **kw: object) -> ExecutionContext:
    return _context(actor, capabilities=capabilities_for_role(Role.EDITOR), **kw)


def _product_write_only(actor: str = "alice", **kw: object) -> ExecutionContext:
    """只有 product.write（无 read/其它）：库存写可、查询不可。"""
    return _context(actor, capabilities=frozenset({Capability.PRODUCT_WRITE}), **kw)


def _worker(actor: str = "system:inventory-worker") -> ExecutionContext:
    """Worker 上下文（触发来源 worker；带 product.write 能力）。"""
    return _context(
        actor,
        capabilities=capabilities_for_role(Role.EDITOR),
        idempotency_key=None,
        source=Source.WORKER,
        triggered_by="system:job-runner",
    )


def _assert_details(exc: Exception, reason: str, field: str) -> None:
    assert exc.details["reason"] == reason
    assert exc.details["field"] == field
    assert set(exc.details) == {"field", "reason"}
    assert "SECRET" not in str(exc)
    assert "SECRET" not in str(exc.details)


# --------------------------------------------------------------------------
# 请求/结果 fixture 助手
# --------------------------------------------------------------------------


def _step(channel: str, delta: int) -> ReallocationStep:
    return ReallocationStep(channel_account_key=channel, quantity_delta=delta)


def _create_request(
    *,
    plan_id: str | None = None,
    operation_id: str | None = None,
    actor_id: str = "alice",
    idempotency_key: str | None = None,
    reason: str = "渠道库存重分配",
    occurred_at: dt.datetime | None = None,
    internal_sku: str = _SKU_A,
    steps: tuple[ReallocationStep, ...] = (_step(_CHANNEL_A, -1),),
) -> CreateReallocationRequest:
    return CreateReallocationRequest(
        operation_id=operation_id or _next_token("op"),
        plan_id=plan_id or _next_token("plan"),
        actor_id=actor_id,
        reason=reason,
        idempotency_key=idempotency_key or "idem-0001",
        occurred_at=_at(0) if occurred_at is None else occurred_at,
        internal_sku=internal_sku,
        steps=steps,
    )


def _plan_request(
    *,
    plan_id: str,
    actor_id: str = "alice",
    idempotency_key: str | None = None,
    reason: str = "重分配操作",
    occurred_at: dt.datetime | None = None,
) -> ReallocationPlanOperationRequest:
    return ReallocationPlanOperationRequest(
        operation_id=_next_token("op"),
        plan_id=plan_id,
        actor_id=actor_id,
        reason=reason,
        idempotency_key=idempotency_key or "idem-0001",
        occurred_at=_at(0) if occurred_at is None else occurred_at,
    )


def _reconcile_request(
    *,
    plan_id: str,
    channel_account_key: str = _CHANNEL_A,
    reconcile_id: str | None = None,
    outcome: ChannelMutationOutcome = ChannelMutationOutcome.CONFIRMED,
    actor_id: str = "alice",
    idempotency_key: str | None = None,
    reason: str = "显式对账",
    occurred_at: dt.datetime | None = None,
) -> ReconcileReallocationRequest:
    return ReconcileReallocationRequest(
        operation_id=_next_token("op"),
        plan_id=plan_id,
        channel_account_key=channel_account_key,
        reconcile_id=reconcile_id or _next_token("rec"),
        actor_id=actor_id,
        reason=reason,
        idempotency_key=idempotency_key or "idem-0001",
        occurred_at=_at(0) if occurred_at is None else occurred_at,
        outcome=outcome,
    )


def _channel_result(
    *,
    plan: ReallocationPlan,
    channel_account_key: str,
    outcome: ChannelMutationOutcome,
    occurred_at: dt.datetime | None = None,
) -> ChannelQuantityChangeResult:
    return ChannelQuantityChangeResult(
        operation_id=plan.operation_id,
        channel_account_key=channel_account_key,
        channel_reference=f"ref-{channel_account_key}",
        idempotency_key="ch-idem-1",
        outcome=outcome,
        occurred_at=_at(1) if occurred_at is None else occurred_at,
    )


def _evidence(
    *,
    sku: str = _SKU_A,
    channel_account_key: str = _CHANNEL_A,
    outcome: ChannelMutationOutcome = ChannelMutationOutcome.CONFIRMED,
    actor_id: str = "alice",
    occurred_at: dt.datetime | None = None,
    reconcile_id: str | None = None,
    reason: str = "对账",
) -> ReconcileEvidence:
    return ReconcileEvidence(
        reconcile_id=reconcile_id or _next_token("rec"),
        internal_sku=sku,
        channel_account_key=channel_account_key,
        outcome=outcome,
        reason=reason,
        actor_id=actor_id,
        occurred_at=_at(0) if occurred_at is None else occurred_at,
        reference_type="reallocation.plan",
        reference_id="plan-ref-1",
    )


# --------------------------------------------------------------------------
# fake Ports（无 IO；语义与 S5-02A/S5-02C store 契约一致）
# --------------------------------------------------------------------------


class FakeSkuRegistry:
    """内存 SkuRegistryPort：按 SKU / 按 Product 分配读取（只读 fake）。"""

    def __init__(self) -> None:
        self._by_sku: dict[str, SkuAssignment] = {}
        self._products: dict[str, SkuAllocationResult] = {}

    def add_allocation(self, allocation: SkuAllocationResult) -> None:
        for assignment in allocation.assignments:
            self._by_sku[assignment.internal_sku] = assignment
        self._products[allocation.product_key] = allocation

    def allocate_batch(self, request: object) -> SkuAllocationResult:
        raise NotImplementedError("read-only fake registry")

    def get_by_internal_sku(self, internal_sku: str) -> SkuAssignment | None:
        return self._by_sku.get(internal_sku)

    def get_by_variant(self, product_key: str, variant_key: str) -> SkuAssignment | None:
        allocation = self._products.get(product_key)
        if allocation is None:
            return None
        for assignment in allocation.assignments:
            if assignment.variant_key == variant_key:
                return assignment
        return None

    def get_product_allocation(self, product_key: str) -> SkuAllocationResult | None:
        return self._products.get(product_key)


class FakeLedger:
    """InventoryLedgerRepository fake：本服务只读余额；未开户返回 None。

    写/流水方法不在本服务面内，以显式 stub 满足 runtime_checkable Protocol。
    """

    def __init__(self) -> None:
        self.balances: dict[str, int] = {}
        self.calls: list[str] = []

    def set_balance(self, internal_sku: str, on_hand: int) -> None:
        self.balances[internal_sku] = on_hand

    def get_balance(self, internal_sku: str) -> InventoryBalance | None:
        on_hand = self.balances.get(internal_sku)
        if on_hand is None:
            return None
        return InventoryBalance(internal_sku=internal_sku, on_hand=on_hand,
                                revision=1, updated_at=_at(0))

    def get_balances(self, internal_skus: object) -> list[InventoryBalance | None]:
        self.calls.append("get_balances")
        return [self.get_balance(sku) for sku in internal_skus]  # type: ignore[union-attr]

    # ---- 本服务不消费的只读/写面（协议 stub，调用即失败） ----

    def list_movements(self, internal_sku: str, *, limit: int | None = None) -> tuple[object, ...]:
        raise NotImplementedError("ledger movements are not part of the allocation service surface")

    def list_movements_by_operation(self, operation_id: str) -> tuple[object, ...]:
        raise NotImplementedError("ledger movements are not part of the allocation service surface")

    def list_movements_by_idempotency_key(self, idempotency_key: str) -> tuple[object, ...]:
        raise NotImplementedError("ledger movements are not part of the allocation service surface")

    def commit_adjustment(self, request: object) -> object:
        raise NotImplementedError("ledger writes are not part of the allocation service surface")

    def commit_stocktake(self, request: object) -> object:
        raise NotImplementedError("ledger writes are not part of the allocation service surface")

    def commit_reclassify(self, request: object) -> object:
        raise NotImplementedError("ledger writes are not part of the allocation service surface")

    def commit_reclassify_batch(self, requests: object) -> object:
        raise NotImplementedError("ledger writes are not part of the allocation service surface")


class FakeReconciliations:
    """内存 ReconciliationRepository：追加幂等 + 确定性 list（fake）。"""

    def __init__(self) -> None:
        self._by_id: dict[str, ReconcileEvidence] = {}
        self._rows: list[ReconcileEvidence] = []
        self.calls: list[str] = []

    def append(self, evidence: ReconcileEvidence) -> None:
        self.calls.append("append")
        existing = self._by_id.get(evidence.reconcile_id)
        if existing is not None:
            if existing != evidence:
                raise ConflictError(
                    "a reconcile evidence with the same id already exists with different content",
                    details={"field": "reconcile_id", "reason": "record_conflict"},
                )
            return
        self._by_id[evidence.reconcile_id] = evidence
        self._rows.append(evidence)

    def list(self, internal_sku: str, channel_account_key: str) -> tuple[ReconcileEvidence, ...]:
        self.calls.append("list")
        rows = [
            row for row in self._rows
            if row.internal_sku == internal_sku and row.channel_account_key == channel_account_key
        ]
        return tuple(sorted(rows, key=lambda row: (row.occurred_at, row.reconcile_id)))


class FakeStore:
    """内存 ReallocationStore fake：计划/命令/占用行 + 幂等与冲突契约。

    写方法记录调用名到 ``calls``（测试断言“门禁拒绝在 store IO 前”用）；每次 store
    写都校验内容/身份冲突（内容漂移 → ``ConflictError``）。占用行写只接受服务传入
    的 ``resulting`` 行（纯函数已推导），不做重复数量推导——服务层不变量测试覆盖
    “无隐式增量”。
    """

    def __init__(self) -> None:
        self.plans: dict[str, ReallocationPlan] = {}
        self.changes: dict[str, OccupancyChange] = {}
        self.rows: dict[tuple[str, str], ChannelAllocation] = {}
        self.calls: list[str] = []

    # ---- 铺底助手（测试自建，非服务面） ----

    def set_row(self, sku: str, channel: str, confirmed: int = 0, unknown: int = 0) -> None:
        self.rows[(sku, channel)] = ChannelAllocation(
            internal_sku=sku,
            channel_account_key=channel,
            confirmed_quantity=confirmed,
            unknown_exposure_quantity=unknown,
        )

    def reset_calls(self) -> None:
        self.calls.clear()

    def plan_count(self) -> int:
        return len(self.plans)

    # ---- ReallocationStore ----

    def get_plan(self, plan_id: str) -> ReallocationPlan | None:
        return self.plans.get(plan_id)

    def get_change(self, change_id: str) -> OccupancyChange | None:
        return self.changes.get(change_id)

    def get_allocation(self, internal_sku: str, channel_account_key: str) -> ChannelAllocation | None:
        return self.rows.get((internal_sku, channel_account_key))

    def get_allocations(self, internal_sku: str) -> tuple[ChannelAllocation, ...]:
        rows = [row for (sku, _), row in sorted(self.rows.items()) if sku == internal_sku]
        return tuple(sorted(rows, key=lambda row: row.channel_account_key))

    def save_plan(self, plan: ReallocationPlan) -> None:
        self.calls.append("save_plan")
        self._put_plan(plan)

    def enqueue_step(self, plan: ReallocationPlan, change: OccupancyChange) -> None:
        self.calls.append("enqueue_step")
        self._require_queued_step_match(plan, change)
        self._put_plan(plan)
        self._put_change(change)

    def apply_step_outcome(
        self, plan: ReallocationPlan, change: OccupancyChange, resulting: ChannelAllocation,
    ) -> None:
        self.calls.append("apply_step_outcome")
        self._put_plan(plan)
        self._put_change(change)
        self.rows[(resulting.internal_sku, resulting.channel_account_key)] = resulting

    def reconcile_step(
        self, plan: ReallocationPlan, change: OccupancyChange, resulting: ChannelAllocation,
    ) -> None:
        self.calls.append("reconcile_step")
        self._put_plan(plan)
        self._put_change(change)
        self.rows[(resulting.internal_sku, resulting.channel_account_key)] = resulting

    def discard_plan(self, plan_id: str) -> None:
        self.calls.append("discard_plan")
        plan = self.plans.get(plan_id)
        if plan is None:
            return  # 幂等：已丢弃
        if plan.status not in (ReallocationStatus.DRAFT, ReallocationStatus.APPROVED):
            raise InvalidStateError(
                "only an unstarted DRAFT or APPROVED reallocation plan may be cancelled",
                details={"field": "status", "reason": "plan_not_cancellable"},
            )
        del self.plans[plan_id]

    # ---- 内部 ----

    def _put_plan(self, plan: ReallocationPlan) -> None:
        existing = self.plans.get(plan.plan_id)
        if existing is not None and (
            existing.operation_id != plan.operation_id
            or existing.internal_sku != plan.internal_sku
            or existing.steps != plan.steps
        ):
            raise ConflictError(
                "the plan id is already committed with different content",
                details={"field": "plan_id", "reason": "plan_content_conflict"},
            )
        self.plans[plan.plan_id] = plan

    def _put_change(self, change: OccupancyChange) -> None:
        existing = self.changes.get(change.change_id)
        if existing is None:
            self.changes[change.change_id] = change
            return
        if (
            existing.operation_id != change.operation_id
            or existing.internal_sku != change.internal_sku
            or existing.channel_account_key != change.channel_account_key
            or existing.quantity_delta != change.quantity_delta
        ):
            raise ConflictError(
                "the change id is already committed with different identity content",
                details={"field": "change_id", "reason": "change_conflict"},
            )
        # 同一命令的身份字段不变时只允许确定性状态迁移（02A 状态机）与幂等重放。
        allowed_from = {
            OccupancyChangeStatus.QUEUED: frozenset({
                OccupancyChangeStatus.SUCCEEDED,
                OccupancyChangeStatus.UNKNOWN,
                OccupancyChangeStatus.FAILED,
            }),
            OccupancyChangeStatus.UNKNOWN: frozenset({
                OccupancyChangeStatus.SUCCEEDED,
                OccupancyChangeStatus.NEEDS_REVIEW,
            }),
        }
        if existing.status == change.status:
            return  # 幂等重放
        if (
            existing.status in allowed_from
            and change.status in allowed_from[existing.status]
        ):
            self.changes[change.change_id] = change
            return
        raise ConflictError(
            "the change id is already committed with a conflicting status",
            details={"field": "change_id", "reason": "change_conflict"},
        )

    def _require_queued_step_match(self, plan: ReallocationPlan, change: OccupancyChange) -> None:
        if change.status is not OccupancyChangeStatus.QUEUED:
            raise InvalidStateError(
                "an enqueued step command must be QUEUED",
                details={"field": "change", "reason": "invalid_status"},
            )
        if plan.step_index >= len(plan.steps):
            raise InvalidStateError(
                "the reallocation plan has no pending step to execute",
                details={"field": "status", "reason": "no_pending_step"},
            )
        pending = plan.steps[plan.step_index]
        if (
            change.operation_id != plan.operation_id
            or change.internal_sku != plan.internal_sku
            or change.channel_account_key != pending.channel_account_key
            or change.quantity_delta != pending.quantity_delta
        ):
            raise InvalidStateError(
                "the queued command must match the pending reallocation step",
                details={"field": "change", "reason": "step_mismatch"},
            )


class FakeGate:
    """InventoryWriteGate fake：维护只读开关 + 调用记录。"""

    def __init__(self) -> None:
        self.maintenance = False
        self.calls: list[tuple[str, str]] = []

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        self.calls.append((context.actor, operation))
        if self.maintenance:
            raise PermissionDeniedError(
                "operation is not allowed while the system is in maintenance read-only mode",
                details={"reason": "maintenance_read_only"},
            )


# --------------------------------------------------------------------------
# 基础数据 / world
# --------------------------------------------------------------------------


def _default_basis() -> SkuGenerationBasis:
    return SkuGenerationBasis(style_key="default")


def _color_basis() -> SkuGenerationBasis:
    return SkuGenerationBasis(style_key="default", color="Rojo claro", color_code="ROJ")


def _assignment(
    *, product_key: str, product_id: str, variant_key: str, basis: SkuGenerationBasis,
    product_number: int = 1,
) -> SkuAssignment:
    return SkuAssignment(
        internal_sku=build_internal_sku("CAL", product_number, basis),
        product_id=product_id,
        product_key=product_key,
        product_type_key="tshirt",
        variant_id=f"variant-{variant_key}",
        variant_key=variant_key,
        category_code="CAL",
        product_number=product_number,
        basis=basis,
        product_legacy_key=False,
        variant_legacy_key=False,
        assigned_at=_at(0),
    )


def _allocation(product_key: str, assignments: tuple[SkuAssignment, ...]) -> SkuAllocationResult:
    first = assignments[0]
    return SkuAllocationResult(
        product_id=first.product_id,
        product_key=product_key,
        product_type_key=first.product_type_key,
        category_code=first.category_code,
        product_number=first.product_number,
        product_legacy_key=first.product_legacy_key,
        assignments=assignments,
    )


def _build_world() -> SimpleNamespace:
    registry = FakeSkuRegistry()
    registry.add_allocation(
        _allocation(_PRODUCT_A, (
            _assignment(product_key=_PRODUCT_A, product_id="prod-1",
                        variant_key="std", basis=_default_basis()),
            _assignment(product_key=_PRODUCT_A, product_id="prod-1",
                        variant_key="red", basis=_color_basis()),
        ))
    )
    registry.add_allocation(
        _allocation(_PRODUCT_B, (
            _assignment(product_key=_PRODUCT_B, product_id="prod-2",
                        variant_key="std", product_number=2, basis=_default_basis()),
        ))
    )
    store = FakeStore()
    store.set_row(_SKU_A, _CHANNEL_A, confirmed=8, unknown=0)
    store.set_row(_SKU_A, _CHANNEL_B, confirmed=4, unknown=0)
    store.set_row(_SKU_C, _CHANNEL_A, confirmed=0, unknown=0)
    ledger = FakeLedger()
    ledger.set_balance(_SKU_A, 15)
    ledger.set_balance(_SKU_C, 3)
    reconciliations = FakeReconciliations()
    gate = FakeGate()
    query = AllocationQueryService(
        skus=registry, ledger=ledger, store=store, reconciliations=reconciliations,
    )
    commands = AllocationCommandService(
        store=store, reconciliations=reconciliations, skus=registry, ledger=ledger,
        maintenance_gate=gate,
    )
    return SimpleNamespace(
        registry=registry, store=store, ledger=ledger, reconciliations=reconciliations,
        gate=gate, query=query, commands=commands,
        product_a=_PRODUCT_A, product_b=_PRODUCT_B,
        sku_a=_SKU_A, sku_b=_SKU_B, sku_c=_SKU_C,
        channel_a=_CHANNEL_A, channel_b=_CHANNEL_B, channel_c=_CHANNEL_C,
    )


@pytest.fixture
def world() -> SimpleNamespace:
    return _build_world()


# ==========================================================================
# 依赖面 / 结构
# ==========================================================================


def test_ports_are_runtime_checkable_and_narrow() -> None:
    assert isinstance(FakeStore(), ReallocationStore)
    assert isinstance(FakeReconciliations(), ReconciliationRepository)
    assert isinstance(FakeGate(), InventoryWriteGate)
    assert isinstance(FakeLedger(), InventoryLedgerRepository)
    assert isinstance(FakeSkuRegistry(), SkuRegistryPort)


def test_service_module_import_surface_is_pure() -> None:
    """服务模块不导入 SQLite/FastAPI/渠道 client/锁/IO 模块（源码级不变量）。"""
    import pathlib
    import commerce_ops.application.inventory.allocation_service as service_module

    assert service_module.ALLOCATION_WRITE_OPERATION == "inventory.write"
    assert service_module.ALLOCATION_WRITE_OPERATION not in MAINTENANCE_READ_ONLY_ALLOWLIST
    module_path = pathlib.Path(
        "commerce-ops/src/commerce_ops/application/inventory/allocation_service.py"
    )
    # 只检查 import 语句（docstring 会合法地提及“不导入 SQLite/FastAPI/ChannelMutationPort”
    # 等边界表述）：服务模块除标准库/冻结合同外不得导入任何实现/IO/渠道符号。
    import_lines = [
        line for line in module_path.read_text(encoding="utf-8").splitlines()
        if line.startswith(("import ", "from "))
    ]
    assert import_lines, "module has no import statements"
    forbidden = (
        "sqlite",
        "fastapi",
        "httpx",
        "requests",
        "aiohttp",
        "ChannelMutationPort",
        "threading",
        "subprocess",
        "socket",
        "infrastructure",
        "web",
        "worker",
        "cli",
    )
    for token in forbidden:
        for line in import_lines:
            assert token not in line, f"service module must not import {token}"


def test_frozen_dtos_remain_immutable() -> None:
    with pytest.raises(FrozenInstanceError):
        _step(_CHANNEL_A, -1).quantity_delta = 2  # type: ignore[misc]
    plan = _build_draft_plan_via_create(_SKU_A)
    with pytest.raises(FrozenInstanceError):
        plan.status = ReallocationStatus.APPROVED  # type: ignore[misc]


def _build_draft_plan_via_create(sku: str) -> ReallocationPlan:
    return ReallocationPlan(
        plan_id="plan-x",
        operation_id="op-x",
        internal_sku=sku,
        steps=(ReallocationStep(channel_account_key=_CHANNEL_A, quantity_delta=-1),),
        status=ReallocationStatus.DRAFT,
        step_index=0,
    )


# ==========================================================================
# 查询：可用量 / 占用 / 历史
# ==========================================================================


def test_query_product_availability_viewer_readable_and_ordered(world: SimpleNamespace) -> None:
    views = world.query.get_product_availability(world.product_a, _viewer())
    assert [view.internal_sku for view in views] == [world.sku_a, world.sku_b]
    sku_a_view = views[0]
    # sku_a: on_hand 15；A 行 conf 8；B 行 conf 4 → confirmed 12 / unknown 0 / 余 3。
    assert isinstance(sku_a_view, SkuAllocationView)
    assert sku_a_view.snapshot.on_hand == 15
    assert sku_a_view.snapshot.confirmed_allocated == 12
    assert sku_a_view.snapshot.unknown_exposure == 0
    assert sku_a_view.snapshot.remaining_publishable == 3
    assert sku_a_view.snapshot.shortage == 0
    assert sku_a_view.snapshot.blocked is False
    assert [row.channel_account_key for row in sku_a_view.accounts] == [
        world.channel_a, world.channel_b,
    ]
    # sku_b 无行无余额 → 0/0/0。
    sku_b_view = views[1]
    assert sku_b_view.snapshot.on_hand == 0
    assert sku_b_view.snapshot.remaining_publishable == 0
    assert sku_b_view.snapshot.shortage == 0
    assert sku_b_view.accounts == ()


def test_query_unknown_exposure_and_blocked_shortage(world: SimpleNamespace) -> None:
    world.store.set_row(world.sku_a, world.channel_a, confirmed=8, unknown=2)
    world.store.set_row(world.sku_a, world.channel_b, confirmed=4, unknown=0)
    world.ledger.set_balance(world.sku_a, 15)
    view = world.query.get_sku_availability(world.product_a, world.sku_a, _viewer())
    snapshot = view.snapshot
    assert snapshot.confirmed_allocated == 12
    assert snapshot.unknown_exposure == 2
    assert snapshot.remaining_publishable == 1
    assert snapshot.shortage == 0
    # 缩量/盘点后 on_hand=10 < 14 占用 → BLOCKED（shortage=4、remaining=0）。
    world.ledger.set_balance(world.sku_a, 10)
    blocked_view = world.query.get_sku_availability(world.product_a, world.sku_a, _viewer())
    assert blocked_view.snapshot.blocked is True
    assert blocked_view.snapshot.shortage == 4
    assert blocked_view.snapshot.remaining_publishable == 0


def test_query_missing_balance_means_zero_inventory(world: SimpleNamespace) -> None:
    # sku_b 账本未开户（无余额）+ 无占用行 → on_hand 0，且不报错。
    view = world.query.get_sku_availability(world.product_a, world.sku_b, _viewer())
    assert view.snapshot.on_hand == 0
    assert view.snapshot.confirmed_allocated == 0
    # 未开户但有占用行 → 超额事实可保存并进入 BLOCKED。
    world.store.set_row(world.sku_b, world.channel_a, confirmed=3, unknown=0)
    view = world.query.get_sku_availability(world.product_a, world.sku_b, _viewer())
    assert view.snapshot.on_hand == 0
    assert view.snapshot.shortage == 3
    assert view.snapshot.blocked is True


def test_query_sku_detail_includes_account_reconcile_history(world: SimpleNamespace) -> None:
    world.reconciliations.append(
        _evidence(sku=world.sku_a, channel_account_key=world.channel_b,
                  occurred_at=_at(30), reconcile_id="rec-b-1")
    )
    world.reconciliations.append(
        _evidence(sku=world.sku_a, channel_account_key=world.channel_a,
                  occurred_at=_at(20), reconcile_id="rec-a-1")
    )
    world.reconciliations.append(
        _evidence(sku=world.sku_a, channel_account_key=world.channel_a,
                  occurred_at=_at(10), reconcile_id="rec-a-0")
    )
    view = world.query.get_sku_availability(world.product_a, world.sku_a, _viewer())
    assert isinstance(view, SkuAllocationDetailView)
    # 展平顺序：账号升序（a 在 b 前）；账号内 (occurred_at, reconcile_id) 升序。
    assert [evidence.reconcile_id for evidence in view.history] == [
        "rec-a-0", "rec-a-1", "rec-b-1",
    ]
    assert all(evidence.internal_sku == world.sku_a for evidence in view.history)
    assert [evidence.occurred_at.tzinfo is not None for evidence in view.history]


def test_query_product_without_allocation_raises_not_found() -> None:
    registry = FakeSkuRegistry()
    store = FakeStore()
    ledger = FakeLedger()
    query = AllocationQueryService(
        skus=registry, ledger=ledger, store=store, reconciliations=FakeReconciliations(),
    )
    with pytest.raises(NotFoundError) as exc:
        query.get_product_availability("p-ghost", _viewer())
    _assert_details(exc.value, "product_allocation_missing", "product_key")


def test_query_requires_read_capability(world: SimpleNamespace) -> None:
    with pytest.raises(PermissionDeniedError) as exc:
        world.query.get_product_availability(world.product_a, _product_write_only())
    assert exc.value.details["reason"] == "read_required"
    with pytest.raises(PermissionDeniedError):
        world.query.get_sku_availability(world.product_a, world.sku_a, _product_write_only())


def test_query_sku_membership_checks(world: SimpleNamespace) -> None:
    # 未注册 SKU → NotFound；跨 Product → InvalidArgumentError（不回显值）。
    with pytest.raises(NotFoundError) as exc:
        world.query.get_sku_availability(world.product_a, "CAL-9999-STD", _viewer())
    _assert_details(exc.value, "sku_not_found", "internal_sku")
    with pytest.raises(InvalidArgumentError) as exc:
        world.query.get_sku_availability(world.product_a, world.sku_c, _viewer())
    _assert_details(exc.value, "sku_product_mismatch", "internal_sku")


def test_query_fails_closed_on_dependency_drift(world: SimpleNamespace) -> None:
    class DriftStore(FakeStore):
        def get_allocations(self, internal_sku: str) -> tuple[ChannelAllocation, ...]:
            return (ChannelAllocation(internal_sku="CAL-OTHER", channel_account_key="x"),)

    drift_query = AllocationQueryService(
        skus=world.registry, ledger=world.ledger, store=DriftStore(),
        reconciliations=world.reconciliations,
    )
    with pytest.raises(InvalidStateError) as exc:
        drift_query.get_product_availability(world.product_a, _viewer())
    assert exc.value.details["reason"] == "store_invalid"


# ==========================================================================
# 授权 / 门禁 / 身份
# ==========================================================================


@pytest.mark.parametrize("command", [
    "create", "approve", "advance", "cancel", "outcome", "reconcile",
])
def test_maintenance_gate_blocks_every_command_before_store_io(
    world: SimpleNamespace, command: str,
) -> None:
    world.gate.maintenance = True
    context = _editor()
    with pytest.raises(PermissionDeniedError) as exc:
        if command == "create":
            world.commands.create_reallocation(context, world.product_a, _create_request())
        elif command == "approve":
            world.commands.approve_reallocation(context, _plan_request(plan_id="plan-x"))
        elif command == "advance":
            world.commands.advance_reallocation(context, _plan_request(plan_id="plan-x"))
        elif command == "cancel":
            world.commands.cancel_reallocation(context, _plan_request(plan_id="plan-x"))
        elif command == "outcome":
            plan = ReallocationPlan(
                plan_id="plan-x", operation_id="op-x", internal_sku=world.sku_a,
                steps=(ReallocationStep(channel_account_key=world.channel_a, quantity_delta=-1),),
            )
            world.commands.record_step_outcome(
                context, "plan-x",
                _channel_result(plan=plan, channel_account_key=world.channel_a,
                                outcome=ChannelMutationOutcome.CONFIRMED),
            )
        else:
            world.commands.reconcile_reallocation(
                context, "plan-x", _reconcile_request(plan_id="plan-x"))
    assert exc.value.details["reason"] == "maintenance_read_only"
    assert world.store.calls == []
    assert world.gate.calls and world.gate.calls[-1] == ("alice", ALLOCATION_WRITE_OPERATION)


def test_write_commands_require_product_write_capability(world: SimpleNamespace) -> None:
    with pytest.raises(PermissionDeniedError) as exc:
        world.commands.create_reallocation(_viewer(), world.product_a, _create_request())
    assert exc.value.details["reason"] == "product_write_required"
    assert world.store.calls == []


def test_command_identity_actor_and_idempotency_boundary(world: SimpleNamespace) -> None:
    request = _create_request(actor_id="bob")
    with pytest.raises(PermissionDeniedError) as exc:
        world.commands.create_reallocation(_editor(), world.product_a, request)
    _assert_details(exc.value, "actor_mismatch", "actor_id")
    assert world.store.calls == []
    # 幂等键只取自 context：缺失 / 不一致都写前拒绝。
    request = _create_request()
    with pytest.raises(InvalidArgumentError) as exc:
        world.commands.create_reallocation(
            _editor(idempotency_key=None), world.product_a, request)
    _assert_details(exc.value, "idempotency_key_required", "idempotency_key")
    mismatch = _create_request(idempotency_key="other-key")
    with pytest.raises(InvalidArgumentError) as exc:
        world.commands.create_reallocation(_editor(), world.product_a, mismatch)
    _assert_details(exc.value, "idempotency_key_mismatch", "idempotency_key")
    assert world.store.calls == []


def test_errors_never_echo_input_values(world: SimpleNamespace) -> None:
    # 未注册 SKU：details 只含 field+reason，公开 message 不含 SKU 值。
    request = _create_request(internal_sku="SECRET-SKU-9")
    with pytest.raises(NotFoundError) as exc:
        world.commands.create_reallocation(_editor(), world.product_a, request)
    _assert_details(exc.value, "sku_not_found", "internal_sku")
    # 计划不存在：不回显 plan_id。
    with pytest.raises(NotFoundError) as exc:
        world.commands.approve_reallocation(
            _editor(), _plan_request(plan_id="SECRET-PLAN"))
    _assert_details(exc.value, "plan_not_found", "plan_id")


def test_request_dto_rejects_bad_shapes() -> None:
    with pytest.raises(InvalidArgumentError):
        _create_request(steps=())  # 空步骤
    with pytest.raises(InvalidArgumentError) as exc:
        _create_request(steps=(_step(_CHANNEL_A, -1), _step(_CHANNEL_A, 2)))  # 渠道重复
    _assert_details(exc.value, "duplicate_channel", "steps")
    with pytest.raises(InvalidArgumentError):
        _create_request(reason="   ")  # reason 必填
    naive = dt.datetime(2026, 1, 1)
    with pytest.raises(ValueError):
        _create_request(occurred_at=naive)  # naive = 编程错误


# ==========================================================================
# 创建（create）
# ==========================================================================


def test_create_orders_steps_decrease_first_deterministically(world: SimpleNamespace) -> None:
    # 请求步骤（混合顺序）→ 服务确定性归一为先减后增；结果只依赖请求内容。
    steps = (_step(world.channel_b, 2), _step(world.channel_a, -5))
    result = world.commands.create_reallocation(
        _editor(), world.product_a,
        _create_request(steps=steps, plan_id="plan-order", operation_id="op-order"),
    )
    assert isinstance(result, ReallocationPlan)
    assert result.status is ReallocationStatus.DRAFT
    assert [(s.channel_account_key, s.quantity_delta) for s in result.steps] == [
        (world.channel_a, -5), (world.channel_b, 2),
    ]
    stored = world.store.get_plan("plan-order")
    assert stored == result
    assert world.store.plan_count() == 1


def test_create_structural_violations_rejected_before_store_io(world: SimpleNamespace) -> None:
    # 渠道没有占用行。
    with pytest.raises(InvalidStateError) as exc:
        world.commands.create_reallocation(
            _editor(), world.product_a,
            _create_request(steps=(_step(world.channel_c, 2),)))
    _assert_details(exc.value, "channel_not_allocated", "steps")
    # 释放伸入 UNKNOWN（unknown 不是可释放库存）。
    world.store.set_row(world.sku_a, world.channel_a, confirmed=1, unknown=3)
    with pytest.raises(InvalidStateError) as exc:
        world.commands.create_reallocation(
            _editor(), world.product_a,
            _create_request(steps=(_step(world.channel_a, -2),)))
    _assert_details(exc.value, "unknown_not_releasable", "release_quantity")
    assert world.store.plan_count() == 0
    assert world.store.calls == []


def test_create_membership_checks(world: SimpleNamespace) -> None:
    with pytest.raises(NotFoundError):
        world.commands.create_reallocation(
            _editor(), world.product_a, _create_request(internal_sku="CAL-9999-STD"))
    with pytest.raises(InvalidArgumentError) as exc:
        world.commands.create_reallocation(
            _editor(), world.product_a, _create_request(internal_sku=world.sku_c))
    _assert_details(exc.value, "sku_product_mismatch", "internal_sku")
    assert world.store.plan_count() == 0


def test_create_replay_is_idempotent_and_conflicts_on_drift(world: SimpleNamespace) -> None:
    request = _create_request(plan_id="plan-r", operation_id="op-r",
                              )
    first = world.commands.create_reallocation(_editor(), world.product_a, request)
    assert isinstance(first, ReallocationPlan)
    second = world.commands.create_reallocation(_editor(), world.product_a, request)
    assert second == first
    assert world.store.plan_count() == 1
    # 同一 plan_id 被另一 operation 使用 → ConflictError（不回显值）。
    drifted = _create_request(plan_id="plan-r", operation_id="op-other",
                              )
    with pytest.raises(ConflictError) as exc:
        world.commands.create_reallocation(_editor(), world.product_a, drifted)
    _assert_details(exc.value, "plan_operation_conflict", "plan_id")
    # 创建后计划已批准，重放 create（同 op 同内容）仍幂等返回既有计划。
    approved = world.commands.approve_reallocation(
        _editor(), _plan_request(plan_id="plan-r"))
    assert isinstance(approved, ReallocationPlan)
    replayed = world.commands.create_reallocation(_editor(), world.product_a, request)
    assert replayed.plan_id == "plan-r"
    assert replayed.status is ReallocationStatus.APPROVED


# ==========================================================================
# BLOCKED 结果与修复语义
# ==========================================================================


def test_create_infeasible_returns_blocked_result_with_repair_semantics(
    world: SimpleNamespace,
) -> None:
    # on_hand 15、已占用 12（余 3）：请求 ml-b 再 +5 → 重分配后 17 > 15 → BLOCKED。
    result = world.commands.create_reallocation(
        _editor(), world.product_a,
        _create_request(steps=(_step(world.channel_b, 5),), plan_id="plan-blocked",
                        operation_id="op-blocked"),
    )
    assert isinstance(result, ReallocationBlockedResult)
    assert result.plan_id == "plan-blocked"
    assert result.snapshot.on_hand == 15
    assert result.snapshot.confirmed_allocated == 12
    assert result.snapshot.unknown_exposure == 0
    assert result.snapshot.remaining_publishable == 3
    assert result.snapshot.shortage == 0
    assert result.requested_net_delta == 5
    assert result.projected_total == 17
    assert result.required_additional == 2
    assert set(result.repair_options) == {
        AllocationRepairOption.INCREASE_ON_HAND,
        AllocationRepairOption.REDUCE_TARGET,
        AllocationRepairOption.CANCEL_PLAN,
    }
    # 未落库：取消计划的确定性语义 = 不创建（plan 不存在）。
    assert world.store.get_plan("plan-blocked") is None
    assert world.store.plan_count() == 0
    assert "SECRET" not in repr(result)


def test_blocked_result_numbers_on_already_blocked_sku(world: SimpleNamespace) -> None:
    # on_hand 5、当前占用 12（BLOCKED，shortage 7）：请求 ml-a -3（净减不足）→
    # 最终 9 > 5 → BLOCKED；纯减量足以回到 ≤ on_hand 的计划则被允许（修复入口）。
    world.ledger.set_balance(world.sku_a, 5)
    blocked = world.commands.create_reallocation(
        _editor(), world.product_a,
        _create_request(steps=(_step(world.channel_a, -3),)),
    )
    assert isinstance(blocked, ReallocationBlockedResult)
    assert blocked.snapshot.shortage == 7
    assert blocked.snapshot.blocked is True
    assert blocked.snapshot.remaining_publishable == 0
    assert blocked.required_additional == 4
    assert world.store.plan_count() == 0
    # 纯减量（净 -7）→ 最终 5 ≤ 5 → 允许创建（BLOCKED 修复入口）。
    repair = world.commands.create_reallocation(
        _editor(), world.product_a,
        _create_request(steps=(_step(world.channel_a, -7),), plan_id="plan-repair",
                        operation_id="op-repair"),
    )
    assert isinstance(repair, ReallocationPlan)
    assert world.store.get_plan("plan-repair") == repair


def test_blocked_result_repr_and_options_never_echo_request(world: SimpleNamespace) -> None:
    result = world.commands.create_reallocation(
        _editor(), world.product_a,
        _create_request(steps=(_step(world.channel_b, 9),)),
    )
    assert isinstance(result, ReallocationBlockedResult)
    assert AllocationRepairOption.parse("increase_on_hand") is AllocationRepairOption.INCREASE_ON_HAND
    with pytest.raises(InvalidArgumentError):
        AllocationRepairOption.parse("reduce")


# ==========================================================================
# 批准（approve）与并发陈旧读
# ==========================================================================


def test_approve_transitions_to_approved_and_reapproval_is_idempotent(
    world: SimpleNamespace,
) -> None:
    created = world.commands.create_reallocation(
        _editor(), world.product_a, _create_request())
    assert isinstance(created, ReallocationPlan)
    approved = world.commands.approve_reallocation(
        _editor(), _plan_request(plan_id=created.plan_id))
    assert isinstance(approved, ReallocationPlan)
    assert approved.status is ReallocationStatus.APPROVED
    assert world.store.get_plan(created.plan_id) == approved
    calls_after_first = len(world.store.calls)
    # 已 APPROVED 再批准 = 幂等重放（无副作用，不重复写）。
    again = world.commands.approve_reallocation(
        _editor(), _plan_request(plan_id=created.plan_id))
    assert again == approved
    assert len(world.store.calls) == calls_after_first


def test_approve_revalidates_targets_against_current_state(world: SimpleNamespace) -> None:
    # 创建时 on_hand 20 可行；批准前（并发/盘点）降为 12 → 批准返回 BLOCKED，
    # 计划保持 DRAFT；补足库存后可再批准成功（增加总库存修复语义）。
    created = world.commands.create_reallocation(
        _editor(), world.product_a,
        _create_request(steps=(_step(world.channel_b, 3),), plan_id="plan-approve",
                        operation_id="op-approve"),
    )
    assert isinstance(created, ReallocationPlan)
    # 创建后状态漂移（总库存下降）不影响 create 重放：原样返回既有 DRAFT 计划。
    world.ledger.set_balance(world.sku_a, 12)
    replayed = world.commands.create_reallocation(
        _editor(), world.product_a,
        _create_request(steps=(_step(world.channel_b, 3),), plan_id="plan-approve",
                        operation_id="op-approve"),
    )
    assert replayed == created
    blocked = world.commands.approve_reallocation(
        _editor(), _plan_request(plan_id="plan-approve"))
    assert isinstance(blocked, ReallocationBlockedResult)
    assert blocked.snapshot.on_hand == 12
    # 当前占用 12 + 请求 3 = 15 > 12 → 需要额外 3 件（降低数量/增加总库存的确定性量）。
    assert blocked.required_additional == 3
    stored = world.store.get_plan("plan-approve")
    assert stored is not None and stored.status is ReallocationStatus.DRAFT
    # 补足总库存（增加总库存修复）→ 重新批准成功。
    world.ledger.set_balance(world.sku_a, 20)
    approved = world.commands.approve_reallocation(
        _editor(), _plan_request(plan_id="plan-approve"))
    assert isinstance(approved, ReallocationPlan)
    assert approved.status is ReallocationStatus.APPROVED


def test_approve_rejects_non_draft_plan(world: SimpleNamespace) -> None:
    created = world.commands.create_reallocation(
        _editor(), world.product_a,
        _create_request(steps=(_step(world.channel_a, -1), _step(world.channel_b, 1)),
                        plan_id="plan-s", operation_id="op-s"))
    assert isinstance(created, ReallocationPlan)
    approved = world.commands.approve_reallocation(
        _editor(), _plan_request(plan_id="plan-s"))
    assert isinstance(approved, ReallocationPlan)
    advance = world.commands.advance_reallocation(
        _editor(), _plan_request(plan_id="plan-s"))
    assert isinstance(advance, AdvanceReallocationResult)
    # 已启动（DECREASING）不能再批准。
    with pytest.raises(InvalidStateError) as exc:
        world.commands.approve_reallocation(
            _editor(), _plan_request(plan_id="plan-s"))
    _assert_details(exc.value, "plan_not_approvable", "status")


def test_approve_missing_plan_not_found(world: SimpleNamespace) -> None:
    with pytest.raises(NotFoundError) as exc:
        world.commands.approve_reallocation(
            _editor(), _plan_request(plan_id="no-such-plan"))
    _assert_details(exc.value, "plan_not_found", "plan_id")


# ==========================================================================
# 推进（advance）：每步只生成持久化命令，不等待渠道
# ==========================================================================


def test_advance_enqueues_one_persistent_command_and_replay_is_safe(
    world: SimpleNamespace,
) -> None:
    created = world.commands.create_reallocation(
        _editor(), world.product_a,
        _create_request(steps=(_step(world.channel_b, 2), _step(world.channel_a, -5)),
                        plan_id="plan-adv", operation_id="op-adv"))
    assert isinstance(created, ReallocationPlan)
    world.commands.approve_reallocation(
        _editor(), _plan_request(plan_id="plan-adv"))
    result = world.commands.advance_reallocation(
        _editor(), _plan_request(plan_id="plan-adv"))
    assert isinstance(result, AdvanceReallocationResult)
    assert result.plan.status is ReallocationStatus.DECREASING
    assert result.command.status is OccupancyChangeStatus.QUEUED
    assert result.command.channel_account_key == world.channel_a
    assert result.command.quantity_delta == -5
    assert result.command.change_id == "plan-adv.step.0"
    stored_change = world.store.get_change("plan-adv.step.0")
    assert stored_change == result.command
    assert len(world.store.changes) == 1
    # 崩溃重放：再次推进同一计划 → 内容一致，不产生第二条命令。
    replayed = world.commands.advance_reallocation(
        _editor(), _plan_request(plan_id="plan-adv"))
    assert replayed == result
    assert len(world.store.changes) == 1
    # 占用行不变（QUEUED 不占用）。
    row = world.store.get_allocation(world.sku_a, world.channel_a)
    assert row is not None and row.confirmed_quantity == 8


def test_advance_requires_approval_first(world: SimpleNamespace) -> None:
    created = world.commands.create_reallocation(
        _editor(), world.product_a, _create_request(plan_id="plan-draft"))
    assert isinstance(created, ReallocationPlan)
    with pytest.raises(InvalidStateError) as exc:
        world.commands.advance_reallocation(
            _editor(), _plan_request(plan_id="plan-draft"))
    _assert_details(exc.value, "plan_not_approved", "status")
    assert world.store.changes == {}


def test_advance_increase_only_plan_enters_increasing_phase(world: SimpleNamespace) -> None:
    world.store.set_row(world.sku_a, world.channel_a, confirmed=0, unknown=0)
    world.store.set_row(world.sku_a, world.channel_b, confirmed=0, unknown=0)
    world.ledger.set_balance(world.sku_a, 5)
    created = world.commands.create_reallocation(
        _editor(), world.product_a,
        _create_request(steps=(_step(world.channel_a, 3),), plan_id="plan-inc"))
    assert isinstance(created, ReallocationPlan)
    world.commands.approve_reallocation(_editor(), _plan_request(plan_id="plan-inc"))
    result = world.commands.advance_reallocation(
        _editor(), _plan_request(plan_id="plan-inc"))
    assert result.plan.status is ReallocationStatus.INCREASING


def test_advance_rejects_terminal_and_unknown_plans(world: SimpleNamespace) -> None:
    # 直接构造已推进/终止状态计划（store 铺底，模拟历史）。
    steps = (_step(world.channel_a, -5), _step(world.channel_b, 2))
    unknown_plan = ReallocationPlan(
        plan_id="plan-unk", operation_id="op-unk", internal_sku=world.sku_a,
        steps=steps, status=ReallocationStatus.UNKNOWN, step_index=0,
    )
    failed_plan = ReallocationPlan(
        plan_id="plan-fail", operation_id="op-fail", internal_sku=world.sku_a,
        steps=steps, status=ReallocationStatus.FAILED, step_index=0,
    )
    review_plan = ReallocationPlan(
        plan_id="plan-review", operation_id="op-review", internal_sku=world.sku_a,
        steps=steps, status=ReallocationStatus.NEEDS_REVIEW, step_index=0,
    )
    done_plan = ReallocationPlan(
        plan_id="plan-done", operation_id="op-done", internal_sku=world.sku_a,
        steps=steps, status=ReallocationStatus.SUCCEEDED, step_index=2,
    )
    for plan in (unknown_plan, failed_plan, review_plan, done_plan):
        world.store.plans[plan.plan_id] = plan
    cases = [
        ("plan-unk", "unknown_requires_reconcile"),
        ("plan-fail", "failed_terminal"),
        ("plan-review", "needs_review_terminal"),
        ("plan-done", "no_pending_step"),
    ]
    for plan_id, reason in cases:
        with pytest.raises(InvalidStateError) as exc:
            world.commands.advance_reallocation(
                _editor(), _plan_request(plan_id=plan_id))
        _assert_details(exc.value, reason, "status")


# ==========================================================================
# 步骤结果（record_step_outcome）
# ==========================================================================


def _start_first_step(world: SimpleNamespace, plan_id: str) -> None:
    """批准并推进首步（ml-a -5）的公共前置。"""
    world.commands.approve_reallocation(_editor(), _plan_request(plan_id=plan_id))


def _decrease_first_plan(world: SimpleNamespace) -> ReallocationPlan:
    created = world.commands.create_reallocation(
        _editor(), world.product_a,
        _create_request(steps=(_step(world.channel_b, 2), _step(world.channel_a, -5)),
                        plan_id="plan-flow", operation_id="op-flow"))
    assert isinstance(created, ReallocationPlan)
    return created


def test_step_confirmed_applies_release_and_advances(world: SimpleNamespace) -> None:
    created = _decrease_first_plan(world)
    _start_first_step(world, created.plan_id)
    result = world.commands.advance_reallocation(
        _editor(), _plan_request(plan_id=created.plan_id))
    assert isinstance(result, AdvanceReallocationResult)
    outcome = world.commands.record_step_outcome(
        _worker(), created.plan_id,
        _channel_result(plan=created, channel_account_key=world.channel_a,
                        outcome=ChannelMutationOutcome.CONFIRMED))
    assert isinstance(outcome, ReallocationStepOutcomeResult)
    assert outcome.change.status is OccupancyChangeStatus.SUCCEEDED
    # 只有渠道确认后才减少本地 confirmed（8 → 3）。
    assert outcome.allocation.confirmed_quantity == 3
    assert outcome.plan.status is ReallocationStatus.INCREASING
    assert outcome.plan.step_index == 1
    row = world.store.get_allocation(world.sku_a, world.channel_a)
    assert row is not None and row.confirmed_quantity == 3
    # 幂等重放：同结果再回灌 → 返回当前状态，不重复施加（无隐式减量）。
    calls_before = len(world.store.calls)
    replayed = world.commands.record_step_outcome(
        _worker(), created.plan_id,
        _channel_result(plan=created, channel_account_key=world.channel_a,
                        outcome=ChannelMutationOutcome.CONFIRMED))
    assert replayed.allocation.confirmed_quantity == 3
    assert len(world.store.calls) == calls_before


def test_step_failed_keeps_original_occupancy_and_halts(world: SimpleNamespace) -> None:
    created = _decrease_first_plan(world)
    _start_first_step(world, created.plan_id)
    world.commands.advance_reallocation(_editor(), _plan_request(plan_id=created.plan_id))
    failed = world.commands.record_step_outcome(
        _worker(), created.plan_id,
        _channel_result(plan=created, channel_account_key=world.channel_a,
                        outcome=ChannelMutationOutcome.FAILED))
    assert isinstance(failed, ReallocationStepOutcomeResult)
    assert failed.plan.status is ReallocationStatus.FAILED
    assert failed.change.status is OccupancyChangeStatus.FAILED
    # 失败保留原确认占用（8 不变，绝无隐式减量）。
    assert failed.allocation.confirmed_quantity == 8
    row = world.store.get_allocation(world.sku_a, world.channel_a)
    assert row is not None and row.confirmed_quantity == 8
    # FAILED 重放（同结果）幂等；其它结果 → 稳定漂移错误。
    calls_before = len(world.store.calls)
    replayed = world.commands.record_step_outcome(
        _worker(), created.plan_id,
        _channel_result(plan=created, channel_account_key=world.channel_a,
                        outcome=ChannelMutationOutcome.FAILED))
    assert replayed.allocation.confirmed_quantity == 8
    assert len(world.store.calls) == calls_before
    with pytest.raises(InvalidStateError) as exc:
        world.commands.record_step_outcome(
            _worker(), created.plan_id,
            _channel_result(plan=created, channel_account_key=world.channel_a,
                            outcome=ChannelMutationOutcome.CONFIRMED))
    _assert_details(exc.value, "failed_terminal", "status")


def test_step_unknown_stops_plan_and_forbids_release(world: SimpleNamespace) -> None:
    created = _decrease_first_plan(world)
    _start_first_step(world, created.plan_id)
    world.commands.advance_reallocation(_editor(), _plan_request(plan_id=created.plan_id))
    unknown = world.commands.record_step_outcome(
        _worker(), created.plan_id,
        _channel_result(plan=created, channel_account_key=world.channel_a,
                        outcome=ChannelMutationOutcome.UNKNOWN))
    assert isinstance(unknown, ReallocationStepOutcomeResult)
    assert unknown.plan.status is ReallocationStatus.UNKNOWN
    assert unknown.plan.step_index == 0
    assert unknown.change.status is OccupancyChangeStatus.UNKNOWN
    # 减方向 UNKNOWN：本地 confirmed 不变（绝不自动释放）。
    assert unknown.allocation.confirmed_quantity == 8
    # UNKNOWN 立即停止：后续步骤不执行（advance 被拒）。
    with pytest.raises(InvalidStateError) as exc:
        world.commands.advance_reallocation(
            _editor(), _plan_request(plan_id=created.plan_id))
    _assert_details(exc.value, "unknown_requires_reconcile", "status")
    # 机器路径不能把 UNKNOWN 改成 confirmed/failed：只能显式对账。
    with pytest.raises(InvalidStateError) as exc:
        world.commands.record_step_outcome(
            _worker(), created.plan_id,
            _channel_result(plan=created, channel_account_key=world.channel_a,
                            outcome=ChannelMutationOutcome.CONFIRMED))
    _assert_details(exc.value, "explicit_reconcile_required", "status")


def test_step_unknown_on_increase_adds_safe_exposure(world: SimpleNamespace) -> None:
    world.ledger.set_balance(world.sku_a, 20)
    created = world.commands.create_reallocation(
        _editor(), world.product_a,
        _create_request(steps=(_step(world.channel_b, 2),), plan_id="plan-inc2"))
    assert isinstance(created, ReallocationPlan)
    world.commands.approve_reallocation(_editor(), _plan_request(plan_id="plan-inc2"))
    world.commands.advance_reallocation(_editor(), _plan_request(plan_id="plan-inc2"))
    unknown = world.commands.record_step_outcome(
        _worker(), created.plan_id,
        _channel_result(plan=created, channel_account_key=world.channel_b,
                        outcome=ChannelMutationOutcome.UNKNOWN))
    assert isinstance(unknown, ReallocationStepOutcomeResult)
    # 增方向 UNKNOWN → 只增加安全占用 unknown_exposure（4 → 6），confirmed 不变。
    assert unknown.allocation.confirmed_quantity == 4
    assert unknown.allocation.unknown_exposure_quantity == 2
    assert unknown.plan.status is ReallocationStatus.UNKNOWN


def test_outcome_must_follow_enqueue_and_match_plan(world: SimpleNamespace) -> None:
    created = _decrease_first_plan(world)
    _start_first_step(world, created.plan_id)
    # 结果先于命令（尚未 advance/入队）→ step_not_enqueued。
    with pytest.raises(InvalidStateError) as exc:
        world.commands.record_step_outcome(
            _worker(), created.plan_id,
            _channel_result(plan=created, channel_account_key=world.channel_a,
                            outcome=ChannelMutationOutcome.CONFIRMED))
    _assert_details(exc.value, "step_not_enqueued", "status")
    # operation 不匹配（其它计划的 operation_id）→ result_mismatch。
    other_plan = ReallocationPlan(
        plan_id="plan-other", operation_id="op-other", internal_sku=world.sku_a,
        steps=(ReallocationStep(channel_account_key=world.channel_a, quantity_delta=-1),),
        status=ReallocationStatus.DECREASING, step_index=0,
    )
    with pytest.raises(InvalidArgumentError) as exc:
        world.commands.record_step_outcome(
            _worker(), created.plan_id,
            _channel_result(plan=other_plan, channel_account_key=world.channel_a,
                            outcome=ChannelMutationOutcome.CONFIRMED))
    _assert_details(exc.value, "result_mismatch", "result")


# ==========================================================================
# 显式对账（reconcile）
# ==========================================================================


def _halt_on_unknown(world: SimpleNamespace, plan: ReallocationPlan) -> None:
    """批准 → 推进首步 → 回灌 UNKNOWN（计划停在 UNKNOWN）。"""
    _start_first_step(world, plan.plan_id)
    world.commands.advance_reallocation(_editor(), _plan_request(plan_id=plan.plan_id))
    world.commands.record_step_outcome(
        _worker(), plan.plan_id,
        _channel_result(plan=plan, channel_account_key=world.channel_a,
                        outcome=ChannelMutationOutcome.UNKNOWN))


def test_reconcile_confirmed_continues_main_chain(world: SimpleNamespace) -> None:
    created = _decrease_first_plan(world)
    _halt_on_unknown(world, created)
    # 对账确认该减量按计划生效：释放 confirmed（8 → 3）并继续主链（下一步 INCREASING）。
    first_request = _reconcile_request(plan_id=created.plan_id, reconcile_id="rec-1")
    result = world.commands.reconcile_reallocation(_editor(), created.plan_id, first_request)
    assert isinstance(result, ReallocationReconcileResult)
    assert result.plan.status is ReallocationStatus.INCREASING
    assert result.plan.step_index == 1
    assert result.change.status is OccupancyChangeStatus.SUCCEEDED
    assert result.allocation.confirmed_quantity == 3
    assert result.evidence.actor_id == "alice"
    assert result.evidence.outcome is ChannelMutationOutcome.CONFIRMED
    assert result.evidence.reference_type == "reallocation.plan"
    assert result.evidence.reference_id == created.plan_id
    # 证据已持久化；对账重放（同 reconcile_id 同内容）幂等：不重复减量、不重复证据。
    history = world.reconciliations.list(world.sku_a, world.channel_a)
    assert len(history) == 1
    calls_before = len(world.store.calls) + len(world.reconciliations.calls)
    replayed = world.commands.reconcile_reallocation(
        _editor(), created.plan_id,
        _reconcile_request(plan_id=created.plan_id, reconcile_id="rec-1",
                           outcome=ChannelMutationOutcome.CONFIRMED))
    assert isinstance(replayed, ReallocationReconcileResult)
    assert replayed.allocation.confirmed_quantity == 3
    assert len(history) == 1  # 证据按 reconcile_id 幂等，不重复
    assert len(world.store.calls) + len(world.reconciliations.calls) == calls_before + 1

    # 对账后计划可继续推进（剩余步骤 ml-b +2）。
    advance = world.commands.advance_reallocation(
        _editor(), _plan_request(plan_id=created.plan_id))
    assert isinstance(advance, AdvanceReallocationResult)
    assert advance.plan.status is ReallocationStatus.INCREASING
    assert advance.plan.step_index == 1
    assert advance.command.channel_account_key == world.channel_b
    final = world.commands.record_step_outcome(
        _worker(), created.plan_id,
        _channel_result(plan=created, channel_account_key=world.channel_b,
                        outcome=ChannelMutationOutcome.CONFIRMED))
    assert isinstance(final, ReallocationStepOutcomeResult)
    assert final.plan.status is ReallocationStatus.SUCCEEDED
    assert final.plan.step_index == 2
    # 最终占用：A 3、B 6，全部来自请求与确认，无隐式增量。
    assert final.allocation.confirmed_quantity == 6


def test_reconcile_unknown_or_failed_goes_to_needs_review(world: SimpleNamespace) -> None:
    created = _decrease_first_plan(world)
    _halt_on_unknown(world, created)
    result = world.commands.reconcile_reallocation(
        _editor(), created.plan_id,
        _reconcile_request(plan_id=created.plan_id, reconcile_id="rec-2",
                           outcome=ChannelMutationOutcome.UNKNOWN))
    assert isinstance(result, ReallocationReconcileResult)
    assert result.plan.status is ReallocationStatus.NEEDS_REVIEW
    assert result.change.status is OccupancyChangeStatus.NEEDS_REVIEW
    # 占用行不变（保守保留，无自动释放/重发）。
    assert result.allocation.confirmed_quantity == 8
    assert result.evidence.outcome is ChannelMutationOutcome.UNKNOWN
    # 机器路径终止：advance / record_step_outcome 都被拒。
    with pytest.raises(InvalidStateError) as exc:
        world.commands.advance_reallocation(
            _editor(), _plan_request(plan_id=created.plan_id))
    _assert_details(exc.value, "needs_review_terminal", "status")
    with pytest.raises(InvalidStateError) as exc:
        world.commands.record_step_outcome(
            _worker(), created.plan_id,
            _channel_result(plan=created, channel_account_key=world.channel_a,
                            outcome=ChannelMutationOutcome.CONFIRMED))
    _assert_details(exc.value, "needs_review_terminal", "status")
    # 同结果对账重放幂等（同 reconcile_id 同内容）：不重复写证据。
    calls = len(world.store.calls) + len(world.reconciliations.calls)
    replayed = world.commands.reconcile_reallocation(
        _editor(), created.plan_id,
        _reconcile_request(plan_id=created.plan_id, reconcile_id="rec-2",
                           outcome=ChannelMutationOutcome.UNKNOWN))
    assert isinstance(replayed, ReallocationReconcileResult)
    assert replayed.plan.status is ReallocationStatus.NEEDS_REVIEW
    assert len(world.store.calls) + len(world.reconciliations.calls) == calls + 1
    assert len(world.reconciliations.list(world.sku_a, world.channel_a)) == 1


def test_reconcile_requires_unknown_state(world: SimpleNamespace) -> None:
    created = _decrease_first_plan(world)
    _start_first_step(world, created.plan_id)
    world.commands.advance_reallocation(_editor(), _plan_request(plan_id=created.plan_id))
    # 命令 QUEUED（尚无结果）时不能对账（须先出现 UNKNOWN 结果）。
    with pytest.raises(InvalidStateError) as exc:
        world.commands.reconcile_reallocation(
            _editor(), created.plan_id,
            _reconcile_request(plan_id=created.plan_id))
    _assert_details(exc.value, "reconcile_requires_unknown", "status")
    # 计划不存在 → NotFound。
    with pytest.raises(NotFoundError) as exc:
        world.commands.reconcile_reallocation(
            _editor(), "no-plan",
            _reconcile_request(plan_id="no-plan"))
    _assert_details(exc.value, "plan_not_found", "plan_id")


# ==========================================================================
# 取消（cancel）
# ==========================================================================


def test_cancel_only_unstarted_plans_and_is_zero_occupancy(world: SimpleNamespace) -> None:
    created = world.commands.create_reallocation(
        _editor(), world.product_a,
        _create_request(steps=(_step(world.channel_a, -5), _step(world.channel_b, 2)),
                        plan_id="plan-c1"))
    assert isinstance(created, ReallocationPlan)
    cancelled = world.commands.cancel_reallocation(
        _editor(), _plan_request(plan_id="plan-c1"))
    assert cancelled == created
    assert world.store.get_plan("plan-c1") is None
    # 占用行零变化。
    row = world.store.get_allocation(world.sku_a, world.channel_a)
    assert row is not None and row.confirmed_quantity == 8
    # 已取消（不存在）再取消 → NotFound（取消不是隐式成功）。
    with pytest.raises(NotFoundError) as exc:
        world.commands.cancel_reallocation(
            _editor(), _plan_request(plan_id="plan-c1"))
    _assert_details(exc.value, "plan_not_found", "plan_id")


def test_cancel_rejects_started_plan(world: SimpleNamespace) -> None:
    created = world.commands.create_reallocation(
        _editor(), world.product_a,
        _create_request(steps=(_step(world.channel_a, -5),), plan_id="plan-c2"))
    assert isinstance(created, ReallocationPlan)
    world.commands.approve_reallocation(_editor(), _plan_request(plan_id="plan-c2"))
    world.commands.advance_reallocation(_editor(), _plan_request(plan_id="plan-c2"))
    with pytest.raises(InvalidStateError) as exc:
        world.commands.cancel_reallocation(
            _editor(), _plan_request(plan_id="plan-c2"))
    _assert_details(exc.value, "plan_not_cancellable", "status")


# ==========================================================================
# 重启续跑 / 恢复
# ==========================================================================


def test_restart_continues_from_persisted_state(world: SimpleNamespace) -> None:
    """模拟崩溃重启：在同一 fake store 上重建服务，按持久化状态继续执行收敛。"""
    created = _decrease_first_plan(world)
    _start_first_step(world, created.plan_id)
    world.commands.advance_reallocation(_editor(), _plan_request(plan_id=created.plan_id))
    # —— 崩溃点：首步命令已入队（QUEUED），进程重启 ——
    restarted_commands = AllocationCommandService(
        store=world.store, reconciliations=world.reconciliations, skus=world.registry,
        ledger=world.ledger, maintenance_gate=world.gate,
    )
    restarted_query = AllocationQueryService(
        skus=world.registry, ledger=world.ledger, store=world.store,
        reconciliations=world.reconciliations,
    )
    plan = world.store.get_plan(created.plan_id)
    assert plan is not None and plan.status is ReallocationStatus.DECREASING
    # 重启后补回灌结果：首步 confirmed。
    outcome = restarted_commands.record_step_outcome(
        _worker(), created.plan_id,
        _channel_result(plan=plan, channel_account_key=world.channel_a,
                        outcome=ChannelMutationOutcome.CONFIRMED))
    assert isinstance(outcome, ReallocationStepOutcomeResult)
    assert outcome.plan.status is ReallocationStatus.INCREASING
    # 重启后继续推进下一步（ml-b +2）并确认 → SUCCEEDED。
    advance = restarted_commands.advance_reallocation(
        _editor(), _plan_request(plan_id=created.plan_id))
    assert isinstance(advance, AdvanceReallocationResult)
    assert advance.command.channel_account_key == world.channel_b
    final = restarted_commands.record_step_outcome(
        _worker(), created.plan_id,
        _channel_result(plan=plan, channel_account_key=world.channel_b,
                        outcome=ChannelMutationOutcome.CONFIRMED))
    assert isinstance(final, ReallocationStepOutcomeResult)
    assert final.plan.status is ReallocationStatus.SUCCEEDED
    # 查询视图反映最终占用（无重复施加：A=3、B=6、总 9 ≤ on_hand 15）。
    view = restarted_query.get_sku_availability(world.product_a, world.sku_a, _viewer())
    assert view.snapshot.confirmed_allocated == 9
    assert view.snapshot.remaining_publishable == 6
    assert view.snapshot.shortage == 0


def test_restart_mid_unknown_requires_reconcile_then_continues(world: SimpleNamespace) -> None:
    created = _decrease_first_plan(world)
    _halt_on_unknown(world, created)
    # —— 崩溃/重启：计划停在 UNKNOWN ——
    restarted = AllocationCommandService(
        store=world.store, reconciliations=world.reconciliations, skus=world.registry,
        ledger=world.ledger, maintenance_gate=world.gate,
    )
    plan = world.store.get_plan(created.plan_id)
    assert plan is not None and plan.status is ReallocationStatus.UNKNOWN
    # 重启后任何“推进”都失败：只能显式对账。
    with pytest.raises(InvalidStateError):
        restarted.advance_reallocation(_editor(), _plan_request(plan_id=created.plan_id))
    result = restarted.reconcile_reallocation(
        _editor(), created.plan_id,
        _reconcile_request(plan_id=created.plan_id, outcome=ChannelMutationOutcome.CONFIRMED))
    assert isinstance(result, ReallocationReconcileResult)
    assert result.plan.status is ReallocationStatus.INCREASING
    # 继续推进剩余步骤直到 SUCCEEDED。
    advance = restarted.advance_reallocation(
        _editor(), _plan_request(plan_id=created.plan_id))
    assert isinstance(advance, AdvanceReallocationResult)
    final = restarted.record_step_outcome(
        _worker(), created.plan_id,
        _channel_result(plan=plan, channel_account_key=world.channel_b,
                        outcome=ChannelMutationOutcome.CONFIRMED))
    assert isinstance(final, ReallocationStepOutcomeResult)
    assert final.plan.status is ReallocationStatus.SUCCEEDED
    row_a = world.store.get_allocation(world.sku_a, world.channel_a)
    assert row_a is not None and row_a.confirmed_quantity == 3


# ==========================================================================
# 无隐式增量 / 总量不变量
# ==========================================================================


def test_no_implicit_increments_under_partial_confirmations(world: SimpleNamespace) -> None:
    """未确认的减量绝不产生增量；失败/UNKNOWN 路径任何一步都不改变总量。"""
    world.store.set_row(world.sku_a, world.channel_a, confirmed=0, unknown=0)
    world.store.set_row(world.sku_a, world.channel_b, confirmed=0, unknown=0)
    world.ledger.set_balance(world.sku_a, 10)
    created = world.commands.create_reallocation(
        _editor(), world.product_a,
        _create_request(steps=(_step(world.channel_a, 3),), plan_id="plan-ni"))
    assert isinstance(created, ReallocationPlan)
    world.commands.approve_reallocation(_editor(), _plan_request(plan_id="plan-ni"))
    world.commands.advance_reallocation(_editor(), _plan_request(plan_id="plan-ni"))
    # FAILED：占用零变化（不能借失败“释放容量再增量”）。
    failed = world.commands.record_step_outcome(
        _worker(), created.plan_id,
        _channel_result(plan=created, channel_account_key=world.channel_a,
                        outcome=ChannelMutationOutcome.FAILED))
    assert isinstance(failed, ReallocationStepOutcomeResult)
    assert failed.plan.status is ReallocationStatus.FAILED
    assert failed.allocation.confirmed_quantity == 0
    view = world.query.get_sku_availability(world.product_a, world.sku_a, _viewer())
    assert view.snapshot.confirmed_allocated == 0
    assert view.snapshot.remaining_publishable == 10


def test_no_implicit_increments_until_confirmed_decrease(world: SimpleNamespace) -> None:
    """先减后增：增量步骤只能在该减量被渠道确认后执行。"""
    created = _decrease_first_plan(world)
    # 首步（ml-a -5）尚未确认时，推进只入队减量命令；计划步骤顺序保证任何增量
    # 都发生在已确认减量之后——直接检查已入队命令序列。
    world.commands.approve_reallocation(_editor(), _plan_request(plan_id=created.plan_id))
    first = world.commands.advance_reallocation(
        _editor(), _plan_request(plan_id=created.plan_id))
    assert isinstance(first, AdvanceReallocationResult)
    assert first.command.quantity_delta == -5
    assert world.store.get_change("plan-flow.step.1") is None  # 增量步骤未入队


# ==========================================================================
# 补齐：完全分配/耗尽容量 / 相关回归
# ==========================================================================


def test_availability_snapshot_invariant_holds_in_query(world: SimpleNamespace) -> None:
    # blocked 当且仅当 shortage > 0；占用 12 > 总库存 11 → shortage 1 / remaining 0。
    world.ledger.set_balance(world.sku_a, 11)
    snapshot = world.query.get_sku_availability(
        world.product_a, world.sku_a, _viewer()).snapshot
    assert isinstance(snapshot, AvailabilitySnapshot)
    assert snapshot.shortage == 1
    assert snapshot.remaining_publishable == 0
    assert snapshot.blocked is True
    # 恰好相等：shortage 0 / remaining 0 / blocked False。
    world.ledger.set_balance(world.sku_a, 12)
    exact = world.query.get_sku_availability(
        world.product_a, world.sku_a, _viewer()).snapshot
    assert exact.shortage == 0
    assert exact.remaining_publishable == 0
    assert exact.blocked is False
    # 余量 > 0：remaining == on_hand - 占用。
    world.ledger.set_balance(world.sku_a, 15)
    spare = world.query.get_sku_availability(
        world.product_a, world.sku_a, _viewer()).snapshot
    assert spare.shortage == 0
    assert spare.remaining_publishable == 3
    assert spare.blocked is False


def test_result_dtos_validate_identity_coherence() -> None:
    plan = _build_draft_plan_via_create(_SKU_A)
    queued = OccupancyChange(
        change_id="other-plan.step.0",  # 与 plan.plan_id（plan-x）派生不一致
        operation_id=plan.operation_id,
        internal_sku=_SKU_A,
        channel_account_key=_CHANNEL_A,
        quantity_delta=-1,
        status=OccupancyChangeStatus.QUEUED,
    )
    # plan 的待执行步骤（ml-acct-a -1）与命令一致，但 change_id 非确定性派生 → 拒绝。
    with pytest.raises(InvalidArgumentError):
        AdvanceReallocationResult(plan=plan, command=queued)
    wrong_channel = OccupancyChange(
        change_id="plan-x.step.0",
        operation_id=plan.operation_id,
        internal_sku=_SKU_A,
        channel_account_key=_CHANNEL_B,
        quantity_delta=-1,
        status=OccupancyChangeStatus.QUEUED,
    )
    with pytest.raises(InvalidArgumentError):
        AdvanceReallocationResult(plan=plan, command=wrong_channel)


def test_retired_new_local_allocation_is_rejected(world):
    commands = AllocationCommandService(store=world.store, reconciliations=world.reconciliations,
        skus=world.registry, ledger=world.ledger, maintenance_gate=world.gate,
        allow_new_allocations=False)
    with pytest.raises(InvalidStateError) as caught:
        commands.create_reallocation(_editor(idempotency_key="idem-0001"), world.product_a, _create_request())
    assert caught.value.details["reason"] == "local_inventory_retired"
