"""渠道占用与核对持久化。"""

from __future__ import annotations

from fixtures.history_seed import HistoryLine, HistorySample, seed_history

import datetime as dt
import sqlite3
import threading

import pytest

from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.inventory import (
    MovementType,
)
from commerce_ops.application.inventory.allocation import (
    ChannelAllocation,
    ChannelAllocationRepository,
    ChannelMutationOutcome,
    OccupancyChange,
    OccupancyChangeStatus,
    ReconcileEvidence,
    ReconciliationRepository,
    apply_outcome,
    cancel_change,
    reconcile_change,
    transition_change,
)
from commerce_ops.infrastructure.sqlite import (
    SQLiteChannelAllocationRepository,
    SQLiteDatabase,
    SQLiteInventoryLedgerRepository,
    SQLiteReconciliationRepository,
)

_SKU = "SKU-A"
_CHANNEL_A = "ml-1"
_CHANNEL_B = "ml-2"
_TS = "2026-01-01T00:00:00.000000+00:00"


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


def _seed_sku(path: str, internal_sku: str) -> None:
    """注册一个合成 SKU（v11 trigger 自动建立 0 余额开户）。"""
    conn = sqlite3.connect(path, autocommit=True)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        conn.execute(
            "INSERT INTO sku_product_allocations"
            " (product_id, product_key, product_type_key, category_code,"
            "  product_number, legacy_key, created_at)"
            " VALUES (?, ?, ?, 'ZZZZ', 1, 0, ?)",
            (f"prod-{internal_sku}", f"pkey-{internal_sku}", f"type-{internal_sku}", _TS),
        )
        conn.execute(
            "INSERT INTO sku_assignments"
            " (internal_sku, product_id, variant_id, variant_key,"
            "  variant_legacy_key, basis_json, created_at)"
            " VALUES (?, ?, ?, ?, 0, '{}', ?)",
            (internal_sku, f"prod-{internal_sku}", f"var-{internal_sku}", f"vkey-{internal_sku}", _TS),
        )
    finally:
        conn.close()


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "allocation.db")


@pytest.fixture
def db(db_path) -> SQLiteDatabase:
    database = SQLiteDatabase(db_path)
    database.migrate()
    _seed_sku(db_path, _SKU)
    return database


@pytest.fixture
def ledger(db) -> SQLiteInventoryLedgerRepository:
    return SQLiteInventoryLedgerRepository(db)


@pytest.fixture
def allocations(db) -> SQLiteChannelAllocationRepository:
    return SQLiteChannelAllocationRepository(db)


@pytest.fixture
def reconciliation(db) -> SQLiteReconciliationRepository:
    return SQLiteReconciliationRepository(db)


def _set_on_hand(ledger: SQLiteInventoryLedgerRepository, sku: str, value: int, suffix: str) -> None:
    """把 SKU 余额设到目标值（确定性 MANUAL_ADJUSTMENT；0 差额不提交）。"""
    current = ledger.get_balance(sku).on_hand
    delta = value - current
    if delta == 0:
        return
    seed_history(ledger,
        HistorySample(
            operation_id=f"op-onhand-{suffix}",
            actor_id="alice",
            reason="fixture sets on hand",
            idempotency_key=f"idem-onhand-{suffix}",
            occurred_at=_at(1),
            lines=(
                HistoryLine(
                    internal_sku=sku,
                    movement_type=MovementType.MANUAL_ADJUSTMENT,
                    quantity_delta=delta,
                ),
            ),
        )
    )


def _row_or_zero(repository: SQLiteChannelAllocationRepository, sku: str, channel: str) -> ChannelAllocation:
    row = repository.get_allocation(sku, channel)
    if row is None:
        return ChannelAllocation(
            internal_sku=sku, channel_account_key=channel, confirmed_quantity=0, unknown_exposure_quantity=0
        )
    return row


