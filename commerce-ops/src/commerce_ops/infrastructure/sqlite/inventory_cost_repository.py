"""SQLitePurchaseCostRepository 实现（S5-01B，migration 11
``create-inventory-ledger-and-purchase-cost``）。

实现 S5-01A ``application.inventory.PurchaseCostRepository`` Protocol，在 migration
11 冻结的 ``purchase_cost_records`` 表之上落地：

- **纯追加式**：每条 ``PurchaseCostRecord``（含其 ``set_as_current`` 标记）一经
  ``append`` 即不可变——存储层绝不原地改写、删除或覆盖任何历史行，也不维护
  「同一 SKU 同时最多一条 current」的行级约束；数据库层以 trigger 拒绝
  UPDATE/DELETE。
- **幂等与冲突**：``append`` 同 ``cost_record_id`` 且内容一致的重放返回既有记录
  （不重复插入）；同 ``cost_record_id`` 内容不同 → 稳定 ``ConflictError``
  （reason ``cost_record_content_mismatch``）；internal_sku 未在不可变
  ``sku_assignments`` 注册 → ``InvalidStateError``（``unknown_internal_sku``）。
  错误 message/details 恒为固定安全文本，不回显输入值/SQL/路径。
- **current 语义**：该 SKU 全部 ``set_as_current=1`` 记录中按确定性排序
  （``created_at`` 降序、同刻 ``cost_record_id`` 降序）最新的一条；无任何标记记录
  返回 ``None``（缺失成本由 None/无记录表示，绝不返回 0）。``list`` 按同一排序
  返回完整历史（含仍带标记的旧行），``limit`` 必须为正整数（缺省不限）。
- **读回 fail-closed**：逐字段严格解码（amount 为 CLP 正整数、currency 只允许
  CLP、set_as_current 0/1、时间定宽 UTC、identity token 规范），损坏/篡改/未知值
  一律 ``ConfigurationError``（reason ``corrupt_stored_record``），不猜测、不回显。
- 本类只依赖标准库 ``sqlite3`` 与既有 Application DTO/合同；不读取环境变量、不读
  运行模式、不做授权、不读取时钟（时间全部由记录 DTO 携带）。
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
from commerce_ops.application.inventory import (
    Currency,
    PurchaseCostRecord,
    PurchaseCostRepository,  # noqa: F401  # 文档性 Protocol 引用（runtime check）
)

from ._time import decode_datetime, encode_datetime
from .database import SQLiteDatabase

# ---------------------------------------------------------------- 表 / 稳定错误

_COST_TABLE = "purchase_cost_records"

_COST_SELECT = (
    "SELECT cost_record_id, internal_sku, amount, currency, effective_at,"
    " recorded_by, reason, created_at, receipt_reference, set_as_current"
    " FROM purchase_cost_records"
)

# 确定性排序：created_at 降序、同刻 cost_record_id 降序（current/list 共用）。
_COST_ORDER = " ORDER BY created_at DESC, cost_record_id DESC"


def _schema_not_initialized() -> ConfigurationError:
    return ConfigurationError(
        "database schema is not initialized; run migrate() first",
        details={"reason": "schema_not_initialized"},
    )


def _storage_error() -> ConfigurationError:
    return ConfigurationError(
        "purchase cost storage is not available",
        details={"reason": "storage_failure"},
    )


def _corrupt_record() -> ConfigurationError:
    return ConfigurationError(
        "a stored purchase cost record is corrupt",
        details={"reason": "corrupt_stored_record"},
    )


def _unknown_sku_error() -> InvalidStateError:
    return InvalidStateError(
        "the internal sku is not registered",
        details={"field": "internal_sku", "reason": "unknown_internal_sku"},
    )


def _require_schema(conn: sqlite3.Connection) -> None:
    """写/读前确认数据库已完成迁移（避免向未迁移库泄漏 'no such table' 细节）。"""
    row = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        " AND name IN ('schema_migrations', ?, ?)",
        (_COST_TABLE, "sku_assignments"),
    ).fetchone()
    if int(row[0]) != 3:
        raise _schema_not_initialized()


# ---------------------------------------------------------------- 键与值清洗


def _clean_key(value: object, *, field: str) -> str:
    """查询键（internal_sku / cost_record_id）：与合同身份清洗语义一致。"""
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


def _clean_limit(value: object) -> int:
    """limit：必须为正整数（拒绝 bool/0/负数/非整数）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidArgumentError(
            "limit must be a positive integer",
            details={"field": "limit", "reason": "invalid_type"},
        )
    if value < 1:
        raise InvalidArgumentError(
            "limit must be a positive integer",
            details={"field": "limit", "reason": "not_positive"},
        )
    return value


def _canonical_text(row: sqlite3.Row, column: str) -> str:
    """文本列：非空、无首尾空白（存储规范值；带首尾空白即篡改/损坏）。"""
    value = row[column]
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("invalid stored text")
    return value


def _optional_text(row: sqlite3.Row, column: str) -> str | None:
    """可选文本列（receipt_reference）：None 原样，否则要求规范文本。"""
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


