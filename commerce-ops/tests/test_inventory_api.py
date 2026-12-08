"""S5-03A 库存与成本 JSON API 回归测试（TestClient + 结构 conform 的 fake 服务）。

范围与边界（覆盖任务验收标准与 Codex 主链路要求；全部走真实 Web 安全链）：

- **真实 Web 壳**：router 由 ``create_inventory_router`` 工厂创建并挂到
  ``create_app``（复用正式安全中间件 / ExecutionContext 依赖 /
  CommerceOpsError 错误处理器）；注入服务用**结构 conform** 的 fake（行为镜像
  冻结 Application Query/Command Service 的能力/门禁/身份/幂等/归属语义），共享
  一个内存 fake store；零 Repository / 文件 / SQLite / 渠道 IO；不读取正式数据
  根 / workspace / state / secrets / 日志 / 媒体 / 环境变量。
- 冻结端点：
  - ``GET .../inventory-workspace``：合并商品工作区（媒体/身份/变体）+
    库存/成本 + 可用量/占用；媒体 SKU 集与 Registry SKU 集严格对齐，漂移
    fail-closed；Viewer 只读可用。
  - ``GET .../inventory/skus/{sku}/movements``：单 SKU 流水历史（只经
    ``InventoryQueryService.get_sku_movements`` 窄面，S5-03A1 追加）；安全投影
    不回显幂等键/内部身份；空历史 = 空数组。
  - ``POST .../inventory/actions``（receive / issue / stocktake /
    record_cost）与 ``POST .../inventory/reallocations``（create）。
- 角色 / CSRF / Host / Origin / Idempotency-Key 门禁由全局中间件强制；能力
  （READ / product.write / pricing.write）与维护只读门禁由注入服务权威判定
  （fake 镜像冻结服务：库存写 gate token ``inventory.receive`` /
  ``inventory.issue`` / ``inventory.stocktake`` / ``inventory.cost.record``，
  占用写 gate token ``inventory.write``）。
- 输入边界：数量/金额/目标一律**严格整数**（bool / 字符串 / float / 0 / 负数
  按合同拒绝）；未知动作 / 额外字段 / 缺失字段 / 非法 token / 非法 currency /
  非法 ``limit`` 在**服务调用前**稳定拒绝（零调用，不回显输入原值）。
- 成功 / 冲突 / 幂等：同 (actor, Idempotency-Key) 确定性派生 operation /
  cost_record_id / plan_id；同键同内容重放不重复写（恰一次 commit、revision 不
  bump）；同键异内容 → conflict；键被其它 operation 占用 → idempotency_conflict。
- BLOCKED / UNKNOWN：重分配容量不足返回 ``{data:{status:"blocked",...}}``
  结构化结果（非异常）；服务返回非 DRAFT 计划（如已推进/UNKNOWN 的重放）原样
  投影稳定计划 token，不伪装成功。
- 只读维护：注入 fake gate 置于 maintenance 时，写动作 403
  ``maintenance_read_only``（服务调用前门禁），GET 仍可用。
- 无直接 Repository 调用：AST 检查 router 模块不导入 infra / repository /
  sqlite / os / env / pages；成功/错误正文不含幂等键、actor、请求原文或底层
  字段名。

只使用 TestClient（ASGI 进程内）+ 内存 fake / 合成 DTO；不访问网络、不读写正式
运行态。
"""

from __future__ import annotations

import ast
import datetime as dt
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    Role,
    Source,
)
from commerce_ops.application.inventory.allocation import (
    ChannelAllocation,
    derive_availability_snapshot,
    validate_reallocation_targets,
)
from commerce_ops.application.inventory.allocation_service import (
    ALLOCATION_WRITE_OPERATION,
    AllocationRepairOption,
    CreateReallocationRequest,
    ReallocationBlockedResult,
    ReallocationPlan,
    ReallocationStatus,
    SkuAllocationView,
)
from commerce_ops.application.inventory.contracts import (
    InventoryAdjustmentResult,
    InventoryBalance,
    InventoryMovement,
    MovementType,
    PurchaseCostRecord,
    StocktakeResult,
)
from commerce_ops.application.inventory.service import (
    INVENTORY_COST_RECORD_OPERATION,
    INVENTORY_ISSUE_OPERATION,
    INVENTORY_RECEIVE_OPERATION,
    INVENTORY_STOCKTAKE_OPERATION,
    SkuInventoryView,
)
from commerce_ops.application.media.workspace_query_service import (
    MediaWorkspaceMediaView,
    MediaWorkspaceStyleView,
    MediaWorkspaceVariantView,
    MediaWorkspaceView,
)

from commerce_ops.web import (
    FixedUserAccessResolver,
    X_AUTHENTICATED_USER,
    X_CSRF_TOKEN,
    X_IDEMPOTENCY_KEY,
    create_app,
)
from commerce_ops.web.api import inventory as m
from commerce_ops.web.api.inventory import (
    ACTIONS_PATH,
    API_PREFIX,
    REALLOCATIONS_PATH,
    SKU_MOVEMENTS_PATH,
    WORKSPACE_PATH,
    AllocationCommandProtocol,
    AllocationQueryProtocol,
    InventoryClockProtocol,
    InventoryCommandProtocol,
    InventoryQueryProtocol,
    ProductWorkspaceQueryProtocol,
    create_inventory_router,
    derive_inventory_token,
)

# ---------------------------------------------------------------------------
# 场景常量
# ---------------------------------------------------------------------------

KEY = "p-tshirt"
KEY_2 = "p-pants"
_SKU_A = "CAL-0001-STD"
_SKU_B = "CAL-0001-ROJ"
_SKU_C = "CAL-0002-STD"

SECRET = "s5-03a-inventory-api-test-secret-0123456789abcdef"
USERS: dict[str, Role] = {
    "alice": Role.VIEWER,  # 只读（READ + channel.sync）
    "bob": Role.EDITOR,    # product.write + pricing.write + READ
}

