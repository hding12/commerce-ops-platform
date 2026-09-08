"""统一 SQLite ``ReallocationStore`` 实现（S5-02C 存储 Port，migration 12 之上）。

``application.inventory.allocation_service.ReallocationStore`` 是 Web/CLI/Worker
三个入口编排重分配（创建/批准/推进/取消/结果回灌/显式对账）的**唯一存储写面**；
本模块在 migration 12 ``create-channel-allocations-and-reallocation`` 六表之上实现
该 Port 的全部九个方法，**直接复用** ``allocation_repository`` 的既有模块级 helper
（占用行缓存/历史严格读、追加历史、不超分配乐观 CAS、计划读/推进持久化与稳定错误
工厂），不复制冻结推导逻辑、不另起事务层：

- **单事务原子**：``save_plan`` / ``enqueue_step`` / ``apply_step_outcome`` /
  ``reconcile_step`` 各自在单个 ``SQLiteDatabase.transaction``（BEGIN IMMEDIATE）
  内原子完成「所需计划推进（追加 reallocation_plan_history + 更新缓存）+ 步骤命令
  追加（occupancy_change_history）+（结果/对账时）占用行缓存同步」，全有或全无；
  **绝不串联多个自提交 Repository**（本模块不实例化也不调用任何会自提交的
  Repository 类，全部写操作在同一连接/同一事务内经模块级 helper 完成）。读方法
  与既有 Repository 一致在 IMMEDIATE 事务内做一致性复核读。
- **占用行 = 缓存、历史 = 权威**：执行/停滞/对账推进沿用 ``allocation_repository``
  语义——``channel_allocations`` 行经 ``_persist_plan_state`` 以 plan-writer 指向
  计划推进历史；步骤命令的``occupancy_change_history`` 行同时记录同一结果行数量
  快照；两种 writer 与 ``SQLiteChannelAllocationRepository`` 的 change-writer 互
  相可读（同一库内发布/释放与重分配可交错，writer 指针随最近一次写入迁移）。
- **幂等与漂移**：计划按 (plan_id, operation_id/内容) 幂等；命令按
  (change_id, status) + 稳定指纹幂等——同身份同内容重放零新增行；身份漂移 →
  ``ConflictError``（``change_identity_mismatch`` / ``plan_content_mismatch``）；
  内容漂移 → ``ConflictError``（``change_content_mismatch`` / ``concurrent_change``）；
  增方向结果经 ``_assert_no_over_allocation`` 乐观 CAS 复核总库存硬约束（越界 →
  ``ConflictError`` reason ``would_over_allocate``，同一 SKU 并发竞争最后库存最多
  一个成功）。
- **冻结语义**：UNKNOWN 命令只能经 ``reconcile_step`` 显式对账离开（自动重发/释放
  不存在）；FAILED/终态计划不可再推进；步骤执行先减后增、断点恢复从已提交状态
  继续；减量 UNKNOWN/FAILED 后不执行后续增量（计划停在 UNKNOWN/FAILED，状态机
  无后续步骤写入）。读回逐行复核 writer 指向历史、缓存与最新推进一致、静态指纹
  一致，损坏/篡改/未知 token/负数量 fail-closed（``corrupt_stored_record``）。
- **discard_plan 语义与本 schema 的能力边界**：discard 的冻结规则（只丢弃未启动
  DRAFT/APPROVED 且无任何已入队步骤命令的计划；缺失记录幂等视为已丢弃；已启动/
  终止计划 ``InvalidStateError``）全部在方法内先执行。实际移除 = 在同一 IMMEDIATE
  事务内删除该计划的 steps/history/cache 行（FK 安全顺序）。**迁移 12 对三张 plan
  表都建了无条件 no-delete trigger**（append-only 审计），因此当前 schema 下对
  **已持久化**计划的删除会被数据库拒绝（已实测 ``IntegrityError``）——本模块把该
  情形映射为稳定 ``ConfigurationError``（reason ``plan_records_immutable``），
  fail-closed 而非假装成功；删除逻辑本身已就绪，待 schema 以 guarded-delete
  trigger（仅未启动计划可删，参照 migration 13 ``listing_plans_guarded_delete``）
  放开后即真实生效，无需改动本模块代码。从未持久化的 plan_id 与重放场景不受影响。
- **错误纪律**：``internal_sku``/``plan_id``/``change_id``/``channel_account_key``
  一律当不透明键（不解析）；公开错误只含静态 message + 稳定 reason，不泄漏
  SQL/路径/输入值。

本模块只使用标准库 ``sqlite3`` 与已冻结 Application 合同/既有模块级 helper；不读
环境变量、不读时钟、不做授权或运行模式判断；时间字段只在 DTO 出现（本 Port 无时间
字段）。``SQLiteReallocationRepository`` / ``SQLiteChannelAllocationRepository`` /
``SQLiteReconciliationRepository``（S5-02B）保持原样，本模块是服务层新冻结的窄
``ReallocationStore`` 的独立实现。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence

from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.inventory.allocation import (
    ChannelAllocation,
    ChannelMutationOutcome,
    OccupancyChange,
    OccupancyChangeStatus,
    ReallocationPlan,
    ReallocationStatus,
    reconcile_reallocation_step,
    record_reallocation_step_outcome,
    transition_reallocation,
)

from .allocation_repository import (
    _allocation_rows_for_sku,
    _assert_no_over_allocation,
    _canonical_text,
    _change_fingerprint,
    _clean_key,
    _corrupt_record,
    _insert_change_history,
    _persist_plan_state,
    _plan_content_fingerprint,
    _plan_state_fingerprint,
    _read_allocation_row,
    _read_plan,
    _require_assigned,
    _require_hex64,
    _require_int_column,
    _require_schema,
    _storage_error,
    _unknown_plan_error,
)
from .database import SQLiteDatabase

# 追加式命令历史表（与 allocation_repository 共享）。
_CHANGE_HISTORY_TABLE = "occupancy_change_history"

# 步骤结果回灌允许的目标状态（QUEUED 命令的结果边）。
_OUTCOME_STATUSES = frozenset(
    {
        OccupancyChangeStatus.SUCCEEDED,
        OccupancyChangeStatus.UNKNOWN,
        OccupancyChangeStatus.FAILED,
    }
)

# 显式对账允许的目标状态（UNKNOWN 命令的对账边）。
_RECONCILE_STATUSES = frozenset(
    {
        OccupancyChangeStatus.SUCCEEDED,
        OccupancyChangeStatus.NEEDS_REVIEW,
    }
)

# 目标状态 → 冻结纯函数使用的渠道结果 token。
_OUTCOME_TO_RESULT = {
    OccupancyChangeStatus.SUCCEEDED: ChannelMutationOutcome.CONFIRMED,
    OccupancyChangeStatus.UNKNOWN: ChannelMutationOutcome.UNKNOWN,
    OccupancyChangeStatus.FAILED: ChannelMutationOutcome.FAILED,
}


def _discard_blocked() -> ConfigurationError:
    """discard 被本 schema 的 append-only 触发器的拒绝（稳定、无细节泄漏）。"""
    return ConfigurationError(
        "reallocation plan records are permanent in the current schema;"
        " a persisted plan cannot be discarded until a guarded-delete migration"
        " permits removing never-executed plans",
        details={"reason": "plan_records_immutable"},
    )


def _invalid_change_status() -> InvalidStateError:
    return InvalidStateError(
        "this occupancy change status is not valid for this operation",
        details={"field": "status", "reason": "invalid_status"},
    )


def _step_not_enqueued() -> InvalidStateError:
    return InvalidStateError(
        "a step outcome may only be recorded after its command has been enqueued",
        details={"field": "status", "reason": "step_not_enqueued"},
    )


def _reconcile_requires_unknown() -> InvalidStateError:
    return InvalidStateError(
        "only an UNKNOWN step command may be reconciled",
        details={"field": "status", "reason": "reconcile_requires_unknown"},
    )


def _reconcile_required() -> InvalidStateError:
    return InvalidStateError(
        "an UNKNOWN step can only be resolved by an explicit reconcile",
        details={"field": "status", "reason": "reconcile_required"},
    )


def _outcome_drift() -> InvalidStateError:
    return InvalidStateError(
        "the recorded step outcome is already confirmed;"
        " a different outcome cannot be applied",
        details={"field": "status", "reason": "outcome_drift"},
    )


def _failed_terminal() -> InvalidStateError:
    return InvalidStateError(
        "the reallocation plan already failed and cannot accept another outcome",
        details={"field": "status", "reason": "failed_terminal"},
    )


def _needs_review_terminal() -> InvalidStateError:
    return InvalidStateError(
        "a needs-review step can only be handled by an explicit manual action",
        details={"field": "status", "reason": "needs_review_terminal"},
    )


def _invalid_transition() -> InvalidStateError:
    return InvalidStateError(
        "this occupancy change status transition is not allowed",
        details={"field": "status", "reason": "invalid_transition"},
    )


def _plan_not_cancellable() -> InvalidStateError:
    return InvalidStateError(
        "only an unstarted DRAFT or APPROVED reallocation plan may be discarded",
        details={"field": "status", "reason": "plan_not_cancellable"},
    )


def _zero_row(internal_sku: str, channel_account_key: str) -> ChannelAllocation:
    """合成 0/0 基行（渠道尚无占用行时纯函数运算与中性提交用）。"""
    return ChannelAllocation(
        internal_sku=internal_sku,
        channel_account_key=channel_account_key,
        confirmed_quantity=0,
        unknown_exposure_quantity=0,
    )


# ---------------------------------------------------------------- 命令历史读（严格解码）


def _read_change_history_rows(
    conn: sqlite3.Connection, change_id: str
) -> tuple[tuple[OccupancyChangeStatus, str, str, str, int, str], ...] | None:
    """读某 change_id 的全部追加历史（rowid 升序）并做单行严格解码。

    每行解码出 ``(status, operation_id, internal_sku, channel_account_key,
    quantity_delta, request_fingerprint)``；任意行损坏/篡改（坏 token、坏形状、
    非 64 位指纹、零 delta）→ 损坏记录。所有行必须携带同一身份（change_id 全库
    唯一，身份漂移即篡改）。无任何行返回 None。
    """
    rows = conn.execute(
        "SELECT change_id, status, operation_id, internal_sku, channel_account_key,"
        " quantity_delta, request_fingerprint FROM occupancy_change_history"
        " WHERE change_id = ? ORDER BY rowid",
        (change_id,),
    ).fetchall()
    if not rows:
        return None
    decoded: list[tuple[OccupancyChangeStatus, str, str, str, int, str]] = []
    for row in rows:
        try:
            stored_id = _canonical_text(row, "change_id")
            if stored_id != change_id:
                raise ValueError("change identity mismatch")
            status = OccupancyChangeStatus.parse(_canonical_text(row, "status"))
            operation_id = _canonical_text(row, "operation_id")
            internal_sku = _canonical_text(row, "internal_sku")
            channel_account_key = _canonical_text(row, "channel_account_key")
            delta = _require_int_column(row, "quantity_delta")
            if delta == 0:
                raise ValueError("stored change delta must not be zero")
            _require_hex64(row, "request_fingerprint")
        except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
            raise _corrupt_record() from exc
        decoded.append(
            (status, operation_id, internal_sku, channel_account_key, delta,
             str(row["request_fingerprint"]))
        )
    identity = decoded[0][1:5]
    for entry in decoded[1:]:
        if entry[1:5] != identity:
            raise _corrupt_record()
    return tuple(decoded)


def _read_change(
    conn: sqlite3.Connection, change_id: str
) -> OccupancyChange | None:
    """读某 change_id 的当前命令（= 最新已提交状态）；无行返回 None。"""
    decoded = _read_change_history_rows(conn, change_id)
    if decoded is None:
        return None
    status, operation_id, internal_sku, channel_account_key, delta, _ = decoded[-1]
    return OccupancyChange(
        change_id=change_id,
        operation_id=operation_id,
        internal_sku=internal_sku,
        channel_account_key=channel_account_key,
        quantity_delta=delta,
        status=status,
    )


def _queued_change_resulting(
    conn: sqlite3.Connection, change: OccupancyChange
) -> ChannelAllocation:
    """QUEUED（中性）命令落历史时的结果行 = 当前占用行（无行 = 0/0）。"""
    base = _read_allocation_row(conn, change.internal_sku, change.channel_account_key)
    return base if base is not None else _zero_row(
        change.internal_sku, change.channel_account_key
    )


def _queued_step_mismatch() -> InvalidStateError:
    return InvalidStateError(
        "the queued command must match the pending reallocation step",
        details={"field": "change", "reason": "step_mismatch"},
    )


def _no_pending_step() -> InvalidStateError:
    return InvalidStateError(
        "the reallocation plan has no pending step to execute",
        details={"field": "status", "reason": "no_pending_step"},
    )


# ---------------------------------------------------------------- 统一 SQLite ReallocationStore


class SQLiteReallocationStore:
    """``ReallocationStore`` 的统一 SQLite 实现（migration 12 之上）。

    构造只接受 ``SQLiteDatabase``；九个方法与 Port 语义一一对应，见模块 docstring
    与 ``allocation_service.ReallocationStore``（runtime_checkable Protocol）。
    所有写方法各自在单个 BEGIN IMMEDIATE 事务内原子更新所需的计划推进历史/缓存、
    步骤命令追加历史与占用行缓存；不实例化任何会自提交的 Repository，无半状态。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    # ------------------------------------------------------------ 只读

    def get_plan(self, plan_id: object) -> ReallocationPlan | None:
        """按 plan_id 精确返回当前计划；不存在返回 None（非法键抛 InvalidArgumentError）。"""
        cleaned = _clean_key(plan_id, field="plan_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                return _read_plan(conn, cleaned)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_change(self, change_id: object) -> OccupancyChange | None:
        """按 change_id 精确返回步骤命令（最新已提交状态）；无记录返回 None。"""
        cleaned = _clean_key(change_id, field="change_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                return _read_change(conn, cleaned)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_allocation(
        self, internal_sku: object, channel_account_key: object
    ) -> ChannelAllocation | None:
        """按 (internal_sku, channel_account_key) 精确返回占用行；无行返回 None。"""
        sku = _clean_key(internal_sku, field="internal_sku")
        channel = _clean_key(channel_account_key, field="channel_account_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                return _read_allocation_row(conn, sku, channel)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_allocations(self, internal_sku: object) -> Sequence[ChannelAllocation]:
        """返回该 SKU 的全部占用行（channel_account_key 升序，确定性）。"""
        sku = _clean_key(internal_sku, field="internal_sku")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                return _allocation_rows_for_sku(conn, sku)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ 写：计划建档/纯迁移

    def save_plan(self, plan: ReallocationPlan) -> None:
        """创建/推进计划记录（DRAFT 创建与 DRAFT→APPROVED 纯迁移）。

        同 (plan_id, operation_id) 且内容一致的重放幂等零新增；内容漂移 →
        ``ConflictError``；计划启动（APPROVED→执行态）只允许经
        ``enqueue_step`` 与 QUEUED 命令原子落库，本方法不直接接受。
        """
        if not isinstance(plan, ReallocationPlan):
            raise TypeError("plan must be a ReallocationPlan")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            _require_assigned(conn, plan.internal_sku)
            with self._database.transaction(conn):
                self._save_plan_locked(conn, plan)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _save_plan_locked(self, conn: sqlite3.Connection, plan: ReallocationPlan) -> None:
        stored = _read_plan(conn, plan.plan_id)
        if stored is None:
            if plan.status is not ReallocationStatus.DRAFT or plan.step_index != 0:
                raise InvalidStateError(
                    "a reallocation plan must be created in the draft state at step zero",
                    details={"field": "status", "reason": "create_requires_draft"},
                )
            self._create_plan_rows(conn, plan)
            return
        if stored == plan:
            return  # 幂等重放：同状态同内容已提交，不重复写。
        if (
            stored.operation_id != plan.operation_id
            or stored.internal_sku != plan.internal_sku
            or stored.steps != plan.steps
        ):
            raise ConflictError(
                "this reallocation plan was already created with different content",
                details={"reason": "plan_content_mismatch"},
            )
        # 内容一致但状态不同 → 只允许中性纯迁移 DRAFT→APPROVED（启动走 enqueue_step）。
        if plan.status is not ReallocationStatus.APPROVED:
            if plan.status in (
                ReallocationStatus.DECREASING,
                ReallocationStatus.INCREASING,
            ):
                raise InvalidStateError(
                    "execution transitions must be recorded through step outcomes",
                    details={"field": "status", "reason": "step_transition_required"},
                )
            raise _invalid_transition()
        if stored.status is not ReallocationStatus.DRAFT:
            raise _invalid_transition()
        expected = transition_reallocation(stored, ReallocationStatus.APPROVED)
        if expected != plan:
            raise ConflictError(
                "the reallocation plan state changed concurrently",
                details={"reason": "concurrent_change"},
            )
        _persist_plan_state(conn, plan=plan, affected=None)

    def _create_plan_rows(self, conn: sqlite3.Connection, plan: ReallocationPlan) -> None:
        """建档 DRAFT 计划：缓存 + 有序步骤 + DRAFT 推进历史（与 S5-02B 相同布局）。"""
        content_fingerprint = _plan_content_fingerprint(plan)
        state_fingerprint = _plan_state_fingerprint(plan)
        conn.execute(
            "INSERT INTO reallocation_plans"
            " (plan_id, operation_id, internal_sku, status, step_index,"
            "  content_fingerprint)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                plan.plan_id,
                plan.operation_id,
                plan.internal_sku,
                plan.status.value,
                plan.step_index,
                content_fingerprint,
            ),
        )
        for ordinal, step in enumerate(plan.steps):
            conn.execute(
                "INSERT INTO reallocation_plan_steps"
                " (plan_id, ordinal, channel_account_key, quantity_delta)"
                " VALUES (?, ?, ?, ?)",
                (
                    plan.plan_id,
                    ordinal,
                    step.channel_account_key,
                    step.quantity_delta,
                ),
            )
        conn.execute(
            "INSERT INTO reallocation_plan_history"
            " (plan_id, status, step_index, channel_account_key, confirmed_after,"
            "  unknown_after, request_fingerprint)"
            " VALUES (?, ?, ?, NULL, NULL, NULL, ?)",
            (
                plan.plan_id,
                plan.status.value,
                plan.step_index,
                state_fingerprint,
            ),
        )

    # ------------------------------------------------------------ 写：步骤入队

    def enqueue_step(self, plan: ReallocationPlan, change: OccupancyChange) -> None:
        """原子写入推进后的计划（含 APPROVED→执行态首步启动）与该步 QUEUED 命令。

        占用行不变（中性）；命令按 (change_id, status) + 指纹幂等重放；实现先校验
        命令与计划待执行步骤一致（sku/channel/delta/status=QUEUED），再在同一事务
        内追加推进历史（启动时）与 QUEUED 命令历史。
        """
        if not isinstance(plan, ReallocationPlan):
            raise TypeError("plan must be a ReallocationPlan")
        if not isinstance(change, OccupancyChange):
            raise TypeError("change must be an OccupancyChange")
        if change.status is not OccupancyChangeStatus.QUEUED:
            raise InvalidStateError(
                "an enqueued step command must be QUEUED",
                details={"field": "change", "reason": "invalid_status"},
            )
        self._validate_queued_step(plan, change)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            _require_assigned(conn, plan.internal_sku)
            with self._database.transaction(conn):
                self._enqueue_step_locked(conn, plan, change)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _validate_queued_step(plan: ReallocationPlan, change: OccupancyChange) -> None:
        """命令与计划待执行步骤一致（服务调用前的结构性校验，无 IO）。"""
        if plan.step_index >= len(plan.steps):
            raise _no_pending_step()
        pending = plan.steps[plan.step_index]
        if (
            change.operation_id != plan.operation_id
            or change.internal_sku != plan.internal_sku
            or change.channel_account_key != pending.channel_account_key
            or change.quantity_delta != pending.quantity_delta
        ):
            raise _queued_step_mismatch()

    def _enqueue_step_locked(
        self, conn: sqlite3.Connection, plan: ReallocationPlan, change: OccupancyChange
    ) -> None:
        stored = _read_plan(conn, plan.plan_id)
        if stored is None:
            raise _unknown_plan_error()
        if (
            stored.operation_id != plan.operation_id
            or stored.internal_sku != plan.internal_sku
            or stored.steps != plan.steps
        ):
            raise ConflictError(
                "this reallocation plan was already created with different content",
                details={"reason": "plan_content_mismatch"},
            )
        # 计划部分：启动（APPROVED→DECREASING/INCREASING）或同状态续推进（重放）。
        start_plan: ReallocationPlan | None = None
        if stored != plan:
            expected = transition_reallocation(stored, plan.status)
            if expected != plan:
                raise ConflictError(
                    "the reallocation plan state changed concurrently",
                    details={"reason": "concurrent_change"},
                )
            start_plan = plan
        # 命令部分：同 change_id 幂等/漂移判定。
        decoded = _read_change_history_rows(conn, change.change_id)
        resulting = _queued_change_resulting(conn, change)
        if decoded is None:
            if start_plan is not None:
                _persist_plan_state(conn, plan=plan, affected=None)
            _insert_change_history(
                conn,
                change=change,
                resulting=resulting,
                fingerprint=_change_fingerprint(change, resulting),
            )
            return
        if decoded[0][1:5] != (
            change.operation_id,
            change.internal_sku,
            change.channel_account_key,
            change.quantity_delta,
        ):
            # 身份字段逐行一致已由解码保证；与本次命令不同 → 身份漂移。
            raise ConflictError(
                "this occupancy change was already committed under a different identity",
                details={"reason": "change_identity_mismatch"},
            )
        queued_entries = [entry for entry in decoded if entry[0] is OccupancyChangeStatus.QUEUED]
        if not queued_entries:
            raise _invalid_transition()
        if start_plan is not None:
            _persist_plan_state(conn, plan=plan, affected=None)
        # 同键重放：指纹一致 → 幂等成功（不重复写）；否则内容漂移 → 稳定冲突。
        _, _, _, _, _, stored_fingerprint = queued_entries[-1]
        if stored_fingerprint != _change_fingerprint(change, resulting):
            raise ConflictError(
                "this occupancy change was already committed with different content",
                details={"reason": "change_content_mismatch"},
            )
        return

    # ------------------------------------------------------------ 写：步骤结果回灌

    def apply_step_outcome(
        self,
        plan: ReallocationPlan,
        change: OccupancyChange,
        resulting: ChannelAllocation,
    ) -> None:
        """原子持久化结果推进（计划 + 命令 SUCCEEDED/UNKNOWN/FAILED + 占用行）。

        对增方向 CONFIRMED 结果以乐观 CAS 复核硬约束（越界 → ``ConflictError``）；
        按 change 身份幂等重放（同结果同内容零新增；漂移稳定冲突）。
        """
        if not isinstance(plan, ReallocationPlan):
            raise TypeError("plan must be a ReallocationPlan")
        if not isinstance(change, OccupancyChange):
            raise TypeError("change must be an OccupancyChange")
        if not isinstance(resulting, ChannelAllocation):
            raise TypeError("resulting must be a ChannelAllocation")
        if change.status not in _OUTCOME_STATUSES:
            raise _invalid_change_status()
        if (
            resulting.internal_sku != change.internal_sku
            or resulting.channel_account_key != change.channel_account_key
        ):
            raise InvalidStateError(
                "the resulting allocation row must match the occupancy change identity",
                details={"field": "allocation", "reason": "row_identity_mismatch"},
            )
        conn = self._database.connect()
        try:
            _require_schema(conn)
            _require_assigned(conn, plan.internal_sku)
            with self._database.transaction(conn):
                self._record_state_locked(
                    conn,
                    plan=plan,
                    change=change,
                    resulting=resulting,
                    outcome=_OUTCOME_TO_RESULT[change.status],
                    use_reconcile=False,
                )
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ 写：显式对账

    def reconcile_step(
        self,
        plan: ReallocationPlan,
        change: OccupancyChange,
        resulting: ChannelAllocation,
    ) -> None:
        """原子持久化显式对账（计划 + 命令 SUCCEEDED/NEEDS_REVIEW + 占用行）。

        结果 unknown/failed 时占用不变（→ NEEDS_REVIEW）；按 change 身份幂等重放。
        """
        if not isinstance(plan, ReallocationPlan):
            raise TypeError("plan must be a ReallocationPlan")
        if not isinstance(change, OccupancyChange):
            raise TypeError("change must be an OccupancyChange")
        if not isinstance(resulting, ChannelAllocation):
            raise TypeError("resulting must be a ChannelAllocation")
        if change.status not in _RECONCILE_STATUSES:
            raise _invalid_change_status()
        if (
            resulting.internal_sku != change.internal_sku
            or resulting.channel_account_key != change.channel_account_key
        ):
            raise InvalidStateError(
                "the resulting allocation row must match the occupancy change identity",
                details={"field": "allocation", "reason": "row_identity_mismatch"},
            )
        conn = self._database.connect()
        try:
            _require_schema(conn)
            _require_assigned(conn, plan.internal_sku)
            with self._database.transaction(conn):
                self._record_state_locked(
                    conn,
                    plan=plan,
                    change=change,
                    resulting=resulting,
                    outcome=(
                        ChannelMutationOutcome.CONFIRMED
                        if change.status is OccupancyChangeStatus.SUCCEEDED
                        else ChannelMutationOutcome.FAILED
                    ),
                    use_reconcile=True,
                )
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ 写：共用结果/对账内核

    def _record_state_locked(
        self,
        conn: sqlite3.Connection,
        *,
        plan: ReallocationPlan,
        change: OccupancyChange,
        resulting: ChannelAllocation,
        outcome: ChannelMutationOutcome,
        use_reconcile: bool,
    ) -> None:
        """结果回灌/对账共用事务内核（调用方已在单事务内）。

        先核对存储命令历史（已入队/身份/最近状态），再以冻结纯函数按**存储态**重算
        计划与结果行并逐一与调用方比对（并发/陈旧基行 → ``ConflictError``），随后
        以乐观 CAS 复核不超分配，最后追加计划推进历史 + 命令历史 + 同步占用行。
        """
        stored = _read_plan(conn, plan.plan_id)
        if stored is None:
            raise _unknown_plan_error()
        decoded = _read_change_history_rows(conn, change.change_id)
        if decoded is None:
            raise _step_not_enqueued()
        if decoded[0][1:5] != (
            change.operation_id,
            change.internal_sku,
            change.channel_account_key,
            change.quantity_delta,
        ):
            raise ConflictError(
                "this occupancy change was already committed under a different identity",
                details={"reason": "change_identity_mismatch"},
            )
        latest_status = decoded[-1][0]
        if latest_status is change.status:
            self._replay_recorded_state(conn, stored, plan, change, resulting)
            return
        if latest_status is not OccupancyChangeStatus.QUEUED and not use_reconcile:
            self._raise_outcome_blocked(latest_status)
            return
        if latest_status is not OccupancyChangeStatus.UNKNOWN and use_reconcile:
            self._raise_reconcile_blocked(latest_status)
            return
        # 首次施加：以存储态重算。
        base = _read_allocation_row(
            conn, stored.internal_sku, change.channel_account_key
        )
        base_row = base if base is not None else _zero_row(
            stored.internal_sku, change.channel_account_key
        )
        function = reconcile_reallocation_step if use_reconcile else record_reallocation_step_outcome
        expected_plan, expected_row = function(stored, base_row, outcome)
        if expected_plan != plan:
            raise ConflictError(
                "the reallocation plan state changed concurrently",
                details={"reason": "concurrent_change"},
            )
        if expected_row != resulting:
            raise ConflictError(
                "the reallocation step row changed concurrently",
                details={"reason": "concurrent_change"},
            )
        _assert_no_over_allocation(
            conn,
            internal_sku=stored.internal_sku,
            affected_channel=change.channel_account_key,
            base=base,
            resulting=resulting,
        )
        _persist_plan_state(
            conn,
            plan=plan,
            affected=(
                change.channel_account_key,
                resulting.confirmed_quantity,
                resulting.unknown_exposure_quantity,
            ),
        )
        _insert_change_history(
            conn,
            change=change,
            resulting=resulting,
            fingerprint=_change_fingerprint(change, resulting),
        )

    def _replay_recorded_state(
        self,
        conn: sqlite3.Connection,
        stored: ReallocationPlan,
        plan: ReallocationPlan,
        change: OccupancyChange,
        resulting: ChannelAllocation,
    ) -> None:
        """同状态重放：存储命令已处于目标状态——同内容同计划幂等成功，漂移稳定冲突。"""
        if stored != plan:
            raise ConflictError(
                "the reallocation plan state changed concurrently",
                details={"reason": "concurrent_change"},
            )
        decoded = _read_change_history_rows(conn, change.change_id)
        assert decoded is not None
        _, _, _, _, _, stored_fingerprint = decoded[-1]
        if stored_fingerprint != _change_fingerprint(change, resulting):
            raise ConflictError(
                "this occupancy change was already committed with different content",
                details={"reason": "change_content_mismatch"},
            )
        return

    @staticmethod
    def _raise_outcome_blocked(status: OccupancyChangeStatus) -> None:
        """结果回灌时命令已不在 QUEUED 且目标不同：冻结语义拒绝。"""
        if status is OccupancyChangeStatus.UNKNOWN:
            raise _reconcile_required()
        if status is OccupancyChangeStatus.SUCCEEDED:
            raise _outcome_drift()
        if status is OccupancyChangeStatus.FAILED:
            raise _failed_terminal()
        if status is OccupancyChangeStatus.NEEDS_REVIEW:
            raise _needs_review_terminal()
        raise _invalid_transition()

    @staticmethod
    def _raise_reconcile_blocked(status: OccupancyChangeStatus) -> None:
        """对账时命令不在 UNKNOWN 且目标不同：冻结语义拒绝。"""
        if status is OccupancyChangeStatus.SUCCEEDED:
            raise _outcome_drift()
        if status is OccupancyChangeStatus.NEEDS_REVIEW:
            raise _needs_review_terminal()
        raise _reconcile_requires_unknown()

    # ------------------------------------------------------------ 写：取消/丢弃

    def discard_plan(self, plan_id: object) -> None:
        """丢弃未启动（DRAFT/APPROVED）且无任何已入队步骤命令的计划（幂等）。

        记录不存在视为已丢弃（幂等成功）；已启动/终止计划或已入队命令 →
        ``InvalidStateError``（``plan_not_cancellable``）。实际移除 = 单事务内按
        FK 安全顺序删除该计划的历史/步骤/缓存行；**迁移 12 的三张 plan 表均为
        append-only（无条件 no-delete trigger）**，当前 schema 下对已持久化计划的
        删除被数据库拒绝，映射为稳定 ``ConfigurationError``
        （``plan_records_immutable``，fail-closed，不假装成功）；删除逻辑待
        guarded-delete 迁移放开后即真实生效（见模块 docstring）。
        """
        cleaned = _clean_key(plan_id, field="plan_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                self._discard_plan_locked(conn, cleaned)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _discard_plan_locked(self, conn: sqlite3.Connection, plan_id: str) -> None:
        try:
            plan = _read_plan(conn, plan_id)
            if plan is None:
                return  # 幂等：从未建档/已丢弃。
            if plan.status not in (
                ReallocationStatus.DRAFT,
                ReallocationStatus.APPROVED,
            ):
                raise _plan_not_cancellable()
            command_ids = tuple(
                f"{plan_id}.step.{index}" for index in range(len(plan.steps))
            )
            if command_ids:
                placeholders = ", ".join("?" for _ in command_ids)
                row = conn.execute(
                    "SELECT count(*) FROM occupancy_change_history"
                    f" WHERE change_id IN ({placeholders})",
                    command_ids,
                ).fetchone()
                if int(row[0]) != 0:
                    raise _plan_not_cancellable()
            # FK 安全顺序：先子行（steps 引用 plans）与无 FK 的 history，最后缓存。
            conn.execute(
                "DELETE FROM reallocation_plan_steps WHERE plan_id = ?", (plan_id,)
            )
            conn.execute(
                "DELETE FROM reallocation_plan_history WHERE plan_id = ?", (plan_id,)
            )
            conn.execute(
                "DELETE FROM reallocation_plans WHERE plan_id = ?", (plan_id,)
            )
        except sqlite3.IntegrityError as exc:
            # 迁移 12 的无条件 append-only trigger 拒绝删除任何计划行。
            raise _discard_blocked() from exc


