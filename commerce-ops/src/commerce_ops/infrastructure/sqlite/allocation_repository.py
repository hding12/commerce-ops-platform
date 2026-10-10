"""SQLite 渠道库存占用 / 重分配 / 对账 Repository 实现（S5-02B，migration 12
``create-channel-allocations-and-reallocation``）。

实现 S5-02A ``application.inventory.allocation`` 冻结的两个窄 Port（
``ChannelAllocationRepository`` / ``ReconciliationRepository``）并提供重分配计划
持久化（``SQLiteReallocationRepository``，供后续 Application Service 编排）：

- **占用行 = 缓存、历史 = 权威**：``channel_allocations`` 每行保存当前
  (confirmed, unknown)，并带 writer_type/writer_id/writer_state 指针指向写入该行
  数量快照的**不可变**历史行（``occupancy_change_history`` 或
  ``reallocation_plan_history``）。读侧逐字段复核缓存与历史一致，任何损坏/篡改
  （缺历史、数量与快照不符、坏 token、负数量、未知枚举、步骤乱序）一律
  fail-closed（``ConfigurationError`` reason ``corrupt_stored_record``），不猜测、
  不回显值/SQL/路径。
- **原子提交与幂等/漂移**：每次写入（``commit_change`` / ``commit_plan_state`` /
  ``commit_step_outcome``）都在单个 ``SQLiteDatabase.transaction``（BEGIN
  IMMEDIATE）内「历史追加 + 缓存更新（必要时）」完成，全有或全无。同一
  (change_id, status) / (plan_id, status, step_index) 键重放：内容一致（稳定请求
  指纹相同）→ 成功返回且不重复写；身份/内容漂移 → 稳定 ``ConflictError``。
- **效果复核（防丢更新/防 UNKNOWN 释放）**：``commit_change`` 用冻结纯函数
  （``apply_outcome`` / ``reconcile_change``）按目标状态与当前存储行**确定性推导**
  该提交应产生的结果行并与调用方 ``resulting`` 比对 —— 基行并发变化、陈旧基行
  覆盖、用取消/普通释放删减 UNKNOWN 暴露量等一律稳定冲突（UNKNOWN 只能经对账
  ``reconcile`` 语义转入确定结果/NEEDS_REVIEW）。重分配步骤推进同理经
  ``record_reallocation_step_outcome`` / ``reconcile_reallocation_step`` 以存储态
  重算并与调用方计划比对；断点恢复读到的是上次已提交状态，不重复已确认步骤。
- **不超分配乐观 CAS**：任何使 SKU 占用合计**增加**的提交都在事务内以
  ``validate_publish_increment`` 语义复核 —— on_hand 取自 migration 11
  ``inventory_balances``（经账本 Repository 的严格余额读取），并加总该 SKU 全部
  其它渠道行；同一 SKU 并发竞争最后库存时最多一个成功，冲突抛 ``ConflictError``
  （reason ``would_over_allocate``）。盘点/缩量造成超额时超额事实可保存进入
  BLOCKED，但后续增量一律拒绝；减量/中性提交（含先减后增修复计划）不受影响。
- **对账证据纯追加**：``append`` 同 ``reconcile_id`` 内容一致重放幂等、异内容稳定
  冲突；``list`` 按 occurred_at / reconcile_id 升序确定性返回；trigger 拒绝任何
  UPDATE/DELETE。

本模块只依赖标准库 ``sqlite3``/``json``/``hashlib`` 与已冻结 Application 合同；
不读取环境变量、不读时钟（时间只来自证据 DTO）、不做授权/运行模式判断。
``internal_sku`` 一律当不透明键使用（不解析 SKU 字符串），``channel_account_key``
为不透明账号键（存储层只做 token 形状约束，绝不存账号凭据/secret）。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Sequence

from commerce_ops.application.contracts.dto import as_public
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.inventory.allocation import (
    ChannelAllocation,
    ChannelAllocationRepository,  # noqa: F401  # 文档性 Protocol 引用（runtime check）
    ChannelMutationOutcome,
    OccupancyChange,
    OccupancyChangeStatus,
    ReallocationPlan,
    ReallocationStatus,
    ReallocationStep,
    ReconcileEvidence,
    ReconciliationRepository,  # noqa: F401  # 文档性 Protocol 引用（runtime check）
    apply_outcome,
    reconcile_change,
    reconcile_reallocation_step,
    record_reallocation_step_outcome,
    transition_reallocation,
    validate_occupancy_change_transition,
)

from ._time import decode_datetime, encode_datetime
from .database import SQLiteDatabase
from .inventory_repository import _read_strict_balance  # 严格 on_hand 读取（v11 余额缓存）

# ---------------------------------------------------------------- 表 / 稳定错误

_ALLOCATION_TABLES = (
    "channel_allocations",
    "occupancy_change_history",
    "reallocation_plans",
    "reallocation_plan_steps",
    "reallocation_plan_history",
    "reconcile_evidence",
    "inventory_balances",
    "sku_assignments",
)

_CHANGE_HISTORY_TABLE = "occupancy_change_history"
_PLAN_TABLE = "reallocation_plans"
_STEP_TABLE = "reallocation_plan_steps"
_PLAN_HISTORY_TABLE = "reallocation_plan_history"
_EVIDENCE_TABLE = "reconcile_evidence"

_WRITER_CHANGE = "change"
_WRITER_PLAN = "plan"

_REFERENCE_TYPE_RE = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")

# 中性占用变更状态（不产生任何行数量变化；结果边由 effect 推导覆盖）。
_NEUTRAL_CHANGE_STATUSES = frozenset(
    {
        OccupancyChangeStatus.DRAFT,
        OccupancyChangeStatus.CONFIRMED,
        OccupancyChangeStatus.QUEUED,
        OccupancyChangeStatus.CANCELLED,
    }
)


def _schema_not_initialized() -> ConfigurationError:
    return ConfigurationError(
        "database schema is not initialized; run migrate() first",
        details={"reason": "schema_not_initialized"},
    )


def _storage_error() -> ConfigurationError:
    return ConfigurationError(
        "channel allocation storage is not available",
        details={"reason": "storage_failure"},
    )


def _corrupt_record() -> ConfigurationError:
    return ConfigurationError(
        "a stored channel allocation record is corrupt",
        details={"reason": "corrupt_stored_record"},
    )


def _unknown_sku_error() -> InvalidStateError:
    return InvalidStateError(
        "the internal sku is not registered",
        details={"field": "internal_sku", "reason": "unknown_internal_sku"},
    )


def _unknown_plan_error() -> InvalidStateError:
    return InvalidStateError(
        "the reallocation plan is not found",
        details={"field": "plan_id", "reason": "plan_not_found"},
    )


def _require_schema(conn: sqlite3.Connection) -> None:
    """写/读前确认数据库已完成迁移（避免向未迁移库泄漏 'no such table' 细节）。"""
    placeholders = ", ".join("?" for _ in (*_ALLOCATION_TABLES, "schema_migrations"))
    row = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        f" AND name IN ({placeholders})",
        (*_ALLOCATION_TABLES, "schema_migrations"),
    ).fetchone()
    if int(row[0]) != len(_ALLOCATION_TABLES) + 1:
        raise _schema_not_initialized()


def _require_assigned(conn: sqlite3.Connection, internal_sku: str) -> None:
    """写路径：SKU 必须是已注册的不可变 sku_assignments 成员（稳定错误，不靠 FK）。"""
    row = conn.execute(
        "SELECT 1 FROM sku_assignments WHERE internal_sku = ? LIMIT 1",
        (internal_sku,),
    ).fetchone()
    if row is None:
        raise _unknown_sku_error()


# ---------------------------------------------------------------- 键与值清洗


def _clean_key(value: object, *, field: str) -> str:
    """查询/写入键（internal_sku / channel_account_key / change_id / plan_id …）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a non-empty string",
            details={"field": field, "reason": "invalid_type"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    for ch in cleaned:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise InvalidArgumentError(
                f"{field} must not contain control characters",
                details={"field": field, "reason": "control_characters"},
            )
        if ch.isspace():
            raise InvalidArgumentError(
                f"{field} must not contain whitespace",
                details={"field": field, "reason": "whitespace"},
            )
    return cleaned


def _canonical_text(row: sqlite3.Row, column: str) -> str:
    """文本列：非空、无首尾空白（存储规范值；带首尾空白即篡改/损坏）。"""
    value = row[column]
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("invalid stored text")
    return value


def _optional_text(row: sqlite3.Row, column: str) -> str | None:
    """可选文本列：None 原样，否则要求规范文本。"""
    value = row[column]
    if value is None:
        return None
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("invalid stored optional text")
    return value


def _require_int_column(row: sqlite3.Row, column: str) -> int:
    """整数列：真 int（拒绝 bool/浮点/文本 —— 篡改即损坏）。"""
    value = row[column]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("invalid stored integer")
    return value


def _require_hex64(row: sqlite3.Row, column: str) -> str:
    """64 位小写十六进制指纹列（身份指纹只能被完整替换成另一 64 位指纹）。"""
    value = _canonical_text(row, column)
    if len(value) != 64 or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("invalid stored fingerprint")
    return value


# ---------------------------------------------------------------- 指纹


def _canonical(payload: object) -> str:
    """把合同安全值序列化为确定性 canonical JSON 文本（as_public 后排序）。"""
    return json.dumps(
        as_public(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )


def _change_fingerprint(change: OccupancyChange, resulting: ChannelAllocation) -> str:
    """单次占用变更提交的稳定指纹（change 快照 + 结果行数量）。"""
    payload = {
        "change_id": change.change_id,
        "operation_id": change.operation_id,
        "internal_sku": change.internal_sku,
        "channel_account_key": change.channel_account_key,
        "quantity_delta": change.quantity_delta,
        "status": change.status,
        "confirmed_quantity": resulting.confirmed_quantity,
        "unknown_exposure_quantity": resulting.unknown_exposure_quantity,
    }
    return hashlib.sha256(
        f"occupancy-change\n{_canonical(payload)}".encode("utf-8")
    ).hexdigest()


def _plan_content_fingerprint(plan: ReallocationPlan) -> str:
    """计划静态内容指纹（operation_id / internal_sku / 有序步骤；与状态无关）。"""
    payload = {
        "operation_id": plan.operation_id,
        "internal_sku": plan.internal_sku,
        "steps": [
            {
                "channel_account_key": step.channel_account_key,
                "quantity_delta": step.quantity_delta,
            }
            for step in plan.steps
        ],
    }
    return hashlib.sha256(
        f"reallocation-plan-content\n{_canonical(payload)}".encode("utf-8")
    ).hexdigest()


def _plan_state_fingerprint(plan: ReallocationPlan) -> str:
    """计划单次状态推进的稳定指纹（静态内容 + status + step_index）。"""
    payload = {
        "operation_id": plan.operation_id,
        "internal_sku": plan.internal_sku,
        "steps": [
            {
                "channel_account_key": step.channel_account_key,
                "quantity_delta": step.quantity_delta,
            }
            for step in plan.steps
        ],
        "status": plan.status,
        "step_index": plan.step_index,
    }
    return hashlib.sha256(
        f"reallocation-plan-state\n{_canonical(payload)}".encode("utf-8")
    ).hexdigest()


def _evidence_fingerprint(evidence: ReconcileEvidence) -> str:
    """一条对账证据的稳定内容指纹（全部字段）。"""
    payload = {
        "reconcile_id": evidence.reconcile_id,
        "internal_sku": evidence.internal_sku,
        "channel_account_key": evidence.channel_account_key,
        "outcome": evidence.outcome,
        "reason": evidence.reason,
        "actor_id": evidence.actor_id,
        "occurred_at": evidence.occurred_at,
        "reference_type": evidence.reference_type,
        "reference_id": evidence.reference_id,
    }
    return hashlib.sha256(
        f"reconcile-evidence\n{_canonical(payload)}".encode("utf-8")
    ).hexdigest()


# ---------------------------------------------------------------- 占用行读（缓存 + writer 复核）


def _decode_allocation_row(
    conn: sqlite3.Connection, row: sqlite3.Row, internal_sku: str, channel_account_key: str
) -> ChannelAllocation:
    """把 channel_allocations 行严格解码并复核其 writer 指向的历史快照一致。"""
    try:
        stored_sku = _canonical_text(row, "internal_sku")
        stored_channel = _canonical_text(row, "channel_account_key")
        if stored_sku != internal_sku or stored_channel != channel_account_key:
            raise ValueError("allocation row identity mismatch")
        confirmed = _require_int_column(row, "confirmed_quantity")
        unknown = _require_int_column(row, "unknown_exposure_quantity")
        if confirmed < 0 or unknown < 0:
            raise ValueError("stored allocation quantity is negative")
        writer_type = _canonical_text(row, "writer_type")
        writer_id = _canonical_text(row, "writer_id")
        writer_state = _canonical_text(row, "writer_state")
        if writer_type not in (_WRITER_CHANGE, _WRITER_PLAN):
            raise ValueError("unknown allocation writer type")
        allocation = ChannelAllocation(
            internal_sku=internal_sku,
            channel_account_key=channel_account_key,
            confirmed_quantity=confirmed,
            unknown_exposure_quantity=unknown,
        )
    except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc
    if writer_type == _WRITER_CHANGE:
        history = conn.execute(
            "SELECT status, internal_sku, channel_account_key,"
            " confirmed_after, unknown_after FROM occupancy_change_history"
            " WHERE change_id = ? AND status = ?",
            (writer_id, writer_state),
        ).fetchone()
    else:
        try:
            status_token, _, index_token = writer_state.partition(":")
            index = int(index_token) if index_token else None
        except (TypeError, ValueError):
            raise _corrupt_record()
        history = conn.execute(
            "SELECT status, step_index, channel_account_key,"
            " confirmed_after, unknown_after FROM reallocation_plan_history"
            " WHERE plan_id = ? AND status = ? AND step_index = ?",
            (writer_id, status_token, index),
        ).fetchone()
    if history is None:
        raise _corrupt_record()
    try:
        if _canonical_text(history, "channel_account_key") != channel_account_key:
            raise ValueError("writer history channel mismatch")
        after_confirmed = _require_int_column(history, "confirmed_after")
        after_unknown = _require_int_column(history, "unknown_after")
        if (
            after_confirmed != allocation.confirmed_quantity
            or after_unknown != allocation.unknown_exposure_quantity
        ):
            raise ValueError("allocation cache contradicts its writer history")
    except (TypeError, ValueError) as exc:
        raise _corrupt_record() from exc
    return allocation


def _read_allocation_row(
    conn: sqlite3.Connection, internal_sku: str, channel_account_key: str
) -> ChannelAllocation | None:
    """读某 (sku, channel) 的当前占用行；无行返回 None；损坏 fail-closed。"""
    row = conn.execute(
        "SELECT internal_sku, channel_account_key, confirmed_quantity,"
        " unknown_exposure_quantity, writer_type, writer_id, writer_state"
        " FROM channel_allocations WHERE internal_sku = ? AND channel_account_key = ?",
        (internal_sku, channel_account_key),
    ).fetchone()
    if row is None:
        return None
    return _decode_allocation_row(conn, row, internal_sku, channel_account_key)


def _allocation_rows_for_sku(
    conn: sqlite3.Connection, internal_sku: str
) -> tuple[ChannelAllocation, ...]:
    """该 SKU 的全部占用行（channel_account_key 升序；逐行复核；损坏 fail-closed）。"""
    rows = conn.execute(
        "SELECT internal_sku, channel_account_key, confirmed_quantity,"
        " unknown_exposure_quantity, writer_type, writer_id, writer_state"
        " FROM channel_allocations WHERE internal_sku = ?"
        " ORDER BY channel_account_key",
        (internal_sku,),
    ).fetchall()
    return tuple(
        _decode_allocation_row(conn, row, internal_sku, str(row["channel_account_key"]))
        for row in rows
    )


def require_inventory_at_or_above_occupancy(
    conn: sqlite3.Connection,
    *,
    internal_sku: str,
    resulting_on_hand: int,
) -> None:
    """拒绝把总库存降到已确认及 UNKNOWN 占用之下（调用方须持有写事务）。

    通过现有缓存 + writer history 的严格读取路径复用占用权威数据；BEGIN IMMEDIATE
    让库存扣减与占用增加互斥，避免先读后写竞态。库存接收/其它正向恢复不调用此守卫。
    """
    occupied = sum(
        row.total_exposure_quantity
        for row in _allocation_rows_for_sku(conn, internal_sku)
    )
    if resulting_on_hand < occupied:
        raise ConflictError(
            "inventory cannot be reduced below channel occupancy",
            details={
                "field": "on_hand",
                "reason": "inventory_below_channel_occupancy",
            },
        )


# ---------------------------------------------------------------- 不超分配 CAS / 行写入


def _assert_no_over_allocation(
    conn: sqlite3.Connection,
    *,
    internal_sku: str,
    affected_channel: str,
    base: ChannelAllocation | None,
    resulting: ChannelAllocation,
) -> None:
    """乐观 CAS：若本次提交使该 SKU 占用合计增加，则要求合计不超过 on_hand。

    on_hand 取自 migration 11 ``inventory_balances``（账本 Repository 的严格读：
    与最新流水/流水数交叉复核，损坏即 fail-closed）。其它渠道行在事务内重新读取，
    与 IMMEDIATE 锁共同保证并发竞争最后库存时最多一个成功。减量/中性提交（含
    BLOCKED 修复）不检查；超额存量事实允许保存，但后续任何增量一律
    ``ConflictError``（reason ``would_over_allocate``）。
    """
    base_total = base.total_exposure_quantity if base is not None else 0
    resulting_total = resulting.total_exposure_quantity
    if resulting_total <= base_total:
        return  # 中性或减量（重分配释放/修复路径），不触发超分配约束。
    balance = _read_strict_balance(conn, internal_sku)
    if balance is None:
        raise _unknown_sku_error()
    other_total = sum(
        row.total_exposure_quantity
        for row in _allocation_rows_for_sku(conn, internal_sku)
        if row.channel_account_key != affected_channel
    )
    if other_total + resulting_total > balance.on_hand:
        raise ConflictError(
            "this occupancy change would over-allocate the total inventory",
            details={"reason": "would_over_allocate"},
        )


def _write_allocation_row(
    conn: sqlite3.Connection,
    *,
    allocation: ChannelAllocation,
    writer_type: str,
    writer_id: str,
    writer_state: str,
) -> None:
    """在已写入历史的前提下同步占用行缓存（无行且 0/0 不建档；有行时值可归零）。"""
    if writer_type not in (_WRITER_CHANGE, _WRITER_PLAN):
        raise ValueError("invalid writer type")
    existing = conn.execute(
        "SELECT 1 FROM channel_allocations"
        " WHERE internal_sku = ? AND channel_account_key = ?",
        (allocation.internal_sku, allocation.channel_account_key),
    ).fetchone()
    if existing is None:
        if (
            allocation.confirmed_quantity == 0
            and allocation.unknown_exposure_quantity == 0
        ):
            return  # 0/0 无占用事实，不建档（历史行仍保留供审计）。
        conn.execute(
            "INSERT INTO channel_allocations"
            " (internal_sku, channel_account_key, confirmed_quantity,"
            "  unknown_exposure_quantity, writer_type, writer_id, writer_state)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                allocation.internal_sku,
                allocation.channel_account_key,
                allocation.confirmed_quantity,
                allocation.unknown_exposure_quantity,
                writer_type,
                writer_id,
                writer_state,
            ),
        )
        return
    cursor = conn.execute(
        "UPDATE channel_allocations"
        " SET confirmed_quantity = ?, unknown_exposure_quantity = ?,"
        "     writer_type = ?, writer_id = ?, writer_state = ?"
        " WHERE internal_sku = ? AND channel_account_key = ?",
        (
            allocation.confirmed_quantity,
            allocation.unknown_exposure_quantity,
            writer_type,
            writer_id,
            writer_state,
            allocation.internal_sku,
            allocation.channel_account_key,
        ),
    )
    if cursor.rowcount != 1:
        raise _corrupt_record()


def _insert_change_history(
    conn: sqlite3.Connection,
    *,
    change: OccupancyChange,
    resulting: ChannelAllocation,
    fingerprint: str,
) -> None:
    conn.execute(
        "INSERT INTO occupancy_change_history"
        " (change_id, status, operation_id, internal_sku, channel_account_key,"
        "  quantity_delta, confirmed_after, unknown_after, request_fingerprint)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            change.change_id,
            change.status.value,
            change.operation_id,
            change.internal_sku,
            change.channel_account_key,
            change.quantity_delta,
            resulting.confirmed_quantity,
            resulting.unknown_exposure_quantity,
            fingerprint,
        ),
    )