_T0 = dt.datetime(2026, 3, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
_INT_MAX = 2147483647

_SRC = Path(__file__).resolve().parents[1] / "src"
_ROUTER_PATH = _SRC / "commerce_ops" / "web" / "api" / "inventory.py"


def _at(seconds: int = 0) -> dt.datetime:
    return _T0 + dt.timedelta(seconds=seconds)


def sha256_tag(tag: int) -> str:
    """唯一小写 64 位十六进制标签（1..9 → 'N' + '0'*63）。"""
    assert 1 <= tag <= 9
    return f"{tag}" + "0" * 63


def workspace_url(key: str = KEY) -> str:
    return f"{API_PREFIX}{WORKSPACE_PATH.format(product_key=key)}"


def movements_url(key: str = KEY, sku: str = _SKU_A) -> str:
    return f"{API_PREFIX}{SKU_MOVEMENTS_PATH.format(product_key=key, internal_sku=sku)}"


def actions_url(key: str = KEY) -> str:
    return f"{API_PREFIX}{ACTIONS_PATH.format(product_key=key)}"


def reallocations_url(key: str = KEY) -> str:
    return f"{API_PREFIX}{REALLOCATIONS_PATH.format(product_key=key)}"


# ---------------------------------------------------------------------------
# Fake 状态（内存 store；fake 服务的共享事实）
# ---------------------------------------------------------------------------


class FakeClock:
    """可推进合成时钟；验证 Web 每次请求生成新时间的重放行为。"""

    def __init__(self) -> None:
        self.seconds = 0

    def now(self) -> dt.datetime:
        return _at(self.seconds)


class FakeStore:
    """共享内存状态：Product→SKU 分配、余额、占用行、成本、流水、媒体、计划。"""

    def __init__(self) -> None:
        self.products: dict[str, list[str]] = {
            KEY: [_SKU_A, _SKU_B],
            KEY_2: [_SKU_C],
        }
        self.balances: dict[str, InventoryBalance] = {}
        self.rows: dict[str, list[ChannelAllocation]] = {}
        self.costs: list[PurchaseCostRecord] = []
        self.plans: dict[str, ReallocationPlan] = {}
        self.movements: dict[str, list[InventoryMovement]] = {}
        # 媒体工作区视图（按 product_key 覆盖；缺省确定性构建，见 build_media_view）。
        self.media_views: dict[str, MediaWorkspaceView] = {}
        # 幂等簿记（operation_id → request；idempotency_key → operation_id）
        self.operations: dict[str, object] = {}
        self.key_operations: dict[str, str] = {}
        self.commit_count = 0
        self.gate_operations: list[str] = []
        self.maintenance = False

    # ---- 种子 ----

    def open_balance(self, sku: str, on_hand: int = 0, *, revision: int = 1) -> None:
        self.balances[sku] = InventoryBalance(
            internal_sku=sku, on_hand=on_hand, revision=revision, updated_at=_at()
        )

    def set_rows(self, sku: str, rows: list[ChannelAllocation]) -> None:
        self.rows[sku] = list(rows)

    # ---- 读取助手 ----

    def on_hand(self, sku: str) -> int:
        balance = self.balances.get(sku)
        return balance.on_hand if balance is not None else 0

    def allocation_rows(self, sku: str) -> tuple[ChannelAllocation, ...]:
        return tuple(self.rows.get(sku, ()))

    def cost_history(self, sku: str) -> tuple[PurchaseCostRecord, ...]:
        return tuple(record for record in self.costs if record.internal_sku == sku)

    def cost_current(self, sku: str) -> PurchaseCostRecord | None:
        marked = [r for r in self.costs if r.internal_sku == sku and r.set_as_current]
        if not marked:
            return None
        return max(marked, key=lambda r: (r.created_at, r.cost_record_id))

    def record_movement(self, movement: InventoryMovement) -> None:
        self.movements.setdefault(movement.internal_sku, []).append(movement)

    # ---- 写簿记 ----

    def begin_operation(self, request: object) -> str | None:
        """幂等/身份簿记（镜像 Repository 约定；失败路径零登记）：

        - 同 operation_id 重放（内容一致）→ 返回 None（调用方按重放处理）；
        - 同 operation_id 但内容不同 → ConflictError；
        - idempotency_key 已被其它 operation_id 占用 → IdempotencyConflictError。
        通过后调用方在成功提交时以 ``confirm_operation`` 登记。
        """
        operation_id = getattr(request, "operation_id")
        idem = getattr(request, "idempotency_key")
        prior_op = self.key_operations.get(idem)
        if prior_op is not None and prior_op != operation_id:
            raise IdempotencyConflictError(
                "the idempotency key is already used by a different operation",
                details={"field": "idempotency_key", "reason": "idempotency_conflict"},
            )
        existing = self.operations.get(operation_id)
        if existing is not None:
            comparable = request
            lines = getattr(request, "lines", ())
            if any(getattr(line, "expected_balance_revision", None) is not None
                   for line in lines):
                comparable = replace(request, occurred_at=existing.occurred_at)
            if existing == comparable:
                return None  # 幂等重放：内容一致，调用方返回既有结果
            raise ConflictError(
                "the operation is already committed with different content",
                details={"field": "operation_id", "reason": "content_drift"},
            )
        return operation_id

    def confirm_operation(self, request: object) -> None:
        """成功提交后登记 operation 与 idempotency_key。"""
        operation_id = getattr(request, "operation_id")
        self.operations[operation_id] = request
        self.key_operations.setdefault(getattr(request, "idempotency_key"), operation_id)

    def record_plan(self, plan: ReallocationPlan) -> None:
        self.plans[plan.plan_id] = plan


# ---------------------------------------------------------------------------
# Fake 门禁（镜像 InventoryWriteGate 语义：deny 时抛 maintenance_read_only）
# ---------------------------------------------------------------------------


class FakeMaintenanceGate:
    """记录每次写门禁调用的 operation token；maintenance 时拒绝全部写。"""

    def __init__(self, store: FakeStore) -> None:
        self._store = store

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        self._store.gate_operations.append(operation)
        if self._store.maintenance:
            raise PermissionDeniedError(
                "operation is not allowed while the system is in maintenance read-only mode",
                details={"reason": "maintenance_read_only"},
            )


# ---------------------------------------------------------------------------
# 库存命令 fake（镜像 InventoryCommandService：capability→gate→身份→归属）
# ---------------------------------------------------------------------------

_MSG_PRODUCT_WRITE = "actor lacks the product.write capability"
_MSG_PRICING_WRITE = "actor lacks the pricing.write capability"


class FakeInventoryCommands:
    """结构 conform InventoryCommandProtocol；行为镜像冻结 InventoryCommandService。

    调用记录供断言：``calls`` 收集 (ctx, product_key, request)；``commits`` 记录
    实际写入次数（幂等重放不重复 commit）；``results`` 按 operation_id 保留结果。
    """

    def __init__(self, store: FakeStore, gate: FakeMaintenanceGate) -> None:
        self._store = store
        self._gate = gate
        self.calls: list[tuple[object, str, object]] = []
        self.results: dict[str, Any] = {}

    # ---- 公共纪律 ----

    def _check(self, context: object, product_key: object, request: object) -> ExecutionContext:
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "request_invalid"},
            )
        if not isinstance(product_key, str):
            raise InvalidArgumentError(
                "request must be an inventory request",
                details={"field": "request", "reason": "request_invalid"},
            )
        return context

    def _require_capability(self, ctx: ExecutionContext, cap: Capability, reason: str) -> None:
        if not ctx.has_capability(cap):
            raise PermissionDeniedError(
                _MSG_PRODUCT_WRITE if cap is Capability.PRODUCT_WRITE else _MSG_PRICING_WRITE,
                details={"reason": reason},
            )

    def _require_operation_identity(self, ctx: ExecutionContext, request: object) -> None:
        if ctx.actor != getattr(request, "actor_id"):
            raise PermissionDeniedError(
                "the request actor must match the execution context actor",
                details={"field": "actor_id", "reason": "actor_mismatch"},
            )
        if ctx.idempotency_key is None:
            raise InvalidArgumentError(
                "an idempotency key is required and must be provided by the execution context",
                details={"field": "idempotency_key", "reason": "idempotency_key_required"},
            )
        if ctx.idempotency_key != getattr(request, "idempotency_key"):
            raise InvalidArgumentError(
                "the request idempotency key must match the execution context idempotency key",
                details={"field": "idempotency_key", "reason": "idempotency_key_mismatch"},
            )

    def _require_product_skus(self, product_key: str, internal_skus: list[str]) -> None:
        known = self._store.products.get(product_key)
        for sku in internal_skus:
            if known is None or sku not in known:
                owned = any(sku in skus for skus in self._store.products.values())
                if not owned:
                    raise NotFoundError(
                        "the requested internal sku is not registered",
                        details={"field": "internal_sku", "reason": "sku_not_found"},
                    )
                raise InvalidArgumentError(
                    "the requested internal sku does not belong to the requested product",
                    details={"field": "internal_sku", "reason": "sku_product_mismatch"},
                )

    def _guard(
        self,
        ctx: ExecutionContext,
        product_key: object,
        request: object,
        capability: Capability,
        reason: str,
        operation_token: str,
        skus: list[str],
    ) -> tuple[ExecutionContext, str]:
        ctx = self._check(ctx, product_key, request)
        self._require_capability(ctx, capability, reason)
        self._gate.require_write_allowed(ctx, operation_token)
        self._require_operation_identity(ctx, request)
        key = str(product_key)
        self._require_product_skus(key, skus)
        return ctx, key

    # ---- 库存命令实现 ----

    def receive(self, context: object, product_key: object, request: object) -> Any:
        self.calls.append((context, product_key, request))
        ctx, key = self._guard(
            ctx=context, product_key=product_key, request=request,
            capability=Capability.PRODUCT_WRITE, reason="product_write_required",
            operation_token=INVENTORY_RECEIVE_OPERATION,
            skus=[line.internal_sku for line in request.lines],  # type: ignore[attr-defined]
        )
        return self._commit_adjustment(ctx, key, request)

    def issue(self, context: object, product_key: object, request: object) -> Any:
        self.calls.append((context, product_key, request))
        ctx, key = self._guard(
            ctx=context, product_key=product_key, request=request,
            capability=Capability.PRODUCT_WRITE, reason="product_write_required",
            operation_token=INVENTORY_ISSUE_OPERATION,
            skus=[line.internal_sku for line in request.lines],  # type: ignore[attr-defined]
        )
        return self._commit_adjustment(ctx, key, request)

    def stocktake(self, context: object, product_key: object, request: object) -> Any:
        self.calls.append((context, product_key, request))
        ctx, key = self._guard(
            ctx=context, product_key=product_key, request=request,
            capability=Capability.PRODUCT_WRITE, reason="product_write_required",
            operation_token=INVENTORY_STOCKTAKE_OPERATION,
            skus=[line.internal_sku for line in request.lines],  # type: ignore[attr-defined]
        )
        return self._commit_stocktake(ctx, key, request)

    def record_cost(self, context: object, product_key: object, record: object) -> Any:
        self.calls.append((context, product_key, record))
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "request_invalid"},
            )
        self._require_capability(context, Capability.PRICING_WRITE, "pricing_write_required")
        self._gate.require_write_allowed(context, INVENTORY_COST_RECORD_OPERATION)
        if context.actor != getattr(record, "recorded_by"):
            raise PermissionDeniedError(
                "the request actor must match the execution context actor",
                details={"field": "recorded_by", "reason": "actor_mismatch"},
            )
        key = str(product_key)
        self._require_product_skus(key, [getattr(record, "internal_sku")])
        return self._append_cost(context, key, record)

    # ---- 提交与结果（镜像 Repository 原子提交/幂等语义） ----

    def _commit_adjustment(self, ctx: ExecutionContext, key: str, request: Any) -> Any:
        store = self._store
        # 幂等/冲突检查（只读）先于任何状态变更。
        operation_id = store.begin_operation(request)
        if operation_id is None:
            return self.results[request.operation_id]
        # 前置校验：未开户 / 负余额在写前拒绝（零状态变化）。
        resulting_by_sku: dict[str, int] = {}
        for line in request.lines:
            prior = store.balances.get(line.internal_sku)
            actual_revision = prior.revision if prior is not None else 0
            if (line.expected_balance_revision is not None
                    and line.expected_balance_revision != actual_revision):
                raise ConflictError(
                    "inventory changed; refresh and confirm again",
                    details={"field": "expected_balance_revision",
                             "reason": "balance_revision_conflict"},
                )
            if prior is None:
                raise InvalidStateError(
                    "a balance transition requires an existing balance",
                    details={"field": "prior_on_hand", "reason": "prior_balance_required"},
                )
            resulting = prior.on_hand + line.quantity_delta
            if resulting < 0:
                raise InvalidStateError(
                    "a balance transition must not drive the balance negative",
                    details={"field": "resulting_balance", "reason": "negative_balance"},
                )
            if line.quantity_delta < 0 and line.movement_type is MovementType.MANUAL_ADJUSTMENT:
                occupied = sum(
                    row.total_exposure_quantity
                    for row in store.rows.get(line.internal_sku, ())
                )
                if resulting < occupied:
                    raise ConflictError(
                        "inventory cannot be reduced below channel occupancy",
                        details={"field": "on_hand",
                                 "reason": "inventory_below_channel_occupancy"},
                    )
            resulting_by_sku[line.internal_sku] = resulting
        movements = []
        balances = []
        for index, line in enumerate(request.lines):
            resulting = resulting_by_sku[line.internal_sku]
            movement = InventoryMovement(
                movement_id=f"{request.operation_id}.m{index + 1}",
                operation_id=request.operation_id,
                internal_sku=line.internal_sku,
                movement_type=line.movement_type,
                quantity_delta=line.quantity_delta,
                resulting_balance=resulting,
                reason=request.reason,
                actor_id=request.actor_id,
                idempotency_key=request.idempotency_key,
                occurred_at=request.occurred_at,
            )
            prior = store.balances[line.internal_sku]
            balance = InventoryBalance(
                internal_sku=line.internal_sku,
                on_hand=resulting,
                revision=prior.revision + 1,
                updated_at=request.occurred_at,
            )
            store.balances[line.internal_sku] = balance
            movements.append(movement)
            balances.append(balance)
            store.record_movement(movement)
        store.commit_count += 1
        result = InventoryAdjustmentResult(
            request=request, movements=movements, balances=balances
        )
        store.confirm_operation(request)
        self.results[request.operation_id] = result
        return result

    def _commit_stocktake(self, ctx: ExecutionContext, key: str, request: Any) -> Any:
        store = self._store
        operation_id = store.begin_operation(request)
        if operation_id is None:
            return self.results[request.operation_id]
        for line in request.lines:
            prior = store.balances.get(line.internal_sku)
            actual_revision = prior.revision if prior is not None else 0
            if (line.expected_balance_revision is not None
                    and line.expected_balance_revision != actual_revision):
                raise ConflictError(
                    "inventory changed; refresh and confirm again",
                    details={"field": "expected_balance_revision",
                             "reason": "balance_revision_conflict"},
                )
            if prior is None:
                raise InvalidStateError(
                    "a balance transition requires an existing balance",
                    details={"field": "prior_on_hand", "reason": "prior_balance_required"},
                )
            occupied = sum(
                row.total_exposure_quantity
                for row in store.rows.get(line.internal_sku, ())
            )
            if line.counted_on_hand < occupied:
                raise ConflictError(
                    "inventory cannot be reduced below channel occupancy",
                    details={"field": "on_hand",
                             "reason": "inventory_below_channel_occupancy"},
                )
        movements = []
        balances = []
        for index, line in enumerate(request.lines):
            prior = store.balances[line.internal_sku]
            delta = line.counted_on_hand - prior.on_hand
            movement = InventoryMovement(
                movement_id=f"{request.operation_id}.m{index + 1}",
                operation_id=request.operation_id,
                internal_sku=line.internal_sku,
                movement_type=MovementType.STOCKTAKE_ADJUSTMENT,
                quantity_delta=delta,
                resulting_balance=line.counted_on_hand,
                reason=request.reason,
                actor_id=request.actor_id,
                idempotency_key=request.idempotency_key,
                occurred_at=request.occurred_at,
            )
            balance = InventoryBalance(
                internal_sku=line.internal_sku,
                on_hand=line.counted_on_hand,
                revision=prior.revision + 1,
                updated_at=request.occurred_at,
            )
            store.balances[line.internal_sku] = balance
            movements.append(movement)
            balances.append(balance)
            store.record_movement(movement)
        store.commit_count += 1
        result = StocktakeResult(request=request, movements=movements, balances=balances)
        store.confirm_operation(request)
        self.results[request.operation_id] = result
        return result

    def _append_cost(self, ctx: ExecutionContext, key: str, record: Any) -> Any:
        store = self._store
        existing = next(
            (r for r in store.costs if r.cost_record_id == record.cost_record_id), None
        )
        if existing is not None:
            if existing == record:
                return existing  # 幂等重放
            raise ConflictError(
                "the cost record id is already used with different content",
                details={"field": "cost_record_id", "reason": "content_drift"},
            )
        store.costs.append(record)
        store.commit_count += 1
        return record


# ---------------------------------------------------------------------------
# 库存查询 fake（镜像 InventoryQueryService：READ → Registry 顺序视图 + 流水窄面）
# ---------------------------------------------------------------------------


class FakeInventoryQuery:
    """结构 conform InventoryQueryProtocol；镜像 InventoryQueryService（含
    S5-03A1 追加的 ``get_sku_movements`` 窄面）。"""

    def __init__(
        self, store: FakeStore, *,
        force_view_type: object | None = None,
        reorder: bool = False,
        force_movement_type: object | None = None,
    ) -> None:
        self._store = store
        self.calls: list[tuple[object, object]] = []
        self.movement_calls: list[tuple[object, object, object, object]] = []
        self.force_view_type = force_view_type
        self.reorder = reorder
        self.force_movement_type = force_movement_type

    def _require_read(self, context: object) -> ExecutionContext:
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "request_invalid"},
            )
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError(
                "actor lacks the read capability",
                details={"reason": "read_required"},
            )
        return context

    def _product_skus(self, key: str) -> list[str]:
        skus = self._store.products.get(key)
        if skus is None:
            raise NotFoundError(
                "the requested product has no sku allocation",
                details={"field": "product_key", "reason": "product_allocation_missing"},
            )
        return skus

    def get_product_inventory(
        self, product_key: object, context: object,
    ) -> tuple[Any, ...]:
        self.calls.append((product_key, context))
        self._require_read(context)
        key = str(product_key)
        skus = self._product_skus(key)
        ordered = list(reversed(skus)) if self.reorder else skus
        views = []
        for sku in ordered:
            if self.force_view_type is not None:
                views.append(self.force_view_type)
                continue
            views.append(
                SkuInventoryView(
                    internal_sku=sku,
                    balance=self._store.balances.get(sku),
                    cost_current=self._store.cost_current(sku),
                    cost_history=self._store.cost_history(sku),
                )
            )
        return tuple(views)

    def get_sku_movements(
        self,
        product_key: object,
        internal_sku: object,
        context: object,
        limit: int | None = None,
    ) -> tuple[Any, ...]:
        """镜像 S5-03A1 ``get_sku_movements``：READ → 归属 → 升序（limit 取尾）。"""
        self.movement_calls.append((product_key, internal_sku, context, limit))
        self._require_read(context)
        key = str(product_key)
        sku = str(internal_sku)
        known = self._product_skus(key)
        if sku not in known:
            owned = any(sku in skus for skus in self._store.products.values())
            if owned:
                raise InvalidArgumentError(
                    "the requested internal sku does not belong to the requested product",
                    details={"field": "internal_sku", "reason": "sku_product_mismatch"},
                )
            raise NotFoundError(
                "the requested internal sku is not registered",
                details={"field": "internal_sku", "reason": "sku_not_found"},
            )
        items = list(self._store.movements.get(sku, ()))
        if limit is not None:
            if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
                raise InvalidArgumentError(
                    "the limit query parameter must be a positive integer",
                    details={"field": "limit", "reason": "out_of_range"},
                )
            items = items[-limit:]
        if self.force_movement_type is not None:
            return (self.force_movement_type,)
        return tuple(items)


# ---------------------------------------------------------------------------
# 媒体工作区 fake（镜像 MediaWorkspaceQueryService；S4-02H1 冻结面）
# ---------------------------------------------------------------------------

