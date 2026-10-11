"""``InventoryQueryService.get_sku_movements`` 只读窄面测试（fake Ports，无 IO）。

覆盖（代表性正反例 + 关键边界；不做 IO/fuzz）：

- Viewer（具备 READ）可只读调用；返回**不可变** ``InventoryMovement`` 序列并保留
  Repository **按提交升序**语义（不重排序）；空历史返回空 tuple；无写调用、不调
  维护写门禁。
- 授权与归属顺序：无 READ → ``PermissionDenied``；坏 context 类型 → 稳定
  ``InvalidArgument``；SKU 未知 → ``NotFoundError``；SKU 跨 Product → 稳定
  ``InvalidArgument``；全部在**任何 Repository IO 之前**失败（恰一次调用纪律）。
- limit 只接受**有界正整数**（``1 <= limit <= MOVEMENTS_LIMIT_MAX``）：
  None/0/负数/**超过固定上限**/非 int/bool 一律在**任何 Registry/Repository IO 前**拒绝
  （零存储调用）；合法正整数值透传 Repository（最近 N 条仍按升序）。
- 坏 Repository 返回 fail-closed（``InvalidStateError``）：非序列 / 元素坏类型 /
  SKU 归属漂移；Registry 坏类型同样 fail-closed。
- 错误不回显 SKU/Product 输入值。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import pytest

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    Source,
)
from commerce_ops.application.contracts.errors import (
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.inventory.contracts import (
    InventoryLedgerRepository,
    InventoryMovement,
    MovementType,
    PurchaseCostRepository,
)
from commerce_ops.application.inventory.service import (
    MOVEMENTS_LIMIT_MAX,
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
_SKU_B = "CAL-0001-ROJ"      # p-tshirt 红色变体
_SKU_C = "CAL-0002-STD"      # p-pants（另一个 Product）
_PRODUCT_A = "p-tshirt"
_PRODUCT_B = "p-pants"

_UNSET = object()


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


def _viewer(actor: str = "alice") -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=Source.WEB,
        capabilities=frozenset({Capability.READ}),
        idempotency_key=None,
    )


def _no_read(actor: str = "alice") -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=Source.WEB,
        capabilities=frozenset(),
        idempotency_key=None,
    )


# --------------------------------------------------------------------------
# 流水 / SKU 铺底助手
# --------------------------------------------------------------------------


def _mv(sku: str, movement_type: MovementType, delta: int, resulting: int, *, idx: int) -> InventoryMovement:
    return InventoryMovement(
        movement_id=f"mv-{idx:04d}",
        operation_id=f"op-{idx:04d}",
        internal_sku=sku,
        movement_type=movement_type,
        quantity_delta=delta,
        resulting_balance=resulting,
        reason="seed",
        actor_id="alice",
        idempotency_key=f"idem-{idx:04d}",
        occurred_at=_at(idx),
    )


def _seed_sku_a(ledger: "FakeLedger") -> list[InventoryMovement]:
    """三条流水（升序）：INITIAL(0) → RECEIPT(+5) → RECEIPT(+3)。"""
    log = [
        _mv(_SKU_A, MovementType.INITIAL, 0, 0, idx=1),
        _mv(_SKU_A, MovementType.RECEIPT, 5, 5, idx=2),
        _mv(_SKU_A, MovementType.RECEIPT, 3, 8, idx=3),
    ]
    ledger.seed(log)
    return log


def _default_basis() -> SkuGenerationBasis:
    return SkuGenerationBasis(style_key="default")


def _color_basis() -> SkuGenerationBasis:
    return SkuGenerationBasis(style_key="default", color="Rojo claro", color_code="ROJ")


def _assignment(
    *, product_key: str, variant_key: str, category_code: str, product_number: int,
    color: bool,
) -> SkuAssignment:
    basis = _color_basis() if color else _default_basis()
    sku = build_internal_sku(category_code, product_number, basis)
    return SkuAssignment(
        internal_sku=sku,
        product_id=f"prod-{product_number}",
        product_key=product_key,
        product_type_key="tshirt",
        variant_id=f"variant-{variant_key}",
        variant_key=variant_key,
        category_code=category_code,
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


# --------------------------------------------------------------------------
# fake Ports（只读；满足 runtime_checkable Protocol 全部方法面）
# --------------------------------------------------------------------------


class FakeSkuRegistry:
    """内存 SkuRegistryPort：按 SKU 归属查找 + 调用计数（只读 fake）。"""

    def __init__(self) -> None:
        self._by_sku: dict[str, SkuAssignment] = {}
        self._products: dict[str, SkuAllocationResult] = {}
        self.lookup_calls: list[str] = []

    def add_allocation(self, allocation: SkuAllocationResult) -> None:
        for assignment in allocation.assignments:
            self._by_sku[assignment.internal_sku] = assignment
        self._products[allocation.product_key] = allocation

    def allocate_batch(self, request: object) -> SkuAllocationResult:
        raise NotImplementedError("read-only fake registry")

    def get_by_internal_sku(self, internal_sku: str) -> SkuAssignment | None:
        self.lookup_calls.append(internal_sku)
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
    """内存 InventoryLedgerRepository 只读 fake：list_movements + 调用计数/坏返回注入。

    默认行为：按传入插入顺序（提交升序）返回该 SKU 流水；``limit`` 为正整数时取
    最近 ``limit`` 条（仍保持升序）。``bad_result`` 非 ``_UNSET`` 时由
    ``list_movements`` 原样返回，用于注入坏 Repository 返回。
    """

    def __init__(self) -> None:
        self._movements: dict[str, list[InventoryMovement]] = {}
        self.list_calls: list[tuple[str, int | None]] = []
        self.bad_result: object = _UNSET

    def reset_calls(self) -> None:
        self.list_calls.clear()

    def seed(self, movements: list[InventoryMovement]) -> None:
        for movement in movements:
            self._movements.setdefault(movement.internal_sku, []).append(movement)

    # ------------------------------------------------ 读取（被测面）

    def list_movements(self, internal_sku: str, *, limit: int | None = None) -> object:
        self.list_calls.append((internal_sku, limit))
        if self.bad_result is not _UNSET:
            return self.bad_result
        log = list(self._movements.get(internal_sku, []))
        if limit is not None:
            log = log[-limit:]
        return tuple(log)

    # ------------------------------------------------ Protocol 其余方法面（占位）

    def get_balance(self, internal_sku: str) -> None:
        raise NotImplementedError("unused read-only fake")

    def get_balances(self, internal_skus: object) -> None:
        raise NotImplementedError("unused read-only fake")

    def list_movements_by_operation(self, operation_id: str) -> None:
        raise NotImplementedError("unused read-only fake")

    def list_movements_by_idempotency_key(self, idempotency_key: str) -> None:
        raise NotImplementedError("unused read-only fake")

    def commit_adjustment(self, request: object) -> None:
        raise NotImplementedError("read-only fake ledger")

    def commit_stocktake(self, request: object) -> None:
        raise NotImplementedError("read-only fake ledger")

    def commit_reclassify(self, request: object) -> None:
        raise NotImplementedError("read-only fake ledger")

    def commit_reclassify_batch(self, requests: object) -> None:
        raise NotImplementedError("read-only fake ledger")


class FakeCosts:
    """内存 PurchaseCostRepository 占位 fake（查询本方法不触碰成本；满足 Protocol）。"""

    def append(self, record: object) -> None:
        raise NotImplementedError("unused read-only fake")

    def current(self, internal_sku: str) -> None:
        raise NotImplementedError("unused read-only fake")

    def list(self, internal_sku: str, *, limit: int | None = None) -> None:
        raise NotImplementedError("unused read-only fake")


# --------------------------------------------------------------------------
# world fixture
# --------------------------------------------------------------------------


def _build_world() -> SimpleNamespace:
    registry = FakeSkuRegistry()
    registry.add_allocation(
        _allocation(_PRODUCT_A, (
            _assignment(product_key=_PRODUCT_A, variant_key="std",
                        category_code="CAL", product_number=1, color=False),
            _assignment(product_key=_PRODUCT_A, variant_key="red",
                        category_code="CAL", product_number=1, color=True),
        ))
    )
    registry.add_allocation(
        _allocation(_PRODUCT_B, (
            _assignment(product_key=_PRODUCT_B, variant_key="std",
                        category_code="CAL", product_number=2, color=False),
        ))
    )
    ledger = FakeLedger()
    costs = FakeCosts()
    query = InventoryQueryService(skus=registry, ledger=ledger, costs=costs)
    return SimpleNamespace(
        registry=registry, ledger=ledger, costs=costs, query=query,
        product_a=_PRODUCT_A, product_b=_PRODUCT_B,
        sku_a=_SKU_A, sku_b=_SKU_B, sku_c=_SKU_C,
    )


@pytest.fixture
def world() -> SimpleNamespace:
    return _build_world()


def _assert_no_echo(exc: Exception, *values: str) -> None:
    """公开输出（str + to_public）不得包含任何输入值。"""
    text = str(exc)
    payload = repr(exc.to_public())
    for value in values:
        assert value not in text, f"message echoes {value!r}: {text!r}"
        assert value not in payload, f"details echo {value!r}: {payload!r}"


# --------------------------------------------------------------------------
# 只读 / 升序 / 恰一次
# --------------------------------------------------------------------------


class TestSkuMovementsReadOnly:
    def test_viewer_reads_movements_ascending_immutable_once(self, world: SimpleNamespace) -> None:
        seeded = _seed_sku_a(world.ledger)
        movements = world.query.get_sku_movements(
            world.product_a, world.sku_a, _viewer(), 10)
        # 恰一次 Repository 调用：升序透传（服务不重排序/不反转）。
        assert world.ledger.list_calls == [(world.sku_a, 10)]
        assert [m.movement_id for m in movements] == [m.movement_id for m in seeded]
        # 逐项保留类型/SKU，且返回不可变 tuple。
        assert all(isinstance(m, InventoryMovement) for m in movements)
        assert all(m.internal_sku == world.sku_a for m in movements)
        assert type(movements) is tuple
        with pytest.raises(FrozenInstanceError):
            movements[0].resulting_balance = 999  # type: ignore[misc]

    def test_viewer_query_is_read_only_and_does_not_touch_write_services(
        self, world: SimpleNamespace,
    ) -> None:
        _seed_sku_a(world.ledger)
        world.ledger.reset_calls()
        movements = world.query.get_sku_movements(
            world.product_a, world.sku_a, _viewer(), 5)
        assert len(movements) == 3
        # 只读查询：余额/成本未读、无写方法可触（本方法不调 costs 与维护写门禁）。
        assert world.ledger.list_calls == [(world.sku_a, 5)]

    def test_empty_history_returns_empty_tuple(self, world: SimpleNamespace) -> None:
        # sku_b 已注册归属 product_a 但无任何流水 → 空 tuple（一次 Repository 调用）。
        movements = world.query.get_sku_movements(
            world.product_a, world.sku_b, _viewer(), 10)
        assert movements == ()
        assert world.ledger.list_calls == [(world.sku_b, 10)]

    def test_limit_larger_than_history_returns_all_ascending(self, world: SimpleNamespace) -> None:
        seeded = _seed_sku_a(world.ledger)
        movements = world.query.get_sku_movements(
            world.product_a, world.sku_a, _viewer(), 100)
        assert [m.movement_id for m in movements] == [m.movement_id for m in seeded]

    def test_limit_at_fixed_max_is_accepted(self, world: SimpleNamespace) -> None:
        seeded = _seed_sku_a(world.ledger)
        movements = world.query.get_sku_movements(
            world.product_a, world.sku_a, _viewer(), MOVEMENTS_LIMIT_MAX)
        assert [m.movement_id for m in movements] == [m.movement_id for m in seeded]
        assert world.ledger.list_calls == [(world.sku_a, MOVEMENTS_LIMIT_MAX)]

    def test_limit_1_returns_only_most_recent_still_ascending(self, world: SimpleNamespace) -> None:
        _seed_sku_a(world.ledger)
        movements = world.query.get_sku_movements(
            world.product_a, world.sku_a, _viewer(), 1)
        assert [m.movement_id for m in movements] == ["mv-0003"]
        assert [m.resulting_balance for m in movements] == [8]

    def test_products_movements_are_isolated(self, world: SimpleNamespace) -> None:
        _seed_sku_a(world.ledger)
        # sku_c（product_b）无流水 → 空；不影响 product_a 结果。
        assert world.query.get_sku_movements(world.product_b, world.sku_c, _viewer(), 5) == ()
        assert world.query.get_sku_movements(world.product_a, world.sku_a, _viewer(), 5)
        assert len(world.query.get_sku_movements(world.product_a, world.sku_a, _viewer(), 5)) == 3


# --------------------------------------------------------------------------
# 授权与归属（先 READ → 归属 → Repository，恰一次）
# --------------------------------------------------------------------------


class TestSkuMovementsGuard:
    def test_no_read_capability_is_denied_before_any_io(self, world: SimpleNamespace) -> None:
        _seed_sku_a(world.ledger)
        world.ledger.reset_calls()
        with pytest.raises(PermissionDeniedError) as err:
            world.query.get_sku_movements(world.product_a, world.sku_a, _no_read(), 10)
        assert err.value.details == {"reason": "read_required"}
        assert world.ledger.list_calls == []
        assert world.registry.lookup_calls == []

    def test_invalid_context_type_fails_closed(self, world: SimpleNamespace) -> None:
        with pytest.raises(InvalidArgumentError) as err:
            world.query.get_sku_movements(  # type: ignore[arg-type]
                world.product_a, world.sku_a, "not-a-context", 10)
        assert err.value.details["reason"] == "request_invalid"
        assert world.ledger.list_calls == []

    def test_unknown_product_sku_is_stable_not_found_without_echo(self, world: SimpleNamespace) -> None:
        _seed_sku_a(world.ledger)
        with pytest.raises(NotFoundError) as err:
            world.query.get_sku_movements("p-ghost", "ZZZ-9999-STD", _viewer(), 10)
        assert err.value.details == {"field": "internal_sku", "reason": "sku_not_found"}
        _assert_no_echo(err.value, "p-ghost", "ZZZ-9999-STD", "9999")
        assert world.ledger.list_calls == []

    def test_cross_product_sku_is_rejected_before_repository_io(self, world: SimpleNamespace) -> None:
        # sku_c 属于 product_b；在 product_a 下查询 → 稳定拒绝、零 Repository 调用。
        with pytest.raises(InvalidArgumentError) as err:
            world.query.get_sku_movements(world.product_a, world.sku_c, _viewer(), 10)
        assert err.value.details == {"field": "internal_sku",
                                     "reason": "sku_product_mismatch"}
        _assert_no_echo(err.value, world.sku_c, world.product_a, world.product_b)
        assert world.ledger.list_calls == []

    def test_limit_is_required_bounded_positive_before_repository_io(self, world: SimpleNamespace) -> None:
        _seed_sku_a(world.ledger)
        world.ledger.reset_calls()
        bad_limits = [None, 0, -1, MOVEMENTS_LIMIT_MAX + 1, True, 1.5, "5", [], object()]
        for bad in bad_limits:
            with pytest.raises(InvalidArgumentError) as err:
                world.query.get_sku_movements(  # type: ignore[arg-type]
                    world.product_a, world.sku_a, _viewer(), bad)
            assert err.value.details == {"field": "limit", "reason": "limit_invalid"}
        # limit 校验在 SKU Registry IO **之前**：全部非法 limit 产生零 Registry 与
        # 零 Repository 调用（不泄露/查询归属、不触碰存储）。
        assert world.ledger.list_calls == []
        assert world.registry.lookup_calls == []


# --------------------------------------------------------------------------
# 坏依赖返回 fail-closed
# --------------------------------------------------------------------------


class TestSkuMovementsFailClosed:
    def test_registry_bad_type_fails_closed(self, world: SimpleNamespace) -> None:
        class DriftRegistry(FakeSkuRegistry):
            def get_by_internal_sku(self, internal_sku: str) -> object:
                return object()

        drift_query = InventoryQueryService(
            skus=DriftRegistry(), ledger=world.ledger, costs=world.costs)  # type: ignore[arg-type]
        with pytest.raises(InvalidStateError) as err:
            drift_query.get_sku_movements(world.product_a, world.sku_a, _viewer(), 10)
        assert err.value.details == {"field": "sku_registry", "reason": "registry_invalid"}
        assert world.ledger.list_calls == []

    def test_ledger_non_sequence_return_fails_closed(self, world: SimpleNamespace) -> None:
        _seed_sku_a(world.ledger)
        world.ledger.bad_result = object()
        with pytest.raises(InvalidStateError) as err:
            world.query.get_sku_movements(world.product_a, world.sku_a, _viewer(), 10)
        assert err.value.details == {"field": "ledger", "reason": "ledger_invalid"}

    def test_ledger_bad_element_type_fails_closed(self, world: SimpleNamespace) -> None:
        _seed_sku_a(world.ledger)
        world.ledger.bad_result = ["not-a-movement"]  # type: ignore[assignment]
        with pytest.raises(InvalidStateError) as err:
            world.query.get_sku_movements(world.product_a, world.sku_a, _viewer(), 10)
        assert err.value.details == {"field": "ledger", "reason": "ledger_invalid"}

    def test_ledger_sku_drift_fails_closed(self, world: SimpleNamespace) -> None:
        # 仓库返回属于其它 SKU 的流水 → fail-closed（不回显 SKU 值）。
        foreign = _mv(world.sku_b, MovementType.INITIAL, 0, 0, idx=9)
        world.ledger.bad_result = (foreign,)  # type: ignore[assignment]
        with pytest.raises(InvalidStateError) as err:
            world.query.get_sku_movements(world.product_a, world.sku_a, _viewer(), 10)
        assert err.value.details == {"field": "ledger", "reason": "ledger_invalid"}
        _assert_no_echo(err.value, world.sku_a, world.sku_b)


# --------------------------------------------------------------------------
# 依赖纪律 / 公共面
# --------------------------------------------------------------------------


class TestSkuMovementsSurface:
    def test_fakes_conform_to_runtime_checkable_protocols(self, world: SimpleNamespace) -> None:
        assert isinstance(world.registry, SkuRegistryPort)
        assert isinstance(world.ledger, InventoryLedgerRepository)
        assert isinstance(world.costs, PurchaseCostRepository)

    def test_method_is_pure_read_only_on_query_service(self, world: SimpleNamespace) -> None:
        # 只读面：不触碰维护写门禁与写方法（服务未注入写门禁/无写方法面）。
        _seed_sku_a(world.ledger)
        world.ledger.reset_calls()
        movements = world.query.get_sku_movements(
            world.product_a, world.sku_a, _viewer(), 10)
        assert len(movements) == 3
        # 查询不产生流水、不修改余额/成本：铺底后流水数与余额不变。
        assert len(world.ledger.list_movements(world.sku_a, limit=None)) == 3  # type: ignore[arg-type]