# ---------------------------------------------------------------- change 提交（效果推导）


def _zero_allocation(change: OccupancyChange) -> ChannelAllocation:
    """合成 0/0 基行（渠道尚无占用行时纯函数运算与中性校验用）。"""
    return ChannelAllocation(
        internal_sku=change.internal_sku,
        channel_account_key=change.channel_account_key,
        confirmed_quantity=0,
        unknown_exposure_quantity=0,
    )


def _expected_change_rows(
    change: OccupancyChange,
    base: ChannelAllocation | None,
    prior_status: OccupancyChangeStatus | None,
) -> tuple[ChannelAllocation, ...]:
    """按目标状态与当前基行**确定性推导**合法结果行集合（恒返回 0/0 归一基行）。

    - 中性目标（DRAFT/CONFIRMED/QUEUED/CANCELLED）：结果行必须等于基行
      （基行不存在时即 0/0，不建档）。
    - SUCCEEDED：prior=UNKNOWN 只能是对账确认（unknown 转 confirmed）；
      prior=QUEUED 只能经 apply_outcome(confirmed)；无 prior 时两种语义都试。
    - UNKNOWN / FAILED / NEEDS_REVIEW：分别按 apply-unknown / 行不变推导。
    纯函数抛出的值域错误（释放超 confirmed、exposure_mismatch 等）视为该语义在
    当前基行下不可达（调用方基行陈旧/行为错误），由调用方转稳定冲突。
    """
    target = change.status
    base_row = base if base is not None else _zero_allocation(change)
    if target in _NEUTRAL_CHANGE_STATUSES:
        return (base_row,)
    queued = OccupancyChange(
        change_id=change.change_id,
        operation_id=change.operation_id,
        internal_sku=change.internal_sku,
        channel_account_key=change.channel_account_key,
        quantity_delta=change.quantity_delta,
        status=OccupancyChangeStatus.QUEUED,
    )
    unknown_change = OccupancyChange(
        change_id=change.change_id,
        operation_id=change.operation_id,
        internal_sku=change.internal_sku,
        channel_account_key=change.channel_account_key,
        quantity_delta=change.quantity_delta,
        status=OccupancyChangeStatus.UNKNOWN,
    )
    candidates: list[ChannelAllocation] = []
    if target is OccupancyChangeStatus.SUCCEEDED:
        if prior_status is OccupancyChangeStatus.UNKNOWN:
            candidates.extend(
                _apply_or_drop(
                    reconcile_change, unknown_change, base_row, ChannelMutationOutcome.CONFIRMED
                )
            )
        elif prior_status is OccupancyChangeStatus.QUEUED:
            candidates.extend(
                _apply_or_drop(
                    apply_outcome, queued, base_row, ChannelMutationOutcome.CONFIRMED
                )
            )
        else:
            candidates.extend(
                _apply_or_drop(
                    apply_outcome, queued, base_row, ChannelMutationOutcome.CONFIRMED
                )
            )
            candidates.extend(
                _apply_or_drop(
                    reconcile_change, unknown_change, base_row, ChannelMutationOutcome.CONFIRMED
                )
            )
    elif target is OccupancyChangeStatus.RESERVED:
        candidates.extend(
            _apply_or_drop(apply_outcome, queued, base_row, ChannelMutationOutcome.UNKNOWN)
        )
    elif target is OccupancyChangeStatus.UNKNOWN:
        if prior_status is OccupancyChangeStatus.RESERVED:
            candidates.append(base_row)
        else:
            candidates.extend(
                _apply_or_drop(apply_outcome, queued, base_row, ChannelMutationOutcome.UNKNOWN)
            )
    elif target is OccupancyChangeStatus.RELEASED_NO_SIDE_EFFECT:
        if prior_status is OccupancyChangeStatus.RESERVED and base_row.unknown_exposure_quantity >= change.quantity_delta:
            candidates.append(ChannelAllocation(
                internal_sku=change.internal_sku,
                channel_account_key=change.channel_account_key,
                confirmed_quantity=base_row.confirmed_quantity,
                unknown_exposure_quantity=base_row.unknown_exposure_quantity-change.quantity_delta,
            ))
    elif target is OccupancyChangeStatus.FAILED:
        candidates.extend(
            _apply_or_drop(apply_outcome, queued, base_row, ChannelMutationOutcome.FAILED)
        )
    elif target is OccupancyChangeStatus.NEEDS_REVIEW:
        candidates.extend(
            _apply_or_drop(
                reconcile_change, unknown_change, base_row, ChannelMutationOutcome.UNKNOWN
            )
        )
        candidates.extend(
            _apply_or_drop(
                reconcile_change, unknown_change, base_row, ChannelMutationOutcome.FAILED
            )
        )
    deduped: list[ChannelAllocation] = []
    seen: set[tuple[int, int]] = set()
    for row in candidates:
        key = (row.confirmed_quantity, row.unknown_exposure_quantity)
        if key not in seen:
            seen.add(key)
            deduped.append(row)
    return tuple(deduped)