_PRODUCT_MEDIA_DEFAULTS: dict[str, dict[str, Any]] = {
    KEY: {
        "product_name": "Calzas Rojas Ñandú",
        "product_status": "active",
        "product_type_key": "leggings",
        "revision_id": "rev-0042",
        "revision_number": 2,
        "style_name": "Calzas Rojas",
    },
    KEY_2: {
        "product_name": "Pantalones Algodón",
        "product_status": "active",
        "product_type_key": "pants",
        "revision_id": "rev-0099",
        "revision_number": 1,
        "style_name": "Pantalones Algodón",
    },
}
_DIMS_COLORS = ("Rojo", "Negro", "Azul")
_DIMS_TALLES = ("M", "L", "XL")


def make_media_view(
    *,
    product_key: str = KEY,
    product_name: str = "Calzas Rojas Ñandú",
    product_status: str = "active",
    product_type_key: str = "leggings",
    revision_id: str = "rev-0042",
    revision_number: int = 2,
    style_name: str = "Calzas Rojas",
    style_status: str = "active",
    variants: tuple[MediaWorkspaceVariantView, ...],
    active_variant_count: int | None = None,
) -> MediaWorkspaceView:
    """构造媒体工作区视图（计数自洽由 DTO 构造器复核）。"""
    if active_variant_count is None:
        active_variant_count = sum(
            1 for v in variants if v.status == "active"
        )
    style = MediaWorkspaceStyleView(
        style_id="s-0001",
        style_key="DEFAULT",
        name=style_name,
        status=style_status,
        variants=variants,
    )
    return MediaWorkspaceView(
        product_key=product_key,
        product_name=product_name,
        product_status=product_status,
        product_type_key=product_type_key,
        revision_id=revision_id,
        revision_number=revision_number,
        style_count=1,
        variant_count=len(variants),
        active_variant_count=active_variant_count,
        styles=(style,),
    )


def default_media_view(store: FakeStore, product_key: str) -> MediaWorkspaceView:
    """确定性默认视图：每 SKU 一个 variant（internal_sku 全量）；首个 SKU 带两条
    有序 detail_media，其余无媒体。测试可经 ``store.media_views`` 覆盖任意形状。"""
    skus = store.products[product_key]
    defaults = _PRODUCT_MEDIA_DEFAULTS.get(product_key, {
        "product_name": product_key,
        "product_status": "active",
        "product_type_key": "goods",
        "revision_id": "rev-0001",
        "revision_number": 1,
        "style_name": product_key,
    })
    variants: list[MediaWorkspaceVariantView] = []
    for index, sku in enumerate(skus):
        media: tuple[MediaWorkspaceMediaView, ...] = ()
        if index == 0:
            media = (
                MediaWorkspaceMediaView(sha256=sha256_tag(1), filename="a.jpg"),
                MediaWorkspaceMediaView(sha256=sha256_tag(2), filename=None),
            )
        variants.append(
            MediaWorkspaceVariantView(
                variant_id=f"v-{index + 1:04d}",
                variant_key=f"VARIANT-{index + 1}",
                status="active",
                dimensions={
                    "color": _DIMS_COLORS[index % 3],
                    "size": _DIMS_TALLES[index % 3],
                },
                internal_sku=sku,
                detail_media=media,
            )
        )
    return make_media_view(
        product_key=product_key,
        product_name=defaults["product_name"],
        product_status=defaults["product_status"],
        product_type_key=defaults["product_type_key"],
        revision_id=defaults["revision_id"],
        revision_number=defaults["revision_number"],
        style_name=defaults["style_name"],
        variants=tuple(variants),
    )


class FakeMediaWorkspaceQuery:
    """结构 conform ProductWorkspaceQueryProtocol（镜像 MediaWorkspaceQueryService）。"""

    def __init__(
        self, store: FakeStore,
        *,
        forced_view: object | None = None,
    ) -> None:
        self._store = store
        self.calls: list[tuple[object, object]] = []
        self.forced_view = forced_view

    def query(self, product_key: object, context: object) -> MediaWorkspaceView:
        self.calls.append((product_key, context))
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "request_invalid"},
            )
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError(
                "actor lacks the read capability",
                details={"reason": "read_required"},
            )
        key = str(product_key)
        if key not in self._store.products:
            raise NotFoundError(
                "the requested product has no sku allocation",
                details={"field": "product_key", "reason": "product_allocation_missing"},
            )
        if self.forced_view is not None:
            return self.forced_view  # type: ignore[return-value]
        view = self._store.media_views.get(key)
        if view is None:
            view = default_media_view(self._store, key)
        return view


# ---------------------------------------------------------------------------
# 占用查询 / 重分配命令 fake（镜像 AllocationQueryService / AllocationCommandService）
# ---------------------------------------------------------------------------


class FakeAllocationQuery:
    """结构 conform AllocationQueryProtocol；镜像 AllocationQueryService。"""

    def __init__(self, store: FakeStore, *, reorder: bool = False) -> None:
        self._store = store
        self.calls: list[tuple[object, ...]] = []
        self.reorder = reorder

    def _require_read(self, context: object) -> None:
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "request_invalid"},
            )
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError(
                "actor lacks the read capability",
                details={"reason": "read_required"},
            )

    def _view(self, sku: str) -> SkuAllocationView:
        rows = self._store.allocation_rows(sku)
        snapshot = derive_availability_snapshot(sku, self._store.on_hand(sku), rows)
        return SkuAllocationView(internal_sku=sku, snapshot=snapshot, accounts=rows)

    def get_product_availability(
        self, product_key: object, context: object,
    ) -> tuple[Any, ...]:
        self.calls.append((product_key, context))
        self._require_read(context)
        key = str(product_key)
        skus = self._store.products.get(key)
        if skus is None:
            raise NotFoundError(
                "the requested product has no sku allocation",
                details={"field": "product_key", "reason": "product_allocation_missing"},
            )
        ordered = list(reversed(skus)) if self.reorder else skus
        return tuple(self._view(sku) for sku in ordered)

    def get_sku_availability(
        self, product_key: object, internal_sku: object, context: object,
    ) -> Any:
        self.calls.append((product_key, internal_sku, context))
        self._require_read(context)
        key = str(product_key)
        sku = str(internal_sku)
        known = self._store.products.get(key)
        if known is None:
            raise NotFoundError(
                "the requested product has no sku allocation",
                details={"field": "product_key", "reason": "product_allocation_missing"},
            )
        if sku not in known:
            raise NotFoundError(
                "the requested internal sku is not registered",
                details={"field": "internal_sku", "reason": "sku_not_found"},
            )
        rows = self._store.allocation_rows(sku)
        snapshot = derive_availability_snapshot(sku, self._store.on_hand(sku), rows)
        return SkuAllocationView(internal_sku=sku, snapshot=snapshot, accounts=rows)


class FakeAllocationCommands:
    """结构 conform AllocationCommandProtocol；镜像 AllocationCommandService。

    创建语义按冻结纯函数 ``validate_reallocation_targets`` 判定：结构性违约原样
    抛稳定错误；重分配后仍超额（``targets_exceed_on_hand``）→ 结构化
    ``ReallocationBlockedResult``（非异常）；否则持久化 DRAFT 计划（幂等重放返回
    既有计划，同 plan_id 异内容冲突）。``status_override`` 用于模拟对既有已推进
    计划的幂等重放（如 UNKNOWN/APPROVED）返回。
    """

    def __init__(
        self, store: FakeStore, gate: FakeMaintenanceGate,
        *, status_override: ReallocationStatus | None = None,
    ) -> None:
        self._store = store
        self._gate = gate
        self.status_override = status_override
        self.calls: list[tuple[object, str, object]] = []
        self.plans_seen: list[str] = []

    def create_reallocation(
        self, context: object, product_key: object, request: object,
    ) -> Any:
        self.calls.append((context, product_key, request))
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "request_invalid"},
            )
        if not isinstance(request, CreateReallocationRequest):
            raise InvalidArgumentError(
                "request must be a CreateReallocationRequest",
                details={"field": "request", "reason": "request_invalid"},
            )
        self._require_capability(context)
        self._gate.require_write_allowed(context, ALLOCATION_WRITE_OPERATION)
        self._require_operation_identity(context, request)
        key = str(product_key)
        known = self._store.products.get(key)
        if known is None or request.internal_sku not in known:
            raise NotFoundError(
                "the requested internal sku is not registered",
                details={"field": "internal_sku", "reason": "sku_not_found"},
            )
        existing = self._store.plans.get(request.plan_id)
        if existing is not None:
            if (
                existing.operation_id != request.operation_id
                or existing.internal_sku != request.internal_sku
                or existing.steps != request.steps
            ):
                raise ConflictError(
                    "the plan id is already used with different reallocation content",
                    details={"field": "plan_id", "reason": "plan_content_conflict"},
                )
            return existing
        plan = ReallocationPlan(
            plan_id=request.plan_id,
            operation_id=request.operation_id,
            internal_sku=request.internal_sku,
            steps=request.steps,
        )
        rows = self._store.allocation_rows(request.internal_sku)
        on_hand = self._store.on_hand(request.internal_sku)
        try:
            validate_reallocation_targets(plan, rows, on_hand)
        except InvalidStateError as exc:
            if exc.details.get("reason") == "targets_exceed_on_hand":
                return self._build_blocked(plan, rows, on_hand)
            raise
        if self.status_override is not None:
            plan = ReallocationPlan(
                plan_id=plan.plan_id,
                operation_id=plan.operation_id,
                internal_sku=plan.internal_sku,
                steps=plan.steps,
                status=self.status_override,
            )
        self.plans_seen.append(plan.plan_id)
        self._store.record_plan(plan)
        return plan

    @staticmethod
    def _require_capability(ctx: ExecutionContext) -> None:
        if not ctx.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                _MSG_PRODUCT_WRITE, details={"reason": "product_write_required"}
            )

    @staticmethod
    def _require_operation_identity(ctx: ExecutionContext, request: Any) -> None:
        if ctx.actor != request.actor_id:
            raise PermissionDeniedError(
                "the request actor must match the execution context actor",
                details={"field": "actor_id", "reason": "actor_mismatch"},
            )
        if ctx.idempotency_key is None:
            raise InvalidArgumentError(
                "an idempotency key is required and must be provided by the execution context",
                details={"field": "idempotency_key", "reason": "idempotency_key_required"},
            )
        if ctx.idempotency_key != request.idempotency_key:
            raise InvalidArgumentError(
                "the request idempotency key must match the execution context idempotency key",
                details={"field": "idempotency_key", "reason": "idempotency_key_mismatch"},
            )

    def _build_blocked(
        self, plan: ReallocationPlan, rows: tuple[ChannelAllocation, ...], on_hand: int,
    ) -> ReallocationBlockedResult:
        current_total = sum(row.total_exposure_quantity for row in rows)
        net_delta = sum(step.quantity_delta for step in plan.steps)
        projected_total = current_total + net_delta
        snapshot = derive_availability_snapshot(plan.internal_sku, on_hand, rows)
        return ReallocationBlockedResult(
            plan_id=plan.plan_id,
            operation_id=plan.operation_id,
            internal_sku=plan.internal_sku,
            snapshot=snapshot,
            requested_net_delta=net_delta,
            projected_total=projected_total,
            required_additional=projected_total - on_hand,
        )


# ---------------------------------------------------------------------------
# Web 壳与请求辅助
# ---------------------------------------------------------------------------


class _Harness:
    """组装：create_app + 注入 inventory router；提供角色客户端与写头。"""

    def __init__(
        self,
        store: FakeStore,
        *,
        inventory_query: FakeInventoryQuery | None = None,
        allocation_query: FakeAllocationQuery | None = None,
        allocation_commands: FakeAllocationCommands | None = None,
        product_workspace_query: FakeMediaWorkspaceQuery | None = None,
    ) -> None:
        gate = FakeMaintenanceGate(store)
        commands = FakeInventoryCommands(store, gate)
        self.gate = gate
        self.store = store
        self.commands = commands
        self.queries = inventory_query or FakeInventoryQuery(store)
        self.alloc_query = allocation_query or FakeAllocationQuery(store)
        self.alloc_commands = allocation_commands or FakeAllocationCommands(store, gate)
        self.media_query = product_workspace_query or FakeMediaWorkspaceQuery(store)
        self.clock = FakeClock()
        app = create_app(
            resolve_user_role=FixedUserAccessResolver(dict(USERS)),
            csrf_secret=SECRET,
            trusted_proxy_hosts={"testclient", "127.0.0.1"},
            allowed_hosts={"testserver"},
        )
        app.include_router(
            create_inventory_router(
                inventory_query=self.queries,
                inventory_commands=commands,
                allocation_query=self.alloc_query,
                allocation_commands=self.alloc_commands,
                product_workspace_query=self.media_query,
                clock=self.clock,
            )
        )
        self.app = app

    def client(self, user: str | None = None) -> Any:
        kwargs: dict[str, Any] = {"raise_server_exceptions": False}
        if user is not None:
            kwargs["headers"] = {X_AUTHENTICATED_USER: user}
        return TestClient(self.app, **kwargs)

    def csrf(self, actor: str) -> str:
        return self.app.state.csrf.issue(actor=actor, host="testserver")

    def write_headers(self, actor: str, *, idem: str) -> dict[str, str]:
        return {
            X_CSRF_TOKEN: self.csrf(actor),
            X_IDEMPOTENCY_KEY: idem,
            "Origin": "http://testserver",
        }


