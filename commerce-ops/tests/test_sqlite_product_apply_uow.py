"""SQLiteMutationUnitOfWork Product Apply 扩展（S2-04C2）测试。

覆盖（真实 tmp_path SQLite；确定性小规模故障注入，无 fuzz）：

- ``SQLiteMutationUnitOfWork`` Product Apply 扩展同时满足 ``ProductApplyUnitOfWork``
  runtime Protocol；只读 ``ProductApplyIntentRepository`` 由独立
  ``SQLiteProductApplyIntentRepository`` 实现（与 ``SQLiteMutationUnitOfWork`` 的
  ``MutationIntentRepository.get`` 语义分离，避免同名不同义）。
- ``create_product_pending``：MutationIntent + pending journal + Product Apply
  SKU intent（canonical JSON）在**同一 BEGIN IMMEDIATE 事务**原子写入；任一写边界
  注入失败整体回滚（不留下单侧记录）；普通 ``create_pending`` 语义不变（不写
  product_apply_intents 行）。
- ``ProductApplyIntentRepository.get``：按 mutation_id 精确解码回
  ``SkuAllocationRequest``（canonical 严格）；损坏/篡改行 fail-closed
  （ConfigurationError，不回显正文）；缺失返回 None。
- ``finalize_product_success``：同一事务内分配 product_number + 全量 SKU（复用
  SKU 分配内部逻辑）+ Revision metadata + 完成 Audit + journal pending→completed；
  任一步失败（含 SKU 计数/分配、metadata、audit、journal 更新各边界）整体回滚，
  不留下任何半完成状态；返回 completed journal + ``SkuAllocationResult``。
- 普通 ``finalize_success`` 遇到带 product_apply_intent 的 pending mutation 必须
  fail-closed（不能产生无 SKU 的 completed Product）；Product Apply 专用 finalize
  遇到普通 mutation 同样拒绝。
- ``resume_success`` 识别 Product Apply intent：同一恢复事务补齐
  SKU/metadata/Audit/completed；已有冲突/损坏 SKU 或 intent 转稳定错误并保持
  pending（不猜测、不覆盖）。
- 并发：同 Product 仅一方成功分配、不同 Product 同品类序号连续无空号。

本测试只用 tmp_path SQLite（显式迁移）与 threading 标准库；不读取或写入任何正式
data root / workspace / state / secrets / 日志 / 媒体文件。
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading

import pytest

from commerce_ops.application.audit import AuditEventRepository
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidArgumentError,
    MutationJournalRecord,
    MutationStatus,
    NotFoundError,
    RevisionMetadata,
    Source,
    StagedRevisionArtifact,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    IdempotencyConflictError,
    InvalidStateError,
)
from commerce_ops.application.mutation import (
    MutationIntent,
    MutationUnitOfWork,
    build_completion_audit_event,
)
from commerce_ops.application.product import (
    ProductApplyIntentRepository,
    ProductApplyUnitOfWork,
    SkuAllocationRequest,
    SkuAllocationResult,
    SkuGenerationBasis,
    SkuVariantRequest,
    build_internal_sku,
    encode_sku_allocation_request,
)
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteMutationUnitOfWork,
    SQLiteProductApplyIntentRepository,
)
from commerce_ops.infrastructure.sqlite.repositories import (
    SQLiteMutationJournalRepository,
    SQLiteRevisionMetadataRepository,
)

_SHA_A = "a" * 64
_SHA_B = "b" * 64
CATEGORY = "CAL"
PRODUCT_TYPE_KEY = "calzado-calcetin"
PRODUCT_ID = "pid-cal-0001"
PRODUCT_KEY = "cal-0001"


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


def _context(**overrides: object) -> ExecutionContext:
    defaults: dict[str, object] = {
        "actor": "alice",
        "source": Source.WEB,
        "capabilities": [Capability.READ, Capability.PRODUCT_WRITE],
        "request_id": "req-0001",
        "idempotency_key": "idem-0001",
        "triggered_by": None,
    }
    defaults.update(overrides)
    return ExecutionContext(**defaults)  # type: ignore[arg-type]


def _intent(**overrides: object) -> MutationIntent:
    defaults: dict[str, object] = {
        "mutation_id": "mut-0001",
        "operation": "product.apply",
        "context": _context(),
        "product_key": PRODUCT_KEY,
        "revision_id": "rev-0001",
        "revision_number": 1,
        "parent_revision_id": None,
        "product_sha256": _SHA_A,
        "media_manifest_sha256": _SHA_B,
        "change_reason": "aplicar producto",
        "restored_from_revision_id": None,
    }
    defaults.update(overrides)
    return MutationIntent(**defaults)  # type: ignore[arg-type]


def _journal(**overrides: object) -> MutationJournalRecord:
    created_at = overrides.get("created_at", _at(0))
    defaults: dict[str, object] = {
        "mutation_id": "mut-0001",
        "operation": "product.apply",
        "status": MutationStatus.PENDING,
        "idempotency_key": "idem-0001",
        "payload_ref": "stage-0001",
        "created_at": created_at,
        "updated_at": overrides.get("updated_at", created_at),
        "completed_at": None,
        "needs_review_reason": None,
    }
    defaults.update(overrides)
    return MutationJournalRecord(**defaults)  # type: ignore[arg-type]


def _artifact(**overrides: object) -> StagedRevisionArtifact:
    defaults: dict[str, object] = {
        "payload_ref": "stage-0001",
        "product_key": PRODUCT_KEY,
        "revision_id": "rev-0001",
        "product_sha256": _SHA_A,
        "media_manifest_sha256": _SHA_B,
    }
    defaults.update(overrides)
    return StagedRevisionArtifact(**defaults)  # type: ignore[arg-type]


def _basis(**overrides: object) -> SkuGenerationBasis:
    defaults: dict[str, object] = {
        "style_key": "default",
        "color": "negro",
        "size": "talla 42",
        "style_code": None,
        "color_code": "NEG",
        "size_code": "42",
    }
    defaults.update(overrides)
    return SkuGenerationBasis(**defaults)  # type: ignore[arg-type]


def _variant(**overrides: object) -> SkuVariantRequest:
    basis_fields: dict[str, object] = {}
    for key in ("style_key", "style_code", "color", "color_code", "size", "size_code"):
        if key in overrides:
            basis_fields[key] = overrides.pop(key)  # type: ignore[arg-type]
    defaults: dict[str, object] = {
        "variant_id": "v-1",
        "variant_key": "NEGRO-42",
        "basis": _basis(**basis_fields),
        "variant_legacy_key": True,
    }
    defaults.update(overrides)
    return SkuVariantRequest(**defaults)  # type: ignore[arg-type]


def _request(**overrides: object) -> SkuAllocationRequest:
    defaults: dict[str, object] = {
        "product_id": PRODUCT_ID,
        "product_key": PRODUCT_KEY,
        "product_type_key": PRODUCT_TYPE_KEY,
        "category_code": CATEGORY,
        "variants": [
            _variant(),
            _variant(variant_id="v-2", variant_key="NEGRO-40", size="talla 40", size_code="40"),
        ],
        "product_legacy_key": True,
    }
    defaults.update(overrides)
    return SkuAllocationRequest(**defaults)  # type: ignore[arg-type]


def _metadata(intent: MutationIntent, journal: MutationJournalRecord, **overrides: object) -> RevisionMetadata:
    defaults: dict[str, object] = {
        "revision_id": intent.revision_id,
        "product_key": intent.product_key,
        "revision_number": intent.revision_number,
        "parent_revision_id": intent.parent_revision_id,
        "product_sha256": intent.product_sha256,
        "media_manifest_sha256": intent.media_manifest_sha256,
        "mutation_id": intent.mutation_id,
        "changed_by": intent.context.actor,
        "change_reason": intent.change_reason,
        "restored_from_revision_id": intent.restored_from_revision_id,
        "created_at": journal.created_at,
    }
    defaults.update(overrides)
    return RevisionMetadata(**defaults)  # type: ignore[arg-type]


def _audit(intent: MutationIntent, journal: MutationJournalRecord):
    return build_completion_audit_event(intent, journal)


def _seed_pending(
    database: SQLiteDatabase,
    *,
    sku_request: SkuAllocationRequest | None = None,
    intent: MutationIntent | None = None,
    journal: MutationJournalRecord | None = None,
) -> SQLiteMutationUnitOfWork:
    """用 create_product_pending（或 create_pending）预置一条 pending 记录。"""
    uow = SQLiteMutationUnitOfWork(database)
    intent = intent if intent is not None else _intent()
    journal = journal if journal is not None else _journal()
    artifact = _artifact()
    if sku_request is not None:
        pending = uow.create_product_pending(intent, journal, artifact, sku_request)
    else:
        pending = uow.create_pending(intent, journal, artifact)
    assert pending == journal
    return uow


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "apply.db")


def _migrated_database(db_path: str) -> SQLiteDatabase:
    database = SQLiteDatabase(db_path)
    database.migrate()
    return database


def _select(db_path: str, sql: str, params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        conn.row_factory = sqlite3.Row
        return list(conn.execute(sql, params))
    finally:
        conn.close()


def _count(db_path: str, table: str) -> int:
    return len(_select(db_path, f"SELECT 1 FROM {table}"))


def _pending_count(db_path: str) -> int:
    return len(_select(db_path, "SELECT 1 FROM mutation_journal WHERE status = 'pending'"))


def _install_oneshot_sql_failure(monkeypatch, database: SQLiteDatabase, prefix: str) -> None:
    """连接级 one-shot SQL 故障代理：首个以 ``prefix`` 开头的语句抛 sqlite3 错误
    （之后全部透明转发），用于在真实 SQLite 事务**内部**注入边界失败。"""
    real_connect = database.connect
    state = {"armed": True}

    class _ProxyConnection:
        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn

        def __getattr__(self, name: str):
            return getattr(self._conn, name)

        def execute(self, sql: object, *parameters: object):
            if state["armed"] and isinstance(sql, str) and sql.lstrip().startswith(prefix):
                state["armed"] = False
                raise sqlite3.OperationalError("injected mid-transaction failure")
            return self._conn.execute(sql, *parameters)

    def failing_connect():
        return _ProxyConnection(real_connect())

    monkeypatch.setattr(database, "connect", failing_connect)


# ================================================================ Protocol / 公共面


def test_uow_satisfies_product_apply_ports(db_path) -> None:
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    repo = SQLiteProductApplyIntentRepository(database)
    assert isinstance(uow, ProductApplyUnitOfWork)
    assert isinstance(uow, MutationUnitOfWork)
    assert isinstance(repo, ProductApplyIntentRepository)
    # 普通 create_pending / finalize_success 与 Product Apply 方法并存。
    assert hasattr(uow, "create_pending")
    assert hasattr(uow, "create_product_pending")
    assert hasattr(uow, "finalize_product_success")
    # 只读 SKU intent 读面与 MutationIntent 只读读面分开（避免同名不同义）。
    assert repo.get is not None
    assert uow.get is not None


def test_unmigrated_database_fails_closed(db_path) -> None:
    database = SQLiteDatabase(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    with pytest.raises(CommerceOpsError) as exc:
        uow.create_product_pending(_intent(), _journal(), _artifact(), _request())
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "schema_not_initialized"}


# ================================================================ create_product_pending


def test_create_product_pending_persists_intent_journal_and_sku_intent(db_path) -> None:
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    sku_request = _request()
    pending = uow.create_product_pending(intent, journal, _artifact(), sku_request)
    assert pending == journal
    # product_apply_intents 行以 canonical JSON 保存。
    rows = _select(
        db_path,
        "SELECT mutation_id, sku_request_json FROM product_apply_intents WHERE mutation_id = ?",
        ("mut-0001",),
    )
    assert len(rows) == 1
    assert str(rows[0]["sku_request_json"]) == encode_sku_allocation_request(sku_request)
    # 读取侧完整解码回请求。
    assert SQLiteProductApplyIntentRepository(database).get("mut-0001") == sku_request
    # 普通 create_pending 不写 product_apply_intents 行。
    assert _count(db_path, "mutation_intents") == 1


def test_create_pending_does_not_write_product_apply_intent(db_path) -> None:
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    uow.create_pending(_intent(), _journal(), _artifact())
    assert _count(db_path, "product_apply_intents") == 0
    assert SQLiteProductApplyIntentRepository(database).get("mut-0001") is None


@pytest.mark.parametrize(
    "fail_prefix",
    [
        "INSERT INTO mutation_journal",
        "INSERT INTO mutation_intents",
        "INSERT INTO product_apply_intents",
    ],
)
def test_create_product_pending_mid_transaction_failure_rolls_back_everything(
    db_path, monkeypatch, fail_prefix: str
) -> None:
    database = _migrated_database(db_path)
    _install_oneshot_sql_failure(monkeypatch, database, fail_prefix)
    uow = SQLiteMutationUnitOfWork(database)
    with pytest.raises(CommerceOpsError):
        uow.create_product_pending(_intent(), _journal(), _artifact(), _request())
    # 单侧记录不允许存在：journal / intent / product_apply 全部为零。
    assert _count(db_path, "mutation_journal") == 0
    assert _count(db_path, "mutation_intents") == 0
    assert _count(db_path, "product_apply_intents") == 0


def test_create_product_pending_duplicate_mutation_conflicts(db_path) -> None:
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    uow.create_product_pending(_intent(), _journal(), _artifact(), _request())
    with pytest.raises(ConflictError) as exc:
        uow.create_product_pending(_intent(), _journal(), _artifact(), _request())
    assert exc.value.details == {"reason": "duplicate_mutation_id"}


def test_create_product_pending_duplicate_idempotency_key_conflicts(db_path) -> None:
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    uow.create_product_pending(_intent(), _journal(), _artifact(), _request())
    other = _intent(mutation_id="mut-0002", context=_context(idempotency_key="idem-0001"))
    other_journal = _journal(mutation_id="mut-0002")
    with pytest.raises(IdempotencyConflictError) as exc:
        uow.create_product_pending(other, other_journal, _artifact(), _request(product_key="pk-other"))
    assert exc.value.details == {"reason": "duplicate_idempotency_key"}


def test_create_product_pending_rejects_bad_arguments(db_path) -> None:
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    with pytest.raises(InvalidArgumentError) as exc:
        uow.create_product_pending(_intent(), _journal(), _artifact(), object())  # type: ignore[arg-type]
    assert exc.value.details == {"field": "sku_request", "reason": "invalid_type"}
    with pytest.raises(InvalidArgumentError):
        uow.create_product_pending(object(), _journal(), _artifact(), _request())  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        uow.create_product_pending(_intent(), object(), _artifact(), _request())  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        uow.create_product_pending(_intent(), _journal(), object(), _request())  # type: ignore[arg-type]
    # journal 必须 pending。
    completed = _journal(status=MutationStatus.COMPLETED, completed_at=_at(5))
    with pytest.raises(InvalidStateError):
        uow.create_product_pending(_intent(), completed, _artifact(), _request())
    # artifact 身份/哈希必须与 intent 一致。
    with pytest.raises(InvalidArgumentError):
        uow.create_product_pending(
            _intent(), _journal(), _artifact(product_key="pk-drift"), _request()
        )


# ================================================================ ProductApplyIntentRepository.get


def test_get_missing_returns_none(db_path) -> None:
    database = _migrated_database(db_path)
    repo = SQLiteProductApplyIntentRepository(database)
    assert repo.get("nope") is None


def test_get_corrupt_row_fails_closed(db_path) -> None:
    database = _migrated_database(db_path)
    repo = SQLiteProductApplyIntentRepository(database)
    _seed_pending(database, sku_request=_request())
    # 绕过 immutable trigger（DROP trigger 只出现在测试中）写入篡改正文。
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        conn.execute("DROP TRIGGER product_apply_intents_no_update")
        conn.execute("DROP TRIGGER product_apply_intents_no_delete")
        conn.execute(
            "UPDATE product_apply_intents SET sku_request_json = ? WHERE mutation_id = ?",
            ('{"product_key": 42}', "mut-0001"),
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc:
        repo.get("mut-0001")
    assert exc.value.details == {"reason": "corrupt_stored_record"}
    rendered = f"{exc.value}"
    assert "mut-0001" not in rendered


# ================================================================ finalize_product_success


def test_finalize_product_success_is_atomic_and_allocates_all_skus(db_path) -> None:
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    sku_request = _request()
    uow.create_product_pending(intent, journal, _artifact(), sku_request)
    metadata = _metadata(intent, journal)
    audit = _audit(intent, journal)
    completed_at = _at(10)
    completed, allocation = uow.finalize_product_success(metadata, audit, completed_at)
    assert completed.status is MutationStatus.COMPLETED
    assert completed.mutation_id == "mut-0001"
    assert completed.completed_at == completed_at
    assert allocation.product_key == PRODUCT_KEY
    assert allocation.product_number == 1
    assert allocation.product_id == PRODUCT_ID
    assert len(allocation.assignments) == 2
    expected_skus = {
        build_internal_sku(CATEGORY, 1, variant.basis) for variant in sku_request.variants
    }
    assert {a.internal_sku for a in allocation.assignments} == expected_skus
    # 数据库状态：SKU allocation + assignments + metadata + audit + completed journal。
    assert _count(db_path, "sku_product_allocations") == 1
    assert _count(db_path, "sku_assignments") == 2
    assert _count(db_path, "product_revisions") == 1
    assert _count(db_path, "audit_events") == 1
    assert _pending_count(db_path) == 0
    counters = _select(db_path, "SELECT last_product_number FROM sku_counters")
    assert int(counters[0]["last_product_number"]) == 1
    # journal 已 completed：重复 finalize 拒绝（InvalidStateError，非重复写入）。
    from commerce_ops.application.contracts.errors import InvalidStateError as StateError

    with pytest.raises(StateError) as exc:
        uow.finalize_product_success(metadata, audit, _at(11))
    assert exc.value.details["reason"] == "not_pending"


def test_finalize_product_success_uses_sku_request_from_stored_intent(db_path) -> None:
    """finalize 的 SKU 源是持久 product_apply_intents 行（崩溃恢复确定性来源）。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    sku_request = _request()
    uow.create_product_pending(intent, journal, _artifact(), sku_request)
    completed, allocation = uow.finalize_product_success(
        _metadata(intent, journal), _audit(intent, journal), _at(10)
    )
    assert completed.status is MutationStatus.COMPLETED
    rows = _select(
        db_path,
        "SELECT a.internal_sku, p.product_number FROM sku_assignments AS a"
        " JOIN sku_product_allocations AS p ON p.product_id = a.product_id",
    )
    assert len(rows) == 2
    assert all(int(r["product_number"]) == allocation.product_number for r in rows)