def _change(
    change_id: str,
    operation_id: str,
    channel: str,
    delta: int,
    status: OccupancyChangeStatus = OccupancyChangeStatus.DRAFT,
    sku: str = _SKU,
) -> OccupancyChange:
    return OccupancyChange(
        change_id=change_id,
        operation_id=operation_id,
        internal_sku=sku,
        channel_account_key=channel,
        quantity_delta=delta,
        status=status,
    )


def _commit_hop(
    repository: SQLiteChannelAllocationRepository, change: OccupancyChange, target: OccupancyChangeStatus
) -> OccupancyChange:
    """占用中性状态机前进一跳并原子提交（CONFIRMED/QUEUED/CANCELLED）。"""
    next_change = transition_change(change, target)
    repository.commit_change(
        next_change, _row_or_zero(repository, next_change.internal_sku, next_change.channel_account_key)
    )
    return next_change


def _to_queued(repository: SQLiteChannelAllocationRepository, change: OccupancyChange) -> OccupancyChange:
    """把 DRAFT 变更完整提交到 QUEUED（draft/confirmed/queued 三跳，均不占用）。"""
    repository.commit_change(
        change, _row_or_zero(repository, change.internal_sku, change.channel_account_key)
    )
    change = _commit_hop(repository, change, OccupancyChangeStatus.CONFIRMED)
    change = _commit_hop(repository, change, OccupancyChangeStatus.QUEUED)
    return change


def _apply_and_commit(
    repository: SQLiteChannelAllocationRepository,
    change: OccupancyChange,
    outcome: ChannelMutationOutcome,
) -> tuple[OccupancyChange, ChannelAllocation]:
    """对 QUEUED 变更施加渠道结果并原子提交（结果行由当前存储行经纯函数算出）。"""
    base = _row_or_zero(repository, change.internal_sku, change.channel_account_key)
    next_change, resulting = apply_outcome(change, base, outcome)
    repository.commit_change(next_change, resulting)
    return next_change, resulting


def _history_count(db_path: str, table: str, **where: object) -> int:
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        if where:
            clause = " AND ".join(f"{key} = ?" for key in where)
            row = conn.execute(
                f"SELECT count(*) FROM {table} WHERE {clause}", tuple(where.values())
            ).fetchone()
        else:
            row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0])


def _row_statuses(db_path: str) -> list[str]:
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        rows = conn.execute(
            "SELECT status FROM occupancy_change_history ORDER BY rowid"
        ).fetchall()
        return [str(r[0]) for r in rows]
    finally:
        conn.close()


def _seed_channel_allocations(ledger, allocations, *, on_a: int, on_b: int) -> None:
    """SKU 开户并给 A/B 渠道建立 confirmed 占用。"""
    _set_on_hand(ledger, _SKU, 20, "a")
    for change_id, channel, delta in (
        ("chg-seed-a", _CHANNEL_A, on_a),
        ("chg-seed-b", _CHANNEL_B, on_b),
    ):
        if delta == 0:
            continue
        change = _change(change_id, f"op-{change_id}", channel, delta)
        change = _to_queued(allocations, change)
        _apply_and_commit(allocations, change, ChannelMutationOutcome.CONFIRMED)


def _evidence(**overrides: object) -> ReconcileEvidence:
    values: dict[str, object] = {
        "reconcile_id": "rec-1",
        "internal_sku": _SKU,
        "channel_account_key": _CHANNEL_A,
        "outcome": ChannelMutationOutcome.CONFIRMED,
        "reason": "同步确认到账",
        "actor_id": "alice",
        "occurred_at": _at(10),
    }
    values.update(overrides)
    return ReconcileEvidence(**values)  # type: ignore[arg-type]


# ------------------------------------------------------------ Protocol 与读取


def test_protocol_conformance(allocations, reconciliation) -> None:
    assert isinstance(allocations, ChannelAllocationRepository)
    assert isinstance(reconciliation, ReconciliationRepository)