def make_harness(**kwargs: Any) -> _Harness:
    store = FakeStore()
    store.open_balance(_SKU_A, on_hand=10, revision=1)
    store.open_balance(_SKU_B, on_hand=4, revision=1)
    store.set_rows(
        _SKU_A,
        [
            ChannelAllocation(
                internal_sku=_SKU_A, channel_account_key="ml-1",
                confirmed_quantity=3, unknown_exposure_quantity=0,
            ),
            ChannelAllocation(
                internal_sku=_SKU_A, channel_account_key="ml-2",
                confirmed_quantity=2, unknown_exposure_quantity=0,
            ),
        ],
    )
    return _Harness(store, **kwargs)


def assert_error_json(resp: Any, *, code: str, reason: str) -> dict[str, Any]:
    """断言统一 ``{error:{code,message,details}}`` 形状并返回 details。"""
    assert resp.status_code < 500, resp.text
    body = resp.json()
    assert set(body) == {"error"}
    err = body["error"]
    assert set(err) == {"code", "message", "details"}
    assert err["code"] == code
    assert err["details"]["reason"] == reason
    return err["details"]


def receive_payload(sku: str = _SKU_A, quantity: int = 5, **extra: Any) -> dict[str, Any]:
    body = {"action": "receive", "internal_sku": sku, "quantity": quantity,
            "expected_balance_revision": 1, "reason": "收货入库"}
    body.update(extra)
    return body


def issue_payload(sku: str = _SKU_A, quantity: int = 2, **extra: Any) -> dict[str, Any]:
    body = {"action": "issue", "internal_sku": sku, "quantity": quantity,
            "expected_balance_revision": 1, "reason": "人工出库"}
    body.update(extra)
    return body


def stocktake_payload(sku: str = _SKU_A, actual: int = 9, **extra: Any) -> dict[str, Any]:
    body = {"action": "stocktake", "internal_sku": sku, "actual_quantity": actual,
            "expected_balance_revision": 1, "reason": "月底盘点"}
    body.update(extra)
    return body


def cost_payload(sku: str = _SKU_A, amount: int = 5000, **extra: Any) -> dict[str, Any]:
    body = {"action": "record_cost", "internal_sku": sku, "amount": amount,
            "currency": "CLP", "reason": "采购成本", "set_as_current": True}
    body.update(extra)
    return body


