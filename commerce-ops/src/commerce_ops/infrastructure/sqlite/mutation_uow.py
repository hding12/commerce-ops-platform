"""SQLite Mutation Unit-of-Work 实现（S1-04C2C）。

单一 SQLite 类 ``SQLiteMutationUnitOfWork`` 同时满足 S1-04C2A 冻结的两个
runtime_checkable Port：

- ``MutationIntentRepository``（``application/mutation/storage.py``）：只读
  ``get(mutation_id)`` —— immutable ``MutationIntent`` 不允许脱离 UoW 单独创建/
  更新/删除（migration 3 的 immutable trigger + 本类不公开写方法双重保证）。
- ``MutationUnitOfWork``：``create_pending(intent, journal, artifact)`` 与
  ``finalize_success(metadata, audit_event, completed_at)`` —— 两个写边界各自
  定义在**同一个 ``SQLiteDatabase.transaction``** 内，任一步失败整体回滚。

本类只消费 Files Port ``plan(snapshot)`` 的 ``StagedRevisionArtifact``（只核对并
持久化，**不复制** payload 派生算法）；不读取时钟（``completed_at`` 由调用方显式
提供 timezone-aware datetime）；不解析 SQLite 错误文本做冲突分类（全部用存在性
探测 + 既有稳定错误类型）；损坏/篡改行 fail-closed（``ConfigurationError``，
reason ``corrupt_stored_record`` / ``missing_intent``），公开错误不泄漏 SQL、
路径或动态输入值。

原子性语义：

- ``create_pending``：同一事务内 INSERT pending ``mutation_journal`` 行 + INSERT
  immutable ``mutation_intents`` 行；journal 的 ``payload_ref`` 来自 artifact，
  intent 的 ExecutionContext / revision 标量来自 intent —— 任一侧失败整体回滚，
  不留下单侧记录（恢复不变量：intent + pending journal 完整成对）。
- ``finalize_success``：同一事务内先读并校验 pending journal + intent（缺失 /
  非 pending / 关联损坏 fail-closed），核对 metadata 与 intent/journal 的
  mutation/product/revision/序号/父链/哈希/actor/reason/restore/created_at 全部
  一致、audit 与 ``build_completion_audit_event(intent, journal)`` 完全一致，再
  INSERT Revision metadata → INSERT completion Audit → 原子 UPDATE journal
  pending→completed；任一步失败整体回滚（旧 pending / 无 metadata / 无 audit）。

确定性 capabilities 编码：按 ``capability.value`` 升序、无多余空白的 JSON array
（``json.dumps(..., separators=(",", ":"))``）；``get`` 对存储文本做严格解码 ——
非 JSON array、非字符串元素、未知能力、重复项、乱序、任何非规范空白/转义形态、
非规范（带首尾空白）文本字段、关联 journal 行缺失或共享字段不一致一律 fail-closed。

本模块只依赖标准库 ``sqlite3`` / ``json`` 与既有 Application DTO / Protocol
（``application.contracts`` / ``application.audit`` / ``application.mutation``），
不改动任何 migration、SQLiteDatabase、既有 Repository 或 Application 合同。
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime

from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    MutationJournalRecord,
    MutationStatus,
    RevisionMetadata,
    Source,
    StagedRevisionArtifact,
)
from commerce_ops.application.contracts.dto import ensure_aware_datetime
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    ConfigurationError,
    ErrorCode,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.contracts.capabilities import parse_capabilities
from commerce_ops.application.mutation.audit import build_completion_audit_event
from commerce_ops.application.mutation.contracts import MutationIntent

from ._time import decode_datetime, encode_datetime
from .database import SQLiteDatabase

_INTENT_COLUMNS = (
    "mutation_id",
    "operation",
    "actor",
    "source",
    "capabilities_json",
    "request_id",
    "idempotency_key",
    "triggered_by",
    "product_key",
    "revision_id",
    "revision_number",
    "parent_revision_id",
    "product_sha256",
    "media_manifest_sha256",
    "change_reason",
    "restored_from_revision_id",
)

_JOURNAL_COLUMNS = (
    "mutation_id",
    "operation",
    "status",
    "idempotency_key",
    "payload_ref",
    "created_at",
    "updated_at",
    "completed_at",
    "needs_review_reason",
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _storage_error() -> CommerceOpsError:
    return CommerceOpsError(
        "storage operation failed",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": "storage_failure"},
    )


def _corrupt_record() -> ConfigurationError:
    return ConfigurationError(
        "a stored record is corrupt",
        details={"reason": "corrupt_stored_record"},
    )


def _missing_intent() -> ConfigurationError:
    return ConfigurationError(
        "the pending journal has no matching immutable intent",
        details={"reason": "missing_intent"},
    )


def _require_schema(conn: sqlite3.Connection, tables: tuple[str, ...]) -> None:
    """写/读前确认数据库已完成迁移（避免向未迁移库泄漏 'no such table' 细节）。"""
    placeholders = ", ".join("?" for _ in (*tables, "schema_migrations"))
    row = conn.execute(
        f"SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        f" AND name IN ({placeholders})",
        (*tables, "schema_migrations"),
    ).fetchone()
    if int(row[0]) != len(tables) + 1:
        raise CommerceOpsError(
            "database schema is not initialized; run migrate() first",
            code=ErrorCode.CONFIGURATION,
            details={"reason": "schema_not_initialized"},
        )


def _require_token(value: object, *, field: str) -> str:
    """公开查询标识必须为非空字符串（按 Protocol 接受），空/None 抛稳定错误。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a non-empty string",
            details={"field": field, "reason": "invalid_type"},
        )
    stripped = value.strip()
    if not stripped:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    return stripped