def _apply_or_drop(
    function: object,
    change: OccupancyChange,
    row: ChannelAllocation,
    outcome: ChannelMutationOutcome,
) -> tuple[ChannelAllocation, ...]:
    """调用冻结纯函数取结果行；该语义在基行下不可达（值域错误）时返回空。"""
    try:
        _, resulting = function(change, row, outcome)  # type: ignore[operator]
    except (InvalidStateError, InvalidArgumentError):
        return ()
    return (resulting,)


def _row_values_equal(left: ChannelAllocation, right: ChannelAllocation) -> bool:
    return (
        left.confirmed_quantity == right.confirmed_quantity
        and left.unknown_exposure_quantity == right.unknown_exposure_quantity
    )


def _validate_resulting_row(
    change: OccupancyChange,
    base: ChannelAllocation | None,
    resulting: ChannelAllocation,
    prior_status: OccupancyChangeStatus | None,
) -> ChannelAllocation | None:
    """核对调用方 resulting 与存储基行的确定性效果一致；返回需写入的行或 None。

    - 返回 None：本提交不改变占用行（中性 / 效果与基行相同 / 基行不存在且为 0/0）。
    - 返回 ChannelAllocation：结果行合法且与基行不同（值变化，需写缓存）。
    任何不匹配（基行并发变化、陈旧基行覆盖、用取消/普通释放删减 UNKNOWN 等）一律
    ``ConflictError``（reason ``concurrent_change``）。
    """
    expected_rows = _expected_change_rows(change, base, prior_status)
    if not expected_rows or not any(
        _row_values_equal(candidate, resulting) for candidate in expected_rows
    ):
        raise ConflictError(
            "the stored allocation row changed concurrently",
            details={"reason": "concurrent_change"},
        )
    if base is None:
        if resulting.confirmed_quantity == 0 and resulting.unknown_exposure_quantity == 0:
            return None
        return resulting
    if _row_values_equal(base, resulting):
        return None
    return resulting


