"""SQLiteUserRepository 实现（S7-01，migration 14 ``create-user-accounts``）。

实现 ``commerce_ops.application.system.users`` 冻结的 ``UserRepository``
Protocol，在 migration 14 ``users`` 表之上落地平台**用户权威存储**：

- 只保存非敏感身份事实（username/四角色/enabled/更新时间元数据）；无
  密码/hash/token/密钥列。username 按冻结规则
  （``^[A-Za-z0-9._-]{1,64}$``：只含字母/数字/点/下划线/连字符，首字符允许
  点/下划线/连字符，不含 @/+ 与空白/控制字符）清洗与复核；数据库层以 trigger
  拒绝 DELETE 与 username 改写（无 delete 路径、不可改名）。
- **审计时间单调**：发生实际字段变化的 ``update``/``disable`` 若携带的
  ``updated_at`` 早于当前存储行的 ``updated_at``，以稳定 ``ConflictError``
  （``stale_updated_at``）拒绝——审计时间不得倒退；相等时间按确定性语义处理
  （实际变化照常写入并保留同刻 ``updated_at``），无实际变化的幂等 no-op 不写
  入、不推进元数据。
- 写操作（``add``/``update``/``disable``）各自在单个
  ``SQLiteDatabase.transaction``（BEGIN IMMEDIATE）内原子完成：
  ``add`` 先探测后写入（重复 username → 稳定 ``ConflictError``
  ``user_already_exists``；``IntegrityError`` 防御路径映射同一稳定错误，
  **不解析 SQLite 异常正文**）；``update``/``disable`` 先读行——目标缺失 →
  ``NotFoundError`` ``user_not_found``，字段无实际变化时幂等 no-op（不写入、
  不推进更新元数据），有变化时同事务写入并推进 updated_at/updated_by。
- 读侧（``get``/``list``/``resolve``）为无写事务只读查询，逐字段严格解码：
  username 必须匹配冻结规则、role 必须为四角色之一、enabled 0/1、时间定宽
  UTC、身份字段规范；任何损坏/篡改/未知值一律 ``ConfigurationError``
  （``corrupt_stored_record``），不回显内容。
- ``resolve(actor)`` 满足 Web ``UserAccessResolver``：只有存在且 enabled 的合法
  用户返回 ``Role``；未知/禁用/非法 actor 返回 ``None``（fail-closed）；损坏行
  抛 ``ConfigurationError``（fail-closed，不静默授权、不静默拒绝）。
- 本类只依赖标准库 ``sqlite3`` 与既有 Application DTO/合同；不读取环境变量、
  不读运行模式、不做授权、不读取时钟（时间全部由调用方显式提供）。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import datetime

from commerce_ops.application.contracts import Role, parse_role
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    NotFoundError,
)
from commerce_ops.application.system.users import (
    UserAccount,
    UserRepository,  # noqa: F401  # 文档性 Protocol 引用（runtime check）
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
    """把 users 行严格解码为 UserAccount（fail-closed）。

    任何未知/损坏值（含绕过 DB CHECK 的篡改）都映射为稳定
    ``corrupt_stored_record``，不回显内容。
    """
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


# ---------------------------------------------------------------- Repository


class SQLiteUserRepository:
    """``UserRepository`` 的 SQLite 实现（migration 14 ``users`` 表之上）。

    前置条件：数据库已通过 ``SQLiteDatabase.migrate()`` 初始化（未迁移/旧 schema
    时所有公开方法 fail-closed 抛 configuration 错误，不泄漏底层 'no such
    table' 细节）。每次公开方法自开连接、自关连接，不跨调用共享连接。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    # ------------------------------------------------------------ add

    def add(self, user: UserAccount) -> UserAccount:
        """新增用户并返回存储结果（重复 username → 稳定 ConflictError）。"""
        if not isinstance(user, UserAccount):
            raise TypeError("user must be a UserAccount")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            try:
                with self._database.transaction(conn):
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
                raise self._classify_add_conflict(conn, user.username) from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _classify_add_conflict(
        self, conn: sqlite3.Connection, username: str
    ) -> ConflictError:
        """IntegrityError（防御路径）后的确定性分类：探测存在性，不解析正文。

        探测查询的 sqlite3 故障向外传播（由外层统一映射为固定 storage_failure），
        不吞掉、不误分类为已存在。
        """
        if _select_user(conn, username) is not None:
            return _duplicate_user()
        return ConflictError(
            "user creation conflicted",
            details={"field": "username", "reason": "user_creation_conflict"},
        )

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
        """更新角色与/或启用状态；无实际变化时幂等 no-op（不推进元数据）。

        发生实际字段变化时 ``updated_at`` 不得早于存储行当前 ``updated_at``
        （否则 ``ConflictError`` ``stale_updated_at``）；相等时间照常写入。
        """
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
        conn = self._database.connect()
        try:
            _require_schema(conn)
            try:
                with self._database.transaction(conn):
                    return self._apply_change(
                        conn,
                        cleaned_username,
                        role=resolved_role,
                        enabled=enabled,
                        updated_at=aware_at,
                        updated_by=actor,
                    )
            except sqlite3.IntegrityError as exc:
                raise self._classify_change_conflict(conn, cleaned_username) from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ disable

    def disable(
        self,
        username: object,
        *,
        updated_at: object,
        updated_by: object,
    ) -> UserAccount:
        """禁用用户（已禁用时幂等 no-op；重新启用走 update(enabled=True)）。

        发生实际变化时同样受 ``updated_at`` 单调约束（早于存储行时间 →
        ``ConflictError`` ``stale_updated_at``）。
        """
        cleaned_username = clean_username(username)
        aware_at = require_aware_datetime(updated_at, field="updated_at")
        actor = clean_actor(updated_by, field="updated_by")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            try:
                with self._database.transaction(conn):
                    return self._apply_change(
                        conn,
                        cleaned_username,
                        role=None,
                        enabled=False,
                        updated_at=aware_at,
                        updated_by=actor,
                    )
            except sqlite3.IntegrityError as exc:
                raise self._classify_change_conflict(conn, cleaned_username) from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _apply_change(
        conn: sqlite3.Connection,
        username: str,
        *,
        role: Role | None,
        enabled: bool | None,
        updated_at: datetime,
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

    def _classify_change_conflict(
        self, conn: sqlite3.Connection, username: str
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
        """按 username 确定性读取；不存在返回 None（不抛错）。"""
        cleaned_username = clean_username(username)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = _select_user(conn, cleaned_username)
            return _decode_user_row(row) if row is not None else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list(self) -> Sequence[UserAccount]:
        """返回全部用户（含已禁用；按 username 升序，确定性）。"""
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                _USER_SELECT + " ORDER BY username ASC"
            ).fetchall()
            return tuple(_decode_user_row(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ resolve

    def resolve(self, actor: object) -> Role | None:
        """把受信身份解析为 Role（满足 Web UserAccessResolver）。

        - 非字符串或不符合 username 冻结规则 → None（不查询、不抛错）。
        - 未知用户 → None；已禁用用户 → None（fail-closed）。
        - 存在且 enabled 的合法用户 → 其 ``Role``。
        - 存储行损坏 → ``ConfigurationError``（fail-closed，不静默授权、
          也不把损坏行静默当作未知用户）。
        """
        if not is_valid_username(actor):
            return None
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = _select_user(conn, actor)
            if row is None:
                return None
            # 全行严格解码：任何损坏/篡改列（含时间/身份元数据）都 fail-closed，
            # 不静默授权也不静默当作未知用户。
            account = _decode_user_row(row)
            if account.username != actor:
                raise _corrupt_record()
            return account.role if account.enabled else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()
