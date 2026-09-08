"""SQLiteUserTransaction 实现（S7-01a6a，migration 14 ``users`` 表之上）。

实现 ``application.system.user_management`` 冻结的 ``UserTransaction`` Port：
供跨 users.caddy 协调的用户变更**可恢复事务**使用的**显式 begin/commit/
rollback** 用户事务。与 ``SQLiteUserRepository`` 的读-改-写语义完全一致
（重复 add → 稳定 ``ConflictError`` ``user_already_exists``；目标缺失 →
``NotFoundError`` ``user_not_found``；无实际变化幂等 no-op；实际变化且
``updated_at`` 早于存储行 → ``ConflictError`` ``stale_updated_at``），差别只在
事务边界：

- ``begin()`` 在**单条连接**上以 ``BEGIN IMMEDIATE`` 打开事务；此后的
  ``add``/``update``/``disable`` 都在该未提交事务内执行（协调方在外部 Caddy
  validate/reload 成功前**不得 commit**）。
- ``commit()`` 一次提交全部 staged 变更；失败抛稳定 ``ConfigurationError``
  （``storage_failure``）并**关闭连接**（未提交内容随连接关闭回滚，绝不留下
  已提交的半变更）。
- ``rollback()`` 回滚未提交变更（真实 ``ROLLBACK``；协调方禁止用 DELETE
  补偿新用户）；回滚后连接关闭。
- 提交/回滚后事务结束（``active=False``）；未 ``begin()`` 或已结束时任何操作/
  提交 → ``InvalidStateError``（``user_transaction_not_active``）。

与 ``SQLiteUserRepository`` 相同：不保存密码/hash/token/密钥列、username 冻结
规则（``^[A-Za-z0-9._-]{1,64}$``）、审计时间单调（``stale_updated_at``）、
损坏/篡改行 fail-closed（``ConfigurationError`` ``corrupt_stored_record``）；
本类不读环境变量、不读时钟（时间全部由调用方显式提供）。

本模块为 ``commerce_ops.infrastructure.sqlite`` 公共面的一部分；新增稳定 reason
token 须 Codex 审核。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence

from commerce_ops.application.contracts import Role, parse_role
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.system.users import (
    UserAccount,
    clean_actor,
    clean_username,
    is_valid_username,
    require_aware_datetime,
)

from ._time import decode_datetime, encode_datetime
from .database import SQLiteDatabase

_USERS_TABLE = "users"

_USER_SELECT = (
    "SELECT username, role, enabled, created_at, created_by,"
    " updated_at, updated_by FROM users"
)


# ---------------------------------------------------------------- 稳定错误


def _schema_not_initialized() -> ConfigurationError:
    return ConfigurationError(
        "database schema is not initialized; run migrate() first",
        details={"reason": "schema_not_initialized"},
    )


def _storage_error() -> ConfigurationError:
    return ConfigurationError(
        "user storage is not available",
        details={"reason": "storage_failure"},
    )


def _corrupt_record() -> ConfigurationError:
    return ConfigurationError(
        "a stored user record is corrupt",
        details={"reason": "corrupt_stored_record"},
    )


def _duplicate_user() -> ConflictError:
    return ConflictError(
        "a user with this username already exists",
        details={"field": "username", "reason": "user_already_exists"},
    )


def _user_not_found() -> NotFoundError:
    return NotFoundError(
        "user does not exist",
        details={"field": "username", "reason": "user_not_found"},
    )


def _no_change_fields() -> InvalidArgumentError:
    return InvalidArgumentError(
        "at least one of role or enabled must be provided",
        details={"reason": "missing_change"},
    )


def _stale_updated_at() -> ConflictError:
    return ConflictError(
        "updated_at must not be earlier than the stored user updated_at",
        details={"field": "updated_at", "reason": "stale_updated_at"},
    )


def _transaction_not_active() -> InvalidStateError:
    return InvalidStateError(
        "a user transaction is not active; call begin() first",
        details={"reason": "user_transaction_not_active"},
    )


def _transaction_already_active() -> InvalidStateError:
    return InvalidStateError(
        "a user transaction is already active",
        details={"reason": "user_transaction_already_active"},
    )


def _require_schema(conn: sqlite3.Connection) -> None:
    """写/读前确认数据库已完成迁移（避免向未迁移库泄漏 'no such table' 细节）。"""
    row = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        " AND name IN ('schema_migrations', ?)",
        (_USERS_TABLE,),
    ).fetchone()
    if int(row[0]) != 2:
        raise _schema_not_initialized()


def _canonical_text(row: sqlite3.Row, column: str) -> str:
    """文本列：非空、无首尾空白（存储规范值；带首尾空白即篡改/损坏）。"""
    value = row[column]
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("invalid stored text")
    return value


def _require_int_column(row: sqlite3.Row, column: str) -> int:
    """整数列：真 int（拒绝 bool/浮点/文本 —— 篡改即损坏）。"""
    value = row[column]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("invalid stored integer")
    return value


def _decode_user_row(row: sqlite3.Row) -> UserAccount:
    """把 users 行严格解码为 UserAccount（fail-closed；与 Repository 一致）。"""
    try:
        username = _canonical_text(row, "username")
        if not is_valid_username(username):
            raise ValueError("invalid stored username")
        created_at = decode_datetime(_canonical_text(row, "created_at"))
        updated_at = decode_datetime(_canonical_text(row, "updated_at"))
        if updated_at < created_at:
            raise ValueError("invalid stored chronology")
        return UserAccount(
            username=username,
            role=_canonical_text(row, "role"),
            enabled=_require_int_column(row, "enabled") == 1,
            created_at=created_at,
            created_by=_canonical_text(row, "created_by"),
            updated_at=updated_at,
            updated_by=_canonical_text(row, "updated_by"),
        )
    except (TypeError, ValueError, InvalidArgumentError) as exc:
        raise _corrupt_record() from exc


def _select_user(conn: sqlite3.Connection, username: str) -> sqlite3.Row | None:
    """按 username 查询原始行（不抛业务错误；调用方决定失败语义）。"""
    return conn.execute(
        _USER_SELECT + " WHERE username = ?", (username,)
    ).fetchone()


def _execute_commit(conn: sqlite3.Connection) -> None:
    """提交当前事务（模块级函数，便于确定性故障注入测试）。"""
    conn.execute("COMMIT")


def _execute_rollback(conn: sqlite3.Connection) -> None:
    """回滚当前事务（模块级函数，便于确定性故障注入测试）。"""
    conn.execute("ROLLBACK")


# ---------------------------------------------------------------- 事务实现


class SQLiteUserTransaction:
    """``UserTransaction`` 的 SQLite 显式事务实现（migration 14 ``users`` 表）。

    前置条件：数据库已通过 ``SQLiteDatabase.migrate()`` 初始化（未迁移/旧 schema
    时 ``begin()`` fail-closed 抛 configuration 错误，不泄漏 'no such table'）。
    单实例单线程使用：``begin`` → staged 操作 → ``commit``/``rollback``（连接
    关闭、事务结束）；再次使用需重新 ``begin()``。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database
        self._conn: sqlite3.Connection | None = None
        self._active = False

    # ------------------------------------------------------------ 事务边界

    @property
    def active(self) -> bool:
        """当前是否处于进行中的显式事务。"""
        return self._active

    def begin(self) -> None:
        """打开显式 IMMEDIATE 事务（未提交；失败前不得有外部副作用）。"""
        if self._active:
            raise _transaction_already_active()
        conn = self._database.connect()
        try:
            _require_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            conn.close()
            raise _storage_error() from exc
        self._conn = conn
        self._active = True

    def commit(self) -> None:
        """提交全部 staged 变更；失败抛稳定存储错误并关闭连接。"""
        if not self._active:
            raise _transaction_not_active()
        conn = self._conn
        assert conn is not None
        try:
            _execute_commit(conn)
        except sqlite3.Error as exc:
            # 提交失败：关闭连接让未提交内容随连接回滚，绝不留下半提交状态。
            self._close_quietly()
            raise _storage_error() from exc
        self._close_quietly()

    def rollback(self) -> None:
        """回滚未提交变更（真实 ROLLBACK，非 DELETE 补偿）；随后事务结束。"""
        if not self._active:
            raise _transaction_not_active()
        conn = self._conn
        assert conn is not None
        try:
            _execute_rollback(conn)
        except sqlite3.Error:
            # 回滚失败：关闭连接（连接关闭时 sqlite 自动回滚未提交内容）。
            pass
        finally:
            self._close_quietly()

    def _close_quietly(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None
        self._active = False

    def _require_active(self) -> sqlite3.Connection:
        if not self._active or self._conn is None:
            raise _transaction_not_active()
        return self._conn

    # ------------------------------------------------------------ add

    def add(self, user: UserAccount) -> UserAccount:
        """事务内新增用户（不提交）；重复 username → 稳定 ConflictError。"""
        if not isinstance(user, UserAccount):
            raise TypeError("user must be a UserAccount")
        conn = self._require_active()
        try:
            if _select_user(conn, user.username) is not None:
                raise _duplicate_user()
            conn.execute(
                "INSERT INTO users"
                " (username, role, enabled, created_at, created_by,"
                "  updated_at, updated_by)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    user.username,
                    user.role.value,
                    1 if user.enabled else 0,
                    encode_datetime(user.created_at),
                    user.created_by,
                    encode_datetime(user.updated_at),
                    user.updated_by,
                ),
            )
            row = _select_user(conn, user.username)
            if row is None:
                raise _corrupt_record()
            return _decode_user_row(row)
        except sqlite3.IntegrityError as exc:
            if _select_user(conn, user.username) is not None:
                raise _duplicate_user() from exc
            raise ConflictError(
                "user creation conflicted",
                details={"field": "username", "reason": "user_creation_conflict"},
            ) from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc

    # ------------------------------------------------------------ update

    def update(
        self,
        username: object,
        *,
        role: object | None = None,
        enabled: object | None = None,
        updated_at: object,
        updated_by: object,
    ) -> UserAccount:
        """事务内更新角色/启用态（不提交）；无实际变化幂等 no-op。"""
        cleaned_username = clean_username(username)
        resolved_role = None if role is None else parse_role(role)
        if enabled is not None and not isinstance(enabled, bool):
            raise InvalidArgumentError(
                "enabled must be a boolean",
                details={"field": "enabled", "reason": "invalid_type"},
            )
        if resolved_role is None and enabled is None:
            raise _no_change_fields()
        aware_at = require_aware_datetime(updated_at, field="updated_at")
        actor = clean_actor(updated_by, field="updated_by")
        conn = self._require_active()
        try:
            try:
                return self._apply_change(
                    conn,
                    cleaned_username,
                    role=resolved_role,
                    enabled=enabled,
                    updated_at=aware_at,
                    updated_by=actor,
                )
            except sqlite3.IntegrityError as exc:
                raise self._classify_change_conflict(
                    conn, cleaned_username
                ) from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc

    # ------------------------------------------------------------ disable

    def disable(
        self,
        username: object,
        *,
        updated_at: object,
        updated_by: object,
    ) -> UserAccount:
        """事务内禁用用户（不提交）；已禁用幂等 no-op（不删除 snippet 行）。"""
        cleaned_username = clean_username(username)
        aware_at = require_aware_datetime(updated_at, field="updated_at")
        actor = clean_actor(updated_by, field="updated_by")
        conn = self._require_active()
        try:
            try:
                return self._apply_change(
                    conn,
                    cleaned_username,
                    role=None,
                    enabled=False,
                    updated_at=aware_at,
                    updated_by=actor,
                )
            except sqlite3.IntegrityError as exc:
                raise self._classify_change_conflict(
                    conn, cleaned_username
                ) from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc

    @staticmethod
    def _apply_change(
        conn: sqlite3.Connection,
        username: str,
        *,
        role: Role | None,
        enabled: bool | None,
        updated_at: object,
        updated_by: str,
    ) -> UserAccount:
        """事务内读-改-写：目标缺失 NotFound；无实际变化 no-op 返回当前行。"""
        row = _select_user(conn, username)
        if row is None:
            raise _user_not_found()
        current = _decode_user_row(row)
        next_role = current.role if role is None else role
        next_enabled = current.enabled if enabled is None else enabled
        if next_role is current.role and next_enabled is current.enabled:
            return current  # 幂等 no-op：不写入、不推进更新元数据
        # 审计时间单调：实际字段变化时，updated_at 不得早于存储行当前时间。
        if updated_at < current.updated_at:
            raise _stale_updated_at()
        conn.execute(
            "UPDATE users SET role = ?, enabled = ?, updated_at = ?,"
            " updated_by = ? WHERE username = ?",
            (
                next_role.value,
                1 if next_enabled else 0,
                encode_datetime(updated_at),
                updated_by,
                username,
            ),
        )
        row = _select_user(conn, username)
        if row is None:
            raise _corrupt_record()
        return _decode_user_row(row)

    @staticmethod
    def _classify_change_conflict(
        conn: sqlite3.Connection, username: str
    ) -> NotFoundError | ConflictError:
        """IntegrityError（防御路径）后的确定性分类：目标缺失 → NotFound。"""
        if _select_user(conn, username) is None:
            return _user_not_found()
        return ConflictError(
            "user change conflicted",
            details={"field": "username", "reason": "user_update_conflict"},
        )

    # ------------------------------------------------------------ get / list

    def get(self, username: object) -> UserAccount | None:
        """事务内按 username 读取（可见本事务 staged 变更）；不存在返回 None。"""
        cleaned_username = clean_username(username)
        conn = self._require_active()
        try:
            row = _select_user(conn, cleaned_username)
            return _decode_user_row(row) if row is not None else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc

    def list(self) -> Sequence[UserAccount]:
        """事务内返回全部用户（含 staged 变更；按 username 升序，确定性）。"""
        conn = self._require_active()
        try:
            rows = conn.execute(
                _USER_SELECT + " ORDER BY username ASC"
            ).fetchall()
            return tuple(_decode_user_row(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
