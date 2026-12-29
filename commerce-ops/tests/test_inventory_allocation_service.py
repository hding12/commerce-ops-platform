"""渠道占用查询服务。"""

from __future__ import annotations

import datetime as dt
import itertools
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
    ChannelAllocation,
    ChannelMutationOutcome,
    ReconcileEvidence,
)
from commerce_ops.application.inventory.allocation_service import (
    AllocationQueryService,
    SkuAllocationView,
)
from commerce_ops.application.inventory.contracts import InventoryBalance
from commerce_ops.application.product.sku import (
    SkuAllocationResult,
    SkuAssignment,
    SkuGenerationBasis,
    build_internal_sku,
)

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
    def __init__(self) -> None:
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

    def get_allocation(self, internal_sku: str, channel_account_key: str) -> ChannelAllocation | None:
        return self.rows.get((internal_sku, channel_account_key))

    def get_allocations(self, internal_sku: str) -> tuple[ChannelAllocation, ...]:
        rows = [row for (sku, _), row in sorted(self.rows.items()) if sku == internal_sku]
        return tuple(sorted(rows, key=lambda row: row.channel_account_key))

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
    return SimpleNamespace(
        registry=registry, store=store, ledger=ledger, reconciliations=reconciliations,
        gate=gate, query=query,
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

from commerce_ops.application.inventory.allocation_service import SkuAllocationDetailView