def realloc_payload(
    sku: str = _SKU_A,
    targets: list[dict[str, Any]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    body = {"action": "create", "internal_sku": sku, "reason": "渠道重分配",
            "targets": targets or [{"channel_account_key": "ml-1", "quantity": 1},
                                   {"channel_account_key": "ml-2", "quantity": 4}]}
    body.update(extra)
    return body


# ===========================================================================
# 冻结常量 / 公开面 / 工厂 fail-closed / 派生
# ===========================================================================


def test_frozen_constants_and_public_surface() -> None:
    assert API_PREFIX == "/api/v1/products"
    assert WORKSPACE_PATH == "/{product_key}/inventory-workspace"
    assert SKU_MOVEMENTS_PATH == "/{product_key}/inventory/skus/{internal_sku}/movements"
    assert ACTIONS_PATH == "/{product_key}/inventory/actions"
    assert REALLOCATIONS_PATH == "/{product_key}/inventory/reallocations"
    assert m.__all__ == [
        "API_PREFIX", "WORKSPACE_PATH", "SKU_MOVEMENTS_PATH",
        "ACTIONS_PATH", "REALLOCATIONS_PATH",
        "MOVEMENTS_DEFAULT_LIMIT", "MOVEMENTS_LIMIT_MAX",
        "derive_inventory_token",
        "InventoryQueryProtocol", "InventoryCommandProtocol",
        "AllocationQueryProtocol", "AllocationCommandProtocol",
        "ProductWorkspaceQueryProtocol",
        "InventoryClockProtocol",
        "create_inventory_router",
    ]
    # movements limit 合同：省略 → 确定性默认；显式上限与 S5-03A1 服务合同一致。
    assert m.MOVEMENTS_DEFAULT_LIMIT == 100
    assert m.MOVEMENTS_LIMIT_MAX == 500
    for protocol in (InventoryQueryProtocol, InventoryCommandProtocol,
                     AllocationQueryProtocol, AllocationCommandProtocol,
                     ProductWorkspaceQueryProtocol, InventoryClockProtocol):
        assert protocol is not None


def test_module_imports_no_forbidden_infrastructure() -> None:
    """AST：inventory.py 不得导入 infra/repository/sqlite/files/os/路径/环境等。"""
    tree = ast.parse(_ROUTER_PATH.read_text(encoding="utf-8"))
    forbidden_prefixes = (
        "os", "pathlib", "sys", "subprocess", "socket", "random", "uuid",
        "sqlite3",
        "commerce_ops.infrastructure", "commerce_ops.application.mutation",
        "commerce_ops.application.system", "commerce_ops.application.intake",
        "commerce_ops.application.product",
        "commerce_ops.application.media.repository",
        "commerce_ops.application.media.detail_service",
        "commerce_ops.application.media.gallery_service",
        "commerce_ops.application.media.hero_service",
        "commerce_ops.application.media.hero_query_service",
        "commerce_ops.application.media.assets",
        "commerce_ops.application.media.hero",
        "commerce_ops.web.app", "commerce_ops.web.api.intake",
        "commerce_ops.web.api.media_detail", "commerce_ops.web.api.media_gallery",
        "commerce_ops.web.api.media_hero", "commerce_ops.web.api.media_hero_actions",
        "commerce_ops.web.api.media", "commerce_ops.web.pages",
        "commerce_ops.web.security",
        "core", "product_core", "product_ingest", "mercado_ops", "paris_ops",
        "walmart_ops", "ripley_ops", "falabella_ops",
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden_prefixes), alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith(forbidden_prefixes), mod
    src = _ROUTER_PATH.read_text(encoding="utf-8")
    for marker in ("COMMERCE_OPS_DATA_ROOT", "COMMERCE_OPS_SECRETS_ROOT",
                   "getenv", "environ", "import sqlite3", "import os",
                   "from pathlib", "import sys", "import uuid"):
        assert marker not in src, marker
    # 薄映射：不复制 Application 命令面 / 不导入 Repository 对象。
    assert "def commit_" not in src
    assert "InventoryLedgerRepository" not in src
    # 媒体工作区只允许导入 workspace_query_service 一个 Application 模块（DTO）。
    assert "workspace_query_service" in src


def test_web_api_root_does_not_auto_export_inventory() -> None:
    """本模块是独立组合单元：不注册到 web.api 根（避免隐式半启用）。"""
    from commerce_ops.web.api import __all__ as web_api_all
    assert "inventory" not in web_api_all


def test_factory_rejects_missing_or_non_conforming_dependencies() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        create_inventory_router(
            inventory_query=None, inventory_commands=object(),  # type: ignore[arg-type]
            allocation_query=object(), allocation_commands=object(),
            product_workspace_query=object(),
        )
    assert exc.value.details == {"field": "inventory_query", "reason": "dependency_invalid"}
    store = FakeStore()
    conforming = {
        "inventory_query": FakeInventoryQuery(store),
        "inventory_commands": FakeInventoryCommands(store, FakeMaintenanceGate(store)),
        "allocation_query": FakeAllocationQuery(store),
        "allocation_commands": FakeAllocationCommands(store, FakeMaintenanceGate(store)),
        "product_workspace_query": FakeMediaWorkspaceQuery(store),
    }
    for field in ("inventory_commands", "allocation_query", "allocation_commands",
                  "product_workspace_query"):
        kwargs = dict(conforming)
        kwargs[field] = object()
        with pytest.raises(InvalidArgumentError) as exc:
            create_inventory_router(clock=object(), **kwargs)
        assert exc.value.details["field"] == field
        assert exc.value.details["reason"] == "dependency_invalid"
    with pytest.raises(InvalidArgumentError) as exc:
        create_inventory_router(clock=object(), **conforming)
    assert exc.value.details["field"] == "clock"
    assert exc.value.details["reason"] == "dependency_invalid"


def test_factory_accepts_conforming_services() -> None:
    harness = make_harness()
    router = create_inventory_router(
        inventory_query=harness.queries,
        inventory_commands=harness.commands,
        allocation_query=harness.alloc_query,
        allocation_commands=harness.alloc_commands,
        product_workspace_query=harness.media_query,
        clock=FakeClock(),
    )
    assert router is not None
    assert isinstance(harness.queries, InventoryQueryProtocol)
    assert isinstance(harness.commands, InventoryCommandProtocol)
    assert isinstance(harness.media_query, ProductWorkspaceQueryProtocol)
    assert isinstance(FakeClock(), InventoryClockProtocol)


def test_derive_token_deterministic_domain_isolated_and_hygienic() -> None:
    one = derive_inventory_token("inventory.receive", actor="bob", idempotency_key="idem-1")
    two = derive_inventory_token("inventory.receive", actor="bob", idempotency_key="idem-1")
    assert one == two
    assert re_fullmatch_token(one)
    # 域隔离：kind / actor / key 任一变化 → 不同 token。
    assert one != derive_inventory_token("inventory.issue", actor="bob", idempotency_key="idem-1")
    assert one != derive_inventory_token("inventory.receive", actor="alice", idempotency_key="idem-1")
    assert one != derive_inventory_token("inventory.receive", actor="bob", idempotency_key="idem-2")
    # 不回显原始 key / actor 内容。
    assert "idem" not in one and "bob" not in one
    assert one.startswith("inventory.receive-")
    assert len(one) == len("inventory.receive-") + 48


def re_fullmatch_token(value: str) -> bool:
    import re
    return re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$", value) is not None


def test_derive_token_rejects_missing_or_bad_key() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        derive_inventory_token("inventory.receive", actor="bob", idempotency_key=None)
    assert exc.value.details == {"field": "idempotency_key", "reason": "idempotency_key_missing"}
    with pytest.raises(InvalidArgumentError) as exc:
        derive_inventory_token("inventory.receive", actor="bob", idempotency_key="bad key")
    assert exc.value.details["reason"] == "invalid_token"
    with pytest.raises(InvalidArgumentError) as exc:
        derive_inventory_token("inventory.receive", actor="", idempotency_key="idem-1")
    assert exc.value.details["reason"] == "invalid_token"
    # 错误不回显输入正文。
    assert "bad key" not in repr(exc.value)
    assert "idem-1" not in repr(exc.value)


# ===========================================================================
# 工作区只读（GET；Viewer 可用；媒体身份/缩略图/封面与严格 SKU 对齐）
# ===========================================================================

_WORKSPACE_TOP_KEYS = {
    "product_key", "product_name", "product_status", "product_type_key",
    "revision_id", "revision_number", "style_count", "variant_count",
    "active_variant_count", "cover_sha256", "capabilities", "skus", "blocked",
}
_SKU_ROW_KEYS = {
    "internal_sku", "status", "variant_label", "thumbnail_sha256",
    "balance", "cost_current", "cost_history", "availability", "allocations",
}


def test_workspace_viewer_and_editor_shape_and_capabilities() -> None:
    for user in ("alice", "bob"):
        harness = make_harness()
        with harness.client(user) as c:
            resp = c.get(workspace_url())
        assert resp.status_code == 200, user
        body = resp.json()
        assert set(body) == {"data"}
        data = body["data"]
        assert set(data) == _WORKSPACE_TOP_KEYS, user
        assert data["product_key"] == KEY
        assert data["product_name"] == "Calzas Rojas Ñandú"
        assert data["product_status"] == "active"
        assert data["product_type_key"] == "leggings"
        assert data["revision_id"] == "rev-0042"
        assert data["revision_number"] == 2
        assert data["style_count"] == 1
        assert data["variant_count"] == 2
        assert data["active_variant_count"] == 2
        caps = data["capabilities"]
        assert set(caps) == {"receive", "issue", "stocktake", "record_cost", "reallocate"}
        if user == "alice":
            assert caps == {"receive": False, "issue": False, "stocktake": False,
                            "record_cost": False, "reallocate": False}
        else:
            assert caps == {"receive": False, "issue": False, "stocktake": False,
                            "record_cost": True, "reallocate": False}
        # Viewer/Editor 商品媒体查询各被调用一次且收到可信上下文。
        assert len(harness.media_query.calls) == 1
        assert harness.media_query.calls[0][1].actor == user  # type: ignore[attr-defined]


def test_workspace_variant_labels_thumbnails_and_cover() -> None:
    harness = make_harness()
    with harness.client("alice") as c:
        resp = c.get(workspace_url())
    data = resp.json()["data"]
    sku_a, sku_b = data["skus"]
    # 每个 SKU 行的展示字段集合固定。
    for row in (sku_a, sku_b):
        assert set(row) == _SKU_ROW_KEYS
    # 缩略图 = variant 有序 detail_media 首个可读 sha256；封面 = 首个活动 SKU 缩略图。
    assert sku_a["variant_label"] == "Calzas Rojas · Rojo · M"
    assert sku_a["thumbnail_sha256"] == sha256_tag(1)
    assert sku_b["variant_label"] == "Calzas Rojas · Negro · L"
    assert sku_b["thumbnail_sha256"] is None
    assert data["cover_sha256"] == sha256_tag(1)


def test_workspace_projection_shape_and_null_semantics() -> None:
    harness = make_harness()
    with harness.client("alice") as c:
        resp = c.get(workspace_url())
    data = resp.json()["data"]
    sku_a, sku_b = data["skus"]
    # A：已开户余额 + 成本缺省（None）→ 不伪造 0。
    assert sku_a["balance"] == {
        "on_hand": 10, "revision": 1,
        "updated_at": _at().isoformat(),
    }
    assert sku_a["cost_current"] is None
    assert sku_a["cost_history"] == []
    assert sku_a["availability"] == {
        "on_hand": 10, "confirmed_allocated": 5, "unknown_exposure": 0,
        "remaining_publishable": 5, "shortage": 0, "blocked": False,
    }
    assert sku_a["allocations"] == [
        {"channel_account_key": "ml-1", "confirmed_quantity": 3,
         "unknown_exposure_quantity": 0},
        {"channel_account_key": "ml-2", "confirmed_quantity": 2,
         "unknown_exposure_quantity": 0},
    ]
    # B：无占用行 → allocations 为空数组（不伪造空态）。
    assert sku_b["allocations"] == []
    assert sku_b["availability"]["confirmed_allocated"] == 0
    # 响应不含内部身份/幂等标记（internal_sku / variant_label 是业务展示键）。
    text = resp.text
    for token in ("idempotency", "actor", "operation_id", "cost_record_id",
                  "movement_id", "revision_id"):
        if token == "revision_id":
            continue  # revision_id 是媒体工作区业务标识（商品 Revision），允许
        assert token not in text, token


def test_workspace_null_balance_is_ledger_unopened() -> None:
    harness = make_harness()
    del harness.store.balances[_SKU_B]
    with harness.client("alice") as c:
        resp = c.get(workspace_url())
    data = resp.json()["data"]
    sku_b = data["skus"][1]
    assert sku_b["balance"] is None  # 账本未开户 = 0 库存语义
    assert sku_b["availability"]["on_hand"] == 0
    assert sku_b["variant_label"] == "Calzas Rojas · Negro · L"


def test_workspace_cost_current_and_history_projection() -> None:
    harness = make_harness()
    record = PurchaseCostRecord(
        cost_record_id="cost-0001",
        internal_sku=_SKU_A,
        amount=12000,
        currency="CLP",
        effective_at=_at(1),
        recorded_by="bob",
        reason="采购入库成本",
        created_at=_at(1),
        receipt_reference="GRN-9",
        set_as_current=True,
    )
    harness.store.costs.append(record)
    with harness.client("alice") as c:
        resp = c.get(workspace_url())
    sku_a = resp.json()["data"]["skus"][0]
    assert sku_a["cost_current"] == {
        "amount": 12000, "currency": "CLP",
        "receipt_reference": "GRN-9", "created_at": _at(1).isoformat(),
    }
    assert sku_a["cost_history"] == [{
        "amount": 12000, "currency": "CLP", "set_as_current": True,
        "receipt_reference": "GRN-9", "reason": "采购入库成本",
        "created_by": "bob", "created_at": _at(1).isoformat(),
    }]


def test_workspace_blocked_skus_listed() -> None:
    harness = make_harness()
    # SKU A 占用 5 / 库存 10 未阻断；把余额降为 3 → 超额 → blocked。
    harness.store.balances[_SKU_A] = InventoryBalance(
        internal_sku=_SKU_A, on_hand=3, revision=2, updated_at=_at(2)
    )
    with harness.client("alice") as c:
        resp = c.get(workspace_url())
    data = resp.json()["data"]
    assert len(data["blocked"]) == 1
    entry = data["blocked"][0]
    assert entry["internal_sku"] == _SKU_A
    assert entry["account_label"] is None and entry["plan_id"] is None
    assert entry["on_hand"] == 3
    assert entry["confirmed_allocated"] == 5
    assert entry["shortage"] == 2
    assert entry["required"] == 2
    sku_a = data["skus"][0]
    assert sku_a["availability"]["blocked"] is True
    assert sku_a["availability"]["remaining_publishable"] == 0


def test_workspace_product_identity_passthrough_and_cover_null_without_media() -> None:
    """媒体视图商品级身份原样透传；无媒体/非活动变体 → 缩略图与封面均 null。"""
    store = FakeStore()
    store.open_balance(_SKU_A, on_hand=10, revision=1)
    store.open_balance(_SKU_B, on_hand=4, revision=1)
    store.media_views[KEY] = make_media_view(
        product_name="Calzas Renombradas",
        product_status="archived",
        product_type_key="leggings",
        revision_id="rev-9999",
        revision_number=5,
        style_name="Estilo Único",
        style_status="archived",
        variants=(
            MediaWorkspaceVariantView(
                variant_id="v-a", variant_key="A", status="archived",
                dimensions={}, internal_sku=_SKU_A, detail_media=()),
            MediaWorkspaceVariantView(
                variant_id="v-b", variant_key="B", status="archived",
                dimensions={"size": "L"}, internal_sku=_SKU_B, detail_media=()),
        ),
    )
    harness = _Harness(store)
    with harness.client("alice") as c:
        resp = c.get(workspace_url())
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["product_name"] == "Calzas Renombradas"
    assert data["product_status"] == "archived"
    assert data["revision_id"] == "rev-9999"
    assert data["revision_number"] == 5
    assert data["cover_sha256"] is None  # 无任何活动变体媒体
    sku_a, sku_b = data["skus"]
    assert sku_a["thumbnail_sha256"] is None
    assert sku_b["thumbnail_sha256"] is None
    assert sku_a["variant_label"] == "Estilo Único"
    assert sku_b["variant_label"] == "Estilo Único · L"


def test_workspace_cover_prefers_first_active_sku_with_thumbnail() -> None:
    """首个活动且带缩略图的 SKU 决定封面（首个 SKU 无媒体则取后续活动 SKU）。"""
    store = FakeStore()
    store.open_balance(_SKU_A, on_hand=10, revision=1)
    store.open_balance(_SKU_B, on_hand=4, revision=1)
    store.media_views[KEY] = make_media_view(
        variants=(
            MediaWorkspaceVariantView(
                variant_id="v-a", variant_key="A", status="active",
                dimensions={"color": "Rojo", "size": "M"},
                internal_sku=_SKU_A, detail_media=()),
            MediaWorkspaceVariantView(
                variant_id="v-b", variant_key="B", status="active",
                dimensions={"color": "Negro", "size": "L"},
                internal_sku=_SKU_B,
                detail_media=(MediaWorkspaceMediaView(sha256=sha256_tag(5)),)),
        ),
    )
    harness = _Harness(store)
    with harness.client("alice") as c:
        resp = c.get(workspace_url())
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    sku_a, sku_b = data["skus"]
    assert sku_a["thumbnail_sha256"] is None
    assert sku_b["thumbnail_sha256"] == sha256_tag(5)
    assert data["cover_sha256"] == sha256_tag(5)


def test_workspace_malformed_product_key_is_404_before_service() -> None:
    harness = make_harness()
    with harness.client("alice") as c:
        resp = c.get(workspace_url("BAD KEY with spaces"))
    details = assert_error_json(resp, code="not_found", reason="product_not_found")
    assert details["field"] == "product_key"
    assert "BAD KEY" not in resp.text
    assert harness.media_query.calls == []
    with harness.client("alice") as c:
        resp = c.get(workspace_url("x" * 250))
    assert_error_json(resp, code="not_found", reason="product_not_found")
    assert harness.media_query.calls == []


def test_workspace_unknown_product_passthrough_404() -> None:
    harness = make_harness()
    with harness.client("alice") as c:
        resp = c.get(workspace_url("no-such-product"))
    assert_error_json(resp, code="not_found", reason="product_allocation_missing")
    # 商品工作区查询先于库存/占用查询被调用（存在性判定在服务）。
    assert len(harness.media_query.calls) == 1
    assert harness.queries.calls == []


def test_workspace_read_denied_passthrough_service_permission() -> None:
    class DenyMediaQuery(FakeMediaWorkspaceQuery):
        def query(self, product_key, context):
            raise PermissionDeniedError(
                "actor lacks the read capability", details={"reason": "read_required"}
            )

    store = FakeStore()
    store.open_balance(_SKU_A, on_hand=10, revision=1)
    store.open_balance(_SKU_B, on_hand=4, revision=1)
    harness = _Harness(store, product_workspace_query=DenyMediaQuery(store))
    with harness.client("alice") as c:
        resp = c.get(workspace_url())
    assert_error_json(resp, code="forbidden", reason="read_required")


def test_workspace_drift_between_services_fails_closed() -> None:
    # 库存视图与占用视图 SKU 顺序漂移 → invalid_state（不投影错位数据）。
    store = FakeStore()
    store.open_balance(_SKU_A, on_hand=10, revision=1)
    store.open_balance(_SKU_B, on_hand=4, revision=1)
    harness = _Harness(
        store,
        inventory_query=FakeInventoryQuery(store, reorder=True),
        allocation_query=FakeAllocationQuery(store),
    )
    with harness.client("alice") as c:
        resp = c.get(workspace_url())
    assert_error_json(resp, code="invalid_state", reason="service_result_invalid")
    assert "CAL-0001" not in resp.text

    # 长度漂移（库存多一行）同样 fail-closed。
    store2 = FakeStore()
    store2.open_balance(_SKU_A, on_hand=10, revision=1)
    store2.open_balance(_SKU_B, on_hand=4, revision=1)
    store2.balances[_SKU_C] = InventoryBalance(
        internal_sku=_SKU_C, on_hand=1, revision=1, updated_at=_at()
    )

    class ExtraRowQuery(FakeInventoryQuery):
        def get_product_inventory(self, product_key, context):
            base = super().get_product_inventory(product_key, context)
            return base + (SkuInventoryView(
                internal_sku=_SKU_C,
                balance=store2.balances[_SKU_C],
                cost_current=None,
                cost_history=(),
            ),)

    harness2 = _Harness(store2, inventory_query=ExtraRowQuery(store2))
    with harness2.client("alice") as c:
        resp = c.get(workspace_url())
    assert_error_json(resp, code="invalid_state", reason="service_result_invalid")


def test_workspace_media_registry_sku_drift_fails_closed() -> None:
    # 媒体视图缺少 Registry SKU 的 variant → 漂移 fail-closed。
    store = FakeStore()
    store.open_balance(_SKU_A, on_hand=10, revision=1)
    store.open_balance(_SKU_B, on_hand=4, revision=1)
    store.media_views[KEY] = make_media_view(
        variants=(MediaWorkspaceVariantView(
            variant_id="v-a", variant_key="A", status="active",
            dimensions={"color": "Rojo", "size": "M"},
            internal_sku=_SKU_A,
            detail_media=(MediaWorkspaceMediaView(sha256=sha256_tag(1)),),
        ),),
    )
    harness = _Harness(store)
    with harness.client("alice") as c:
        resp = c.get(workspace_url())
    assert_error_json(resp, code="invalid_state", reason="service_result_invalid")

    # 媒体视图携带 Registry 之外的 SKU → 漂移 fail-closed。
    store2 = FakeStore()
    store2.open_balance(_SKU_A, on_hand=10, revision=1)
    store2.open_balance(_SKU_B, on_hand=4, revision=1)
    store2.media_views[KEY] = make_media_view(
        variants=(
            MediaWorkspaceVariantView(
                variant_id="v-a", variant_key="A", status="active",
                dimensions={}, internal_sku=_SKU_A, detail_media=()),
            MediaWorkspaceVariantView(
                variant_id="v-b", variant_key="B", status="active",
                dimensions={}, internal_sku=_SKU_B, detail_media=()),
            MediaWorkspaceVariantView(
                variant_id="v-x", variant_key="X", status="active",
                dimensions={}, internal_sku=_SKU_C, detail_media=()),
        ),
    )
    harness2 = _Harness(store2)
    with harness2.client("alice") as c:
        resp = c.get(workspace_url())
    assert_error_json(resp, code="invalid_state", reason="service_result_invalid")

    # 媒体视图 product_key 与请求漂移 → fail-closed（不投影跨 Product 数据）。
    store3 = FakeStore()
    store3.open_balance(_SKU_A, on_hand=10, revision=1)
    store3.open_balance(_SKU_B, on_hand=4, revision=1)
    store3.media_views[KEY] = make_media_view(
        product_key="other-product",
        variants=(
            MediaWorkspaceVariantView(
                variant_id="v-a", variant_key="A", status="active",
                dimensions={}, internal_sku=_SKU_A, detail_media=()),
            MediaWorkspaceVariantView(
                variant_id="v-b", variant_key="B", status="active",
                dimensions={}, internal_sku=_SKU_B, detail_media=()),
        ),
    )
    harness3 = _Harness(store3)
    with harness3.client("alice") as c:
        resp = c.get(workspace_url())
    assert_error_json(resp, code="invalid_state", reason="service_result_invalid")


def test_workspace_bad_return_type_fails_closed() -> None:
    store = FakeStore()
    store.open_balance(_SKU_A, on_hand=10, revision=1)
    store.open_balance(_SKU_B, on_hand=4, revision=1)
    harness = _Harness(
        store,
        inventory_query=FakeInventoryQuery(store, force_view_type="not-a-view"),
        product_workspace_query=FakeMediaWorkspaceQuery(
            store, forced_view="not-a-media-view"
        ),
    )
    with harness.client("alice") as c:
        resp = c.get(workspace_url())
    assert_error_json(resp, code="invalid_state", reason="service_result_invalid")


def test_workspace_write_methods_rejected() -> None:
    harness = make_harness()
    # 带合法 CSRF/Idempotency-Key 的写方法仍被只读端点拒绝（无 POST 路由）。
    with harness.client("bob") as c:
        resp = c.post(
            workspace_url(), json={},
            headers=harness.write_headers("bob", idem="idem-ws-write"),
        )
    assert resp.status_code == 405  # 只读端点无写
    with harness.client("alice") as c:
        resp = c.post(workspace_url(), json={})  # 无 CSRF → 门禁先拒（403）
    assert resp.status_code == 403


def test_gate_missing_identity_and_unknown_user() -> None:
    harness = make_harness()
    with harness.client(None) as c:
        resp = c.get(workspace_url())
    assert resp.status_code == 401
    body = resp.json()
    assert body["error"]["code"] == "unauthorized"
    with harness.client("mallory") as c:
        resp = c.get(workspace_url())
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "unauthorized"
    # 服务未被调用。
    assert harness.media_query.calls == []


# ===========================================================================
# 单 SKU 流水历史（GET movements；只经 get_sku_movements 窄面）
# ===========================================================================

_MOVEMENT_ROW_KEYS = {
    "internal_sku", "movement_type", "quantity_delta", "resulting_balance",
    "reason", "actor_id", "occurred_at",
}


def _seed_movement_history(harness: _Harness) -> None:
    """经 actions API 产生 SKU A 的三条流水：+5 / +3 / -2（升序历史）。"""
    with harness.client("bob") as c:
        for idem, payload in [
            ("idem-his-1", receive_payload(quantity=5)),
            ("idem-his-2", receive_payload(quantity=3, expected_balance_revision=2)),
            ("idem-his-3", issue_payload(quantity=2, expected_balance_revision=3)),
        ]:
            resp = c.post(
                actions_url(), json=payload,
                headers=harness.write_headers("bob", idem=idem),
            )
            assert resp.status_code == 200, resp.text


def test_movements_success_history_ascending_and_safe_projection() -> None:
    harness = make_harness()
    _seed_movement_history(harness)
    with harness.client("alice") as c:  # Viewer 可读
        resp = c.get(movements_url())
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert isinstance(data, list)
    assert len(data) == 3
    assert [row["movement_type"] for row in data] == [
        "receipt", "receipt", "manual_adjustment",
    ]
    assert [row["quantity_delta"] for row in data] == [5, 3, -2]
    assert [row["resulting_balance"] for row in data] == [15, 18, 16]
    for row in data:
        assert set(row) == _MOVEMENT_ROW_KEYS
        assert row["internal_sku"] == _SKU_A
        assert row["reason"]
        assert row["actor_id"] == "bob"
        assert row["occurred_at"] == _at().isoformat()
    # 不回显内部幂等键 / 路径 / 底层身份。
    text = resp.text
    for token in ("idem-his", "operation_id", "movement_id", "idempotency",
                  "payload_ref", "staging", "workspace", "db/"):
        assert token not in text, token
    # 服务窄面恰一次收到可信上下文；省略 limit → 确定性默认 100（绝不传 None）。
    assert len(harness.queries.movement_calls) == 1
    product_key, sku, ctx, limit = harness.queries.movement_calls[0]
    assert product_key == KEY and sku == _SKU_A
    assert ctx.actor == "alice"  # type: ignore[attr-defined]
    assert ctx.source is Source.WEB  # type: ignore[attr-defined]
    assert limit == m.MOVEMENTS_DEFAULT_LIMIT == 100


def test_movements_empty_history_is_empty_array() -> None:
    harness = make_harness()  # SKU B 从未发生流水
    with harness.client("alice") as c:
        resp = c.get(movements_url(sku=_SKU_B))
    assert resp.status_code == 200
    assert resp.json() == {"data": []}


def test_movements_limit_is_last_n_ascending() -> None:
    harness = make_harness()
    _seed_movement_history(harness)
    with harness.client("alice") as c:
        resp = c.get(movements_url(), params={"limit": 2})
    assert resp.status_code == 200
    rows = resp.json()["data"]
    assert [r["quantity_delta"] for r in rows] == [3, -2]  # 仍升序，只含最近 2 条
    assert harness.queries.movement_calls[-1][3] == 2
    with harness.client("alice") as c:
        resp = c.get(movements_url(), params={"limit": 1})
    assert [r["quantity_delta"] for r in resp.json()["data"]] == [-2]


def test_movements_omitted_limit_uses_bounded_default_exactly_once() -> None:
    """省略 limit 的默认主链路：恰一次调用服务且传确定性默认 100（真实服务只收
    1..500，绝不传 None）。"""
    harness = make_harness()
    _seed_movement_history(harness)
    with harness.client("alice") as c:
        resp = c.get(movements_url())
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["data"]) == 3
    assert len(harness.queries.movement_calls) == 1
    assert harness.queries.movement_calls[0][3] == 100


def test_movements_limit_upper_bound_500_accepted() -> None:
    """显式 limit=500（服务合同上限，闭区间）成功且按上限传给服务。"""
    harness = make_harness()
    _seed_movement_history(harness)
    with harness.client("alice") as c:
        resp = c.get(movements_url(), params={"limit": 500})
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["data"]) == 3  # 历史只有 3 条，limit 不扩量
    assert harness.queries.movement_calls[-1][3] == 500


