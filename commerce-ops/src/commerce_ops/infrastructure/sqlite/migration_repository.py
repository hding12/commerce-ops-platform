"""SQLiteMigrationEvidenceRepository（S2-04C3A，migration 6）。

实现 ``commerce_ops.application.migration.product_v1.run_evidence`` 冻结的
``MigrationEvidenceRepository`` Port（migration 6 ``create-product-v1-migration-
evidence`` 的 ``migration_run_intents`` / ``migration_product_evidence`` 两表）：

- ``create_run(run, items)``：**同一事务**建档 run + 全量 items（items 严格覆盖
  ``run.product_count``、逐条 ``run_id`` 与 run 一致、``product_key`` 唯一升序、
  全部 pending）。建档后任何一步失败整体回滚（无半 run/半 item）。相同完整 intent
  （run 指纹/product_count/created_at 与逐条 product_key + 单商品指纹 + mutation/
  revision 身份 + created_at 逐字段一致）重放返回已存证据且零重复写；相同 run_id
  对应不同指纹/商品集合稳定 ``ConflictError``；并发重复建档在唯一约束冲突后重读并
  走同一重放判定（同 intent 幂等返回、异 intent 冲突）。
- 受控状态转换全部在**同一事务**内先读后写，且以 ``WHERE status = 'pending'`` 做
  原子 UPDATE（行数不为 1 即 fail-closed）。逐商品转换前校验 run 仍为 pending
  （run 已终态后证据不可事后改写）；``mark_run_completed`` 在事务内核对逐商品证据
  行数与完成数（总数 == product_count 且全部 completed，缺失即损坏）后才可
  pending → completed。
- 终态重放幂等：相同内容（completed_at / 完成结果或 needs_review reason）的重复
  转换直接返回已存证据，**不写数据库、不改 updated/completed 时间**；终态不同
  内容 / 反向转换抛稳定 ``ConflictError`` / ``InvalidStateError``。
- 损坏/非 canonical 行 fail-closed（``ConfigurationError``，reason
  ``corrupt_stored_record``）：读行时逐字段要求规范存储（文本非空无首尾空白、
  时间定宽可解析、sha256/标识/状态/形状经 DTO 二次校验），不做猜测、不做修复。
- 本类只依赖标准库 ``sqlite3`` 与 Application DTO/Protocol；不读取环境变量、不
  读取运行模式；离线迁移授权与新空目标约束由 C3B 编排负责。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import datetime

from commerce_ops.application.contracts.dto import ensure_aware_datetime
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.migration.product_v1.run_evidence import (
    MigrationEvidenceRepository,
    MigrationProductEvidence,
    MigrationRunIntent,
    MigrationRunStatus,
)

from ._time import decode_datetime, encode_datetime
from .database import SQLiteDatabase

_RUN_TABLE = "migration_run_intents"
_ITEM_TABLE = "migration_product_evidence"

_RUN_TEXT_COLUMNS = (
    "run_id",
    "source_inventory_sha256",
    "source_facts_sha256",
    "conversion_plan_sha256",
    "status",
    "created_at",
    "updated_at",
)
_RUN_OPTIONAL_TEXT_COLUMNS = (
    "completed_at",
    "needs_review_reason",
)
_ITEM_TEXT_COLUMNS = (
    "run_id",
    "product_key",
    "source_sha256",
    "conversion_sha256",
    "mutation_id",
    "revision_id",
    "status",
    "created_at",
    "updated_at",
)
_ITEM_OPTIONAL_TEXT_COLUMNS = (
    "completed_at",
    "needs_review_reason",
    "product_sha256",
    "media_manifest_sha256",
    "sku_allocation_sha256",
)

_RUN_SELECT = (
    "SELECT run_id, source_inventory_sha256, source_facts_sha256,"
    " conversion_plan_sha256, product_count, status, created_at, updated_at,"
    " completed_at, needs_review_reason FROM migration_run_intents"
)
_ITEM_SELECT = (
    "SELECT run_id, product_key, source_sha256, conversion_sha256, mutation_id,"
    " revision_id, status, created_at, updated_at, completed_at,"
    " needs_review_reason, product_number, product_sha256,"
    " media_manifest_sha256, sku_allocation_sha256 FROM migration_product_evidence"
)


def _schema_not_initialized() -> ConfigurationError:
    return ConfigurationError(
        "database schema is not initialized; run migrate() first",
        details={"reason": "schema_not_initialized"},
    )


def _storage_error() -> ConfigurationError:
    return ConfigurationError(
        "migration evidence storage is not available",
        details={"reason": "storage_failure"},
    )


def _corrupt_record() -> ConfigurationError:
    return ConfigurationError(
        "a stored migration evidence record is corrupt",
        details={"reason": "corrupt_stored_record"},
    )


def _require_schema(conn: sqlite3.Connection) -> None:
    """写/读前确认数据库已完成迁移（避免向未迁移库泄漏 'no such table' 细节）。"""
    row = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        " AND name IN ('schema_migrations', ?, ?)",
        (_RUN_TABLE, _ITEM_TABLE),
    ).fetchone()
    if int(row[0]) != 3:
        raise _schema_not_initialized()


def _clean_key(value: object, *, field: str) -> str:
    """查询标识（run_id / product_key）：非空、无空白/控制字符。

    拒绝**任意** Unicode 空白与控制字符，含**首尾空白**——不得 strip 后接受，
    返回原值（不裁剪）。
    """
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a non-empty string",
            details={"field": field, "reason": "invalid_type"},
        )
    if not value:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    for ch in value:
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise InvalidArgumentError(
                f"{field} must not contain whitespace or control characters",
                details={"field": field, "reason": "whitespace_or_control"},
            )
    return value


def _require_canonical_text(row: sqlite3.Row, column: str) -> str:
    """文本列：非空、无首尾空白（存储规范值；带首尾空白即篡改/损坏）。"""
    value = row[column]
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("invalid stored text")
    return value


def _optional_text(row: sqlite3.Row, column: str) -> str | None:
    """可选文本列（reason/完成哈希/时间）：None 原样，否则要求规范文本。"""
    value = row[column]
    if value is None:
        return None
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("invalid stored optional text")
    return value


def _require_int(row: sqlite3.Row, column: str) -> int:
    """整数列：真 int（拒绝 bool/浮点/文本）。"""
    value = row[column]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("invalid stored integer")
    return value


def _decode_run_row(row: sqlite3.Row) -> MigrationRunIntent:
    """把 migration_run_intents 行严格解码为 MigrationRunIntent。

    任何非规范/篡改行 fail-closed（``ConfigurationError`` corrupt_stored_record）。
    """
    try:
        for column in _RUN_TEXT_COLUMNS:
            _require_canonical_text(row, column)
        for column in _RUN_OPTIONAL_TEXT_COLUMNS:
            _optional_text(row, column)
        product_count = _require_int(row, "product_count")
        return MigrationRunIntent(
            run_id=row["run_id"],
            source_inventory_sha256=row["source_inventory_sha256"],
            source_facts_sha256=row["source_facts_sha256"],
            conversion_plan_sha256=row["conversion_plan_sha256"],
            product_count=product_count,
            status=MigrationRunStatus(row["status"]),
            created_at=decode_datetime(row["created_at"]),
            updated_at=decode_datetime(row["updated_at"]),
            completed_at=(
                decode_datetime(row["completed_at"]) if row["completed_at"] is not None else None
            ),
            needs_review_reason=_optional_text(row, "needs_review_reason"),
        )
    except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc


def _decode_item_row(row: sqlite3.Row) -> MigrationProductEvidence:
    """把 migration_product_evidence 行严格解码为 MigrationProductEvidence。

    任何非规范/篡改/形状不符行 fail-closed（``ConfigurationError``
    corrupt_stored_record）。
    """
    try:
        for column in _ITEM_TEXT_COLUMNS:
            _require_canonical_text(row, column)
        for column in _ITEM_OPTIONAL_TEXT_COLUMNS:
            _optional_text(row, column)
        product_number = row["product_number"]
        if product_number is not None:
            product_number = _require_int(row, "product_number")
        return MigrationProductEvidence(
            run_id=row["run_id"],
            product_key=row["product_key"],
            source_sha256=row["source_sha256"],
            conversion_sha256=row["conversion_sha256"],
            mutation_id=row["mutation_id"],
            revision_id=row["revision_id"],
            status=MigrationRunStatus(row["status"]),
            created_at=decode_datetime(row["created_at"]),
            updated_at=decode_datetime(row["updated_at"]),
            completed_at=(
                decode_datetime(row["completed_at"]) if row["completed_at"] is not None else None
            ),
            needs_review_reason=_optional_text(row, "needs_review_reason"),
            product_number=product_number,
            product_sha256=_optional_text(row, "product_sha256"),
            media_manifest_sha256=_optional_text(row, "media_manifest_sha256"),
            sku_allocation_sha256=_optional_text(row, "sku_allocation_sha256"),
        )
    except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc


def _same_run_intent(a: MigrationRunIntent, b: MigrationRunIntent) -> bool:
    """run immutable intent 相等：身份 + 三个整树指纹 + product_count + created_at。"""
    return (
        a.run_id == b.run_id
        and a.source_inventory_sha256 == b.source_inventory_sha256
        and a.source_facts_sha256 == b.source_facts_sha256
        and a.conversion_plan_sha256 == b.conversion_plan_sha256
        and a.product_count == b.product_count
        and a.created_at == b.created_at
    )


def _same_item_intent(a: MigrationProductEvidence, b: MigrationProductEvidence) -> bool:
    """逐商品 immutable intent 相等：身份 + 单商品指纹 + mutation/revision + created_at。"""
    return (
        a.run_id == b.run_id
        and a.product_key == b.product_key
        and a.source_sha256 == b.source_sha256
        and a.conversion_sha256 == b.conversion_sha256
        and a.mutation_id == b.mutation_id
        and a.revision_id == b.revision_id
        and a.created_at == b.created_at
    )


class SQLiteMigrationEvidenceRepository:
    """``MigrationEvidenceRepository`` 的 SQLite 实现（migration 6 之上）。

    前置条件：数据库已通过 ``SQLiteDatabase.migrate()`` 初始化（未迁移时所有公开
    方法 fail-closed 抛 configuration 错误，不泄漏底层 'no such table' 细节）。
    转换时间（``completed_at`` / ``at``）由调用方显式提供 timezone-aware datetime；
    本类不读取时钟、不读取环境变量、不自行决定授权或运行模式。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    # ------------------------------------------------------------ create_run

    def create_run(
        self,
        run: MigrationRunIntent,
        items: Sequence[MigrationProductEvidence],
    ) -> tuple[MigrationRunIntent, tuple[MigrationProductEvidence, ...]]:
        """原子建档 run + 全量 items；同完整 intent 重放返回已存证据（零重复写）。"""
        if not isinstance(run, MigrationRunIntent):
            raise TypeError("run must be a MigrationRunIntent")
        if run.status is not MigrationRunStatus.PENDING:
            raise InvalidStateError(
                "a new migration run must be created as pending",
                details={"field": "status", "reason": "must_be_pending"},
            )
        if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
            raise TypeError("items must be a sequence of MigrationProductEvidence")
        item_list = tuple(items)
        if len(item_list) != run.product_count:
            raise InvalidArgumentError(
                "items must cover exactly the run product_count",
                details={"field": "items", "reason": "count_mismatch"},
            )
        if not all(isinstance(item, MigrationProductEvidence) for item in item_list):
            raise TypeError("items must contain MigrationProductEvidence instances")
        previous: str | None = None
        for item in item_list:
            if item.status is not MigrationRunStatus.PENDING:
                raise InvalidStateError(
                    "a new product evidence must be created as pending",
                    details={"field": "status", "reason": "must_be_pending"},
                )
            if item.run_id != run.run_id:
                raise InvalidArgumentError(
                    "each item run_id must equal the run run_id",
                    details={"field": "run_id", "reason": "run_id_mismatch"},
                )
            if previous is not None and item.product_key <= previous:
                raise InvalidArgumentError(
                    "items product keys must be unique and strictly sorted ascending",
                    details={"field": "product_key", "reason": "not_sorted_unique"},
                )
            previous = item.product_key
        conn = self._database.connect()
        try:
            _require_schema(conn)
            existing = self._fetch_run_row(conn, run.run_id)
            if existing is not None:
                return self._replay_existing(conn, run, item_list, existing)
            try:
                with self._database.transaction(conn):
                    self._insert_run_row(conn, run)
                    for item in item_list:
                        self._insert_item_row(conn, item)
            except sqlite3.IntegrityError as exc:
                # 事务已回滚：并发窗口内另一进程先建档 → 重读后走同一重放判定。
                raced = self._fetch_run_row(conn, run.run_id)
                if raced is not None:
                    return self._replay_existing(conn, run, item_list, raced)
                raise self._classify_create_conflict(conn, item_list) from exc
            return self._read_existing(conn, run.run_id)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _insert_run_row(self, conn: sqlite3.Connection, run: MigrationRunIntent) -> None:
        conn.execute(
            "INSERT INTO migration_run_intents (run_id, source_inventory_sha256,"
            " source_facts_sha256, conversion_plan_sha256, product_count, status,"
            " created_at, updated_at, completed_at, needs_review_reason)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run.run_id,
                run.source_inventory_sha256,
                run.source_facts_sha256,
                run.conversion_plan_sha256,
                run.product_count,
                run.status.value,
                encode_datetime(run.created_at),
                encode_datetime(run.updated_at),
                None,
                None,
            ),
        )

    def _insert_item_row(self, conn: sqlite3.Connection, item: MigrationProductEvidence) -> None:
        conn.execute(
            "INSERT INTO migration_product_evidence (run_id, product_key, source_sha256,"
            " conversion_sha256, mutation_id, revision_id, status, created_at,"
            " updated_at, completed_at, needs_review_reason, product_number,"
            " product_sha256, media_manifest_sha256, sku_allocation_sha256)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item.run_id,
                item.product_key,
                item.source_sha256,
                item.conversion_sha256,
                item.mutation_id,
                item.revision_id,
                item.status.value,
                encode_datetime(item.created_at),
                encode_datetime(item.updated_at),
                None,
                None,
                None,
                None,
                None,
                None,
            ),
        )

    def _replay_existing(
        self,
        conn: sqlite3.Connection,
        run: MigrationRunIntent,
        items: tuple[MigrationProductEvidence, ...],
        run_row: sqlite3.Row,
    ) -> tuple[MigrationRunIntent, tuple[MigrationProductEvidence, ...]]:
        """run 已存在：逐字段核对 immutable intent，一致则返回已存证据（零写）。"""
        stored_run = _decode_run_row(run_row)
        if not _same_run_intent(run, stored_run):
            raise ConflictError(
                "a migration run with this run_id already exists with a different identity",
                details={"reason": "run_identity_conflict"},
            )
        stored_items = self._fetch_item_rows(conn, run.run_id)
        if len(stored_items) != stored_run.product_count:
            raise _corrupt_record()
        if len(stored_items) != len(items):
            raise ConflictError(
                "a migration run with this run_id already exists with different items",
                details={"reason": "run_items_conflict"},
            )
        by_key = {item.product_key: item for item in stored_items}
        for item in items:
            stored = by_key.get(item.product_key)
            if stored is None or not _same_item_intent(item, stored):
                raise ConflictError(
                    "a migration run with this run_id already exists with different items",
                    details={"reason": "run_items_conflict"},
                )
        return stored_run, stored_items

    def _read_existing(
        self, conn: sqlite3.Connection, run_id: str
    ) -> tuple[MigrationRunIntent, tuple[MigrationProductEvidence, ...]]:
        run_row = self._fetch_run_row(conn, run_id)
        if run_row is None:  # 理论不可达（同事务内刚插入）
            raise _corrupt_record()
        stored_run = _decode_run_row(run_row)
        items = self._fetch_item_rows(conn, run_id)
        if len(items) != stored_run.product_count:
            raise _corrupt_record()
        return stored_run, items

    def _classify_create_conflict(
        self,
        conn: sqlite3.Connection,
        items: tuple[MigrationProductEvidence, ...],
    ) -> ConflictError:
        """事务回滚后按存在性探测稳定分类（不解析 SQLite 错误文本）。"""
        for item in items:
            if self._exists(conn, _ITEM_TABLE, "mutation_id", item.mutation_id):
                return ConflictError(
                    "a migration evidence with this mutation id already exists",
                    details={"reason": "duplicate_mutation_id"},
                )
            if self._exists(conn, _ITEM_TABLE, "revision_id", item.revision_id):
                return ConflictError(
                    "a migration evidence with this revision id already exists",
                    details={"reason": "duplicate_revision_id"},
                )
        return ConflictError(
            "migration evidence write conflicted with existing storage state",
            details={"reason": "evidence_conflict"},
        )

    @staticmethod
    def _exists(conn: sqlite3.Connection, table: str, column: str, value: str) -> bool:
        try:
            row = conn.execute(
                f"SELECT 1 FROM {table} WHERE {column} = ? LIMIT 1", (value,)
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False

    # ------------------------------------------------------------ 只读

    def get_run(self, run_id: str) -> MigrationRunIntent | None:
        """按 run_id 读取 run 证据；不存在返回 None（只读查询）。"""
        cleaned = _clean_key(run_id, field="run_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = self._fetch_run_row(conn, cleaned)
            return _decode_run_row(row) if row is not None else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_items(self, run_id: str) -> tuple[MigrationProductEvidence, ...]:
        """按 run_id 读取全部逐商品证据（按 product_key 升序）；run 缺失返回空元组。"""
        cleaned = _clean_key(run_id, field="run_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            run_row = self._fetch_run_row(conn, cleaned)
            if run_row is None:
                return ()
            stored_run = _decode_run_row(run_row)
            items = self._fetch_item_rows(conn, cleaned)
            if len(items) != stored_run.product_count:
                raise _corrupt_record()
            return items
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _fetch_run_row(conn: sqlite3.Connection, run_id: str) -> sqlite3.Row | None:
        return conn.execute(_RUN_SELECT + " WHERE run_id = ?", (run_id,)).fetchone()

    @staticmethod
    def _fetch_item_rows(conn: sqlite3.Connection, run_id: str) -> tuple[MigrationProductEvidence, ...]:
        rows = conn.execute(
            _ITEM_SELECT + " WHERE run_id = ? ORDER BY product_key ASC", (run_id,)
        ).fetchall()
        return tuple(_decode_item_row(row) for row in rows)

    @staticmethod
    def _fetch_item_row(
        conn: sqlite3.Connection, run_id: str, product_key: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            _ITEM_SELECT + " WHERE run_id = ? AND product_key = ?", (run_id, product_key)
        ).fetchone()

    # ------------------------------------------------------------ mark_item_*

    def mark_item_completed(
        self,
        run_id: str,
        product_key: str,
        *,
        product_number: int,
        product_sha256: str,
        media_manifest_sha256: str,
        sku_allocation_sha256: str,
        completed_at: datetime,
    ) -> MigrationProductEvidence:
        """pending → completed（同事务；run 必须仍 pending；终态重放/冲突语义见 docstring）。"""
        cleaned_run = _clean_key(run_id, field="run_id")
        cleaned_key = _clean_key(product_key, field="product_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                self._require_pending_run(conn, cleaned_run)
                row = self._fetch_item_row(conn, cleaned_run, cleaned_key)
                if row is None:
                    raise NotFoundError(
                        "migration product evidence not found",
                        details={"reason": "missing_item"},
                    )
                stored = _decode_item_row(row)
                if stored.status is MigrationRunStatus.PENDING:
                    target = stored.mark_completed(
                        product_number=product_number,
                        product_sha256=product_sha256,
                        media_manifest_sha256=media_manifest_sha256,
                        sku_allocation_sha256=sku_allocation_sha256,
                        completed_at=completed_at,
                    )
                    cursor = conn.execute(
                        "UPDATE migration_product_evidence SET status = 'completed',"
                        " updated_at = ?, completed_at = ?, product_number = ?,"
                        " product_sha256 = ?, media_manifest_sha256 = ?,"
                        " sku_allocation_sha256 = ? WHERE run_id = ? AND product_key = ?"
                        " AND status = 'pending'",
                        (
                            encode_datetime(target.updated_at),
                            encode_datetime(target.completed_at),
                            target.product_number,
                            target.product_sha256,
                            target.media_manifest_sha256,
                            target.sku_allocation_sha256,
                            cleaned_run,
                            cleaned_key,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise InvalidStateError(
                            "migration product evidence changed concurrently",
                            details={"reason": "concurrent_transition"},
                        )
                elif stored.status is MigrationRunStatus.COMPLETED:
                    if not self._same_completion(
                        stored,
                        product_number=product_number,
                        product_sha256=product_sha256,
                        media_manifest_sha256=media_manifest_sha256,
                        sku_allocation_sha256=sku_allocation_sha256,
                        completed_at=completed_at,
                    ):
                        raise ConflictError(
                            "the completed product evidence conflicts with this completion",
                            details={"reason": "completion_content_mismatch"},
                        )
                else:
                    raise InvalidStateError(
                        "needs_review product evidence cannot be completed",
                        details={"field": "status", "reason": "invalid_transition"},
                    )
            row = self._fetch_item_row(conn, cleaned_run, cleaned_key)
            if row is None:  # 理论不可达（同事务内刚转换）
                raise _corrupt_record()
            return _decode_item_row(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def mark_item_needs_review(
        self,
        run_id: str,
        product_key: str,
        *,
        reason: str,
        at: datetime,
    ) -> MigrationProductEvidence:
        """pending → needs_review（同事务；run 必须仍 pending；终态重放/冲突语义见 docstring）。"""
        cleaned_run = _clean_key(run_id, field="run_id")
        cleaned_key = _clean_key(product_key, field="product_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                self._require_pending_run(conn, cleaned_run)
                row = self._fetch_item_row(conn, cleaned_run, cleaned_key)
                if row is None:
                    raise NotFoundError(
                        "migration product evidence not found",
                        details={"reason": "missing_item"},
                    )
                stored = _decode_item_row(row)
                if stored.status is MigrationRunStatus.PENDING:
                    target = stored.mark_needs_review(reason=reason, at=at)
                    cursor = conn.execute(
                        "UPDATE migration_product_evidence SET status = 'needs_review',"
                        " updated_at = ?, needs_review_reason = ?"
                        " WHERE run_id = ? AND product_key = ? AND status = 'pending'",
                        (
                            encode_datetime(target.updated_at),
                            target.needs_review_reason,
                            cleaned_run,
                            cleaned_key,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise InvalidStateError(
                            "migration product evidence changed concurrently",
                            details={"reason": "concurrent_transition"},
                        )
                elif stored.status is MigrationRunStatus.NEEDS_REVIEW:
                    if stored.needs_review_reason != _require_reason(reason):
                        raise ConflictError(
                            "the needs_review product evidence conflicts with this review",
                            details={"reason": "review_reason_mismatch"},
                        )
                else:
                    raise InvalidStateError(
                        "completed product evidence cannot be moved to needs_review",
                        details={"field": "status", "reason": "invalid_transition"},
                    )
            row = self._fetch_item_row(conn, cleaned_run, cleaned_key)
            if row is None:  # 理论不可达
                raise _corrupt_record()
            return _decode_item_row(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _require_pending_run(self, conn: sqlite3.Connection, run_id: str) -> None:
        """run 行必须存在且仍 pending；否则逐商品证据不可再转换。"""
        run_row = self._fetch_run_row(conn, run_id)
        if run_row is None:
            raise NotFoundError(
                "migration run not found",
                details={"reason": "missing_run"},
            )
        run = _decode_run_row(run_row)
        if run.status is not MigrationRunStatus.PENDING:
            raise InvalidStateError(
                "product evidence can only change while its run is pending",
                details={"field": "status", "reason": "run_not_pending"},
            )

    @staticmethod
    def _same_completion(
        stored: MigrationProductEvidence,
        *,
        product_number: int,
        product_sha256: str,
        media_manifest_sha256: str,
        sku_allocation_sha256: str,
        completed_at: datetime,
    ) -> bool:
        return (
            stored.product_number == product_number
            and stored.product_sha256 == product_sha256
            and stored.media_manifest_sha256 == media_manifest_sha256
            and stored.sku_allocation_sha256 == sku_allocation_sha256
            and stored.completed_at == completed_at
        )

    # ------------------------------------------------------------ mark_run_*

    def mark_run_completed(self, run_id: str, *, completed_at: datetime) -> MigrationRunIntent:
        """全部逐商品 completed 后 pending → completed（同事务核对；重放幂等）。"""
        cleaned = _clean_key(run_id, field="run_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                row = self._fetch_run_row(conn, cleaned)
                if row is None:
                    raise NotFoundError(
                        "migration run not found",
                        details={"reason": "missing_run"},
                    )
                stored = _decode_run_row(row)
                if stored.status is MigrationRunStatus.PENDING:
                    self._require_all_items_completed(conn, stored)
                    target = stored.mark_completed(completed_at=completed_at)
                    cursor = conn.execute(
                        "UPDATE migration_run_intents SET status = 'completed',"
                        " updated_at = ?, completed_at = ?"
                        " WHERE run_id = ? AND status = 'pending'",
                        (
                            encode_datetime(target.updated_at),
                            encode_datetime(target.completed_at),
                            cleaned,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise InvalidStateError(
                            "migration run changed concurrently",
                            details={"reason": "concurrent_transition"},
                        )
                elif stored.status is MigrationRunStatus.COMPLETED:
                    if stored.completed_at != _ensure_aware_completed_at(completed_at):
                        raise ConflictError(
                            "the completed migration run conflicts with this completion",
                            details={"reason": "completed_at_mismatch"},
                        )
                else:
                    raise InvalidStateError(
                        "a needs_review migration run cannot be completed",
                        details={"field": "status", "reason": "invalid_transition"},
                    )
            row = self._fetch_run_row(conn, cleaned)
            if row is None:  # 理论不可达
                raise _corrupt_record()
            return _decode_run_row(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def mark_run_needs_review(
        self, run_id: str, *, reason: str, at: datetime
    ) -> MigrationRunIntent:
        """pending → needs_review（同事务；重放/反向稳定冲突）。"""
        cleaned = _clean_key(run_id, field="run_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                row = self._fetch_run_row(conn, cleaned)
                if row is None:
                    raise NotFoundError(
                        "migration run not found",
                        details={"reason": "missing_run"},
                    )
                stored = _decode_run_row(row)
                if stored.status is MigrationRunStatus.PENDING:
                    target = stored.mark_needs_review(reason=reason, at=at)
                    cursor = conn.execute(
                        "UPDATE migration_run_intents SET status = 'needs_review',"
                        " updated_at = ?, needs_review_reason = ?"
                        " WHERE run_id = ? AND status = 'pending'",
                        (
                            encode_datetime(target.updated_at),
                            target.needs_review_reason,
                            cleaned,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise InvalidStateError(
                            "migration run changed concurrently",
                            details={"reason": "concurrent_transition"},
                        )
                elif stored.status is MigrationRunStatus.NEEDS_REVIEW:
                    if stored.needs_review_reason != _require_reason(reason):
                        raise ConflictError(
                            "the needs_review migration run conflicts with this review",
                            details={"reason": "review_reason_mismatch"},
                        )
                else:
                    raise InvalidStateError(
                        "a completed migration run cannot be moved to needs_review",
                        details={"field": "status", "reason": "invalid_transition"},
                    )
            row = self._fetch_run_row(conn, cleaned)
            if row is None:  # 理论不可达
                raise _corrupt_record()
            return _decode_run_row(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _require_all_items_completed(
        self, conn: sqlite3.Connection, run: MigrationRunIntent
    ) -> None:
        """run 完成前置：逐商品证据行数与 product_count 一致且全部 completed。"""
        row = conn.execute(
            "SELECT count(*) AS total,"
            " sum(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed"
            " FROM migration_product_evidence WHERE run_id = ?",
            (run.run_id,),
        ).fetchone()
        total = int(row["total"])
        completed = int(row["completed"]) if row["completed"] is not None else 0
        if total != run.product_count:
            raise _corrupt_record()
        if completed != run.product_count:
            raise InvalidStateError(
                "a migration run can only be completed after every product is completed",
                details={"field": "status", "reason": "unfinished_items"},
            )


def _require_reason(value: object) -> str:
    """重放 reason 比较用的规范值（非空、无首尾空白）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "needs_review reason must be a string",
            details={"field": "reason", "reason": "invalid_type"},
        )
    stripped = value.strip()
    if not stripped:
        raise InvalidArgumentError(
            "needs_review reason must not be empty",
            details={"field": "reason", "reason": "missing"},
        )
    return stripped


def _ensure_aware_completed_at(value: object) -> datetime:
    try:
        return ensure_aware_datetime(value, field="completed_at")
    except (TypeError, ValueError) as exc:
        raise InvalidArgumentError(
            "completed_at must be a timezone-aware datetime",
            details={"field": "completed_at", "reason": "invalid_datetime"},
        ) from exc
