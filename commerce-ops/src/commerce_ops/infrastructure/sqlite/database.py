"""显式 SQLite database/connection factory 与事务助手（S1-02）。

设计要点：

- **路径显式传入**：``SQLiteDatabase(path)`` 只接受调用方显式给出的数据库文件路径；
  本任务不读取环境变量、不创建正式数据根。路径只做词法校验（非空、无控制字符），
  错误消息不含路径值。
- **连接 factory**：每个 ``connect()`` 返回独立连接并启用
  ``PRAGMA foreign_keys = ON`` 与 ``PRAGMA busy_timeout``；连接以 ``autocommit``
  模式打开（模块不做隐式事务），因此任何写操作都**必须**经 ``transaction()`` 显式
  进入事务，读操作单语句自动可见。
- **事务助手**：``BEGIN IMMEDIATE`` 开始（写意向锁 + busy_timeout 排队），正常退出
  ``COMMIT``，异常退出 ``ROLLBACK`` 后重抛原异常；禁止嵌套事务；可显式启用线程内只读点查连接复用，
  不跨请求保留事务，其余连接由调用方关闭。连接默认 ``check_same_thread=True``，禁止隐式跨线程共享。
- **迁移**：``migrate()`` 委托 ``migrations.run_migrations``；所有待应用版本在
   **同一个 IMMEDIATE 事务内整批原子应用**（锁内重读并校验台账，失败整批回滚、
   不留半版），并发调用串行化且幂等。
- **完整性检查**：``integrity_check()`` / ``foreign_key_check()`` 为**只读**结构化
  结果；不自动修复、不创建备份、不执行 VACUUM。
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing, contextmanager
from threading import local
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ErrorCode,
    InvalidStateError,
)

from .migrations import run_migrations

_DEFAULT_BUSY_TIMEOUT_MS = 5_000


def _raise_storage_error() -> CommerceOpsError:
    return CommerceOpsError(
        "storage operation failed",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": "storage_failure"},
    )


def _validate_database_path(path: object) -> str:
    if path is None:
        raise ConfigurationError(
            "a database path must be provided explicitly",
            details={"reason": "missing_path"},
        )
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if not isinstance(path, str):
        raise ConfigurationError(
            "database path must be a string or path-like value",
            details={"reason": "invalid_path_type"},
        )
    stripped = path.strip()
    if not stripped:
        raise ConfigurationError(
            "database path must not be empty",
            details={"reason": "empty_path"},
        )
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in stripped):
        raise ConfigurationError(
            "database path must not contain control characters",
            details={"reason": "invalid_path"},
        )
    return stripped  # 返回规范值：去除首尾空白


@dataclass(frozen=True, slots=True)
class IntegrityIssue:
    """``PRAGMA integrity_check`` 的单行只读结果（成功时为单个 ``ok``）。"""

    detail: str


@dataclass(frozen=True, slots=True)
class ForeignKeyViolation:
    """``PRAGMA foreign_key_check`` 的单行只读结果（一个失效的外键引用）。"""

    table: str
    rowid: int | None
    parent: str
    fkid: int


class SQLiteDatabase:
    """数据库文件封装：连接 factory、事务助手、迁移与只读完整性检查。"""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        busy_timeout_ms: int = _DEFAULT_BUSY_TIMEOUT_MS,
        reuse_point_reads: bool = False,
    ) -> None:
        if isinstance(busy_timeout_ms, bool) or not isinstance(busy_timeout_ms, int):
            raise ConfigurationError(
                "busy_timeout_ms must be an integer",
                details={"reason": "invalid_busy_timeout"},
            )
        if busy_timeout_ms < 0:
            raise ConfigurationError(
                "busy_timeout_ms must not be negative",
                details={"reason": "invalid_busy_timeout"},
            )
        self._path = _validate_database_path(path)
        self._busy_timeout_ms = busy_timeout_ms
        self._readers = local() if reuse_point_reads else None

    @contextmanager
    def point_read(self):
        """只供短点查使用。每线程一个只读连接，不复用事务或查询结果。"""
        state = self._readers
        if state is None:
            with closing(self.connect()) as conn:
                yield conn
            return
        try:
            info = os.stat(self._path)
        except OSError as exc:
            raise _raise_storage_error() from exc
        identity = (os.getpid(), info.st_dev, info.st_ino)
        conn = getattr(state, "conn", None)
        if conn is not None and state.identity != identity:
            conn.close()
            state.conn = conn = None
        if conn is None:
            conn = self._connect_read_only()
            state.conn = conn
            state.identity = identity
        try:
            yield conn
        except sqlite3.Error:
            state.conn = None
            conn.close()
            raise
        finally:
            if state.conn is not None and conn.in_transaction:
                state.conn = None
                conn.close()

    # ------------------------------------------------------------ 连接 factory

    @property
    def path(self) -> str:
        return self._path

    def connect(self) -> sqlite3.Connection:
        """打开一个新的可写连接（启用外键与 busy_timeout；autocommit 手工事务模式）。"""
        try:
            conn = sqlite3.connect(self._path, autocommit=True)
        except sqlite3.Error as exc:
            raise _raise_storage_error() from exc
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(f"PRAGMA busy_timeout = {int(self._busy_timeout_ms)}")
        except sqlite3.Error as exc:
            conn.close()
            raise _raise_storage_error() from exc
        return conn

    def _connect_read_only(self) -> sqlite3.Connection:
        """打开一个只读连接（文件必须已存在）。"""
        if not os.path.isfile(self._path):
            raise ConfigurationError(
                "database file does not exist",
                details={"reason": "missing_database"},
            )
        uri = f"file:{quote(os.path.abspath(self._path), safe='/')}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, autocommit=True)
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {int(self._busy_timeout_ms)}")
        except sqlite3.Error as exc:
            raise _raise_storage_error() from exc
        return conn

    # ------------------------------------------------------------ 事务助手

    def transaction(self, conn: sqlite3.Connection) -> "_Transaction":
        """返回显式事务上下文（BEGIN IMMEDIATE / COMMIT / ROLLBACK）。"""
        return _Transaction(conn)

    # ------------------------------------------------------------ 迁移

    def migrate(self) -> tuple[int, ...]:
        """应用全部待应用迁移，返回本次新应用的版本元组（幂等；失败即抛错并回滚）。"""
        conn = self.connect()
        try:
            return run_migrations(conn, transaction=self.transaction)
        finally:
            conn.close()

    def schema_version(self) -> int:
        """只读返回台账最高版本；文件不存在或台账表不存在/为空时返回 0。

        不创建文件：路径不存在时直接返回 0；存在时经只读连接查询。错误消息不含路径。
        """
        if not os.path.isfile(self._path):
            return 0
        conn = self._connect_read_only()
        try:
            table = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
            ).fetchone()
            if table is None:
                return 0
            row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
            return int(row[0]) if row[0] is not None else 0
        except sqlite3.Error as exc:
            raise _raise_storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ 只读完整性检查

    def integrity_check(self) -> tuple[IntegrityIssue, ...]:
        """只读 ``PRAGMA integrity_check``：正常为单个 ``ok``，异常列出问题行。"""
        conn = self._connect_read_only()
        try:
            conn.execute("PRAGMA cache_size = -16384")
            rows = conn.execute("PRAGMA integrity_check").fetchall()
            return tuple(IntegrityIssue(detail=str(row[0])) for row in rows)
        except sqlite3.Error as exc:
            raise _raise_storage_error() from exc
        finally:
            conn.close()

    def foreign_key_check(self) -> tuple[ForeignKeyViolation, ...]:
        """只读 ``PRAGMA foreign_key_check``：返回全部失效外键引用（无则为空）。"""
        conn = self._connect_read_only()
        try:
            conn.execute("PRAGMA cache_size = -16384")
            rows = conn.execute("PRAGMA foreign_key_check").fetchall()
            violations: list[ForeignKeyViolation] = []
            for row in rows:
                violations.append(
                    ForeignKeyViolation(
                        table=str(row[0]),
                        rowid=None if row[1] is None else int(row[1]),
                        parent=str(row[2]),
                        fkid=int(row[3]),
                    )
                )
            return tuple(violations)
        except sqlite3.Error as exc:
            raise _raise_storage_error() from exc
        finally:
            conn.close()


class _Transaction:
    """显式 IMMEDIATE 事务：正常退出 COMMIT；异常退出 ROLLBACK 后重抛原异常。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __enter__(self) -> "_Transaction":
        if self._conn.in_transaction:
            raise InvalidStateError(
                "a transaction is already active on this connection",
                details={"reason": "nested_transaction"},
            )
        self._conn.execute("BEGIN IMMEDIATE")
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        if exc_type is None:
            try:
                self._conn.execute("COMMIT")
            except BaseException:
                self._rollback_quietly()
                raise
        else:
            self._rollback_quietly()
        return False

    def _rollback_quietly(self) -> None:
        try:
            self._conn.execute("ROLLBACK")
        except sqlite3.Error:
            # 原异常优先：回滚失败不吞掉业务异常，连接随后由调用方关闭并释放锁。
            pass