def test_unknown_skus_have_no_allocations(allocations) -> None:
    assert allocations.get_allocation(_SKU, _CHANNEL_A) is None
    assert allocations.get_allocations(_SKU) == ()
    assert allocations.get_allocation("GHOST-SKU", _CHANNEL_A) is None
    for bad in ("", "  ", "SKU A", "SKU\nA", "\x01", 123, None):
        with pytest.raises(InvalidArgumentError):
            allocations.get_allocation(bad, _CHANNEL_A)  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            allocations.get_allocation(_SKU, bad)  # type: ignore[arg-type]


# ------------------------------------------------------------ 发布 / 释放 / 取消 / UNKNOWN


def test_publish_flow_commits_neutral_hops_then_confirmed_row(
    allocations, ledger, db_path
) -> None:
    _set_on_hand(ledger, _SKU, 10, "a")
    change = _change("chg-1", "op-pub-1", _CHANNEL_A, delta=5)
    # DRAFT/CONFIRMED/QUEUED 均不占用：无占用行。
    allocations.commit_change(change, _row_or_zero(allocations, _SKU, _CHANNEL_A))
    assert allocations.get_allocation(_SKU, _CHANNEL_A) is None
    change = _commit_hop(allocations, change, OccupancyChangeStatus.CONFIRMED)
    change = _commit_hop(allocations, change, OccupancyChangeStatus.QUEUED)
    assert allocations.get_allocation(_SKU, _CHANNEL_A) is None
    # 平台确认成功 → confirmed=5，行建档。
    change, resulting = _apply_and_commit(allocations, change, ChannelMutationOutcome.CONFIRMED)
    assert (resulting.confirmed_quantity, resulting.unknown_exposure_quantity) == (5, 0)
    row = allocations.get_allocation(_SKU, _CHANNEL_A)
    assert (row.confirmed_quantity, row.unknown_exposure_quantity) == (5, 0)
    # 历史四行（draft/confirmed/queued/succeeded）。
    assert _row_statuses(db_path) == ["draft", "confirmed", "queued", "succeeded"]


def test_replay_is_idempotent_and_drift_conflicts(allocations, ledger, db_path) -> None:
    _set_on_hand(ledger, _SKU, 10, "a")
    change = _change("chg-1", "op-pub-1", _CHANNEL_A, delta=5)
    change = _to_queued(allocations, change)
    _, resulting = _apply_and_commit(allocations, change, ChannelMutationOutcome.CONFIRMED)
    succeeded = _change(
        "chg-1", "op-pub-1", _CHANNEL_A, delta=5, status=OccupancyChangeStatus.SUCCEEDED
    )
    assert _history_count(db_path, "occupancy_change_history") == 4
    # 同内容重放 → 成功、不重复写。
    allocations.commit_change(succeeded, resulting)
    allocations.commit_change(succeeded, resulting)
    assert _history_count(db_path, "occupancy_change_history") == 4
    # 同键不同内容（结果行漂移）→ 稳定冲突。
    drifted = ChannelAllocation(
        internal_sku=_SKU, channel_account_key=_CHANNEL_A, confirmed_quantity=9, unknown_exposure_quantity=0
    )
    with pytest.raises(ConflictError) as exc:
        allocations.commit_change(succeeded, drifted)
    assert exc.value.details == {"reason": "change_content_mismatch"}
    assert "SKU-A" not in str(exc.value)
    # 身份漂移（同 change_id 不同 operation_id，新状态键）→ 稳定冲突。
    with pytest.raises(ConflictError) as exc:
        allocations.commit_change(
            _change(
                "chg-1", "op-other", _CHANNEL_A, delta=5, status=OccupancyChangeStatus.NEEDS_REVIEW
            ),
            _row_or_zero(allocations, _SKU, _CHANNEL_A),
        )
    assert exc.value.details == {"reason": "change_identity_mismatch"}
    # 终态（SUCCEEDED）后非法推进 → InvalidStateError。
    with pytest.raises(InvalidStateError):
        allocations.commit_change(
            _change("chg-1", "op-pub-1", _CHANNEL_A, delta=5, status=OccupancyChangeStatus.UNKNOWN),
            _row_or_zero(allocations, _SKU, _CHANNEL_A),
        )


