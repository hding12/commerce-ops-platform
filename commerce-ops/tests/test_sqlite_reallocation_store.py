"""SQLiteReallocationStore（S5-02C ``ReallocationStore`` 统一 SQLite 实现）行为测试。

覆盖（真实 tmp_path SQLite + 显式迁移；确定性小规模正反例，无 fuzz）：

- 结构：九个方法通过 runtime ``ReallocationStore`` Protocol；构造只接受
  ``SQLiteDatabase``；与 S5-02B 既有 Repository 读写互通。
- 幂等与漂移：save_plan 按 (plan_id, operation_id/内容) 幂等、内容漂移稳定冲突；
  enqueue/outcome/reconcile 同 (change_id, status) + 指纹幂等重放零新增行；身份或
  内容漂移、并发陈旧基行稳定 ConflictError。
- 单事务原子：save/enqueue/outcome/reconcile 各自单个 BEGIN IMMEDIATE 事务原子更新
  所需计划推进历史/缓存、命令追加历史与占用行；冲突/失败路径零部分写入（回滚）。
- 冻结语义：先减后增串行推进；增方向 CONFIRMED 乐观 CAS 复核不超总库存（越界
  ConflictError；同 SKU 并发竞争最后库存最多一个成功）；UNKNOWN 增方向安全占用、
  减方向本地不变并停止计划；FAILED 保留原占用、计划 FAILED；UNKNOWN 只能显式
  reconcile（confirmed 继续主链 / unknown/failed → NEEDS_REVIEW）；终态不可再推进。
- 重启续跑：同库新实例读取已提交状态继续，不重复已确认步骤。
- discard 冻结守卫：已启动/终止计划与带命令计划拒绝（InvalidStateError）；缺失
  记录幂等视为已丢弃；**当前 schema**（migration 15 guarded delete：仅未启动且无
  occupancy_change_history 的计划可删）下 DRAFT/APPROVED 无命令计划被
  ``discard_plan`` 真实物理删除（单事务子表到父表），plan_id 可复用、重放幂等；
  执行态/终态/任何已留命令历史的计划仍由数据库 fail-closed（无通用审计清理入口）。
- 读回 fail-closed：占用行与 writer 历史快照不一致、命令历史身份漂移、计划缓存与
  最新推进历史不一致 → ConfigurationError（corrupt_stored_record），不泄漏
  SQL/路径/输入值。
- 服务集成：真实 store + 真实账本 + 真实对账 Repository（fake SKU Registry/门禁）
  走通 AllocationCommandService 创建/批准/推进/结果回灌/UNKNOWN 显式对账与查询。

本文件只用 tmp_path SQLite 与标准库线程；不读取或写入任何正式 data root /
workspace / state / secrets / 日志。
"""

from __future__ import annotations

import datetime as dt
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from commerce_ops.application.contracts import (
    ExecutionContext,
    Role,
    Source,
    capabilities_for_role,
)
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
)
from commerce_ops.application.inventory import (
    InventoryAdjustmentLine,
    InventoryAdjustmentRequest,
    MovementType,
)
from commerce_ops.application.inventory.allocation import (
    ChannelAllocation,
    ChannelMutationOutcome,
    ChannelQuantityChangeResult,
    OccupancyChange,
    OccupancyChangeStatus,
    ReallocationPlan,
    ReallocationStatus,
    ReallocationStep,
    apply_outcome,
    reconcile_change,
    reconcile_reallocation_step,
    record_reallocation_step_outcome,
    transition_change,
    transition_reallocation,
)
from commerce_ops.application.inventory.allocation_service import (
    AllocationCommandService,
    AllocationQueryService,
    CreateReallocationRequest,
    ReallocationBlockedResult,
    ReallocationPlanOperationRequest,
    ReallocationReconcileResult,
    ReallocationStepOutcomeResult,
    ReallocationStore,
    ReconcileReallocationRequest,
)
from commerce_ops.application.product.sku import (
    SkuAllocationRequest,
    SkuAllocationResult,
    SkuAssignment,
    SkuGenerationBasis,
)
from commerce_ops.infrastructure.sqlite import (
    SQLiteChannelAllocationRepository,
    SQLiteDatabase,
    SQLiteInventoryLedgerRepository,
    SQLiteReallocationRepository,
    SQLiteReallocationStore,
    SQLiteReconciliationRepository,
)

_SKU = "CAL-0001-STD"
_CHANNEL_A = "ml-1"
_CHANNEL_B = "ml-2"
_TS = "2026-01-01T00:00:00.000000+00:00"


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


# --------------------------------------------------------------------------
# 铺底（镜像既有 S5-02B sqlite 测试的合成 SKU / 账本 / 占用行 fixture）
# --------------------------------------------------------------------------


def _seed_sku(path: str, internal_sku: str, product_key: str = "pkey-1") -> None:
    """注册一个合成 SKU（v11 trigger 自动建立 0 余额开户）。"""
    conn = sqlite3.connect(path, autocommit=True)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        conn.execute(
            "INSERT INTO sku_product_allocations"
            " (product_id, product_key, product_type_key, category_code,"
            "  product_number, legacy_key, created_at)"
            " VALUES (?, ?, ?, 'ZZZZ', 1, 0, ?)",
            (f"prod-{internal_sku}", product_key, f"type-{internal_sku}", _TS),
        )
        conn.execute(
            "INSERT INTO sku_assignments"
            " (internal_sku, product_id, variant_id, variant_key,"
            "  variant_legacy_key, basis_json, created_at)"
            " VALUES (?, ?, ?, ?, 0, '{}', ?)",
            (internal_sku, f"prod-{internal_sku}", f"var-{internal_sku}",
             f"vkey-{internal_sku}", _TS),
        )
    finally:
        conn.close()


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "reallocation.db")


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
def sibling_allocations(db) -> SQLiteChannelAllocationRepository:
    """S5-02B 既有占用 Repository（铺底占用行 / 互通验证用，非 store 写路径）。"""
    return SQLiteChannelAllocationRepository(db)


@pytest.fixture
def sibling_plans(db) -> SQLiteReallocationRepository:
    return SQLiteReallocationRepository(db)


@pytest.fixture
def reconciliations(db) -> SQLiteReconciliationRepository:
    return SQLiteReconciliationRepository(db)


@pytest.fixture
def store(db) -> SQLiteReallocationStore:
    return SQLiteReallocationStore(db)


def _set_on_hand(ledger: SQLiteInventoryLedgerRepository, sku: str, value: int, suffix: str) -> None:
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


def _row_or_zero(repository, sku: str, channel: str) -> ChannelAllocation:
    row = repository.get_allocation(sku, channel)
    if row is None:
        return ChannelAllocation(
            internal_sku=sku, channel_account_key=channel,
            confirmed_quantity=0, unknown_exposure_quantity=0,
        )
    return row


def _seed_channel_allocations(ledger, allocations, *, on_hand: int = 15,
                              on_a: int = 8, on_b: int = 4) -> None:
    """SKU 开户并给 A/B 渠道建立 confirmed 占用（全部经既有 S5-02B Repository）。"""
    _set_on_hand(ledger, _SKU, on_hand, "a")
    for change_id, channel, delta in (
        ("chg-seed-a", _CHANNEL_A, on_a),
        ("chg-seed-b", _CHANNEL_B, on_b),
    ):
        if delta == 0:
            continue
        change = OccupancyChange(
            change_id=change_id,
            operation_id=f"op-{change_id}",
            internal_sku=_SKU,
            channel_account_key=channel,
            quantity_delta=delta,
        )
        current = change
        for target in (OccupancyChangeStatus.CONFIRMED, OccupancyChangeStatus.QUEUED):
            next_change = transition_change(current, target)
            allocations.commit_change(
                next_change, _row_or_zero(allocations, _SKU, channel)
            )
            current = next_change
        applied, resulting = apply_outcome(
            current, _row_or_zero(allocations, _SKU, channel),
            ChannelMutationOutcome.CONFIRMED,
        )
        allocations.commit_change(applied, resulting)