def _decode_cost_row(row: sqlite3.Row) -> PurchaseCostRecord:
    """把 purchase_cost_records 行严格解码为 PurchaseCostRecord（fail-closed）。"""
    try:
        amount = _require_int_column(row, "amount")
        if amount < 1:
            raise ValueError("invalid stored amount")
        set_as_current = _require_int_column(row, "set_as_current")
        if set_as_current not in (0, 1):
            raise ValueError("invalid stored current marker")
        return PurchaseCostRecord(
            cost_record_id=_canonical_text(row, "cost_record_id"),
            internal_sku=_canonical_text(row, "internal_sku"),
            amount=amount,
            currency=Currency.parse(_canonical_text(row, "currency")),
            effective_at=decode_datetime(_canonical_text(row, "effective_at")),
            recorded_by=_canonical_text(row, "recorded_by"),
            reason=_canonical_text(row, "reason"),
            created_at=decode_datetime(_canonical_text(row, "created_at")),
            receipt_reference=_optional_text(row, "receipt_reference"),
            set_as_current=set_as_current == 1,
        )
    except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc


# ---------------------------------------------------------------- Repository


class SQLitePurchaseCostRepository:
    """``PurchaseCostRepository`` 的 SQLite 实现（migration 11 之上）。

    前置条件：数据库已通过 ``SQLiteDatabase.migrate()`` 初始化（未迁移时所有公开
    方法 fail-closed 抛 configuration 错误，不泄漏底层 'no such table' 细节）。
    本类只追加/读取成本历史，绝不改写或删除任何行。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    # ------------------------------------------------------------ append

    def append(self, record: PurchaseCostRecord) -> PurchaseCostRecord:
        """追加一条成本记录并返回存储结果（同 id 同内容幂等 / 异内容冲突）。"""
        if not isinstance(record, PurchaseCostRecord):
            raise TypeError("record must be a PurchaseCostRecord")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                row = conn.execute(
                    _COST_SELECT + " WHERE cost_record_id = ?",
                    (record.cost_record_id,),
                ).fetchone()
                if row is not None:
                    stored = _decode_cost_row(row)
                    if stored == record:
                        return stored
                    raise ConflictError(
                        "a purchase cost record with this id already exists with different content",
                        details={"reason": "cost_record_content_mismatch"},
                    )
                # 只允许为已注册 SKU 追加成本（不可变 sku_assignments 成员）。
                if not self._sku_assigned(conn, record.internal_sku):
                    raise _unknown_sku_error()
                conn.execute(
                    "INSERT INTO purchase_cost_records"
                    " (cost_record_id, internal_sku, amount, currency, effective_at,"
                    "  recorded_by, reason, created_at, receipt_reference,"
                    "  set_as_current)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.cost_record_id,
                        record.internal_sku,
                        record.amount,
                        record.currency.value,
                        encode_datetime(record.effective_at),
                        record.recorded_by,
                        record.reason,
                        encode_datetime(record.created_at),
                        record.receipt_reference,
                        1 if record.set_as_current else 0,
                    ),
                )
                inserted = conn.execute(
                    _COST_SELECT + " WHERE cost_record_id = ?",
                    (record.cost_record_id,),
                ).fetchone()
                if inserted is None:
                    raise _corrupt_record()
                return _decode_cost_row(inserted)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _sku_assigned(conn: sqlite3.Connection, internal_sku: str) -> bool:
        """成员查询：internal_sku 是否已在不可变 ``sku_assignments`` 注册。

        只对「查询成功且确实不存在」返回 False（调用方据此抛 unknown_internal_sku）；
        底层 ``sqlite3.Error``（真实存储故障）**不在此吞掉**，向上传播到
        ``append`` 外层统一映射为稳定 ``storage_failure``（fail-closed，绝不把存储
        故障静默误报为 unknown_internal_sku）。
        """
        row = conn.execute(
            "SELECT 1 FROM sku_assignments WHERE internal_sku = ? LIMIT 1",
            (internal_sku,),
        ).fetchone()
        return row is not None

    # ------------------------------------------------------------ current

    def current(self, internal_sku: object) -> PurchaseCostRecord | None:
        """返回该 SKU 的当前成本参考（= 标记行中确定性最新者）；无标记返回 None。"""
        cleaned = _clean_key(internal_sku, field="internal_sku")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = conn.execute(
                _COST_SELECT
                + " WHERE internal_sku = ? AND set_as_current = 1"
                + _COST_ORDER
                + " LIMIT 1",
                (cleaned,),
            ).fetchone()
            return _decode_cost_row(row) if row is not None else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ list

    def list(
        self, internal_sku: object, *, limit: object | None = None
    ) -> Sequence[PurchaseCostRecord]:
        """返回该 SKU 的成本历史（created_at 降序、同刻 cost_record_id 降序）。"""
        cleaned = _clean_key(internal_sku, field="internal_sku")
        cleaned_limit: int | None = None
        if limit is not None:
            cleaned_limit = _clean_limit(limit)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            if cleaned_limit is None:
                rows = conn.execute(
                    _COST_SELECT + " WHERE internal_sku = ?" + _COST_ORDER,
                    (cleaned,),
                ).fetchall()
            else:
                rows = conn.execute(
                    _COST_SELECT + " WHERE internal_sku = ?" + _COST_ORDER
                    + " LIMIT ?",
                    (cleaned, cleaned_limit),
                ).fetchall()
            return tuple(_decode_cost_row(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()
