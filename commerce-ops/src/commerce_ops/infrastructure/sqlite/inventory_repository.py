"""SQLiteInventoryLedgerRepository 实现（S5-01B，migration 11
``create-inventory-ledger-and-purchase-cost``）。

实现 S5-01A ``application.inventory.InventoryLedgerRepository`` Protocol，在
migration 11 冻结的四张库存表（``inventory_operations`` / ``inventory_movements`` /
``inventory_balances`` / ``purchase_cost_records``）之上落地：

- **流水是权威事实、余额是可重算缓存**：每次原子提交（``commit_adjustment`` /
  ``commit_stocktake`` / ``commit_reclassify``）在**单个 BEGIN IMMEDIATE 事务**内
  追加该操作的 ``inventory_operations`` 身份行 + 全部 ``inventory_movements`` +
  以 revision CAS 更新/开户 ``inventory_balances``；任一步失败整批零写入。余额行
  从不独立于流水修改：开户只能由带 INITIAL 流水的原子提交（正常由 SKU Apply 的
  migration 11 trigger 在同一事务完成）或本 Repository 开户路径完成。
- **幂等与身份漂移**：操作行保存 ``kind`` + ``idempotency_key``（全局 UNIQUE）+
  稳定请求指纹（64 位小写十六进制）。重放（同 operation_id + 同 idempotency_key +
  同指纹）返回既有提交结果，不追加流水、不 bump revision；同 operation_id 但
  idempotency_key/内容不同 → 稳定 ``ConflictError``；idempotency_key 已被其它
  operation_id 占用 → ``IdempotencyConflictError``。错误 message/details 恒为固定
  安全文本，不回显输入值、SQL 或路径。
- **跨行校验**：提交前以该 SKU 当前余额为前项调用 ``validate_balance_transition``
  （INITIAL 开户/余额公式/非负），任何 SKU 校验失败整体拒绝；同一 SKU 并发提交由
  IMMEDIATE 锁 + revision CAS 双重串行化，fail-closed 不丢更新。重分类**先 OUT 后
  IN** 写入（同 operation 查询保序），两侧数量守恒，source 不足整体拒绝。
- **读回 fail-closed**：逐字段严格解码并复核——余额 on_hand 必须等于该 SKU 最新
  流水 resulting_balance、revision 必须等于该 SKU 流水总数、updated_at 必须等于
  最新流水时间；流水行必须引用存在的 operation 且 idempotency_key/occurred_at/
  类型-类别映射一致；损坏/未知枚举/不一致一律 ``ConfigurationError``
  （reason ``corrupt_stored_record``），不猜测、不静默归一化、不回显行值。
- 本类只依赖标准库 ``sqlite3``/``hashlib``/``json``/``uuid`` 与既有 Application
  DTO/合同；不读取环境变量、不读运行模式、不做授权、不执行 SKU Apply 或文件 IO。
  ``movement_id`` 由实现生成（uuid4 hex）；时间一律取自请求 ``occurred_at``，
  本类不读取时钟。

本模块不使用 ``purchase_cost_records``（见 ``inventory_cost_repository.py``）。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from dataclasses import replace
from collections.abc import Sequence
from datetime import datetime

from commerce_ops.application.contracts.dto import as_public
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.inventory import (
    InventoryAdjustmentRequest,
    InventoryAdjustmentResult,
    InventoryBalance,
    InventoryLedgerRepository,  # noqa: F401  # 文档性 Protocol 引用（runtime check）
    InventoryMovement,
    MovementType,
    SkuReclassifyRequest,
    SkuReclassifyResult,
    StocktakeRequest,
    StocktakeResult,
    validate_balance_transition,
)

from ._time import decode_datetime, encode_datetime
from .database import SQLiteDatabase

# ---------------------------------------------------------------- 表 / 稳定错误

_LEDGER_TABLES = (
    "inventory_operations",
    "inventory_movements",
    "inventory_balances",
    "sku_assignments",
)

_KIND_ADJUSTMENT = "adjustment"
_KIND_STOCKTAKE = "stocktake"
_KIND_RECLASSIFY = "reclassify"

# 流水类型 -> 所属 operation 类别（读回复核 operation 行一致性）。
_TYPE_KINDS = {
    "initial": _KIND_ADJUSTMENT,
    "receipt": _KIND_ADJUSTMENT,
    "manual_adjustment": _KIND_ADJUSTMENT,
    "stocktake_adjustment": _KIND_STOCKTAKE,
    "sku_reclassify_out": _KIND_RECLASSIFY,
    "sku_reclassify_in": _KIND_RECLASSIFY,
}

_MOVEMENT_SELECT = (
    "SELECT m.movement_id, m.operation_id, m.internal_sku, m.movement_type,"
    " m.quantity_delta, m.resulting_balance, m.reason, m.actor_id,"
    " m.idempotency_key, m.occurred_at, m.reference_type, m.reference_id,"
    " o.kind AS op_kind, o.idempotency_key AS op_idempotency_key,"
    " o.occurred_at AS op_occurred_at"
    " FROM inventory_movements AS m"
    " LEFT JOIN inventory_operations AS o ON o.operation_id = m.operation_id"
)


def _schema_not_initialized() -> ConfigurationError:
    return ConfigurationError(
        "database schema is not initialized; run migrate() first",
        details={"reason": "schema_not_initialized"},
    )


def _storage_error() -> ConfigurationError:
    return ConfigurationError(
        "inventory ledger storage is not available",
        details={"reason": "storage_failure"},
    )


def _corrupt_record() -> ConfigurationError:
    return ConfigurationError(
        "a stored inventory record is corrupt",
        details={"reason": "corrupt_stored_record"},
    )


def _unknown_sku_error() -> InvalidStateError:
    return InvalidStateError(
        "the internal sku is not registered",
        details={"field": "internal_sku", "reason": "unknown_internal_sku"},
    )


def _require_schema(conn: sqlite3.Connection) -> None:
    """写/读前确认数据库已完成迁移（避免向未迁移库泄漏 'no such table' 细节）。"""
    placeholders = ", ".join("?" for _ in (*_LEDGER_TABLES, "schema_migrations"))
    row = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        f" AND name IN ({placeholders})",
        (*_LEDGER_TABLES, "schema_migrations"),
    ).fetchone()
    if int(row[0]) != len(_LEDGER_TABLES) + 1:
        raise _schema_not_initialized()


# ---------------------------------------------------------------- 键与值清洗


def _clean_key(value: object, *, field: str) -> str:
    """查询/写入键（internal_sku / operation_id / idempotency_key）。

    与 ``application.inventory`` 合同身份清洗语义一致：去首尾空白后必须非空、不含
    控制字符、不含任何内部空白；返回规范值。失败抛 ``InvalidArgumentError``
    （reason 稳定，不回显输入值）。
    """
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


def _clean_limit(value: object, *, field: str = "limit") -> int:
    """limit：必须为正整数（拒绝 bool/0/负数/非整数）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidArgumentError(
            f"{field} must be a positive integer",
            details={"field": field, "reason": "invalid_type"},
        )
    if value < 1:
        raise InvalidArgumentError(
            f"{field} must be a positive integer",
            details={"field": field, "reason": "not_positive"},
        )
    return value