# ------------------------------------------------------------ capabilities JSON


def _encode_capabilities(capabilities: frozenset[Capability]) -> str:
    """确定性编码：按 capability.value 升序、无多余空白的 JSON array。"""
    ordered = sorted(capabilities, key=lambda capability: capability.value)
    return json.dumps([capability.value for capability in ordered], separators=(",", ":"))


def _reject_json_constant(constant: str) -> object:
    """``json.loads(parse_constant=...)``：非有限常量（NaN/Infinity/-Infinity）拒绝。"""
    raise ValueError("non-finite json constant in stored capabilities")


def _decode_capabilities(text: object) -> frozenset[Capability]:
    """严格解码存储的 capabilities_json；任何非规范形态抛 ValueError（调用方转
    fail-closed 的 ConfigurationError）。

    一次 ``json.dumps`` 再编码比较同时覆盖：JSON 形状（必须是 array）、元素类型
    （字符串）、未知能力、重复项、乱序与任何非规范空白/转义形态；空数组合法
    （显式「无任何能力」语义）。
    """
    if not isinstance(text, str) or not text or text != text.strip():
        raise ValueError("non-canonical stored capabilities text")
    try:
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError("invalid stored capabilities json") from exc
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        raise ValueError("stored capabilities must be a json array of strings")
    try:
        capabilities = parse_capabilities(parsed)
    except InvalidArgumentError as exc:
        raise ValueError("unknown capability in stored capabilities") from exc
    if len(capabilities) != len(parsed):
        raise ValueError("duplicate capability in stored capabilities")
    if _encode_capabilities(capabilities) != text:
        raise ValueError("non-canonical stored capabilities encoding")
    return capabilities


# ------------------------------------------------------------ 行 <-> DTO


def _require_canonical_text(value: object) -> None:
    """非 NULL 文本列必须与其 strip 形态一致（存储规范值；带首尾空白即篡改）。"""
    if isinstance(value, str) and value != value.strip():
        raise ValueError("non-canonical stored text")


