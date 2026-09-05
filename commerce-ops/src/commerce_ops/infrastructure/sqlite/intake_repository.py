"""SQLiteIntakeSessionRepository 实现（S3-03B，migration 7 ``create-intake-sessions``）。

实现 S3-03A ``application.intake.IntakeSessionRepository`` Protocol
（plans/2026-09-05-v2-s3-03-proposal-review-apply-contract.md §5），在 migration 7
冻结的 ``intake_sessions`` 单表之上落地：

- **单行 canonical JSON**：整份 ``IntakeSession`` 以 ``codec.encode_session`` 的
  canonical JSON BLOB 存入 ``canonical_document``；只派生 ``session_id`` /
  ``version`` / ``mutation_id`` 三个列（主键 / 乐观并发线性 CAS / Apply 重放唯一
  身份），不复制时间/状态/Proposal/AI Run 审计等可漂移内容列。读侧对列与文档做
  **严格交叉复核**，不一致即损坏。
- ``create``：只接受 **version 0 的 DRAFT** Session（否则稳定 InvalidStateError）；
  重复 ``session_id`` 返回稳定 ``ConflictError``（``duplicate_session_id``），
  原行零改写。
- ``save``：**线性 CAS** —— 调用方必须携带 ``session.version == expected_version+1``
  （恰好一次未持久化变更），随后在单个 ``SQLiteDatabase.transaction``
  （``BEGIN IMMEDIATE``）内读取存储版本：等于 ``expected_version`` 才以带
  ``WHERE session_id AND version = expected_version`` 守卫的原子 UPDATE 推进
  （version/mutation_id/canonical_document 一并替换）；冲突（存储版本漂移）、跳版本、
  回退、``session_id`` 不存在全部零写入并抛稳定错误（``ConflictError`` /
  ``NotFoundError``）。并发重复 save 在 IMMEDIATE 锁内串行化，后到者读到最新版本
  后稳定冲突。
- ``get_by_mutation_id``：按部分唯一索引精确查找（begin_apply 固定 identity 后
  APPLYING 即可命中，供同幂等重放检查）；写侧跨 Session 重复 mutation_id 由数据库
  部分唯一索引拒绝并稳定分类为 ``ConflictError``（``duplicate_mutation_id``）；
  唯一索引被破坏导致读侧出现重复行时 fail-closed。
- **损坏/篡改 fail-closed**（``ConfigurationError``，reason ``corrupt_stored_record``，
  不猜测、不修复、不回显内容）：坏 JSON / 非 object / 重复键 / binary float /
  非有限数 / 未知 ``doc_type`` / 任意层级未知字段或缺失字段 / 未知 enum / 非法
  时间 / 破坏结构不变量 / 非 canonical 书写 / 列与文档身份·版本·mutation 不一致。
- **安全错误**：公开 message/details 为固定安全文本，不回显文档内容、input_text、
  模型 raw_text、SQL 或数据库路径；存储层 ``sqlite3`` 故障映射为稳定
  ``ConfigurationError``（``storage_failure``），原异常只保留为 ``__cause__``。

本类只依赖标准库 ``sqlite3`` 与 Application DTO/Protocol/codec；不读取环境变量、
不读取运行模式、不做授权、不执行 Apply/清理或文件 IO。Repository 的 standalone
事务为基础设施能力；与 Mutation UoW / Apply 的同事务组合留给后续编排任务。
"""

from __future__ import annotations

import sqlite3

from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.intake import (
    IntakeSession,
    IntakeSessionStatus,
    decode_session,
    encode_session,
)

from .database import SQLiteDatabase

_SESSION_TABLE = "intake_sessions"

_SESSION_SELECT = (
    "SELECT session_id, version, mutation_id, canonical_document"
    " FROM intake_sessions"
)


def _schema_not_initialized() -> ConfigurationError:
    return ConfigurationError(
        "database schema is not initialized; run migrate() first",
        details={"reason": "schema_not_initialized"},
    )


def _storage_error() -> ConfigurationError:
    return ConfigurationError(
        "intake session storage is not available",
        details={"reason": "storage_failure"},
    )


def _corrupt_record() -> ConfigurationError:
    return ConfigurationError(
        "a stored intake session record is corrupt",
        details={"reason": "corrupt_stored_record"},
    )