def test_movements_limit_invalid_rejected_before_service() -> None:
    harness = make_harness()
    _seed_movement_history(harness)
    before = len(harness.queries.movement_calls)
    # 越界（0 / 负数 / 超过上限 500）→ 稳定 out_of_range，服务零调用。
    for raw in ("0", "-3", "501"):
        with harness.client("alice") as c:
            resp = c.get(movements_url(), params={"limit": raw})
        assert_error_json(resp, code="invalid_argument", reason="out_of_range")
        assert len(harness.queries.movement_calls) == before, raw  # 零调用
    # 非整数形状 → 请求解析期 400 invalid_argument，服务零调用。
    for raw in ("abc", "1.5", "true", "999999999999999999999999"):
        with harness.client("alice") as c:
            resp = c.get(movements_url(), params={"limit": raw})
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_argument"
        assert raw not in resp.text
        assert len(harness.queries.movement_calls) == before


def test_movements_unknown_product_sku_and_cross_product() -> None:
    harness = make_harness()
    with harness.client("alice") as c:
        resp = c.get(movements_url("no-such-product"))
    assert_error_json(resp, code="not_found", reason="product_allocation_missing")
    with harness.client("alice") as c:
        resp = c.get(movements_url(sku="CAL-9999-STD"))
    assert_error_json(resp, code="not_found", reason="sku_not_found")
    assert "CAL-9999-STD" not in resp.text
    # 跨 Product：在 p-tshirt 下读属于 p-pants 的 SKU → 稳定拒绝。
    with harness.client("alice") as c:
        resp = c.get(movements_url(sku=_SKU_C))
    assert_error_json(resp, code="invalid_argument", reason="sku_product_mismatch")
    assert _SKU_C not in resp.text
    # 非法路径 token（product_key / internal_sku）→ 404（服务零调用）。
    before = len(harness.queries.movement_calls)
    with harness.client("alice") as c:
        resp = c.get(movements_url(sku="BAD SKU"))
    details = assert_error_json(resp, code="not_found", reason="sku_not_found")
    assert details["field"] == "internal_sku"
    with harness.client("alice") as c:
        resp = c.get(movements_url("BAD KEY with spaces"))
    details = assert_error_json(resp, code="not_found", reason="product_not_found")
    assert details["field"] == "product_key"
    assert len(harness.queries.movement_calls) == before


def test_movements_service_drift_fails_closed() -> None:
    store = FakeStore()
    store.open_balance(_SKU_A, on_hand=10, revision=1)
    # 服务返回非 InventoryMovement / 跨 SKU 流水 → invalid_state。
    harness = _Harness(
        store,
        inventory_query=FakeInventoryQuery(store, force_movement_type="not-a-movement"),
    )
    with harness.client("alice") as c:
        resp = c.get(movements_url())
    assert_error_json(resp, code="invalid_state", reason="service_result_invalid")
    assert "not-a-movement" not in resp.text


def test_movements_missing_identity_is_401() -> None:
    harness = make_harness()
    with harness.client(None) as c:
        resp = c.get(movements_url())
    assert resp.status_code == 401
    assert harness.queries.movement_calls == []


# ===========================================================================
# 动作写（POST actions）：角色 / CSRF / Idempotency / 输入边界
# ===========================================================================