# ---------------------------------------------------------------- Repository：占用行 / 变更


class SQLiteChannelAllocationRepository:
    """``ChannelAllocationRepository`` 的 SQLite 实现（migration 12 之上）。

    构造只接受 ``SQLiteDatabase``；写方法全部在单个 BEGIN IMMEDIATE 事务内完成
    「历史追加（或幂等重放）+ 占用行缓存同步」，任何失败整批零写入。见模块
    docstring 的幂等/漂移、效果复核与不超分配语义。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    # ------------------------------------------------------------ 读取

    def get_allocation(
        self, internal_sku: object, channel_account_key: object
    ) -> ChannelAllocation | None:
        """按 (internal_sku, channel_account_key) 精确返回当前占用行；无行 None。"""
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
        """返回该 SKU 的全部占用行（channel_account_key 升序）；无行返回空。"""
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

    # ------------------------------------------------------------ 原子提交

    def commit_change(
        self, change: OccupancyChange, resulting: ChannelAllocation
    ) -> None:
        """原子提交一次占用变更（记录 + 结果占用行）；重放幂等、漂移稳定冲突。

        ``resulting`` 必须与存储基行经冻结纯函数推导出的结果一致（见模块 docstring
        ``效果复核``），否则 ``ConflictError``；同 (change_id, status) 且指纹一致的
        重放直接成功返回，不重复写。
        """
        if not isinstance(change, OccupancyChange):
            raise TypeError("change must be an OccupancyChange")
        if not isinstance(resulting, ChannelAllocation):
            raise TypeError("resulting must be a ChannelAllocation")
        if (
            resulting.internal_sku != change.internal_sku
            or resulting.channel_account_key != change.channel_account_key
        ):
            raise InvalidStateError(
                "the resulting allocation row must match the occupancy change identity",
                details={
                    "field": "allocation",
                    "reason": "row_identity_mismatch",
                },
            )
        conn = self._database.connect()
        try:
            _require_schema(conn)
            _require_assigned(conn, change.internal_sku)
            with self._database.transaction(conn):
                self._commit_change_locked(conn, change, resulting)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _commit_change_locked(
        self,
        conn: sqlite3.Connection,
        change: OccupancyChange,
        resulting: ChannelAllocation,
    ) -> None:
        fingerprint = _change_fingerprint(change, resulting)
        rows = conn.execute(
            "SELECT change_id, status, operation_id, internal_sku,"
            " channel_account_key, quantity_delta, request_fingerprint"
            " FROM occupancy_change_history WHERE change_id = ? ORDER BY rowid",
            (change.change_id,),
        ).fetchall()
        same_status = None
        for row in rows:
            if str(row["status"]) == change.status.value:
                same_status = row
                break
        if same_status is not None:
            # 同键重放：指纹一致 → 幂等成功；否则内容漂移 → 稳定冲突。
            try:
                stored_fingerprint = _require_hex64(same_status, "request_fingerprint")
            except ValueError as exc:
                raise _corrupt_record() from exc
            if stored_fingerprint != fingerprint:
                raise ConflictError(
                    "this occupancy change was already committed with different content",
                    details={"reason": "change_content_mismatch"},
                )
            return
        prior_status: OccupancyChangeStatus | None = None
        if rows:
            try:
                first = rows[0]
                stored_operation = _canonical_text(first, "operation_id")
                stored_sku = _canonical_text(first, "internal_sku")
                stored_channel = _canonical_text(first, "channel_account_key")
                stored_delta = _require_int_column(first, "quantity_delta")
                last_status = OccupancyChangeStatus.parse(
                    _canonical_text(rows[-1], "status")
                )
            except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
                raise _corrupt_record() from exc
            if (
                stored_operation != change.operation_id
                or stored_sku != change.internal_sku
                or stored_channel != change.channel_account_key
                or stored_delta != change.quantity_delta
            ):
                raise ConflictError(
                    "this occupancy change was already committed under a different identity",
                    details={"reason": "change_identity_mismatch"},
                )
            prior_status = last_status
            try:
                validate_occupancy_change_transition(prior_status, change.status)
            except InvalidStateError:
                raise
        base = _read_allocation_row(conn, change.internal_sku, change.channel_account_key)
        written = _validate_resulting_row(change, base, resulting, prior_status)
        if written is not None:
            _assert_no_over_allocation(
                conn,
                internal_sku=change.internal_sku,
                affected_channel=change.channel_account_key,
                base=base,
                resulting=written,
            )
        _insert_change_history(
            conn, change=change, resulting=resulting, fingerprint=fingerprint
        )
        if written is not None:
            _write_allocation_row(
                conn,
                allocation=written,
                writer_type=_WRITER_CHANGE,
                writer_id=change.change_id,
                writer_state=change.status.value,
            )


# ---------------------------------------------------------------- Repository：对账证据


class SQLiteReconciliationRepository:
    """``ReconciliationRepository`` 的 SQLite 实现（纯追加式证据）。"""

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    def append(self, evidence: ReconcileEvidence) -> None:
        """追加一条对账证据；同 reconcile_id 内容一致重放幂等、异内容稳定冲突。"""
        if not isinstance(evidence, ReconcileEvidence):
            raise TypeError("evidence must be a ReconcileEvidence")
        fingerprint = _evidence_fingerprint(evidence)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            _require_assigned(conn, evidence.internal_sku)
            with self._database.transaction(conn):
                existing = conn.execute(
                    "SELECT request_fingerprint FROM reconcile_evidence"
                    " WHERE reconcile_id = ?",
                    (evidence.reconcile_id,),
                ).fetchone()
                if existing is not None:
                    try:
                        stored_fingerprint = _require_hex64(existing, "request_fingerprint")
                    except ValueError as exc:
                        raise _corrupt_record() from exc
                    if stored_fingerprint != fingerprint:
                        raise ConflictError(
                            "this reconcile evidence was already appended with different content",
                            details={"reason": "evidence_content_mismatch"},
                        )
                    return
                conn.execute(
                    "INSERT INTO reconcile_evidence"
                    " (reconcile_id, internal_sku, channel_account_key, outcome,"
                    "  reason, actor_id, occurred_at, reference_type, reference_id,"
                    "  request_fingerprint)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        evidence.reconcile_id,
                        evidence.internal_sku,
                        evidence.channel_account_key,
                        evidence.outcome.value,
                        evidence.reason,
                        evidence.actor_id,
                        encode_datetime(evidence.occurred_at),
                        evidence.reference_type,
                        evidence.reference_id,
                        fingerprint,
                    ),
                )
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list(
        self, internal_sku: object, channel_account_key: object
    ) -> Sequence[ReconcileEvidence]:
        """返回该 SKU+渠道的证据历史（occurred_at 升序、同刻 reconcile_id 升序）。"""
        sku = _clean_key(internal_sku, field="internal_sku")
        channel = _clean_key(channel_account_key, field="channel_account_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                rows = conn.execute(
                    "SELECT reconcile_id, internal_sku, channel_account_key,"
                    " outcome, reason, actor_id, occurred_at, reference_type,"
                    " reference_id, request_fingerprint FROM reconcile_evidence"
                    " WHERE internal_sku = ? AND channel_account_key = ?"
                    " ORDER BY occurred_at, reconcile_id",
                    (sku, channel),
                ).fetchall()
                return tuple(_decode_evidence_row(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()


def _decode_evidence_row(row: sqlite3.Row) -> ReconcileEvidence:
    try:
        reconcile_id = _canonical_text(row, "reconcile_id")
        internal_sku = _canonical_text(row, "internal_sku")
        channel = _canonical_text(row, "channel_account_key")
        outcome_token = _canonical_text(row, "outcome")
        reason = _canonical_text(row, "reason")
        actor_id = _canonical_text(row, "actor_id")
        occurred_at = decode_datetime(_canonical_text(row, "occurred_at"))
        reference_type = _optional_text(row, "reference_type")
        reference_id = _optional_text(row, "reference_id")
        _require_hex64(row, "request_fingerprint")
        if (reference_type is None) != (reference_id is None):
            raise ValueError("stored evidence reference pair is not coherent")
        if reference_type is not None and _REFERENCE_TYPE_RE.fullmatch(reference_type) is None:
            raise ValueError("stored evidence reference type is not a machine token")
        if outcome_token not in (
            ChannelMutationOutcome.CONFIRMED.value,
            ChannelMutationOutcome.UNKNOWN.value,
            ChannelMutationOutcome.FAILED.value,
        ):
            raise ValueError("unknown stored evidence outcome")
        return ReconcileEvidence(
            reconcile_id=reconcile_id,
            internal_sku=internal_sku,
            channel_account_key=channel,
            outcome=ChannelMutationOutcome.parse(outcome_token),
            reason=reason,
            actor_id=actor_id,
            occurred_at=occurred_at,
            reference_type=reference_type,
            reference_id=reference_id,
        )
    except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc


# ---------------------------------------------------------------- Repository：重分配计划


class SQLiteReallocationRepository:
    """重分配计划的 SQLite 持久化（migration 12 之上；断点恢复/续跑入口）。

    计划一旦建档，operation_id/internal_sku/有序步骤**静态不可变**（漂移即稳定
    冲突）；每次推进在单个 BEGIN IMMEDIATE 事务内「追加 reallocation_plan_history
    + 更新计划缓存（status/step_index）+（执行推进时）同步该步骤渠道占用行」。
    计划级幂等：同 (plan_id, status, step_index) 且内容一致的重放成功且不重复写。
    执行推进只接受与存储状态相邻的合法结果 —— 以冻结纯函数按存储态重算并与调用方
    计划比对；减量 FAILED/UNKNOWN 不执行后续增量由状态机保证（计划停在
    FAILED/UNKNOWN，后续步骤从未写入），重启续跑从已提交状态继续，不重复已确认
    步骤。终态（SUCCEEDED/FAILED/NEEDS_REVIEW）不再接受任何推进。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    # ------------------------------------------------------------ 读取

    def get_plan(self, plan_id: object) -> ReallocationPlan | None:
        """按 plan_id 返回当前计划；不存在返回 None；损坏/乱序 fail-closed。"""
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

    # ------------------------------------------------------------ 建档 / 中性推进 / 步骤结果

    def create_plan(self, plan: ReallocationPlan) -> None:
        """建档 DRAFT 计划（缓存 + 有序步骤 + DRAFT 历史一次事务）。"""
        if not isinstance(plan, ReallocationPlan):
            raise TypeError("plan must be a ReallocationPlan")
        if plan.status is not ReallocationStatus.DRAFT or plan.step_index != 0:
            raise InvalidStateError(
                "a reallocation plan must be created in the draft state at step zero",
                details={"field": "status", "reason": "create_requires_draft"},
            )
        conn = self._database.connect()
        try:
            _require_schema(conn)
            _require_assigned(conn, plan.internal_sku)
            with self._database.transaction(conn):
                self._create_plan_locked(conn, plan)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def commit_plan_state(self, plan: ReallocationPlan) -> None:
        """持久化一次**占用中性**的推进（DRAFT→APPROVED / APPROVED→DECREASING|INCREASING）。"""
        if not isinstance(plan, ReallocationPlan):
            raise TypeError("plan must be a ReallocationPlan")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            _require_assigned(conn, plan.internal_sku)
            with self._database.transaction(conn):
                stored = _read_plan(conn, plan.plan_id)
                if stored is None:
                    raise _unknown_plan_error()
                if stored == plan:
                    return  # 幂等重放：同状态已提交，不重复写。
                _assert_not_terminal(stored)
                if stored.status not in (
                    ReallocationStatus.DRAFT,
                    ReallocationStatus.APPROVED,
                ):
                    raise InvalidStateError(
                        "execution transitions must be recorded through step outcomes",
                        details={"field": "status", "reason": "step_transition_required"},
                    )
                expected = transition_reallocation(stored, plan.status)
                if expected != plan:
                    raise ConflictError(
                        "the reallocation plan state changed concurrently",
                        details={"reason": "concurrent_change"},
                    )
                _persist_plan_state(conn, plan=plan, affected=None)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def commit_step_outcome(
        self, plan: ReallocationPlan, outcome: ChannelMutationOutcome
    ) -> None:
        """持久化一次**步骤结果推进**（确认/UNKNOWN/FAILED；UNKNOWN 计划走对账）。

        ``plan`` 必须是调用方在**同一存储基行**上经冻结纯函数算出的新计划；仓库以
        存储态 + 存储行重算并比对，基行并发变化/陈旧计算 → 稳定冲突。占用行效果
        （含 UNKNOWN 安全占用与对账转入 confirmed）与计划状态在同一事务内落库。
        """
        if not isinstance(plan, ReallocationPlan):
            raise TypeError("plan must be a ReallocationPlan")
        resolved = ChannelMutationOutcome.parse(outcome)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            _require_assigned(conn, plan.internal_sku)
            with self._database.transaction(conn):
                stored = _read_plan(conn, plan.plan_id)
                if stored is None:
                    raise _unknown_plan_error()
                if stored == plan:
                    return  # 幂等重放：该步骤结果已提交。
                _assert_not_terminal(stored)
                if stored.status not in (
                    ReallocationStatus.DECREASING,
                    ReallocationStatus.INCREASING,
                    ReallocationStatus.UNKNOWN,
                ):
                    raise InvalidStateError(
                        "a step outcome may only be recorded while the plan is executing",
                        details={"field": "status", "reason": "not_in_execution"},
                    )
                pending_index = stored.step_index
                if pending_index >= len(stored.steps):
                    raise _corrupt_record()
                pending_step = stored.steps[pending_index]
                base = _read_allocation_row(
                    conn, stored.internal_sku, pending_step.channel_account_key
                )
                base_row = base if base is not None else ChannelAllocation(
                    internal_sku=stored.internal_sku,
                    channel_account_key=pending_step.channel_account_key,
                    confirmed_quantity=0,
                    unknown_exposure_quantity=0,
                )
                if stored.status is ReallocationStatus.UNKNOWN:
                    function = reconcile_reallocation_step
                else:
                    function = record_reallocation_step_outcome
                try:
                    expected_plan, expected_row = function(stored, base_row, resolved)
                except InvalidStateError:
                    raise
                if expected_plan != plan:
                    raise ConflictError(
                        "the reallocation plan state changed concurrently",
                        details={"reason": "concurrent_change"},
                    )
                if (
                    expected_row.internal_sku != stored.internal_sku
                    or expected_row.channel_account_key
                    != pending_step.channel_account_key
                ):
                    raise ConflictError(
                        "the reallocation step row changed concurrently",
                        details={"reason": "concurrent_change"},
                    )
                _assert_no_over_allocation(
                    conn,
                    internal_sku=stored.internal_sku,
                    affected_channel=pending_step.channel_account_key,
                    base=base,
                    resulting=expected_row,
                )
                _persist_plan_state(
                    conn,
                    plan=plan,
                    affected=(
                        pending_step.channel_account_key,
                        expected_row.confirmed_quantity,
                        expected_row.unknown_exposure_quantity,
                    ),
                )
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ 建档内部

    def _create_plan_locked(self, conn: sqlite3.Connection, plan: ReallocationPlan) -> None:
        stored = _read_plan(conn, plan.plan_id)
        if stored is not None:
            if stored == plan:
                return  # 幂等重放：同内容建档已存在。
            raise ConflictError(
                "this reallocation plan was already created with different content",
                details={"reason": "plan_content_mismatch"},
            )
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