def _change(change_id: str, operation_id: str, channel: str, delta: int,
            status: OccupancyChangeStatus = OccupancyChangeStatus.DRAFT,
            sku: str = _SKU) -> OccupancyChange:
    return OccupancyChange(
        change_id=change_id,
        operation_id=operation_id,
        internal_sku=sku,
        channel_account_key=channel,
        quantity_delta=delta,
        status=status,
    )


def _plan(plan_id: str, operation_id: str, *steps: ReallocationStep,
          status: ReallocationStatus = ReallocationStatus.DRAFT,
          step_index: int = 0, sku: str = _SKU) -> ReallocationPlan:
    return ReallocationPlan(
        plan_id=plan_id,
        operation_id=operation_id,
        internal_sku=sku,
        steps=tuple(steps),
        status=status,
        step_index=step_index,
    )


def _step(channel: str, delta: int) -> ReallocationStep:
    return ReallocationStep(channel_account_key=channel, quantity_delta=delta)


def _plan_id_prefix_step(plan_id: str, step_index: int) -> str:
    return f"{plan_id}.step.{step_index}"


def _history_count(db_path: str, table: str, **where: object) -> int:
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        if where:
            clause = " AND ".join(f"{key} = ?" for key in where)
            row = conn.execute(
                f"SELECT count(*) FROM {table} WHERE {clause}",
                tuple(where.values()),
            ).fetchone()
        else:
            row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0])


# --------------------------------------------------------------------------
# 直接 store 流程助手（与 allocation_service 相同顺序调用冻结纯函数）
# --------------------------------------------------------------------------


def _create_and_approve(store, plan: ReallocationPlan) -> ReallocationPlan:
    store.save_plan(plan)
    approved = transition_reallocation(plan, ReallocationStatus.APPROVED)
    store.save_plan(approved)
    return approved


def _start_step(store, approved: ReallocationPlan, index: int = 0) -> ReallocationPlan:
    """启动/推进到待执行步骤下标（执行态）并持久化 QUEUED 命令。"""
    plan = store.get_plan(approved.plan_id)
    if index >= len(plan.steps):
        raise InvalidStateError(
            "the reallocation plan has no pending step to execute",
            details={"field": "status", "reason": "no_pending_step"},
        )
    if plan.status is ReallocationStatus.APPROVED:
        phase = (
            ReallocationStatus.DECREASING
            if plan.steps[index].quantity_delta < 0
            else ReallocationStatus.INCREASING
        )
        plan = transition_reallocation(plan, phase)
    pending = plan.steps[index]
    change = _change(
        _plan_id_prefix_step(plan.plan_id, index),
        plan.operation_id,
        pending.channel_account_key,
        pending.quantity_delta,
        status=OccupancyChangeStatus.QUEUED,
    )
    store.enqueue_step(plan, change)
    return store.get_plan(approved.plan_id)


def _apply_outcome(store, plan_id: str, index: int,
                   outcome: ChannelMutationOutcome) -> tuple[ReallocationPlan, OccupancyChange, ChannelAllocation]:
    """对某已入队步骤施加渠道结果并经 store 原子持久化。"""
    plan = store.get_plan(plan_id)
    change = store.get_change(_plan_id_prefix_step(plan_id, index))
    row = store.get_allocation(_SKU, change.channel_account_key)
    plan_after, row_after = record_reallocation_step_outcome(plan, row, outcome)
    change_after, row_from_change = apply_outcome(change, row, outcome)
    assert row_after == row_from_change
    store.apply_step_outcome(plan_after, change_after, row_after)
    return plan_after, change_after, row_after


# ==========================================================================
# 结构 / Protocol
# ==========================================================================


def test_store_conforms_to_runtime_protocol_and_constructor_guards(db) -> None:
    store = SQLiteReallocationStore(db)
    assert isinstance(store, ReallocationStore)
    for bad in (None, "db", 123, object()):
        with pytest.raises(TypeError):
            SQLiteReallocationStore(bad)  # type: ignore[arg-type]


def test_store_methods_are_exposed(db_path) -> None:
    from commerce_ops.infrastructure.sqlite import SQLiteReallocationStore as Exported
    assert Exported is SQLiteReallocationStore
    assert "SQLiteReallocationStore" in __import__(
        "commerce_ops.infrastructure.sqlite", fromlist=["__all__"]
    ).__all__


def test_missing_schema_fails_closed(tmp_path) -> None:
    database = SQLiteDatabase(str(tmp_path / "unmigrated.db"))
    store = SQLiteReallocationStore(database)
    with pytest.raises(ConfigurationError) as exc:
        store.get_plan("plan-1")
    assert exc.value.details == {"reason": "schema_not_initialized"}


def test_read_key_validation(db, store) -> None:
    for bad in ("", "  ", "SKU A", "SKU\nA", "\x01", 123, None):
        with pytest.raises(InvalidArgumentError):
            store.get_plan(bad)  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            store.get_change(bad)  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            store.get_allocation(bad, _CHANNEL_A)  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            store.get_allocation(_SKU, bad)  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            store.get_allocations(bad)  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            store.discard_plan(bad)  # type: ignore[arg-type]


def test_unknown_entities_read_as_missing(db, store) -> None:
    assert store.get_plan("no-plan") is None
    assert store.get_change("no-change") is None
    assert store.get_allocation("GHOST-SKU", _CHANNEL_A) is None
    assert store.get_allocations("GHOST-SKU") == ()


# ==========================================================================
# save_plan：建档 / 批准 / 幂等 / 漂移
# ==========================================================================


def test_save_plan_create_approve_and_replays(db_path, db, store, ledger) -> None:
    _set_on_hand(ledger, _SKU, 10, "a")
    draft = _plan("plan-1", "op-1", _step(_CHANNEL_A, -3), _step(_CHANNEL_B, 2))
    store.save_plan(draft)
    assert store.get_plan("plan-1") == draft
    assert _history_count(db_path, "reallocation_plan_history", plan_id="plan-1") == 1
    # 同内容重放 → 零新增。
    store.save_plan(draft)
    assert _history_count(db_path, "reallocation_plan_history", plan_id="plan-1") == 1
    # 批准（DRAFT→APPROVED）恰一次。
    approved = transition_reallocation(draft, ReallocationStatus.APPROVED)
    store.save_plan(approved)
    assert store.get_plan("plan-1") == approved
    assert _history_count(db_path, "reallocation_plan_history", plan_id="plan-1") == 2
    # 重复批准幂等。
    store.save_plan(approved)
    assert _history_count(db_path, "reallocation_plan_history", plan_id="plan-1") == 2


def test_save_plan_drift_conflicts(db, store, ledger) -> None:
    _set_on_hand(ledger, _SKU, 10, "a")
    store.save_plan(_plan("plan-1", "op-1", _step(_CHANNEL_A, -3)))
    # plan_id 被其它 operation 占用 → 稳定冲突。
    with pytest.raises(ConflictError) as exc:
        store.save_plan(_plan("plan-1", "op-2", _step(_CHANNEL_A, -3)))
    assert exc.value.details == {"reason": "plan_content_mismatch"}
    # 同一 operation 但步骤内容漂移 → 稳定冲突。
    with pytest.raises(ConflictError) as exc:
        store.save_plan(_plan("plan-1", "op-1", _step(_CHANNEL_A, -7)))
    assert exc.value.details == {"reason": "plan_content_mismatch"}
    # 漂移不写任何东西。
    assert store.get_plan("plan-1") == _plan("plan-1", "op-1", _step(_CHANNEL_A, -3))


def test_save_plan_create_requires_draft_and_no_start_via_save(db, store, ledger) -> None:
    _set_on_hand(ledger, _SKU, 10, "a")
    # 直接建档非 DRAFT 计划被拒绝（只能先建 DRAFT）。
    with pytest.raises(InvalidStateError) as exc:
        store.save_plan(_plan("plan-1", "op-1", _step(_CHANNEL_A, -3),
                              status=ReallocationStatus.APPROVED))
    assert exc.value.details == {"field": "status", "reason": "create_requires_draft"}
    # 批准后的启动（APPROVED→DECREASING）必须走 enqueue_step，save_plan 拒绝。
    draft = _plan("plan-2", "op-2", _step(_CHANNEL_A, -3))
    store.save_plan(draft)
    store.save_plan(transition_reallocation(draft, ReallocationStatus.APPROVED))
    started = transition_reallocation(store.get_plan("plan-2"),
                                      ReallocationStatus.DECREASING)
    with pytest.raises(InvalidStateError):
        store.save_plan(started)
    # 计划仍是 APPROVED（无部分写入）。
    assert store.get_plan("plan-2").status is ReallocationStatus.APPROVED


