"""SQLiteChannelMediaUploadRepository 实现（S7-01g3，migration 16
``create-channel-media-uploads``）。

实现 ``application.channel.media_preparation``（S7-01g2 冻结）的
``ChannelMediaUploadRepository`` runtime Protocol，在 migration 16 单张 STRICT
``channel_media_uploads`` 表之上落地**账号级媒体上传记录的持久化**（claim →
锁外上传一次 → settle CAS → READY 缓存复用）：

- ``claim``：**IO 前原子 CAS**（单个 ``SQLiteDatabase.transaction``，BEGIN
  IMMEDIATE 内先读后写，并发写者串行化）。以 ``(channel_account_key, sha256)``
  UNIQUE 键判定：不存在 → 创建 PENDING（时间由注入 clock 产生，created_at ==
  updated_at）；已存在 PENDING/READY 且 ``media_id`` 完全相等 → 幂等返回现有行
  （不产生第二行，PENDING 重复 claim 与 READY 缓存复用同路径）；已存在但
  ``media_id`` 漂移 → ``ConflictError``（``claim_content_drift``）；已存在
  FAILED/UNKNOWN（可能已尝试/已发送）→ ``ConflictError``
  （``terminal_blocks_retry``，禁止自动重试，须显式人工对账后以新意图处理）。
  输入先经冻结 ``ChannelMediaUploadRecord`` 构造器清洗/校验（失败抛稳定
  ``InvalidArgumentError``，零数据库副作用）。
- ``settle``：**CAS 落终态**（同一 IMMEDIATE 事务内读行 → 冻结状态机
  ``mark_ready``/``mark_failed``/``mark_unknown`` 落终态 → 以 ``status =
  'pending'`` 为条件的 UPDATE）。目标形状先经冻结 DTO 构造器零副作用探针校验
  （READY 必须携带外部 picture id、FAILED 必须携带固定分类、UNKNOWN 不得携带
  结果），非法目标抛稳定 ``InvalidArgumentError``/``InvalidStateError``；记录缺失
  抛 ``NotFoundError``（``upload_record_not_found``）。已终态等内容重放由冻结
  ``mark_*`` 判定幂等 → **零写入**返回现有行；终态异内容/换状态 fail-closed
  （``ConflictError`` ``content_drift``/``terminal_immutable``）。UPDATE 行数为
  0 的防御路径在同一事务内重读，仅对完全相等终态幂等返回，其余稳定冲突。
- ``find_ready``：READY 缓存查询（``channel_account_key + sha256``）；无行或行非
  READY 一律返回 None。
- ``find_content``（S7-01k 新增，**只读**）：按同一 ``channel_account_key +
  sha256`` 键读取**任意状态**记录 —— 无行返回 None；有行则逐字段严格解码后原样
  返回（PENDING/READY/FAILED/UNKNOWN 不筛选）。不 claim、不 settle、不写库；
  ``find_ready`` 是该查询的 READY 特化（两者共用读路径与严格解码）。
- 状态/跨字段不变量由**数据库与 DTO 双重约束**：DB 层 CHECK + trigger
  （pending-only insert、无 DELETE、只允许一次 pending → 终态 settle）在绕过
  Repository 的写入面前 fail-closed；Repository 读回逐字段严格解码并经冻结 DTO
  构造器复核，损坏/篡改/未知枚举/坏时间一律 ``ConfigurationError``
  （``corrupt_stored_record``），不猜测、不回显值/SQL/路径。任何
  ``sqlite3.Error`` 都被转换为稳定 ``ConfigurationError``（``storage_failure``），
  不解析 SQLite 异常正文。
- 本模块不提供 update/delete/重试/重置 UNKNOWN 接口（自动重试禁止）；表不存
  媒体 bytes、路径、basename、凭证或渠道原始响应；本类只依赖标准库
  ``sqlite3``/``datetime`` 与已冻结 Application 合同，不读取环境变量、不读运行
  模式、不做授权、不发起任何渠道 IO。时间由显式注入 clock 产生（默认
  ``utc_now``），可注入确定性时钟。

``reason`` 约定：冻结层既有 reason（``invalid_sha256``/``ready_missing_external_id``/
``failed_without_kind``/``result_without_ready``/``content_drift``/
``terminal_immutable``/``illegal_transition`` 等）与 Port 契约测试引入的
``claim_content_drift``/``terminal_blocks_retry`` 原样沿用；本模块新增稳定 reason
仅 ``upload_id_already_exists``（upload_id 主键被另一内容行占用，纯调用方缺陷的
确定性分类，供 Codex 审核）。错误 details 只含固定 field/reason，不回显业务值。
"""

