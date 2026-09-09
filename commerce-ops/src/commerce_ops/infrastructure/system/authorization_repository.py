"""SQLite 写入授权 Repository（S7-05A）。

实现 ``application.system.write_authorization`` 的两个 Port：

- ``ActiveAuthorizationRepository.get_active``：migration 17 单行
  ``write_authorization``（id = 1）的确定读取；无行返回 ``None``（不存在活动
  授权 → 系统保持 MAINTENANCE_READ_ONLY，绝不自动可写）。损坏/篡改行
  fail-closed：binding canonical JSON 解析、身份/哈希/时间解码任何失败都抛
  ``ConfigurationError``（reason ``corrupt_authorization``）。
- ``AuthorizationCommitRepository.commit_authorization``：把 ``ActiveAuthorization``
  + ``SystemRuntimeState`` + ``AuditEvent`` 在**同一个 SQLiteDatabase.transaction**
  内原子写入：

  - ``write_authorization`` 单行 upsert（``INSERT ... ON CONFLICT(id)
    DO UPDATE``，保持唯一活动授权；授权历史由 ``audit_events`` 保留）；
  - ``system_state`` 单行 upsert；
  - ``audit_events`` 追加。
  任一步失败（重复 ``event_id``、缺表、任意 DB 错误）经事务整体回滚：旧状态/
  旧授权保持、无成功审计、绝无三方半写。重复 ``event_id`` 分类为
  ``ConflictError``（与既有审计/状态仓库一致）；其余存储层错误翻译为稳定
  ``CommerceOpsError``，公开输出不含路径、SQL、表名或值。

本类不做任何授权/门禁判定（那是 ``application.system.WriteAuthorizationService``
的职责）；只保证授权 + 状态 + 审计的原子持久。行只经本仓库写入（无 update/delete
入口），单行结构由 ``id = 1`` 主键 CHECK 在数据库层保证。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from commerce_ops.application.acceptance import Binding
from commerce_ops.application.acceptance.canonical import CanonicalJsonError, canonical_dumps, canonical_loads
from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
)
from commerce_ops.application.system import SystemRuntimeState
from commerce_ops.application.system.write_authorization import ActiveAuthorization
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.sqlite._time import decode_datetime, encode_datetime

from .write_gate_repository import _encode_change_summary


def _storage_error() -> ConfigurationError:
    # 消息不含路径/SQL/表名（fail-closed 且不泄漏底层细节）
    return ConfigurationError(
        "write authorization storage is not available",
        details={"reason": "storage_unavailable"},
    )


def _corrupt_error() -> ConfigurationError:
    return ConfigurationError(
        "stored write authorization is corrupt",
        details={"reason": "corrupt_authorization"},
    )


def _require_text(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise _corrupt_error()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise _corrupt_error()
    return value


def _require_hex64(value: object, *, field: str) -> str:
    text = _require_text(value, field=field)
    if len(text) != 64 or any(ch not in "0123456789abcdef" for ch in text):
        raise _corrupt_error()
    return text


def _decode_binding(raw: object) -> Binding:
    """binding_json → Binding；任何解析/形状失败 fail-closed。"""
    if not isinstance(raw, str):
        raise _corrupt_error()
    try:
        parsed = canonical_loads(raw)
    except CanonicalJsonError as exc:
        raise _corrupt_error() from exc
    if not isinstance(parsed, dict):
        raise _corrupt_error()
    try:
        return Binding.from_mapping(parsed)
    except Exception as exc:  # noqa: BLE001 —— 形状不符一律视为损坏
        raise _corrupt_error() from exc


class SQLiteWriteAuthorizationStore:
    """``ActiveAuthorizationRepository`` + ``AuthorizationCommitRepository`` 实现。"""

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise InvalidArgumentError(
                "write authorization store requires a SQLiteDatabase",
                details={"field": "database", "reason": "invalid_type"},
            )
        self._database = database

    # ------------------------------------------------------------ get_active

    def get_active(self) -> ActiveAuthorization | None:
        """返回唯一活动授权；无行返回 None（系统保持只读）；损坏行 fail-closed。"""
        conn = self._database.connect()
        try:
            row = conn.execute(
                "SELECT report_sha256, binding_json, bundle_dir,"
                " bundle_manifest_sha256, authorized_by, authorized_at, reason"
                " FROM write_authorization WHERE id = 1"
            ).fetchone()
            if row is None:
                return None
            return self._decode(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ commit_authorization

    def commit_authorization(
        self,
        state: SystemRuntimeState,
        authorization: ActiveAuthorization,
        event: AuditEvent,
    ) -> None:
        """在同一事务内原子写 授权记录 + system_state + 审计（失败整体回滚）。"""
        if not isinstance(state, SystemRuntimeState):
            raise InvalidArgumentError(
                "commit_authorization requires a SystemRuntimeState",
                details={"field": "state", "reason": "invalid_type"},
            )
        if not isinstance(authorization, ActiveAuthorization):
            raise InvalidArgumentError(
                "commit_authorization requires an ActiveAuthorization",
                details={"field": "authorization", "reason": "invalid_type"},
            )
        if not isinstance(event, AuditEvent):
            raise InvalidArgumentError(
                "commit_authorization requires an AuditEvent",
                details={"field": "event", "reason": "invalid_type"},
            )
        binding_json = canonical_dumps(authorization.binding.to_mapping()).decode("utf-8")
        summary_text = _encode_change_summary(event)
        conn = self._database.connect()
        try:
            # 写操作必须经 database.transaction（S1-02 冻结不变量）；异常时事务整体
            # 回滚：write_authorization / system_state / audit_events 全部回到事务前。
            with self._database.transaction(conn):
                conn.execute(
                    "INSERT INTO write_authorization (id, report_sha256, binding_json,"
                    " bundle_dir, bundle_manifest_sha256, authorized_by, authorized_at,"
                    " reason) VALUES (1, ?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(id) DO UPDATE SET report_sha256 = excluded.report_sha256,"
                    " binding_json = excluded.binding_json,"
                    " bundle_dir = excluded.bundle_dir,"
                    " bundle_manifest_sha256 = excluded.bundle_manifest_sha256,"
                    " authorized_by = excluded.authorized_by,"
                    " authorized_at = excluded.authorized_at,"
                    " reason = excluded.reason",
                    (
                        authorization.report_sha256,
                        binding_json,
                        authorization.bundle_dir,
                        authorization.bundle_manifest_sha256,
                        authorization.authorized_by,
                        encode_datetime(authorization.authorized_at),
                        authorization.reason,
                    ),
                )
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

    # ------------------------------------------------------------ 解码

    def _decode(self, row: Any) -> ActiveAuthorization:
        """把存储行解码回 ActiveAuthorization；任何不一致 fail-closed。"""
        try:
            report_sha256 = _require_hex64(row["report_sha256"], field="report_sha256")
            binding = _decode_binding(row["binding_json"])
            bundle_dir = _require_text(row["bundle_dir"], field="bundle_dir")
            manifest_sha256 = _require_hex64(
                row["bundle_manifest_sha256"], field="bundle_manifest_sha256"
            )
            authorized_by = _require_text(row["authorized_by"], field="authorized_by")
            raw_at = row["authorized_at"]
            if not isinstance(raw_at, str):
                raise _corrupt_error()
            authorized_at = decode_datetime(raw_at)
            reason = _require_text(row["reason"], field="reason")
            return ActiveAuthorization(
                report_sha256=report_sha256,
                binding=binding,
                bundle_dir=bundle_dir,
                bundle_manifest_sha256=manifest_sha256,
                authorized_by=authorized_by,
                authorized_at=authorized_at,
                reason=reason,
            )
        except (ValueError, InvalidArgumentError) as exc:
            raise _corrupt_error() from exc