# ==========================================================================
# enqueue_step：启动 / 续推进 / 幂等 / 校验
# ==========================================================================


def test_enqueue_starts_plan_and_queues_command(db_path, db, store, ledger) -> None:
    _set_on_hand(ledger, _SKU, 10, "a")
    draft = _plan("plan-1", "op-1", _step(_CHANNEL_A, -3), _step(_CHANNEL_B, 2))
    approved = _create_and_approve(store, draft)
    started = _start_step(store, approved, index=0)
    assert started.status is ReallocationStatus.DECREASING
    assert started.step_index == 0
    change = store.get_change("plan-1.step.0")
    assert change == _change("plan-1.step.0", "op-1", _CHANNEL_A, -3,
                             status=OccupancyChangeStatus.QUEUED)
    assert _history_count(db_path, "occupancy_change_history", change_id="plan-1.step.0") == 1
    # 占用行不变（中性启动：SKU 尚无占用行）。
    assert store.get_allocation(_SKU, _CHANNEL_A) is None
    # 幂等重放：命令不重复写。
    started2 = store.get_plan("plan-1")
    store.enqueue_step(started2, change)
    assert _history_count(db_path, "occupancy_change_history", change_id="plan-1.step.0") == 1


def test_enqueue_mismatch_guards(db, store, ledger) -> None:
    _set_on_hand(ledger, _SKU, 10, "a")
    draft = _plan("plan-1", "op-1", _step(_CHANNEL_A, -3), _step(_CHANNEL_B, 2))
    approved = _create_and_approve(store, draft)
    phase = transition_reallocation(approved, ReallocationStatus.DECREASING)
    # 未入队错误：delta 不匹配待执行步骤。
    with pytest.raises(InvalidStateError) as exc:
        store.enqueue_step(
            phase,
            _change("plan-1.step.0", "op-1", _CHANNEL_A, -99,
                    status=OccupancyChangeStatus.QUEUED),
        )
    assert exc.value.details["reason"] == "step_mismatch"
    # 渠道不属于待执行步骤。
    with pytest.raises(InvalidStateError):
        store.enqueue_step(
            phase,
            _change("plan-1.step.0", "op-1", _CHANNEL_B, 2,
                    status=OccupancyChangeStatus.QUEUED),
        )
    # 非 QUEUED 状态不能入队。
    with pytest.raises(InvalidStateError) as exc:
        store.enqueue_step(
            phase,
            _change("plan-1.step.0", "op-1", _CHANNEL_A, -3,
                    status=OccupancyChangeStatus.DRAFT),
        )
    assert exc.value.details["reason"] == "invalid_status"
    # 计划不存在 → 稳定错误。
    with pytest.raises(InvalidStateError) as exc:
        store.enqueue_step(
            _plan("ghost", "op-1", _step(_CHANNEL_A, -3),
                  status=ReallocationStatus.DECREASING, step_index=0),
            _change("ghost.step.0", "op-1", _CHANNEL_A, -3,
                    status=OccupancyChangeStatus.QUEUED),
        )
    assert exc.value.details["reason"] == "plan_not_found"


def test_enqueue_second_step_on_continuing_plan(db_path, store, ledger, sibling_allocations) -> None:
    _world(db, store, ledger, sibling_allocations)
    draft = _plan("plan-1", "op-1", _step(_CHANNEL_A, -3), _step(_CHANNEL_B, 2))
    approved = _create_and_approve(store, draft)
    _start_step(store, approved, index=0)
    plan_after, _, _ = _apply_outcome(store, "plan-1", 0, ChannelMutationOutcome.CONFIRMED)
    assert plan_after.status is ReallocationStatus.INCREASING
    # 续推进下一步：计划状态不新增推进历史（同状态幂等），只新增命令。
    plan = store.get_plan("plan-1")
    before_plan_history = _history_count(db_path, "reallocation_plan_history", plan_id="plan-1")
    change1 = _change("plan-1.step.1", "op-1", _CHANNEL_B, 2,
                      status=OccupancyChangeStatus.QUEUED)
    store.enqueue_step(plan, change1)
    assert store.get_change("plan-1.step.1") == change1
    assert _history_count(db_path, "reallocation_plan_history", plan_id="plan-1") == before_plan_history
    # 命令从未入队就直接回灌 → 稳定错误（step_not_enqueued）。
    with pytest.raises(InvalidStateError) as exc:
        store.apply_step_outcome(
            _plan("plan-1", "op-1", _step(_CHANNEL_A, -3), _step(_CHANNEL_B, 2),
                  status=ReallocationStatus.SUCCEEDED, step_index=2),
            _change("plan-1.step.2", "op-1", _CHANNEL_B, 2,
                    status=OccupancyChangeStatus.SUCCEEDED),
            _row_or_zero(store, _SKU, _CHANNEL_B),
        )
    assert exc.value.details["reason"] == "step_not_enqueued"


# ==========================================================================
# apply_step_outcome / reconcile_step：占用语义 + 原子性 + 幂等/漂移
# ==========================================================================


def _world(db, store, ledger, sibling_allocations):
    _seed_channel_allocations(ledger, sibling_allocations, on_hand=15, on_a=8, on_b=4)
    return store


def test_confirmed_release_then_confirm_increase_full_flow(
    db_path, db, store, ledger, sibling_allocations
) -> None:
    _world(db, store, ledger, sibling_allocations)
    draft = _plan("plan-1", "op-1", _step(_CHANNEL_A, -3), _step(_CHANNEL_B, 5))
    approved = _create_and_approve(store, draft)
    _start_step(store, approved, index=0)
    plan_a, change_a, row_a = _apply_outcome(store, "plan-1", 0, ChannelMutationOutcome.CONFIRMED)
    assert plan_a.status is ReallocationStatus.INCREASING and plan_a.step_index == 1
    assert (row_a.confirmed_quantity, row_a.unknown_exposure_quantity) == (5, 0)
    assert store.get_allocation(_SKU, _CHANNEL_A).confirmed_quantity == 5
    assert change_a.status is OccupancyChangeStatus.SUCCEEDED
    assert store.get_change("plan-1.step.0").status is OccupancyChangeStatus.SUCCEEDED
    # 历史行：draft/approved/decreasing/increasing + queued/succeeded。
    assert _history_count(db_path, "occupancy_change_history", change_id="plan-1.step.0") == 2
    _start_step(store, store.get_plan("plan-1"), index=1)
    plan_b, _, row_b = _apply_outcome(store, "plan-1", 1, ChannelMutationOutcome.CONFIRMED)
    assert plan_b.status is ReallocationStatus.SUCCEEDED and plan_b.step_index == 2
    assert (row_b.confirmed_quantity, row_b.unknown_exposure_quantity) == (9, 0)
    # 读回与 writer 历史一致。
    assert store.get_allocation(_SKU, _CHANNEL_B).confirmed_quantity == 9
    # 终态不可再推进。
    with pytest.raises(InvalidStateError):
        _start_step(store, store.get_plan("plan-1"), index=2)