def test_second_product_of_same_category_gets_next_number(db_path) -> None:
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(intent, journal, _artifact(), _request())
    uow.finalize_product_success(_metadata(intent, journal), _audit(intent, journal), _at(10))

    intent2 = _intent(
        mutation_id="mut-0002",
        context=_context(idempotency_key="idem-0002"),
        product_key="cal-0002",
        revision_id="rev-0002",
    )
    journal2 = _journal(mutation_id="mut-0002", idempotency_key="idem-0002", payload_ref="stage-0002")
    artifact2 = _artifact(payload_ref="stage-0002", product_key="cal-0002", revision_id="rev-0002")
    request2 = _request(
        product_id="pid-cal-0002",
        product_key="cal-0002",
        product_legacy_key=True,
    )
    uow.create_product_pending(intent2, journal2, artifact2, request2)
    completed2, allocation2 = uow.finalize_product_success(
        _metadata(intent2, journal2), _audit(intent2, journal2), _at(20)
    )
    assert completed2.status is MutationStatus.COMPLETED
    assert allocation2.product_number == 2
    assert allocation2.assignments[0].internal_sku.startswith("CAL-0002-")
    assert allocation2.assignments[0].product_key == "cal-0002"


@pytest.mark.parametrize(
    "fail_prefix",
    [
        "INSERT INTO sku_product_allocations",
        "INSERT INTO sku_assignments",
        "INSERT INTO product_revisions",
        "INSERT INTO audit_events",
        "UPDATE mutation_journal",
    ],
)
def test_finalize_product_success_mid_transaction_failure_rolls_back_everything(
    db_path, monkeypatch, fail_prefix: str
) -> None:
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(intent, journal, _artifact(), _request())
    _install_oneshot_sql_failure(monkeypatch, database, fail_prefix)
    with pytest.raises(CommerceOpsError):
        uow.finalize_product_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    # 外部可观察状态恒为零半态：SKU/计数器/metadata/audit 全部回滚，journal 仍 pending。
    assert _count(db_path, "sku_product_allocations") == 0
    assert _count(db_path, "sku_assignments") == 0
    assert _count(db_path, "sku_counters") == 0
    assert _count(db_path, "product_revisions") == 0
    assert _count(db_path, "audit_events") == 0
    assert _pending_count(db_path) == 1
    assert SQLiteProductApplyIntentRepository(database).get("mut-0001") == _request()