def test_action_success_receive_issue_stocktake_chain() -> None:
    harness = make_harness()
    with harness.client("bob") as c:
        # 入库 +5（10 → 15）
        resp = c.post(
            actions_url(), json=receive_payload(quantity=5),
            headers=harness.write_headers("bob", idem="idem-rec-1"),
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert set(data) == {"operation_id", "skus"}
    assert len(data["skus"]) == 1
    row = data["skus"][0]
    assert row["internal_sku"] == _SKU_A
    assert row["movement_type"] == "receipt"
    assert row["quantity_delta"] == 5
    assert row["resulting_balance"] == 15
    assert row["revision"] == 2
    assert row["updated_at"] == _at().isoformat()

    with harness.client("bob") as c:
        resp = c.post(
            actions_url(), json=issue_payload(quantity=2, expected_balance_revision=2),
            headers=harness.write_headers("bob", idem="idem-iss-1"),
        )
    assert resp.status_code == 200
    row = resp.json()["data"]["skus"][0]
    assert row["movement_type"] == "manual_adjustment"
    assert row["quantity_delta"] == -2
    assert row["resulting_balance"] == 13
    assert row["revision"] == 3

    with harness.client("bob") as c:
        resp = c.post(
            actions_url(), json=stocktake_payload(actual=14, expected_balance_revision=3),
            headers=harness.write_headers("bob", idem="idem-st-1"),
        )
    assert resp.status_code == 200
    row = resp.json()["data"]["skus"][0]
    assert row["movement_type"] == "stocktake_adjustment"
    assert row["quantity_delta"] == 1  # 14 - 13
    assert row["resulting_balance"] == 14
    assert row["revision"] == 4
    # 服务接收到的上下文与请求身份来自可信请求上下文（actor / source / key）。
    ctx = harness.commands.calls[0][0]
    assert ctx.actor == "bob"  # type: ignore[attr-defined]
    assert ctx.source is Source.WEB  # type: ignore[attr-defined]
    assert ctx.idempotency_key == "idem-rec-1"  # type: ignore[attr-defined]


def test_action_record_cost_success_with_and_without_reference() -> None:
    harness = make_harness()
    with harness.client("bob") as c:
        resp = c.post(
            actions_url(), json=cost_payload(amount=9900),
            headers=harness.write_headers("bob", idem="idem-cost-1"),
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["internal_sku"] == _SKU_A
    assert data["amount"] == 9900
    assert data["currency"] == "CLP"
    assert data["set_as_current"] is True
    assert data["receipt_reference"] is None
    assert data["created_at"] == _at().isoformat()
    # 带参考单号。
    with harness.client("bob") as c:
        resp = c.post(
            actions_url(), json=cost_payload(amount=999, set_as_current=False,
                                             receipt_reference="GRN-7"),
            headers=harness.write_headers("bob", idem="idem-cost-2"),
        )
    assert resp.status_code == 200
    assert resp.json()["data"]["receipt_reference"] == "GRN-7"
    # 成本记录 recorded_by = 可信 actor。
    record = harness.store.costs[0]
    assert record.recorded_by == "bob"
    # 空白参考串按无参考处理（与合同 _clean_optional_identity_token 一致）。
    with harness.client("bob") as c:
        resp = c.post(
            actions_url(), json=cost_payload(amount=888, set_as_current=False,
                                             receipt_reference=""),
            headers=harness.write_headers("bob", idem="idem-cost-3"),
        )
    assert resp.status_code == 200
    assert resp.json()["data"]["receipt_reference"] is None


def test_action_viewer_forbidden_before_any_commit() -> None:
    harness = make_harness()
    with harness.client("alice") as c:
        resp = c.post(
            actions_url(), json=receive_payload(quantity=5),
            headers=harness.write_headers("alice", idem="idem-viewer-1"),
        )
    assert_error_json(resp, code="forbidden", reason="product_write_required")
    with harness.client("alice") as c:
        resp = c.post(
            actions_url(), json=cost_payload(amount=100),
            headers=harness.write_headers("alice", idem="idem-viewer-2"),
        )
    assert_error_json(resp, code="forbidden", reason="pricing_write_required")
    assert harness.store.commit_count == 0
    assert harness.store.balances[_SKU_A].on_hand == 10


def test_action_missing_csrf_is_403_before_service() -> None:
    harness = make_harness()
    headers = harness.write_headers("bob", idem="idem-nocsrf")
    del headers[X_CSRF_TOKEN]
    with harness.client("bob") as c:
        resp = c.post(actions_url(), json=receive_payload(), headers=headers)
    assert_error_json(resp, code="forbidden", reason="csrf_missing")
    assert harness.commands.calls == []


def test_action_missing_idempotency_is_400_before_service() -> None:
    harness = make_harness()
    headers = harness.write_headers("bob", idem="idem-x")
    del headers[X_IDEMPOTENCY_KEY]
    with harness.client("bob") as c:
        resp = c.post(actions_url(), json=receive_payload(), headers=headers)
    assert_error_json(resp, code="invalid_argument",
                      reason="missing_idempotency_key")
    assert harness.commands.calls == []


def test_action_idempotent_replay_does_not_double_write() -> None:
    harness = make_harness()
    payload = receive_payload(quantity=5)
    headers = harness.write_headers("bob", idem="idem-same")
    with harness.client("bob") as c:
        first = c.post(actions_url(), json=payload, headers=headers)
    with harness.client("bob") as c:
        second = c.post(actions_url(), json=payload, headers=headers)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["data"] == second.json()["data"]
    # 恰一次 commit：revision 不重复 bump、流水不重复。
    assert harness.store.commit_count == 1
    assert harness.store.balances[_SKU_A].revision == 2


def test_action_revision_conflict_is_safe_and_same_key_replay_precedes_revision_check() -> None:
    harness = make_harness()
    original = receive_payload(quantity=5, expected_balance_revision=1)
    headers = harness.write_headers("bob", idem="idem-revision-replay")
    with harness.client("bob") as c:
        first = c.post(actions_url(), json=original, headers=headers)
    assert first.status_code == 200
    first_data = first.json()["data"]

    # A different operation advances the balance revision after the original committed.
    with harness.client("bob") as c:
        second = c.post(
            actions_url(),
            json=receive_payload(quantity=1, expected_balance_revision=2),
            headers=harness.write_headers("bob", idem="idem-revision-advance"),
        )
    assert second.status_code == 200
    assert harness.store.balances[_SKU_A].revision == 3

    # Exact idempotent replay returns the original committed result before comparing
    # expected revision with the now-current balance.
    with harness.client("bob") as c:
        replay = c.post(actions_url(), json=original, headers=headers)
    assert replay.status_code == 200
    assert replay.json()["data"] == first_data
    assert harness.store.commit_count == 2

    # Reusing that operation/key while changing only the expected revision is drift.
    with harness.client("bob") as c:
        drifted = c.post(
            actions_url(),
            json=receive_payload(quantity=5, expected_balance_revision=2),
            headers=headers,
        )
    assert_error_json(drifted, code="conflict", reason="content_drift")
    assert harness.store.balances[_SKU_A].on_hand == 16
    assert harness.store.balances[_SKU_A].revision == 3


@pytest.mark.parametrize("payload_factory", [receive_payload, issue_payload, stocktake_payload])
def test_action_requires_expected_balance_revision(payload_factory) -> None:
    harness = make_harness()
    payload = payload_factory()
    payload.pop("expected_balance_revision")
    with harness.client("bob") as c:
        response = c.post(
            actions_url(), json=payload,
            headers=harness.write_headers("bob", idem="idem-revision-required"),
        )
    assert_error_json(response, code="invalid_argument", reason="missing_field")
    assert harness.store.commit_count == 0
    assert harness.store.balances[_SKU_A].on_hand == 10


def test_revision_guarded_http_replay_survives_server_clock_advance() -> None:
    harness = make_harness()
    payload = receive_payload(quantity=5, expected_balance_revision=1)
    headers = harness.write_headers("bob", idem="idem-clock-advance")
    with harness.client("bob") as c:
        first = c.post(actions_url(), json=payload, headers=headers)
    harness.clock.seconds = 47
    with harness.client("bob") as c:
        replay = c.post(actions_url(), json=payload, headers=headers)
    assert first.status_code == 200 and replay.status_code == 200
    assert replay.json()["data"] == first.json()["data"]
    assert harness.store.commit_count == 1
    assert harness.store.balances[_SKU_A].revision == 2


def test_action_same_key_different_content_is_conflict() -> None:
    harness = make_harness()
    headers = harness.write_headers("bob", idem="idem-conflict")
    with harness.client("bob") as c:
        first = c.post(actions_url(), json=receive_payload(quantity=5), headers=headers)
    assert first.status_code == 200
    with harness.client("bob") as c:
        second = c.post(actions_url(), json=receive_payload(quantity=6), headers=headers)
    assert_error_json(second, code="conflict", reason="content_drift")
    assert harness.store.commit_count == 1


def test_action_key_reuse_across_different_operations_is_idempotency_conflict() -> None:
    harness = make_harness()
    headers = harness.write_headers("bob", idem="idem-shared")
    with harness.client("bob") as c:
        first = c.post(actions_url(), json=receive_payload(quantity=5), headers=headers)
    assert first.status_code == 200
    with harness.client("bob") as c:
        second = c.post(actions_url(), json=issue_payload(quantity=1), headers=headers)
    assert_error_json(second, code="idempotency_conflict", reason="idempotency_conflict")
    assert harness.store.commit_count == 1


def test_action_issue_beyond_balance_is_invalid_state_no_echo() -> None:
    harness = make_harness()
    with harness.client("bob") as c:
        resp = c.post(
            actions_url(), json=issue_payload(quantity=999),
            headers=harness.write_headers("bob", idem="idem-neg"),
        )
    assert_error_json(resp, code="invalid_state", reason="negative_balance")
    assert "999" not in resp.text
    assert harness.store.commit_count == 0


def test_action_receive_on_unopened_ledger_rejected() -> None:
    harness = make_harness()
    del harness.store.balances[_SKU_B]
    with harness.client("bob") as c:
        resp = c.post(
            actions_url(), json=receive_payload(sku=_SKU_B, quantity=5,
                                                expected_balance_revision=0),
            headers=harness.write_headers("bob", idem="idem-unopened"),
        )
    assert_error_json(resp, code="invalid_state", reason="prior_balance_required")


def test_action_unknown_sku_and_cross_product_sku_rejected() -> None:
    harness = make_harness()
    with harness.client("bob") as c:
        resp = c.post(
            actions_url(), json=receive_payload(sku="CAL-9999-STD", quantity=5),
            headers=harness.write_headers("bob", idem="idem-unknown"),
        )
    assert_error_json(resp, code="not_found", reason="sku_not_found")
    with harness.client("bob") as c:
        # KEY=p-tshirt 下提交属于 p-pants 的 SKU → 跨 Product 拒绝。
        resp = c.post(
            actions_url(), json=receive_payload(sku=_SKU_C, quantity=5),
            headers=harness.write_headers("bob", idem="idem-cross"),
        )
    assert_error_json(resp, code="invalid_argument", reason="sku_product_mismatch")
    assert harness.store.commit_count == 0
    assert "CAL-9999-STD" not in resp.text and _SKU_C not in resp.text


def test_action_maintenance_read_only_denied_for_all_writes() -> None:
    harness = make_harness()
    harness.store.maintenance = True
    with harness.client("bob") as c:
        resp = c.post(
            actions_url(), json=receive_payload(quantity=5),
            headers=harness.write_headers("bob", idem="idem-maint-1"),
        )
    assert_error_json(resp, code="forbidden", reason="maintenance_read_only")
    with harness.client("bob") as c:
        resp = c.post(
            actions_url(), json=cost_payload(amount=1),
            headers=harness.write_headers("bob", idem="idem-maint-2"),
        )
    assert_error_json(resp, code="forbidden", reason="maintenance_read_only")
    # 门禁按冻结 operation token 被调用。
    assert harness.store.gate_operations == [
        INVENTORY_RECEIVE_OPERATION, INVENTORY_COST_RECORD_OPERATION,
    ]
    assert harness.store.commit_count == 0
    # GET 在维护期仍只读可用。
    with harness.client("alice") as c:
        resp = c.get(workspace_url())
    assert resp.status_code == 200


def test_action_input_boundaries_rejected_before_service() -> None:
    cases: list[tuple[dict[str, Any], str]] = [
        # 数量 0 / 负数 / float / str / bool → 稳定拒绝。
        (receive_payload(quantity=0), "out_of_range"),
        (receive_payload(quantity=-3), "out_of_range"),
        (receive_payload(quantity=1.5), "invalid_type"),
        (receive_payload(quantity="5"), "invalid_type"),
        (receive_payload(quantity=True), "invalid_type"),
        (receive_payload(quantity=_INT_MAX + 1), "out_of_range"),
        # 盘点实盘数：负数拒绝，0 允许（单独成功用例）。
        (stocktake_payload(actual=-1), "out_of_range"),
        # 成本金额：0 / 负数 / float / str / bool。
        (cost_payload(amount=0), "out_of_range"),
        (cost_payload(amount=-5), "out_of_range"),
        (cost_payload(amount=9.5), "invalid_type"),
        (cost_payload(amount="100"), "invalid_type"),
        (cost_payload(amount=True), "invalid_type"),
        # currency 白名单（大小写严格）。
        (cost_payload(currency="USD"), "invalid_currency"),
        (cost_payload(currency="clp"), "invalid_currency"),
        # set_as_current 只接受 bool。
        (cost_payload(set_as_current=1), "invalid_type"),
        (cost_payload(set_as_current="yes"), "invalid_type"),
        # token 形状 / 参考串：非法形状由 DTO 以稳定 reason 拒绝。
        (receive_payload(sku="BAD SKU"), "invalid_token"),
        (cost_payload(receipt_reference="bad ref"), "whitespace"),
        # 缺失 / 额外 / 未知动作。
        ({**receive_payload(), "operation": "x"}, "extra_field"),
        ({"action": "deliver", "internal_sku": _SKU_A, "quantity": 1,
          "reason": "x"}, "unknown_action"),
    ]
    for index, (payload, reason) in enumerate(cases):
        harness = make_harness()
        with harness.client("bob") as c:
            resp = c.post(
                actions_url(), json=payload,
                headers=harness.write_headers("bob", idem=f"idem-bad-{index}"),
            )
        details = assert_error_json(resp, code="invalid_argument", reason=reason)
        assert harness.commands.calls == [], payload
        assert harness.store.commit_count == 0
        assert isinstance(details, dict)
    # 缺失必填字段（每种动作一个代表性缺失）；空白 reason 由 DTO 以 empty 拒绝。
    missing_cases = [
        ({"action": "receive", "internal_sku": _SKU_A, "quantity": 5,
          "expected_balance_revision": 1},
         "reason", "missing_field"),
        ({"action": "stocktake", "internal_sku": _SKU_A, "reason": "x",
          "expected_balance_revision": 1},
         "actual_quantity", "missing_field"),
        ({"action": "receive", "internal_sku": _SKU_A, "quantity": 5,
          "expected_balance_revision": 1, "reason": "   "},
         None, "empty"),
    ]
    for index, (payload, expected_field, expected_reason) in enumerate(missing_cases):
        harness = make_harness()
        with harness.client("bob") as c:
            resp = c.post(
                actions_url(), json=payload,
                headers=harness.write_headers("bob", idem=f"idem-miss-{index}"),
            )
        details = assert_error_json(resp, code="invalid_argument",
                                    reason=expected_reason)
        if expected_field is not None:
            assert details["field"] == expected_field
        assert harness.commands.calls == [], payload


def test_action_stocktake_zero_actual_is_allowed() -> None:
    harness = make_harness()
    harness.store.set_rows(_SKU_A, [])
    with harness.client("bob") as c:
        resp = c.post(
            actions_url(), json=stocktake_payload(actual=0),
            headers=harness.write_headers("bob", idem="idem-stockzero"),
        )
    assert resp.status_code == 200
    row = resp.json()["data"]["skus"][0]
    assert row["resulting_balance"] == 0
    assert row["quantity_delta"] == -10


def test_action_success_payload_never_leaks_key_or_actor() -> None:
    harness = make_harness()
    idem = "idem-secret-value-0001"
    with harness.client("bob") as c:
        resp = c.post(
            actions_url(), json=receive_payload(quantity=5),
            headers=harness.write_headers("bob", idem=idem),
        )
    assert resp.status_code == 200
    text = resp.text
    assert idem not in text
    assert "actor" not in text
    assert "idempotency" not in text
    assert "operation_id" in text  # 派生 operation_id 本身是安全业务键


def test_action_service_bad_return_fails_closed() -> None:
    """服务返回类型非预期 → 稳定 invalid_state（不投影错误数据、不回显）。"""

    class BadCommands(FakeInventoryCommands):
        def receive(self, context, product_key, request):
            self.calls.append((context, product_key, request))
            return {"not": "a result"}  # 类型漂移

    store = FakeStore()
    store.open_balance(_SKU_A, on_hand=10, revision=1)
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(USERS)),
        csrf_secret=SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
    )
    app.include_router(
        create_inventory_router(
            inventory_query=FakeInventoryQuery(store),
            inventory_commands=BadCommands(store, FakeMaintenanceGate(store)),
            allocation_query=FakeAllocationQuery(store),
            allocation_commands=FakeAllocationCommands(store, FakeMaintenanceGate(store)),
            product_workspace_query=FakeMediaWorkspaceQuery(store),
            clock=FakeClock(),
        )
    )
    harness = _Harness(FakeStore())
    with TestClient(app, headers={X_AUTHENTICATED_USER: "bob"}) as c:
        resp = c.post(
            actions_url(), json=receive_payload(quantity=5),
            headers=harness.write_headers("bob", idem="idem-bad-ret"),
        )
    assert_error_json(resp, code="invalid_state", reason="service_result_invalid")
    assert "not-a-result" not in resp.text


