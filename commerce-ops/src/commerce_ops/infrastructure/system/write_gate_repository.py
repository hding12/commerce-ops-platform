"""SQLite SystemStateAuditRepository（S1-05B）。

实现 ``application.system.SystemStateAuditRepository.replace_with_audit``：
把 ``SystemRuntimeState``（migration 2 单行 ``system_state``）与 ``AuditEvent``
（``audit_events``，append-only）在**同一个 ``SQLiteDatabase.transaction``**
内原子写入：

- 成功：状态行与审计行同时提交，重启可见；每个成功状态都有对应审计，不存在
  状态/审计半写。
- 任一步失败（重复 ``event_id``、缺表、任意 DB 错误）经事务整体回滚：**旧状态
  保持、无成功审计、无部分行**；调用方绝不会看到「write_enabled 而无审计」或
  「审计已写而状态未写」。
- ``system_state`` 保持单行 last-write-wins（``INSERT ... ON CONFLICT(id)
  DO UPDATE``）；``audit_events`` 保持追加式（UPDATE/DELETE 由 migration 2
  trigger 在数据库层拒绝）。
- 重复 ``event_id`` 探测分类为 ``ConflictError``（与 ``SQLiteAuditEventRepository``
  一致）；其余存储层错误统一翻译为稳定 ``CommerceOpsError``，公开输出不含路径、
  SQL、表名或事件值。
- 本类不做任何授权/门禁判定（那是 ``application.system.MaintenanceWriteGate``
  的职责）；只保证状态+审计的原子持久。
"""

from __future__ import annotations

import json
import sqlite3

from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
)
from commerce_ops.application.system import SystemRuntimeState
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.sqlite._time import encode_datetime


def _storage_error() -> ConfigurationError:
    # 消息不含路径/SQL/表名（fail-closed 且不泄漏底层细节）
    return ConfigurationError(
        "system state audit write is not available",
        details={"reason": "storage_unavailable"},
    )


def _encode_change_summary(event: AuditEvent) -> str | None:
    """把事件的 ``change_summary`` 编码为严格 JSON 文本（公共内部助手）。"""
    if event.change_summary is None:
        return None
    try:
        return json.dumps(event.change_summary, allow_nan=False)
    except ValueError as exc:
        raise ConfigurationError(
            "audit event encoding failed",
            details={"reason": "encoding_failed"},
        ) from exc


class SQLiteSystemStateAuditRepository:
    """``SystemStateAuditRepository`` 的 SQLite 实现（状态+审计单事务原子写）。"""

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise InvalidArgumentError(
                "system state audit repository requires a SQLiteDatabase",
                details={"field": "database", "reason": "invalid_type"},
            )
        self._database = database

    # ------------------------------------------------------------ replace_with_audit

    def replace_with_audit(self, state: SystemRuntimeState, event: AuditEvent) -> None:
        """在同一事务内原子写 system_state（单行 upsert）与 audit_events（append）。

        任一步失败整体回滚：旧状态保持、无成功审计。重复 event_id 抛
        ``ConflictError``。存储层错误为稳定 ``ConfigurationError``。
        """
        if not isinstance(state, SystemRuntimeState):
            raise InvalidArgumentError(
                "replace_with_audit requires a SystemRuntimeState",
                details={"field": "state", "reason": "invalid_type"},
            )
        if not isinstance(event, AuditEvent):
            raise InvalidArgumentError(
                "replace_with_audit requires an AuditEvent",
                details={"field": "event", "reason": "invalid_type"},
            )
        summary_text = _encode_change_summary(event)
        conn = self._database.connect()
        try:
            # 写操作必须经 database.transaction（S1-02 冻结不变量）；异常时事务整体
            # 回滚：system_state 与 audit_events 都回到事务前，绝无状态/审计半写。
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
                conn.execute(
                    "INSERT INTO audit_events (event_id, actor, source, request_id,"
                    " triggered_by, action, object_type, object_id, change_summary, result,"
                    " reason, occurred_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        event.event_id,
                        event.actor,
                        event.source.value,
                        event.request_id,
                        event.triggered_by,
                        event.action,
                        event.object_type,
                        event.object_id,
                        summary_text,
                        event.result.value,
                        event.reason,
                        encode_datetime(event.occurred_at),
                    ),
                )
        except sqlite3.IntegrityError as exc:
            # 事务已整体回滚；探测重复 event_id 以稳定分类（追加式日志不做幂等重放）。
            exists = conn.execute(
                "SELECT 1 FROM audit_events WHERE event_id = ?", (event.event_id,)
            ).fetchone()
            if exists is not None:
                raise ConflictError(
                    "audit event already exists",
                    details={"reason": "duplicate_event_id"},
                ) from exc
            raise _storage_error() from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()