def test_finalize_product_success_on_ordinary_mutation_rejected(db_path) -> None:
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_pending(intent, journal, _artifact())  # 普通 create_pending
    with pytest.raises(ConflictError) as exc:
        uow.finalize_product_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    assert exc.value.details == {"reason": "sku_intent_missing"}
    assert _count(db_path, "sku_product_allocations") == 0
    assert _count(db_path, "product_revisions") == 0
    assert _pending_count(db_path) == 1


def test_ordinary_finalize_success_on_product_apply_pending_rejected(db_path) -> None:
    """普通 finalize 不能把带 product_apply_intent 的 pending 完成成无 SKU 状态。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(intent, journal, _artifact(), _request())
    with pytest.raises(ConflictError) as exc:
        uow.finalize_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    assert exc.value.details == {"reason": "sku_intent_present"}
    assert _count(db_path, "sku_product_allocations") == 0
    assert _count(db_path, "product_revisions") == 0
    assert _count(db_path, "audit_events") == 0
    assert _pending_count(db_path) == 1


def test_finalize_product_success_validates_metadata_and_audit(db_path) -> None:
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(intent, journal, _artifact(), _request())
    with pytest.raises(InvalidArgumentError) as exc:
        uow.finalize_product_success(
            _metadata(intent, journal, revision_id="rev-drift"), _audit(intent, journal), _at(10)
        )
    assert exc.value.details["field"] == "revision_id"
    with pytest.raises(InvalidArgumentError):
        uow.finalize_product_success(
            _metadata(intent, journal), _audit(intent, journal), _at(10).replace(tzinfo=None)
        )
    # 失败不产生任何持久变化。
    assert _count(db_path, "sku_product_allocations") == 0
    assert _count(db_path, "product_revisions") == 0
    assert _pending_count(db_path) == 1


def test_finalize_product_success_naive_or_missing_journal_handled(db_path) -> None:
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(intent, journal, _artifact(), _request())
    # 不存在的 mutation。
    ghost = _intent(mutation_id="mut-9999")
    ghost_journal = _journal(mutation_id="mut-9999")
    with pytest.raises(NotFoundError):
        uow.finalize_product_success(
            _metadata(ghost, ghost_journal),
            _audit(ghost, ghost_journal),
            _at(10),
        )


# ================================================================ resume_success（Product Apply）


def test_resume_success_fills_sku_metadata_audit_and_completed(db_path) -> None:
    """promote 后中断（journal/intent/sku intent 已持久、无 metadata/audit/SKU）：
    恢复在同一事务补齐 SKU + metadata + audit + completed。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    sku_request = _request()
    uow.create_product_pending(intent, journal, _artifact(), sku_request)
    metadata = _metadata(intent, journal)
    audit = _audit(intent, journal)
    resumed = uow.resume_success(metadata, audit, _at(10))
    assert resumed.status is MutationStatus.COMPLETED
    assert resumed.completed_at == _at(10)
    assert _count(db_path, "sku_product_allocations") == 1
    assert _count(db_path, "sku_assignments") == 2
    assert _count(db_path, "product_revisions") == 1
    assert _count(db_path, "audit_events") == 1
    assert _pending_count(db_path) == 0
    # 恢复后的 metadata/audit 与确定性预期一致且 SKU 按持久 intent 分配。
    row = _select(db_path, "SELECT * FROM product_revisions WHERE mutation_id = 'mut-0001'")
    assert str(row[0]["created_at"]) == "2026-01-01T00:00:00.000000+00:00"