def test_step_outcome_idempotent_replay_and_drift_conflicts(
    db_path, db, store, ledger, sibling_allocations
) -> None:
    _world(db, store, ledger, sibling_allocations)
    draft = _plan("plan-1", "op-1", _step(_CHANNEL_A, -3))
    approved = _create_and_approve(store, draft)
    _start_step(store, approved, index=0)
    plan_a, change_a, row_a = _apply_outcome(store, "plan-1", 0, ChannelMutationOutcome.CONFIRMED)
    history_before = _history_count(db_path, "occupancy_change_history", change_id="plan-1.step.0")
    # 同内容重放 → 幂等成功、零新增。
    store.apply_step_outcome(plan_a, change_a, row_a)
    store.apply_step_outcome(plan_a, change_a, row_a)
    assert _history_count(db_path, "occupancy_change_history", change_id="plan-1.step.0") == history_before
    # 结果行漂移 → 稳定冲突（不回显值）。
    drifted = ChannelAllocation(_SKU, _CHANNEL_A, 9, 0)
    with pytest.raises(ConflictError) as exc:
        store.apply_step_outcome(plan_a, change_a, drifted)
    assert exc.value.details == {"reason": "change_content_mismatch"}
    assert "SKU-A" not in str(exc.value)
    # 终态后再给不同结果 → 稳定 InvalidStateError。
    with pytest.raises(InvalidStateError) as exc:
        store.apply_step_outcome(
            plan_a,
            _change("plan-1.step.0", "op-1", _CHANNEL_A, -3,
                    status=OccupancyChangeStatus.FAILED),
            row_a,
        )
    assert exc.value.details["reason"] == "outcome_drift"


def test_unknown_increase_is_safe_occupancy_and_halts_plan(
    db, store, ledger, sibling_allocations
) -> None:
    _world(db, store, ledger, sibling_allocations)
    draft = _plan("plan-1", "op-1", _step(_CHANNEL_A, -3), _step(_CHANNEL_B, 5))
    approved = _create_and_approve(store, draft)
    _start_step(store, approved, index=0)
    _apply_outcome(store, "plan-1", 0, ChannelMutationOutcome.CONFIRMED)
    _start_step(store, store.get_plan("plan-1"), index=1)
    plan_u, change_u, row_u = _apply_outcome(store, "plan-1", 1, ChannelMutationOutcome.UNKNOWN)
    assert plan_u.status is ReallocationStatus.UNKNOWN
    assert (row_u.confirmed_quantity, row_u.unknown_exposure_quantity) == (4, 5)
    assert change_u.status is OccupancyChangeStatus.UNKNOWN
    # UNKNOWN 停滞后不能推进；不能直接补 confirmed（只能显式对账）。
    with pytest.raises(InvalidStateError):
        _start_step(store, store.get_plan("plan-1"), index=2)
    with pytest.raises(InvalidStateError) as exc:
        store.apply_step_outcome(
            plan_u,
            _change("plan-1.step.1", "op-1", _CHANNEL_B, 5,
                    status=OccupancyChangeStatus.SUCCEEDED),
            ChannelAllocation(_SKU, _CHANNEL_B, 9, 0),
        )
    assert exc.value.details["reason"] == "reconcile_required"


def test_unknown_decrease_and_failed_keep_occupancy(db, store, ledger, sibling_allocations) -> None:
    _world(db, store, ledger, sibling_allocations)
    # 减方向 UNKNOWN：本地 confirmed 不变、计划停止。
    draft = _plan("plan-u", "op-u", _step(_CHANNEL_A, -3))
    approved = _create_and_approve(store, draft)
    _start_step(store, approved, index=0)
    _, _, row = _apply_outcome(store, "plan-u", 0, ChannelMutationOutcome.UNKNOWN)
    assert store.get_plan("plan-u").status is ReallocationStatus.UNKNOWN
    assert store.get_allocation(_SKU, _CHANNEL_A).confirmed_quantity == 8
    # FAILED：占用零变化、计划 FAILED（新计划）。
    draft = _plan("plan-f", "op-f", _step(_CHANNEL_A, -3))
    approved = _create_and_approve(store, draft)
    _start_step(store, approved, index=0)
    plan_f, change_f, _ = _apply_outcome(store, "plan-f", 0, ChannelMutationOutcome.FAILED)
    assert plan_f.status is ReallocationStatus.FAILED
    assert change_f.status is OccupancyChangeStatus.FAILED
    assert store.get_allocation(_SKU, _CHANNEL_A).confirmed_quantity == 8
    # FAILED 终态：不能再接受结果。
    with pytest.raises(InvalidStateError) as exc:
        store.apply_step_outcome(
            plan_f,
            _change("plan-f.step.0", "op-f", _CHANNEL_A, -3,
                    status=OccupancyChangeStatus.SUCCEEDED),
            store.get_allocation(_SKU, _CHANNEL_A),
        )
    assert exc.value.details["reason"] == "failed_terminal"


def test_reconcile_confirmed_continues_and_needs_review_keeps_row(
    db_path, db, store, ledger, sibling_allocations
) -> None:
    _world(db, store, ledger, sibling_allocations)
    draft = _plan("plan-1", "op-1", _step(_CHANNEL_A, -3), _step(_CHANNEL_B, 5))
    approved = _create_and_approve(store, draft)
    _start_step(store, approved, index=0)
    _apply_outcome(store, "plan-1", 0, ChannelMutationOutcome.CONFIRMED)
    _start_step(store, store.get_plan("plan-1"), index=1)
    plan_u, change_u, row_u = _apply_outcome(store, "plan-1", 1, ChannelMutationOutcome.UNKNOWN)
    # 显式对账 confirmed：unknown → confirmed，计划继续主链。
    plan_r, row_r = reconcile_reallocation_step(plan_u, row_u, ChannelMutationOutcome.CONFIRMED)
    change_r, row_cr = reconcile_change(change_u, row_u, ChannelMutationOutcome.CONFIRMED)
    assert row_r == row_cr
    store.reconcile_step(plan_r, change_r, row_r)
    assert store.get_plan("plan-1").status is ReallocationStatus.SUCCEEDED
    assert store.get_change("plan-1.step.1").status is OccupancyChangeStatus.SUCCEEDED
    row = store.get_allocation(_SKU, _CHANNEL_B)
    assert (row.confirmed_quantity, row.unknown_exposure_quantity) == (9, 0)
    # 幂等重放（confirmed reconcile 重复调用零新增）。
    before = _history_count(db_path, "occupancy_change_history", change_id="plan-1.step.1")
    store.reconcile_step(plan_r, change_r, row_r)
    assert _history_count(db_path, "occupancy_change_history", change_id="plan-1.step.1") == before


def test_reconcile_needs_review_keeps_row_and_rejects_other_outcomes(
    db, store, ledger, sibling_allocations
) -> None:
    _world(db, store, ledger, sibling_allocations)
    draft = _plan("plan-1", "op-1", _step(_CHANNEL_B, 2))
    approved = _create_and_approve(store, draft)
    _start_step(store, approved, index=0)
    plan_u, change_u, row_u = _apply_outcome(store, "plan-1", 0, ChannelMutationOutcome.UNKNOWN)
    assert (row_u.confirmed_quantity, row_u.unknown_exposure_quantity) == (4, 2)
    # 对账仍无法确定 → NEEDS_REVIEW，占用不变。
    plan_n, row_n = reconcile_reallocation_step(plan_u, row_u, ChannelMutationOutcome.UNKNOWN)
    change_n, row_cn = reconcile_change(change_u, row_u, ChannelMutationOutcome.UNKNOWN)
    store.reconcile_step(plan_n, change_n, row_n)
    assert store.get_plan("plan-1").status is ReallocationStatus.NEEDS_REVIEW
    assert store.get_change("plan-1.step.0").status is OccupancyChangeStatus.NEEDS_REVIEW
    row = store.get_allocation(_SKU, _CHANNEL_B)
    assert (row.confirmed_quantity, row.unknown_exposure_quantity) == (4, 2)
    # NEEDS_REVIEW 终止：confirmed 对账被拒。
    with pytest.raises(InvalidStateError) as exc:
        store.reconcile_step(
            _plan("plan-1", "op-1", _step(_CHANNEL_B, 2),
                  status=ReallocationStatus.NEEDS_REVIEW, step_index=0),
            _change("plan-1.step.0", "op-1", _CHANNEL_B, 2,
                    status=OccupancyChangeStatus.SUCCEEDED),
            ChannelAllocation(_SKU, _CHANNEL_B, 6, 0),
        )
    assert exc.value.details["reason"] == "needs_review_terminal"
    # 未停 UNKNOWN 的命令不可对账（QUEUED 命令 → 稳定错误）。
    draft2 = _plan("plan-2", "op-2", _step(_CHANNEL_A, -1))
    approved2 = _create_and_approve(store, draft2)
    started = _start_step(store, approved2, index=0)
    with pytest.raises(InvalidStateError) as exc:
        store.reconcile_step(
            started,
            _change("plan-2.step.0", "op-2", _CHANNEL_A, -1,
                    status=OccupancyChangeStatus.SUCCEEDED),
            store.get_allocation(_SKU, _CHANNEL_A),
        )
    assert exc.value.details["reason"] == "reconcile_requires_unknown"