def test_release_only_from_confirmed(allocations, ledger) -> None:
    _set_on_hand(ledger, _SKU, 10, "a")
    change = _change("chg-1", "op-pub-1", _CHANNEL_A, delta=8)
    change = _to_queued(allocations, change)
    _, row = _apply_and_commit(allocations, change, ChannelMutationOutcome.CONFIRMED)
    assert row.confirmed_quantity == 8
    # 释放 3：只释放 confirmed。
    release = _change("chg-2", "op-rel-1", _CHANNEL_A, delta=-3)
    release = _to_queued(allocations, release)
    _, row = _apply_and_commit(allocations, release, ChannelMutationOutcome.CONFIRMED)
    assert (row.confirmed_quantity, row.unknown_exposure_quantity) == (5, 0)
    # 完全释放到 0：缓存行保留 0/0（行不可删除），可继续中性提交。
    release = _change("chg-3", "op-rel-2", _CHANNEL_A, delta=-5)
    release = _to_queued(allocations, release)
    _, row = _apply_and_commit(allocations, release, ChannelMutationOutcome.CONFIRMED)
    assert (row.confirmed_quantity, row.unknown_exposure_quantity) == (0, 0)
    assert allocations.get_allocation(_SKU, _CHANNEL_A).confirmed_quantity == 0


def test_cancel_of_unsent_change_leaves_no_trace(allocations, db_path) -> None:
    change = _change("chg-c", "op-cancel-1", _CHANNEL_A, delta=5)
    allocations.commit_change(change, ChannelAllocation(_SKU, _CHANNEL_A, 0, 0))
    cancelled = cancel_change(change)
    allocations.commit_change(cancelled, ChannelAllocation(_SKU, _CHANNEL_A, 0, 0))
    assert allocations.get_allocation(_SKU, _CHANNEL_A) is None
    assert _row_statuses(db_path) == ["draft", "cancelled"]
    # 重放取消提交幂等。
    allocations.commit_change(cancelled, ChannelAllocation(_SKU, _CHANNEL_A, 0, 0))
    assert _history_count(db_path, "occupancy_change_history") == 2


def test_unknown_exposure_cannot_be_cancelled_or_released(allocations, ledger) -> None:
    _set_on_hand(ledger, _SKU, 10, "a")
    change = _change("chg-u", "op-unk-1", _CHANNEL_A, delta=4)
    change = _to_queued(allocations, change)
    change, row = _apply_and_commit(allocations, change, ChannelMutationOutcome.UNKNOWN)
    assert (row.confirmed_quantity, row.unknown_exposure_quantity) == (0, 4)
    # UNKNOWN 不可经“取消”删除（状态机无该边）。
    with pytest.raises(InvalidStateError):
        allocations.commit_change(
            _change("chg-u", "op-unk-1", _CHANNEL_A, delta=4, status=OccupancyChangeStatus.CANCELLED),
            row,
        )
    # UNKNOWN 不可经普通释放删减：任何把 unknown 缩水的“成功释放”结果 → 稳定冲突。
    with pytest.raises(ConflictError) as exc:
        allocations.commit_change(
            _change("chg-u2", "op-bad-1", _CHANNEL_A, delta=-2, status=OccupancyChangeStatus.SUCCEEDED),
            ChannelAllocation(_SKU, _CHANNEL_A, 0, 2),
        )
    assert exc.value.details == {"reason": "concurrent_change"}
    # 显式对账确认 → unknown 转入 confirmed。
    change, row = reconcile_change(
        change, allocations.get_allocation(_SKU, _CHANNEL_A), ChannelMutationOutcome.CONFIRMED
    )
    allocations.commit_change(change, row)
    assert (row.confirmed_quantity, row.unknown_exposure_quantity) == (4, 0)
    # 对账仍无法确定 → NEEDS_REVIEW（占用保留、机器不自动释放）。
    change2 = _change("chg-u3", "op-unk-2", _CHANNEL_B, delta=2)
    change2 = _to_queued(allocations, change2)
    change2, row2 = _apply_and_commit(allocations, change2, ChannelMutationOutcome.UNKNOWN)
    assert row2.unknown_exposure_quantity == 2
    change2, row2 = reconcile_change(
        change2, allocations.get_allocation(_SKU, _CHANNEL_B), ChannelMutationOutcome.FAILED
    )
    allocations.commit_change(change2, row2)
    assert change2.status is OccupancyChangeStatus.NEEDS_REVIEW
    assert allocations.get_allocation(_SKU, _CHANNEL_B).unknown_exposure_quantity == 2


