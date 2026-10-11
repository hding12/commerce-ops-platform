"""SQLiteInventoryLedgerRepository / SQLitePurchaseCostRepository（S5-01B）测试。

覆盖（真实 tmp_path SQLite + 显式迁移；确定性小规模正反例，无 fuzz/随机输入）：

- 开户语义：SKU Apply（sku_assignments INSERT）后余额为 0/revision=1；未注册
  SKU 无余额（get_balance=None）；批量余额读取同序等长、空/重复拒绝。
- 三类原子提交：批量调整（receipt/manual_adjustment 多 SKU）、盘点（含 0 差额
  确认行）、重分类（成对 OUT→IN、数量守恒、同 operation 保序）；余额 revision
  单调、updated_at = 操作时间；流水与余额以流水重算一致。
- 全有或全无：任一行校验失败整批零写入（无 operation/流水/余额残留、幂等键未
  占用）；重分类 source 不足整体拒绝；INITIAL 开已开户 SKU / 未开户普通变化 /
  未注册 SKU 开户都稳定拒绝。
- 幂等与漂移：同 operation_id + idempotency_key + 内容重放返回既有结果（不追加、
  不 bump revision）；同 operation_id 内容漂移 / idempotency_key 变更 →
  ConflictError；idempotency_key 被其它 operation 占用 → IdempotencyConflictError；
  错误 message/details 不回显输入/SQL/路径。
- 读回 fail-closed：余额缓存被直接篡改（on_hand/revision/updated_at 与流水不一
  致）、流水与其 operation 身份不一致（时间被改写）→ ConfigurationError
  （corrupt_stored_record），不静默归一。
- 并发：两个 Repository 并发向同一 SKU 提交，IMMEDIATE 串行化，最终余额与流水
  完整、无丢更新。
- bool/str 等非 int 数量或金额在 API 边界一律拒绝（合同 DTO 层）；仓库方法对
  非法键/limit/请求类型稳定报错。
- 采购成本：append-only 追加、同 cost_record_id 同内容幂等/异内容冲突、current
  取显式标记行中 (created_at, cost_record_id) 字典序最新者（无标记 None、绝不返回
  0）、list 同序返回且旧行标记不被改写、limit 校验、未注册 SKU 拒绝。

本文件只用 tmp_path SQLite 与标准库线程；不读取或写入任何正式 data root /
workspace / state / secrets / 日志。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
import threading

import pytest

from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.contracts.dto import as_public
from commerce_ops.application.inventory import (
    Currency,
    InventoryAdjustmentLine,
    InventoryAdjustmentRequest,
    InventoryBalance,
    InventoryLedgerRepository,
    InventoryMovement,
    MovementType,
    PurchaseCostRecord,
    PurchaseCostRepository,
    SkuReclassifyRequest,
    StocktakeLine,
    StocktakeRequest,
)
from commerce_ops.infrastructure.sqlite import inventory_repository as inventory_repo_module
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteInventoryLedgerRepository,
    SQLitePurchaseCostRepository,
)

_SKU_A = "SKU-A"
_SKU_B = "SKU-B"
_SKU_C = "SKU-C"
_TS = "2026-01-01T00:00:00.000000+00:00"


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(
        seconds=seconds
    )


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "inventory.db")


def _seed_skus(path: str, *internal_skus: str) -> None:
    """注册合成 SKU（allocation + assignment）；v11 trigger 自动建立 0 余额开户。"""
    conn = sqlite3.connect(path, autocommit=True)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        for sku in internal_skus:
            conn.execute(
                "INSERT INTO sku_product_allocations"
                " (product_id, product_key, product_type_key, category_code,"
                "  product_number, legacy_key, created_at)"
                " VALUES (?, ?, ?, 'ZZZZ', 1, 0, ?)",
                (f"prod-{sku}", f"pkey-{sku}", f"type-{sku}", _TS),
            )
            conn.execute(
                "INSERT INTO sku_assignments"
                " (internal_sku, product_id, variant_id, variant_key,"
                "  variant_legacy_key, basis_json, created_at)"
                " VALUES (?, ?, ?, ?, 0, '{}', ?)",
                (sku, f"prod-{sku}", f"var-{sku}", f"vkey-{sku}", _TS),
            )
    finally:
        conn.close()


@pytest.fixture
def inventory_db(db_path) -> SQLiteDatabase:
    db = SQLiteDatabase(db_path)
    db.migrate()
    _seed_skus(db_path, _SKU_A, _SKU_B)
    return db


@pytest.fixture
def ledger(inventory_db) -> SQLiteInventoryLedgerRepository:
    return SQLiteInventoryLedgerRepository(inventory_db)


@pytest.fixture
def costs(inventory_db) -> SQLitePurchaseCostRepository:
    return SQLitePurchaseCostRepository(inventory_db)


def _movement_count(db_path: str, table: str) -> int:
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0])


# ------------------------------------------------------------ 开户 / 余额读取


def test_protocol_conformance(ledger, costs) -> None:
    assert isinstance(ledger, InventoryLedgerRepository)
    assert isinstance(costs, PurchaseCostRepository)


def test_assignments_open_at_zero_and_unknown_skus_have_no_balance(ledger) -> None:
    balance_a = ledger.get_balance(_SKU_A)
    assert isinstance(balance_a, InventoryBalance)
    assert (balance_a.internal_sku, balance_a.on_hand, balance_a.revision) == (
        _SKU_A,
        0,
        1,
    )
    assert balance_a.updated_at == _at(0)
    assert ledger.get_balance("UNKNOWN-SKU") is None


def test_get_balances_is_ordered_aligned_and_rejects_bad_input(ledger) -> None:
    result = ledger.get_balances([_SKU_B, "UNKNOWN-SKU", _SKU_A])
    assert [b.internal_sku if b is not None else None for b in result] == [
        _SKU_B,
        None,
        _SKU_A,
    ]
    assert [b.on_hand for b in result if b is not None] == [0, 0]
    for bad in ([], [_SKU_A, _SKU_A], "SKU-A", [_SKU_A, ""], [123]):
        with pytest.raises(InvalidArgumentError):
            ledger.get_balances(bad)  # type: ignore[arg-type]


def test_read_key_cleaning_rejects_whitespace_and_control(ledger) -> None:
    for bad in ("", "   ", "SKU A", "SKU\nA", "\x01", 123, None, b"SKU-A"):
        with pytest.raises(InvalidArgumentError):
            ledger.get_balance(bad)  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            ledger.list_movements(bad)  # type: ignore[arg-type]


# ------------------------------------------------------------ 批量调整


def _receipt_request(
    operation_id: str,
    idempotency_key: str,
    seconds: int,
    sku: str = _SKU_A,
    delta: int = 10,
    reason: str = "入库收货 GRN-1",
    actor: str = "alice",
    *,
    reference: tuple[str, str] | None = ("goods.receipt", "GRN-1"),
) -> InventoryAdjustmentRequest:
    return InventoryAdjustmentRequest(
        operation_id=operation_id,
        actor_id=actor,
        reason=reason,
        idempotency_key=idempotency_key,
        occurred_at=_at(seconds),
        lines=(
            InventoryAdjustmentLine(
                internal_sku=sku,
                movement_type=MovementType.RECEIPT,
                quantity_delta=delta,
                reference_type=reference[0] if reference else None,
                reference_id=reference[1] if reference else None,
            ),
        ),
    )


def test_commit_adjustment_appends_movements_and_updates_balance(ledger, db_path) -> None:
    result = ledger.commit_adjustment(
        _receipt_request("op-1", "idem-1", seconds=1)
    )
    assert len(result.movements) == 1
    movement = result.movements[0]
    assert isinstance(movement, InventoryMovement)
    assert movement.quantity_delta == 10
    assert movement.resulting_balance == 10
    assert movement.reference_type == "goods.receipt"
    assert movement.reference_id == "GRN-1"
    assert movement.operation_id == "op-1"
    balance = result.balances[0]
    assert (balance.on_hand, balance.revision) == (10, 2)
    assert balance.updated_at == _at(1)
    # 读回与结果一致，且余额 == 流水重算。
    assert ledger.get_balance(_SKU_A) == balance
    movements = ledger.list_movements(_SKU_A)
    assert [(m.quantity_delta, m.resulting_balance) for m in movements] == [
        (0, 0),
        (10, 10),
    ]
    assert result.movements[0].movement_id in {m.movement_id for m in movements}


def test_commit_adjustment_multi_sku_is_atomic_and_aligned(ledger) -> None:
    request = InventoryAdjustmentRequest(
        operation_id="op-multi",
        actor_id="alice",
        reason="批量入库",
        idempotency_key="idem-multi",
        occurred_at=_at(2),
        lines=(
            InventoryAdjustmentLine(
                internal_sku=_SKU_A, movement_type=MovementType.RECEIPT,
                quantity_delta=3,
            ),
            InventoryAdjustmentLine(
                internal_sku=_SKU_B, movement_type=MovementType.MANUAL_ADJUSTMENT,
                quantity_delta=5,
            ),
        ),
    )
    result = ledger.commit_adjustment(request)
    assert [m.internal_sku for m in result.movements] == [_SKU_A, _SKU_B]
    assert [m.quantity_delta for m in result.movements] == [3, 5]
    assert [b.on_hand for b in result.balances] == [3, 5]
    # 与请求行一一对应（同序）且都唯一。
    assert len({m.movement_id for m in result.movements}) == 2


def test_adjustment_batch_failure_writes_nothing(ledger, db_path) -> None:
    request = InventoryAdjustmentRequest(
        operation_id="op-bad",
        actor_id="alice",
        reason="批量调整",
        idempotency_key="idem-bad",
        occurred_at=_at(3),
        lines=(
            InventoryAdjustmentLine(
                internal_sku=_SKU_A, movement_type=MovementType.RECEIPT,
                quantity_delta=10,
            ),
            # 第二行把 A 推到负库存：整批必须零写入。
            InventoryAdjustmentLine(
                internal_sku=_SKU_B, movement_type=MovementType.MANUAL_ADJUSTMENT,
                quantity_delta=-1,
            ),
        ),
    )
    with pytest.raises(InvalidStateError) as exc_info:
        ledger.commit_adjustment(request)
    assert dict(exc_info.value.details) == {
        "field": "resulting_balance",
        "reason": "negative_balance",
    }
    assert str(exc_info.value) not in ("SKU-B", "op-bad")
    # 失败批次零写入：除两个 SKU 开户自动 operation 外无任何残留，幂等键未占用。
    assert _movement_count(db_path, "inventory_operations") == 2
    assert _movement_count(db_path, "inventory_movements") == 2
    assert ledger.get_balance(_SKU_A).on_hand == 0
    assert ledger.get_balance(_SKU_B).revision == 1
    # 修复后可重新提交（同一 idempotency 键未被占用）。
    fixed = InventoryAdjustmentRequest(
        operation_id="op-bad",
        actor_id="alice",
        reason="批量调整",
        idempotency_key="idem-bad",
        occurred_at=_at(3),
        lines=(
            InventoryAdjustmentLine(
                internal_sku=_SKU_A, movement_type=MovementType.RECEIPT,
                quantity_delta=10,
            ),
            InventoryAdjustmentLine(
                internal_sku=_SKU_B, movement_type=MovementType.RECEIPT,
                quantity_delta=1,
            ),
        ),
    )
    ledger.commit_adjustment(fixed)
    assert (ledger.get_balance(_SKU_A).on_hand, ledger.get_balance(_SKU_B).on_hand) == (
        10,
        1,
    )


def test_stale_expected_revision_rejects_entire_multi_sku_batch(ledger, db_path) -> None:
    before_operations = _movement_count(db_path, "inventory_operations")
    before_movements = _movement_count(db_path, "inventory_movements")
    request = InventoryAdjustmentRequest(
        operation_id="op-stale-batch",
        actor_id="alice",
        reason="multi SKU receipt",
        idempotency_key="idem-stale-batch",
        occurred_at=_at(1),
        lines=(
            InventoryAdjustmentLine(
                internal_sku=_SKU_A, movement_type=MovementType.RECEIPT,
                quantity_delta=3, expected_balance_revision=1,
            ),
            InventoryAdjustmentLine(
                internal_sku=_SKU_B, movement_type=MovementType.RECEIPT,
                quantity_delta=4, expected_balance_revision=0,
            ),
        ),
    )
    with pytest.raises(ConflictError) as exc:
        ledger.commit_adjustment(request)
    assert exc.value.details == {
        "field": "expected_balance_revision",
        "reason": "balance_revision_conflict",
    }
    assert _movement_count(db_path, "inventory_operations") == before_operations
    assert _movement_count(db_path, "inventory_movements") == before_movements
    assert (ledger.get_balance(_SKU_A).on_hand, ledger.get_balance(_SKU_A).revision) == (0, 1)
    assert (ledger.get_balance(_SKU_B).on_hand, ledger.get_balance(_SKU_B).revision) == (0, 1)


def test_expected_revision_fingerprint_and_idempotent_replay_precede_cas(ledger, db_path) -> None:
    def receipt(*, expected_revision: int, operation_id: str, idempotency_key: str,
                occurred_at: dt.datetime | None = None):
        return InventoryAdjustmentRequest(
            operation_id=operation_id,
            actor_id="alice",
            reason="revision checked receipt",
            idempotency_key=idempotency_key,
            occurred_at=occurred_at or _at(1),
            lines=(InventoryAdjustmentLine(
                internal_sku=_SKU_A,
                movement_type=MovementType.RECEIPT,
                quantity_delta=2,
                expected_balance_revision=expected_revision,
            ),),
        )

    original = receipt(expected_revision=1, operation_id="op-revision-replay",
                       idempotency_key="idem-revision-replay")
    first = ledger.commit_adjustment(original)
    ledger.commit_adjustment(receipt(expected_revision=2, operation_id="op-advance",
                                     idempotency_key="idem-advance"))
    count = _movement_count(db_path, "inventory_movements")
    # The Web builds occurred_at on each retry; advancing server time must still
    # replay the same committed revision-guarded body/key instead of drifting.
    assert ledger.commit_adjustment(receipt(
        expected_revision=1, operation_id="op-revision-replay",
        idempotency_key="idem-revision-replay", occurred_at=_at(90),
    )) == first
    assert _movement_count(db_path, "inventory_movements") == count
    assert ledger.get_balance(_SKU_A).revision == 3
    with pytest.raises(ConflictError) as exc:
        ledger.commit_adjustment(receipt(
            expected_revision=2,
            operation_id="op-revision-replay",
            idempotency_key="idem-revision-replay",
        ))
    assert exc.value.details == {"reason": "operation_content_mismatch"}
    assert _movement_count(db_path, "inventory_movements") == count


def test_initial_requires_unopened_and_registered_sku(ledger) -> None:
    # 已开户 SKU 不得再次 INITIAL。
    opened = InventoryAdjustmentRequest(
        operation_id="op-initial-open",
        actor_id="system",
        reason="开户",
        idempotency_key="idem-initial-open",
        occurred_at=_at(1),
        lines=(
            InventoryAdjustmentLine(
                internal_sku=_SKU_A, movement_type=MovementType.INITIAL,
                quantity_delta=0,
            ),
        ),
    )
    with pytest.raises(InvalidStateError) as exc_info:
        ledger.commit_adjustment(opened)
    assert dict(exc_info.value.details) == {
        "field": "movement_type",
        "reason": "initial_requires_no_prior",
    }
    # 未注册 SKU 不能开户（无 sku_assignments 成员）。
    unknown = InventoryAdjustmentRequest(
        operation_id="op-initial-unknown",
        actor_id="system",
        reason="开户",
        idempotency_key="idem-initial-unknown",
        occurred_at=_at(1),
        lines=(
            InventoryAdjustmentLine(
                internal_sku="NOT-REGISTERED", movement_type=MovementType.INITIAL,
                quantity_delta=0,
            ),
        ),
    )
    with pytest.raises(InvalidStateError) as exc_info:
        ledger.commit_adjustment(unknown)
    assert dict(exc_info.value.details) == {
        "field": "internal_sku",
        "reason": "unknown_internal_sku",
    }
    # 未开户 SKU 的普通变化被拒（先经 INITIAL 开户）。
    unopened_receipt = InventoryAdjustmentRequest(
        operation_id="op-receipt-unknown",
        actor_id="alice",
        reason="收货",
        idempotency_key="idem-receipt-unknown",
        occurred_at=_at(1),
        lines=(
            InventoryAdjustmentLine(
                internal_sku="NOT-REGISTERED", movement_type=MovementType.RECEIPT,
                quantity_delta=1,
            ),
        ),
    )
    with pytest.raises(InvalidStateError) as exc_info:
        ledger.commit_adjustment(unopened_receipt)
    assert dict(exc_info.value.details) == {
        "field": "prior_on_hand",
        "reason": "prior_balance_required",
    }
    # destination 未开户：先给 source 备货再重分类，destination 必须先开户。
    ledger.commit_adjustment(
        _receipt_request("op-stock", "idem-stock", seconds=2, delta=5)
    )
    request = SkuReclassifyRequest(
        operation_id="op-rc-unopen-dest",
        actor_id="carol",
        reason="重分类",
        idempotency_key="idem-rc-unopen-dest",
        occurred_at=_at(3),
        source_internal_sku=_SKU_A,
        destination_internal_sku="NOT-REGISTERED",
        quantity=1,
    )
    with pytest.raises(InvalidStateError) as exc_info:
        ledger.commit_reclassify(request)
    assert dict(exc_info.value.details) == {
        "field": "prior_on_hand",
        "reason": "prior_balance_required",
    }


# ------------------------------------------------------------ 幂等与漂移


def test_adjustment_replay_returns_existing_result_without_rewrites(
    ledger, db_path
) -> None:
    request = _receipt_request("op-1", "idem-1", seconds=1)
    first = ledger.commit_adjustment(request)
    before = _movement_count(db_path, "inventory_movements")
    assert ledger.get_balance(_SKU_A).revision == 2
    replay = ledger.commit_adjustment(request)
    assert replay == first
    # 不追加流水、不 bump revision、operation 行不重复。
    assert _movement_count(db_path, "inventory_movements") == before
    # 两个 SKU 开户自动 operation + op-1；重放不新增。
    assert _movement_count(db_path, "inventory_operations") == 3
    assert ledger.get_balance(_SKU_A).revision == 2


def test_same_operation_id_with_different_content_conflicts(ledger, db_path) -> None:
    request = _receipt_request("op-1", "idem-1", seconds=1)
    ledger.commit_adjustment(request)
    for drifted in (
        _receipt_request("op-1", "idem-1", seconds=1, delta=99),
        _receipt_request("op-1", "idem-1", seconds=2),
        _receipt_request("op-1", "idem-1", seconds=1, reason="别的理由"),
        _receipt_request("op-1", "idem-1", seconds=1, actor="bob"),
    ):
        with pytest.raises(ConflictError) as exc_info:
            ledger.commit_adjustment(drifted)
        assert dict(exc_info.value.details) == {
            "reason": "operation_content_mismatch"
        }
        assert "op-1" not in str(exc_info.value)
    # 同 operation_id 但 idempotency_key 被改 → 独立稳定原因。
    with pytest.raises(ConflictError) as exc_info:
        ledger.commit_adjustment(_receipt_request("op-1", "idem-other", seconds=1))
    assert dict(exc_info.value.details) == {
        "reason": "operation_idempotency_mismatch"
    }
    assert _movement_count(db_path, "inventory_movements") == 3  # 开户两行 + 原提交


def test_idempotency_key_occupied_by_another_operation(ledger) -> None:
    ledger.commit_adjustment(_receipt_request("op-1", "idem-shared", seconds=1))
    other = _receipt_request("op-2", "idem-shared", seconds=2)
    with pytest.raises(IdempotencyConflictError) as exc_info:
        ledger.commit_adjustment(other)
    assert dict(exc_info.value.details) == {"reason": "idempotency_key_in_use"}


def test_commit_methods_require_typed_requests(ledger) -> None:
    with pytest.raises(TypeError):
        ledger.commit_adjustment(object())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ledger.commit_stocktake(object())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ledger.commit_reclassify(object())  # type: ignore[arg-type]


# ------------------------------------------------------------ 盘点


def test_stocktake_derives_delta_and_records_zero_delta_confirmation(
    ledger, db_path
) -> None:
    ledger.commit_adjustment(_receipt_request("op-1", "idem-1", seconds=1, delta=10))
    # 盘到 7：差额 -3。
    stocktake = StocktakeRequest(
        operation_id="op-st-1",
        actor_id="bob",
        reason="月度盘点",
        idempotency_key="idem-st-1",
        occurred_at=_at(2),
        lines=(StocktakeLine(internal_sku=_SKU_A, counted_on_hand=7),),
    )
    result = ledger.commit_stocktake(stocktake)
    assert result.movements[0].quantity_delta == -3
    assert result.movements[0].resulting_balance == 7
    assert result.balances[0].on_hand == 7
    # 0 差额确认行同样落流水（审计可追溯）。
    confirm = StocktakeRequest(
        operation_id="op-st-2",
        actor_id="bob",
        reason="盘点复核一致",
        idempotency_key="idem-st-2",
        occurred_at=_at(3),
        lines=(StocktakeLine(internal_sku=_SKU_A, counted_on_hand=7),),
    )
    confirm_result = ledger.commit_stocktake(confirm)
    assert confirm_result.movements[0].quantity_delta == 0
    deltas = [m.quantity_delta for m in ledger.list_movements(_SKU_A)]
    assert deltas == [0, 10, -3, 0]
    assert ledger.get_balance(_SKU_A).on_hand == 7
    # 盘点重放幂等。
    assert ledger.commit_stocktake(confirm) == confirm_result


def test_stocktake_rejects_unopened_sku_and_whole_batch_fails(ledger, db_path) -> None:
    request = StocktakeRequest(
        operation_id="op-st-bad",
        actor_id="bob",
        reason="盘点",
        idempotency_key="idem-st-bad",
        occurred_at=_at(1),
        lines=(
            StocktakeLine(internal_sku="NOT-REGISTERED", counted_on_hand=1),
            StocktakeLine(internal_sku=_SKU_A, counted_on_hand=2),
        ),
    )
    with pytest.raises(InvalidStateError) as exc_info:
        ledger.commit_stocktake(request)
    assert dict(exc_info.value.details) == {
        "field": "prior_on_hand",
        "reason": "prior_balance_required",
    }
    assert _movement_count(db_path, "inventory_operations") == 2
    assert ledger.get_balance(_SKU_A).revision == 1
    # 未开户 SKU 单独盘点同样拒绝（未注册与已注册未开户一致：先 INITIAL）。
    single = StocktakeRequest(
        operation_id="op-st-single",
        actor_id="bob",
        reason="盘点",
        idempotency_key="idem-st-single",
        occurred_at=_at(1),
        lines=(StocktakeLine(internal_sku="NOT-REGISTERED", counted_on_hand=1),),
    )
    with pytest.raises(InvalidStateError):
        ledger.commit_stocktake(single)


# ------------------------------------------------------------ 重分类


def test_reclassify_conserves_quantity_and_orders_out_before_in(
    ledger, db_path
) -> None:
    ledger.commit_adjustment(_receipt_request("op-1", "idem-1", seconds=1, delta=10))
    ledger.commit_adjustment(
        _receipt_request("op-2", "idem-2", seconds=2, sku=_SKU_B, delta=4)
    )
    reclassify = SkuReclassifyRequest(
        operation_id="op-rc-1",
        actor_id="carol",
        reason="色号重分类",
        idempotency_key="idem-rc-1",
        occurred_at=_at(3),
        source_internal_sku=_SKU_A,
        destination_internal_sku=_SKU_B,
        quantity=6,
    )
    result = ledger.commit_reclassify(reclassify)
    assert result.out_movement.movement_type is MovementType.SKU_RECLASSIFY_OUT
    assert result.in_movement.movement_type is MovementType.SKU_RECLASSIFY_IN
    assert result.out_movement.quantity_delta == -6
    assert result.in_movement.quantity_delta == 6
    assert [b.on_hand for b in result.balances] == [4, 10]
    # 同 operation 读取：OUT 在 IN 前（先出后入）。
    by_op = ledger.list_movements_by_operation("op-rc-1")
    assert [m.movement_type for m in by_op] == [
        MovementType.SKU_RECLASSIFY_OUT,
        MovementType.SKU_RECLASSIFY_IN,
    ]
    assert [m.internal_sku for m in by_op] == [_SKU_A, _SKU_B]
    # 两侧数量守恒：合并 delta 为 0。
    assert sum(m.quantity_delta for m in by_op) == 0
    # 重放幂等。
    assert ledger.commit_reclassify(reclassify) == result


def test_reclassify_insufficient_source_rejected_atomically(
    ledger, db_path
) -> None:
    ledger.commit_adjustment(_receipt_request("op-1", "idem-1", seconds=1, delta=2))
    request = SkuReclassifyRequest(
        operation_id="op-rc-bad",
        actor_id="carol",
        reason="重分类",
        idempotency_key="idem-rc-bad",
        occurred_at=_at(2),
        source_internal_sku=_SKU_A,
        destination_internal_sku=_SKU_B,
        quantity=99,
    )
    with pytest.raises(InvalidStateError) as exc_info:
        ledger.commit_reclassify(request)
    assert dict(exc_info.value.details) == {
        "field": "resulting_balance",
        "reason": "negative_balance",
    }
    assert _movement_count(db_path, "inventory_movements") == 3  # 开户两行 + 收货
    assert ledger.get_balance(_SKU_A).on_hand == 2
    assert ledger.get_balance(_SKU_B).revision == 1


def test_reclassify_requires_open_source_and_destination(ledger) -> None:
    # source 未开户（未注册）→ 稳定 prior_balance_required。
    request = SkuReclassifyRequest(
        operation_id="op-rc-unopen-source",
        actor_id="carol",
        reason="重分类",
        idempotency_key="idem-rc-unopen-source",
        occurred_at=_at(1),
        source_internal_sku="NOT-REGISTERED",
        destination_internal_sku=_SKU_B,
        quantity=1,
    )
    with pytest.raises(InvalidStateError) as exc_info:
        ledger.commit_reclassify(request)
    assert dict(exc_info.value.details) == {
        "field": "prior_on_hand",
        "reason": "prior_balance_required",
    }


def test_reclassify_checks_both_balance_revisions_before_writing(ledger, db_path) -> None:
    ledger.commit_adjustment(_receipt_request("op-cas-seed", "idem-cas-seed", seconds=1, delta=5))
    for index, (source_revision, destination_revision, expected_field) in enumerate(
        ((99, 1, "expected_source_balance_revision"),
         (2, 99, "expected_destination_balance_revision")),
        start=1,
    ):
        request = SkuReclassifyRequest(
            operation_id=f"op-cas-{index}", actor_id="carol", reason="重分类",
            idempotency_key=f"idem-cas-{index}", occurred_at=_at(index + 1),
            source_internal_sku=_SKU_A, destination_internal_sku=_SKU_B,
            quantity=1, expected_source_balance_revision=source_revision,
            expected_destination_balance_revision=destination_revision,
        )
        with pytest.raises(ConflictError) as exc_info:
            ledger.commit_reclassify(request)
        assert exc_info.value.details == {
            "field": expected_field, "reason": "balance_revision_conflict",
        }
        assert ledger.get_balance(_SKU_A).on_hand == 5
        assert ledger.get_balance(_SKU_B).on_hand == 0
    assert _movement_count(db_path, "inventory_operations") == 3


def test_reclassify_batch_is_atomic_and_uses_sequential_source_revisions(
    ledger, db_path,
) -> None:
    _seed_skus(db_path, _SKU_C)
    ledger.commit_adjustment(_receipt_request("op-batch-seed", "idem-batch-seed", seconds=1, delta=5))
    first = SkuReclassifyRequest(
        operation_id="op-batch-first", actor_id="carol", reason="修正颜色 SKU",
        idempotency_key="idem-batch-first", occurred_at=_at(2),
        source_internal_sku=_SKU_A, destination_internal_sku=_SKU_B,
        quantity=2, expected_source_balance_revision=2,
        expected_destination_balance_revision=1,
    )
    later_fails = SkuReclassifyRequest(
        operation_id="op-batch-second", actor_id="carol", reason="修正颜色 SKU",
        idempotency_key="idem-batch-second", occurred_at=_at(3),
        source_internal_sku=_SKU_A, destination_internal_sku=_SKU_C,
        quantity=99, expected_source_balance_revision=3,
        expected_destination_balance_revision=1,
    )
    movements_before = _movement_count(db_path, "inventory_movements")
    operations_before = _movement_count(db_path, "inventory_operations")
    with pytest.raises(InvalidStateError):
        ledger.commit_reclassify_batch((first, later_fails))
    assert _movement_count(db_path, "inventory_movements") == movements_before
    assert _movement_count(db_path, "inventory_operations") == operations_before
    assert ledger.get_balance(_SKU_A).on_hand == 5
    assert ledger.get_balance(_SKU_B).on_hand == 0
    assert ledger.get_balance(_SKU_C).on_hand == 0


def test_reclassify_batch_replays_complete_group_with_saved_results_and_binds_order(
    ledger, db_path,
) -> None:
    _seed_skus(db_path, _SKU_C)
    ledger.commit_adjustment(_receipt_request("op-batch-seed", "idem-batch-seed", seconds=1, delta=10))
    first = SkuReclassifyRequest(
        operation_id="op-batch-first", actor_id="carol", reason="修正颜色 SKU",
        idempotency_key="idem-batch-first", occurred_at=_at(2),
        source_internal_sku=_SKU_A, destination_internal_sku=_SKU_B,
        quantity=3, expected_source_balance_revision=2,
        expected_destination_balance_revision=1,
    )
    second = SkuReclassifyRequest(
        operation_id="op-batch-second", actor_id="carol", reason="修正颜色 SKU",
        idempotency_key="idem-batch-second", occurred_at=_at(3),
        source_internal_sku=_SKU_A, destination_internal_sku=_SKU_C,
        quantity=2, expected_source_balance_revision=3,
        expected_destination_balance_revision=1,
    )
    requests = (first, second)
    committed = ledger.commit_reclassify_batch(requests)
    movement_count = _movement_count(db_path, "inventory_movements")
    later = _receipt_request(
        "op-after-batch", "idem-after-batch", seconds=4, sku=_SKU_B, delta=4
    )
    ledger.commit_adjustment(later)
    replay_requests = tuple(
        SkuReclassifyRequest(
            operation_id=item.operation_id, actor_id=item.actor_id,
            reason=item.reason, idempotency_key=item.idempotency_key,
            occurred_at=_at(20 + index), source_internal_sku=item.source_internal_sku,
            destination_internal_sku=item.destination_internal_sku,
            quantity=item.quantity,
            expected_source_balance_revision=item.expected_source_balance_revision,
            expected_destination_balance_revision=item.expected_destination_balance_revision,
        )
        for index, item in enumerate(requests)
    )
    assert ledger.commit_reclassify_batch(replay_requests) == committed
    assert [balance.on_hand for balance in committed[0].balances] == [7, 3]
    assert ledger.get_balance(_SKU_B).on_hand == 7
    assert _movement_count(db_path, "inventory_movements") == movement_count + 1
    with pytest.raises(ConflictError):
        ledger.commit_reclassify_batch(tuple(reversed(replay_requests)))
    with pytest.raises(ConflictError):
        ledger.commit_reclassify(replay_requests[0])


def test_reclassify_batch_rejects_a_partially_persisted_group(ledger, db_path) -> None:
    _seed_skus(db_path, _SKU_C)
    ledger.commit_adjustment(_receipt_request("op-partial-seed", "idem-partial-seed", seconds=1, delta=5))
    first = SkuReclassifyRequest(
        operation_id="op-partial-first", actor_id="carol", reason="修正颜色 SKU",
        idempotency_key="idem-partial-first", occurred_at=_at(2),
        source_internal_sku=_SKU_A, destination_internal_sku=_SKU_B,
        quantity=1, expected_source_balance_revision=2,
        expected_destination_balance_revision=1,
    )
    second = SkuReclassifyRequest(
        operation_id="op-partial-second", actor_id="carol", reason="修正颜色 SKU",
        idempotency_key="idem-partial-second", occurred_at=_at(3),
        source_internal_sku=_SKU_A, destination_internal_sku=_SKU_C,
        quantity=1, expected_source_balance_revision=3,
        expected_destination_balance_revision=1,
    )
    operations_before = _movement_count(db_path, "inventory_operations")
    movements_before = _movement_count(db_path, "inventory_movements")
    fingerprints = inventory_repo_module._reclassify_batch_fingerprints((first, second))
    conn = ledger._database.connect()
    try:
        with ledger._database.transaction(conn):
            ledger._commit_reclassify_locked(conn, first, fingerprints[0])
    finally:
        conn.close()
    with pytest.raises(ConflictError) as exc_info:
        ledger.commit_reclassify_batch((first, second))
    assert exc_info.value.details == {"reason": "reclassify_batch_incomplete"}
    assert _movement_count(db_path, "inventory_operations") == operations_before + 1
    assert _movement_count(db_path, "inventory_movements") == movements_before + 2
    assert ledger.get_balance(_SKU_A).on_hand == 4
    assert ledger.get_balance(_SKU_B).on_hand == 1
    assert ledger.get_balance(_SKU_C).on_hand == 0


def test_legacy_reclassify_without_revisions_keeps_historical_fingerprint(ledger) -> None:
    ledger.commit_adjustment(_receipt_request("op-legacy-seed", "idem-legacy-seed", seconds=1, delta=5))
    request = SkuReclassifyRequest(
        operation_id="op-legacy-reclassify", actor_id="carol", reason="旧版请求",
        idempotency_key="idem-legacy-reclassify", occurred_at=_at(2),
        source_internal_sku=_SKU_A, destination_internal_sku=_SKU_B, quantity=1,
    )
    committed = ledger.commit_reclassify(request)
    legacy_payload = as_public(request)
    assert isinstance(legacy_payload, dict)
    legacy_payload.pop("expected_source_balance_revision", None)
    legacy_payload.pop("expected_destination_balance_revision", None)
    canonical = json.dumps(
        legacy_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    legacy_fingerprint = hashlib.sha256(
        f"reclassify\n{canonical}".encode("utf-8")
    ).hexdigest()
    assert inventory_repo_module._operation_fingerprint("reclassify", request) == legacy_fingerprint
    assert ledger.commit_reclassify(request) == committed
# ------------------------------------------------------------ 流水读取


def test_movement_listing_ordering_and_limit(ledger) -> None:
    for index in range(5):
        ledger.commit_adjustment(
            _receipt_request(f"op-{index}", f"idem-{index}", seconds=index, delta=1)
        )
    movements = ledger.list_movements(_SKU_A)
    assert [m.quantity_delta for m in movements] == [0, 1, 1, 1, 1, 1]
    # limit 返回最近 limit 条，仍按升序。
    limited = ledger.list_movements(_SKU_A, limit=3)
    assert [m.quantity_delta for m in limited] == [1, 1, 1]
    # 升序 = 提交顺序（resulting 单调）。
    assert [m.resulting_balance for m in movements] == list(range(6))
    for bad in (0, -1, True, 2.5, "2"):
        with pytest.raises(InvalidArgumentError):
            ledger.list_movements(_SKU_A, limit=bad)  # type: ignore[arg-type]


def test_movements_by_operation_and_idempotency_key(ledger) -> None:
    assert ledger.list_movements_by_operation("op-none") == ()
    assert ledger.list_movements_by_idempotency_key("idem-none") == ()
    ledger.commit_adjustment(_receipt_request("op-1", "idem-1", seconds=1, delta=5))
    by_operation = ledger.list_movements_by_operation("op-1")
    assert len(by_operation) == 1
    assert by_operation[0].operation_id == "op-1"
    by_key = ledger.list_movements_by_idempotency_key("idem-1")
    assert by_key == by_operation


def test_movement_ids_are_unique_across_operations(ledger) -> None:
    ledger.commit_adjustment(_receipt_request("op-1", "idem-1", seconds=1))
    ledger.commit_adjustment(_receipt_request("op-2", "idem-2", seconds=2, delta=3))
    movements = ledger.list_movements(_SKU_A)
    assert len({m.movement_id for m in movements}) == len(movements)


# ------------------------------------------------------------ DB 篡改 fail-closed


def test_balance_cache_tamper_fails_closed_on_read_and_commit(
    db_path, ledger
) -> None:
    ledger.commit_adjustment(_receipt_request("op-1", "idem-1", seconds=1, delta=10))
    # 直接改写余额缓存（绕过流水）→ 读侧与写侧都必须 fail-closed。
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.execute(
        "UPDATE inventory_balances SET on_hand = on_hand + 1"
        " WHERE internal_sku = ?",
        (_SKU_A,),
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        ledger.get_balance(_SKU_A)
    assert dict(exc_info.value.details) == {"reason": "corrupt_stored_record"}
    assert "SKU-A" not in str(exc_info.value)
    with pytest.raises(ConfigurationError):
        ledger.commit_adjustment(_receipt_request("op-2", "idem-2", seconds=2))
    # 修复缓存后可恢复读取与提交。
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.execute(
        "UPDATE inventory_balances SET on_hand = 10 WHERE internal_sku = ?",
        (_SKU_A,),
    )
    conn.close()
    assert ledger.get_balance(_SKU_A).on_hand == 10


def test_balance_revision_tamper_fails_closed(db_path, ledger) -> None:
    ledger.commit_adjustment(_receipt_request("op-1", "idem-1", seconds=1, delta=10))
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.execute(
        "UPDATE inventory_balances SET revision = revision + 5"
        " WHERE internal_sku = ?",
        (_SKU_A,),
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        ledger.get_balance(_SKU_A)
    assert dict(exc_info.value.details) == {"reason": "corrupt_stored_record"}


def test_extra_movement_tamper_fails_closed(db_path, ledger) -> None:
    ledger.commit_adjustment(_receipt_request("op-1", "idem-1", seconds=1, delta=10))
    # 绕过 Repository 直接向既有 operation 追加一条流水（数量/缓存不再一致）。
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(
        "INSERT INTO inventory_movements"
        " (movement_id, operation_id, internal_sku, movement_type, quantity_delta,"
        "  resulting_balance, reason, actor_id, idempotency_key, occurred_at,"
        "  reference_type, reference_id)"
        " VALUES ('mv-tampered', 'op-1', ?, 'receipt', 1, 11, 'tampered',"
        "  'alice', 'idem-1', ?, NULL, NULL)",
        (_SKU_A, _TS),
    )
    conn.close()
    # 读侧：余额与最新流水不一致（revision 也不等于流水数）→ fail-closed。
    with pytest.raises(ConfigurationError):
        ledger.get_balance(_SKU_A)
    # 写侧同样在事务内做严格复核 → fail-closed。
    with pytest.raises(ConfigurationError):
        ledger.commit_adjustment(_receipt_request("op-2", "idem-2", seconds=2))


def test_movement_operation_identity_tamper_fails_closed(db_path, ledger) -> None:
    ledger.commit_adjustment(_receipt_request("op-1", "idem-1", seconds=1, delta=10))
    # 移除 append-only trigger 后改写流水时间，使其与其 operation 身份不一致。
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.execute("DROP TRIGGER inventory_movements_no_update")
    conn.execute(
        "UPDATE inventory_movements SET occurred_at = ?"
        " WHERE operation_id = 'op-1'",
        ("2026-01-02T00:00:00.000000+00:00",),
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        ledger.list_movements(_SKU_A)
    assert dict(exc_info.value.details) == {"reason": "corrupt_stored_record"}
    with pytest.raises(ConfigurationError):
        ledger.get_balance(_SKU_A)


# ------------------------------------------------------------ 并发


def test_concurrent_commits_serialize_without_lost_updates(db_path) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    _seed_skus(db_path, _SKU_A)
    first_repo = SQLiteInventoryLedgerRepository(db)
    second_repo = SQLiteInventoryLedgerRepository(db)
    results: list[object] = []
    errors: list[Exception] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def run(repository: SQLiteInventoryLedgerRepository, suffix: str) -> None:
        try:
            barrier.wait(timeout=10)
            result = repository.commit_adjustment(
                _receipt_request(
                    f"op-concurrent-{suffix}",
                    f"idem-concurrent-{suffix}",
                    seconds=5,
                    delta=3,
                )
            )
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
            return
        with lock:
            results.append(result)

    threads = [
        threading.Thread(target=run, args=(first_repo, "a")),
        threading.Thread(target=run, args=(second_repo, "b")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert len(results) == 2
    # 两笔都成功：余额 6、revision 3（开户 1 + 两次提交）、流水 3 条。
    balance = first_repo.get_balance(_SKU_A)
    assert balance.on_hand == 6
    assert balance.revision == 3
    movements = first_repo.list_movements(_SKU_A)
    assert [m.quantity_delta for m in movements] == [0, 3, 3]
    assert len({m.operation_id for m in movements}) == 3


# ------------------------------------------------------------ API 边界（bool/类型）


def test_bool_and_other_non_int_quantities_are_rejected_before_storage() -> None:
    # bool/str/float 等无法冒充数量进入存储：请求 DTO 构造即拒绝（合同层）。
    for bad in (True, False, "10", 10.5, None):
        with pytest.raises(InvalidArgumentError):
            InventoryAdjustmentLine(
                internal_sku=_SKU_A,
                movement_type=MovementType.RECEIPT,
                quantity_delta=bad,  # type: ignore[arg-type]
            )
    with pytest.raises(InvalidArgumentError):
        PurchaseCostRecord(
            cost_record_id="c-1", internal_sku=_SKU_A, amount=0,
            currency=Currency.CLP, effective_at=_at(0), recorded_by="alice",
            reason="r", created_at=_at(0),
        )
    with pytest.raises(InvalidArgumentError):
        PurchaseCostRecord(
            cost_record_id="c-1", internal_sku=_SKU_A, amount=True,
            currency=Currency.CLP, effective_at=_at(0), recorded_by="alice",
            reason="r", created_at=_at(0),
        )
    with pytest.raises(InvalidArgumentError):
        PurchaseCostRecord(
            cost_record_id="c-1", internal_sku=_SKU_A, amount=5000,
            currency="USD", effective_at=_at(0), recorded_by="alice",
            reason="r", created_at=_at(0),
        )
    with pytest.raises(InvalidArgumentError):
        StocktakeLine(internal_sku=_SKU_A, counted_on_hand=True)  # type: ignore[arg-type]


# ------------------------------------------------------------ 采购成本


def _cost_record(
    cost_record_id: str,
    amount: int,
    seconds: int,
    sku: str = _SKU_A,
    *,
    set_as_current: bool = False,
    recorded_by: str = "alice",
) -> PurchaseCostRecord:
    return PurchaseCostRecord(
        cost_record_id=cost_record_id,
        internal_sku=sku,
        amount=amount,
        currency=Currency.CLP,
        effective_at=_at(seconds),
        recorded_by=recorded_by,
        reason="进货成本录入",
        created_at=_at(seconds),
        receipt_reference=f"GRN-{cost_record_id}",
        set_as_current=set_as_current,
    )


def test_cost_append_is_idempotent_and_content_conflict_fails(costs, db_path) -> None:
    record = _cost_record("c-1", 5000, 1)
    appended = costs.append(record)
    assert appended == record
    # 同 id 同内容重放：返回既有记录，不重复插入。
    replay = costs.append(record)
    assert replay == record
    assert _movement_count(db_path, "purchase_cost_records") == 1
    # 同 id 异内容：稳定 ConflictError（不回显输入值）。
    drifted = _cost_record("c-1", 6000, 2)
    with pytest.raises(ConflictError) as exc_info:
        costs.append(drifted)
    assert dict(exc_info.value.details) == {
        "reason": "cost_record_content_mismatch"
    }
    assert "c-1" not in str(exc_info.value)
    assert _movement_count(db_path, "purchase_cost_records") == 1


def test_cost_current_is_latest_flagged_by_deterministic_order(costs) -> None:
    costs.append(_cost_record("c-old", 5000, 1, set_as_current=True))
    # 未标记的新记录不改变 current。
    costs.append(_cost_record("c-new-unmarked", 7000, 2))
    assert costs.current(_SKU_A).cost_record_id == "c-old"
    # 更晚的标记记录成为 current；旧标记行保持不变（append-only）。
    costs.append(_cost_record("c-new-current", 6000, 3, set_as_current=True))
    assert costs.current(_SKU_A).cost_record_id == "c-new-current"
    history = costs.list(_SKU_A)
    assert [r.cost_record_id for r in history] == [
        "c-new-current",
        "c-new-unmarked",
        "c-old",
    ]
    assert [r.set_as_current for r in history] == [True, False, True]
    # 同 created_at 时按 cost_record_id 降序打破平局。
    same_time = _cost_record("zzz-tie", 8000, 3, set_as_current=True)
    costs.append(same_time)
    assert costs.current(_SKU_A).cost_record_id == "zzz-tie"
    assert costs.list(_SKU_A)[0].cost_record_id == "zzz-tie"
    assert costs.list(_SKU_A, limit=2) == (
        costs.list(_SKU_A)[0],
        costs.list(_SKU_A)[1],
    )


def test_cost_no_flagged_record_returns_none_never_zero(costs) -> None:
    assert costs.current(_SKU_A) is None
    costs.append(_cost_record("c-unmarked", 5000, 1))
    assert costs.current(_SKU_A) is None
    # 缺失成本 = None/无记录；历史里仍保留该未标记行。
    assert [r.cost_record_id for r in costs.list(_SKU_A)] == ["c-unmarked"]


def test_cost_unknown_skus_and_limit_validation(costs, db_path) -> None:
    with pytest.raises(InvalidStateError) as exc_info:
        costs.append(_cost_record("c-1", 5000, 1, sku="NOT-REGISTERED"))
    assert dict(exc_info.value.details) == {
        "field": "internal_sku",
        "reason": "unknown_internal_sku",
    }
    # 真正未知 SKU：稳定 unknown_internal_sku，且事务零写入。
    assert _movement_count(db_path, "purchase_cost_records") == 0
    assert costs.current("NOT-REGISTERED") is None
    assert costs.list("NOT-REGISTERED") == ()
    costs.append(_cost_record("c-a", 5000, 1))
    costs.append(_cost_record("c-b", 5000, 2))
    for bad in (0, -1, True, 2.5, "2"):
        with pytest.raises(InvalidArgumentError):
            costs.list(_SKU_A, limit=bad)  # type: ignore[arg-type]
    assert len(costs.list(_SKU_A, limit=1)) == 1


def test_cost_rows_are_immutable_at_database_level(costs, db_path) -> None:
    costs.append(_cost_record("c-1", 5000, 1, set_as_current=True))
    conn = sqlite3.connect(db_path, autocommit=True)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE purchase_cost_records SET amount = 1")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM purchase_cost_records")
    conn.close()
    assert _movement_count(db_path, "purchase_cost_records") == 1
    # 追加到历史后旧行仍按原样返回（标记不被改写）。
    costs.append(_cost_record("c-2", 6000, 2, set_as_current=True))
    history = costs.list(_SKU_A)
    assert [(r.cost_record_id, r.amount, r.set_as_current) for r in history] == [
        ("c-2", 6000, True),
        ("c-1", 5000, True),
    ]


class _FailingMembershipConnection:
    """execute 代理：对 sku_assignments 成员查询注入 sqlite3.OperationalError。

    其余语句（BEGIN/ROLLBACK/既有行查询/INSERT）原样转发，模拟“成员查询这一条
    底层语句真实失败”的存储故障。
    """

    def __init__(self, inner: sqlite3.Connection) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)

    def execute(self, sql: str, parameters: object = ()) -> object:
        if "sku_assignments" in sql:
            raise sqlite3.OperationalError("injected membership query failure")
        return self._inner.execute(sql, parameters)


class _FaultInjectingDatabase(SQLiteDatabase):
    """测试专用：connect() 返回注入故障的连接（只破坏成员查询语句）。"""

    def connect(self) -> object:
        return _FailingMembershipConnection(super().connect())


def test_cost_append_storage_failure_is_not_misreported_as_unknown_sku(
    inventory_db, costs, db_path
) -> None:
    """成员查询底层故障必须映射 storage_failure，绝不静默误报 unknown_internal_sku。"""
    fault_repo = SQLitePurchaseCostRepository(
        _FaultInjectingDatabase(inventory_db.path)
    )
    record = _cost_record("c-1", 5000, 1)
    with pytest.raises(ConfigurationError) as exc_info:
        fault_repo.append(record)
    assert dict(exc_info.value.details) == {"reason": "storage_failure"}
    assert not isinstance(exc_info.value, InvalidStateError)
    assert "c-1" not in str(exc_info.value)
    # 故障发生在任何写语句之前：事务回滚、零写入（无半条成本行残留）。
    assert _movement_count(db_path, "purchase_cost_records") == 0
    # 数据库未被故障污染：正常 Repository 在同一文件上可继续干净追加。
    assert costs.append(record) == record
    assert _movement_count(db_path, "purchase_cost_records") == 1
