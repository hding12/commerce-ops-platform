"""S5-01C 库存/采购成本 Query/Command Service 测试（fake Ports，无 IO/fuzz）。

覆盖（代表性正反例；不做 IO/万级随机输入）：

- Query Service：Viewer 只读调用、按 Registry 分配顺序返回同序视图（余额缓存 /
  成本当前参考 / 追加式成本历史）、缺余额（未开户）= 0 库存语义与缺成本 = None
  语义、无 SKU 分配 Product 的稳定 NotFound、依赖返回类型/SKU 归属漂移 fail-closed
  （registry/ledger/costs）。
- Command Service 授权与门禁：入库/出库/盘点/重分类要求 ``product.write``、成本
  录入要求 ``pricing.write``（能力分离）；维护只读门禁在**任何 Repository IO 前**
  拒绝全部命令；门禁按命令携带固定 operation token。
- 调用者身份边界（防伪造）：请求 ``actor_id`` ≠ ``context.actor`` 拒绝；幂等键只
  取自 ``context.idempotency_key``（上下文缺失/请求不一致拒绝）；``recorded_by``
  必须等于 ``context.actor``；错误不回显输入值。
- 方向与专用路径：入库只允许正 ``RECEIPT`` 行；出库只允许负 ``MANUAL_ADJUSTMENT``
  行；盘点只走 ``StocktakeRequest`` → ``commit_stocktake``；重分类只走成对
  ``SkuReclassifyRequest`` → ``commit_reclassify``。
- SKU 归属：未知 / 跨 Product SKU 在 Repository 写前拒绝（批量、盘点、重分类、
  成本均覆盖）；同 Product 多 SKU 一批成功。
- 恰一次 Repository 原子提交并原样返回（含幂等重放结果、Repository 稳定错误
  透传）；成本追加幂等与显式逐 SKU 展开（不隐式继承）。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib
import itertools
import sys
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
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.inventory.contracts import (
    InventoryAdjustmentLine,
    InventoryAdjustmentRequest,
    InventoryAdjustmentResult,
    InventoryBalance,
    InventoryLedgerRepository,
    InventoryMovement,
    MovementType,
    PurchaseCostRecord,
    PurchaseCostRepository,
    SkuReclassifyRequest,
    SkuReclassifyResult,
    StocktakeLine,
    StocktakeRequest,
    StocktakeResult,
    validate_balance_transition,
)
from commerce_ops.application.inventory.service import (
    INVENTORY_COST_RECORD_OPERATION,
    INVENTORY_ISSUE_OPERATION,
    INVENTORY_RECEIVE_OPERATION,
    INVENTORY_RECLASSIFY_OPERATION,
    INVENTORY_STOCKTAKE_OPERATION,
    InventoryCommandService,
    InventoryQueryService,
)
from commerce_ops.application.product.sku import (
    SkuAllocationResult,
    SkuAssignment,
    SkuGenerationBasis,
    SkuRegistryPort,
    build_internal_sku,
)

_SKU_A = "CAL-0001-STD"      # p-tshirt 默认单品
_SKU_B = "CAL-0001-ROJ"      # p-tshirt 红色变体（与 _SKU_A 同一 product_number）
_SKU_C = "CAL-0002-STD"      # p-pants（另一个 Product）
_PRODUCT_A = "p-tshirt"
_PRODUCT_B = "p-pants"

_IDS = itertools.count(1)


def _next_token(prefix: str) -> str:
    return f"{prefix}-{next(_IDS):04d}"


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


# --------------------------------------------------------------------------
# ExecutionContext / 请求 fixture 助手
# --------------------------------------------------------------------------


def _context(
    actor: str = "alice",
    *,
    capabilities: object | None = None,
    idempotency_key: str | None = "idem-0001",
    source: Source = Source.WEB,
) -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=source,
        capabilities=capabilities,
        idempotency_key=idempotency_key,
    )


def _viewer(actor: str = "alice", **kw: object) -> ExecutionContext:
    return _context(actor, capabilities=capabilities_for_role(Role.VIEWER), **kw)


def _editor(actor: str = "alice", **kw: object) -> ExecutionContext:
    return _context(actor, capabilities=capabilities_for_role(Role.EDITOR), **kw)


def _inventory_only(actor: str = "alice", **kw: object) -> ExecutionContext:
    """只有 product.write（无 pricing.write/read）：库存写可、成本写不可。"""
    return _context(actor, capabilities=frozenset({Capability.PRODUCT_WRITE}), **kw)


def _pricing_only(actor: str = "alice", **kw: object) -> ExecutionContext:
    """只有 pricing.write（无 product.write/read）：成本写可、库存写不可。"""
    return _context(actor, capabilities=frozenset({Capability.PRICING_WRITE}), **kw)


def _adjustment_request(
    *,
    lines: tuple[InventoryAdjustmentLine, ...],
    actor_id: str = "alice",
    idempotency_key: str | None = None,
    operation_id: str | None = None,
    reason: str = "库存操作",
    occurred_at: dt.datetime | None = None,
) -> InventoryAdjustmentRequest:
    return InventoryAdjustmentRequest(
        operation_id=operation_id or _next_token("op"),
        actor_id=actor_id,
        reason=reason,
        idempotency_key=idempotency_key or _next_token("idem"),
        occurred_at=_at(0) if occurred_at is None else occurred_at,
        lines=lines,
    )


def _stocktake_request(
    *,
    lines: tuple[StocktakeLine, ...],
    actor_id: str = "alice",
    idempotency_key: str | None = None,
    operation_id: str | None = None,
    reason: str = "盘点",
    occurred_at: dt.datetime | None = None,
) -> StocktakeRequest:
    return StocktakeRequest(
        operation_id=operation_id or _next_token("op"),
        actor_id=actor_id,
        reason=reason,
        idempotency_key=idempotency_key or _next_token("idem"),
        occurred_at=_at(0) if occurred_at is None else occurred_at,
        lines=lines,
    )


def _reclassify_request(
    *,
    source: str,
    destination: str,
    quantity: int,
    actor_id: str = "alice",
    idempotency_key: str | None = None,
    operation_id: str | None = None,
    reason: str = "重分类",
    occurred_at: dt.datetime | None = None,
    expected_source_balance_revision: int | None = None,
    expected_destination_balance_revision: int | None = None,
) -> SkuReclassifyRequest:
    return SkuReclassifyRequest(
        operation_id=operation_id or _next_token("op"),
        actor_id=actor_id,
        reason=reason,
        idempotency_key=idempotency_key or _next_token("idem"),
        occurred_at=_at(0) if occurred_at is None else occurred_at,
        source_internal_sku=source,
        destination_internal_sku=destination,
        quantity=quantity,
        expected_source_balance_revision=expected_source_balance_revision,
        expected_destination_balance_revision=expected_destination_balance_revision,
    )


def _cost_record(
    *,
    sku: str,
    record_id: str | None = None,
    amount: int = 1500,
    recorded_by: str = "alice",
    set_as_current: bool = True,
    created_at: dt.datetime | None = None,
    reason: str = "采购成本录入",
) -> PurchaseCostRecord:
    at = _at(0) if created_at is None else created_at
    return PurchaseCostRecord(
        cost_record_id=record_id or _next_token("cost"),
        internal_sku=sku,
        amount=amount,
        currency="CLP",
        effective_at=at,
        recorded_by=recorded_by,
        reason=reason,
        created_at=at,
        set_as_current=set_as_current,
    )


def _default_basis() -> SkuGenerationBasis:
    return SkuGenerationBasis(style_key="default")


def _color_basis() -> SkuGenerationBasis:
    return SkuGenerationBasis(style_key="default", color="Rojo claro", color_code="ROJ")


def _assignment(
    *,
    product_key: str,
    product_id: str,
    variant_key: str,
    category_code: str = "CAL",
    product_number: int = 1,
    basis: SkuGenerationBasis | None = None,
    assigned_at: dt.datetime | None = None,
) -> SkuAssignment:
    basis = _default_basis() if basis is None else basis
    at = _at(0) if assigned_at is None else assigned_at
    return SkuAssignment(
        internal_sku=build_internal_sku(category_code, product_number, basis),
        product_id=product_id,
        product_key=product_key,
        product_type_key="tshirt",
        variant_id=f"variant-{variant_key}",
        variant_key=variant_key,
        category_code=category_code,
        product_number=product_number,
        basis=basis,
        product_legacy_key=False,
        variant_legacy_key=False,
        assigned_at=at,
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


# --------------------------------------------------------------------------
# fake Ports（无 IO；语义与 S5-01A Repository 约定一致）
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
    """内存 InventoryLedgerRepository：余额/流水 + 三类原子提交（含幂等重放）。

    提交语义与 S5-01A 约定一致：提交前逐行以当前余额为前项调用
    ``validate_balance_transition``（失败零变化）；同 ``operation_id`` 重放返回既有
    结果（同内容幂等；同 operation 不同内容 → ``ConflictError``；幂等键被不同
    operation 占用 → ``IdempotencyConflictError``）。
    """

    def __init__(self) -> None:
        self._balances: dict[str, InventoryBalance] = {}
        self._per_sku: dict[str, list[InventoryMovement]] = {}
        self._ordered: list[InventoryMovement] = []
        self._committed: dict[str, tuple[str, object, object]] = {}
        self.calls: list[tuple[str, object]] = []
        self.returned: object | None = None
        self._ids = itertools.count(1)

    def reset_calls(self) -> None:
        """测试内省：清空调用记录（数据铺底后、断言前使用）。"""
        self.calls.clear()
        self.returned = None

    # ------------------------------------------------ 读取

    def get_balance(self, internal_sku: str) -> InventoryBalance | None:
        return self._balances.get(internal_sku)

    def get_balances(self, internal_skus: object) -> list[InventoryBalance | None]:
        items = list(internal_skus)  # type: ignore[arg-type]
        if not items:
            raise InvalidArgumentError("internal_skus must not be empty",
                                       details={"field": "internal_skus", "reason": "empty"})
        if len(set(items)) != len(items):
            raise InvalidArgumentError("internal_skus must not repeat",
                                       details={"field": "internal_skus", "reason": "duplicate"})
        return [self._balances.get(sku) for sku in items]

    def on_hand(self, internal_sku: str) -> int | None:
        """测试内省：当前账存数量（未开户为 None）。"""
        balance = self._balances.get(internal_sku)
        return None if balance is None else balance.on_hand

    def list_movements(self, internal_sku: str, *, limit: int | None = None) -> tuple[InventoryMovement, ...]:
        log = self._per_sku.get(internal_sku, [])
        if limit is not None:
            log = log[-limit:]
        return tuple(log)

    def list_movements_by_operation(self, operation_id: str) -> tuple[InventoryMovement, ...]:
        return tuple(m for m in self._ordered if m.operation_id == operation_id)

    def list_movements_by_idempotency_key(self, idempotency_key: str) -> tuple[InventoryMovement, ...]:
        return tuple(m for m in self._ordered if m.idempotency_key == idempotency_key)

    # ------------------------------------------------ 提交

    def commit_adjustment(self, request: InventoryAdjustmentRequest) -> InventoryAdjustmentResult:
        self.calls.append(("commit_adjustment", request))
        signature = tuple(
            (line.internal_sku, line.movement_type.value, line.quantity_delta,
             line.reference_type, line.reference_id)
            for line in request.lines
        )
        replay = self._replay_or_conflict(request, signature)
        if replay is not None:
            return replay  # type: ignore[return-value]
        movements: list[InventoryMovement] = []
        balances: list[InventoryBalance] = []
        for line in request.lines:
            prior = self._balances.get(line.internal_sku)
            prior_on_hand = prior.on_hand if prior is not None else None
            resulting = (line.quantity_delta if prior_on_hand is None
                         else prior_on_hand + line.quantity_delta)
            validate_balance_transition(line.movement_type, prior_on_hand,
                                        line.quantity_delta, resulting)
            movements.append(
                self._movement(request, sku=line.internal_sku,
                               movement_type=line.movement_type,
                               quantity_delta=line.quantity_delta,
                               resulting_balance=resulting,
                               reference_type=line.reference_type,
                               reference_id=line.reference_id)
            )
            balances.append(self._next_balance(request, line.internal_sku, resulting))
        result = InventoryAdjustmentResult(request, movements, balances)
        self._store(request, signature, result, movements, balances)
        return result

    def commit_stocktake(self, request: StocktakeRequest) -> StocktakeResult:
        self.calls.append(("commit_stocktake", request))
        signature = tuple((line.internal_sku, line.counted_on_hand) for line in request.lines)
        replay = self._replay_or_conflict(request, signature)
        if replay is not None:
            return replay  # type: ignore[return-value]
        movements: list[InventoryMovement] = []
        balances: list[InventoryBalance] = []
        for line in request.lines:
            prior = self._balances.get(line.internal_sku)
            if prior is None:
                raise InvalidStateError(
                    "a balance transition requires an existing balance",
                    details={"field": "prior_on_hand", "reason": "prior_balance_required"},
                )
            delta = line.counted_on_hand - prior.on_hand
            validate_balance_transition(MovementType.STOCKTAKE_ADJUSTMENT,
                                        prior.on_hand, delta, line.counted_on_hand)
            movements.append(
                self._movement(request, sku=line.internal_sku,
                               movement_type=MovementType.STOCKTAKE_ADJUSTMENT,
                               quantity_delta=delta,
                               resulting_balance=line.counted_on_hand)
            )
            balances.append(self._next_balance(request, line.internal_sku,
                                               line.counted_on_hand))
        result = StocktakeResult(request, movements, balances)
        self._store(request, signature, result, movements, balances)
        return result

    def commit_reclassify(self, request: SkuReclassifyRequest) -> SkuReclassifyResult:
        self.calls.append(("commit_reclassify", request))
        signature = (request.source_internal_sku, request.destination_internal_sku,
                     request.quantity)
        replay = self._replay_or_conflict(request, signature)
        if replay is not None:
            return replay  # type: ignore[return-value]
        quantity = request.quantity
        source_prior = self._balances.get(request.source_internal_sku)
        dest_prior = self._balances.get(request.destination_internal_sku)
        if source_prior is None or dest_prior is None:
            raise InvalidStateError(
                "a balance transition requires an existing balance",
                details={"field": "prior_on_hand", "reason": "prior_balance_required"},
            )
        out_resulting = source_prior.on_hand - quantity
        in_resulting = dest_prior.on_hand + quantity
        validate_balance_transition(MovementType.SKU_RECLASSIFY_OUT,
                                    source_prior.on_hand, -quantity, out_resulting)
        validate_balance_transition(MovementType.SKU_RECLASSIFY_IN,
                                    dest_prior.on_hand, quantity, in_resulting)
        out_movement = self._movement(request, sku=request.source_internal_sku,
                                      movement_type=MovementType.SKU_RECLASSIFY_OUT,
                                      quantity_delta=-quantity,
                                      resulting_balance=out_resulting)
        in_movement = self._movement(request, sku=request.destination_internal_sku,
                                     movement_type=MovementType.SKU_RECLASSIFY_IN,
                                     quantity_delta=quantity,
                                     resulting_balance=in_resulting)
        balances = (
            self._next_balance(request, request.source_internal_sku, out_resulting),
            self._next_balance(request, request.destination_internal_sku, in_resulting),
        )
        result = SkuReclassifyResult(request, out_movement, in_movement, balances)
        self._store(request, signature, result, [out_movement, in_movement], balances)
        return result

    def commit_reclassify_batch(
        self, requests: tuple[SkuReclassifyRequest, ...]
    ) -> tuple[SkuReclassifyResult, ...]:
        start = len(self.calls)
        results = tuple(self.commit_reclassify(request) for request in requests)
        del self.calls[start:]
        self.calls.append(("commit_reclassify_batch", requests))
        return results

    # ------------------------------------------------ 内部

    def _movement(self, request: object, *, sku: str, movement_type: MovementType,
                  quantity_delta: int, resulting_balance: int,
                  reference_type: str | None = None,
                  reference_id: str | None = None) -> InventoryMovement:
        req = request  # type: ignore[attr-defined]
        return InventoryMovement(
            movement_id=f"mv-{next(self._ids):06d}",
            operation_id=req.operation_id,
            internal_sku=sku,
            movement_type=movement_type,
            quantity_delta=quantity_delta,
            resulting_balance=resulting_balance,
            reason=req.reason,
            actor_id=req.actor_id,
            idempotency_key=req.idempotency_key,
            occurred_at=req.occurred_at,
            reference_type=reference_type,
            reference_id=reference_id,
        )

    def _next_balance(self, request: object, sku: str, on_hand: int) -> InventoryBalance:
        req = request  # type: ignore[attr-defined]
        prior = self._balances.get(sku)
        revision = (prior.revision + 1) if prior is not None else 1
        return InventoryBalance(internal_sku=sku, on_hand=on_hand,
                                revision=revision, updated_at=req.occurred_at)

    def _replay_or_conflict(self, request: object, signature: object) -> object | None:
        req = request  # type: ignore[attr-defined]
        entry = self._committed.get(req.operation_id)
        if entry is None:
            return None
        idem, stored_signature, result = entry
        if idem != req.idempotency_key:
            raise IdempotencyConflictError(
                "the idempotency key is already used by a different operation",
                details={"field": "idempotency_key", "reason": "idempotency_conflict"},
            )
        if stored_signature != signature:
            raise ConflictError(
                "the operation is already committed with different content",
                details={"field": "operation_id", "reason": "operation_conflict"},
            )
        return result

    def _store(self, request: object, signature: object, result: object,
               movements: list[InventoryMovement],
               balances: list[InventoryBalance] | tuple[InventoryBalance, ...]) -> None:
        req = request  # type: ignore[attr-defined]
        self._committed[req.operation_id] = (req.idempotency_key, signature, result)
        for movement, balance in zip(movements, balances):
            self._per_sku.setdefault(movement.internal_sku, []).append(movement)
            self._ordered.append(movement)
            self._balances[movement.internal_sku] = balance
        self.returned = result


class FakeCosts:
    """内存 PurchaseCostRepository：纯追加 + 确定性 current/list。"""

    def __init__(self) -> None:
        self._rows: list[PurchaseCostRecord] = []
        self._by_id: dict[str, PurchaseCostRecord] = {}
        self.calls: list[tuple[str, object]] = []

    def reset_calls(self) -> None:
        """测试内省：清空调用记录（数据铺底后、断言前使用）。"""
        self.calls.clear()

    def append(self, record: PurchaseCostRecord) -> PurchaseCostRecord:
        self.calls.append(("append", record))
        existing = self._by_id.get(record.cost_record_id)
        if existing is not None:
            if existing != record:
                raise ConflictError(
                    "a cost record with the same id already exists with different content",
                    details={"field": "cost_record_id", "reason": "record_conflict"},
                )
            return existing
        self._rows.append(record)
        self._by_id[record.cost_record_id] = record
        return record

    def current(self, internal_sku: str) -> PurchaseCostRecord | None:
        marked = [r for r in self._rows
                  if r.internal_sku == internal_sku and r.set_as_current]
        if not marked:
            return None
        return max(marked, key=lambda r: (r.created_at, r.cost_record_id))

    def list(self, internal_sku: str, *, limit: int | None = None) -> tuple[PurchaseCostRecord, ...]:
        rows = sorted(
            (r for r in self._rows if r.internal_sku == internal_sku),
            key=lambda r: (r.created_at, r.cost_record_id),
            reverse=True,
        )
        return tuple(rows[:limit]) if limit is not None else tuple(rows)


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
# world fixture：默认 Product A（两 SKU）/ Product B（一 SKU）+ services
# --------------------------------------------------------------------------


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
    ledger = FakeLedger()
    costs = FakeCosts()
    gate = FakeGate()
    query = InventoryQueryService(skus=registry, ledger=ledger, costs=costs)
    commands = InventoryCommandService(
        ledger=ledger, costs=costs, skus=registry, maintenance_gate=gate)
    return SimpleNamespace(
        registry=registry, ledger=ledger, costs=costs, gate=gate,
        query=query, commands=commands,
        product_a=_PRODUCT_A, product_b=_PRODUCT_B,
        sku_a=_SKU_A, sku_b=_SKU_B, sku_c=_SKU_C,
    )


@pytest.fixture
def world() -> SimpleNamespace:
    return _build_world()


def _open_ledger(ledger: FakeLedger, sku: str, *, at: dt.datetime | None = None) -> None:
    """直接经 fake Repository 用 INITIAL 开户（服务不暴露开户，属扩展边界）。"""
    request = InventoryAdjustmentRequest(
        operation_id=_next_token("op-open"),
        actor_id="alice",
        reason="开户",
        idempotency_key=_next_token("idem-open"),
        occurred_at=_at(1) if at is None else at,
        lines=(InventoryAdjustmentLine(internal_sku=sku,
                                       movement_type=MovementType.INITIAL,
                                       quantity_delta=0),),
    )
    ledger.commit_adjustment(request)


def _receive(ledger: FakeLedger, sku: str, quantity: int, *, at: dt.datetime | None = None) -> None:
    """直接经 fake Repository 用正 RECEIPT 入库（测试数据铺底，不经服务）。"""
    request = InventoryAdjustmentRequest(
        operation_id=_next_token("op-seed"),
        actor_id="alice",
        reason="入库铺底",
        idempotency_key=_next_token("idem-seed"),
        occurred_at=_at(2) if at is None else at,
        lines=(InventoryAdjustmentLine(internal_sku=sku,
                                       movement_type=MovementType.RECEIPT,
                                       quantity_delta=quantity),),
    )
    ledger.commit_adjustment(request)


def _assert_no_echo(exc: Exception, *values: str) -> None:
    """公开输出（str + to_public）不得包含任何输入值。"""
    text = str(exc)
    payload = repr(exc.to_public())
    for value in values:
        assert value not in text, f"message echoes {value!r}: {text!r}"
        assert value not in payload, f"details echo {value!r}: {payload!r}"


# --------------------------------------------------------------------------
# Query Service
# --------------------------------------------------------------------------


class TestQueryService:
    def test_viewer_reads_views_in_registry_order_with_clear_missing_semantics(
        self, world: SimpleNamespace,
    ) -> None:
        _open_ledger(world.ledger, world.sku_a)
        _receive(world.ledger, world.sku_a, 10)
        # 成本：sku_a 两条 current（最新者胜出）+ 一条非 current（不参与 current）；
        # sku_b 无任何成本记录。
        world.costs.append(_cost_record(sku=world.sku_a, amount=1500,
                                        created_at=_at(10), set_as_current=True))
        world.costs.append(_cost_record(sku=world.sku_a, amount=1800,
                                        created_at=_at(20), set_as_current=True))
        world.costs.append(_cost_record(sku=world.sku_a, amount=2000,
                                        created_at=_at(30), set_as_current=False))

        views = world.query.get_product_inventory(world.product_a, _viewer())

        # 同序：与 Registry 分配顺序一致（std 在前、red 在后）。
        assert [view.internal_sku for view in views] == [world.sku_a, world.sku_b]
        # 已开户 SKU：余额 = 最新流水余额。
        assert views[0].balance is not None
        assert views[0].balance.on_hand == 10
        assert views[0].balance.internal_sku == world.sku_a
        # 未开户 SKU：余额为 None（账本未开户 = 0 库存语义，而非错误）。
        assert views[1].balance is None
        # 成本当前参考 = 确定性最新（created_at 降序）；非 current 行不参与。
        assert views[0].cost_current is not None
        assert views[0].cost_current.amount == 1800
        # 成本历史 = Repository 顺序透传（created_at 降序；含非 current 历史行）。
        assert [r.amount for r in views[0].cost_history] == [2000, 1800, 1500]
        # 无成本记录 SKU：当前参考与历史都明确为空（缺成本 ≠ 0）。
        assert views[1].cost_current is None
        assert views[1].cost_history == ()

    def test_viewer_query_is_read_only_and_does_not_touch_gate(self, world: SimpleNamespace) -> None:
        _open_ledger(world.ledger, world.sku_a)
        _receive(world.ledger, world.sku_a, 5)
        world.ledger.reset_calls()
        views = world.query.get_product_inventory(world.product_a, _viewer())
        assert len(views) == 2
        # 只读：无任何写调用，也不调用维护门禁。
        assert world.ledger.calls == []
        assert world.gate.calls == []

    def test_query_requires_read_capability(self, world: SimpleNamespace) -> None:
        no_read = _context(capabilities=frozenset(), idempotency_key=None)
        with pytest.raises(PermissionDeniedError) as err:
            world.query.get_product_inventory(world.product_a, no_read)
        assert err.value.details == {"reason": "read_required"}
        with pytest.raises(InvalidArgumentError) as err2:
            world.query.get_product_inventory(world.product_a, "not-a-context")  # type: ignore[arg-type]
        assert err2.value.details["reason"] == "request_invalid"

    def test_query_unknown_product_is_stable_not_found_without_echo(self, world: SimpleNamespace) -> None:
        with pytest.raises(NotFoundError) as err:
            world.query.get_product_inventory("p-ghost", _viewer())
        assert err.value.details == {"field": "product_key",
                                     "reason": "product_allocation_missing"}
        _assert_no_echo(err.value, "p-ghost", "ghost")

    def test_query_multi_product_balances_are_isolated(self, world: SimpleNamespace) -> None:
        _open_ledger(world.ledger, world.sku_a)
        _receive(world.ledger, world.sku_a, 3)
        _open_ledger(world.ledger, world.sku_c)
        _receive(world.ledger, world.sku_c, 7)
        views_a = world.query.get_product_inventory(world.product_a, _viewer())
        views_b = world.query.get_product_inventory(world.product_b, _viewer())
        assert [v.internal_sku for v in views_a] == [world.sku_a, world.sku_b]
        assert views_a[0].balance is not None and views_a[0].balance.on_hand == 3
        assert views_a[1].balance is None
        assert [v.internal_sku for v in views_b] == [world.sku_c]
        assert views_b[0].balance is not None and views_b[0].balance.on_hand == 7

    def test_query_dependency_drift_fails_closed(self, world: SimpleNamespace) -> None:
        _open_ledger(world.ledger, world.sku_a)

        # Registry 返回坏类型（非 SkuAllocationResult）→ InvalidStateError。
        class DriftRegistry(FakeSkuRegistry):
            def get_product_allocation(self, product_key: str) -> object:
                return object()

        drift_query = InventoryQueryService(
            skus=DriftRegistry(), ledger=world.ledger, costs=world.costs)  # type: ignore[arg-type]
        with pytest.raises(InvalidStateError) as err:
            drift_query.get_product_inventory(world.product_a, _viewer())
        assert err.value.details == {"field": "sku_registry", "reason": "registry_invalid"}

        # Ledger 批量余额返回坏元素 → InvalidStateError。
        class DriftBalances(FakeLedger):
            def get_balances(self, internal_skus: object) -> list[object]:
                return [object() for _ in internal_skus]  # type: ignore[arg-type]

        drift_query2 = InventoryQueryService(
            skus=world.registry, ledger=DriftBalances(), costs=world.costs)
        with pytest.raises(InvalidStateError) as err2:
            drift_query2.get_product_inventory(world.product_a, _viewer())
        assert err2.value.details == {"field": "ledger", "reason": "ledger_invalid"}

        # Ledger 批量余额长度漂移 → InvalidStateError。
        class ShortBalances(FakeLedger):
            def get_balances(self, internal_skus: object) -> list[object]:
                return []  # type: ignore[return-value]

        drift_query3 = InventoryQueryService(
            skus=world.registry, ledger=ShortBalances(), costs=world.costs)
        with pytest.raises(InvalidStateError) as err3:
            drift_query3.get_product_inventory(world.product_a, _viewer())
        assert err3.value.details == {"field": "ledger", "reason": "ledger_invalid"}

        # 成本仓库返回其它 SKU 的记录 → InvalidStateError。
        class DriftCosts(FakeCosts):
            def current(self, internal_sku: str) -> PurchaseCostRecord | None:
                return _cost_record(sku=world.sku_b)

        drift_query4 = InventoryQueryService(
            skus=world.registry, ledger=world.ledger, costs=DriftCosts())
        with pytest.raises(InvalidStateError) as err4:
            drift_query4.get_product_inventory(world.product_a, _viewer())
        assert err4.value.details == {"field": "costs", "reason": "cost_repository_invalid"}


# --------------------------------------------------------------------------
# Command Service：Capability / 维护门禁 / 类型
# --------------------------------------------------------------------------


class TestCommandAuthorization:
    def test_inventory_commands_require_product_write(self, world: SimpleNamespace) -> None:
        request = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku=world.sku_a,
                                    movement_type=MovementType.RECEIPT,
                                    quantity_delta=10),))
        with pytest.raises(PermissionDeniedError) as err:
            world.commands.receive(_viewer(), world.product_a, request)
        assert err.value.details == {"reason": "product_write_required"}
        # 授权失败发生在任何 Repository IO / 门禁之前。
        assert world.ledger.calls == []
        assert world.gate.calls == []

    def test_inventory_and_cost_capabilities_are_separate(self, world: SimpleNamespace) -> None:
        request = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku=world.sku_a,
                                    movement_type=MovementType.RECEIPT,
                                    quantity_delta=10),))
        record = _cost_record(sku=world.sku_a)
        _open_ledger(world.ledger, world.sku_a)

        # 只有 product.write：库存写通过；成本写被拒。
        inventory_ctx = _inventory_only(idempotency_key=request.idempotency_key)
        result = world.commands.receive(inventory_ctx, world.product_a, request)
        assert result.movements[0].quantity_delta == 10
        with pytest.raises(PermissionDeniedError) as err:
            world.commands.record_cost(inventory_ctx, world.product_a, record)
        assert err.value.details == {"reason": "pricing_write_required"}

        # 只有 pricing.write：成本写通过；库存写被拒。
        pricing_ctx = _pricing_only()
        recorded = world.commands.record_cost(pricing_ctx, world.product_a, record)
        assert recorded is record
        with pytest.raises(PermissionDeniedError) as err2:
            world.commands.receive(pricing_ctx, world.product_a, request)
        assert err2.value.details == {"reason": "product_write_required"}

    def test_maintenance_read_only_gate_blocks_every_command_before_repository_io(
        self, world: SimpleNamespace,
    ) -> None:
        _open_ledger(world.ledger, world.sku_a)
        world.ledger.reset_calls()
        ctx = _editor()
        receive_request = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku=world.sku_a,
                                    movement_type=MovementType.RECEIPT,
                                    quantity_delta=10),))
        issue_request = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku=world.sku_a,
                                    movement_type=MovementType.MANUAL_ADJUSTMENT,
                                    quantity_delta=-2),))
        stocktake_request = _stocktake_request(
            lines=(StocktakeLine(internal_sku=world.sku_a, counted_on_hand=8),))
        reclassify_request = _reclassify_request(source=world.sku_a,
                                                 destination=world.sku_b,
                                                 quantity=1)
        cost_record = _cost_record(sku=world.sku_a)
        world.gate.maintenance = True

        with pytest.raises(PermissionDeniedError):
            world.commands.receive(ctx, world.product_a, receive_request)
        with pytest.raises(PermissionDeniedError):
            world.commands.issue(ctx, world.product_a, issue_request)
        with pytest.raises(PermissionDeniedError):
            world.commands.stocktake(ctx, world.product_a, stocktake_request)
        with pytest.raises(PermissionDeniedError):
            world.commands.reclassify(ctx, world.product_a, reclassify_request)
        with pytest.raises(PermissionDeniedError):
            world.commands.record_cost(ctx, world.product_a, cost_record)

        # 门禁被每个命令调用并携带固定 operation token；Repository 零调用。
        assert world.ledger.calls == []
        assert world.costs.calls == []
        assert world.gate.calls == [
            ("alice", INVENTORY_RECEIVE_OPERATION),
            ("alice", INVENTORY_ISSUE_OPERATION),
            ("alice", INVENTORY_STOCKTAKE_OPERATION),
            ("alice", INVENTORY_RECLASSIFY_OPERATION),
            ("alice", INVENTORY_COST_RECORD_OPERATION),
        ]

    def test_request_and_context_type_checks_fail_closed(self, world: SimpleNamespace) -> None:
        with pytest.raises(InvalidArgumentError):
            world.commands.receive(_editor(), world.product_a, "not-a-request")  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            world.commands.record_cost("not-a-context", world.product_a,  # type: ignore[arg-type]
                                       _cost_record(sku=world.sku_a))
        assert world.ledger.calls == []
        assert world.costs.calls == []


class TestCommandIdentity:
    def test_actor_forgery_is_rejected_before_repository_io(self, world: SimpleNamespace) -> None:
        request = _adjustment_request(
            actor_id="mallory",
            lines=(InventoryAdjustmentLine(internal_sku=world.sku_a,
                                           movement_type=MovementType.RECEIPT,
                                           quantity_delta=10),))
        ctx = _editor(idempotency_key=request.idempotency_key)
        with pytest.raises(PermissionDeniedError) as err:
            world.commands.receive(ctx, world.product_a, request)
        assert err.value.details == {"field": "actor_id", "reason": "actor_mismatch"}
        _assert_no_echo(err.value, "mallory", "alice", request.idempotency_key)
        assert world.ledger.calls == []

    def test_idempotency_key_must_come_from_context(self, world: SimpleNamespace) -> None:
        _open_ledger(world.ledger, world.sku_a)
        world.ledger.reset_calls()
        # 上下文未显式提供幂等键 → 拒绝（请求自带的键不可被接受）。
        request = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku=world.sku_a,
                                    movement_type=MovementType.RECEIPT,
                                    quantity_delta=10),))
        ctx_no_key = _editor(idempotency_key=None)
        with pytest.raises(InvalidArgumentError) as err:
            world.commands.receive(ctx_no_key, world.product_a, request)
        assert err.value.details == {"field": "idempotency_key",
                                     "reason": "idempotency_key_required"}
        assert world.ledger.calls == []
        # 请求键与上下文键不一致 → 拒绝。
        ctx_other_key = _editor(idempotency_key="idem-other")
        with pytest.raises(InvalidArgumentError) as err2:
            world.commands.receive(ctx_other_key, world.product_a, request)
        assert err2.value.details == {"field": "idempotency_key",
                                      "reason": "idempotency_key_mismatch"}
        _assert_no_echo(err2.value, "idem-other", request.idempotency_key)
        assert world.ledger.calls == []

    def test_cost_recorded_by_must_match_context_actor(self, world: SimpleNamespace) -> None:
        record = _cost_record(sku=world.sku_a, recorded_by="mallory")
        ctx = _editor()
        with pytest.raises(PermissionDeniedError) as err:
            world.commands.record_cost(ctx, world.product_a, record)
        assert err.value.details == {"field": "recorded_by", "reason": "actor_mismatch"}
        _assert_no_echo(err.value, "mallory", "alice")
        assert world.costs.calls == []


# --------------------------------------------------------------------------
# Command Service：SKU 归属 / 方向 / 专用路径
# --------------------------------------------------------------------------


class TestCommandSkuOwnership:
    def test_unknown_and_cross_product_skus_are_rejected_before_repository_io(
        self, world: SimpleNamespace,
    ) -> None:
        # 未知 SKU（不在 Registry）→ NotFoundError，零提交。
        unknown_request = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku="ZZZ-9999-STD",
                                    movement_type=MovementType.RECEIPT,
                                    quantity_delta=10),))
        with pytest.raises(NotFoundError) as err:
            world.commands.receive(_editor(idempotency_key=unknown_request.idempotency_key),
                                   world.product_a, unknown_request)
        assert err.value.details == {"field": "internal_sku", "reason": "sku_not_found"}
        _assert_no_echo(err.value, "ZZZ-9999-STD", "9999")
        assert world.ledger.calls == []

        # 跨 Product SKU（属于 product_b，却在 product_a 下提交）→ InvalidArgument。
        cross_request = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku=world.sku_c,
                                    movement_type=MovementType.RECEIPT,
                                    quantity_delta=10),))
        with pytest.raises(InvalidArgumentError) as err2:
            world.commands.receive(_editor(idempotency_key=cross_request.idempotency_key),
                                   world.product_a, cross_request)
        assert err2.value.details == {"field": "internal_sku",
                                      "reason": "sku_product_mismatch"}
        _assert_no_echo(err2.value, world.sku_c, world.product_a, world.product_b)
        assert world.ledger.calls == []

    def test_multi_sku_same_product_batch_commits_once(self, world: SimpleNamespace) -> None:
        _open_ledger(world.ledger, world.sku_a)
        _open_ledger(world.ledger, world.sku_b)
        world.ledger.reset_calls()
        request = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku=world.sku_a,
                                    movement_type=MovementType.RECEIPT,
                                    quantity_delta=10),
            InventoryAdjustmentLine(internal_sku=world.sku_b,
                                    movement_type=MovementType.RECEIPT,
                                    quantity_delta=4),
        ))
        ctx = _editor(idempotency_key=request.idempotency_key)
        result = world.commands.receive(ctx, world.product_a, request)
        assert world.ledger.calls == [("commit_adjustment", request)]
        assert result is world.ledger.returned
        assert [m.quantity_delta for m in result.movements] == [10, 4]
        assert [b.on_hand for b in result.balances] == [10, 4]

    def test_membership_applies_to_stocktake_reclassify_and_cost(self, world: SimpleNamespace) -> None:
        # 盘点用跨 Product SKU → 写前拒绝。
        stocktake_request = _stocktake_request(
            lines=(StocktakeLine(internal_sku=world.sku_c, counted_on_hand=3),))
        with pytest.raises(InvalidArgumentError) as err:
            world.commands.stocktake(_editor(idempotency_key=stocktake_request.idempotency_key),
                                     world.product_a, stocktake_request)
        assert err.value.details == {"field": "internal_sku",
                                     "reason": "sku_product_mismatch"}
        assert world.ledger.calls == []

        # 重分类目标跨 Product → 写前拒绝。
        reclassify_request = _reclassify_request(source=world.sku_a,
                                                 destination=world.sku_c,
                                                 quantity=1)
        with pytest.raises(InvalidArgumentError) as err2:
            world.commands.reclassify(_editor(idempotency_key=reclassify_request.idempotency_key),
                                      world.product_a, reclassify_request)
        assert err2.value.details == {"field": "internal_sku",
                                      "reason": "sku_product_mismatch"}
        assert world.ledger.calls == []

        # 成本录入未知 SKU → 写前拒绝（零 append）。
        record = _cost_record(sku="ZZZ-9999-STD")
        with pytest.raises(NotFoundError) as err3:
            world.commands.record_cost(_editor(), world.product_a, record)
        assert err3.value.details == {"field": "internal_sku", "reason": "sku_not_found"}
        assert world.costs.calls == []


class TestCommandDirections:
    def test_receive_only_accepts_positive_receipt_lines(self, world: SimpleNamespace) -> None:
        _open_ledger(world.ledger, world.sku_a)
        world.ledger.reset_calls()
        # MANUAL_ADJUSTMENT 行不能经“入库”路径（非 RECEIPT 白名单）。
        bad_request = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku=world.sku_a,
                                    movement_type=MovementType.MANUAL_ADJUSTMENT,
                                    quantity_delta=5),))
        with pytest.raises(InvalidArgumentError) as err:
            world.commands.receive(_editor(idempotency_key=bad_request.idempotency_key),
                                   world.product_a, bad_request)
        assert err.value.details == {"field": "lines",
                                      "reason": "receipt_lines_required"}
        assert world.ledger.calls == []
        # INITIAL 行同样不能经入库路径（开户属扩展边界，不走公共服务）。
        initial_request = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku=world.sku_a,
                                    movement_type=MovementType.INITIAL,
                                    quantity_delta=0),))
        with pytest.raises(InvalidArgumentError):
            world.commands.receive(_editor(idempotency_key=initial_request.idempotency_key),
                                   world.product_a, initial_request)
        assert world.ledger.calls == []

    def test_issue_only_accepts_negative_manual_adjustment_lines(self, world: SimpleNamespace) -> None:
        _open_ledger(world.ledger, world.sku_a)
        _receive(world.ledger, world.sku_a, 10)
        world.ledger.reset_calls()
        # 正 MANUAL_ADJUSTMENT 不能经“出库”路径（只能确定性减少）。
        positive_request = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku=world.sku_a,
                                    movement_type=MovementType.MANUAL_ADJUSTMENT,
                                    quantity_delta=5),))
        with pytest.raises(InvalidArgumentError) as err:
            world.commands.issue(_editor(idempotency_key=positive_request.idempotency_key),
                                 world.product_a, positive_request)
        assert err.value.details == {"field": "lines",
                                      "reason": "issue_delta_negative_required"}
        assert world.ledger.calls == []
        # RECEIPT 行不能经出库路径。
        receipt_request = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku=world.sku_a,
                                    movement_type=MovementType.RECEIPT,
                                    quantity_delta=5),))
        with pytest.raises(InvalidArgumentError) as err2:
            world.commands.issue(_editor(idempotency_key=receipt_request.idempotency_key),
                                 world.product_a, receipt_request)
        assert err2.value.details == {"field": "lines",
                                       "reason": "issue_adjustment_lines_required"}
        assert world.ledger.calls == []

    def test_stocktake_only_uses_stocktake_request_path(self, world: SimpleNamespace) -> None:
        _open_ledger(world.ledger, world.sku_a)
        _receive(world.ledger, world.sku_a, 10)
        world.ledger.reset_calls()
        request = _stocktake_request(lines=(StocktakeLine(internal_sku=world.sku_a,
                                                          counted_on_hand=7),))
        ctx = _editor(idempotency_key=request.idempotency_key)
        result = world.commands.stocktake(ctx, world.product_a, request)
        assert world.ledger.calls == [("commit_stocktake", request)]
        assert result is world.ledger.returned
        # 盘点差额 = 实盘 − 账存（确定性推导由 Repository 完成），余额修正为实盘数。
        assert result.movements[0].quantity_delta == -3
        assert result.movements[0].resulting_balance == 7
        assert result.balances[0].on_hand == 7

    def test_reclassify_only_uses_paired_request_path(self, world: SimpleNamespace) -> None:
        _open_ledger(world.ledger, world.sku_a)
        _open_ledger(world.ledger, world.sku_b)
        _receive(world.ledger, world.sku_a, 10)
        _receive(world.ledger, world.sku_b, 2)
        world.ledger.reset_calls()
        request = _reclassify_request(source=world.sku_a, destination=world.sku_b,
                                      quantity=3)
        ctx = _editor(idempotency_key=request.idempotency_key)
        result = world.commands.reclassify(ctx, world.product_a, request)
        assert world.ledger.calls == [("commit_reclassify", request)]
        assert result is world.ledger.returned
        assert result.out_movement.movement_type is MovementType.SKU_RECLASSIFY_OUT
        assert result.in_movement.movement_type is MovementType.SKU_RECLASSIFY_IN
        assert result.out_movement.quantity_delta == -3
        assert result.in_movement.quantity_delta == 3
        assert [b.on_hand for b in result.balances] == [7, 5]

    def test_reclassify_batch_uses_one_repository_call_and_derived_leg_keys(
        self, world: SimpleNamespace,
    ) -> None:
        _open_ledger(world.ledger, world.sku_a)
        _open_ledger(world.ledger, world.sku_b)
        _receive(world.ledger, world.sku_a, 10)
        batch_key = "inventory-reclassify-batch"
        requests = tuple(
            _reclassify_request(
                source=world.sku_a,
                destination=destination,
                quantity=2,
                operation_id=f"op-reclassify-batch-{index}",
                idempotency_key=hashlib.sha256(
                    f"{batch_key}:leg:{index}".encode("utf-8")
                ).hexdigest(),
                expected_source_balance_revision=2 + index,
                expected_destination_balance_revision=1,
            )
            for index, destination in enumerate((world.sku_b,))
        )
        world.ledger.reset_calls()
        ctx = _editor(idempotency_key=batch_key)
        result = world.commands.reclassify_batch(ctx, world.product_a, requests)
        assert len(result) == 1
        assert world.ledger.calls == [("commit_reclassify_batch", requests)]

    def test_reclassify_batch_rejects_wrong_derived_key_before_repository_io(
        self, world: SimpleNamespace,
    ) -> None:
        _open_ledger(world.ledger, world.sku_a)
        _open_ledger(world.ledger, world.sku_b)
        _receive(world.ledger, world.sku_a, 10)
        request = _reclassify_request(
            source=world.sku_a,
            destination=world.sku_b,
            quantity=1,
            idempotency_key="wrong-key",
            expected_source_balance_revision=2,
            expected_destination_balance_revision=1,
        )
        world.ledger.reset_calls()
        with pytest.raises(InvalidArgumentError) as exc_info:
            world.commands.reclassify_batch(
                _editor(idempotency_key="inventory-reclassify-batch"),
                world.product_a,
                (request,),
            )
        assert exc_info.value.details == {
            "field": "idempotency_key", "reason": "idempotency_key_mismatch",
        }
        assert world.ledger.calls == []

    def test_direction_errors_do_not_echo_inputs(self, world: SimpleNamespace) -> None:
        request = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku=world.sku_a,
                                    movement_type=MovementType.MANUAL_ADJUSTMENT,
                                    quantity_delta=5),))
        with pytest.raises(InvalidArgumentError) as err:
            world.commands.receive(_editor(idempotency_key=request.idempotency_key),
                                   world.product_a, request)
        _assert_no_echo(err.value, world.sku_a, "5", request.operation_id,
                        request.idempotency_key, request.reason)


# --------------------------------------------------------------------------
# Command Service：单次提交 / 原样返回 / 幂等 / 成本
# --------------------------------------------------------------------------


class TestCommandCommitDiscipline:
    def test_each_command_is_a_single_atomic_repository_call(self, world: SimpleNamespace) -> None:
        _open_ledger(world.ledger, world.sku_a)
        world.ledger.reset_calls()
        request = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku=world.sku_a,
                                    movement_type=MovementType.RECEIPT,
                                    quantity_delta=6),))
        result = world.commands.receive(_editor(idempotency_key=request.idempotency_key),
                                        world.product_a, request)
        assert world.ledger.calls == [("commit_adjustment", request)]
        assert world.ledger.calls[0][1] is request
        assert result is world.ledger.returned
        assert world.gate.calls == [("alice", INVENTORY_RECEIVE_OPERATION)]

    def test_idempotent_replay_is_returned_verbatim_without_extra_writes(
        self, world: SimpleNamespace,
    ) -> None:
        _open_ledger(world.ledger, world.sku_a)
        world.ledger.reset_calls()
        request = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku=world.sku_a,
                                    movement_type=MovementType.RECEIPT,
                                    quantity_delta=6),))
        ctx = _editor(idempotency_key=request.idempotency_key)
        first = world.commands.receive(ctx, world.product_a, request)
        second = world.commands.receive(ctx, world.product_a, request)
        # 同请求重放：Repository 幂等返回既有结果，服务原样返回（同一对象）。
        assert second is first
        assert world.ledger.calls == [("commit_adjustment", request),
                                      ("commit_adjustment", request)]
        # 重放不新增流水/不 bump revision（INITIAL + 一次入库 = 2 条流水）。
        assert len(world.ledger.list_movements(world.sku_a)) == 2
        assert world.ledger.get_balance(world.sku_a) is not None
        assert world.ledger.get_balance(world.sku_a).revision == 2  # type: ignore[union-attr]

    def test_repository_state_errors_pass_through(self, world: SimpleNamespace) -> None:
        _open_ledger(world.ledger, world.sku_a)
        _receive(world.ledger, world.sku_a, 2)
        world.ledger.reset_calls()
        # 出库超过库存 → Repository 原子校验拒绝（负库存），服务原样透传。
        over_issue = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku=world.sku_a,
                                    movement_type=MovementType.MANUAL_ADJUSTMENT,
                                    quantity_delta=-5),))
        with pytest.raises(InvalidStateError) as err:
            world.commands.issue(_editor(idempotency_key=over_issue.idempotency_key),
                                 world.product_a, over_issue)
        assert err.value.details["reason"] == "negative_balance"
        assert world.ledger.calls == [("commit_adjustment", over_issue)]
        assert world.ledger.on_hand(world.sku_a) == 2  # 零变化

    def test_repository_replay_conflict_passes_through(self, world: SimpleNamespace) -> None:
        _open_ledger(world.ledger, world.sku_a)
        first_request = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku=world.sku_a,
                                    movement_type=MovementType.RECEIPT,
                                    quantity_delta=3),))
        # 同 operation_id、不同内容 → Repository ConflictError 透传。
        conflicted = _adjustment_request(
            operation_id=first_request.operation_id,
            idempotency_key=first_request.idempotency_key,
            lines=(InventoryAdjustmentLine(internal_sku=world.sku_a,
                                           movement_type=MovementType.RECEIPT,
                                           quantity_delta=9),))
        ctx = _editor(idempotency_key=first_request.idempotency_key)
        world.commands.receive(ctx, world.product_a, first_request)
        with pytest.raises(ConflictError):
            world.commands.receive(ctx, world.product_a, conflicted)


class TestCommandCost:
    def test_record_cost_appends_once_and_is_idempotent(self, world: SimpleNamespace) -> None:
        record = _cost_record(sku=world.sku_a)
        ctx = _editor()
        first = world.commands.record_cost(ctx, world.product_a, record)
        second = world.commands.record_cost(ctx, world.product_a, record)
        assert first is record
        assert second is record
        assert world.costs.calls == [("append", record), ("append", record)]
        assert world.costs.list(world.sku_a) == (record,)

    def test_cost_is_explicit_per_sku_no_implicit_inheritance(self, world: SimpleNamespace) -> None:
        # 调用方显式逐 SKU 录入（应用到全部 Variant 不隐式继承/不扇出）。
        record_a = _cost_record(sku=world.sku_a, amount=1000)
        record_b = _cost_record(sku=world.sku_b, amount=1100)
        ctx = _editor()
        world.commands.record_cost(ctx, world.product_a, record_a)
        world.commands.record_cost(ctx, world.product_a, record_b)
        assert [r.internal_sku for r in world.costs.list(world.sku_a)] == [world.sku_a]
        assert [r.internal_sku for r in world.costs.list(world.sku_b)] == [world.sku_b]
        assert world.costs.current(world.sku_a) is record_a
        assert world.costs.current(world.sku_b) is record_b

    def test_missing_cost_does_not_block_inventory_operations(self, world: SimpleNamespace) -> None:
        _open_ledger(world.ledger, world.sku_a)
        request = _adjustment_request(lines=(
            InventoryAdjustmentLine(internal_sku=world.sku_a,
                                    movement_type=MovementType.RECEIPT,
                                    quantity_delta=4),))
        result = world.commands.receive(_editor(idempotency_key=request.idempotency_key),
                                        world.product_a, request)
        assert result.balances[0].on_hand == 4
        # 库存路径从不触碰成本仓库。
        assert world.costs.calls == []

    def test_set_as_current_flag_is_preserved_and_never_rewritten(self, world: SimpleNamespace) -> None:
        old = _cost_record(sku=world.sku_a, amount=1000, set_as_current=True,
                           created_at=_at(5))
        newer = _cost_record(sku=world.sku_a, amount=1200, set_as_current=True,
                             created_at=_at(10))
        ctx = _editor()
        world.commands.record_cost(ctx, world.product_a, old)
        world.commands.record_cost(ctx, world.product_a, newer)
        # 历史行不可变（含 set_as_current 标记）：current 为确定性最新者。
        assert world.costs.list(world.sku_a) == (newer, old)
        assert old.set_as_current is True and newer.set_as_current is True
        assert world.costs.current(world.sku_a) is newer


# --------------------------------------------------------------------------
# 依赖纪律 / 构造期校验 / 公共面
# --------------------------------------------------------------------------


class TestServiceSurface:
    def test_constructor_rejects_non_conforming_dependencies(self) -> None:
        with pytest.raises(InvalidArgumentError) as err:
            InventoryCommandService(ledger=None, costs=None, skus=None,
                                    maintenance_gate=None)  # type: ignore[arg-type]
        assert err.value.details == {"field": "ledger", "reason": "dependency_invalid"}
        with pytest.raises(InvalidArgumentError):
            InventoryQueryService(skus=None, ledger=None, costs=None)  # type: ignore[arg-type]

    def test_fakes_conform_to_runtime_checkable_protocols(self, world: SimpleNamespace) -> None:
        assert isinstance(world.registry, SkuRegistryPort)
        assert isinstance(world.ledger, InventoryLedgerRepository)
        assert isinstance(world.costs, PurchaseCostRepository)

    def test_service_module_exposes_full_public_surface(self) -> None:
        # S5-01A 冻结了 ``application.inventory`` 包公共面（``__all__`` 精确等值，
        # 见 test_inventory_contracts.py 窄面测试）；S5-01C 服务按 media 既有先例
        # 保留在 ``service`` 子模块，包级导出接线由 Codex 在正式树决定。
        import commerce_ops.application.inventory.service as service
        for name in (
            "InventoryQueryService",
            "InventoryCommandService",
            "InventoryWriteGate",
            "SkuInventoryView",
            "INVENTORY_RECEIVE_OPERATION",
            "INVENTORY_ISSUE_OPERATION",
            "INVENTORY_STOCKTAKE_OPERATION",
            "INVENTORY_RECLASSIFY_OPERATION",
            "INVENTORY_COST_RECORD_OPERATION",
        ):
            assert name in service.__all__
            assert hasattr(service, name)

    def test_service_imports_no_infrastructure_web_or_cli(self) -> None:
        # 同一进程可能已被其它测试导入 infra；此时跳过（模块导入纪律由 Codex 审查）。
        if any(name.startswith(("commerce_ops.infrastructure", "commerce_ops.web",
                                "commerce_ops.cli"))
               for name in sys.modules):
            pytest.skip("infrastructure/web/cli already imported in this session")
        before = set(sys.modules)
        importlib.import_module("commerce_ops.application.inventory.service")
        newly = sorted(set(sys.modules) - before)
        forbidden = [
            name for name in newly
            if name.startswith(("commerce_ops.infrastructure", "commerce_ops.web",
                                "commerce_ops.cli"))
        ]
        assert forbidden == []

    def test_query_views_are_immutable_and_redacted(self, world: SimpleNamespace) -> None:
        _open_ledger(world.ledger, world.sku_a)
        views = world.query.get_product_inventory(world.product_a, _viewer())
        view = views[0]
        assert repr(view) == "SkuInventoryView(<redacted>)"
        assert "CAL-0001" not in repr(view)
        with pytest.raises(FrozenInstanceError):
            view.balance = None  # type: ignore[misc]


def test_retired_local_quantities_reject_but_cost_records_remain_writable(world):
    commands = InventoryCommandService(ledger=world.ledger, costs=world.costs,
        skus=world.registry, maintenance_gate=world.gate, local_stock_enabled=False)
    request = _adjustment_request(lines=(InventoryAdjustmentLine(
        internal_sku=world.sku_a, movement_type=MovementType.RECEIPT,
        quantity_delta=10, expected_balance_revision=1),), idempotency_key="retired-receive")
    with pytest.raises(InvalidStateError) as caught:
        commands.receive(_editor(idempotency_key="retired-receive"), world.product_a, request)
    assert caught.value.details["reason"] == "local_inventory_retired"
    record = _cost_record(sku=world.sku_a)
    commands.record_cost(_pricing_only(idempotency_key="cost-still-supported"), world.product_a, record)
    assert world.query.get_product_inventory(world.product_a, _viewer())[0].cost_current.amount == record.amount
