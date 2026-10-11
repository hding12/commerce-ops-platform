"""SQLiteChannelAllocationRepository / SQLiteReconciliationRepository /
SQLiteReallocationRepository（S5-02B，migration 12）行为测试。

覆盖（真实 tmp_path SQLite + 显式迁移；确定性小规模正反例，无 fuzz）：

- 幂等与漂移：同 (change_id, status) / (plan_id, status, step_index) 且内容一致的
  重放成功且不重复写（历史行数不变）；身份/内容漂移 → 稳定 ConflictError。
- 占用语义：中性状态（DRAFT/CONFIRMED/QUEUED/CANCELLED）不建行不占库存；只有
  确认结果才改变本地 confirmed；UNKNOWN 增方向建立安全暴露量；取消未发送请求零
  影响；UNKNOWN 不可经取消/普通释放删除（只能对账确认或进入 NEEDS_REVIEW）。
- 不超分配乐观 CAS：新增/增量在事务内对 on_hand 复核；盘点/缩量造成超额后可保存
  事实（BLOCKED），但后续增量一律拒绝，减量照常；并发竞争最后库存最多一个成功；
  同渠道基于陈旧基行提交 → 稳定冲突（不丢更新、不静默覆盖）。
- 重分配：建档/批准/启动/步骤结果/对账按冻结纯函数推进，历史追加式；重启续跑
  （新实例读同一库）从已提交状态继续，不重复已确认步骤；减量 FAILED/UNKNOWN
  立即停止，不执行后续增量；终态不再接受推进。
- 对账证据：纯追加、同 reconcile_id 重放幂等/异内容冲突、list 确定性排序。
- 读回 fail-closed：缓存数量与其 writer 历史快照不一致、计划缓存与最新推进历史
  不一致、步骤被改写/静态指纹漂移 → ConfigurationError（corrupt_stored_record）。

本文件只用 tmp_path SQLite 与标准库线程；不读取或写入任何正式 data root /
workspace / state / secrets / 日志。
"""

from __future__ import annotations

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
    InventoryAdjustmentLine,
    InventoryAdjustmentRequest,
    MovementType,
    SkuReclassifyRequest,
    StocktakeLine,
    StocktakeRequest,
)
from commerce_ops.application.inventory.allocation import (
    ChannelAllocation,
    ChannelAllocationRepository,
    ChannelMutationOutcome,
    OccupancyChange,
    OccupancyChangeStatus,
    ReallocationPlan,
    ReallocationStatus,
    ReallocationStep,
    ReconcileEvidence,
    ReconciliationRepository,
    apply_outcome,
    cancel_change,
    reconcile_change,
    reconcile_reallocation_step,
    record_reallocation_step_outcome,
    transition_change,
    transition_reallocation,
)
from commerce_ops.infrastructure.sqlite import (
    SQLiteChannelAllocationRepository,
    SQLiteDatabase,
    SQLiteInventoryLedgerRepository,
    SQLiteReallocationRepository,
    SQLiteReconciliationRepository,
)
from commerce_ops.infrastructure.sqlite import inventory_repository as inventory_repo_module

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
def reallocations(db) -> SQLiteReallocationRepository:
    return SQLiteReallocationRepository(db)


@pytest.fixture
def reconciliation(db) -> SQLiteReconciliationRepository:
    return SQLiteReconciliationRepository(db)