from __future__ import annotations

import sqlite3
import hashlib
import json
from collections.abc import Callable
from datetime import datetime, timezone

from commerce_ops.application.channel import (
    ChannelMediaUploadRecord,
    UploadFailureKind,
    UploadStatus,
    parse_upload_failure_kind,
    parse_upload_status,
)
from commerce_ops.application.channel.media_preparation import (
    ChannelMediaRetryClaim,
    ChannelMediaRetryEntry,
    media_retry_token,
)
from commerce_ops.application.contracts.dto import utc_now
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidStateError,
    NotFoundError,
)

from ._time import decode_datetime, encode_datetime
from .database import SQLiteDatabase

_UPLOADS_TABLE = "channel_media_uploads"

# settle 目标形状探针用的占位身份（只用于零副作用校验，永不落库/返回）。
_PLACEHOLDER_SHA256 = "0" * 64
_EPOCH = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


def _schema_not_initialized() -> ConfigurationError:
    return ConfigurationError(
        "database schema is not initialized; run migrate() first",
        details={"reason": "schema_not_initialized"},
    )


def _storage_error() -> ConfigurationError:
    return ConfigurationError(
        "channel media upload storage is not available",
        details={"reason": "storage_failure"},
    )


def _corrupt_record() -> ConfigurationError:
    return ConfigurationError(
        "a stored channel media upload record is corrupt",
        details={"reason": "corrupt_stored_record"},
    )


def _record_not_found() -> NotFoundError:
    return NotFoundError(
        "the channel media upload record does not exist",
        details={"field": "upload_id", "reason": "upload_record_not_found"},
    )


def _require_schema(conn: sqlite3.Connection) -> None:
    """写/读前确认数据库已完成迁移（避免向未迁移库泄漏 'no such table' 细节）。"""
    row = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        " AND name IN (?, ?)",
        (_UPLOADS_TABLE, "schema_migrations"),
    ).fetchone()
    if int(row[0]) != 2:
        raise _schema_not_initialized()


_UPLOAD_COLUMNS = (
    "upload_id, channel_account_key, media_id, sha256, status,"
    " created_at, updated_at, external_picture_id, failure_kind"
)
_ATTEMPT_COLUMNS = (
    "upload_id, channel_account_key, media_id, sha256, status,"
    " created_at, updated_at, external_picture_id, failure_kind"
)


def _decode_row(row: sqlite3.Row) -> ChannelMediaUploadRecord:
    """把存储行逐字段严格解码并经冻结 DTO 构造器复核；损坏/篡改 fail-closed。"""
    try:
        return ChannelMediaUploadRecord(
            upload_id=str(row["upload_id"]),
            channel_account_key=str(row["channel_account_key"]),
            media_id=str(row["media_id"]),
            sha256=str(row["sha256"]),
            status=parse_upload_status(row["status"]),
            created_at=decode_datetime(str(row["created_at"])),
            updated_at=decode_datetime(str(row["updated_at"])),
            external_picture_id=(
                None if row["external_picture_id"] is None else str(row["external_picture_id"])
            ),
            failure_kind=(
                None
                if row["failure_kind"] is None
                else parse_upload_failure_kind(row["failure_kind"])
            ),
        )
    except Exception as exc:  # noqa: BLE001 - 读侧解码失败一律按损坏行 fail-closed
        raise _corrupt_record() from exc


def _latest_row(conn: sqlite3.Connection, account: str, sha256: str) -> sqlite3.Row | None:
    return conn.execute(
        f"SELECT * FROM (SELECT {_UPLOAD_COLUMNS}, 1 AS attempt_no FROM {_UPLOADS_TABLE} "
        "WHERE channel_account_key = ? AND sha256 = ? UNION ALL "
        f"SELECT {_ATTEMPT_COLUMNS}, attempt_no FROM channel_media_upload_attempts "
        "WHERE channel_account_key = ? AND sha256 = ?) ORDER BY attempt_no DESC LIMIT 1",
        (account, sha256, account, sha256),
    ).fetchone()


def _decode_attempt_row(row: sqlite3.Row) -> ChannelMediaUploadRecord:
    return _decode_row(row)