def _canonical_text(row: sqlite3.Row, column: str) -> str:
    """文本列：非空、无首尾空白（存储规范值；带首尾空白即篡改/损坏）。"""
    value = row[column]
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("invalid stored text")
    return value


def _optional_text(row: sqlite3.Row, column: str) -> str | None:
    """可选文本列（reference_*）：None 原样，否则要求规范文本。"""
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


def _decode_time(text: object) -> datetime:
    """定宽 UTC 时间列严格回解（解析失败 = 损坏）。"""
    if not isinstance(text, str):
        raise ValueError("invalid stored time")
    return decode_datetime(text)


# ---------------------------------------------------------------- 请求指纹


def _operation_fingerprint(kind: str, request: object) -> str:
    """稳定请求指纹：kind + 请求的确定性公开序列化（UTC 归一）的 SHA-256。

    同一逻辑请求（含等价时区表示）恒产生同一指纹；请求身份、业务字段及行内容
    变化会改变指纹。旧内部请求仍把 occurred_at 纳入指纹；显式携带余额版本的
    Web 请求将服务器生成的 occurred_at 视为元数据，重试时复用已存 operation 时间。
    """
    payload = as_public(request)
    # Older internal callers may omit expected revisions. Preserve their historical
    # fingerprints so persisted successful operations remain replayable after upgrade.
    if kind == _KIND_RECLASSIFY and isinstance(payload, dict):
        # Keep the historical single-pair fingerprint byte-for-byte stable when
        # callers omit the newly optional CAS fields.
        versioned = (
            payload.get("expected_source_balance_revision") is not None
            or payload.get("expected_destination_balance_revision") is not None
        )
        if payload.get("expected_source_balance_revision") is None:
            payload.pop("expected_source_balance_revision", None)
        if payload.get("expected_destination_balance_revision") is None:
            payload.pop("expected_destination_balance_revision", None)
        if versioned:
            payload.pop("occurred_at", None)
    if kind in (_KIND_ADJUSTMENT, _KIND_STOCKTAKE) and isinstance(payload, dict):
        lines = payload.get("lines")
        if isinstance(lines, list):
            versioned = any(
                isinstance(line, dict)
                and line.get("expected_balance_revision") is not None
                for line in lines
            )
            for line in lines:
                if isinstance(line, dict) and line.get("expected_balance_revision") is None:
                    line.pop("expected_balance_revision", None)
            # Web supplies a fresh server timestamp on each HTTP attempt. For new,
            # revision-guarded requests it is metadata, not user intent: excluding it
            # lets an exact body/key retry replay the committed result. Legacy internal
            # requests retain the historical timestamp-sensitive fingerprint.
            if versioned:
                payload.pop("occurred_at", None)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(f"{kind}\n{canonical}".encode("utf-8")).hexdigest()