# ===========================================================================
# 重分配（POST reallocations）：create 成功 / BLOCKED / UNKNOWN / 输入边界
# ===========================================================================


def test_realloc_create_success_returns_draft_plan() -> None:
    harness = make_harness()  # A: 库存 10；ml-1=3, ml-2=2
    with harness.client("bob") as c:
        resp = c.post(
            reallocations_url(),
            json=realloc_payload(targets=[
                {"channel_account_key": "ml-1", "quantity": 1},   # delta -2
                {"channel_account_key": "ml-2", "quantity": 4},   # delta +2
            ]),
            headers=harness.write_headers("bob", idem="idem-realloc-1"),
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["status"] == "draft"
    assert data["internal_sku"] == _SKU_A
    assert data["step_index"] == 0
    # 计划步骤按合同归一为先减后增。
    assert [s["quantity_delta"] for s in data["steps"]] == [-2, 2]
    assert [s["channel_account_key"] for s in data["steps"]] == ["ml-1", "ml-2"]
    assert data["plan_id"].startswith("inventory.realloc-plan-")
    # 占用写门禁经 operation token inventory.write。
    assert ALLOCATION_WRITE_OPERATION in harness.store.gate_operations
    # 服务收到的请求身份来自可信上下文。
    ctx = harness.alloc_commands.calls[0][0]
    assert ctx.actor == "bob"  # type: ignore[attr-defined]
    assert ctx.idempotency_key == "idem-realloc-1"  # type: ignore[attr-defined]
    request = harness.alloc_commands.calls[0][2]
    assert request.actor_id == "bob"
    assert request.idempotency_key == "idem-realloc-1"
    assert request.plan_id == data["plan_id"]
    assert request.operation_id.startswith("inventory.realloc-operation-")


def test_realloc_create_capacity_blocked_returns_structured_result() -> None:
    harness = make_harness()
    # A：库存 10，但 ml-1 已确认占用 12 → BLOCKED；重分配只能降 1（仍超额）。
    harness.store.balances[_SKU_A] = InventoryBalance(
        internal_sku=_SKU_A, on_hand=10, revision=2, updated_at=_at(2)
    )
    harness.store.set_rows(
        _SKU_A,
        [ChannelAllocation(
            internal_sku=_SKU_A, channel_account_key="ml-1",
            confirmed_quantity=12, unknown_exposure_quantity=0,
        )],
    )
    with harness.client("bob") as c:
        resp = c.post(
            reallocations_url(),
            json=realloc_payload(targets=[
                {"channel_account_key": "ml-1", "quantity": 11},  # delta -1
            ]),
            headers=harness.write_headers("bob", idem="idem-realloc-blocked"),
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["status"] == "blocked"
    assert data["internal_sku"] == _SKU_A
    assert data["on_hand"] == 10
    assert data["confirmed_allocated"] == 12
    assert data["shortage"] == 2
    assert data["required_additional"] == 1
    assert data["projected_total"] == 11
    assert data["requested_net_delta"] == -1
    assert data["repair_options"] == [
        AllocationRepairOption.INCREASE_ON_HAND.value,
        AllocationRepairOption.REDUCE_TARGET.value,
        AllocationRepairOption.CANCEL_PLAN.value,
    ]
    # BLOCKED 结果不落计划（非异常路径）。
    assert harness.store.plans == {}


def test_realloc_create_unknown_replay_status_is_passthrough_not_success() -> None:
    store = FakeStore()
    store.open_balance(_SKU_A, on_hand=10, revision=1)
    store.set_rows(
        _SKU_A,
        [ChannelAllocation(
            internal_sku=_SKU_A, channel_account_key="ml-1",
            confirmed_quantity=3, unknown_exposure_quantity=2,
        )],
    )
    commands = FakeAllocationCommands(
        store, FakeMaintenanceGate(store),
        status_override=ReallocationStatus.UNKNOWN,
    )
    harness = _Harness(store, allocation_commands=commands)
    with harness.client("bob") as c:
        resp = c.post(
            reallocations_url(),
            json=realloc_payload(targets=[
                {"channel_account_key": "ml-1", "quantity": 1},  # delta -2
            ]),
            headers=harness.write_headers("bob", idem="idem-realloc-unknown"),
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["status"] == "unknown"  # 稳定 token 如实展示，不伪装成功
    assert data["internal_sku"] == _SKU_A


def test_realloc_viewer_forbidden_and_unknown_channel_rejected() -> None:
    # Viewer：读取可进行但创建在服务侧因缺 product.write 拒绝（零落库）。
    harness = make_harness()
    with harness.client("alice") as c:
        resp = c.post(
            reallocations_url(), json=realloc_payload(),
            headers=harness.write_headers("alice", idem="idem-viewer-realloc"),
        )
    assert_error_json(resp, code="forbidden", reason="product_write_required")
    assert harness.store.plans == {}
    assert len(harness.alloc_commands.calls) == 1  # 创建在服务侧被拒
    # 未知渠道目标（无当前占用行）→ 稳定 invalid_argument，创建零调用。
    harness = make_harness()
    with harness.client("bob") as c:
        resp = c.post(
            reallocations_url(),
            json=realloc_payload(targets=[
                {"channel_account_key": "ml-9", "quantity": 1},
            ]),
            headers=harness.write_headers("bob", idem="idem-bad-channel"),
        )
    assert_error_json(resp, code="invalid_argument", reason="unknown_channel")
    assert harness.alloc_commands.calls == []
    # 目标与当前一致（无变化）→ 稳定拒绝，创建零调用。
    harness = make_harness()
    with harness.client("bob") as c:
        resp = c.post(
            reallocations_url(),
            json=realloc_payload(targets=[
                {"channel_account_key": "ml-1", "quantity": 3},
                {"channel_account_key": "ml-2", "quantity": 2},
            ]),
            headers=harness.write_headers("bob", idem="idem-nochange"),
        )
    assert_error_json(resp, code="invalid_argument", reason="no_reallocation_change")
    assert harness.alloc_commands.calls == []


def test_realloc_input_boundaries_rejected_before_service() -> None:
    harness = make_harness()
    bad_bodies: list[dict[str, Any]] = [
        {"action": "create", "internal_sku": _SKU_A, "reason": "x",
         "targets": [{"channel_account_key": "ml-1", "quantity": -1}]},
        {"action": "create", "internal_sku": _SKU_A, "reason": "x",
         "targets": [{"channel_account_key": "ml-1", "quantity": 1.5}]},
        {"action": "create", "internal_sku": _SKU_A, "reason": "x",
         "targets": [{"channel_account_key": "ml-1", "quantity": "3"}]},
        {"action": "create", "internal_sku": _SKU_A, "reason": "x",
         "targets": [{"channel_account_key": "ml-1", "quantity": True}]},
        {"action": "create", "internal_sku": _SKU_A, "reason": "x",
         "targets": [{"channel_account_key": "bad key", "quantity": 1}]},
        {"action": "create", "internal_sku": _SKU_A, "reason": "x",
         "targets": []},
        {"action": "create", "internal_sku": _SKU_A, "reason": "x",
         "targets": [{"channel_account_key": "ml-1", "quantity": 1,
                      "extra": 1}]},
        {"action": "approve", "internal_sku": _SKU_A, "reason": "x",
         "targets": [{"channel_account_key": "ml-1", "quantity": 1}]},
        realloc_payload(targets=[{"channel_account_key": "ml-1",
                                  "quantity": _INT_MAX + 1}]),
    ]
    for index, body in enumerate(bad_bodies):
        with harness.client("bob") as c:
            resp = c.post(
                reallocations_url(), json=body,
                headers=harness.write_headers("bob", idem=f"idem-rb-{index}"),
            )
        assert resp.status_code == 400, body
        err = resp.json()["error"]
        assert err["code"] == "invalid_argument", body
        assert err["details"]["reason"] in (
            "out_of_range", "invalid_type", "invalid_token", "extra_field",
            "missing_field", "unknown_action", "request_invalid",
        ), body
        assert harness.alloc_commands.calls == [], body


def test_realloc_maintenance_read_only_denied() -> None:
    harness = make_harness()
    harness.store.maintenance = True
    with harness.client("bob") as c:
        resp = c.post(
            reallocations_url(), json=realloc_payload(),
            headers=harness.write_headers("bob", idem="idem-realloc-maint"),
        )
    assert_error_json(resp, code="forbidden", reason="maintenance_read_only")
    assert ALLOCATION_WRITE_OPERATION in harness.store.gate_operations
    assert harness.store.plans == {}


def test_realloc_same_key_replay_returns_same_plan_no_duplicate() -> None:
    harness = make_harness()
    body = realloc_payload()
    headers = harness.write_headers("bob", idem="idem-replay-plan")
    with harness.client("bob") as c:
        first = c.post(reallocations_url(), json=body, headers=headers)
    with harness.client("bob") as c:
        second = c.post(reallocations_url(), json=body, headers=headers)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["data"] == second.json()["data"]
    assert harness.store.plans  # 恰一次落库（重放返回既有计划）。
    assert harness.alloc_commands.plans_seen == [first.json()["data"]["plan_id"]]


# ===========================================================================
# 敏感/泄漏卫生
# ===========================================================================


def test_error_responses_never_echo_payload_or_dynamic_values() -> None:
    # 成功响应不回显幂等键（幂等键只用于确定性派生，永不输出）。
    harness = make_harness()
    with harness.client("bob") as c:
        resp = c.post(
            actions_url(), json=receive_payload(quantity=777),
            headers=harness.write_headers("bob", idem="idem-leak-check"),
        )
    assert resp.status_code == 200, resp.text
    assert "idem-leak-check" not in resp.text
    # 校验错误正文不回显非法原值与密钥。
    with harness.client("bob") as c:
        resp = c.post(
            actions_url(), json=receive_payload(quantity=-42),
            headers=harness.write_headers("bob", idem="idem-neg-leak"),
        )
    err = resp.json()["error"]
    assert err["code"] == "invalid_argument"
    assert "42" not in resp.text
    assert "idem-neg-leak" not in resp.text
    # 服务错误透传正文不回显数量（库存不足的负库存错误）。
    with harness.client("bob") as c:
        resp = c.post(
            actions_url(), json=issue_payload(quantity=31337, expected_balance_revision=2),
            headers=harness.write_headers("bob", idem="idem-neg-leak2"),
        )
    assert_error_json(resp, code="invalid_state", reason="negative_balance")
    assert "31337" not in resp.text


def test_success_responses_contain_no_sensitive_fields() -> None:
    harness = make_harness()
    with harness.client("bob") as c:
        resp = c.post(
            actions_url(), json=cost_payload(amount=7777),
            headers=harness.write_headers("bob", idem="idem-sensitive"),
        )
    assert resp.status_code == 200
    text = resp.text
    for marker in ("idem-sensitive", "cost_record_id", "recorded_by", "actor"):
        assert marker not in text, marker
    with harness.client("bob") as c:
        resp = c.post(
            reallocations_url(), json=realloc_payload(),
            headers=harness.write_headers("bob", idem="idem-sensitive-2"),
        )
    assert resp.status_code == 200
    for marker in ("idem-sensitive-2", "operation_id", "actor"):
        assert marker not in resp.text, marker
    # workspace 成功响应亦不含内部身份/幂等标记。
    with harness.client("alice") as c:
        resp = c.get(workspace_url())
    for marker in ("cost_record_id", "idempotency", "operation_id", "movement_id"):
        assert marker not in resp.text, marker
    # movements 成功响应字段白名单已在 test_movements_success 逐行核验。
    with harness.client("alice") as c:
        resp = c.get(movements_url())
    assert resp.status_code == 200


def test_workspace_preserves_archived_inventory_and_projects_status():
    store = FakeStore()
    store.open_balance(_SKU_A, on_hand=30, revision=1)
    store.open_balance(_SKU_B, on_hand=4, revision=1)
    store.media_views[KEY] = make_media_view(variants=(
        MediaWorkspaceVariantView(variant_id="v-a", variant_key="A",
            status="archived", internal_sku=_SKU_A, dimensions={"size": "M"}),
        MediaWorkspaceVariantView(variant_id="v-b", variant_key="B",
            status="active", internal_sku=_SKU_B, dimensions={"size": "L"}),
    ))
    harness = _Harness(store)
    with harness.client("alice") as client:
        response = client.get(workspace_url())
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["variant_count"] == 2
    assert data["active_variant_count"] == 1
    assert [(row["status"], row["balance"]["on_hand"]) for row in data["skus"]] == [
        ("archived", 30), ("active", 4)]