def test_resume_success_with_metadata_and_audit_present_adds_only_skus(db_path) -> None:
    """metadata + audit 已落库、SKU 缺失的 pending：恢复只补 SKU 并完成 journal，
    不重复插入 metadata/audit。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    sku_request = _request()
    uow.create_product_pending(intent, journal, _artifact(), sku_request)
    metadata = _metadata(intent, journal)
    audit = _audit(intent, journal)
    # 手工装配「metadata + audit 已落库、SKU 未分配」的崩溃残留。
    audit_repo = SQLiteAuditEventRepository(database)
    audit_repo.append(audit)
    from commerce_ops.infrastructure.sqlite.repositories import SQLiteRevisionMetadataRepository

    SQLiteRevisionMetadataRepository(database).create(metadata)
    assert _count(db_path, "product_revisions") == 1
    assert _count(db_path, "audit_events") == 1
    resumed = uow.resume_success(metadata, audit, _at(10))
    assert resumed.status is MutationStatus.COMPLETED
    assert _count(db_path, "sku_product_allocations") == 1
    assert _count(db_path, "sku_assignments") == 2
    assert _count(db_path, "product_revisions") == 1  # 不重复
    assert _count(db_path, "audit_events") == 1  # 不重复
    assert _pending_count(db_path) == 0


def test_resume_success_with_existing_sku_conflict_fails_closed(db_path) -> None:
    """同 Product 已有外部 SKU 分配：恢复不猜测、不覆盖，整体冲突并保持 pending。"""
    from commerce_ops.infrastructure.sqlite import SQLiteSkuRegistryRepository

    database = _migrated_database(db_path)
    _seed_pending(database, sku_request=_request())
    # 外部先行分配同一 Product（绕过 product apply 的独立分配路径）。
    external = SQLiteSkuRegistryRepository(
        database,
        clock=lambda: _at(1),
        write_guard=lambda: None,
    )
    external.allocate_batch(_request())
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    with pytest.raises(ConflictError) as exc:
        uow.resume_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    assert exc.value.details == {"reason": "product_already_allocated"}
    assert _count(db_path, "sku_product_allocations") == 1  # 只保留外部那一条
    assert _count(db_path, "sku_assignments") == 2
    assert _count(db_path, "product_revisions") == 0
    assert _pending_count(db_path) == 1


def test_resume_success_with_corrupt_sku_intent_fails_closed(db_path) -> None:
    database = _migrated_database(db_path)
    intent = _intent()
    journal = _journal()
    uow = SQLiteMutationUnitOfWork(database)
    uow.create_product_pending(intent, journal, _artifact(), _request())
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        conn.execute("DROP TRIGGER product_apply_intents_no_update")
        conn.execute("DROP TRIGGER product_apply_intents_no_delete")
        conn.execute(
            "UPDATE product_apply_intents SET sku_request_json = ? WHERE mutation_id = ?",
            ("{\"product_key\":\"cal-0001\",\"variants\":\"not-a-list\"}", "mut-0001"),
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc:
        uow.resume_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    assert exc.value.details == {"reason": "corrupt_stored_record"}
    assert _pending_count(db_path) == 1
    assert _count(db_path, "sku_product_allocations") == 0
    assert _count(db_path, "product_revisions") == 0


def test_resume_success_on_completed_product_apply_rejected(db_path) -> None:
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(intent, journal, _artifact(), _request())
    metadata = _metadata(intent, journal)
    audit = _audit(intent, journal)
    uow.resume_success(metadata, audit, _at(10))
    with pytest.raises(InvalidStateError) as exc:
        uow.resume_success(metadata, audit, _at(20))
    assert exc.value.details["reason"] == "not_pending"


def test_ordinary_resume_success_semantics_unchanged_without_sku_intent(db_path) -> None:
    """无 product_apply_intent 的普通 pending：resume 行为与既有语义一致。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent(operation="product.publish")
    journal = _journal(operation="product.publish", idempotency_key="idem-0001")
    uow.create_pending(intent, journal, _artifact())
    resumed = uow.resume_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    assert resumed.status is MutationStatus.COMPLETED
    assert _count(db_path, "sku_product_allocations") == 0
    assert _count(db_path, "product_revisions") == 1
    assert _pending_count(db_path) == 0