def _reclassify_batch_fingerprints(
    requests: Sequence[SkuReclassifyRequest],
) -> tuple[str, ...]:
    """批次顺序与完整内容绑定到每条 operation，禁止拆分或重排后重放。"""
    payloads = []
    for request in requests:
        payload = as_public(request)
        if isinstance(payload, dict):
            payload.pop("occurred_at", None)
        payloads.append(payload)
    canonical = json.dumps(
        payloads, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    batch_digest = hashlib.sha256(
        f"{_KIND_RECLASSIFY}-batch\n{canonical}".encode("utf-8")
    ).hexdigest()
    return tuple(
        hashlib.sha256(
            f"{_KIND_RECLASSIFY}-batch-leg\n{batch_digest}\n{index}".encode("utf-8")
        ).hexdigest()
        for index, _request in enumerate(requests)
    )


# ---------------------------------------------------------------- 行 <-> DTO


def _decode_movement_row(row: sqlite3.Row) -> InventoryMovement:
    """把 inventory_movements ⋈ inventory_operations 行严格解码为 InventoryMovement。

    损坏/篡改（含 operation 行缺失、operation 身份与流水不一致、类型-类别映射
    矛盾、未知枚举/非法时间/坏值）fail-closed：抛稳定 ``ConfigurationError``
    （reason ``corrupt_stored_record``），不猜测、不回显行值。
    """
    try:
        for column in (
            "movement_id",
            "operation_id",
            "internal_sku",
            "movement_type",
            "reason",
            "actor_id",
            "idempotency_key",
            "occurred_at",
            "op_kind",
            "op_idempotency_key",
            "op_occurred_at",
        ):
            _canonical_text(row, column)
        reference_type = _optional_text(row, "reference_type")
        reference_id = _optional_text(row, "reference_id")
        if (reference_type is None) != (reference_id is None):
            raise ValueError("stored reference pair is not coherent")
        movement_type = _canonical_text(row, "movement_type")
        if movement_type not in _TYPE_KINDS:
            raise ValueError("unknown stored movement type")
        if _canonical_text(row, "op_kind") != _TYPE_KINDS[movement_type]:
            raise ValueError("movement type contradicts its operation kind")
        if _canonical_text(row, "op_idempotency_key") != _canonical_text(
            row, "idempotency_key"
        ):
            raise ValueError("movement idempotency key contradicts its operation")
        if _canonical_text(row, "op_occurred_at") != _canonical_text(row, "occurred_at"):
            raise ValueError("movement time contradicts its operation")
        quantity_delta = _require_int_column(row, "quantity_delta")
        resulting_balance = _require_int_column(row, "resulting_balance")
        if resulting_balance < 0:
            raise ValueError("stored balance is negative")
        return InventoryMovement(
            movement_id=_canonical_text(row, "movement_id"),
            operation_id=_canonical_text(row, "operation_id"),
            internal_sku=_canonical_text(row, "internal_sku"),
            movement_type=movement_type,
            quantity_delta=quantity_delta,
            resulting_balance=resulting_balance,
            reason=_canonical_text(row, "reason"),
            actor_id=_canonical_text(row, "actor_id"),
            idempotency_key=_canonical_text(row, "idempotency_key"),
            occurred_at=_decode_time(_canonical_text(row, "occurred_at")),
            reference_type=reference_type,
            reference_id=reference_id,
        )
    except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc


def _read_strict_balance(
    conn: sqlite3.Connection, internal_sku: str
) -> InventoryBalance | None:
    """读取某 SKU 的余额缓存并逐字段复核与权威流水一致。

    - 无余额行且无流水 → 未开户（返回 None）。
    - 无余额行但有流水 / 有余额行但无流水 → 损坏半态（fail-closed）。
    - 余额行必须满足：on_hand == 最新流水 resulting_balance、revision == 该 SKU
      流水总数、updated_at == 最新流水时间；否则 ``corrupt_stored_record``。
    """
    row = conn.execute(
        "SELECT internal_sku, on_hand, revision, updated_at"
        " FROM inventory_balances WHERE internal_sku = ?",
        (internal_sku,),
    ).fetchone()
    if row is None:
        probe = conn.execute(
            "SELECT 1 FROM inventory_movements WHERE internal_sku = ? LIMIT 1",
            (internal_sku,),
        ).fetchone()
        if probe is not None:
            raise _corrupt_record()
        return None
    try:
        stored_sku = _canonical_text(row, "internal_sku")
        on_hand = _require_int_column(row, "on_hand")
        revision = _require_int_column(row, "revision")
        updated_at = _decode_time(_canonical_text(row, "updated_at"))
        if stored_sku != internal_sku or on_hand < 0 or revision < 1:
            raise ValueError("invalid stored balance row")
        balance = InventoryBalance(
            internal_sku=internal_sku,
            on_hand=on_hand,
            revision=revision,
            updated_at=updated_at,
        )
    except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc
    latest = conn.execute(
        _MOVEMENT_SELECT
        + " WHERE m.internal_sku = ? ORDER BY m.rowid DESC LIMIT 1",
        (internal_sku,),
    ).fetchone()
    if latest is None:
        raise _corrupt_record()
    latest_movement = _decode_movement_row(latest)
    if latest_movement.internal_sku != internal_sku:
        raise _corrupt_record()
    count_row = conn.execute(
        "SELECT count(*) AS n FROM inventory_movements WHERE internal_sku = ?",
        (internal_sku,),
    ).fetchone()
    try:
        count = _require_int_column(count_row, "n")
    except ValueError as exc:
        raise _corrupt_record() from exc
    if (
        balance.on_hand != latest_movement.resulting_balance
        or balance.revision != count
        or balance.updated_at != latest_movement.occurred_at
    ):
        raise _corrupt_record()
    return balance


def _movements_by_operation(
    conn: sqlite3.Connection, operation_id: str
) -> tuple[InventoryMovement, ...]:
    """同连接读取某 operation 的流水（rowid 升序 = 提交顺序；重分类 OUT 在 IN 前）。"""
    rows = conn.execute(
        _MOVEMENT_SELECT + " WHERE m.operation_id = ? ORDER BY m.rowid",
        (operation_id,),
    ).fetchall()
    return tuple(_decode_movement_row(row) for row in rows)


def _balance_after_movement(
    conn: sqlite3.Connection, movement: InventoryMovement
) -> InventoryBalance:
    """按流水重建「该流水之后」的余额缓存快照（结果/重放构造用）。

    on_hand/updated_at 取自已提交流水（权威事实），revision = 该 SKU 到该流水为止
    （含）的流水条数 —— 与开户起 1、每原子提交 +1 的语义一致。
    """
    row = conn.execute(
        "SELECT count(*) AS n FROM inventory_movements"
        " WHERE internal_sku = ? AND rowid <= (SELECT rowid FROM inventory_movements"
        " WHERE movement_id = ?)",
        (movement.internal_sku, movement.movement_id),
    ).fetchone()
    try:
        count = _require_int_column(row, "n")
        if count < 1:
            raise ValueError("movement has no rowid position")
        return InventoryBalance(
            internal_sku=movement.internal_sku,
            on_hand=movement.resulting_balance,
            revision=count,
            updated_at=movement.occurred_at,
        )
    except (ValueError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc


# ---------------------------------------------------------------- 事务内原语


def _require_assigned(conn: sqlite3.Connection, internal_sku: str) -> None:
    """开户路径（INITIAL）：SKU 必须已是不可变 sku_assignments 成员。"""
    row = conn.execute(
        "SELECT 1 FROM sku_assignments WHERE internal_sku = ? LIMIT 1",
        (internal_sku,),
    ).fetchone()
    if row is None:
        raise _unknown_sku_error()


def _insert_operation(
    conn: sqlite3.Connection,
    *,
    kind: str,
    request: object,
    fingerprint: str,
) -> None:
    """写入 operation 身份行（operation_id/idempotency_key/fingerprint/时间）。"""
    conn.execute(
        "INSERT INTO inventory_operations"
        " (operation_id, kind, idempotency_key, request_fingerprint, occurred_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (
            request.operation_id,  # type: ignore[attr-defined]
            kind,
            request.idempotency_key,  # type: ignore[attr-defined]
            fingerprint,
            encode_datetime(request.occurred_at),  # type: ignore[attr-defined]
        ),
    )


def _insert_movement(conn: sqlite3.Connection, movement: InventoryMovement) -> None:
    conn.execute(
        "INSERT INTO inventory_movements"
        " (movement_id, operation_id, internal_sku, movement_type, quantity_delta,"
        "  resulting_balance, reason, actor_id, idempotency_key, occurred_at,"
        "  reference_type, reference_id)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            movement.movement_id,
            movement.operation_id,
            movement.internal_sku,
            movement.movement_type.value,
            movement.quantity_delta,
            movement.resulting_balance,
            movement.reason,
            movement.actor_id,
            movement.idempotency_key,
            encode_datetime(movement.occurred_at),
            movement.reference_type,
            movement.reference_id,
        ),
    )