def test_reconcile_confirmed_increase_requires_recorded_exposure(db, store, ledger, sibling_allocations) -> None:
    _world(db, store, ledger, sibling_allocations)
    # 停 UNKNOWN 的增步骤 unknown=2；对账 confirmed 要求 unknown ≥ 2（纯函数语义保持）。
    draft = _plan("plan-1", "op-1", _step(_CHANNEL_B, 2))
    approved = _create_and_approve(store, draft)
    _start_step(store, approved, index=0)
    plan_u, change_u, row_u = _apply_outcome(store, "plan-1", 0, ChannelMutationOutcome.UNKNOWN)
    # 篡改的 resulting（confirmed 7/unknown 1）→ 与存储重算不一致 → 稳定冲突（不丢更新）。
    with pytest.raises(ConflictError) as exc:
        store.reconcile_step(
            _plan("plan-1", "op-1", _step(_CHANNEL_B, 2),
                  status=ReallocationStatus.SUCCEEDED, step_index=1),
            _change("plan-1.step.0", "op-1", _CHANNEL_B, 2,
                    status=OccupancyChangeStatus.SUCCEEDED),
            ChannelAllocation(_SKU, _CHANNEL_B, 7, 1),
        )
    assert exc.value.details == {"reason": "concurrent_change"}


# ==========================================================================
# 不超分配 CAS / 回滚 / 并发
# ==========================================================================


def test_confirmed_increase_cannot_exceed_on_hand_and_rolls_back(
    db_path, db, store, ledger, sibling_allocations
) -> None:
    _world(db, store, ledger, sibling_allocations)  # on_hand 15、占用 12、余 3
    draft = _plan("plan-o", "op-o", _step(_CHANNEL_A, -8), _step(_CHANNEL_B, 10))
    approved = _create_and_approve(store, draft)
    _start_step(store, approved, index=0)
    plan_a, _, _ = _apply_outcome(store, "plan-o", 0, ChannelMutationOutcome.CONFIRMED)  # A 8→0
    _start_step(store, store.get_plan("plan-o"), index=1)
    before_history = _history_count(db_path, "occupancy_change_history", change_id="plan-o.step.1")
    plan_b, row_b = record_reallocation_step_outcome(
        store.get_plan("plan-o"),
        store.get_allocation(_SKU, _CHANNEL_B),
        ChannelMutationOutcome.CONFIRMED,
    )
    change_b, row_cb = apply_outcome(
        store.get_change("plan-o.step.1"),
        store.get_allocation(_SKU, _CHANNEL_B),
        ChannelMutationOutcome.CONFIRMED,
    )
    assert row_b == row_cb
    # 超分配（占用合计 0 + 4 + 10 = 14... 需复核：B 4→14 则 0+14=14 ≤ 15 可行；
    # 故意把 on_hand 在结果前降为 12 → 0+14 > 12 → 冲突）。先降总库存模拟并发盘点。
    _set_on_hand(ledger, _SKU, 12, "shrink")
    with pytest.raises(ConflictError) as exc:
        store.apply_step_outcome(plan_b, change_b, row_b)
    assert exc.value.details == {"reason": "would_over_allocate"}
    # 整批零写入（回滚）：命令仍 QUEUED、占用行未变、计划未推进。
    assert _history_count(db_path, "occupancy_change_history", change_id="plan-o.step.1") == before_history
    assert store.get_change("plan-o.step.1").status is OccupancyChangeStatus.QUEUED
    assert store.get_allocation(_SKU, _CHANNEL_B).confirmed_quantity == 4
    assert store.get_plan("plan-o").step_index == 1
    assert store.get_plan("plan-o").status is ReallocationStatus.INCREASING
    # 补足库存（增加总库存修复语义）后同结果重放成功。
    _set_on_hand(ledger, _SKU, 20, "restore")
    store.apply_step_outcome(plan_b, change_b, row_b)
    assert store.get_allocation(_SKU, _CHANNEL_B).confirmed_quantity == 14