# ================================================================ 并发


def test_concurrent_same_product_only_one_finalize_wins(db_path) -> None:
    """两个不同 mutation 并发 finalize 同一 Product：只有一方能分配 SKU，
    另一方以 product_already_allocated 冲突且 journal 保持 pending（不重复 SKU）。"""
    database = _migrated_database(db_path)
    uow_a = SQLiteMutationUnitOfWork(database)
    uow_b = SQLiteMutationUnitOfWork(database)

    intent_a = _intent()
    journal_a = _journal()
    uow_a.create_product_pending(intent_a, journal_a, _artifact(), _request())
    intent_b = _intent(
        mutation_id="mut-0002",
        context=_context(idempotency_key="idem-0002"),
    )
    journal_b = _journal(mutation_id="mut-0002", idempotency_key="idem-0002", payload_ref="stage-0002")
    artifact_b = _artifact(payload_ref="stage-0002")
    uow_b.create_product_pending(intent_b, journal_b, artifact_b, _request())

    outcomes: list[object] = []

    def worker_a() -> None:
        try:
            completed, allocation = uow_a.finalize_product_success(
                _metadata(intent_a, journal_a), _audit(intent_a, journal_a), _at(10)
            )
            outcomes.append(("ok", completed.mutation_id, allocation.product_number))
        except ConflictError as exc:
            outcomes.append(("conflict", exc.details))

    def worker_b() -> None:
        try:
            completed, allocation = uow_b.finalize_product_success(
                _metadata(intent_b, journal_b), _audit(intent_b, journal_b), _at(10)
            )
            outcomes.append(("ok", completed.mutation_id, allocation.product_number))
        except ConflictError as exc:
            outcomes.append(("conflict", exc.details))

    threads = [threading.Thread(target=worker_a), threading.Thread(target=worker_b)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    oks = [item for item in outcomes if item[0] == "ok"]
    conflicts = [item for item in outcomes if item[0] == "conflict"]
    assert len(oks) == 1
    assert len(conflicts) == 1
    assert conflicts[0][1] == {"reason": "product_already_allocated"}
    assert _count(db_path, "sku_product_allocations") == 1
    assert _count(db_path, "sku_assignments") == 2
    assert _pending_count(db_path) == 1  # 失败方保持 pending 供恢复标记
    assert int(_select(db_path, "SELECT last_product_number FROM sku_counters")[0][0]) == 1


def test_concurrent_different_products_same_category_get_contiguous_numbers(db_path) -> None:
    database = _migrated_database(db_path)
    entries: list[tuple[SQLiteMutationUnitOfWork, MutationIntent, MutationJournalRecord, SkuAllocationRequest]] = []
    for index, product_key in enumerate(("cal-a-0001", "cal-a-0002"), start=1):
        uow = SQLiteMutationUnitOfWork(database)
        intent = _intent(
            mutation_id=f"mut-a-{index}",
            context=_context(idempotency_key=f"idem-a-{index}"),
            product_key=product_key,
            revision_id=f"rev-a-{index}",
        )
        journal = _journal(
            mutation_id=f"mut-a-{index}",
            idempotency_key=f"idem-a-{index}",
            payload_ref=f"stage-a-{index}",
        )
        artifact = _artifact(
            payload_ref=f"stage-a-{index}",
            product_key=product_key,
            revision_id=f"rev-a-{index}",
        )
        request = _request(
            product_id=f"pid-{product_key}",
            product_key=product_key,
            product_legacy_key=True,
        )
        uow.create_product_pending(intent, journal, artifact, request)
        entries.append((uow, intent, journal, request))

    outcomes: list[tuple[str, int]] = []

    def worker(index: int) -> None:
        uow, intent, journal, _request_ = entries[index]
        try:
            _, allocation = uow.finalize_product_success(
                _metadata(intent, journal), _audit(intent, journal), _at(10 + index)
            )
            outcomes.append((allocation.product_key, allocation.product_number))
        except ConflictError:
            outcomes.append(("conflict", -1))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    # 并发串行化：两个不同 Product 各获得一个**连续且无重复**的 product_number
    # （谁先进入事务取决于调度；不允许空号或重复）。
    numbers = sorted(item[1] for item in outcomes if item[1] >= 0)
    assert numbers == [1, 2]
    keys = sorted(item[0] for item in outcomes if item[1] >= 0)
    assert keys == ["cal-a-0001", "cal-a-0002"]
    assert int(_select(db_path, "SELECT last_product_number FROM sku_counters")[0][0]) == 2
    assert _pending_count(db_path) == 0