def _upsert_balance(
    conn: sqlite3.Connection,
    prior: InventoryBalance | None,
    movement: InventoryMovement,
) -> None:
    """在同一事务内同步余额缓存：开户 INSERT（revision=1）或 revision CAS UPDATE。"""
    encoded_ts = encode_datetime(movement.occurred_at)
    if prior is None:
        conn.execute(
            "INSERT INTO inventory_balances (internal_sku, on_hand, revision, updated_at)"
            " VALUES (?, ?, ?, ?)",
            (movement.internal_sku, movement.resulting_balance, 1, encoded_ts),
        )
        return
    cursor = conn.execute(
        "UPDATE inventory_balances SET on_hand = ?, revision = ?, updated_at = ?"
        " WHERE internal_sku = ? AND revision = ?",
        (
            movement.resulting_balance,
            prior.revision + 1,
            encoded_ts,
            movement.internal_sku,
            prior.revision,
        ),
    )
    if cursor.rowcount != 1:
        raise ConflictError(
            "the stored balance changed concurrently",
            details={"reason": "balance_concurrent_change"},
        )


def _derive_balance_movement(
    conn: sqlite3.Connection,
    *,
    line: object,
    request: object,
    prior: InventoryBalance | None,
    movement_id: str,
) -> InventoryMovement:
    """按当前余额为前项推导一条流水并做跨行校验（validate_balance_transition）。

    生成 ``InventoryMovement``（含 movement_id）；任何 SKU 校验失败即抛错，
    调用方在事务内使整批零写入。``line`` 提供 internal_sku/movement_type/
    quantity_delta/reference 字段（adjustment 行）；本函数按鸭子类型读取。
    """
    sku = line.internal_sku  # type: ignore[attr-defined]
    movement_type = line.movement_type  # type: ignore[attr-defined]
    delta = line.quantity_delta  # type: ignore[attr-defined]
    prior_on_hand = prior.on_hand if prior is not None else None
    _check_expected_balance_revision(
        line.expected_balance_revision, prior,
    )
    if movement_type is MovementType.INITIAL and prior_on_hand is None:
        # 开户只允许对已注册 SKU（未注册走稳定 unknown_internal_sku）。
        _require_assigned(conn, sku)
    resulting = (
        (prior_on_hand + delta) if prior_on_hand is not None else delta
    )
    validate_balance_transition(movement_type, prior_on_hand, delta, resulting)
    if movement_type is MovementType.MANUAL_ADJUSTMENT and delta < 0:
        _require_occupancy_floor(conn, sku, resulting)
    return InventoryMovement(
        movement_id=movement_id,
        operation_id=request.operation_id,  # type: ignore[attr-defined]
        internal_sku=sku,
        movement_type=movement_type,
        quantity_delta=delta,
        resulting_balance=resulting,
        reason=request.reason,  # type: ignore[attr-defined]
        actor_id=request.actor_id,  # type: ignore[attr-defined]
        idempotency_key=request.idempotency_key,  # type: ignore[attr-defined]
        occurred_at=request.occurred_at,  # type: ignore[attr-defined]
        reference_type=line.reference_type,  # type: ignore[attr-defined]
        reference_id=line.reference_id,  # type: ignore[attr-defined]
    )


