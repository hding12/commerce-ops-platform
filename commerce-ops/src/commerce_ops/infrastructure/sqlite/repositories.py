"""SQLite Repository 实现（S1-02）。

实现 S1-01 冻结的两个 Repository Port（``application/contracts/repositories.py``）：

- ``SQLiteMutationJournalRepository``：映射 ``mutation_journal`` 行 ↔ ``MutationJournalRecord``。
- ``SQLiteRevisionMetadataRepository``：映射 ``product_revisions`` 行 ↔ ``RevisionMetadata``。

语义要点：

- latest 可复用线程内只读点查连接，其余方法独占新连接，写操作经显式事务。
- 状态迁移（``mark_completed`` / ``mark_needs_review``）先在同一 IMMEDIATE 事务内读取
  并借用 DTO 的迁移校验，再以 ``WHERE status = 'pending'`` 做原子 ``UPDATE``；
  行数不为 1（并发/重复终态迁移）抛 ``InvalidStateError``，绝不静默成功。
- 冲突分类不解析 SQLite 错误文本：``IntegrityError`` 后用存在性查询区分
  ``ConflictError``（mutation_id/revision_id/商品内序号重复、外键引用缺失）与
  ``IdempotencyConflictError``（同一幂等键被**不同** mutation_id 占用）。
- 错误翻译稳定且不泄漏 SQL、数据库路径或输入 repr：``sqlite3.IntegrityError`` →
  上述冲突类；其余 ``sqlite3.Error`` → ``internal_error``；内容损坏/不可解析 → 稳定
  ``internal_error``（保留原因为 ``__cause__`` 供受控日志）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from commerce_ops.application.contracts.dto import ensure_aware_datetime
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    ErrorCode,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.contracts.mutations import MutationJournalRecord, MutationStatus
from commerce_ops.application.contracts.revisions import RevisionMetadata

from ._time import decode_datetime, encode_datetime
from .database import SQLiteDatabase


def _storage_error() -> CommerceOpsError:
    return CommerceOpsError(
        "storage operation failed",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": "storage_failure"},
    )


def _invalid_stored_record() -> CommerceOpsError:
    return CommerceOpsError(
        "a stored record could not be interpreted",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": "invalid_stored_record"},
    )


# ------------------------------------------------------------ 行 <-> DTO


def _parse_mutation_row(row: sqlite3.Row) -> MutationJournalRecord:
    """把 mutation_journal 行解析为 DTO；内容损坏时抛稳定 internal 错误。"""
    try:
        return MutationJournalRecord(
            mutation_id=str(row["mutation_id"]),
            operation=str(row["operation"]),
            status=MutationStatus(str(row["status"])),
            idempotency_key=row["idempotency_key"],
            payload_ref=row["payload_ref"],
            created_at=decode_datetime(str(row["created_at"])),
            updated_at=decode_datetime(str(row["updated_at"])),
            completed_at=(
                decode_datetime(str(row["completed_at"])) if row["completed_at"] is not None else None
            ),
            needs_review_reason=row["needs_review_reason"],
        )
    except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
        raise _invalid_stored_record() from exc


def _parse_revision_row(row: sqlite3.Row) -> RevisionMetadata:
    """把 product_revisions 行解析为 DTO；内容损坏时抛稳定 internal 错误。"""
    try:
        return RevisionMetadata(
            revision_id=str(row["revision_id"]),
            product_key=str(row["product_key"]),
            revision_number=int(row["revision_number"]),
            parent_revision_id=row["parent_revision_id"],
            product_sha256=str(row["product_sha256"]),
            media_manifest_sha256=str(row["media_manifest_sha256"]),
            mutation_id=str(row["mutation_id"]),
            changed_by=str(row["changed_by"]),
            change_reason=row["change_reason"],
            restored_from_revision_id=row["restored_from_revision_id"],
            created_at=decode_datetime(str(row["created_at"])),
        )
    except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
        raise _invalid_stored_record() from exc


def _require_schema(conn: sqlite3.Connection, *, table: str) -> None:
    """写/读前确认数据库已完成迁移（避免向未迁移库泄漏 'no such table' 细节）。"""
    row = conn.execute(
        "SELECT count(*) FROM sqlite_master"
        " WHERE type = 'table' AND name IN ('schema_migrations', ?)",
        (table,),
    ).fetchone()
    if int(row[0]) != 2:
        raise CommerceOpsError(
            "database schema is not initialized; run migrate() first",
            code=ErrorCode.CONFIGURATION,
            details={"reason": "schema_not_initialized"},
        )


def _require_token(value: object, *, field: str) -> str:
    """公开查询标识必须为非空字符串（按 Protocol 接受），空/None 抛稳定错误。"""
    if value is None or not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a non-empty string",
            details={"field": field, "reason": "invalid_type"},
        )
    stripped = value.strip()
    if not stripped:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    return stripped


def _validate_limit(limit: int | None) -> int | None:
    """``limit`` 必须为 None 或正整数（拒绝 bool/浮点/0/负数）。"""
    if limit is None:
        return None
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise InvalidArgumentError(
            "limit must be a positive integer or None",
            details={"field": "limit", "reason": "invalid_type"},
        )
    if limit < 1:
        raise InvalidArgumentError(
            "limit must be >= 1 when provided",
            details={"field": "limit", "reason": "out_of_range"},
        )
    return limit


# ------------------------------------------------------------ Mutation Journal


class SQLiteMutationJournalRepository:
    """mutation_journal 表的 Repository（实现 MutationJournalRepository Port）。

    前置条件：数据库已通过 ``SQLiteDatabase.migrate()`` 初始化（未迁移时所有公开方法
    fail-closed 抛 configuration 错误，不泄漏底层 'no such table' 细节）。
    """

    _TABLE = "mutation_journal"

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    # ---- create

    def create(self, record: MutationJournalRecord) -> MutationJournalRecord:
        """持久化一条 PENDING journal 记录并返回存储结果（冲突见模块 docstring）。"""
        if not isinstance(record, MutationJournalRecord):
            raise TypeError("record must be a MutationJournalRecord")
        if record.status is not MutationStatus.PENDING:
            raise InvalidStateError(
                "only pending journal records can be created",
                details={"field": "status", "reason": "must_be_pending"},
            )
        conn = self._database.connect()
        try:
            _require_schema(conn, table=self._TABLE)
            with self._database.transaction(conn):
                conn.execute(
                    "INSERT INTO mutation_journal"
                    " (mutation_id, operation, status, idempotency_key, payload_ref,"
                    "  created_at, updated_at, completed_at, needs_review_reason)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.mutation_id,
                        record.operation,
                        record.status.value,
                        record.idempotency_key,
                        record.payload_ref,
                        encode_datetime(record.created_at),
                        encode_datetime(record.updated_at),
                        None,
                        None,
                    ),
                )
            return self._get_on(conn, record.mutation_id)
        except sqlite3.IntegrityError as exc:
            raise self._classify_create_conflict(conn, record) from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _classify_create_conflict(
        self, conn: sqlite3.Connection, record: MutationJournalRecord
    ) -> CommerceOpsError:
        if self._column_exists(conn, "mutation_id", record.mutation_id):
            return ConflictError(
                "a mutation journal record with this mutation id already exists",
                details={"reason": "duplicate_mutation_id"},
            )
        if record.idempotency_key is not None and self._column_exists(
            conn, "idempotency_key", record.idempotency_key
        ):
            return IdempotencyConflictError(
                "the idempotency key is already used by another journal record",
                details={"reason": "duplicate_idempotency_key"},
            )
        return ConflictError(
            "journal write conflicted with existing storage state",
            details={"reason": "storage_conflict"},
        )

    # ---- reads

    def get(self, mutation_id: str) -> MutationJournalRecord | None:
        mutation_id = _require_token(mutation_id, field="mutation_id")
        conn = self._database.connect()
        try:
            _require_schema(conn, table=self._TABLE)
            return self._get_on(conn, mutation_id)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _get_on(self, conn: sqlite3.Connection, mutation_id: str) -> MutationJournalRecord | None:
        row = conn.execute(
            "SELECT * FROM mutation_journal WHERE mutation_id = ?", (mutation_id,)
        ).fetchone()
        return _parse_mutation_row(row) if row is not None else None

    def get_by_idempotency_key(self, idempotency_key: str) -> MutationJournalRecord | None:
        # 公开查询不接受 None/空 token（不绕过未迁移 fail-closed，也不落入模糊语义）。
        idempotency_key = _require_token(idempotency_key, field="idempotency_key")
        conn = self._database.connect()
        try:
            _require_schema(conn, table=self._TABLE)
            row = conn.execute(
                "SELECT * FROM mutation_journal WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            return _parse_mutation_row(row) if row is not None else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_pending(self) -> tuple[MutationJournalRecord, ...]:
        """全部 PENDING 记录，按 created_at 升序、mutation_id 升序稳定排序。"""
        conn = self._database.connect()
        try:
            _require_schema(conn, table=self._TABLE)
            rows = conn.execute(
                "SELECT * FROM mutation_journal WHERE status = 'pending'"
                " ORDER BY created_at ASC, mutation_id ASC"
            ).fetchall()
            return tuple(_parse_mutation_row(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ---- atomic transitions

    def mark_completed(self, mutation_id: str, *, completed_at: datetime) -> MutationJournalRecord:
        """原子 pending → completed；缺失抛 NotFoundError，非 pending 抛 InvalidStateError。"""
        mutation_id = _require_token(mutation_id, field="mutation_id")
        completed_at = ensure_aware_datetime(completed_at, field="completed_at")
        conn = self._database.connect()
        try:
            _require_schema(conn, table=self._TABLE)
            with self._database.transaction(conn):
                row = conn.execute(
                    "SELECT * FROM mutation_journal WHERE mutation_id = ?", (mutation_id,)
                ).fetchone()
                if row is None:
                    raise NotFoundError(
                        "mutation journal record not found",
                        details={"reason": "missing_record"},
                    )
                pending = _parse_mutation_row(row)
                target = pending.mark_completed(completed_at=completed_at)
                cursor = conn.execute(
                    "UPDATE mutation_journal SET status = 'completed', updated_at = ?,"
                    " completed_at = ? WHERE mutation_id = ? AND status = 'pending'",
                    (
                        encode_datetime(target.updated_at),
                        encode_datetime(target.completed_at),
                        mutation_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise InvalidStateError(
                        "mutation journal record was changed concurrently",
                        details={"reason": "concurrent_transition"},
                    )
            return self._get_on(conn, mutation_id)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def mark_needs_review(self, mutation_id: str, *, reason: str, at: datetime) -> MutationJournalRecord:
        """原子 pending → needs_review；缺失抛 NotFoundError，非 pending 抛 InvalidStateError。"""
        mutation_id = _require_token(mutation_id, field="mutation_id")
        at = ensure_aware_datetime(at, field="at")
        conn = self._database.connect()
        try:
            _require_schema(conn, table=self._TABLE)
            with self._database.transaction(conn):
                row = conn.execute(
                    "SELECT * FROM mutation_journal WHERE mutation_id = ?", (mutation_id,)
                ).fetchone()
                if row is None:
                    raise NotFoundError(
                        "mutation journal record not found",
                        details={"reason": "missing_record"},
                    )
                pending = _parse_mutation_row(row)
                target = pending.mark_needs_review(reason=reason, at=at)
                cursor = conn.execute(
                    "UPDATE mutation_journal SET status = 'needs_review', updated_at = ?,"
                    " needs_review_reason = ? WHERE mutation_id = ? AND status = 'pending'",
                    (
                        encode_datetime(target.updated_at),
                        target.needs_review_reason,
                        mutation_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise InvalidStateError(
                        "mutation journal record was changed concurrently",
                        details={"reason": "concurrent_transition"},
                    )
            return self._get_on(conn, mutation_id)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ---- helpers

    def _column_exists(self, conn: sqlite3.Connection, column: str, value: str) -> bool:
        try:
            row = conn.execute(
                f"SELECT 1 FROM mutation_journal WHERE {column} = ? LIMIT 1", (value,)
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False


# ------------------------------------------------------------ Revision Metadata


class SQLiteRevisionMetadataRepository:
    """product_revisions 表的 Repository（实现 RevisionMetadataRepository Port）。

    前置条件：数据库已通过 ``SQLiteDatabase.migrate()`` 初始化（未迁移时所有公开方法
    fail-closed 抛 configuration 错误，不泄漏底层 'no such table' 细节）。
    """

    _TABLE = "product_revisions"

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    # ---- create

    def create(self, metadata: RevisionMetadata) -> None:
        """写入一条 Revision 元数据（冲突/外键缺失抛 ConflictError，见模块 docstring）。"""
        if not isinstance(metadata, RevisionMetadata):
            raise TypeError("metadata must be a RevisionMetadata")
        conn = self._database.connect()
        try:
            _require_schema(conn, table=self._TABLE)
            with self._database.transaction(conn):
                conn.execute(
                    "INSERT INTO product_revisions"
                    " (revision_id, product_key, revision_number, parent_revision_id,"
                    "  product_sha256, media_manifest_sha256, mutation_id, changed_by,"
                    "  change_reason, restored_from_revision_id, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        metadata.revision_id,
                        metadata.product_key,
                        metadata.revision_number,
                        metadata.parent_revision_id,
                        metadata.product_sha256,
                        metadata.media_manifest_sha256,
                        metadata.mutation_id,
                        metadata.changed_by,
                        metadata.change_reason,
                        metadata.restored_from_revision_id,
                        encode_datetime(metadata.created_at),
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise self._classify_create_conflict(conn, metadata) from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _classify_create_conflict(
        self, conn: sqlite3.Connection, metadata: RevisionMetadata
    ) -> CommerceOpsError:
        if self._revision_id_exists(conn, metadata.revision_id):
            return ConflictError(
                "a revision with this revision id already exists",
                details={"reason": "duplicate_revision_id"},
            )
        if self._revision_number_exists(conn, metadata.product_key, metadata.revision_number):
            return ConflictError(
                "a revision with this number already exists for the product",
                details={"reason": "duplicate_revision_number"},
            )
        if not self._mutation_exists(conn, metadata.mutation_id):
            return ConflictError(
                "the mutation that produced this revision does not exist",
                details={"reason": "missing_mutation"},
            )
        return ConflictError(
            "revision references another revision that does not exist",
            details={"reason": "invalid_revision_reference"},
        )

    # ---- reads

    def get(self, revision_id: str) -> RevisionMetadata | None:
        revision_id = _require_token(revision_id, field="revision_id")
        conn = self._database.connect()
        try:
            _require_schema(conn, table=self._TABLE)
            row = conn.execute(
                "SELECT * FROM product_revisions WHERE revision_id = ?", (revision_id,)
            ).fetchone()
            return _parse_revision_row(row) if row is not None else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def latest(self, product_key: str) -> RevisionMetadata | None:
        """返回指定商品 revision_number 最大的元数据；无修订返回 None。"""
        product_key = _require_token(product_key, field="product_key")
        try:
            with self._database.point_read() as conn:
                _require_schema(conn, table=self._TABLE)
                row = conn.execute(
                    "SELECT * FROM product_revisions WHERE product_key = ?"
                    " ORDER BY revision_number DESC LIMIT 1",
                    (product_key,),
                ).fetchone()
                return _parse_revision_row(row) if row is not None else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc

    def list_for_product(
        self, product_key: str, *, limit: int | None = None
    ) -> tuple[RevisionMetadata, ...]:
        """列出指定商品全部修订元数据，按 revision_number 降序（最新在前）。"""
        product_key = _require_token(product_key, field="product_key")
        limit = _validate_limit(limit)
        conn = self._database.connect()
        try:
            _require_schema(conn, table=self._TABLE)
            if limit is None:
                rows = conn.execute(
                    "SELECT * FROM product_revisions WHERE product_key = ?"
                    " ORDER BY revision_number DESC",
                    (product_key,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM product_revisions WHERE product_key = ?"
                    " ORDER BY revision_number DESC LIMIT ?",
                    (product_key, limit),
                ).fetchall()
            return tuple(_parse_revision_row(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ---- helpers

    def _mutation_exists(self, conn: sqlite3.Connection, mutation_id: str) -> bool:
        try:
            row = conn.execute(
                "SELECT 1 FROM mutation_journal WHERE mutation_id = ? LIMIT 1",
                (mutation_id,),
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False

    def _revision_id_exists(self, conn: sqlite3.Connection, revision_id: str) -> bool:
        try:
            row = conn.execute(
                "SELECT 1 FROM product_revisions WHERE revision_id = ? LIMIT 1", (revision_id,)
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False

    def _revision_number_exists(
        self, conn: sqlite3.Connection, product_key: str, revision_number: int
    ) -> bool:
        try:
            row = conn.execute(
                "SELECT 1 FROM product_revisions WHERE product_key = ? AND revision_number = ?"
                " LIMIT 1",
                (product_key, revision_number),
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False