def _require_schema(conn: sqlite3.Connection) -> None:
    """写/读前确认数据库已完成迁移（避免向未迁移库泄漏 'no such table' 细节）。"""
    row = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        " AND name IN ('schema_migrations', ?)",
        (_SESSION_TABLE,),
    ).fetchone()
    if int(row[0]) != 2:
        raise _schema_not_initialized()


def _clean_key(value: object, *, field: str) -> str:
    """查询标识（session_id / mutation_id）：非空、无空白/控制字符。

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
    """可选文本列（mutation_id）：None 原样，否则要求规范文本。"""
    value = row[column]
    if value is None:
        return None
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("invalid stored optional text")
    return value


def _require_int_version(row: sqlite3.Row, column: str) -> int:
    """version 列：真非负整数（拒绝 bool/浮点/文本/负数 —— 篡改即损坏）。"""
    value = row[column]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("invalid stored version")
    return value


def _require_document(row: sqlite3.Row, column: str) -> bytes | str:
    """canonical_document 列：非空 BLOB 或规范文本（存储类型由 DDL 保证）。"""
    value = row[column]
    if isinstance(value, bytes):
        if not value:
            raise ValueError("empty stored document")
        return value
    if isinstance(value, str):
        if not value or value != value.strip():
            raise ValueError("invalid stored document text")
        return value
    raise ValueError("invalid stored document type")


def _decode_row(row: sqlite3.Row) -> IntakeSession:
    """把 intake_sessions 行严格解码为 IntakeSession（列 ↔ 文档交叉复核）。

    内容损坏/篡改（坏 JSON / 非 canonical / 未知字段或 enum / 不变量破坏 / 列与
    文档身份·版本·mutation 不一致）fail-closed：抛稳定 ``ConfigurationError``
    （reason ``corrupt_stored_record``），不猜测、不静默归一化，公开输出不回显行值。
    """
    try:
        session_id = _require_canonical_text(row, "session_id")
        version = _require_int_version(row, "version")
        mutation_id = _optional_text(row, "mutation_id")
        payload = _require_document(row, "canonical_document")
        decoded = decode_session(payload)
        if (
            decoded.session_id != session_id
            or decoded.version != version
            or decoded.mutation_id != mutation_id
        ):
            raise ValueError("stored columns do not match the session document")
        return decoded
    except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc


def _same_session_error() -> ConflictError:
    return ConflictError(
        "an intake session with this session_id already exists",
        details={"reason": "duplicate_session_id"},
    )


class SQLiteIntakeSessionRepository:
    """``IntakeSessionRepository`` 的 SQLite 实现（migration 7 之上）。

    前置条件：数据库已通过 ``SQLiteDatabase.migrate()`` 初始化（未迁移时所有公开
    方法 fail-closed 抛 configuration 错误，不泄漏底层 'no such table' 细节）。
    时间与其余内容随 Session 文档整体保存；本类不读取时钟、不读取环境变量、不自行
    决定授权或运行模式、不执行 Apply/清理或文件 IO。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    # ------------------------------------------------------------ create

    def create(self, session: IntakeSession) -> None:
        """持久化新 Session（version 0，DRAFT）；``session_id`` 冲突抛 ConflictError。"""
        if not isinstance(session, IntakeSession):
            raise TypeError("session must be an IntakeSession")
        if session.status is not IntakeSessionStatus.DRAFT:
            raise InvalidStateError(
                "a new intake session must be created as draft",
                details={"field": "status", "reason": "must_be_draft"},
            )
        if session.version != 0:
            raise InvalidStateError(
                "a new intake session must start at version 0",
                details={"field": "version", "reason": "must_be_version_zero"},
            )
        payload = encode_session(session)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            try:
                with self._database.transaction(conn):
                    conn.execute(
                        "INSERT INTO intake_sessions (session_id, version, mutation_id,"
                        " canonical_document) VALUES (?, ?, ?, ?)",
                        (session.session_id, session.version, session.mutation_id, payload),
                    )
            except sqlite3.IntegrityError as exc:
                # 事务已回滚：确定性存在性探测稳定分类（不解析 SQLite 错误文本）。
                if self._exists(conn, "session_id", session.session_id):
                    raise _same_session_error() from exc
                raise ConflictError(
                    "intake session write conflicted with existing storage state",
                    details={"reason": "intake_session_conflict"},
                ) from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ get

    def get(self, session_id: str) -> IntakeSession | None:
        """按 ``session_id`` 读取；不存在返回 None（只读查询）。"""
        cleaned = _clean_key(session_id, field="session_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = conn.execute(
                _SESSION_SELECT + " WHERE session_id = ?", (cleaned,)
            ).fetchone()
            return _decode_row(row) if row is not None else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ save

    def save(self, session: IntakeSession, expected_version: int) -> None:
        """CAS 保存：见 Protocol docstring；冲突抛 ConflictError，绝不部分写入。"""
        if not isinstance(session, IntakeSession):
            raise TypeError("session must be an IntakeSession")
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise InvalidArgumentError(
                "expected_version must be an integer",
                details={"field": "expected_version", "reason": "invalid_type"},
            )
        if expected_version < 0:
            raise InvalidArgumentError(
                "expected_version must not be negative",
                details={"field": "expected_version", "reason": "negative"},
            )
        # 输入侧序列检查（不触碰数据库即可判定；一次 save 只允许携带一次未持久化变更）。
        if session.version > expected_version + 1:
            raise ConflictError(
                "the session carries more than one unpersisted change",
                details={"reason": "version_jump"},
            )
        if session.version < expected_version + 1:
            raise ConflictError(
                "the session version must advance exactly once",
                details={"reason": "version_rollback"},
            )
        payload = encode_session(session)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            try:
                with self._database.transaction(conn):
                    row = conn.execute(
                        "SELECT version FROM intake_sessions WHERE session_id = ?",
                        (session.session_id,),
                    ).fetchone()
                    if row is None:
                        raise NotFoundError(
                            "intake session not found",
                            details={"reason": "missing_session"},
                        )
                    stored = row["version"]
                    if (
                        isinstance(stored, bool)
                        or not isinstance(stored, int)
                        or stored < 0
                    ):
                        raise _corrupt_record()
                    if stored != expected_version:
                        raise ConflictError(
                            "the stored intake session changed since it was read",
                            details={"reason": "version_mismatch"},
                        )
                    cursor = conn.execute(
                        "UPDATE intake_sessions SET version = ?, mutation_id = ?,"
                        " canonical_document = ? WHERE session_id = ? AND version = ?",
                        (
                            session.version,
                            session.mutation_id,
                            payload,
                            session.session_id,
                            expected_version,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise ConflictError(
                            "the intake session changed concurrently",
                            details={"reason": "concurrent_change"},
                        )
            except sqlite3.IntegrityError as exc:
                # 事务已回滚：唯一可能为 mutation_id 与另一 Session 冲突。
                raise self._classify_save_conflict(conn, session) from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _classify_save_conflict(
        self, conn: sqlite3.Connection, session: IntakeSession
    ) -> ConflictError:
        """save IntegrityError 稳定分类（mutation_id 部分唯一索引冲突）。"""
        if session.mutation_id is not None and self._mutation_held_by_other(
            conn, session.session_id, session.mutation_id
        ):
            return ConflictError(
                "another intake session already records this apply mutation id",
                details={"reason": "duplicate_mutation_id"},
            )
        return ConflictError(
            "intake session save conflicted with existing storage state",
            details={"reason": "intake_session_conflict"},
        )

    # ------------------------------------------------------------ get_by_mutation_id

    def get_by_mutation_id(self, mutation_id: str) -> IntakeSession | None:
        """按 Apply mutation_id 读取（重放检查用）；不存在返回 None（只读查询）。

        APPLYING（begin_apply 固定 identity 并已保存）即可命中；唯一索引被破坏导致
        重复行时 fail-closed（``corrupt_stored_record``），不静默选一行。
        """
        cleaned = _clean_key(mutation_id, field="mutation_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                _SESSION_SELECT + " WHERE mutation_id = ?", (cleaned,)
            ).fetchall()
            if not rows:
                return None
            if len(rows) > 1:
                raise _corrupt_record()
            return _decode_row(rows[0])
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ 探测助手

    @staticmethod
    def _exists(conn: sqlite3.Connection, column: str, value: str) -> bool:
        try:
            row = conn.execute(
                f"SELECT 1 FROM {_SESSION_TABLE} WHERE {column} = ? LIMIT 1",
                (value,),
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False

    @staticmethod
    def _mutation_held_by_other(
        conn: sqlite3.Connection, session_id: str, mutation_id: str
    ) -> bool:
        try:
            row = conn.execute(
                f"SELECT 1 FROM {_SESSION_TABLE} WHERE mutation_id = ?"
                " AND session_id <> ? LIMIT 1",
                (mutation_id, session_id),
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False