def _validate_settle_target(
    status: UploadStatus,
    *,
    external_picture_id: str | None,
    failure_kind: UploadFailureKind | None,
) -> tuple[UploadStatus, str | None, UploadFailureKind | None]:
    """落终态目标的零副作用形状/清洗校验（复用冻结 DTO 构造器的跨字段规则）。

    返回清洗后的 (target, external_picture_id, failure_kind)，与冻结 ``mark_*``
    使用的值完全一致。非终态目标（PENDING）抛稳定 ``InvalidStateError``；形状
    非法/值类型非法抛稳定 ``InvalidArgumentError``（reason 与纯合同一致）。
    """
    if status is UploadStatus.PENDING:
        raise InvalidStateError(
            "settle requires a terminal upload status",
            details={"field": "status", "reason": "illegal_transition"},
        )
    # 探针 DTO 只用于校验目标形状与清洗结果 token，身份为占位值，绝不落库/返回。
    probe = ChannelMediaUploadRecord(
        upload_id="probe-upload",
        channel_account_key="probe-account",
        media_id="probe-media",
        sha256=_PLACEHOLDER_SHA256,
        status=status,
        created_at=_EPOCH,
        updated_at=_EPOCH,
        external_picture_id=external_picture_id,
        failure_kind=failure_kind,
    )
    return status, probe.external_picture_id, probe.failure_kind


def _mark_terminal(
    record: ChannelMediaUploadRecord,
    *,
    target: UploadStatus,
    external_picture_id: str | None,
    failure_kind: UploadFailureKind | None,
    at: datetime,
) -> ChannelMediaUploadRecord:
    """把既有记录经冻结状态机落终态；终态等内容幂等返回原实例，漂移 fail-closed。"""
    if target is UploadStatus.READY:
        return record.mark_ready(external_picture_id=external_picture_id, at=at)
    if target is UploadStatus.FAILED:
        return record.mark_failed(kind=failure_kind, at=at)
    return record.mark_unknown(at=at)