def test_concurrent_last_unit_race_allows_only_one_success(db_path) -> None:
    database = SQLiteDatabase(db_path)
    database.migrate()
    _seed_sku(db_path, _SKU)
    _seed_channel_allocations(
        SQLiteInventoryLedgerRepository(database),
        SQLiteChannelAllocationRepository(database),
        on_hand=13, on_a=8, on_b=4,  # 占用 12 → 仅剩 1 件余量
    )
    first = SQLiteReallocationStore(database)
    second = SQLiteReallocationStore(database)
    results: list[str] = []
    errors: list[Exception] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def run(store: SQLiteReallocationStore, channel: str, plan_id: str, operation_id: str) -> None:
        try:
            barrier.wait(timeout=10)
            plan = _plan(plan_id, operation_id, _step(channel, 1))
            store.save_plan(plan)
            store.save_plan(transition_reallocation(plan, ReallocationStatus.APPROVED))
            store.enqueue_step(
                transition_reallocation(store.get_plan(plan_id), ReallocationStatus.INCREASING),
                _change(_plan_id_prefix_step(plan_id, 0), operation_id, channel, 1,
                        status=OccupancyChangeStatus.QUEUED),
            )
            plan_after, row_after = record_reallocation_step_outcome(
                store.get_plan(plan_id),
                store.get_allocation(_SKU, channel),
                ChannelMutationOutcome.CONFIRMED,
            )
            change_after, row_ca = apply_outcome(
                store.get_change(_plan_id_prefix_step(plan_id, 0)),
                store.get_allocation(_SKU, channel),
                ChannelMutationOutcome.CONFIRMED,
            )
            assert row_after == row_ca
            store.apply_step_outcome(plan_after, change_after, row_after)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
            return
        with lock:
            results.append(channel)

    threads = [
        threading.Thread(target=run, args=(first, _CHANNEL_A, "plan-r1", "op-r1")),
        threading.Thread(target=run, args=(second, _CHANNEL_B, "plan-r2", "op-r2")),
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
    winner_expected = 9 if winner == _CHANNEL_A else 5
    row = SQLiteReallocationStore(database).get_allocation(_SKU, winner)
    assert row is not None and row.confirmed_quantity == winner_expected
    loser_channel = _CHANNEL_B if winner == _CHANNEL_A else _CHANNEL_A
    loser_base = 4 if winner == _CHANNEL_A else 8
    assert SQLiteReallocationStore(database).get_allocation(
        _SKU, loser_channel
    ).confirmed_quantity == loser_base


# ==========================================================================
# 与既有 S5-02B Repository 互通 / 重启续跑
# ==========================================================================


def test_store_plans_and_rows_interoperate_with_sibling_repos(
    db, store, ledger, sibling_allocations, sibling_plans
) -> None:
    _world(db, store, ledger, sibling_allocations)
    draft = _plan("plan-1", "op-1", _step(_CHANNEL_A, -3), _step(_CHANNEL_B, 2))
    store.save_plan(draft)
    # store 建档的计划可被既有 SQLiteReallocationRepository 读取（同一布局/解码）。
    assert sibling_plans.get_plan("plan-1") == draft
    store.save_plan(transition_reallocation(draft, ReallocationStatus.APPROVED))
    approved = sibling_plans.get_plan("plan-1")
    # 既有 SQLiteChannelAllocationRepository 在 store 写出的占用行上继续发布（writer
    # change↔plan 互转），store 读取保持一致。
    release_plan = _start_step(store, approved, index=0)
    _apply_outcome(store, "plan-1", 0, ChannelMutationOutcome.CONFIRMED)
    assert store.get_allocation(_SKU, _CHANNEL_A).confirmed_quantity == 5
    base = sibling_allocations.get_allocation(_SKU, _CHANNEL_A)
    assert base.confirmed_quantity == 5
    # 既有 repo 继续在 A 上 +2（change-writer 覆盖 plan-writer）。
    publish = _change("chg-x", "op-x", _CHANNEL_A, 2)
    current = publish
    for target in (OccupancyChangeStatus.CONFIRMED, OccupancyChangeStatus.QUEUED):
        next_change = transition_change(current, target)
        sibling_allocations.commit_change(
            next_change, _row_or_zero(sibling_allocations, _SKU, _CHANNEL_A)
        )
        current = next_change
    applied, resulting = apply_outcome(
        current, sibling_allocations.get_allocation(_SKU, _CHANNEL_A),
        ChannelMutationOutcome.CONFIRMED,
    )
    sibling_allocations.commit_change(applied, resulting)
    assert store.get_allocation(_SKU, _CHANNEL_A).confirmed_quantity == 7
    # store 读行（change-writer）与既有 repo 读行一致。
    assert sibling_allocations.get_allocation(_SKU, _CHANNEL_A) == store.get_allocation(_SKU, _CHANNEL_A)


def test_restart_continues_from_persisted_state(db_path) -> None:
    database = SQLiteDatabase(db_path)
    database.migrate()
    _seed_sku(db_path, _SKU)
    ledger = SQLiteInventoryLedgerRepository(database)
    _seed_channel_allocations(ledger, SQLiteChannelAllocationRepository(database))
    first = SQLiteReallocationStore(database)
    draft = _plan("plan-1", "op-1", _step(_CHANNEL_A, -3), _step(_CHANNEL_B, 2))
    approved = _create_and_approve(first, draft)
    _start_step(first, approved, index=0)
    # —— 崩溃点：命令已入队 QUEUED ——
    restarted = SQLiteReallocationStore(database)
    plan = restarted.get_plan("plan-1")
    assert plan is not None and plan.status is ReallocationStatus.DECREASING
    assert restarted.get_change("plan-1.step.0").status is OccupancyChangeStatus.QUEUED
    plan_a, _, _ = _apply_outcome(restarted, "plan-1", 0, ChannelMutationOutcome.CONFIRMED)
    assert plan_a.status is ReallocationStatus.INCREASING
    _start_step(restarted, restarted.get_plan("plan-1"), index=1)
    plan_b, _, row_b = _apply_outcome(restarted, "plan-1", 1, ChannelMutationOutcome.CONFIRMED)
    assert plan_b.status is ReallocationStatus.SUCCEEDED
    assert (row_b.confirmed_quantity, row_b.unknown_exposure_quantity) == (6, 0)
    # 无重复施加：A=5、B=6（总 11 ≤ on_hand 15）。
    assert restarted.get_allocation(_SKU, _CHANNEL_A).confirmed_quantity == 5


# ==========================================================================
# discard（冻结守卫 + migration 15 guarded delete 真实删除）
# ==========================================================================


def test_discard_missing_is_idempotent(db, store) -> None:
    store.discard_plan("never-created")  # 幂等成功
    store.discard_plan("never-created")


def test_discard_rejects_started_and_terminal_plans(
    db_path, db, store, ledger, sibling_allocations
) -> None:
    _world(db, store, ledger, sibling_allocations)
    draft = _plan("plan-1", "op-1", _step(_CHANNEL_A, -3), _step(_CHANNEL_B, 2))
    approved = _create_and_approve(store, draft)
    _start_step(store, approved, index=0)
    with pytest.raises(InvalidStateError) as exc:
        store.discard_plan("plan-1")
    assert exc.value.details == {"field": "status", "reason": "plan_not_cancellable"}
    # 拒绝不产生任何删除：已启动计划族仍在。
    assert store.get_plan("plan-1") is not None
    # 终止计划（SUCCEEDED）同样拒绝。
    _apply_outcome(store, "plan-1", 0, ChannelMutationOutcome.CONFIRMED)
    _start_step(store, store.get_plan("plan-1"), index=1)
    _apply_outcome(store, "plan-1", 1, ChannelMutationOutcome.CONFIRMED)
    assert store.get_plan("plan-1").status is ReallocationStatus.SUCCEEDED
    with pytest.raises(InvalidStateError):
        store.discard_plan("plan-1")
    # 已入队命令历史与终态计划族完整保留（数据库 fail-closed，无审计清理）。
    assert _history_count(db_path, "occupancy_change_history",
                          change_id="plan-1.step.0") > 0
    assert _history_count(db_path, "reallocation_plans", plan_id="plan-1") == 1
    assert _history_count(db_path, "reallocation_plan_steps", plan_id="plan-1") == 2
    assert _history_count(db_path, "reallocation_plan_history", plan_id="plan-1") > 0


def test_discard_of_unstarted_draft_plan_removes_rows_and_is_idempotent(db_path) -> None:
    """当前 schema（migration 15 guarded delete）下，已持久化且从未入队命令的 DRAFT
    计划被 discard_plan 真实物理删除（steps/history/缓存行全部移除）；重复 discard
    幂等成功；plan_id 可复用重新建档。"""
    database = SQLiteDatabase(db_path)
    database.migrate()
    _seed_sku(db_path, _SKU)
    store = SQLiteReallocationStore(database)
    draft = _plan("plan-1", "op-1", _step(_CHANNEL_A, -3))
    store.save_plan(draft)
    assert _history_count(db_path, "reallocation_plans", plan_id="plan-1") == 1
    assert _history_count(db_path, "reallocation_plan_steps", plan_id="plan-1") == 1
    assert _history_count(db_path, "reallocation_plan_history", plan_id="plan-1") == 1
    store.discard_plan("plan-1")
    assert store.get_plan("plan-1") is None
    assert _history_count(db_path, "reallocation_plans", plan_id="plan-1") == 0
    assert _history_count(db_path, "reallocation_plan_steps", plan_id="plan-1") == 0
    assert _history_count(db_path, "reallocation_plan_history", plan_id="plan-1") == 0
    # 幂等：再丢弃成功；plan_id 可复用建档。
    store.discard_plan("plan-1")
    store.save_plan(draft)
    assert store.get_plan("plan-1") == draft


def test_discard_of_approved_plan_without_commands_removes_rows(db_path) -> None:
    """APPROVED（已批准但从未启动/从未入队命令）计划同样真实删除并保持幂等；两条
    中性推进历史（draft + approved）随计划一并移除。"""
    database = SQLiteDatabase(db_path)
    database.migrate()
    _seed_sku(db_path, _SKU)
    store = SQLiteReallocationStore(database)
    draft = _plan("plan-1", "op-1", _step(_CHANNEL_A, -3), _step(_CHANNEL_B, 2))
    _create_and_approve(store, draft)
    assert store.get_plan("plan-1").status is ReallocationStatus.APPROVED
    assert _history_count(db_path, "reallocation_plan_history", plan_id="plan-1") == 2
    store.discard_plan("plan-1")
    assert store.get_plan("plan-1") is None
    assert _history_count(db_path, "reallocation_plans", plan_id="plan-1") == 0
    assert _history_count(db_path, "reallocation_plan_steps", plan_id="plan-1") == 0
    assert _history_count(db_path, "reallocation_plan_history", plan_id="plan-1") == 0
    store.discard_plan("plan-1")  # 幂等重放。
    store.save_plan(draft)
    assert store.get_plan("plan-1") == draft


# ==========================================================================
# 读回 fail-closed（损坏/篡改）
# ==========================================================================


def _drop_triggers(db_path: str, *names: str) -> None:
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        for name in names:
            conn.execute(f"DROP TRIGGER {name}")
    finally:
        conn.close()


def test_corrupt_change_history_identity_fails_closed(
    db_path, db, store, ledger, sibling_allocations
) -> None:
    _world(db, store, ledger, sibling_allocations)
    store.save_plan(_plan("plan-1", "op-1", _step(_CHANNEL_A, -3)))
    store.save_plan(transition_reallocation(
        store.get_plan("plan-1"), ReallocationStatus.APPROVED))
    _start_step(store, store.get_plan("plan-1"), index=0)
    _apply_outcome(store, "plan-1", 0, ChannelMutationOutcome.CONFIRMED)
    # 篡改命令历史身份（跨行不一致）→ 读取 fail-closed。
    _drop_triggers(db_path, "occupancy_change_history_no_update")
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.execute(
        "UPDATE occupancy_change_history SET operation_id = 'op-tampered'"
        " WHERE change_id = 'plan-1.step.0' AND status = 'queued'"
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc:
        store.get_change("plan-1.step.0")
    assert exc.value.details == {"reason": "corrupt_stored_record"}
    assert "plan-1" not in str(exc.value)


def test_corrupt_allocation_cache_fails_closed(db_path, db, store, ledger, sibling_allocations) -> None:
    _world(db, store, ledger, sibling_allocations)
    # 占用行数量与 writer 历史快照不一致 → 读取损坏。
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.execute(
        "UPDATE channel_allocations SET confirmed_quantity = confirmed_quantity + 1"
        " WHERE internal_sku = ? AND channel_account_key = ?",
        (_SKU, _CHANNEL_A),
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc:
        store.get_allocation(_SKU, _CHANNEL_A)
    assert exc.value.details == {"reason": "corrupt_stored_record"}
    with pytest.raises(ConfigurationError):
        store.get_allocations(_SKU)


def test_corrupt_plan_cache_fails_closed(db_path, db, store, ledger) -> None:
    _set_on_hand(ledger, _SKU, 10, "a")
    store.save_plan(_plan("plan-1", "op-1", _step(_CHANNEL_A, -3)))
    # 计划缓存与最新推进历史不一致 → 读取损坏。
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.execute(
        "UPDATE reallocation_plans SET status = 'approved' WHERE plan_id = 'plan-1'"
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc:
        store.get_plan("plan-1")
    assert exc.value.details == {"reason": "corrupt_stored_record"}


def test_corrupt_writer_pointer_fails_closed(db_path, db, store, ledger, sibling_allocations) -> None:
    _world(db, store, ledger, sibling_allocations)
    # 把占用行 writer 指向不存在的历史 → 读取损坏。
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.execute(
        "UPDATE channel_allocations SET writer_state = 'succeeded:99'"
        " WHERE internal_sku = ? AND channel_account_key = ?",
        (_SKU, _CHANNEL_A),
    )
    conn.close()
    with pytest.raises(ConfigurationError):
        store.get_allocation(_SKU, _CHANNEL_A)


# ==========================================================================
# 服务集成（真实 store + 真实账本 + 真实对账 Repository）
# ==========================================================================


class _FakeRegistry:
    """最小 SkuRegistryPort：服务只读面（get_by_internal_sku / get_product_allocation）。"""

    def __init__(self) -> None:
        self._assignments: dict[str, SkuAssignment] = {}
        self._product_assignments: dict[str, tuple[SkuAssignment, ...]] = {}

    def add(self, product_key: str, *assignments: SkuAssignment) -> None:
        for assignment in assignments:
            self._assignments[assignment.internal_sku] = assignment
        self._product_assignments[product_key] = assignments

    def allocate_batch(self, request: SkuAllocationRequest) -> SkuAllocationResult:
        raise NotImplementedError("read-only fake")

    def get_by_internal_sku(self, internal_sku: str) -> SkuAssignment | None:
        return self._assignments.get(internal_sku)

    def get_by_variant(self, product_key: str, variant_key: str) -> SkuAssignment | None:
        for assignment in self._product_assignments.get(product_key, ()):
            if assignment.variant_key == variant_key:
                return assignment
        return None

    def get_product_allocation(self, product_key: str) -> SkuAllocationResult | None:
        assignments = self._product_assignments.get(product_key)
        if not assignments:
            return None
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


class _FakeGate:
    """InventoryWriteGate 等价 fake（维护只读开关；默认放行）。"""

    def __init__(self) -> None:
        self.maintenance = False

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        if self.maintenance:
            raise PermissionDeniedError(
                "operation is not allowed while the system is in maintenance read-only mode",
                details={"reason": "maintenance_read_only"},
            )


def _assignment(internal_sku: str, product_key: str) -> SkuAssignment:
    return SkuAssignment(
        internal_sku=internal_sku,
        product_id=f"prod-{internal_sku}",
        product_key=product_key,
        product_type_key="tshirt",
        variant_id=f"variant-{internal_sku}",
        variant_key=f"variant-{internal_sku}",
        category_code="CAL",
        product_number=1,
        basis=SkuGenerationBasis(style_key="default"),
        product_legacy_key=False,
        variant_legacy_key=False,
        assigned_at=_at(0),
    )


@pytest.fixture
def service_world(db, store, ledger, reconciliations):
    registry = _FakeRegistry()
    registry.add("p-tshirt", _assignment(_SKU, "p-tshirt"))
    _seed_channel_allocations(ledger, SQLiteChannelAllocationRepository(db), on_hand=15, on_a=8, on_b=4)
    gate = _FakeGate()
    commands = AllocationCommandService(
        store=store, reconciliations=reconciliations, skus=registry, ledger=ledger,
        maintenance_gate=gate,
    )
    query = AllocationQueryService(
        skus=registry, ledger=ledger, store=store, reconciliations=reconciliations,
    )
    return SimpleNamespace(
        commands=commands, query=query, gate=gate, store=store, ledger=ledger,
        registry=registry, reconciliations=reconciliations,
    )


def _editor(actor: str = "alice", **kw: object) -> ExecutionContext:
    return _context(actor, capabilities=capabilities_for_role(Role.EDITOR), **kw)


def _viewer(actor: str = "alice", **kw: object) -> ExecutionContext:
    return _context(actor, capabilities=capabilities_for_role(Role.VIEWER), **kw)


def _worker(actor: str = "system:inventory-worker") -> ExecutionContext:
    return _context(
        actor,
        capabilities=capabilities_for_role(Role.EDITOR),
        idempotency_key=None,
        source=Source.WORKER,
        triggered_by="system:job-runner",
    )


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


def _create_request(**overrides: object) -> CreateReallocationRequest:
    values: dict[str, object] = {
        "operation_id": "op-create",
        "plan_id": "plan-c1",
        "actor_id": "alice",
        "reason": "渠道库存重分配",
        "idempotency_key": "idem-0001",
        "occurred_at": _at(0),
        "internal_sku": _SKU,
        "steps": (_step(_CHANNEL_A, -5), _step(_CHANNEL_B, 2)),
    }
    values.update(overrides)
    return CreateReallocationRequest(**values)  # type: ignore[arg-type]


def _plan_request(plan_id: str, **overrides: object) -> ReallocationPlanOperationRequest:
    values: dict[str, object] = {
        "operation_id": "op-plan",
        "plan_id": plan_id,
        "actor_id": "alice",
        "reason": "重分配操作",
        "idempotency_key": "idem-0001",
        "occurred_at": _at(0),
    }
    values.update(overrides)
    return ReallocationPlanOperationRequest(**values)  # type: ignore[arg-type]


def _channel_result(plan: ReallocationPlan, channel_account_key: str,
                    outcome: ChannelMutationOutcome) -> ChannelQuantityChangeResult:
    return ChannelQuantityChangeResult(
        operation_id=plan.operation_id,
        channel_account_key=channel_account_key,
        channel_reference=f"ref-{channel_account_key}",
        idempotency_key="ch-idem-1",
        outcome=outcome,
        occurred_at=_at(1),
    )


def _reconcile_request(plan_id: str, **overrides: object) -> ReconcileReallocationRequest:
    values: dict[str, object] = {
        "operation_id": "op-rec",
        "plan_id": plan_id,
        "channel_account_key": _CHANNEL_A,
        "reconcile_id": "rec-1",
        "actor_id": "alice",
        "reason": "显式对账",
        "idempotency_key": "idem-0001",
        "occurred_at": _at(0),
        "outcome": ChannelMutationOutcome.CONFIRMED,
    }
    values.update(overrides)
    return ReconcileReallocationRequest(**values)  # type: ignore[arg-type]


def _assert_details(exc: Exception, reason: str, field: str | None = None) -> None:
    assert exc.details["reason"] == reason
    if field is not None:
        assert exc.details["field"] == field
    assert "SECRET" not in str(exc)
    assert "SECRET" not in str(exc.details)


def test_service_full_flow_over_real_store(service_world) -> None:
    world = service_world
    created = world.commands.create_reallocation(_editor(), "p-tshirt", _create_request())
    assert isinstance(created, ReallocationPlan)
    assert created.status is ReallocationStatus.DRAFT
    approved = world.commands.approve_reallocation(
        _editor(), _plan_request(created.plan_id))
    assert approved.status is ReallocationStatus.APPROVED
    advance = world.commands.advance_reallocation(
        _editor(), _plan_request(created.plan_id))
    assert advance.command.channel_account_key == _CHANNEL_A
    assert advance.command.status is OccupancyChangeStatus.QUEUED
    # 幂等重放推进：同一步骤内容一致，零新增命令。
    again = world.commands.advance_reallocation(_editor(), _plan_request(created.plan_id))
    assert again == advance
    first = world.commands.record_step_outcome(
        _worker(), created.plan_id,
        _channel_result(advance.plan, _CHANNEL_A, ChannelMutationOutcome.CONFIRMED))
    assert isinstance(first, ReallocationStepOutcomeResult)
    assert first.plan.status is ReallocationStatus.INCREASING
    second = world.commands.advance_reallocation(
        _editor(), _plan_request(created.plan_id))
    assert second.command.channel_account_key == _CHANNEL_B
    final = world.commands.record_step_outcome(
        _worker(), created.plan_id,
        _channel_result(second.plan, _CHANNEL_B, ChannelMutationOutcome.CONFIRMED))
    assert final.plan.status is ReallocationStatus.SUCCEEDED
    # 查询视图：A=3、B=6、总 9、余 6（on_hand 15）。
    view = world.query.get_sku_availability("p-tshirt", _SKU, _viewer())
    assert view.snapshot.confirmed_allocated == 9
    assert view.snapshot.remaining_publishable == 6
    assert view.snapshot.shortage == 0
    assert view.snapshot.blocked is False


def test_service_blocked_result_does_not_persist(service_world) -> None:
    world = service_world
    result = world.commands.create_reallocation(
        _editor(), "p-tshirt",
        _create_request(plan_id="plan-blocked", operation_id="op-blocked",
                        steps=(_step(_CHANNEL_B, 5),)))
    assert isinstance(result, ReallocationBlockedResult)
    assert result.snapshot.on_hand == 15
    assert result.requested_net_delta == 5
    assert result.projected_total == 17
    assert result.required_additional == 2
    assert world.store.get_plan("plan-blocked") is None  # 未落库
    # 纯减量修复计划（BLOCKED 修复入口）可创建。
    repair = world.commands.create_reallocation(
        _editor(), "p-tshirt",
        _create_request(plan_id="plan-repair", operation_id="op-repair",
                        steps=(_step(_CHANNEL_A, -2),)))
    assert isinstance(repair, ReallocationPlan)
    assert world.store.get_plan("plan-repair") == repair


def test_service_unknown_halt_then_reconcile_over_real_store(service_world) -> None:
    world = service_world
    created = world.commands.create_reallocation(
        _editor(), "p-tshirt",
        _create_request(plan_id="plan-u", operation_id="op-u",
                        steps=(_step(_CHANNEL_A, -2), _step(_CHANNEL_B, 4))))
    assert isinstance(created, ReallocationPlan)
    world.commands.approve_reallocation(_editor(), _plan_request("plan-u"))
    advance = world.commands.advance_reallocation(_editor(), _plan_request("plan-u"))
    assert advance.command.channel_account_key == _CHANNEL_A
    halted = world.commands.record_step_outcome(
        _worker(), "plan-u",
        _channel_result(advance.plan, _CHANNEL_A, ChannelMutationOutcome.CONFIRMED))
    assert halted.plan.status is ReallocationStatus.INCREASING
    advance2 = world.commands.advance_reallocation(_editor(), _plan_request("plan-u"))
    unknown = world.commands.record_step_outcome(
        _worker(), "plan-u",
        _channel_result(advance2.plan, _CHANNEL_B, ChannelMutationOutcome.UNKNOWN))
    assert unknown.plan.status is ReallocationStatus.UNKNOWN
    # 停 UNKNOWN 后推进被拒（只能显式对账）。
    with pytest.raises(InvalidStateError) as exc:
        world.commands.advance_reallocation(_editor(), _plan_request("plan-u"))
    _assert_details(exc.value, "unknown_requires_reconcile", "status")
    # 显式对账 confirmed → 继续主链。
    reconciled = world.commands.reconcile_reallocation(
        _editor(), "plan-u",
        _reconcile_request("plan-u", channel_account_key=_CHANNEL_B,
                           reconcile_id="rec-1",
                           outcome=ChannelMutationOutcome.CONFIRMED))
    assert isinstance(reconciled, ReallocationReconcileResult)
    assert reconciled.plan.status is ReallocationStatus.SUCCEEDED
    assert reconciled.change.status is OccupancyChangeStatus.SUCCEEDED
    row = world.store.get_allocation(_SKU, _CHANNEL_B)
    assert (row.confirmed_quantity, row.unknown_exposure_quantity) == (8, 0)
    # 详情视图含对账历史。
    view = world.query.get_sku_availability("p-tshirt", _SKU, _viewer())
    assert [evidence.reconcile_id for evidence in view.history] == ["rec-1"]
    assert all(evidence.channel_account_key == _CHANNEL_B for evidence in view.history)


def test_service_rejects_without_product_write_or_in_maintenance(service_world) -> None:
    world = service_world
    viewer_context = _viewer()
    with pytest.raises(PermissionDeniedError):
        world.commands.create_reallocation(
            viewer_context, "p-tshirt", _create_request())
    # 维护只读门禁：写命令在任何 store IO 前被拒。
    world.gate.maintenance = True
    with pytest.raises(PermissionDeniedError) as exc:
        world.commands.create_reallocation(
            _editor(), "p-tshirt", _create_request())
    assert exc.value.details["reason"] == "maintenance_read_only"
    assert world.store.get_plan("plan-c1") is None


def test_service_restart_continues_over_persisted_store(service_world, db) -> None:
    world = service_world
    created = world.commands.create_reallocation(
        _editor(), "p-tshirt", _create_request())
    assert isinstance(created, ReallocationPlan)
    world.commands.approve_reallocation(_editor(), _plan_request(created.plan_id))
    world.commands.advance_reallocation(_editor(), _plan_request(created.plan_id))
    # —— 重启：同库重建全部真实组件 ——
    registry = _FakeRegistry()
    registry.add("p-tshirt", _assignment(_SKU, "p-tshirt"))
    store2 = SQLiteReallocationStore(db)
    ledger2 = SQLiteInventoryLedgerRepository(db)
    reconciliations2 = SQLiteReconciliationRepository(db)
    commands2 = AllocationCommandService(
        store=store2, reconciliations=reconciliations2, skus=registry,
        ledger=ledger2, maintenance_gate=_FakeGate(),
    )
    plan = store2.get_plan(created.plan_id)
    assert plan is not None and plan.status is ReallocationStatus.DECREASING
    advance = commands2.advance_reallocation(_editor(), _plan_request(created.plan_id))
    outcome = commands2.record_step_outcome(
        _worker(), created.plan_id,
        _channel_result(advance.plan, _CHANNEL_A, ChannelMutationOutcome.CONFIRMED))
    assert outcome.plan.status is ReallocationStatus.INCREASING
    advance2 = commands2.advance_reallocation(_editor(), _plan_request(created.plan_id))
    final = commands2.record_step_outcome(
        _worker(), created.plan_id,
        _channel_result(advance2.plan, _CHANNEL_B, ChannelMutationOutcome.CONFIRMED))
    assert final.plan.status is ReallocationStatus.SUCCEEDED