def _set_on_hand(ledger: SQLiteInventoryLedgerRepository, sku: str, value: int, suffix: str) -> None:
    """把 SKU 余额设到目标值（确定性 MANUAL_ADJUSTMENT；0 差额不提交）。"""
    current = ledger.get_balance(sku).on_hand
    delta = value - current
    if delta == 0:
        return
    ledger.commit_adjustment(
        InventoryAdjustmentRequest(
            operation_id=f"op-onhand-{suffix}",
            actor_id="alice",
            reason="fixture sets on hand",
            idempotency_key=f"idem-onhand-{suffix}",
            occurred_at=_at(1),
            lines=(
                InventoryAdjustmentLine(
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


def _plan(
    plan_id: str,
    operation_id: str,
    *steps: ReallocationStep,
    status: ReallocationStatus = ReallocationStatus.DRAFT,
    step_index: int = 0,
) -> ReallocationPlan:
    return ReallocationPlan(
        plan_id=plan_id,
        operation_id=operation_id,
        internal_sku=_SKU,
        steps=steps,
        status=status,
        step_index=step_index,
    )


def _step(channel: str, delta: int) -> ReallocationStep:
    return ReallocationStep(channel_account_key=channel, quantity_delta=delta)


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


def test_inventory_adjustments_respect_confirmed_and_unknown_occupancy_atomically(
    allocations, ledger, db_path,
) -> None:
    _seed_channel_allocations(ledger, allocations, on_a=3, on_b=2)
    unknown = _change("chg-floor-unknown", "op-floor-unknown", _CHANNEL_A, delta=2)
    unknown = _to_queued(allocations, unknown)
    _apply_and_commit(allocations, unknown, ChannelMutationOutcome.UNKNOWN)
    # Total safety occupancy is 3 confirmed + 2 UNKNOWN on ml-1 plus 2 confirmed on ml-2.
    assert allocations.get_allocation(_SKU, _CHANNEL_A).total_exposure_quantity == 5
    assert allocations.get_allocation(_SKU, _CHANNEL_B).total_exposure_quantity == 2

    # Equality with confirmed+UNKNOWN occupancy is allowed.
    to_floor = InventoryAdjustmentRequest(
        operation_id="op-floor-equal",
        actor_id="alice",
        reason="reduce to safe floor",
        idempotency_key="idem-floor-equal",
        occurred_at=_at(2),
        lines=(InventoryAdjustmentLine(
            internal_sku=_SKU,
            movement_type=MovementType.MANUAL_ADJUSTMENT,
            quantity_delta=-13,
        ),),
    )
    equal_result = ledger.commit_adjustment(to_floor)
    assert equal_result.balances[0].on_hand == 7

    movements_before = len(ledger.list_movements(_SKU))
    operations_before = _history_count(db_path, "inventory_operations")
    for operation_id, kind in (("op-floor-issue", "issue"), ("op-floor-stocktake", "stocktake")):
        if kind == "issue":
            request = InventoryAdjustmentRequest(
                operation_id=operation_id,
                actor_id="alice",
                reason="reduce below occupied quantity",
                idempotency_key=f"idem-{operation_id}",
                occurred_at=_at(3),
                lines=(InventoryAdjustmentLine(
                    internal_sku=_SKU,
                    movement_type=MovementType.MANUAL_ADJUSTMENT,
                    quantity_delta=-1,
                ),),
            )
            commit = ledger.commit_adjustment
        else:
            request = StocktakeRequest(
                operation_id=operation_id,
                actor_id="alice",
                reason="count below occupied quantity",
                idempotency_key=f"idem-{operation_id}",
                occurred_at=_at(4),
                lines=(StocktakeLine(internal_sku=_SKU, counted_on_hand=6),),
            )
            commit = ledger.commit_stocktake
        with pytest.raises(ConflictError) as exc:
            commit(request)
        assert exc.value.details == {
            "field": "on_hand",
            "reason": "inventory_below_channel_occupancy",
        }
        assert ledger.get_balance(_SKU).on_hand == 7
        assert ledger.get_balance(_SKU).revision == equal_result.balances[0].revision
        assert len(ledger.list_movements(_SKU)) == movements_before
        assert _history_count(db_path, "inventory_operations") == operations_before


def test_reclassify_batch_respects_confirmed_and_unknown_occupancy_atomically(
    allocations, ledger, db_path,
) -> None:
    destination = "SKU-B"
    _seed_sku(db_path, destination)
    _seed_channel_allocations(ledger, allocations, on_a=3, on_b=2)
    unknown = _change("chg-reclassify-unknown", "op-reclassify-unknown", _CHANNEL_A, 2)
    unknown = _to_queued(allocations, unknown)
    _apply_and_commit(allocations, unknown, ChannelMutationOutcome.UNKNOWN)
    assert allocations.get_allocation(_SKU, _CHANNEL_A).total_exposure_quantity == 5

    request = SkuReclassifyRequest(
        operation_id="op-reclassify-below-floor", actor_id="alice",
        reason="reclassify occupied units", idempotency_key="idem-reclassify-below-floor",
        occurred_at=_at(2), source_internal_sku=_SKU,
        destination_internal_sku=destination, quantity=14,
        expected_source_balance_revision=2,
        expected_destination_balance_revision=1,
    )
    operations_before = _history_count(db_path, "inventory_operations")
    movements_before = _history_count(db_path, "inventory_movements")
    with pytest.raises(ConflictError) as exc_info:
        ledger.commit_reclassify_batch((request,))
    assert exc_info.value.details == {
        "field": "on_hand", "reason": "inventory_below_channel_occupancy",
    }
    assert ledger.get_balance(_SKU).on_hand == 20
    assert ledger.get_balance(destination).on_hand == 0
    assert _history_count(db_path, "inventory_operations") == operations_before
    assert _history_count(db_path, "inventory_movements") == movements_before


def test_concurrent_inventory_shrink_and_allocation_increase_are_serialized(db_path) -> None:
    database = SQLiteDatabase(db_path)
    database.migrate()
    _seed_sku(db_path, _SKU)
    ledger = SQLiteInventoryLedgerRepository(database)
    allocations = SQLiteChannelAllocationRepository(database)
    _seed_channel_allocations(ledger, allocations, on_a=3, on_b=2)
    _set_on_hand(ledger, _SKU, 10, "concurrent-floor")
    queued = _to_queued(
        allocations, _change("chg-floor-race", "op-floor-race", _CHANNEL_A, delta=3)
    )
    barrier = threading.Barrier(2)
    successes: list[str] = []
    conflicts: list[str] = []
    failures: list[Exception] = []
    lock = threading.Lock()

    def attempt_inventory_shrink() -> None:
        try:
            barrier.wait(timeout=10)
            ledger.commit_adjustment(InventoryAdjustmentRequest(
                operation_id="op-floor-shrink",
                actor_id="alice",
                reason="concurrent issue",
                idempotency_key="idem-floor-shrink",
                occurred_at=_at(2),
                lines=(InventoryAdjustmentLine(
                    internal_sku=_SKU,
                    movement_type=MovementType.MANUAL_ADJUSTMENT,
                    quantity_delta=-3,
                ),),
            ))
            with lock:
                successes.append("inventory")
        except ConflictError:
            with lock:
                conflicts.append("inventory")
        except Exception as exc:  # pragma: no cover - diagnostic guard
            with lock:
                failures.append(exc)

    def attempt_allocation_increase() -> None:
        try:
            barrier.wait(timeout=10)
            _apply_and_commit(allocations, queued, ChannelMutationOutcome.CONFIRMED)
            with lock:
                successes.append("allocation")
        except ConflictError:
            with lock:
                conflicts.append("allocation")
        except Exception as exc:  # pragma: no cover - diagnostic guard
            with lock:
                failures.append(exc)

    threads = [threading.Thread(target=attempt_inventory_shrink),
               threading.Thread(target=attempt_allocation_increase)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not any(thread.is_alive() for thread in threads)
    assert failures == []
    assert len(successes) == len(conflicts) == 1
    balance = ledger.get_balance(_SKU)
    occupied = sum(row.total_exposure_quantity for row in allocations.get_allocations(_SKU))
    assert balance.on_hand >= occupied


def test_occupied_inventory_cannot_be_shrunk_but_allocation_release_remains_available(
    allocations, ledger
) -> None:
    _seed_channel_allocations(ledger, allocations, on_a=8, on_b=4)
    # Inventory shrink is rejected before creating an over-allocated stored state.
    with pytest.raises(ConflictError) as exc:
        _set_on_hand(ledger, _SKU, 10, "b")
    assert exc.value.details["reason"] == "inventory_below_channel_occupancy"
    assert ledger.get_balance(_SKU).on_hand == 20
    # Channel occupancy can still be safely released through its existing workflow.
    release = _change("chg-4", "op-4", _CHANNEL_A, delta=-2)
    release = _to_queued(allocations, release)
    _, row = _apply_and_commit(allocations, release, ChannelMutationOutcome.CONFIRMED)
    assert row.confirmed_quantity == 6
    # An allocation increase above the remaining physical stock is still rejected.
    extra = _change("chg-3", "op-3", _CHANNEL_B, delta=11)
    extra = _to_queued(allocations, extra)
    with pytest.raises(ConflictError):
        _apply_and_commit(allocations, extra, ChannelMutationOutcome.CONFIRMED)


def test_receipt_can_restore_legacy_inventory_below_channel_occupancy(
    ledger, allocations, monkeypatch,
) -> None:
    _seed_channel_allocations(ledger, allocations, on_a=5, on_b=3)
    # Mimic pre-guard persisted state. A positive receipt must remain a recovery path.
    with monkeypatch.context() as patcher:
        patcher.setattr(inventory_repo_module, "_require_occupancy_floor",
                        lambda *_args: None)
        _set_on_hand(ledger, _SKU, 4, "legacy-below-floor")
    receipt = InventoryAdjustmentRequest(
        operation_id="op-restore-below-floor",
        actor_id="alice",
        reason="receive recovery stock",
        idempotency_key="idem-restore-below-floor",
        occurred_at=_at(2),
        lines=(InventoryAdjustmentLine(
            internal_sku=_SKU,
            movement_type=MovementType.RECEIPT,
            quantity_delta=2,
        ),),
    )
    result = ledger.commit_adjustment(receipt)
    assert result.balances[0].on_hand == 6
    assert sum(row.total_exposure_quantity for row in allocations.get_allocations(_SKU)) == 8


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


def _approve_and_start(reallocations: SQLiteReallocationRepository, plan: ReallocationPlan) -> ReallocationPlan:
    approved = transition_reallocation(plan, ReallocationStatus.APPROVED)
    reallocations.commit_plan_state(approved)
    starting = transition_reallocation(approved, ReallocationStatus.DECREASING)
    reallocations.commit_plan_state(starting)
    return starting


def test_reallocation_lifecycle_and_restart_resume(
    db_path, db, ledger, allocations, reallocations
) -> None:
    _seed_channel_allocations(ledger, allocations, on_a=5, on_b=3)
    plan = _plan("plan-1", "op-realloc-1", _step(_CHANNEL_A, -2), _step(_CHANNEL_B, 2))
    reallocations.create_plan(plan)
    assert reallocations.get_plan("plan-1") == plan
    # 建档重放幂等：不重复写。
    reallocations.create_plan(plan)
    assert _history_count(db_path, "reallocation_plan_history", plan_id="plan-1") == 1
    # 中性推进（批准/启动）不触碰占用行。
    starting = _approve_and_start(reallocations, plan)
    assert allocations.get_allocation(_SKU, _CHANNEL_A).confirmed_quantity == 5
    # “重启”续跑：全新 Repository 实例读同一数据库。
    restarted_reallocations = SQLiteReallocationRepository(db)
    restarted_allocations = SQLiteChannelAllocationRepository(db)
    assert restarted_reallocations.get_plan("plan-1") == starting
    # 第一步（减量）确认 → 计划推进到 INCREASING(1)、行 A=3。
    step1_plan, _ = record_reallocation_step_outcome(
        starting,
        restarted_allocations.get_allocation(_SKU, _CHANNEL_A),
        ChannelMutationOutcome.CONFIRMED,
    )
    assert (step1_plan.status, step1_plan.step_index) == (ReallocationStatus.INCREASING, 1)
    restarted_reallocations.commit_step_outcome(step1_plan, ChannelMutationOutcome.CONFIRMED)
    assert restarted_allocations.get_allocation(_SKU, _CHANNEL_A).confirmed_quantity == 3
    # 重启后重放同一已确认步骤 → 幂等、历史不变。
    before = _history_count(db_path, "reallocation_plan_history", plan_id="plan-1")
    restarted_reallocations.commit_step_outcome(step1_plan, ChannelMutationOutcome.CONFIRMED)
    assert _history_count(db_path, "reallocation_plan_history", plan_id="plan-1") == before
    # 第二步（增量）确认 → SUCCEEDED、行 B=5。
    pending = restarted_reallocations.get_plan("plan-1")
    assert (pending.status, pending.step_index) == (ReallocationStatus.INCREASING, 1)
    step2_plan, row_b = record_reallocation_step_outcome(
        pending,
        restarted_allocations.get_allocation(_SKU, _CHANNEL_B),
        ChannelMutationOutcome.CONFIRMED,
    )
    assert (step2_plan.status, step2_plan.step_index) == (ReallocationStatus.SUCCEEDED, 2)
    restarted_reallocations.commit_step_outcome(step2_plan, ChannelMutationOutcome.CONFIRMED)
    assert restarted_reallocations.get_plan("plan-1") == step2_plan
    assert restarted_allocations.get_allocation(_SKU, _CHANNEL_B).confirmed_quantity == 5
    # 终态后拒绝任何推进（同态重放除外）。
    with pytest.raises(InvalidStateError) as exc:
        restarted_reallocations.commit_step_outcome(
            _plan(
                "plan-1", "op-realloc-1", _step(_CHANNEL_A, -2), _step(_CHANNEL_B, 2),
                status=ReallocationStatus.NEEDS_REVIEW, step_index=1,
            ),
            ChannelMutationOutcome.FAILED,
        )
    assert exc.value.details["reason"] == "terminal_plan_immutable"


def test_plan_identity_drift_and_draft_only_creation(
    reallocations, ledger, allocations
) -> None:
    _seed_channel_allocations(ledger, allocations, on_a=5, on_b=3)
    plan = _plan("plan-1", "op-realloc-1", _step(_CHANNEL_A, -2), _step(_CHANNEL_B, 2))
    reallocations.create_plan(plan)
    # 同 plan_id 不同静态内容建档 → 稳定冲突。
    drifted = _plan("plan-1", "op-realloc-OTHER", _step(_CHANNEL_A, -2), _step(_CHANNEL_B, 2))
    with pytest.raises(ConflictError) as exc:
        reallocations.create_plan(drifted)
    assert exc.value.details == {"reason": "plan_content_mismatch"}
    # 非 DRAFT 建档拒绝。
    with pytest.raises(InvalidStateError):
        reallocations.create_plan(
            _plan("plan-2", "op-realloc-2", _step(_CHANNEL_A, -2), status=ReallocationStatus.APPROVED)
        )
    # 未知计划推进/步骤 → plan_not_found。
    with pytest.raises(InvalidStateError) as exc:
        reallocations.commit_plan_state(
            _plan("plan-missing", "op-x", _step(_CHANNEL_A, -2), status=ReallocationStatus.APPROVED)
        )
    assert exc.value.details["reason"] == "plan_not_found"
    with pytest.raises(InvalidStateError):
        reallocations.commit_step_outcome(
            _plan(
                "plan-missing", "op-x",
                _step(_CHANNEL_A, -2), _step(_CHANNEL_B, 2),
                status=ReallocationStatus.INCREASING, step_index=1,
            ),
            ChannelMutationOutcome.CONFIRMED,
        )


def test_decrease_failure_stops_plan_and_never_runs_increment(
    db_path, ledger, allocations, reallocations
) -> None:
    _seed_channel_allocations(ledger, allocations, on_a=5, on_b=3)
    plan = _plan("plan-fail", "op-fail-1", _step(_CHANNEL_A, -2), _step(_CHANNEL_B, 2))
    reallocations.create_plan(plan)
    starting = _approve_and_start(reallocations, plan)
    # 减量步骤 FAILED → 计划 FAILED、占用零变化（失败保留原占用）。
    failed, row_a = record_reallocation_step_outcome(
        starting, allocations.get_allocation(_SKU, _CHANNEL_A), ChannelMutationOutcome.FAILED
    )
    assert failed.status is ReallocationStatus.FAILED and failed.step_index == 0
    assert row_a.confirmed_quantity == 5
    reallocations.commit_step_outcome(failed, ChannelMutationOutcome.FAILED)
    assert allocations.get_allocation(_SKU, _CHANNEL_A).confirmed_quantity == 5
    # 后续增量步骤从未执行（终态拒绝任何推进，历史停在 failed）。
    with pytest.raises(InvalidStateError):
        reallocations.commit_step_outcome(
            _plan(
                "plan-fail", "op-fail-1", _step(_CHANNEL_A, -2), _step(_CHANNEL_B, 2),
                status=ReallocationStatus.SUCCEEDED, step_index=2,
            ),
            ChannelMutationOutcome.CONFIRMED,
        )
    assert _history_count(db_path, "reallocation_plan_history", plan_id="plan-fail") == 4
    statuses = [row[0] for row in _plan_history_rows(db_path, "plan-fail")]
    assert statuses == ["draft", "approved", "decreasing", "failed"]


def _plan_history_rows(db_path: str, plan_id: str) -> list[tuple[str, int]]:
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        rows = conn.execute(
            "SELECT status, step_index FROM reallocation_plan_history"
            " WHERE plan_id = ? ORDER BY rowid",
            (plan_id,),
        ).fetchall()
        return [(str(r[0]), int(r[1])) for r in rows]
    finally:
        conn.close()


def test_decrease_unknown_stops_then_reconcile_continues(
    db_path, db, ledger, allocations, reallocations
) -> None:
    _seed_channel_allocations(ledger, allocations, on_a=5, on_b=3)
    plan = _plan("plan-unk", "op-unk-1", _step(_CHANNEL_A, -2), _step(_CHANNEL_B, 2))
    reallocations.create_plan(plan)
    starting = _approve_and_start(reallocations, plan)
    # 减量 UNKNOWN → 立即停止（本地不变），其余步骤不执行。
    stuck, row_a = record_reallocation_step_outcome(
        starting, allocations.get_allocation(_SKU, _CHANNEL_A), ChannelMutationOutcome.UNKNOWN
    )
    assert (stuck.status, stuck.step_index) == (ReallocationStatus.UNKNOWN, 0)
    assert row_a.confirmed_quantity == 5
    reallocations.commit_step_outcome(stuck, ChannelMutationOutcome.UNKNOWN)
    # 重启续跑：仍停在 UNKNOWN；后续步骤（增量）未被写入历史。
    restarted = SQLiteReallocationRepository(db)
    assert restarted.get_plan("plan-unk") == stuck
    assert _plan_history_rows(db_path, "plan-unk")[-1] == ("unknown", 0)
    # 对账确认减量实际生效 → 继续主链到 INCREASING(1)，行 A=3。
    resumed, row_a = reconcile_reallocation_step(
        stuck, allocations.get_allocation(_SKU, _CHANNEL_A), ChannelMutationOutcome.CONFIRMED
    )
    assert (resumed.status, resumed.step_index) == (ReallocationStatus.INCREASING, 1)
    assert row_a.confirmed_quantity == 3
    restarted.commit_step_outcome(resumed, ChannelMutationOutcome.CONFIRMED)
    # 增量确认 → SUCCEEDED、行 B=5。
    pending = restarted.get_plan("plan-unk")
    step2, _ = record_reallocation_step_outcome(
        pending, allocations.get_allocation(_SKU, _CHANNEL_B), ChannelMutationOutcome.CONFIRMED
    )
    restarted.commit_step_outcome(step2, ChannelMutationOutcome.CONFIRMED)
    assert restarted.get_plan("plan-unk").status is ReallocationStatus.SUCCEEDED
    assert allocations.get_allocation(_SKU, _CHANNEL_B).confirmed_quantity == 5
    # 对账仍无法确定 → NEEDS_REVIEW（占用不变、机器不自动处理）。
    plan2 = _plan("plan-unk2", "op-unk-2", _step(_CHANNEL_B, -1))
    reallocations.create_plan(plan2)
    start2 = _approve_and_start(reallocations, plan2)
    stuck2, _ = record_reallocation_step_outcome(
        start2, allocations.get_allocation(_SKU, _CHANNEL_B), ChannelMutationOutcome.UNKNOWN
    )
    reallocations.commit_step_outcome(stuck2, ChannelMutationOutcome.UNKNOWN)
    review, row2 = reconcile_reallocation_step(
        stuck2, allocations.get_allocation(_SKU, _CHANNEL_B), ChannelMutationOutcome.UNKNOWN
    )
    assert review.status is ReallocationStatus.NEEDS_REVIEW
    assert row2.confirmed_quantity == 5
    reallocations.commit_step_outcome(review, ChannelMutationOutcome.UNKNOWN)
    assert reallocations.get_plan("plan-unk2").status is ReallocationStatus.NEEDS_REVIEW
    assert allocations.get_allocation(_SKU, _CHANNEL_B).confirmed_quantity == 5


def test_blocked_repair_reallocation_release_is_allowed(
    ledger, allocations, reallocations, monkeypatch,
) -> None:
    # Model a legacy BLOCKED state written before the inventory floor existed.
    monkeypatch.setattr(inventory_repo_module, "_require_occupancy_floor",
                        lambda *_args: None)
    _seed_channel_allocations(ledger, allocations, on_a=12, on_b=6)
    # 缩量到 10 → 占用 18 > on_hand（BLOCKED）。
    _set_on_hand(ledger, _SKU, 10, "b")
    # 修复计划：先减量拉回 on_hand 内（纯减量/先减后增的修复入口）。
    plan = _plan("plan-repair", "op-repair-1", _step(_CHANNEL_A, -8))
    reallocations.create_plan(plan)
    starting = _approve_and_start(reallocations, plan)
    step1, row = record_reallocation_step_outcome(
        starting, allocations.get_allocation(_SKU, _CHANNEL_A), ChannelMutationOutcome.CONFIRMED
    )
    assert (step1.status, step1.step_index) == (ReallocationStatus.SUCCEEDED, 1)
    reallocations.commit_step_outcome(step1, ChannelMutationOutcome.CONFIRMED)
    assert allocations.get_allocation(_SKU, _CHANNEL_A).confirmed_quantity == 4
    # BLOCKED 下普通增量（独立变更）仍然拒绝。
    extra = _change("chg-x", "op-x", _CHANNEL_B, delta=1)
    extra = _to_queued(allocations, extra)
    with pytest.raises(ConflictError):
        _apply_and_commit(allocations, extra, ChannelMutationOutcome.CONFIRMED)


def test_repair_increment_beyond_on_hand_is_rejected(
    ledger, allocations, reallocations, monkeypatch,
) -> None:
    """重分配增量若把占用推到 on_hand 之上（净减量不足）→ 提交侧 CAS 拒绝。"""
    # Model a legacy BLOCKED state written before the inventory floor existed.
    monkeypatch.setattr(inventory_repo_module, "_require_occupancy_floor",
                        lambda *_args: None)
    _seed_channel_allocations(ledger, allocations, on_a=6, on_b=2)
    # 缩减到 6：当前占用 8 > 6。计划 A -4、B +3 最终合计 7 > 6 → 增量步必须拒绝。
    _set_on_hand(ledger, _SKU, 6, "b")
    plan = _plan("plan-over", "op-over-1", _step(_CHANNEL_A, -4), _step(_CHANNEL_B, 3))
    reallocations.create_plan(plan)
    starting = _approve_and_start(reallocations, plan)
    step1, _ = record_reallocation_step_outcome(
        starting, allocations.get_allocation(_SKU, _CHANNEL_A), ChannelMutationOutcome.CONFIRMED
    )
    reallocations.commit_step_outcome(step1, ChannelMutationOutcome.CONFIRMED)
    assert allocations.get_allocation(_SKU, _CHANNEL_A).confirmed_quantity == 2
    # 增量 +3 会把合计推到 2 + (2+3) = 7 > on_hand 6 → 冲突，占用零变化。
    pending = reallocations.get_plan("plan-over")
    step2, _ = record_reallocation_step_outcome(
        pending, allocations.get_allocation(_SKU, _CHANNEL_B), ChannelMutationOutcome.CONFIRMED
    )
    with pytest.raises(ConflictError) as exc:
        reallocations.commit_step_outcome(step2, ChannelMutationOutcome.CONFIRMED)
    assert exc.value.details == {"reason": "would_over_allocate"}
    assert allocations.get_allocation(_SKU, _CHANNEL_B).confirmed_quantity == 2
    # 计划仍停在减量已确认的 INCREASING(1)（可继续人工修复）。
    assert reallocations.get_plan("plan-over").step_index == 1


# ------------------------------------------------------------ 对账证据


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


def test_plan_step_tamper_fails_closed(db_path, ledger, allocations, reallocations) -> None:
    _seed_channel_allocations(ledger, allocations, on_a=5, on_b=3)
    plan = _plan("plan-1", "op-realloc-1", _step(_CHANNEL_A, -2), _step(_CHANNEL_B, 2))
    reallocations.create_plan(plan)
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.execute("DROP TRIGGER reallocation_plan_steps_no_update")
    conn.execute(
        "UPDATE reallocation_plan_steps SET quantity_delta = -9 WHERE plan_id = 'plan-1'"
    )
    conn.close()
    # 步骤被改写 → 静态内容指纹不再一致 → fail-closed。
    with pytest.raises(ConfigurationError) as exc_info:
        reallocations.get_plan("plan-1")
    assert exc_info.value.details == {"reason": "corrupt_stored_record"}


def test_plan_cache_tamper_fails_closed(db_path, ledger, allocations, reallocations) -> None:
    _seed_channel_allocations(ledger, allocations, on_a=5, on_b=3)
    plan = _plan("plan-1", "op-realloc-1", _step(_CHANNEL_A, -2), _step(_CHANNEL_B, 2))
    reallocations.create_plan(plan)
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.execute(
        "UPDATE reallocation_plans SET status = 'approved' WHERE plan_id = 'plan-1'"
    )
    conn.close()
    # 计划缓存与最新推进历史（draft）不一致 → fail-closed。
    with pytest.raises(ConfigurationError):
        reallocations.get_plan("plan-1")


def test_repository_writes_require_registered_sku(allocations, reallocations) -> None:
    with pytest.raises(InvalidStateError) as exc:
        allocations.commit_change(
            _change("chg-1", "op-1", _CHANNEL_A, delta=5, sku="GHOST"),
            ChannelAllocation("GHOST", _CHANNEL_A, 0, 0),
        )
    assert exc.value.details["reason"] == "unknown_internal_sku"
    with pytest.raises(InvalidStateError):
        reallocations.create_plan(
            ReallocationPlan(
                plan_id="plan-1",
                operation_id="op-1",
                internal_sku="GHOST",
                steps=(_step(_CHANNEL_A, -2),),
            )
        )