def _check_expected_balance_revision(
    expected_revision: int | None,
    prior: InventoryBalance | None,
    *,
    field: str = "expected_balance_revision",
) -> None:
    """原子写事务内校验客户端读取时的余额版本。未开户 SKU 版本为 0。"""
    if expected_revision is None:
        return
    actual_revision = prior.revision if prior is not None else 0
    if expected_revision != actual_revision:
        raise ConflictError(
            "inventory changed; refresh and confirm again",
            details={
                "field": field,
                "reason": "balance_revision_conflict",
            },
        )


def _require_occupancy_floor(
    conn: sqlite3.Connection,
    internal_sku: str,
    resulting_on_hand: int,
) -> None:
    """共享分配仓储的严格占用读取，必须在当前 BEGIN IMMEDIATE 内执行。"""
    # allocation_repository 依赖本模块的严格 balance reader；延迟导入避免模块循环。
    from .allocation_repository import require_inventory_at_or_above_occupancy

    require_inventory_at_or_above_occupancy(
        conn,
        internal_sku=internal_sku,
        resulting_on_hand=resulting_on_hand,
    )


# ---------------------------------------------------------------- 结果构造


def _build_adjustment_result(
    conn: sqlite3.Connection, request: InventoryAdjustmentRequest
) -> InventoryAdjustmentResult:
    movements = _movements_by_operation(conn, request.operation_id)
    balances = tuple(_balance_after_movement(conn, m) for m in movements)
    try:
        return InventoryAdjustmentResult(request, movements, balances)
    except (InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc


def _build_stocktake_result(
    conn: sqlite3.Connection, request: StocktakeRequest
) -> StocktakeResult:
    movements = _movements_by_operation(conn, request.operation_id)
    balances = tuple(_balance_after_movement(conn, m) for m in movements)
    try:
        return StocktakeResult(request, movements, balances)
    except (InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc


def _build_reclassify_result(
    conn: sqlite3.Connection, request: SkuReclassifyRequest
) -> SkuReclassifyResult:
    movements = _movements_by_operation(conn, request.operation_id)
    if len(movements) != 2:
        raise _corrupt_record()
    out_movement, in_movement = movements
    out_balance = _balance_after_movement(conn, out_movement)
    in_balance = _balance_after_movement(conn, in_movement)
    try:
        return SkuReclassifyResult(
            request, out_movement, in_movement, (out_balance, in_balance)
        )
    except (InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc


_RESULT_BUILDERS = {
    _KIND_ADJUSTMENT: _build_adjustment_result,
    _KIND_STOCKTAKE: _build_stocktake_result,
    _KIND_RECLASSIFY: _build_reclassify_result,
}


# ---------------------------------------------------------------- Repository


class SQLiteInventoryLedgerRepository:
    """``InventoryLedgerRepository`` 的 SQLite 实现（migration 11 之上）。

    前置条件：数据库已通过 ``SQLiteDatabase.migrate()`` 初始化（未迁移时所有公开
    方法 fail-closed 抛 configuration 错误，不泄漏底层 'no such table' 细节）。
    时间/身份全部由请求 DTO 携带；本类不读取时钟、不读取环境变量、不自行决定授权
    或运行模式。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    # ------------------------------------------------------------ 余额读取

    def get_balance(self, internal_sku: object) -> InventoryBalance | None:
        """按 internal_sku 返回余额缓存；SKU 无余额（未开户）返回 None。"""
        cleaned = _clean_key(internal_sku, field="internal_sku")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                return _read_strict_balance(conn, cleaned)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_balances(
        self, internal_skus: Sequence[object],
    ) -> Sequence[InventoryBalance | None]:
        """多 SKU 余额读取：与输入同序等长；无余额位置为 None（只读）。"""
        skus = self._normalize_sku_sequence(internal_skus)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                return [_read_strict_balance(conn, sku) for sku in skus]
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _normalize_sku_sequence(internal_skus: object) -> tuple[str, ...]:
        """批量 SKU 序列：非空、非文本/字节、元素为字符串、无重复。"""
        if isinstance(internal_skus, (str, bytes, bytearray)):
            raise InvalidArgumentError(
                "internal_skus must be a non-empty sequence of sku keys",
                details={"field": "internal_skus", "reason": "invalid_type"},
            )
        if not isinstance(internal_skus, Sequence):
            raise InvalidArgumentError(
                "internal_skus must be a non-empty sequence of sku keys",
                details={"field": "internal_skus", "reason": "invalid_type"},
            )
        items = tuple(internal_skus)
        if not items:
            raise InvalidArgumentError(
                "internal_skus must not be empty",
                details={"field": "internal_skus", "reason": "empty"},
            )
        seen: set[str] = set()
        result: list[str] = []
        for item in items:
            cleaned = _clean_key(item, field="internal_skus")
            if cleaned in seen:
                raise InvalidArgumentError(
                    "internal_skus must not contain duplicates",
                    details={"field": "internal_skus", "reason": "duplicate_sku"},
                )
            seen.add(cleaned)
            result.append(cleaned)
        return tuple(result)

    # ------------------------------------------------------------ 流水读取

    def list_movements(
        self, internal_sku: object, *, limit: object | None = None
    ) -> Sequence[InventoryMovement]:
        """列出某 SKU 的流水（提交次序升序；limit 时只返回最近 limit 条仍升序）。"""
        cleaned = _clean_key(internal_sku, field="internal_sku")
        cleaned_limit: int | None = None
        if limit is not None:
            cleaned_limit = _clean_limit(limit)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            if cleaned_limit is None:
                rows = conn.execute(
                    _MOVEMENT_SELECT + " WHERE m.internal_sku = ? ORDER BY m.rowid",
                    (cleaned,),
                ).fetchall()
            else:
                rows = conn.execute(
                    _MOVEMENT_SELECT
                    + " WHERE m.internal_sku = ? ORDER BY m.rowid DESC LIMIT ?",
                    (cleaned, cleaned_limit),
                ).fetchall()
                rows = list(reversed(rows))
            return tuple(_decode_movement_row(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_movements_by_operation(
        self, operation_id: object,
    ) -> Sequence[InventoryMovement]:
        """列出某原子操作的全部流水（重分类先出后入，次序保真）。"""
        cleaned = _clean_key(operation_id, field="operation_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            return _movements_by_operation(conn, cleaned)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_movements_by_idempotency_key(
        self, idempotency_key: object,
    ) -> Sequence[InventoryMovement]:
        """幂等查询：列出某幂等键已提交的全部流水（重放判定用）。"""
        cleaned = _clean_key(idempotency_key, field="idempotency_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                _MOVEMENT_SELECT
                + " WHERE m.idempotency_key = ? ORDER BY m.rowid",
                (cleaned,),
            ).fetchall()
            return tuple(_decode_movement_row(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ 身份解析

    def _resolve_operation_identity(
        self,
        conn: sqlite3.Connection,
        *,
        kind: str,
        request: object,
        fingerprint: str,
    ) -> object | None:
        """operation 身份解析：重放返回既有结果；漂移/占用抛稳定冲突；否则 None。

        顺序固定：按 operation_id 找既有操作 → 一致则重放；不一致（kind /
        idempotency_key / 请求指纹漂移）抛 ``ConflictError``；operation_id 不存在
        但 idempotency_key 已被其它 operation 占用 → ``IdempotencyConflictError``。
        所有判定都在调用方 BEGIN IMMEDIATE 事务内完成（并发安全、无竞态）。
        """
        operation_id = request.operation_id  # type: ignore[attr-defined]
        idempotency_key = request.idempotency_key  # type: ignore[attr-defined]
        row = conn.execute(
            "SELECT kind, idempotency_key, request_fingerprint, occurred_at"
            " FROM inventory_operations WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
        if row is None:
            other = conn.execute(
                "SELECT 1 FROM inventory_operations WHERE idempotency_key = ? LIMIT 1",
                (idempotency_key,),
            ).fetchone()
            if other is not None:
                raise IdempotencyConflictError(
                    "this idempotency key is already used by another inventory operation",
                    details={"reason": "idempotency_key_in_use"},
                )
            return None
        try:
            stored_kind = _canonical_text(row, "kind")
            stored_idempotency = _canonical_text(row, "idempotency_key")
            stored_fingerprint = _canonical_text(row, "request_fingerprint")
        except ValueError as exc:
            raise _corrupt_record() from exc
        if stored_kind != kind:
            raise ConflictError(
                "the operation was already committed with different content",
                details={"reason": "operation_content_mismatch"},
            )
        if stored_idempotency != idempotency_key:
            raise ConflictError(
                "the operation was already committed with a different idempotency key",
                details={"reason": "operation_idempotency_mismatch"},
            )
        if stored_fingerprint != fingerprint:
            raise ConflictError(
                "the operation was already committed with different content",
                details={"reason": "operation_content_mismatch"},
            )
        replay_request = request
        lines = getattr(request, "lines", ())
        versioned = any(
            getattr(line, "expected_balance_revision", None) is not None
            for line in lines
        ) or any(
            getattr(request, field, None) is not None
            for field in (
                "expected_source_balance_revision",
                "expected_destination_balance_revision",
            )
        )
        if versioned:
            try:
                replay_request = replace(
                    request,
                    occurred_at=decode_datetime(_canonical_text(row, "occurred_at")),
                )
            except (TypeError, ValueError) as exc:
                raise _corrupt_record() from exc
        return _RESULT_BUILDERS[kind](conn, replay_request)  # type: ignore[arg-type]

    # ------------------------------------------------------------ 原子提交

    def commit_adjustment(
        self, request: InventoryAdjustmentRequest,
    ) -> InventoryAdjustmentResult:
        """原子提交一次批量库存调整（INITIAL/RECEIPT/MANUAL_ADJUSTMENT）。

        单请求 = 单事务：全部流水的追加 + 余额缓存更新全部成功或零变化；重放与
        漂移语义见类/模块 docstring。
        """
        if not isinstance(request, InventoryAdjustmentRequest):
            raise TypeError("request must be an InventoryAdjustmentRequest")
        fingerprint = _operation_fingerprint(_KIND_ADJUSTMENT, request)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                existing = self._resolve_operation_identity(
                    conn,
                    kind=_KIND_ADJUSTMENT,
                    request=request,
                    fingerprint=fingerprint,
                )
                if existing is not None:
                    return existing
                return self._commit_adjustment_locked(conn, request, fingerprint)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _commit_adjustment_locked(
        self,
        conn: sqlite3.Connection,
        request: InventoryAdjustmentRequest,
        fingerprint: str,
    ) -> InventoryAdjustmentResult:
        # 1) 逐行推导并跨行校验（任一失败抛错 -> 事务回滚、整批零写入）。
        entries: list[tuple[InventoryBalance | None, InventoryMovement]] = []
        for line in request.lines:
            prior = _read_strict_balance(conn, line.internal_sku)
            movement = _derive_balance_movement(
                conn,
                line=line,
                request=request,
                prior=prior,
                movement_id=uuid.uuid4().hex,
            )
            entries.append((prior, movement))
        # 2) 追加 operation 身份行 + 全部流水。
        _insert_operation(
            conn, kind=_KIND_ADJUSTMENT, request=request, fingerprint=fingerprint
        )
        for prior, movement in entries:
            _insert_movement(conn, movement)
        # 3) 同步余额缓存（开户 INSERT / revision CAS UPDATE）。
        for prior, movement in entries:
            _upsert_balance(conn, prior, movement)
        # 4) 事务内读回构造结果（构造失败 = 内部不一致，回滚）。
        return _build_adjustment_result(conn, request)

    def commit_stocktake(self, request: StocktakeRequest) -> StocktakeResult:
        """原子提交一次盘点（差额 = 实盘数 - 当前余额；0 差额确认行同样落流水）。"""
        if not isinstance(request, StocktakeRequest):
            raise TypeError("request must be a StocktakeRequest")
        fingerprint = _operation_fingerprint(_KIND_STOCKTAKE, request)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                existing = self._resolve_operation_identity(
                    conn,
                    kind=_KIND_STOCKTAKE,
                    request=request,
                    fingerprint=fingerprint,
                )
                if existing is not None:
                    return existing
                return self._commit_stocktake_locked(conn, request, fingerprint)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _commit_stocktake_locked(
        self,
        conn: sqlite3.Connection,
        request: StocktakeRequest,
        fingerprint: str,
    ) -> StocktakeResult:
        entries: list[tuple[InventoryBalance | None, InventoryMovement]] = []
        for line in request.lines:
            prior = _read_strict_balance(conn, line.internal_sku)
            _check_expected_balance_revision(
                line.expected_balance_revision, prior,
            )
            prior_on_hand = prior.on_hand if prior is not None else None
            if prior_on_hand is None:
                # 未开户 SKU：经 validate_balance_transition 拒绝（先经 INITIAL 开户）。
                validate_balance_transition(
                    MovementType.STOCKTAKE_ADJUSTMENT,
                    None,
                    0,
                    line.counted_on_hand,
                )
                raise _corrupt_record()  # 不可达：上一行必然抛错
            delta = line.counted_on_hand - prior_on_hand
            validate_balance_transition(
                MovementType.STOCKTAKE_ADJUSTMENT,
                prior_on_hand,
                delta,
                line.counted_on_hand,
            )
            _require_occupancy_floor(conn, line.internal_sku, line.counted_on_hand)
            movement = InventoryMovement(
                movement_id=uuid.uuid4().hex,
                operation_id=request.operation_id,
                internal_sku=line.internal_sku,
                movement_type=MovementType.STOCKTAKE_ADJUSTMENT,
                quantity_delta=delta,
                resulting_balance=line.counted_on_hand,
                reason=request.reason,
                actor_id=request.actor_id,
                idempotency_key=request.idempotency_key,
                occurred_at=request.occurred_at,
            )
            entries.append((prior, movement))
        _insert_operation(
            conn, kind=_KIND_STOCKTAKE, request=request, fingerprint=fingerprint
        )
        for prior, movement in entries:
            _insert_movement(conn, movement)
        for prior, movement in entries:
            _upsert_balance(conn, prior, movement)
        return _build_stocktake_result(conn, request)

    def commit_reclassify(self, request: SkuReclassifyRequest) -> SkuReclassifyResult:
        """原子提交一次 SKU 重分类（成对 OUT→IN，先出后入，两侧数量守恒）。"""
        if not isinstance(request, SkuReclassifyRequest):
            raise TypeError("request must be a SkuReclassifyRequest")
        fingerprint = _operation_fingerprint(_KIND_RECLASSIFY, request)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                existing = self._resolve_operation_identity(
                    conn,
                    kind=_KIND_RECLASSIFY,
                    request=request,
                    fingerprint=fingerprint,
                )
                if existing is not None:
                    return existing
                return self._commit_reclassify_locked(conn, request, fingerprint)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def commit_reclassify_batch(
        self, requests: Sequence[SkuReclassifyRequest]
    ) -> tuple[SkuReclassifyResult, ...]:
        """在单个 IMMEDIATE 事务中提交或重放完整的有序重分类组。"""
        if isinstance(requests, (str, bytes, bytearray)) or not isinstance(
            requests, Sequence
        ):
            raise InvalidArgumentError(
                "requests must be a non-empty sequence of reclassification requests",
                details={"field": "requests", "reason": "invalid_batch"},
            )
        items = tuple(requests)
        if not items or len(items) > 100 or any(
            not isinstance(item, SkuReclassifyRequest) for item in items
        ):
            raise InvalidArgumentError(
                "requests must contain between 1 and 100 reclassification requests",
                details={"field": "requests", "reason": "invalid_batch"},
            )
        if any(
            item.expected_source_balance_revision is None
            or item.expected_destination_balance_revision is None
            for item in items
        ):
            raise InvalidArgumentError(
                "every batch request must include both expected balance revisions",
                details={"field": "requests", "reason": "balance_revisions_required"},
            )
        sources = {item.source_internal_sku for item in items}
        destinations = tuple(item.destination_internal_sku for item in items)
        if (
            len(sources) != 1
            or len(set(destinations)) != len(destinations)
            or len({item.operation_id for item in items}) != len(items)
            or len({item.idempotency_key for item in items}) != len(items)
        ):
            raise InvalidArgumentError(
                "reclassification batch identity or SKU grouping is invalid",
                details={"field": "requests", "reason": "invalid_batch_group"},
            )

        fingerprints = _reclassify_batch_fingerprints(items)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                existing = tuple(
                    self._resolve_operation_identity(
                        conn,
                        kind=_KIND_RECLASSIFY,
                        request=request,
                        fingerprint=fingerprint,
                    )
                    for request, fingerprint in zip(items, fingerprints)
                )
                replayed = tuple(result is not None for result in existing)
                if any(replayed) and not all(replayed):
                    raise ConflictError(
                        "the reclassification batch was only partially committed",
                        details={"reason": "reclassify_batch_incomplete"},
                    )
                if all(replayed):
                    return tuple(existing)  # type: ignore[return-value]
                return tuple(
                    self._commit_reclassify_locked(conn, request, fingerprint)
                    for request, fingerprint in zip(items, fingerprints)
                )
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _commit_reclassify_locked(
        self,
        conn: sqlite3.Connection,
        request: SkuReclassifyRequest,
        fingerprint: str,
    ) -> SkuReclassifyResult:
        quantity = request.quantity
        source_prior = _read_strict_balance(conn, request.source_internal_sku)
        destination_prior = _read_strict_balance(
            conn, request.destination_internal_sku
        )
        source_on_hand = source_prior.on_hand if source_prior is not None else None
        destination_on_hand = (
            destination_prior.on_hand if destination_prior is not None else None
        )
        _check_expected_balance_revision(
            request.expected_source_balance_revision,
            source_prior,
            field="expected_source_balance_revision",
        )
        _check_expected_balance_revision(
            request.expected_destination_balance_revision,
            destination_prior,
            field="expected_destination_balance_revision",
        )
        source_resulting = (
            (source_on_hand - quantity) if source_on_hand is not None else -quantity
        )
        destination_resulting = (
            (destination_on_hand + quantity)
            if destination_on_hand is not None
            else quantity
        )
        # 前置校验：source/destination 都必须是已开户 SKU（validate 统一拒绝未开户）；
        # source 扣减后不得为负（负余额/不足 source 整体拒绝）。
        validate_balance_transition(
            MovementType.SKU_RECLASSIFY_OUT,
            source_on_hand,
            -quantity,
            source_resulting,
        )
        validate_balance_transition(
            MovementType.SKU_RECLASSIFY_IN,
            destination_on_hand,
            quantity,
            destination_resulting,
        )
        _require_occupancy_floor(conn, request.source_internal_sku, source_resulting)
        out_movement = InventoryMovement(
            movement_id=uuid.uuid4().hex,
            operation_id=request.operation_id,
            internal_sku=request.source_internal_sku,
            movement_type=MovementType.SKU_RECLASSIFY_OUT,
            quantity_delta=-quantity,
            resulting_balance=source_resulting,
            reason=request.reason,
            actor_id=request.actor_id,
            idempotency_key=request.idempotency_key,
            occurred_at=request.occurred_at,
        )
        in_movement = InventoryMovement(
            movement_id=uuid.uuid4().hex,
            operation_id=request.operation_id,
            internal_sku=request.destination_internal_sku,
            movement_type=MovementType.SKU_RECLASSIFY_IN,
            quantity_delta=quantity,
            resulting_balance=destination_resulting,
            reason=request.reason,
            actor_id=request.actor_id,
            idempotency_key=request.idempotency_key,
            occurred_at=request.occurred_at,
        )
        _insert_operation(
            conn, kind=_KIND_RECLASSIFY, request=request, fingerprint=fingerprint
        )
        # 先 OUT 后 IN（同 operation 查询按 rowid 保序）。
        _insert_movement(conn, out_movement)
        _insert_movement(conn, in_movement)
        _upsert_balance(conn, source_prior, out_movement)
        _upsert_balance(conn, destination_prior, in_movement)
        return _build_reclassify_result(conn, request)