def _parse_journal_row(row: sqlite3.Row) -> MutationJournalRecord:
    """把 mutation_journal 行解析为 DTO；内容损坏时抛 ConfigurationError。"""
    try:
        for column in _JOURNAL_COLUMNS:
            _require_canonical_text(row[column])
        return MutationJournalRecord(
            mutation_id=str(row["mutation_id"]),
            operation=str(row["operation"]),
            status=MutationStatus(str(row["status"])),
            idempotency_key=row["idempotency_key"],
            payload_ref=row["payload_ref"],
            created_at=decode_datetime(str(row["created_at"])),
            updated_at=decode_datetime(str(row["updated_at"])),
            completed_at=(
                decode_datetime(str(row["completed_at"])) if row["completed_at"] is not None else None
            ),
            needs_review_reason=row["needs_review_reason"],
        )
    except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc


def _parse_intent_row(row: sqlite3.Row) -> MutationIntent:
    """把 mutation_intents 行解码回 immutable MutationIntent；损坏 fail-closed。

    解码前先做规范性与类型前置检查（首尾空白、sha256 小写形态、revision_number
    整数），避免 DTO 构造器把篡改值静默归一化；capabilities_json 严格解码。
    """
    try:
        for column in _INTENT_COLUMNS:
            _require_canonical_text(row[column])
        for sha_column in ("product_sha256", "media_manifest_sha256"):
            if _SHA256_RE.fullmatch(str(row[sha_column])) is None:
                raise ValueError("non-canonical stored sha256")
        revision_number = row["revision_number"]
        if isinstance(revision_number, bool) or not isinstance(revision_number, int):
            raise ValueError("non-canonical stored revision_number")
        capabilities = _decode_capabilities(row["capabilities_json"])
        source = Source(str(row["source"]))
        context = ExecutionContext(
            actor=str(row["actor"]),
            source=source,
            capabilities=capabilities,
            request_id=row["request_id"],
            idempotency_key=row["idempotency_key"],
            triggered_by=row["triggered_by"],
        )
        return MutationIntent(
            mutation_id=str(row["mutation_id"]),
            operation=str(row["operation"]),
            context=context,
            product_key=str(row["product_key"]),
            revision_id=str(row["revision_id"]),
            revision_number=revision_number,
            parent_revision_id=row["parent_revision_id"],
            product_sha256=str(row["product_sha256"]),
            media_manifest_sha256=str(row["media_manifest_sha256"]),
            change_reason=row["change_reason"],
            restored_from_revision_id=row["restored_from_revision_id"],
        )
    except (TypeError, ValueError, InvalidArgumentError) as exc:
        raise _corrupt_record() from exc


