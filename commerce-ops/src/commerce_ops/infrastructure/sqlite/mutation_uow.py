"""SQLite Mutation Unit-of-Work 实现（S1-04C2C + S1-04D0B）。

单一 SQLite 类 ``SQLiteMutationUnitOfWork`` 同时满足 S1-04C2A 冻结的两个
runtime_checkable Port，并新增 S1-04D0A 冻结的启动恢复专用 Port：

- ``MutationIntentRepository``（``application/mutation/storage.py``）：只读
  ``get(mutation_id)`` —— immutable ``MutationIntent`` 不允许脱离 UoW 单独创建/
  更新/删除（migration 3 的 immutable trigger + 本类不公开写方法双重保证）。
- ``MutationUnitOfWork``：``create_pending(intent, journal, artifact)`` 与
  ``finalize_success(metadata, audit_event, completed_at)`` —— 正常提交的两个写边界
  各自定义在**同一个 ``SQLiteDatabase.transaction``** 内，任一步失败整体回滚。
- ``MutationRecoveryUnitOfWork``（``application/mutation/recovery_storage.py``）：
  ``resume_success(metadata, audit_event, completed_at)`` —— 启动恢复专用写边界，
  同样在**一个事务**内把「metadata / audit 可能已部分落库」的 pending mutation
  幂等补齐到 durable 终态（缺失则 INSERT、已存在则严格解码并逐字段核对确定性预期，
  既有匹配记录不重复 INSERT、不被改写/覆盖；audit 已存在但 metadata 缺失属非法
  证据顺序，fail-closed）。恢复边界**不修改、不放宽**正常 ``finalize_success`` 的
  严格 INSERT 语义。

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
- ``resume_success``：同一事务内读 pending journal + intent，核对调用方
  metadata/audit 与确定性预期逐字段一致，按现状补齐 metadata/audit（缺失则
  INSERT；已存在则严格解码并逐字段核对，匹配则不重复插入、不 UPDATE/覆盖），
  最后原子 pending→completed；metadata/audit 任一 INSERT 或 journal UPDATE 注入
  失败整体回滚；audit 已存在而 metadata 缺失属非法证据顺序，拒绝且不补写。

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
from commerce_ops.application.product import (
    SkuAllocationRequest,
    SkuAllocationResult,
    decode_sku_allocation_request,
    encode_sku_allocation_request,
)

from ._time import decode_datetime, encode_datetime
from .database import SQLiteDatabase
from .sku_repository import (
    allocate_batch_in_transaction,
    fetch_allocation_on_connection,
)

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

# product_revisions 行列（严格解码既有 Revision 证据用）。
_METADATA_COLUMNS = (
    "revision_id",
    "product_key",
    "revision_number",
    "parent_revision_id",
    "product_sha256",
    "media_manifest_sha256",
    "mutation_id",
    "changed_by",
    "change_reason",
    "restored_from_revision_id",
    "created_at",
)

# audit_events 行列（严格解码既有 Audit 证据用）。
_AUDIT_ROW_COLUMNS = (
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


def _sku_intent_missing() -> ConflictError:
    return ConflictError(
        "the pending journal has no product apply sku intent",
        details={"reason": "sku_intent_missing"},
    )


def _sku_intent_present() -> ConflictError:
    return ConflictError(
        "this mutation carries a product apply sku intent; use the dedicated finalize",
        details={"reason": "sku_intent_present"},
    )


def _product_already_allocated() -> ConflictError:
    return ConflictError(
        "this product is already allocated",
        details={"reason": "product_already_allocated"},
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


# 完整 Product Apply 原子 finalize / resume 需要的表集（含 v4 SKU 表与 v5 SKU intent 表）。
_ALL_FINALIZE_TABLES = (
    "mutation_journal",
    "mutation_intents",
    "product_revisions",
    "audit_events",
    "product_apply_intents",
    "sku_counters",
    "sku_product_allocations",
    "sku_assignments",
)

_PENDING_TABLES = ("mutation_journal", "mutation_intents", "product_apply_intents")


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


def _parse_metadata_row(row: sqlite3.Row) -> RevisionMetadata:
    """把 product_revisions 行严格解码回 RevisionMetadata；损坏/篡改 fail-closed。

    解码规则等价于既有 Revision Repository（规范时间文本、sha256/枚举/清洗形态由
    DTO 构造再校验），并叠加本模块与 intent/journal 行同一严格度的规范文本前置
    检查（首尾空白、sha256 小写 64 位形态、revision_number 整数非 bool），使外部
    篡改值不会被 DTO 构造器静默归一化后误判为与确定性预期一致。
    """
    try:
        for column in _METADATA_COLUMNS:
            _require_canonical_text(row[column])
        for sha_column in ("product_sha256", "media_manifest_sha256"):
            if _SHA256_RE.fullmatch(str(row[sha_column])) is None:
                raise ValueError("non-canonical stored sha256")
        revision_number = row["revision_number"]
        if isinstance(revision_number, bool) or not isinstance(revision_number, int):
            raise ValueError("non-canonical stored revision_number")
        return RevisionMetadata(
            revision_id=str(row["revision_id"]),
            product_key=str(row["product_key"]),
            revision_number=revision_number,
            parent_revision_id=row["parent_revision_id"],
            product_sha256=str(row["product_sha256"]),
            media_manifest_sha256=str(row["media_manifest_sha256"]),
            mutation_id=str(row["mutation_id"]),
            changed_by=str(row["changed_by"]),
            change_reason=row["change_reason"],
            restored_from_revision_id=row["restored_from_revision_id"],
            created_at=decode_datetime(str(row["created_at"])),
        )
    except (TypeError, ValueError, InvalidArgumentError) as exc:
        raise _corrupt_record() from exc


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """JSON object_pairs_hook：change_summary 解码时重复键直接失败（不 last-key-wins）。"""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in stored audit change_summary")
        result[key] = value
    return result


def _reject_json_nonfinite(value: str) -> None:
    """JSON parse_constant：拒绝 Infinity/-Infinity/NaN 字面量。"""
    raise ValueError("non-finite constant in stored audit change_summary")


def _parse_audit_row(row: sqlite3.Row) -> AuditEvent:
    """把 audit_events 行严格解码回 AuditEvent；损坏/篡改 fail-closed。

    解码规则等价于既有 Audit Repository（``_decode``）：规范 token 文本（首尾空白
    即损坏）、定宽 UTC 时间文本、change_summary 严格 JSON（重复键/非有限常量/非有限
    溢出形态拒绝），再经 ``AuditEvent`` 构造器校验枚举与敏感键等全部语义。
    """
    try:
        for column in _AUDIT_ROW_COLUMNS:
            _require_canonical_text(row[column])
        occurred_at = decode_datetime(str(row["occurred_at"]))
        raw_summary = row["change_summary"]
        if raw_summary is not None:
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
    except (TypeError, ValueError, InvalidArgumentError) as exc:
        raise _corrupt_record() from exc


class SQLiteMutationUnitOfWork:
    """``MutationIntentRepository`` + ``MutationUnitOfWork`` + ``MutationRecoveryUnitOfWork``
    的单一 SQLite 实现。

    前置条件：数据库已通过 ``SQLiteDatabase.migrate()`` 初始化到版本 3（未迁移时
    所有公开方法 fail-closed 抛 configuration 错误，不泄漏底层 'no such table'
    细节）。每个公开方法独占一个新连接，写操作经 ``SQLiteDatabase.transaction``；
    ``resume_success`` 只供启动恢复服务在确定性决策后调用，正常提交路径不得使用。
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

        语义与 S1-04C2C ``MutationUnitOfWork.create_pending`` 完全一致：**不写**
        ``product_apply_intents`` 行（普通 mutation）。调用前提与冲突语义见
        ``MutationUnitOfWork.create_pending`` docstring；错误类型全部为既有稳定
        错误类型，不回显输入值。
        """
        return self._persist_pending(intent, journal, artifact, sku_request=None)

    def create_product_pending(
        self,
        intent: MutationIntent,
        journal: MutationJournalRecord,
        artifact: StagedRevisionArtifact,
        sku_request: SkuAllocationRequest,
    ) -> MutationJournalRecord:
        """原子持久化 intent + pending journal + Product Apply SKU intent（同一事务）。

        S2-04C2 ``ProductApplyUnitOfWork.create_product_pending`` 的 SQLite 落地：
        journal / immutable intent / ``product_apply_intents``（canonical JSON）三者在
        同一个 ``SQLiteDatabase.transaction`` 内写入，任一步失败**整体回滚**，不留下
        单侧记录（恢复不变量：intent + pending journal + SKU intent 完整成对）。
        ``sku_request`` 的 canonical 文本（``encode_sku_allocation_request``）原样持久
        化，读取侧严格解码 roundtrip（供崩溃恢复确定性重建 SKU 分配）。
        """
        return self._persist_pending(intent, journal, artifact, sku_request=sku_request)

    def _persist_pending(
        self,
        intent: MutationIntent,
        journal: MutationJournalRecord,
        artifact: StagedRevisionArtifact,
        *,
        sku_request: SkuAllocationRequest | None,
    ) -> MutationJournalRecord:
        """create_pending / create_product_pending 共享的原子持久化核心。

        ``sku_request`` 为 None 时等价普通 create_pending（不写 SKU intent 行）；
        非 None 时额外在**同一事务**内写入 product_apply_intents 行。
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
        if sku_request is not None and not isinstance(sku_request, SkuAllocationRequest):
            raise InvalidArgumentError(
                "sku_request must be a validated SkuAllocationRequest",
                details={"field": "sku_request", "reason": "invalid_type"},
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
            _require_schema(conn, _PENDING_TABLES)
            with self._database.transaction(conn):
                self._insert_journal(conn, journal)
                self._insert_intent(conn, intent)
                if sku_request is not None:
                    self._insert_product_apply_intent(conn, journal.mutation_id, sku_request)
            return self._read_journal(conn, journal.mutation_id)
        except sqlite3.IntegrityError as exc:
            raise self._classify_create_conflict(conn, journal) from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _insert_product_apply_intent(
        conn: sqlite3.Connection, mutation_id: str, sku_request: SkuAllocationRequest
    ) -> None:
        """在同一事务内写入 immutable product_apply_intents 行（canonical JSON）。"""
        conn.execute(
            "INSERT INTO product_apply_intents (mutation_id, sku_request_json)"
            " VALUES (?, ?)",
            (mutation_id, encode_sku_allocation_request(sku_request)),
        )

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
                (
                    "mutation_journal",
                    "mutation_intents",
                    "product_revisions",
                    "audit_events",
                    "product_apply_intents",
                ),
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
                if _sku_intent_row_exists(conn, pending.mutation_id):
                    # 带 Product Apply SKU intent 的 pending 只能经
                    # finalize_product_success 完成：普通 finalize 不得产生无 SKU 的
                    # completed Product（fail-closed）。
                    raise _sku_intent_present()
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

    # ------------------------------------------------------------ finalize_product_success

    def finalize_product_success(
        self,
        metadata: RevisionMetadata,
        audit_event: AuditEvent,
        completed_at: datetime,
    ) -> tuple[MutationJournalRecord, SkuAllocationResult]:
        """原子完成一次 Product Apply（同一事务），返回 completed journal + SKU 结果。

        S2-04C2 ``ProductApplyUnitOfWork.finalize_product_success`` 的 SQLite 落地：
        在**同一事务**内读 pending journal + immutable intent + immutable
        ``product_apply_intents`` 行（canonical 解码回 ``SkuAllocationRequest``），
        核对 metadata / audit 与 intent+journal 派生的确定性预期逐字段一致，随后：
        分配一个 ``product_number`` 并写入**全量 SKU**（复用
        ``sku_repository.allocate_batch_in_transaction``，``assigned_at`` 固定等于
        调用方显式 ``completed_at``）→ 写 Revision metadata → 追加完成 Audit →
        journal pending→completed。任一步失败（含 SKU 计数器/分配、metadata、
        audit、journal 更新）**整体回滚**，不留下任何半完成状态。

        fail-closed：目标 mutation 无 product_apply_intent 行（普通 mutation）抛
        ``ConflictError``（reason ``sku_intent_missing``）——Product Apply 专用
        finalize 不得把普通 mutation 当作 Product Apply 完成；普通
        ``finalize_success`` 亦不得完成带 SKU intent 的记录（见上）。

        本方法**不自行决定授权或运行模式**：SKU 写入不携带任何维护门禁判定，授权与
        新空目标约束由调用方（executor 的 Capability/门禁或 C3 离线迁移编排）负责。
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
            _require_schema(conn, _ALL_FINALIZE_TABLES)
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
                sku_request = _read_sku_request_locked(conn, pending.mutation_id)
                if sku_request is None:
                    # 普通 mutation 没有 SKU intent：专用 finalize 拒绝完成它。
                    raise _sku_intent_missing()
                self._require_metadata_matches_pending(metadata, intent, pending)
                self._require_completion_audit(audit_event, intent, pending)
                completed = pending.mark_completed(completed_at=completed_at)
                # SKU 分配（assigned_at == 显式 completed_at；同事务）。
                allocation = allocate_batch_in_transaction(
                    conn, sku_request, completed_at
                )
                self._insert_metadata(conn, metadata)
                self._insert_audit(conn, audit_event)
                cursor = conn.execute(
                    "UPDATE mutation_journal SET status = 'completed', updated_at = ?, "
                    "completed_at = ? WHERE mutation_id = ? AND status = 'pending'",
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
            return self._read_journal(conn, metadata.mutation_id), allocation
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

        探测顺序固定（确定性）：SKU Product allocation（product_key）→ revision_id
        重复 → 商品内序号重复 → 完成审计 event_id 重复 → mutation 缺失 → 兜底冲突。
        """
        if self._column_exists(conn, "sku_product_allocations", "product_key", metadata.product_key):
            return ConflictError(
                "this product is already allocated",
                details={"reason": "product_already_allocated"},
            )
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

    # ------------------------------------------------------------ resume_success

    def resume_success(
        self,
        metadata: RevisionMetadata,
        audit_event: AuditEvent,
        completed_at: datetime,
    ) -> MutationJournalRecord:
        """原子恢复完成一次 pending mutation（同一事务），返回最终 completed journal。

        S1-04D0A ``MutationRecoveryUnitOfWork.resume_success`` 的 SQLite 落地：只适用
        于仍为 **pending** 且 immutable intent 完整匹配的 mutation。在**同一事务**内
        读 pending journal + intent，核对调用方 ``metadata`` / ``audit_event`` 与由
        intent + journal 派生的确定性预期逐字段一致，随后按现状补齐：metadata /
        audit **缺失则 INSERT、已存在则严格解码并要求与预期逐字段精确一致**（既有
        匹配记录不重复 INSERT、不 UPDATE/覆盖），最后原子 pending→completed。

        非法证据顺序 fail-closed：audit 已存在但 metadata 缺失（审计早到，正常
        promote → metadata → audit 顺序不可能产生）一律拒绝且**不补写 metadata、不
        完成 journal**。既有 metadata/audit 与预期不一致（含错误 mutation 归属、同
        mutation 名下错误修订身份）或解码损坏亦整体拒绝，不覆盖、不猜测、不静默跳过。

        与正常 ``finalize_success`` 的严格 INSERT 语义分离（finalize 在
        metadata/audit 已存在时仍按 INSERT-only 冲突）；本方法只供恢复服务在确定性
        决策（``decide_recovery``）后调用。调用前提与冲突语义见
        ``MutationRecoveryUnitOfWork.resume_success`` docstring；错误类型全部为既有
        稳定错误，不回显输入值。

        S2-04C2 Product Apply 识别：目标 pending 若带 immutable
        ``product_apply_intents`` 行（canonical 解码），本方法在**同一恢复事务**内
        一并补齐「SKU product_number + 全量 SKU + Revision metadata + 完成 Audit +
        journal completed」。同 Product 已有 SKU 分配（外部冲突/损坏）→ 稳定
        ``ConflictError``（``product_already_allocated``），不猜测、不覆盖、保持
        pending；SKU intent 损坏 → ``ConfigurationError``（``corrupt_stored_record``）。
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
            _require_schema(conn, _ALL_FINALIZE_TABLES)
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
                        "only pending journal records can be resumed",
                        details={"field": "status", "reason": "not_pending"},
                    )
                intent = self._read_intent_locked(conn, pending)
                # Product Apply 识别：持久 SKU intent 存在时，恢复必须一并补齐 SKU。
                sku_request = _read_sku_request_locked(conn, pending.mutation_id)
                if sku_request is not None and fetch_allocation_on_connection(
                    conn, sku_request.product_key
                ) is not None:
                    # 同 Product 已有分配（外部先行/损坏）：不猜测、不覆盖。
                    raise _product_already_allocated()
                # 确定性预期核对：调用方输入必须与 intent/journal 派生预期逐字段一致，
                # 一致后缺失项才允许插入（恢复不写入与意图冲突的内容）。
                self._require_metadata_matches_pending(metadata, intent, pending)
                self._require_completion_audit(audit_event, intent, pending)
                completed = pending.mark_completed(completed_at=completed_at)

                # 按现状处理 metadata：缺失 → INSERT；已存在 → 严格解码并要求与预期
                # 逐字段精确一致（既有匹配记录不重复 INSERT、不被改写/覆盖）。
                metadata_row = conn.execute(
                    "SELECT * FROM product_revisions WHERE revision_id = ?",
                    (metadata.revision_id,),
                ).fetchone()
                metadata_present = metadata_row is not None
                if metadata_present:
                    if _parse_metadata_row(metadata_row) != metadata:
                        raise ConflictError(
                            "existing revision metadata conflicts with the deterministic"
                            " expectation",
                            details={"reason": "metadata_conflict"},
                        )
                elif (
                    conn.execute(
                        "SELECT 1 FROM product_revisions WHERE mutation_id = ? LIMIT 1",
                        (metadata.mutation_id,),
                    ).fetchone()
                    is not None
                ):
                    # 同 mutation 名下已存在修订身份不符的 metadata（确定性流程不可能
                    # 产生的形态）：错误归属证据，不得补插第二条、不得完成。证据存在性
                    # SELECT 直接执行：读取失败（sqlite3.Error）一律向外传播，由外层
                    # 稳定翻译为 storage error 并整体回滚，绝不把“读取失败”伪装成
                    # “证据不存在”。
                    raise ConflictError(
                        "existing revision metadata conflicts with the deterministic"
                        " expectation",
                        details={"reason": "metadata_conflict"},
                    )

                # 按现状处理 audit：缺失 → INSERT；已存在 → 严格解码并要求与确定性
                # 完成事件逐字段精确一致。
                audit_row = conn.execute(
                    "SELECT * FROM audit_events WHERE event_id = ?",
                    (audit_event.event_id,),
                ).fetchone()
                audit_present = audit_row is not None
                if audit_present and _parse_audit_row(audit_row) != audit_event:
                    raise ConflictError(
                        "existing audit event conflicts with the deterministic completion"
                        " event",
                        details={"reason": "audit_conflict"},
                    )

                if audit_present and not metadata_present:
                    # 审计早到（audit 无 metadata）：非法证据顺序，不补写 metadata、
                    # 不完成 journal（正常顺序 promote → metadata → audit）。
                    raise ConflictError(
                        "audit event exists without matching revision metadata",
                        details={"reason": "audit_without_metadata"},
                    )

                if not metadata_present:
                    self._insert_metadata(conn, metadata)
                if not audit_present:
                    self._insert_audit(conn, audit_event)
                if sku_request is not None:
                    # 同一恢复事务内补齐 SKU（assigned_at == 显式 completed_at）。
                    allocate_batch_in_transaction(conn, sku_request, completed_at)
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


# ---------------------------------------------------------------------------
# Product Apply SKU intent 行级读取（SQLiteMutationUnitOfWork 内部 + 只读
# SQLiteProductApplyIntentRepository 共用；S2-04C2）
# ---------------------------------------------------------------------------


def _sku_intent_row_exists(conn: sqlite3.Connection, mutation_id: str) -> bool:
    """事务内探测 product_apply_intents 行是否存在（不解析内容）。"""
    row = conn.execute(
        "SELECT 1 FROM product_apply_intents WHERE mutation_id = ? LIMIT 1",
        (mutation_id,),
    ).fetchone()
    return row is not None


def _decode_sku_intent_row(row: sqlite3.Row) -> SkuAllocationRequest:
    """把 product_apply_intents 行严格解码回 SkuAllocationRequest。

    非 canonical 文本 / 损坏 DTO（canonical roundtrip 失败）一律抛稳定
    ``ConfigurationError``（reason ``corrupt_stored_record``），不猜测、不归一化。
    """
    try:
        return decode_sku_allocation_request(str(row["sku_request_json"]))
    except (TypeError, ValueError, InvalidArgumentError) as exc:
        raise _corrupt_record() from exc


def _read_sku_request_locked(
    conn: sqlite3.Connection, mutation_id: str
) -> SkuAllocationRequest | None:
    """事务内按 mutation_id 读取 Product Apply SKU intent；不存在返回 None。"""
    row = conn.execute(
        "SELECT * FROM product_apply_intents WHERE mutation_id = ?", (mutation_id,)
    ).fetchone()
    if row is None:
        return None
    return _decode_sku_intent_row(row)


class SQLiteProductApplyIntentRepository:
    """``ProductApplyIntentRepository`` 的 SQLite 实现（S2-04C2，只读）。

    immutable ``SkuAllocationRequest`` intent 行的持久化只经
    ``SQLiteMutationUnitOfWork.create_product_pending`` 与 pending journal 同事务
    完成；本类**只暴露** ``get(mutation_id)``：按 mutation_id 精确解码回
    ``SkuAllocationRequest``（不存在返回 None）。损坏/非 canonical 行 fail-closed
    为稳定 ``ConfigurationError``（reason ``corrupt_stored_record``），不静默跳过、
    不猜测、不归一化，公开错误不回显正文。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    def get(self, mutation_id: str) -> SkuAllocationRequest | None:
        """按 mutation_id 精确读取 Product Apply SKU intent；不存在返回 None。"""
        mutation_id = _require_token(mutation_id, field="mutation_id")
        conn = self._database.connect()
        try:
            _require_schema(conn, _PENDING_TABLES)
            row = conn.execute(
                "SELECT * FROM product_apply_intents WHERE mutation_id = ?",
                (mutation_id,),
            ).fetchone()
            if row is None:
                return None
            return _decode_sku_intent_row(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()