def test_direct_outcome_commit_is_allowed_then_terminal(allocations, ledger, db_path) -> None:
    """未记录中间跳的首提交（结果态）在效果精确时允许落库；其后按终态冻结。"""
    _set_on_hand(ledger, _SKU, 10, "a")
    succeeded = _change("chg-1", "op-1", _CHANNEL_A, delta=5, status=OccupancyChangeStatus.SUCCEEDED)
    allocations.commit_change(succeeded, ChannelAllocation(_SKU, _CHANNEL_A, 5, 0))
    assert allocations.get_allocation(_SKU, _CHANNEL_A).confirmed_quantity == 5
    # 同键重放幂等。
    allocations.commit_change(succeeded, ChannelAllocation(_SKU, _CHANNEL_A, 5, 0))
    assert _history_count(db_path, "occupancy_change_history") == 1
    # 终态后不能再推进。
    with pytest.raises(InvalidStateError):
        allocations.commit_change(
            _change("chg-1", "op-1", _CHANNEL_A, delta=5, status=OccupancyChangeStatus.FAILED),
            allocations.get_allocation(_SKU, _CHANNEL_A),
        )


# ------------------------------------------------------------ 不超分配 CAS / BLOCKED / 并发


def test_publish_cannot_exceed_on_hand(allocations, ledger) -> None:
    _set_on_hand(ledger, _SKU, 10, "a")
    change = _change("chg-1", "op-1", _CHANNEL_A, delta=10)
    change = _to_queued(allocations, change)
    _apply_and_commit(allocations, change, ChannelMutationOutcome.CONFIRMED)
    extra = _change("chg-2", "op-2", _CHANNEL_B, delta=1)
    extra = _to_queued(allocations, extra)
    with pytest.raises(ConflictError) as exc:
        _apply_and_commit(allocations, extra, ChannelMutationOutcome.CONFIRMED)
    assert exc.value.details == {"reason": "would_over_allocate"}
    # 行未被写入。
    assert allocations.get_allocation(_SKU, _CHANNEL_B) is None
    # UNKNOWN 增方向同样计入安全占用（不超 on_hand）。
    extra2 = _change("chg-3", "op-3", _CHANNEL_B, delta=2)
    extra2 = _to_queued(allocations, extra2)
    with pytest.raises(ConflictError):
        _apply_and_commit(allocations, extra2, ChannelMutationOutcome.UNKNOWN)


