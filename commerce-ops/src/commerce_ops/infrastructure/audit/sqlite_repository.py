"""SQLite 追加式审计 Repository（S1-05A）。

实现 ``application.audit.AuditEventRepository``：

- ``append``：INSERT 到 migration 2 的 ``audit_events`` 表；重复 ``event_id``
  经唯一主键探测分类为 ``ConflictError``（追加式日志不做幂等重放）。
- ``get`` / ``list``：确定性读取（``list`` 按 ``occurred_at`` DESC、
  ``event_id`` DESC 排序取最近 ``limit`` 条）。
- UPDATE/DELETE 由 migration 2 的 append-only trigger 在数据库层拒绝。
- 损坏/篡改行 fail-closed：解码（时间定宽文本、JSON 摘要、token 清洗）任何
  失败都抛 ``ConfigurationError``（reason ``corrupt_audit_row``），不静默跳过、
  不猜测、不归一化。
- 存储层错误统一翻译为稳定 ``CommerceOpsError``；公开输出不含路径、SQL、
  表名或事件内容。

本模块不使用正式 data root；连接与迁移由调用方经 ``SQLiteDatabase`` 管理。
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
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.sqlite._time import decode_datetime, encode_datetime

_COLUMNS = (
    "event_id",
    "actor",
    "source",
    "request_id",
    "triggered_by",
    "action",
    "object_type",
    "object_id",
    "change_summary",
    "result",
    "reason",
    "occurred_at",
)

_SELECT_SQL = (
    "SELECT event_id, actor, source, request_id, triggered_by, action, object_type,"
    " object_id, change_summary, result, reason, occurred_at FROM audit_events"
)


def _require_event_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidArgumentError(
            "invalid event_id",
            details={"field": "event_id", "reason": "empty"},
        )
    return value.strip()


def _require_limit(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise InvalidArgumentError(
            "invalid limit",
            details={"field": "limit", "reason": "invalid_limit"},
        )
    return value


def _storage_error() -> ConfigurationError:
    # 消息不含路径/SQL/表名（fail-closed 且不泄漏底层细节）
    return ConfigurationError(
        "audit storage is not available",
        details={"reason": "storage_unavailable"},
    )


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """JSON 解码 object_pairs_hook：重复键直接失败，不做 last-key-wins。"""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in stored audit change_summary")
        result[key] = value
    return result


def _reject_json_nonfinite(value: str) -> None:
    """JSON 解码 parse_constant：拒绝 Infinity/-Infinity/NaN 字面量。"""
    raise ValueError("non-finite constant in stored audit change_summary")


class SQLiteAuditEventRepository:
    """``AuditEventRepository`` 的 SQLite 实现（追加式日志）。"""

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise InvalidArgumentError(
                "audit repository requires a SQLiteDatabase",
                details={"field": "database", "reason": "invalid_type"},
            )
        self._database = database

    # ------------------------------------------------------------ append

    def append(self, event: AuditEvent) -> None:
        if not isinstance(event, AuditEvent):
            raise InvalidArgumentError(
                "append requires an AuditEvent",
                details={"field": "event", "reason": "invalid_type"},
            )
        if event.change_summary is not None:
            try:
                summary_text = json.dumps(event.change_summary, allow_nan=False)
            except ValueError as exc:
                raise ConfigurationError(
                    "audit event encoding failed",
                    details={"reason": "encoding_failed"},
                ) from exc
        else:
            summary_text = None
        conn = self._database.connect()
        try:
            # 写操作必须经 database.transaction（S1-02 冻结不变量）；异常时事务
            # 整体回滚，不留半写状态。
            with self._database.transaction(conn):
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
            # 事务已回滚；探测唯一主键冲突以稳定分类（追加式日志不做幂等重放）。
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

    # ------------------------------------------------------------ get

    def get(self, event_id: str) -> AuditEvent | None:
        cleaned = _require_event_id(event_id)
        conn = self._database.connect()
        try:
            row = conn.execute(
                f"{_SELECT_SQL} WHERE event_id = ?", (cleaned,)
            ).fetchone()
            if row is None:
                return None
            return self._decode(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ list

    def list(self, *, limit: int) -> list[AuditEvent]:
        cleaned_limit = _require_limit(limit)
        conn = self._database.connect()
        try:
            rows = conn.execute(
                f"{_SELECT_SQL} ORDER BY occurred_at DESC, event_id DESC LIMIT ?",
                (cleaned_limit,),
            ).fetchall()
            return [self._decode(row) for row in rows]
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ 解码

    def _decode(self, row) -> AuditEvent:
        """把存储行解码回 AuditEvent；任何不一致 fail-closed。"""
        try:
            for column in _COLUMNS:
                value = row[column]
                # 仓库只写规范（已 strip、无空白）值；带首尾空白即外部篡改，不归一化
                if isinstance(value, str) and value != value.strip():
                    raise ValueError("non-canonical stored token")
            occurred_at = decode_datetime(str(row["occurred_at"]))
            raw_summary = row["change_summary"]
            if raw_summary is not None:
                # 严格解码：重复键拒绝（不 last-key-wins）；非有限常量（Infinity/
                # -Infinity/NaN）拒绝；解码产物再经 DTO 校验（含非有限 1e999 形态）。
                change_summary = json.loads(
                    raw_summary,
                    object_pairs_hook=_reject_duplicate_json_keys,
                    parse_constant=_reject_json_nonfinite,
                )
            else:
                change_summary = None
            return AuditEvent(
                event_id=row["event_id"],
                actor=row["actor"],
                source=row["source"],
                request_id=row["request_id"],
                triggered_by=row["triggered_by"],
                action=row["action"],
                object_type=row["object_type"],
                object_id=row["object_id"],
                change_summary=change_summary,
                result=row["result"],
                reason=row["reason"],
                occurred_at=occurred_at,
            )
        except (ValueError, InvalidArgumentError) as exc:
            raise ConfigurationError(
                "stored audit event is corrupt",
                details={"reason": "corrupt_audit_row"},
            ) from exc
