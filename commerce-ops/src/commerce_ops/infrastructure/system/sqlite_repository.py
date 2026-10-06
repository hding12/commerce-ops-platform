"""SQLite 系统运行时状态 Repository（S1-05A）。

实现 ``application.system.SystemStateRepository``：

- ``get``：确定性读取 migration 2 ``system_state`` 单行（id = 1）；无行时返回
  ``SystemRuntimeState.default()``（maintenance_read_only），**不因环境变量或
  重启自动启用写入**。
- ``replace``：单语句原子 upsert（``INSERT ... ON CONFLICT(id) DO UPDATE``，
  last-write-wins）；状态值由 DTO 保证合法，DB CHECK 兜底。
- 损坏/篡改行 fail-closed：解码（模式 token、定宽 UTC 时间、更新者清洗）任何
  失败都抛 ``ConfigurationError``（reason ``corrupt_system_state``）。
- 存储层错误统一翻译为稳定 ``CommerceOpsError``；公开输出不含路径、SQL 或表名。

本任务只做存储；Admin 授权 / Capability / 迁移报告 precondition 门禁由
S1-05B ``application.system.write_gate`` 实现。
"""

from __future__ import annotations

import sqlite3

from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
)
from commerce_ops.application.system import SystemRuntimeState
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.sqlite._time import decode_datetime, encode_datetime

_TOKEN_COLUMNS = ("mode", "updated_by", "reason")


def _storage_error() -> ConfigurationError:
    # 消息不含路径/SQL/表名（fail-closed 且不泄漏底层细节）
    return ConfigurationError(
        "system state storage is not available",
        details={"reason": "storage_unavailable"},
    )


class SQLiteSystemStateRepository:
    """``SystemStateRepository`` 的 SQLite 实现（单行原子替换）。"""

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise InvalidArgumentError(
                "system state repository requires a SQLiteDatabase",
                details={"field": "database", "reason": "invalid_type"},
            )
        self._database = database

    # ------------------------------------------------------------ get

    def get(self) -> SystemRuntimeState:
        conn = self._database.connect()
        try:
            row = conn.execute(
                "SELECT mode, updated_at, updated_by, reason FROM system_state WHERE id = 1"
            ).fetchone()
            if row is None:
                return SystemRuntimeState.default()
            return self._decode(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_from_connection(self, connection: sqlite3.Connection) -> SystemRuntimeState:
        """读取调用方已锁定事务中的状态，供claim与维护模式切换线性化。"""
        if not isinstance(connection, sqlite3.Connection):
            raise InvalidArgumentError(
                "an active SQLite connection is required",
                details={"field": "connection", "reason": "invalid_type"},
            )
        try:
            row = connection.execute(
                "SELECT mode, updated_at, updated_by, reason FROM system_state WHERE id = 1"
            ).fetchone()
            if row is None:
                return SystemRuntimeState.default()
            return self._decode(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc

    # ------------------------------------------------------------ replace

    def replace(self, state: SystemRuntimeState) -> None:
        if not isinstance(state, SystemRuntimeState):
            raise InvalidArgumentError(
                "replace requires a SystemRuntimeState",
                details={"field": "state", "reason": "invalid_type"},
            )
        conn = self._database.connect()
        try:
            # 写操作必须经 database.transaction（S1-02 冻结不变量）；异常时事务
            # 整体回滚，旧状态保持不变、不留半写。
            with self._database.transaction(conn):
                conn.execute(
                    "INSERT INTO system_state (id, mode, updated_at, updated_by, reason)"
                    " VALUES (1, ?, ?, ?, ?)"
                    " ON CONFLICT(id) DO UPDATE SET mode = excluded.mode,"
                    " updated_at = excluded.updated_at, updated_by = excluded.updated_by,"
                    " reason = excluded.reason",
                    (
                        state.mode.value,
                        encode_datetime(state.updated_at) if state.updated_at is not None else None,
                        state.updated_by,
                        state.reason,
                    ),
                )
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ 解码

    def _decode(self, row) -> SystemRuntimeState:
        """把存储行解码回 SystemRuntimeState；任何不一致 fail-closed。"""
        try:
            for column in _TOKEN_COLUMNS:
                value = row[column]
                # 仓库只写规范值；带首尾空白即外部篡改，不归一化
                if isinstance(value, str) and value != value.strip():
                    raise ValueError("non-canonical stored token")
            raw_time = row["updated_at"]
            updated_at = decode_datetime(raw_time) if raw_time is not None else None
            return SystemRuntimeState(
                mode=row["mode"],
                updated_at=updated_at,
                updated_by=row["updated_by"],
                reason=row["reason"],
            )
        except (ValueError, InvalidArgumentError) as exc:
            raise ConfigurationError(
                "stored system state is corrupt",
                details={"reason": "corrupt_system_state"},
            ) from exc
