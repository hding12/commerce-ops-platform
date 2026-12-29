"""历史库存查询与成本写入服务。"""

from __future__ import annotations

import datetime as dt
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
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.inventory.contracts import (
    InventoryBalance,
    InventoryLedgerRepository,
    InventoryMovement,
    PurchaseCostRecord,
    PurchaseCostRepository,
)
from commerce_ops.application.inventory.service import (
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
        costs=costs, skus=registry, maintenance_gate=gate)
    return SimpleNamespace(
        registry=registry, ledger=ledger, costs=costs, gate=gate,
        query=query, commands=commands,
        product_a=_PRODUCT_A, product_b=_PRODUCT_B,
        sku_a=_SKU_A, sku_b=_SKU_B, sku_c=_SKU_C,
    )


@pytest.fixture
def world() -> SimpleNamespace:
    return _build_world()


def _open_ledger(ledger, sku):
    ledger._balances[sku] = InventoryBalance(sku, 0, 1, _at(1))


def _receive(ledger, sku, quantity):
    ledger._balances[sku] = InventoryBalance(sku, quantity, 2, _at(2))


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




class TestCommandIdentity:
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






# --------------------------------------------------------------------------
# Command Service：单次提交 / 原样返回 / 幂等 / 成本
# --------------------------------------------------------------------------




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
            InventoryCommandService(costs=None, skus=None,
                                    maintenance_gate=None)  # type: ignore[arg-type]
        assert err.value.details == {"field": "costs", "reason": "dependency_invalid"}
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
