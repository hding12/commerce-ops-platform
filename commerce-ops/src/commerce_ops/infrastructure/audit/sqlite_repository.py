"""SQLite 追加式审计 Repository（S1-05A）。

实现 ``application.audit.AuditEventRepository``：

- ``append``：独立事务 API，在 ``SQLiteDatabase.transaction``（BEGIN IMMEDIATE）
  内委托事务内原语 ``append_locked``；重复 ``event_id`` 一律 ``ConflictError``
  （追加式日志不做幂等重放）。
- ``append_locked``：显式事务内的追加原语（媒体提交器等复合写方复用）。要求
  连接当前处于显式事务；自身不 begin/commit/rollback/close、不读时钟或环境；
  与 ``append`` 共用同一严格 AuditEvent 类型校验、canonical JSON 编码、写前
  占用探测与稳定错误，独立事务与复合事务写入路径逐字节一致。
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
    InvalidStateError,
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

_INSERT_SQL = (
    "INSERT INTO audit_events (event_id, actor, source, request_id, triggered_by,"
    " action, object_type, object_id, change_summary, result, reason, occurred_at)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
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


def _require_event(value: object) -> AuditEvent:
    """严格类型校验：append 与 append_locked 共用同一输入门。"""
    if not isinstance(value, AuditEvent):
        raise InvalidArgumentError(
            "append requires an AuditEvent",
            details={"field": "event", "reason": "invalid_type"},
        )
    return value


def _encode_summary(event: AuditEvent) -> str | None:
    """canonical JSON 编码（append / append_locked 唯一编码路径，绝不漂移）。

    敏感键防御与 JSON 安全校验发生在 ``AuditEvent`` 构造期；此处只做确定性序列化，
    失败映射为既有 ``ConfigurationError``（reason ``encoding_failed``）。
    """
    if event.change_summary is None:
        return None
    try:
        return json.dumps(event.change_summary, allow_nan=False)
    except ValueError as exc:
        raise ConfigurationError(
            "audit event encoding failed",
            details={"reason": "encoding_failed"},
        ) from exc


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
        """独立事务 API：把事件追加到审计日志（既有公开语义保持不变）。

        先做与 ``append_locked`` 完全相同的严格 AuditEvent 类型校验，再打开独立
        连接并在单个 ``SQLiteDatabase.transaction``（BEGIN IMMEDIATE）内委托
        ``append_locked`` 完成「写前占用探测 → INSERT」；异常整体回滚。重复
        ``event_id`` 抛 ``ConflictError``（``duplicate_event_id``）；存储层错误
        映射为既有 ``ConfigurationError``（``storage_unavailable``）。
        """
        _require_event(event)
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                self.append_locked(conn, event)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def append_locked(self, conn: sqlite3.Connection, event: AuditEvent) -> None:
        """显式事务内的追加原语：调用方必须已持有 BEGIN IMMEDIATE 事务。

        供媒体提交器等需要在同一事务内与其他写操作一起原子提交的复合写方复用；
        与 ``append`` 共用同一严格 AuditEvent 类型校验、canonical JSON 编码与稳定
        错误（单一编码路径，独立事务与复合事务写入逐字节一致）。方法自身不
        begin/commit/rollback/close 连接、不读时钟或环境：

        - ``conn`` 非 ``sqlite3.Connection`` → ``InvalidArgumentError``；
          ``conn`` 当前不在显式事务 → ``InvalidStateError``（
          ``no_active_transaction``）。
        - 写前按 ``event_id`` 做确定性占用探测：已存在即抛稳定 ``ConflictError``
          （``duplicate_event_id``），不把重复当幂等重放、不解析 SQLite 错误正文；
          BEGIN IMMEDIATE 写锁已串行化并发写入方，探测与 INSERT 之间无竞争窗口。
        - 其余存储层故障（含缺表/锁超时）脱敏为既有 ``ConfigurationError``
          （``storage_unavailable``），不泄漏路径/SQL/表名。
        - 失败时由调用方持有的事务整体回滚（原语自身不回滚、不提交、不关闭连接）。
        """
        if not isinstance(conn, sqlite3.Connection):
            raise InvalidArgumentError(
                "append_locked requires a live database connection",
                details={"field": "conn", "reason": "invalid_type"},
            )
        if not conn.in_transaction:
            raise InvalidStateError(
                "append_locked requires an explicit transaction on the connection",
                details={"reason": "no_active_transaction"},
            )
        event = _require_event(event)
        summary_text = _encode_summary(event)
        try:
            exists = conn.execute(
                "SELECT 1 FROM audit_events WHERE event_id = ?", (event.event_id,)
            ).fetchone()
            if exists is not None:
                raise ConflictError(
                    "audit event already exists",
                    details={"reason": "duplicate_event_id"},
                )
            conn.execute(
                _INSERT_SQL,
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
        except sqlite3.Error as exc:
            raise _storage_error() from exc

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