class SQLiteChannelMediaUploadRepository:
    """冻结 ``ChannelMediaUploadRepository`` Port 的 SQLite 实现（migration 16）。"""

    def __init__(
        self,
        database: SQLiteDatabase,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._clock = clock if clock is not None else utc_now

    # ------------------------------------------------------------ claim

    def claim(
        self,
        *,
        upload_id: str,
        channel_account_key: str,
        media_id: str,
        sha256: str,
    ) -> ChannelMediaUploadRecord:
        """IO 前原子 claim（BEGIN IMMEDIATE 内先读后写；并发重复 claim 单行）。"""
        at = self._clock()
        # 输入先经冻结 DTO 构造器清洗/校验（InvalidArgumentError；零数据库副作用）。
        pending = ChannelMediaUploadRecord(
            upload_id=upload_id,
            channel_account_key=channel_account_key,
            media_id=media_id,
            sha256=sha256,
            status=UploadStatus.PENDING,
            created_at=at,
            updated_at=at,
        )
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                row = _latest_row(conn, pending.channel_account_key, pending.sha256)
                if row is not None:
                    return self._claim_existing(_decode_row(row), pending)
                try:
                    conn.execute(
                        f"INSERT INTO {_UPLOADS_TABLE} (upload_id,"
                        " channel_account_key, media_id, sha256, status,"
                        " created_at, updated_at, external_picture_id,"
                        " failure_kind) VALUES (?, ?, ?, ?, 'pending', ?, ?,"
                        " NULL, NULL)",
                        (
                            pending.upload_id,
                            pending.channel_account_key,
                            pending.media_id,
                            pending.sha256,
                            encode_datetime(pending.created_at),
                            encode_datetime(pending.updated_at),
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    # 防御路径（IMMEDIATE 内不应触发）：PK 或 UNIQUE 冲突。先按
                    # 内容键重读——命中则按既有行语义处理；upload_id 被另一内容
                    # 行占用（纯调用方缺陷）→ 确定性稳定冲突，不解析 SQLite 正文。
                    existing = _latest_row(conn, pending.channel_account_key, pending.sha256)
                    if existing is not None:
                        return self._claim_existing(_decode_row(existing), pending)
                    raise ConflictError(
                        "the upload id is already used by another media upload",
                        details={"field": "upload_id", "reason": "upload_id_already_exists"},
                    ) from exc
                return pending
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _claim_existing(
        existing: ChannelMediaUploadRecord,
        pending: ChannelMediaUploadRecord,
    ) -> ChannelMediaUploadRecord:
        """已存在内容键行的 claim 语义（冻结 Port docstring，与契约测试假件一致）。"""
        if existing.media_id != pending.media_id:
            raise ConflictError(
                "claim content drift",
                details={"field": "media_id", "reason": "claim_content_drift"},
            )
        if existing.status is not UploadStatus.PENDING and existing.status is not UploadStatus.READY:
            # FAILED/UNKNOWN：可能已尝试/已发送，禁止自动重试。
            raise ConflictError(
                "automatic retry is forbidden after a failed or unknown upload",
                details={"field": "status", "reason": "terminal_blocks_retry"},
            )
        # PENDING（重复 claim 幂等）或 READY（缓存复用）：返回既有行，不产生第二行。
        return existing

    # ------------------------------------------------------------ settle

    def settle(
        self,
        *,
        upload_id: str,
        status: UploadStatus,
        external_picture_id: str | None = None,
        failure_kind: UploadFailureKind | None = None,
    ) -> ChannelMediaUploadRecord:
        """CAS 落终态：仅当行仍为 PENDING 时写入；终态等内容重放零写入幂等。"""
        target = parse_upload_status(status)
        target, external_picture_id, failure_kind = _validate_settle_target(
            target,
            external_picture_id=external_picture_id,
            failure_kind=failure_kind,
        )
        at = self._clock()
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                row = conn.execute(
                    f"SELECT {_ATTEMPT_COLUMNS} FROM channel_media_upload_attempts WHERE upload_id = ?",
                    (upload_id,),
                ).fetchone()
                table = "channel_media_upload_attempts"
                if row is None:
                    row = conn.execute(
                        f"SELECT {_UPLOAD_COLUMNS} FROM {_UPLOADS_TABLE} WHERE upload_id = ?",
                        (upload_id,),
                    ).fetchone()
                    table = _UPLOADS_TABLE
                if row is None:
                    raise _record_not_found()
                record = _decode_row(row)
                settled = _mark_terminal(
                    record,
                    target=target,
                    external_picture_id=external_picture_id,
                    failure_kind=failure_kind,
                    at=at,
                )
                if settled is record:
                    # 终态等内容重放：幂等零写入（不产生 UPDATE、不改写时间）。
                    return record
                cursor = conn.execute(
                    f"UPDATE {table} SET status = ?,"
                    " external_picture_id = ?, failure_kind = ?, updated_at = ?"
                    " WHERE upload_id = ? AND status = 'pending'",
                    (
                        settled.status.value,
                        settled.external_picture_id,
                        (
                            settled.failure_kind.value
                            if settled.failure_kind is not None
                            else None
                        ),
                        encode_datetime(settled.updated_at),
                        upload_id,
                    ),
                )
                if cursor.rowcount != 1:
                    # CAS 失败防御路径（IMMEDIATE 串行化下不应触发）：同事务内
                    # 重读，仅对完全相等终态幂等返回，其余 fail-closed。
                    fresh_row = conn.execute(
                        f"SELECT {_ATTEMPT_COLUMNS} FROM channel_media_upload_attempts WHERE upload_id = ?",
                        (upload_id,),
                    ).fetchone()
                    if fresh_row is None:
                        fresh_row = conn.execute(
                            f"SELECT {_UPLOAD_COLUMNS} FROM {_UPLOADS_TABLE} WHERE upload_id = ?",
                            (upload_id,),
                        ).fetchone()
                    if fresh_row is None:
                        raise _record_not_found()
                    fresh = _decode_row(fresh_row)
                    replay = _mark_terminal(
                        fresh,
                        target=target,
                        external_picture_id=external_picture_id,
                        failure_kind=failure_kind,
                        at=at,
                    )
                    if replay is fresh:
                        return fresh
                    raise ConflictError(
                        "the channel media upload record changed concurrently",
                        details={"reason": "content_drift"},
                    )
                return settled
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ find_ready

    def find_ready(
        self,
        *,
        channel_account_key: str,
        sha256: str,
    ) -> ChannelMediaUploadRecord | None:
        """READY 缓存查询（``channel_account_key + sha256``）；无/非 READY → None。"""
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = _latest_row(conn, channel_account_key, sha256)
            if row is None:
                return None
            record = _decode_row(row)
            if record.status is not UploadStatus.READY:
                return None
            return record
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ find_content

    def find_content(
        self,
        *,
        channel_account_key: str,
        sha256: str,
    ) -> ChannelMediaUploadRecord | None:
        """按内容键读取**任意状态**记录（S7-01k 只读；无行 → None）。

        与 ``find_ready`` 共用读路径与严格解码（损坏行同样 fail-closed），但对
        记录状态**不做筛选**（PENDING/READY/FAILED/UNKNOWN 原样返回）。纯只读：
        不 claim、不 settle、不写库。
        """
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = _latest_row(conn, channel_account_key, sha256)
            if row is None:
                return None
            return _decode_row(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def begin_retry(
        self, *, retry_intent_id: str, actor: str, idempotency_key: str,
        request_fingerprint: str, plan_id: str, source_revision_id: str,
        plan_updated_at: datetime, plan_fingerprint: str,
        expected_retry_token: str, expected_entries: tuple[ChannelMediaRetryEntry, ...],
        new_upload_ids: tuple[str, ...], write_guard: Callable[[sqlite3.Connection], None] | None = None,
    ) -> ChannelMediaRetryClaim:
        """Atomically append one attempt for every expected FAILED content key."""
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                existing = conn.execute(
                    "SELECT retry_intent_id, request_fingerprint FROM channel_media_retry_intents "
                    "WHERE actor = ? AND idempotency_key = ? AND plan_id = ?",
                    (actor, idempotency_key, plan_id),
                ).fetchone()
                if existing is not None:
                    if existing["request_fingerprint"] != request_fingerprint:
                        raise ConflictError(
                            "the idempotency key was already used for another retry request",
                            details={"field": "idempotency_key", "reason": "idempotency_conflict"},
                        )
                    rows = conn.execute(
                        f"SELECT {_ATTEMPT_COLUMNS} FROM channel_media_upload_attempts "
                        "WHERE retry_intent_id = ? ORDER BY attempt_no",
                        (existing["retry_intent_id"],),
                    ).fetchall()
                    return ChannelMediaRetryClaim(
                        replayed=True, records=tuple(_decode_attempt_row(row) for row in rows)
                    )

                # Decode and hash the full latest plan snapshot inside this same write lock.
                # Comparing only updated_at is insufficient when two edits share a timestamp.
                from .channel_repository import (
                    _PLAN_IDENTITY_SELECT, _PLAN_SNAPSHOT_SELECT, _decode_plan_snapshot,
                )
                identity = conn.execute(_PLAN_IDENTITY_SELECT + " WHERE plan_id=?", (plan_id,)).fetchone()
                latest_snapshot = conn.execute(
                    _PLAN_SNAPSHOT_SELECT + " WHERE plan_id=? ORDER BY snapshot_seq DESC LIMIT 1",
                    (plan_id,),
                ).fetchone()
                db_plan = (
                    _decode_plan_snapshot(conn, identity, latest_snapshot)
                    if identity is not None and latest_snapshot is not None else None
                )
                db_plan_fingerprint = None
                if db_plan is not None:
                    db_plan_fingerprint = hashlib.sha256(json.dumps(
                        db_plan.to_public(), sort_keys=True, separators=(",", ":"),
                        ensure_ascii=False,
                    ).encode("utf-8")).hexdigest()
                if (db_plan is None or db_plan_fingerprint != plan_fingerprint
                    or db_plan.source_revision_id != source_revision_id
                    or db_plan.updated_at != plan_updated_at
                    or db_plan.status.value != "draft" or db_plan.stale):
                    raise ConflictError(
                        "the plan changed before the media retry could be claimed",
                        details={"field": "plan", "reason": "plan_changed"},
                    )
                actual_entries: list[ChannelMediaRetryEntry] = []
                for entry in expected_entries:
                    row = _latest_row(conn, entry.channel_account_key, entry.sha256)
                    actual = _decode_row(row) if row is not None else None
                    if actual is not None and actual.media_id != entry.media_id:
                        raise ConflictError(
                            "the selected media content changed before retry",
                            details={"field": "media", "reason": "media_fingerprint_changed"},
                        )
                    actual_entries.append(ChannelMediaRetryEntry(
                        channel_account_key=entry.channel_account_key,
                        media_id=entry.media_id, sha256=entry.sha256, current=actual,
                    ))
                actual_snapshot = tuple(actual_entries)
                actual_token = media_retry_token(
                    plan_fingerprint=plan_fingerprint, entries=actual_snapshot
                )
                if actual_token != expected_retry_token:
                    raise ConflictError(
                        "the media attempt state changed before retry",
                        details={"field": "retry_token", "reason": "retry_token_changed"},
                    )
                failed = [entry for entry in actual_snapshot
                          if entry.current is not None and entry.current.status is UploadStatus.FAILED]
                if not failed or any(entry.current is not None and entry.current.status in
                                     (UploadStatus.PENDING, UploadStatus.UNKNOWN)
                                     for entry in actual_snapshot):
                    raise ConflictError(
                        "pending or unknown media attempts cannot be retried",
                        details={"field": "status", "reason": "retry_blocked_unknown_or_pending"},
                    )
                if len(new_upload_ids) != len(failed):
                    raise ConflictError(
                        "the retry attempt set does not match failed media",
                        details={"field": "attempts", "reason": "retry_attempt_set_changed"},
                    )
                if write_guard is not None:
                    write_guard(conn)
                previous_ids = [entry.current.upload_id for entry in failed if entry.current is not None]
                conn.execute(
                    "INSERT INTO channel_media_retry_intents (retry_intent_id, actor, idempotency_key, "
                    "request_fingerprint, plan_id, source_revision_id, plan_updated_at, plan_fingerprint, "
                    "expected_retry_token, previous_upload_ids_json, new_upload_ids_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (retry_intent_id, actor, idempotency_key, request_fingerprint, plan_id,
                     source_revision_id, encode_datetime(plan_updated_at), plan_fingerprint,
                     expected_retry_token, json.dumps(previous_ids), json.dumps(list(new_upload_ids)),
                     encode_datetime(self._clock())),
                )
                claimed: list[ChannelMediaUploadRecord] = []
                for entry, upload_id in zip(failed, new_upload_ids, strict=True):
                    parent = entry.current
                    assert parent is not None
                    if conn.execute(
                        f"SELECT 1 FROM {_UPLOADS_TABLE} WHERE upload_id=? UNION ALL "
                        "SELECT 1 FROM channel_media_upload_attempts WHERE upload_id=? LIMIT 1",
                        (upload_id, upload_id),
                    ).fetchone() is not None:
                        raise ConflictError(
                            "the upload id is already used by another media upload",
                            details={"field": "upload_id", "reason": "upload_id_already_exists"},
                        )
                    max_attempt = conn.execute(
                        "SELECT max(attempt_no) FROM (SELECT 1 AS attempt_no FROM channel_media_uploads "
                        "WHERE channel_account_key=? AND sha256=? UNION ALL SELECT attempt_no "
                        "FROM channel_media_upload_attempts WHERE channel_account_key=? AND sha256=?)",
                        (parent.channel_account_key, parent.sha256, parent.channel_account_key, parent.sha256),
                    ).fetchone()[0] or 1
                    at = self._clock()
                    pending = ChannelMediaUploadRecord(
                        upload_id=upload_id, channel_account_key=parent.channel_account_key,
                        media_id=parent.media_id, sha256=parent.sha256,
                        status=UploadStatus.PENDING, created_at=at, updated_at=at,
                    )
                    conn.execute(
                        "INSERT INTO channel_media_upload_attempts (upload_id, retry_intent_id, "
                        "previous_upload_id, channel_account_key, media_id, sha256, attempt_no, status, "
                        "created_at, updated_at, external_picture_id, failure_kind) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, NULL, NULL)",
                        (pending.upload_id, retry_intent_id, parent.upload_id,
                         pending.channel_account_key, pending.media_id, pending.sha256,
                         int(max_attempt) + 1, encode_datetime(at), encode_datetime(at)),
                    )
                    claimed.append(pending)
                return ChannelMediaRetryClaim(replayed=False, records=tuple(claimed))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def find_retry_replay(
        self, *, actor: str, idempotency_key: str, plan_id: str,
        request_fingerprint: str,
    ) -> ChannelMediaRetryClaim | None:
        """Idempotency lookup used before current state validation on a replay."""
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = conn.execute(
                "SELECT retry_intent_id, request_fingerprint FROM channel_media_retry_intents "
                "WHERE actor=? AND idempotency_key=? AND plan_id=?",
                (actor, idempotency_key, plan_id),
            ).fetchone()
            if row is None:
                return None
            if row["request_fingerprint"] != request_fingerprint:
                raise ConflictError(
                    "the idempotency key was already used for another retry request",
                    details={"field": "idempotency_key", "reason": "idempotency_conflict"},
                )
            records = conn.execute(
                f"SELECT {_ATTEMPT_COLUMNS} FROM channel_media_upload_attempts "
                "WHERE retry_intent_id=? ORDER BY attempt_no",
                (row["retry_intent_id"],),
            ).fetchall()
            return ChannelMediaRetryClaim(
                replayed=True, records=tuple(_decode_attempt_row(item) for item in records)
            )
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()