def _assert_not_terminal(plan: ReallocationPlan) -> None:
    if plan.status in (
        ReallocationStatus.SUCCEEDED,
        ReallocationStatus.FAILED,
        ReallocationStatus.NEEDS_REVIEW,
    ):
        raise InvalidStateError(
            "a terminal reallocation plan is immutable",
            details={"field": "status", "reason": "terminal_plan_immutable"},
        )


def _persist_plan_state(
    conn: sqlite3.Connection,
    *,
    plan: ReallocationPlan,
    affected: tuple[str, int, int] | None,
) -> None:
    """事务内追加计划推进历史 + 更新计划缓存 +（affected 时）同步步骤渠道占用行。"""
    state_fingerprint = _plan_state_fingerprint(plan)
    channel: str | None = None
    confirmed_after: int | None = None
    unknown_after: int | None = None
    if affected is not None:
        channel, confirmed_after, unknown_after = affected
    conn.execute(
        "INSERT INTO reallocation_plan_history"
        " (plan_id, status, step_index, channel_account_key, confirmed_after,"
        "  unknown_after, request_fingerprint)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            plan.plan_id,
            plan.status.value,
            plan.step_index,
            channel,
            confirmed_after,
            unknown_after,
            state_fingerprint,
        ),
    )
    conn.execute(
        "UPDATE reallocation_plans SET status = ?, step_index = ?"
        " WHERE plan_id = ?",
        (plan.status.value, plan.step_index, plan.plan_id),
    )
    if affected is not None:
        _write_allocation_row(
            conn,
            allocation=ChannelAllocation(
                internal_sku=plan.internal_sku,
                channel_account_key=affected[0],
                confirmed_quantity=affected[1],
                unknown_exposure_quantity=affected[2],
            ),
            writer_type=_WRITER_PLAN,
            writer_id=plan.plan_id,
            writer_state=f"{plan.status.value}:{plan.step_index}",
        )


