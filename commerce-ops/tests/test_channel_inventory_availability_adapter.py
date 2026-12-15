"""S7-01h ``InventoryAvailabilityAdapter`` 定向测试（fake Repository；无 IO / 无网络）。

覆盖（对应任务验收标准；代表性正反例，不做 fuzz；全部使用内存合成只读数据源，
不访问网络/文件/渠道/正式运行态）：

- 组合规则：``available_base_units`` 精确等于既有 ``derive_availability_snapshot``
  的 ``remaining_publishable``（把 ``on_hand`` + 该 SKU 全部占用行交给冻结推导），
  覆盖无占用、已确认占用、UNKNOWN 暴露（confirmed 与 unknown 都扣除，**不只做
  on_hand - confirmed**）、超分配（BLOCKED：confirmed + unknown > on_hand → 可用
  量确定性归零、不抛异常）；返回冻结 ``InventoryAvailability``（``internal_sku``
  一致、``checked_at`` 来自一次注入时钟读取）且结构满足 ``InventoryAvailabilityPort``。
- 未知不得伪装为 0（fail-closed）：SKU 账本**未开户**（``get_balance`` 返回 None）
  → 既有安全 ``NotFoundError``（reason ``ledger_not_open``），**绝不返回 0**；已
  开户且 on_hand == 0 → 正常返回 0（两者可区分）。SKU 键形态非法（非字符串 /
  空 / 内部空白 / 控制字符）→ ``InvalidArgumentError``，且任何 Repository 零调用。
- 依赖形状错误：构造期注入缺方法/坏类型对象 → 稳定 ``InvalidArgumentError``
  （reason ``dependency_invalid``），fail-closed。
- 仓库异常纪律：仓库抛出的既有稳定 ``CommerceOpsError`` 原样透传；**其它**异常
  （携带路径/底层正文）一律包装为固定稳定 ``InvalidStateError``（reason
  ``dependency_failure``、message 静态、details 只含固定 field+reason）并经
  ``__cause__`` 保留；任何错误 str/repr/details 不含 internal_sku、路径、底层正文
  或数值。
- 存储返回违约（漂移/坏形状）fail-closed：余额行类型违约或归属漂移、占用行集合
  非序列、行类型违约、SKU 归属漂移、同渠道重复 → 稳定 ``InvalidStateError``
  （reason ``store_invalid``）。
- 只读无副作用：检查只调用 ``get_balance``/``get_allocations``；仓库写方法
  （开户/调整/占用变更等）零调用；库存余额与占用行状态前后一致；相同输入重复
  调用结果完全一致（确定性）。

只使用显式构造的 fake Repository（与既有 SQLite Repository 同构的完整方法面）；
不导入正式运行态、secrets、workspace 或渠道包；不调用网络；不写任何存储。
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import Any

import pytest

from core.v2 import (
    DEFAULT_KEY,
    ItemStatus,
    Product,
    ProductStatus,
    Style,
    Variant,
    VariantDims,
)

from commerce_ops.adapters.inventory.channel_availability import (
    InventoryAvailabilityAdapter,
)
from commerce_ops.application.channel.inventory_port import (
    InventoryAvailability,
    InventoryAvailabilityPort,
)
from commerce_ops.application.contracts.errors import (
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.contracts import RevisionMetadata
from commerce_ops.application.product.sku import (
    SkuAssignment,
    SkuGenerationBasis,
    build_internal_sku,
)
from commerce_ops.application.inventory.allocation import (
    ChannelAllocation,
    derive_availability_snapshot,
)
from commerce_ops.application.inventory.contracts import InventoryBalance

SKU = "sku-0001"
OTHER_SKU = "sku-0002"
CHANNEL_A = "ml-main-01"
CHANNEL_B = "paris-main-01"

# 稳定 reason token（与适配器实现一致；改动须同步审核）。
R_DEPENDENCY_INVALID = "dependency_invalid"
R_KEY_INVALID_TYPE = "invalid_type"
R_KEY_EMPTY = "empty"
R_KEY_CONTROL = "control_characters"
R_KEY_WHITESPACE = "whitespace"
R_LEDGER_NOT_OPEN = "ledger_not_open"
R_STORE_INVALID = "store_invalid"
R_DEPENDENCY_FAILURE = "dependency_failure"


def t(seconds: int = 0) -> dt.datetime:
    base = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    return base + dt.timedelta(seconds=seconds)


def balance(sku: str = SKU, on_hand: int = 0, revision: int = 1) -> InventoryBalance:
    return InventoryBalance(
        internal_sku=sku, on_hand=on_hand, revision=revision, updated_at=t()
    )


def allocation(
    sku: str = SKU,
    channel: str = CHANNEL_A,
    confirmed: int = 0,
    unknown: int = 0,
) -> ChannelAllocation:
    return ChannelAllocation(
        internal_sku=sku,
        channel_account_key=channel,
        confirmed_quantity=confirmed,
        unknown_exposure_quantity=unknown,
    )


def public_text(error: BaseException) -> str:
    """错误公开面（str + repr + to_public 扁平文本；用于不回显断言）。"""
    parts = [str(error), repr(error)]
    public = getattr(error, "to_public", None)
    if callable(public):
        parts.append(repr(public()))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# fake Repository（内存；与既有 SQLite Repository 同构的完整方法面）
# ---------------------------------------------------------------------------


class FakeLedger:
    """内存 ``InventoryLedgerRepository`` fake（只读；写/未用方法调用即失败）。

    记录每次调用的 ``(method, args)``；``get_balance`` 由注入的余额字典驱动（可
    注入异常模拟仓库故障）。任何非 ``get_balance`` 方法被调用都登记到 ``writes``
    并抛 ``AssertionError`` —— 适配器只读纪律的测试锚点。
    """

    def __init__(self, balances: dict[str, InventoryBalance] | None = None) -> None:
        self._balances: dict[str, InventoryBalance] = dict(balances or {})
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.raise_error: BaseException | None = None

    # ---- 只读面（适配器只用 get_balance） ----

    def get_balance(self, internal_sku: str) -> InventoryBalance | None:
        self.calls.append(("get_balance", (internal_sku,)))
        if self.raise_error is not None:
            raise self.raise_error
        return self._balances.get(internal_sku)

    # ---- 其余方法面（供 Protocol 形状；被调用即测试失败） ----

    def get_balances(self, internal_skus: Any) -> Any:
        self.calls.append(("get_balances", (internal_skus,)))
        raise AssertionError("unexpected ledger read: get_balances")

    def list_movements(self, internal_sku: str, *, limit: Any = None) -> Any:
        self.calls.append(("list_movements", (internal_sku, limit)))
        raise AssertionError("unexpected ledger read: list_movements")

    def list_movements_by_operation(self, operation_id: str) -> Any:
        self.calls.append(("list_movements_by_operation", (operation_id,)))
        raise AssertionError("unexpected ledger read: list_movements_by_operation")

    def list_movements_by_idempotency_key(self, idempotency_key: str) -> Any:
        self.calls.append(("list_movements_by_idempotency_key", (idempotency_key,)))
        raise AssertionError("unexpected ledger read: list_movements_by_idempotency_key")

    def commit_adjustment(self, request: Any) -> Any:
        self.calls.append(("commit_adjustment", (request,)))
        raise AssertionError("inventory write must not be called: commit_adjustment")

    def commit_stocktake(self, request: Any) -> Any:
        self.calls.append(("commit_stocktake", (request,)))
        raise AssertionError("inventory write must not be called: commit_stocktake")

    def commit_reclassify(self, request: Any) -> Any:
        self.calls.append(("commit_reclassify", (request,)))
        raise AssertionError("inventory write must not be called: commit_reclassify")

    def commit_reclassify_batch(self, requests: Any) -> Any:
        self.calls.append(("commit_reclassify_batch", (requests,)))
        raise AssertionError("inventory write must not be called: commit_reclassify_batch")


class FakeAllocations:
    """内存 ``ChannelAllocationRepository`` fake（只读；写/未用方法调用即失败）。

    ``get_allocations`` 由注入的按 SKU 占用行字典驱动（保持注入顺序）；其余方法
    被调用即登记并抛 ``AssertionError``（写纪律测试锚点）。
    """

    def __init__(self, rows: dict[str, list[ChannelAllocation]] | None = None) -> None:
        self._rows: dict[str, list[ChannelAllocation]] = {
            sku: list(items) for sku, items in (rows or {}).items()
        }
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.raise_error: BaseException | None = None

    def get_allocations(self, internal_sku: str) -> Any:
        self.calls.append(("get_allocations", (internal_sku,)))
        if self.raise_error is not None:
            raise self.raise_error
        return tuple(self._rows.get(internal_sku, ()))

    def get_allocation(self, internal_sku: str, channel_account_key: str) -> Any:
        self.calls.append(("get_allocation", (internal_sku, channel_account_key)))
        raise AssertionError("unexpected allocation read: get_allocation")

    def commit_change(self, change: Any, resulting: Any) -> Any:
        self.calls.append(("commit_change", (change, resulting)))
        raise AssertionError("allocation write must not be called: commit_change")


class RowsOverrideAllocations(FakeAllocations):
    """把 ``get_allocations`` 返回值替换为注入值（存储违约场景用）。"""

    def __init__(self, value: Any) -> None:
        super().__init__()
        self._value = value

    def get_allocations(self, internal_sku: str) -> Any:  # type: ignore[override]
        self.calls.append(("get_allocations", (internal_sku,)))
        if self.raise_error is not None:
            raise self.raise_error
        return self._value


def make_adapter(
    ledger: FakeLedger,
    allocations: FakeAllocations,
    *,
    now: Any = None,
) -> InventoryAvailabilityAdapter:
    return InventoryAvailabilityAdapter(
        ledger=ledger, allocations=allocations, now=now if now is not None else t
    )


def _product(*, variant_status: ItemStatus = ItemStatus.ACTIVE,
             style_status: ItemStatus = ItemStatus.ACTIVE,
             status: ProductStatus = ProductStatus.ACTIVE) -> Product:
    return Product(
        product_id="product-id-1",
        product_key="product-key-1",
        product_type_key="ai-unclassified",
        adapter_version="0.3.0",
        name="Producto sintetico",
        status=status,
        styles=(Style(
            style_id="style-id-1",
            style_key=DEFAULT_KEY,
            name="Base",
            status=style_status,
            variants=(
                Variant("variant-default", DEFAULT_KEY),
                Variant(
                    "variant-id-1",
                    "variant-key-1",
                    status=variant_status,
                    dimensions=VariantDims(color="Rojo", size="M"),
                ),
            ),
        ),),
    )


def _sku_assignment(product: Product, *, product_key: str | None = None,
                    variant_id: str = "variant-id-1",
                    variant_key: str = "variant-key-1") -> SkuAssignment:
    basis = SkuGenerationBasis(
        style_key="default", color="Rojo", color_code="ROJ", size="M", size_code="M"
    )
    return SkuAssignment(
        internal_sku=build_internal_sku("CAL", 1, basis),
        product_id=product.product_id,
        product_key=product_key or product.product_key,
        product_type_key=product.product_type_key,
        variant_id=variant_id,
        variant_key=variant_key,
        category_code="CAL",
        product_number=1,
        basis=basis,
        product_legacy_key=False,
        variant_legacy_key=False,
        assigned_at=t(),
    )


class _RevisionMetadataFake:
    def __init__(self, product_key: str, revision_id: str = "revision-1") -> None:
        self.value = RevisionMetadata(
            revision_id=revision_id,
            product_key=product_key,
            revision_number=1,
            parent_revision_id=None,
            product_sha256="a" * 64,
            media_manifest_sha256="b" * 64,
            mutation_id="mutation-1",
            changed_by="tester",
            change_reason=None,
            restored_from_revision_id=None,
        )
        self.calls: list[str] = []

    def latest(self, product_key: str) -> RevisionMetadata:
        self.calls.append(product_key)
        return self.value

    def get(self, revision_id: str) -> None:
        raise AssertionError("unexpected metadata get")

    def create(self, metadata: RevisionMetadata) -> None:
        raise AssertionError("unexpected metadata write")

    def list_for_product(self, product_key: str, *, limit: int | None = None) -> tuple[()]:
        raise AssertionError("unexpected metadata list")


class _ProductRevisionFake:
    def __init__(self, product: Product) -> None:
        self.product = product
        self.calls: list[tuple[str, str]] = []

    def get(self, product_key: str, revision_id: str) -> Product:
        self.calls.append((product_key, revision_id))
        return self.product


class _SkuRegistryFake:
    def __init__(self, assignments: dict[str, SkuAssignment] | None = None) -> None:
        self.assignments = dict(assignments or {})
        self.calls: list[str] = []

    def get_by_internal_sku(self, internal_sku: str) -> SkuAssignment | None:
        self.calls.append(internal_sku)
        return self.assignments.get(internal_sku)


def _eligibility_adapter(product: Product, assignment: SkuAssignment | None):
    ledger = FakeLedger()  # 没有任何余额行；身份校验不得依赖余额开户。
    allocations = FakeAllocations()
    metadata = _RevisionMetadataFake(product.product_key)
    products = _ProductRevisionFake(product)
    sku = build_internal_sku(
        "CAL", 1, SkuGenerationBasis(
            style_key="default", color="Rojo", color_code="ROJ", size="M", size_code="M"
        )
    )
    registry = _SkuRegistryFake({sku: assignment} if assignment is not None else {})
    adapter = InventoryAvailabilityAdapter(
        ledger=ledger,
        allocations=allocations,
        revision_metadata=metadata,
        products=products,
        sku_registry=registry,
    )
    return adapter, ledger, allocations, metadata, products, registry, sku


def test_channel_direct_sku_eligibility_uses_latest_active_product_without_inventory_reads() -> None:
    product = _product()
    assignment = _sku_assignment(product)
    adapter, ledger, allocations, metadata, products, registry, sku = _eligibility_adapter(
        product, assignment
    )

    adapter.require_product_skus(product.product_key, "revision-1", {sku})

    assert metadata.calls == [product.product_key]
    assert products.calls == [(product.product_key, "revision-1")]
    assert registry.calls == [sku]
    assert ledger.calls == []
    assert allocations.calls == []


def test_channel_direct_rejects_unknown_or_cross_product_skus() -> None:
    product = _product()
    assignment = _sku_assignment(product)
    adapter, _, _, _, _, _, sku = _eligibility_adapter(product, None)
    with pytest.raises(InvalidStateError) as unknown:
        adapter.require_product_skus(product.product_key, "revision-1", {sku})
    assert unknown.value.details["reason"] == "product_sku_mismatch"

    wrong_owner = _sku_assignment(product, product_key="another-product")
    adapter, _, _, _, _, _, sku = _eligibility_adapter(product, wrong_owner)
    with pytest.raises(InvalidStateError) as cross_product:
        adapter.require_product_skus(product.product_key, "revision-1", {sku})
    assert cross_product.value.details["reason"] == "product_sku_mismatch"


@pytest.mark.parametrize(
    ("variant_status", "style_status", "product_status"),
    [
        (ItemStatus.ARCHIVED, ItemStatus.ACTIVE, ProductStatus.ACTIVE),
        (ItemStatus.ACTIVE, ItemStatus.ACTIVE, ProductStatus.ARCHIVED),
    ],
)
def test_channel_direct_rejects_archived_product_or_variant(
    variant_status: ItemStatus,
    style_status: ItemStatus,
    product_status: ProductStatus,
) -> None:
    product = _product(
        variant_status=variant_status,
        style_status=style_status,
        status=product_status,
    )
    assignment = _sku_assignment(product)
    adapter, _, _, _, _, _, sku = _eligibility_adapter(product, assignment)

    with pytest.raises(InvalidStateError) as excinfo:
        adapter.require_product_skus(product.product_key, "revision-1", {sku})

    assert excinfo.value.details["reason"] in {
        "product_structure_invalid",
        "product_sku_mismatch",
    }


def test_channel_direct_rejects_a_plan_revision_that_is_no_longer_latest() -> None:
    product = _product()
    assignment = _sku_assignment(product)
    adapter, _, _, metadata, products, registry, sku = _eligibility_adapter(product, assignment)
    metadata.value = dataclasses.replace(metadata.value, revision_id="revision-2")

    with pytest.raises(InvalidStateError) as excinfo:
        adapter.require_product_skus(product.product_key, "revision-1", {sku})

    assert excinfo.value.details["reason"] == "product_revision_mismatch"
    assert products.calls == []
    assert registry.calls == []


# ---------------------------------------------------------------------------
# 组合规则：available == derive_availability_snapshot().remaining_publishable
# ---------------------------------------------------------------------------


def assert_matches_derive(
    result: InventoryAvailability,
    sku: str,
    on_hand: int,
    rows: tuple[ChannelAllocation, ...],
    checked_at: dt.datetime,
) -> None:
    """结果必须精确等于冻结推导的 remaining_publishable（同 on_hand + 全部占用行）。"""
    snapshot = derive_availability_snapshot(sku, on_hand, rows)
    assert isinstance(result, InventoryAvailability)
    assert result.internal_sku == sku
    assert result.available_base_units == snapshot.remaining_publishable
    assert result.checked_at == checked_at


def test_no_allocations_returns_full_on_hand() -> None:
    ledger = FakeLedger({SKU: balance(on_hand=10)})
    allocs = FakeAllocations()
    adapter = make_adapter(ledger, allocs)

    result = adapter.check_available_units(SKU)

    assert_matches_derive(result, SKU, 10, (), t())
    assert result.available_base_units == 10
    # 只读：只查询余额与占用行，未做任何写/其它读取。
    assert ledger.calls == [("get_balance", (SKU,))]
    assert allocs.calls == [("get_allocations", (SKU,))]


def test_confirmed_allocation_is_deducted() -> None:
    rows = (allocation(channel=CHANNEL_A, confirmed=3),)
    ledger = FakeLedger({SKU: balance(on_hand=10)})
    allocs = FakeAllocations({SKU: list(rows)})
    adapter = make_adapter(ledger, allocs)

    result = adapter.check_available_units(SKU)

    assert_matches_derive(result, SKU, 10, rows, t())
    assert result.available_base_units == 7


def test_unknown_exposure_is_deducted_too() -> None:
    # confirmed 0 / unknown 2：可用量 = 10 - 2 = 8（不能只做 on_hand - confirmed）。
    rows = (allocation(channel=CHANNEL_A, confirmed=0, unknown=2),)
    ledger = FakeLedger({SKU: balance(on_hand=10)})
    allocs = FakeAllocations({SKU: list(rows)})
    adapter = make_adapter(ledger, allocs)

    result = adapter.check_available_units(SKU)

    assert_matches_derive(result, SKU, 10, rows, t())
    assert result.available_base_units == 8


def test_confirmed_and_unknown_across_channels_all_deducted() -> None:
    rows = (
        allocation(channel=CHANNEL_A, confirmed=3, unknown=2),
        allocation(channel=CHANNEL_B, confirmed=1, unknown=0),
    )
    ledger = FakeLedger({SKU: balance(on_hand=10)})
    allocs = FakeAllocations({SKU: list(rows)})
    adapter = make_adapter(ledger, allocs)

    result = adapter.check_available_units(SKU)

    # 10 - (3+2) - (1+0) = 4；若只做 on_hand - confirmed 会错误得到 6。
    assert_matches_derive(result, SKU, 10, rows, t())
    assert result.available_base_units == 4


def test_over_allocation_returns_zero_without_error() -> None:
    # confirmed + unknown > on_hand（BLOCKED 存量事实）：可用量确定性归零、不抛。
    rows = (
        allocation(channel=CHANNEL_A, confirmed=3, unknown=3),
        allocation(channel=CHANNEL_B, confirmed=2, unknown=0),
    )
    ledger = FakeLedger({SKU: balance(on_hand=4)})
    allocs = FakeAllocations({SKU: list(rows)})
    adapter = make_adapter(ledger, allocs)

    result = adapter.check_available_units(SKU)

    snapshot = derive_availability_snapshot(SKU, 4, rows)
    assert snapshot.shortage > 0 and snapshot.blocked is True
    assert_matches_derive(result, SKU, 4, rows, t())
    assert result.available_base_units == 0


def test_frozen_dto_and_port_conformance() -> None:
    ledger = FakeLedger({SKU: balance(on_hand=5)})
    allocs = FakeAllocations({SKU: [allocation(channel=CHANNEL_A, confirmed=1, unknown=1)]})
    adapter = make_adapter(ledger, allocs)

    result = adapter.check_available_units(SKU)

    assert isinstance(adapter, InventoryAvailabilityPort)  # 结构满足冻结 Port
    assert dataclasses.is_dataclass(result) and result.__dataclass_params__.frozen
    assert result.available_base_units == 3
    assert result.to_public() == {
        "internal_sku": SKU,
        "available_base_units": 3,
        "checked_at": t().isoformat(),
    }
    # 冻结不可变。
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.available_base_units = 99  # type: ignore[misc]


# ---------------------------------------------------------------------------
# 未知不得伪装为 0（fail-closed）
# ---------------------------------------------------------------------------


def test_unopened_sku_fails_closed_with_not_found() -> None:
    # 账本无该 SKU 余额行（未开户）：可用性未知 —— 绝不返回 0。
    ledger = FakeLedger({})
    allocs = FakeAllocations()
    adapter = make_adapter(ledger, allocs)

    with pytest.raises(NotFoundError) as excinfo:
        adapter.check_available_units(SKU)

    error = excinfo.value
    assert error.code.value == "not_found"
    assert error.details == {"field": "internal_sku", "reason": R_LEDGER_NOT_OPEN}
    text = public_text(error)
    assert SKU not in text
    # 未开户即终止：不查询占用行、不触碰任何写方法。
    assert ledger.calls == [("get_balance", (SKU,))]
    assert allocs.calls == []


def test_opened_at_zero_returns_zero() -> None:
    # 已开户且 on_hand == 0 是确定事实：正常返回 0（与「未开户」语义可区分）。
    ledger = FakeLedger({SKU: balance(on_hand=0)})
    allocs = FakeAllocations()
    adapter = make_adapter(ledger, allocs)

    result = adapter.check_available_units(SKU)

    assert_matches_derive(result, SKU, 0, (), t())
    assert result.available_base_units == 0


@pytest.mark.parametrize(
    "bad_sku",
    [
        "",
        "   ",
        "sku two",
        "sku\u0001x",
        "sku\nx",
        123,
        None,
    ],
)
def test_malformed_sku_fails_before_any_repository_call(bad_sku: Any) -> None:
    ledger = FakeLedger({SKU: balance(on_hand=10)})
    allocs = FakeAllocations({SKU: [allocation(channel=CHANNEL_A, confirmed=1)]})
    adapter = make_adapter(ledger, allocs)

    with pytest.raises(InvalidArgumentError) as excinfo:
        adapter.check_available_units(bad_sku)  # type: ignore[arg-type]

    error = excinfo.value
    assert error.details["field"] == "internal_sku"
    assert error.details["reason"] in (
        R_KEY_INVALID_TYPE,
        R_KEY_EMPTY,
        R_KEY_WHITESPACE,
        R_KEY_CONTROL,
    )
    # 键校验先于任何 Repository IO；原始输入值不进公开面（空/纯空白键无泄漏值）。
    assert ledger.calls == []
    assert allocs.calls == []
    if isinstance(bad_sku, str) and bad_sku.strip():
        assert bad_sku.strip() not in public_text(error)


# ---------------------------------------------------------------------------
# 依赖形状错误（构造期 fail-closed）
# ---------------------------------------------------------------------------


def test_constructor_rejects_non_protocol_ledger() -> None:
    allocs = FakeAllocations()
    with pytest.raises(InvalidArgumentError) as excinfo:
        InventoryAvailabilityAdapter(ledger=object(), allocations=allocs)
    assert excinfo.value.details == {
        "field": "ledger",
        "reason": R_DEPENDENCY_INVALID,
    }
    with pytest.raises(InvalidArgumentError) as excinfo:
        InventoryAvailabilityAdapter(ledger=None, allocations=allocs)  # type: ignore[arg-type]
    assert excinfo.value.details["reason"] == R_DEPENDENCY_INVALID


def test_constructor_rejects_ledger_missing_shape_methods() -> None:
    class _PartialLedger:
        """只实现 get_balance 的残缺对象（缺其余 Repository 方法面 → 拒绝）。"""

        def get_balance(self, internal_sku: str) -> InventoryBalance | None:  # pragma: no cover
            return None

    with pytest.raises(InvalidArgumentError) as excinfo:
        InventoryAvailabilityAdapter(
            ledger=_PartialLedger(), allocations=FakeAllocations()
        )
    assert excinfo.value.details == {
        "field": "ledger",
        "reason": R_DEPENDENCY_INVALID,
    }


def test_constructor_rejects_non_protocol_allocations() -> None:
    ledger = FakeLedger({SKU: balance(on_hand=10)})
    with pytest.raises(InvalidArgumentError) as excinfo:
        InventoryAvailabilityAdapter(ledger=ledger, allocations=object())
    assert excinfo.value.details == {
        "field": "allocations",
        "reason": R_DEPENDENCY_INVALID,
    }


def test_constructor_rejects_allocations_missing_shape_methods() -> None:
    class _PartialAllocations:
        """只实现 get_allocations 的残缺对象（缺写方法面 → 拒绝）。"""

        def get_allocations(self, internal_sku: str) -> Any:  # pragma: no cover
            return ()

    with pytest.raises(InvalidArgumentError) as excinfo:
        InventoryAvailabilityAdapter(
            ledger=FakeLedger({SKU: balance(on_hand=10)}),
            allocations=_PartialAllocations(),
        )
    assert excinfo.value.details == {
        "field": "allocations",
        "reason": R_DEPENDENCY_INVALID,
    }


def test_constructor_rejects_non_callable_clock() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        InventoryAvailabilityAdapter(
            ledger=FakeLedger({SKU: balance(on_hand=10)}),
            allocations=FakeAllocations(),
            now=42,  # type: ignore[arg-type]
        )
    assert excinfo.value.details["reason"] == R_DEPENDENCY_INVALID


# ---------------------------------------------------------------------------
# 仓库异常纪律：稳定错误透传 / 未知异常安全包装（不回显路径与正文）
# ---------------------------------------------------------------------------


def test_existing_commerce_ops_error_propagates_unchanged() -> None:
    # 仓库抛出既有稳定 CommerceOpsError：原样透传（不包装、不改 message/code）。
    original = InvalidStateError(
        "the inventory ledger is unavailable",
        details={"reason": "storage_failure"},
    )
    ledger = FakeLedger({SKU: balance(on_hand=10)})
    ledger.raise_error = original
    allocs = FakeAllocations()
    adapter = make_adapter(ledger, allocs)

    with pytest.raises(InvalidStateError) as excinfo:
        adapter.check_available_units(SKU)
    assert excinfo.value is original
    assert excinfo.value.code.value == "invalid_state"
    assert excinfo.value.details == {"reason": "storage_failure"}
    # 失败发生在余额读取：不查询占用行、不触碰写面。
    assert allocs.calls == []


def test_unknown_repository_exception_is_wrapped_safely() -> None:
    raw = RuntimeError("boom at /private/tmp/mercado-ops-data/db/inventory.sqlite3")
    ledger = FakeLedger({SKU: balance(on_hand=10)})
    ledger.raise_error = raw
    allocs = FakeAllocations()
    adapter = make_adapter(ledger, allocs)

    with pytest.raises(InvalidStateError) as excinfo:
        adapter.check_available_units(SKU)

    error = excinfo.value
    assert error.details == {"field": "ledger", "reason": R_DEPENDENCY_FAILURE}
    assert error.__cause__ is raw
    text = public_text(error)
    assert "/private/tmp" not in text
    assert "boom" not in text
    assert SKU not in text


def test_unknown_allocation_repository_exception_is_wrapped_safely() -> None:
    raw = ValueError("stale row for sku-0001 from channel api")
    ledger = FakeLedger({SKU: balance(on_hand=10)})
    allocs = FakeAllocations({SKU: [allocation(channel=CHANNEL_A, confirmed=1)]})
    allocs.raise_error = raw
    adapter = make_adapter(ledger, allocs)

    with pytest.raises(InvalidStateError) as excinfo:
        adapter.check_available_units(SKU)

    error = excinfo.value
    assert error.details == {"field": "allocations", "reason": R_DEPENDENCY_FAILURE}
    assert error.__cause__ is raw
    text = public_text(error)
    assert "stale" not in text
    assert "channel api" not in text
    assert SKU not in text
    assert "sku-0001" not in text


# ---------------------------------------------------------------------------
# 存储返回违约（漂移/坏形状）fail-closed
# ---------------------------------------------------------------------------


def test_drifted_balance_row_fails_closed() -> None:
    ledger = FakeLedger({SKU: balance(sku=OTHER_SKU, on_hand=10)})
    allocs = FakeAllocations()
    adapter = make_adapter(ledger, allocs)

    with pytest.raises(InvalidStateError) as excinfo:
        adapter.check_available_units(SKU)

    assert excinfo.value.details == {"field": "ledger", "reason": R_STORE_INVALID}
    assert OTHER_SKU not in public_text(excinfo.value)
    assert allocs.calls == []


def test_non_balance_ledger_return_fails_closed() -> None:
    class _WeirdLedger(FakeLedger):
        def get_balance(self, internal_sku: str) -> Any:  # type: ignore[override]
            self.calls.append(("get_balance", (internal_sku,)))
            return "on_hand=10"

    adapter = make_adapter(_WeirdLedger(), FakeAllocations())

    with pytest.raises(InvalidStateError) as excinfo:
        adapter.check_available_units(SKU)
    assert excinfo.value.details == {"field": "ledger", "reason": R_STORE_INVALID}
    assert "on_hand=10" not in public_text(excinfo.value)


@pytest.mark.parametrize(
    "bad_rows",
    [
        "not-a-sequence",
        b"bytes",
        {"sku-0001": []},  # 非 Sequence
        7,
        [None],
        [allocation(sku=OTHER_SKU, channel=CHANNEL_A, confirmed=1)],  # 归属漂移
        [allocation(channel=CHANNEL_A, confirmed=1),
         allocation(channel=CHANNEL_A, confirmed=2)],  # 同渠道重复
    ],
)
def test_bad_allocation_rows_fail_closed(bad_rows: Any) -> None:
    ledger = FakeLedger({SKU: balance(on_hand=10)})
    allocs = RowsOverrideAllocations(bad_rows)
    adapter = make_adapter(ledger, allocs)

    with pytest.raises(InvalidStateError) as excinfo:
        adapter.check_available_units(SKU)
    error = excinfo.value
    assert error.details == {"field": "allocations", "reason": R_STORE_INVALID}
    assert SKU not in public_text(error)


def test_rows_drift_single_wrong_sku_fails_closed() -> None:
    # 只有部分行归属漂移也必须整体 fail-closed（绝不部分推导）。
    ledger = FakeLedger({SKU: balance(on_hand=10)})
    allocs = FakeAllocations(
        {
            SKU: [
                allocation(channel=CHANNEL_A, confirmed=1),
                allocation(sku=OTHER_SKU, channel=CHANNEL_B, confirmed=1),
            ]
        }
    )
    adapter = make_adapter(ledger, allocs)

    with pytest.raises(InvalidStateError) as excinfo:
        adapter.check_available_units(SKU)
    assert excinfo.value.details == {"field": "allocations", "reason": R_STORE_INVALID}


# ---------------------------------------------------------------------------
# 只读无副作用与确定性
# ---------------------------------------------------------------------------


def test_checks_do_not_mutate_inventory_or_allocations_and_are_deterministic() -> None:
    original_rows = [
        allocation(channel=CHANNEL_A, confirmed=1, unknown=1),
        allocation(channel=CHANNEL_B, confirmed=2, unknown=0),
    ]
    ledger = FakeLedger({SKU: balance(on_hand=5, revision=3)})
    allocs = FakeAllocations({SKU: list(original_rows)})
    adapter = make_adapter(ledger, allocs)

    first = adapter.check_available_units(SKU)
    second = adapter.check_available_units(SKU)

    # 确定性：同数据重复调用结果一致（数值与时间均来自同一注入时钟）。
    assert first.available_base_units == second.available_base_units == 1
    assert first.checked_at == second.checked_at == t()
    # 状态未变：余额与占用行内容前后一致。
    stored_balance = ledger._balances[SKU]
    assert stored_balance.on_hand == 5 and stored_balance.revision == 3
    assert list(allocs._rows[SKU]) == original_rows
    # 只读纪律：两次检查只发生 get_balance / get_allocations 各两次，写方法零调用。
    assert ledger.calls == [
        ("get_balance", (SKU,)),
        ("get_balance", (SKU,)),
    ]
    assert allocs.calls == [
        ("get_allocations", (SKU,)),
        ("get_allocations", (SKU,)),
    ]
    assert all(
        call[0]
        not in {
            "commit_adjustment",
            "commit_stocktake",
            "commit_reclassify",
            "commit_change",
        }
        for call in [*ledger.calls, *allocs.calls]
    )


def test_checked_at_uses_injected_clock_once() -> None:
    ledger = FakeLedger({SKU: balance(on_hand=3)})
    allocs = FakeAllocations({SKU: [allocation(channel=CHANNEL_A, confirmed=1)]})
    adapter = make_adapter(ledger, allocs, now=lambda: t(1234))

    result = adapter.check_available_units(SKU)

    assert result.checked_at == t(1234)
    assert result.to_public()["checked_at"] == t(1234).isoformat()
