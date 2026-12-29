"""历史库存账本只读查询。读取时按流水与操作标识复核缓存余额。"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import datetime

from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.inventory import (
    InventoryBalance,
    InventoryLedgerRepository,  # noqa: F401  # 文档性 Protocol 引用（runtime check）
    InventoryMovement,
)

from ._time import decode_datetime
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