# ---------------------------------------------------------------- 计划读（缓存 + 历史复核）


def _read_plan(conn: sqlite3.Connection, plan_id: str) -> ReallocationPlan | None:
    """读取当前计划并复核：缓存与最新推进历史一致、静态内容指纹一致、结构合法。"""
    row = conn.execute(
        "SELECT plan_id, operation_id, internal_sku, status, step_index,"
        " content_fingerprint FROM reallocation_plans WHERE plan_id = ?",
        (plan_id,),
    ).fetchone()
    if row is None:
        orphan_history = conn.execute(
            "SELECT 1 FROM reallocation_plan_history WHERE plan_id = ? LIMIT 1",
            (plan_id,),
        ).fetchone()
        orphan_steps = conn.execute(
            "SELECT 1 FROM reallocation_plan_steps WHERE plan_id = ? LIMIT 1",
            (plan_id,),
        ).fetchone()
        if orphan_history is not None or orphan_steps is not None:
            raise _corrupt_record()
        return None
    try:
        stored_plan_id = _canonical_text(row, "plan_id")
        operation_id = _canonical_text(row, "operation_id")
        internal_sku = _canonical_text(row, "internal_sku")
        if stored_plan_id != plan_id:
            raise ValueError("plan identity mismatch")
        status_token = _canonical_text(row, "status")
        step_index = _require_int_column(row, "step_index")
        if step_index < 0:
            raise ValueError("plan step index is negative")
        content_fingerprint = _require_hex64(row, "content_fingerprint")
    except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc
    status = _parse_plan_status(status_token)
    steps = _read_plan_steps(conn, plan_id)
    latest = conn.execute(
        "SELECT status, step_index FROM reallocation_plan_history"
        " WHERE plan_id = ? ORDER BY rowid DESC LIMIT 1",
        (plan_id,),
    ).fetchone()
    if latest is None:
        raise _corrupt_record()
    try:
        if (
            _parse_plan_status(_canonical_text(latest, "status")) != status
            or _require_int_column(latest, "step_index") != step_index
        ):
            raise ValueError("plan cache contradicts its latest history")
    except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc
    try:
        plan = ReallocationPlan(
            plan_id=plan_id,
            operation_id=operation_id,
            internal_sku=internal_sku,
            steps=steps,
            status=status,
            step_index=step_index,
        )
    except (InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc
    if content_fingerprint != _plan_content_fingerprint(plan):
        raise _corrupt_record()
    return plan


def _read_plan_steps(conn: sqlite3.Connection, plan_id: str) -> tuple[ReallocationStep, ...]:
    """按 ordinal 读计划全部步骤并做单行解码（渠道唯一/先减后增由 DTO 复核）。"""
    rows = conn.execute(
        "SELECT channel_account_key, quantity_delta FROM reallocation_plan_steps"
        " WHERE plan_id = ? ORDER BY ordinal",
        (plan_id,),
    ).fetchall()

    result: list[ReallocationStep] = []
    for row in rows:
        try:
            channel = _canonical_text(row, "channel_account_key")
            delta = _require_int_column(row, "quantity_delta")
            if delta == 0:
                raise ValueError("plan step delta must not be zero")
            result.append(
                ReallocationStep(channel_account_key=channel, quantity_delta=delta)
            )
        except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
            raise _corrupt_record() from exc
    return tuple(result)


def _parse_plan_status(token: object) -> ReallocationStatus:
    try:
        return ReallocationStatus.parse(token)
    except InvalidArgumentError as exc:
        raise _corrupt_record() from exc
