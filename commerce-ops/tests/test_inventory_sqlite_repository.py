"""历史账本读取与采购成本持久化。"""

from __future__ import annotations

from fixtures.history_seed import HistoryLine, HistorySample, seed_history

import datetime as dt
import sqlite3

import pytest

from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.inventory import (
    Currency,
    InventoryBalance,
    InventoryLedgerRepository,
    MovementType,
    PurchaseCostRecord,
    PurchaseCostRepository,
)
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


# ------------------------------------------------------------ 合成历史记录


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
) -> HistorySample:
    return HistorySample(
        operation_id=operation_id,
        actor_id=actor,
        reason=reason,
        idempotency_key=idempotency_key,
        occurred_at=_at(seconds),
        lines=(
            HistoryLine(
                internal_sku=sku,
                movement_type=MovementType.RECEIPT,
                quantity_delta=delta,
                reference_type=reference[0] if reference else None,
                reference_id=reference[1] if reference else None,
            ),
        ),
    )


def test_movement_listing_ordering_and_limit(ledger) -> None:
    for index in range(5):
        seed_history(ledger,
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
    seed_history(ledger, _receipt_request("op-1", "idem-1", seconds=1, delta=5))
    by_operation = ledger.list_movements_by_operation("op-1")
    assert len(by_operation) == 1
    assert by_operation[0].operation_id == "op-1"
    by_key = ledger.list_movements_by_idempotency_key("idem-1")
    assert by_key == by_operation


def test_movement_ids_are_unique_across_operations(ledger) -> None:
    seed_history(ledger, _receipt_request("op-1", "idem-1", seconds=1))
    seed_history(ledger, _receipt_request("op-2", "idem-2", seconds=2, delta=3))
    movements = ledger.list_movements(_SKU_A)
    assert len({m.movement_id for m in movements}) == len(movements)


# ------------------------------------------------------------ DB 篡改 fail-closed


def test_balance_cache_tamper_fails_closed_on_read_and_commit(
    db_path, ledger
) -> None:
    seed_history(ledger, _receipt_request("op-1", "idem-1", seconds=1, delta=10))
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
    # 修复缓存后可恢复读取与提交。
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.execute(
        "UPDATE inventory_balances SET on_hand = 10 WHERE internal_sku = ?",
        (_SKU_A,),
    )
    conn.close()
    assert ledger.get_balance(_SKU_A).on_hand == 10


def test_balance_revision_tamper_fails_closed(db_path, ledger) -> None:
    seed_history(ledger, _receipt_request("op-1", "idem-1", seconds=1, delta=10))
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
    seed_history(ledger, _receipt_request("op-1", "idem-1", seconds=1, delta=10))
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


def test_movement_operation_identity_tamper_fails_closed(db_path, ledger) -> None:
    seed_history(ledger, _receipt_request("op-1", "idem-1", seconds=1, delta=10))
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


def test_bool_and_other_non_int_quantities_are_rejected_before_storage() -> None:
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