def test_concurrent_last_unit_race_allows_only_one_success(db_path) -> None:
    database = SQLiteDatabase(db_path)
    database.migrate()
    _seed_sku(db_path, _SKU)
    _set_on_hand(SQLiteInventoryLedgerRepository(database), _SKU, 1, "a")
    first = SQLiteChannelAllocationRepository(database)
    second = SQLiteChannelAllocationRepository(database)
    results: list[str] = []
    errors: list[Exception] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def run(repository: SQLiteChannelAllocationRepository, channel: str) -> None:
        try:
            barrier.wait(timeout=10)
            change = _change(f"chg-{channel}", f"op-{channel}", channel, delta=1)
            change = _to_queued(repository, change)
            _apply_and_commit(repository, change, ChannelMutationOutcome.CONFIRMED)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
            return
        with lock:
            results.append(channel)

    threads = [
        threading.Thread(target=run, args=(first, _CHANNEL_A)),
        threading.Thread(target=run, args=(second, _CHANNEL_B)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(results) == 1  # 竞争最后 1 件：最多一个成功
    assert len(errors) == 1
    assert isinstance(errors[0], ConflictError)
    assert errors[0].details == {"reason": "would_over_allocate"}
    winner = results[0]
    assert first.get_allocation(_SKU, winner).confirmed_quantity == 1
    assert first.get_allocation(_SKU, _CHANNEL_B if winner == _CHANNEL_A else _CHANNEL_A) is None


def test_over_alloc_cas_fails_closed_on_corrupt_balance(db_path, allocations, ledger) -> None:
    """增量提交必须读取可核对的 on_hand；余额缓存与流水不一致 → fail-closed。"""
    _set_on_hand(ledger, _SKU, 10, "a")
    change = _change("chg-1", "op-1", _CHANNEL_A, delta=5)
    change = _to_queued(allocations, change)
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.execute(
        "UPDATE inventory_balances SET on_hand = on_hand + 1"
        " WHERE internal_sku = ?",
        (_SKU,),
    )
    conn.close()
    # 中性跳不读余额；增量提交在事务内复核 on_hand 时发现余额与流水不一致 → 损坏。
    with pytest.raises(ConfigurationError) as exc_info:
        _apply_and_commit(allocations, change, ChannelMutationOutcome.CONFIRMED)
    assert exc_info.value.details == {"reason": "corrupt_stored_record"}


def test_stale_base_commit_conflicts_without_lost_update(allocations, ledger) -> None:
    _set_on_hand(ledger, _SKU, 10, "a")
    change_a = _change("chg-a", "op-a", _CHANNEL_A, delta=1)
    change_a = _to_queued(allocations, change_a)
    _apply_and_commit(allocations, change_a, ChannelMutationOutcome.CONFIRMED)
    # B 曾读过基行 (0,0)，提交时按陈旧基行给出结果 (1,0)；仓库以存储基行 (1,0)
    # 重算效果 (2,0) → 稳定冲突（不丢更新、不静默覆盖）。
    stale_resulting = ChannelAllocation(_SKU, _CHANNEL_A, 1, 0)
    with pytest.raises(ConflictError) as exc:
        allocations.commit_change(
            _change("chg-b", "op-b", _CHANNEL_A, delta=1, status=OccupancyChangeStatus.SUCCEEDED),
            stale_resulting,
        )
    assert exc.value.details == {"reason": "concurrent_change"}
    assert allocations.get_allocation(_SKU, _CHANNEL_A).confirmed_quantity == 1
    # 陈旧基行的中性提交同样冲突。
    with pytest.raises(ConflictError):
        allocations.commit_change(
            _change("chg-c", "op-c", _CHANNEL_A, delta=2, status=OccupancyChangeStatus.DRAFT),
            ChannelAllocation(_SKU, _CHANNEL_A, 0, 0),
        )


# ------------------------------------------------------------ 重分配计划


def test_evidence_append_replay_conflict_and_list_order(db_path, reconciliation) -> None:
    reconciliation.append(_evidence(reconcile_id="rec-b", occurred_at=_at(5)))
    reconciliation.append(_evidence(reconcile_id="rec-a", occurred_at=_at(5)))
    reconciliation.append(_evidence(reconcile_id="rec-c", occurred_at=_at(1)))
    # 同刻按 reconcile_id 升序、跨刻按 occurred_at 升序。
    listed = reconciliation.list(_SKU, _CHANNEL_A)
    assert [e.reconcile_id for e in listed] == ["rec-c", "rec-a", "rec-b"]
    # 同 reconcile_id 同内容重放幂等。
    reconciliation.append(_evidence(reconcile_id="rec-a", occurred_at=_at(5)))
    assert _history_count(db_path, "reconcile_evidence") == 3
    # 同 reconcile_id 异内容 → 稳定冲突。
    with pytest.raises(ConflictError) as exc:
        reconciliation.append(
            _evidence(reconcile_id="rec-a", occurred_at=_at(5), outcome=ChannelMutationOutcome.UNKNOWN)
        )
    assert exc.value.details == {"reason": "evidence_content_mismatch"}
    # 未知 SKU 拒绝；类型错误拒绝。
    with pytest.raises(InvalidStateError):
        reconciliation.append(_evidence(internal_sku="GHOST", channel_account_key=_CHANNEL_A))
    with pytest.raises(TypeError):
        reconciliation.append(object())  # type: ignore[arg-type]
    assert reconciliation.list(_SKU, "ml-9") == ()


# ------------------------------------------------------------ 读回 fail-closed（篡改）


def test_allocation_cache_tamper_fails_closed(db_path, allocations, ledger) -> None:
    _set_on_hand(ledger, _SKU, 10, "a")
    change = _change("chg-1", "op-1", _CHANNEL_A, delta=5)
    change = _to_queued(allocations, change)
    _apply_and_commit(allocations, change, ChannelMutationOutcome.CONFIRMED)
    # 直接改写缓存数量（绕过历史）→ 读侧 fail-closed，不泄露行值。
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.execute(
        "UPDATE channel_allocations SET confirmed_quantity = confirmed_quantity + 1"
        " WHERE internal_sku = ? AND channel_account_key = ?",
        (_SKU, _CHANNEL_A),
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        allocations.get_allocation(_SKU, _CHANNEL_A)
    assert exc_info.value.details == {"reason": "corrupt_stored_record"}
    assert "SKU-A" not in str(exc_info.value)
    with pytest.raises(ConfigurationError):
        allocations.get_allocations(_SKU)
    # 写侧同样在事务内复核受影响行 → fail-closed。
    with pytest.raises(ConfigurationError):
        allocations.commit_change(
            _change("chg-2", "op-2", _CHANNEL_A, delta=1, status=OccupancyChangeStatus.DRAFT),
            ChannelAllocation(_SKU, _CHANNEL_A, 0, 0),
        )


def test_history_snapshot_tamper_fails_closed(db_path, allocations, ledger) -> None:
    _set_on_hand(ledger, _SKU, 10, "a")
    change = _change("chg-1", "op-1", _CHANNEL_A, delta=5)
    change = _to_queued(allocations, change)
    _apply_and_commit(allocations, change, ChannelMutationOutcome.CONFIRMED)
    # 移除 append-only trigger 后改写历史快照 → 缓存与历史不一致 fail-closed。
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.execute("DROP TRIGGER occupancy_change_history_no_update")
    conn.execute(
        "UPDATE occupancy_change_history SET confirmed_after = confirmed_after + 1"
        " WHERE change_id = 'chg-1' AND status = 'succeeded'"
    )
    conn.close()
    with pytest.raises(ConfigurationError):
        allocations.get_allocation(_SKU, _CHANNEL_A)
    # 未迁移库 fail-closed（不泄漏 'no such table'）。
    fresh = SQLiteDatabase(db_path + "-fresh.db")
    with pytest.raises(ConfigurationError) as exc_info:
        SQLiteChannelAllocationRepository(fresh).get_allocation(_SKU, _CHANNEL_A)
    assert exc_info.value.details == {"reason": "schema_not_initialized"}


def test_repository_writes_require_registered_sku(allocations) -> None:
    with pytest.raises(InvalidStateError) as exc:
        allocations.commit_change(
            _change("chg-1", "op-1", _CHANNEL_A, delta=5, sku="GHOST"),
            ChannelAllocation("GHOST", _CHANNEL_A, 0, 0),
        )
    assert exc.value.details["reason"] == "unknown_internal_sku"