class SQLiteMutationUnitOfWork:
    """``MutationIntentRepository`` + ``MutationUnitOfWork`` 的单一 SQLite 实现。

    前置条件：数据库已通过 ``SQLiteDatabase.migrate()`` 初始化到版本 3（未迁移时
    所有公开方法 fail-closed 抛 configuration 错误，不泄漏底层 'no such table'
    细节）。每个公开方法独占一个新连接，写操作经 ``SQLiteDatabase.transaction``。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    # ------------------------------------------------------------ create_pending

    def create_pending(
        self,
        intent: MutationIntent,
        journal: MutationJournalRecord,
        artifact: StagedRevisionArtifact,
    ) -> MutationJournalRecord:
        """原子持久化 intent + pending journal（同一事务），返回存储结果。

        调用前提与冲突语义见 ``MutationUnitOfWork.create_pending`` docstring；
        错误类型全部为既有稳定错误类型，不回显输入值。
        """
        if not isinstance(intent, MutationIntent):
            raise InvalidArgumentError(
                "intent must be a validated MutationIntent",
                details={"field": "intent", "reason": "invalid_type"},
            )
        if not isinstance(journal, MutationJournalRecord):
            raise InvalidArgumentError(
                "journal must be a MutationJournalRecord",
                details={"field": "journal", "reason": "invalid_type"},
            )
        if not isinstance(artifact, StagedRevisionArtifact):
            raise InvalidArgumentError(
                "artifact must be a StagedRevisionArtifact from the files port plan()",
                details={"field": "artifact", "reason": "invalid_type"},
            )
        if journal.status is not MutationStatus.PENDING:
            raise InvalidStateError(
                "only pending journal records can be persisted",
                details={"field": "status", "reason": "must_be_pending"},
            )
        if journal.payload_ref is None:
            raise InvalidArgumentError(
                "a pending journal requires the planned payload_ref",
                details={"field": "payload_ref", "reason": "missing"},
            )
        if journal.payload_ref != artifact.payload_ref:
            raise InvalidArgumentError(
                "journal payload_ref must equal the artifact payload_ref",
                details={"field": "payload_ref", "reason": "mismatch"},
            )
        self._require_intent_matches_artifact(intent, artifact)
        self._require_journal_matches_intent(intent, journal)

        conn = self._database.connect()
        try:
            _require_schema(conn, ("mutation_journal", "mutation_intents"))
            with self._database.transaction(conn):
                self._insert_journal(conn, journal)
                self._insert_intent(conn, intent)
            return self._read_journal(conn, journal.mutation_id)
        except sqlite3.IntegrityError as exc:
            raise self._classify_create_conflict(conn, journal) from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _require_intent_matches_artifact(
        intent: MutationIntent, artifact: StagedRevisionArtifact
    ) -> None:
        """artifact 的 product/revision 身份与两份内容哈希必须与 intent 相同。"""
        pairs = (
            ("product_key", intent.product_key, artifact.product_key),
            ("revision_id", intent.revision_id, artifact.revision_id),
            ("product_sha256", intent.product_sha256, artifact.product_sha256),
            ("media_manifest_sha256", intent.media_manifest_sha256, artifact.media_manifest_sha256),
        )
        for field, expected, actual in pairs:
            if expected != actual:
                raise InvalidArgumentError(
                    f"artifact {field} must match the intent",
                    details={"field": field, "reason": "mismatch"},
                )

    @staticmethod
    def _require_journal_matches_intent(
        intent: MutationIntent, journal: MutationJournalRecord
    ) -> None:
        """journal 与 intent 的 mutation_id / operation / idempotency_key 必须一致。"""
        pairs = (
            ("mutation_id", intent.mutation_id, journal.mutation_id),
            ("operation", intent.operation, journal.operation),
            ("idempotency_key", intent.context.idempotency_key, journal.idempotency_key),
        )
        for field, expected, actual in pairs:
            if expected != actual:
                raise InvalidArgumentError(
                    f"journal {field} must match the intent",
                    details={"field": field, "reason": "mismatch"},
                )

    def _insert_journal(self, conn: sqlite3.Connection, journal: MutationJournalRecord) -> None:
        conn.execute(
            "INSERT INTO mutation_journal (mutation_id, operation, status, idempotency_key,"
            " payload_ref, created_at, updated_at, completed_at, needs_review_reason)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                journal.mutation_id,
                journal.operation,
                journal.status.value,
                journal.idempotency_key,
                journal.payload_ref,
                encode_datetime(journal.created_at),
                encode_datetime(journal.updated_at),
                None,
                None,
            ),
        )

    def _insert_intent(self, conn: sqlite3.Connection, intent: MutationIntent) -> None:
        context = intent.context
        conn.execute(
            "INSERT INTO mutation_intents (mutation_id, operation, actor, source,"
            " capabilities_json, request_id, idempotency_key, triggered_by, product_key,"
            " revision_id, revision_number, parent_revision_id, product_sha256,"
            " media_manifest_sha256, change_reason, restored_from_revision_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                intent.mutation_id,
                intent.operation,
                context.actor,
                context.source.value,
                _encode_capabilities(context.capabilities),
                context.request_id,
                context.idempotency_key,
                context.triggered_by,
                intent.product_key,
                intent.revision_id,
                intent.revision_number,
                intent.parent_revision_id,
                intent.product_sha256,
                intent.media_manifest_sha256,
                intent.change_reason,
                intent.restored_from_revision_id,
            ),
        )

    def _classify_create_conflict(
        self, conn: sqlite3.Connection, journal: MutationJournalRecord
    ) -> CommerceOpsError:
        """事务已回滚后按存在性探测稳定分类（不解析 SQLite 错误文本）。"""
        if self._column_exists(conn, "mutation_journal", "mutation_id", journal.mutation_id):
            return ConflictError(
                "a mutation journal record with this mutation id already exists",
                details={"reason": "duplicate_mutation_id"},
            )
        if self._column_exists(conn, "mutation_intents", "mutation_id", journal.mutation_id):
            return ConflictError(
                "an immutable intent with this mutation id already exists",
                details={"reason": "duplicate_mutation_id"},
            )
        if journal.idempotency_key is not None and self._column_exists(
            conn, "mutation_journal", "idempotency_key", journal.idempotency_key
        ):
            return IdempotencyConflictError(
                "the idempotency key is already used by another journal record",
                details={"reason": "duplicate_idempotency_key"},
            )
        return ConflictError(
            "journal write conflicted with existing storage state",
            details={"reason": "storage_conflict"},
        )

    # ------------------------------------------------------------ finalize_success

    def finalize_success(
        self,
        metadata: RevisionMetadata,
        audit_event: AuditEvent,
        completed_at: datetime,
    ) -> MutationJournalRecord:
        """原子完成一次 Mutation（同一事务），返回 completed journal 记录。

        在同一事务内先读并校验 pending journal + intent，核对 metadata 与
        intent/journal 完全一致、audit 与 ``build_completion_audit_event`` 确定性
        重建完全一致，再写 Revision metadata + completion Audit + journal
        pending→completed；任一步失败整体回滚。调用前提与冲突语义见
        ``MutationUnitOfWork.finalize_success`` docstring。
        """
        if not isinstance(metadata, RevisionMetadata):
            raise InvalidArgumentError(
                "metadata must be a validated RevisionMetadata",
                details={"field": "metadata", "reason": "invalid_type"},
            )
        if not isinstance(audit_event, AuditEvent):
            raise InvalidArgumentError(
                "audit_event must be a validated AuditEvent",
                details={"field": "audit_event", "reason": "invalid_type"},
            )
        if not isinstance(completed_at, datetime):
            raise InvalidArgumentError(
                "completed_at must be a timezone-aware datetime",
                details={"field": "completed_at", "reason": "invalid_type"},
            )
        if completed_at.tzinfo is None or completed_at.utcoffset() is None:
            raise InvalidArgumentError(
                "completed_at must be timezone-aware",
                details={"field": "completed_at", "reason": "naive_datetime"},
            )
        completed_at = ensure_aware_datetime(completed_at, field="completed_at")

        conn = self._database.connect()
        try:
            _require_schema(
                conn,
                ("mutation_journal", "mutation_intents", "product_revisions", "audit_events"),
            )
            with self._database.transaction(conn):
                journal_row = conn.execute(
                    "SELECT * FROM mutation_journal WHERE mutation_id = ?",
                    (metadata.mutation_id,),
                ).fetchone()
                if journal_row is None:
                    raise NotFoundError(
                        "mutation journal record not found",
                        details={"reason": "missing_record"},
                    )
                pending = _parse_journal_row(journal_row)
                if pending.status is not MutationStatus.PENDING:
                    raise InvalidStateError(
                        "only pending journal records can be finalized",
                        details={"field": "status", "reason": "not_pending"},
                    )
                intent = self._read_intent_locked(conn, pending)
                self._require_metadata_matches_pending(metadata, intent, pending)
                self._require_completion_audit(audit_event, intent, pending)
                completed = pending.mark_completed(completed_at=completed_at)
                self._insert_metadata(conn, metadata)
                self._insert_audit(conn, audit_event)
                cursor = conn.execute(
                    "UPDATE mutation_journal SET status = 'completed', updated_at = ?,"
                    " completed_at = ? WHERE mutation_id = ? AND status = 'pending'",
                    (
                        encode_datetime(completed.updated_at),
                        encode_datetime(completed.completed_at),
                        pending.mutation_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise InvalidStateError(
                        "mutation journal record was changed concurrently",
                        details={"reason": "concurrent_transition"},
                    )
            return self._read_journal(conn, metadata.mutation_id)
        except sqlite3.IntegrityError as exc:
            raise self._classify_finalize_conflict(
                conn, metadata, audit_event
            ) from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _read_intent_locked(self, conn: sqlite3.Connection, journal: MutationJournalRecord) -> MutationIntent:
        """事务内读取并校验与 pending journal 成对的 immutable intent。

        intent 缺失（只读侧损坏 / 绕过 FK 移除）或与 journal 的共享字段
        （operation / idempotency_key）不一致一律 fail-closed —— 恢复重建
        RevisionMetadata / Audit 的确定性来源缺失或冲突时不得继续写正式数据。
        """
        row = conn.execute(
            "SELECT * FROM mutation_intents WHERE mutation_id = ?", (journal.mutation_id,)
        ).fetchone()
        if row is None:
            raise _missing_intent()
        intent = _parse_intent_row(row)
        if intent.operation != journal.operation or (
            intent.context.idempotency_key != journal.idempotency_key
        ):
            raise _corrupt_record()
        return intent

    @staticmethod
    def _require_metadata_matches_pending(
        metadata: RevisionMetadata, intent: MutationIntent, journal: MutationJournalRecord
    ) -> None:
        """metadata 必须与 intent/journal 的身份、序号、父链、哈希、actor、reason、
        restore 与 created_at（== journal.created_at 恢复时间锚）全部一致。"""
        pairs = (
            ("mutation_id", intent.mutation_id),
            ("product_key", intent.product_key),
            ("revision_id", intent.revision_id),
            ("revision_number", intent.revision_number),
            ("parent_revision_id", intent.parent_revision_id),
            ("product_sha256", intent.product_sha256),
            ("media_manifest_sha256", intent.media_manifest_sha256),
            ("changed_by", intent.context.actor),
            ("change_reason", intent.change_reason),
            ("restored_from_revision_id", intent.restored_from_revision_id),
        )
        for field, expected in pairs:
            if getattr(metadata, field) != expected:
                raise InvalidArgumentError(
                    f"metadata {field} must match the immutable intent",
                    details={"field": field, "reason": "mismatch"},
                )
        if metadata.created_at != journal.created_at:
            raise InvalidArgumentError(
                "metadata created_at must equal the journal created_at",
                details={"field": "created_at", "reason": "mismatch"},
            )

    @staticmethod
    def _require_completion_audit(
        audit_event: AuditEvent, intent: MutationIntent, journal: MutationJournalRecord
    ) -> None:
        """audit 必须是该 mutation 的 success 完成事件：与确定性重建逐字段一致。"""
        expected = build_completion_audit_event(intent, journal)
        if audit_event != expected:
            raise InvalidArgumentError(
                "audit_event must equal the deterministic completion event",
                details={"field": "audit_event", "reason": "not_completion_event"},
            )

    def _insert_metadata(self, conn: sqlite3.Connection, metadata: RevisionMetadata) -> None:
        conn.execute(
            "INSERT INTO product_revisions (revision_id, product_key, revision_number,"
            " parent_revision_id, product_sha256, media_manifest_sha256, mutation_id,"
            " changed_by, change_reason, restored_from_revision_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                metadata.revision_id,
                metadata.product_key,
                metadata.revision_number,
                metadata.parent_revision_id,
                metadata.product_sha256,
                metadata.media_manifest_sha256,
                metadata.mutation_id,
                metadata.changed_by,
                metadata.change_reason,
                metadata.restored_from_revision_id,
                encode_datetime(metadata.created_at),
            ),
        )

    def _insert_audit(self, conn: sqlite3.Connection, audit_event: AuditEvent) -> None:
        summary = audit_event.change_summary
        if summary is not None:
            try:
                summary_text = json.dumps(summary, allow_nan=False)
            except ValueError as exc:
                raise CommerceOpsError(
                    "audit event encoding failed",
                    code=ErrorCode.INTERNAL_ERROR,
                    details={"reason": "encoding_failed"},
                ) from exc
        else:
            summary_text = None
        conn.execute(
            "INSERT INTO audit_events (event_id, actor, source, request_id,"
            " triggered_by, action, object_type, object_id, change_summary, result,"
            " reason, occurred_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                audit_event.event_id,
                audit_event.actor,
                audit_event.source.value,
                audit_event.request_id,
                audit_event.triggered_by,
                audit_event.action,
                audit_event.object_type,
                audit_event.object_id,
                summary_text,
                audit_event.result.value,
                audit_event.reason,
                encode_datetime(audit_event.occurred_at),
            ),
        )

    def _classify_finalize_conflict(
        self,
        conn: sqlite3.Connection,
        metadata: RevisionMetadata,
        audit_event: AuditEvent,
    ) -> CommerceOpsError:
        """事务已回滚后按存在性探测稳定分类（不解析 SQLite 错误文本）。

        探测顺序固定（确定性）：revision_id 重复 → 商品内序号重复 → 完成审计
        event_id 重复 → mutation 缺失 → 父修订/回滚源引用缺失 → 兜底冲突。
        """
        if self._column_exists(conn, "product_revisions", "revision_id", metadata.revision_id):
            return ConflictError(
                "a revision with this revision id already exists",
                details={"reason": "duplicate_revision_id"},
            )
        if self._revision_number_exists(conn, metadata.product_key, metadata.revision_number):
            return ConflictError(
                "a revision with this number already exists for the product",
                details={"reason": "duplicate_revision_number"},
            )
        if self._column_exists(conn, "audit_events", "event_id", audit_event.event_id):
            return ConflictError(
                "audit event already exists",
                details={"reason": "duplicate_event_id"},
            )
        if not self._column_exists(
            conn, "mutation_journal", "mutation_id", metadata.mutation_id
        ):
            return ConflictError(
                "the mutation that produced this revision does not exist",
                details={"reason": "missing_mutation"},
            )
        return ConflictError(
            "revision references another revision that does not exist",
            details={"reason": "invalid_revision_reference"},
        )

    # ------------------------------------------------------------ get

    def get(self, mutation_id: str) -> MutationIntent | None:
        """按 mutation_id 精确读取 immutable intent；不存在返回 None。

        损坏/篡改行或关联行不一致 fail-closed（ConfigurationError），不静默跳过、
        不猜测、不归一化；不依赖 journal 状态（终态后 intent 仍可稳定读取）。
        """
        mutation_id = _require_token(mutation_id, field="mutation_id")
        conn = self._database.connect()
        try:
            _require_schema(conn, ("mutation_journal", "mutation_intents"))
            row = conn.execute(
                "SELECT * FROM mutation_intents WHERE mutation_id = ?", (mutation_id,)
            ).fetchone()
            if row is None:
                return None
            intent = _parse_intent_row(row)
            journal_row = conn.execute(
                "SELECT * FROM mutation_journal WHERE mutation_id = ?", (mutation_id,)
            ).fetchone()
            if journal_row is None:
                raise _corrupt_record()
            journal = _parse_journal_row(journal_row)
            if intent.operation != journal.operation or (
                intent.context.idempotency_key != journal.idempotency_key
            ):
                raise _corrupt_record()
            return intent
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------ helpers

    def _read_journal(self, conn: sqlite3.Connection, mutation_id: str) -> MutationJournalRecord:
        row = conn.execute(
            "SELECT * FROM mutation_journal WHERE mutation_id = ?", (mutation_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(
                "mutation journal record not found",
                details={"reason": "missing_record"},
            )
        return _parse_journal_row(row)

    @staticmethod
    def _column_exists(
        conn: sqlite3.Connection, table: str, column: str, value: str
    ) -> bool:
        try:
            row = conn.execute(
                f"SELECT 1 FROM {table} WHERE {column} = ? LIMIT 1", (value,)
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False

    def _revision_number_exists(
        self, conn: sqlite3.Connection, product_key: str, revision_number: int
    ) -> bool:
        try:
            row = conn.execute(
                "SELECT 1 FROM product_revisions WHERE product_key = ? AND revision_number = ?"
                " LIMIT 1",
                (product_key, revision_number),
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False
