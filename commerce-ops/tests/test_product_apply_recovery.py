"""S2-04C2 Product Apply 崩溃恢复矩阵（真实 SQLite + Files + 全局写锁 +
MutationRecoveryService + ProductApplyExecutor）。

每个测试在显式 ``tmp_path`` 下组合 ``DataPaths.initialize()`` +
``SQLiteDatabase.migrate()``（含 migration 5）+ 真实 ``RevisionFileRepository`` /
``SQLiteMutationJournalRepository`` / ``SQLiteRevisionMetadataRepository`` /
``SQLiteAuditEventRepository`` / ``SQLiteMutationUnitOfWork`` /
``GlobalWriteLock``，再注入真实 ``MutationRecoveryService`` 与
``ProductApplyExecutor``。**不使用**内存 fake 替换 Files / SQLite / 锁 /
恢复 UoW；只有维护门禁 / 业务前置 / 显式时钟用最小测试替身。

覆盖的可观察中断点（每个 case 在中断后执行一次真实恢复，并再次执行恢复验证幂等；
允许的业务终态只有新完整 / 明确 needs_review，禁止只断言异常类型）：

- ``pending 前``：create_product_pending 事务中途失败——零可观察半记录，
  恢复 no-op。
- ``pending 落库后、stage 前``：stage 失败——恢复以 ``staged_missing`` 标
  needs_review，SKU 零写入。
- ``stage 后、promote 前``：promote 失败——恢复 promote + 在同一恢复事务补齐
  SKU/metadata/audit/completed（``ready_to_commit``）。
- ``promote 后、finalize 前``：finalize 失败——恢复补齐 SKU/metadata/audit/
  completed，authority 不重复 promote（``metadata_pending``）。
- ``finalize 单事务各写边界失败``（SKU allocation / assignment / metadata /
  audit / journal UPDATE）——外部零半态；随后恢复收敛完整完成。
- completed 记录重放不重复 Revision/SKU/Audit/计数器；恢复不重处理。
- SKU 冲突（外部先行分配）与损坏 SKU intent：转稳定错误并保持 needs_review，
  不猜测、不覆盖。
- 并发同 Product 真实全局写锁下仅一方完成（另一方 stable conflict，零半写）。

纪律：故障注入只位于测试包装器（one-shot 方法包装器 / 连接级 one-shot SQL 失败
代理 / 直接经真实 Repository/UoW 组装崩溃持久状态），不修改生产实现，不使用
fuzz / except Exception/pass / 条件 skip / sleep 猜时序；只使用 tmp_path 与确定性
内存输入。
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

import pytest

from core.v2 import ItemStatus, Product, Style, Variant, VariantDims

from commerce_ops.application.contracts import (
    Capability,
    CommerceOpsError,
    ConflictError,
    ErrorCode,
    ExecutionContext,
    InvalidArgumentError,
    MutationJournalRecord,
    MutationStatus,
    PermissionDeniedError,
    RevisionMetadata,
    RevisionSnapshot,
    Source,
    StagedRevisionArtifact,
)
from commerce_ops.application.mutation import (
    MutationRecoveryService,
    MutationRecoveryStatus,
    MutationRequest,
)
from commerce_ops.application.product import (
    PRODUCT_APPLY_OPERATION,
    ProductApplyExecutor,
    ProductApplyRequest,
    SkuAllocationRequest,
    SkuGenerationBasis,
    SkuVariantRequest,
)
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.files import RevisionFileRepository
from commerce_ops.infrastructure.locking import GlobalWriteLock
from commerce_ops.infrastructure.paths import DataPaths
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteMutationUnitOfWork,
    SQLiteProductApplyIntentRepository,
    SQLiteSkuRegistryRepository,
)
from commerce_ops.infrastructure.sqlite.repositories import (
    SQLiteMutationJournalRepository,
    SQLiteRevisionMetadataRepository,
)

_T0 = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
_MANIFEST = json.dumps({"schema_version": 1, "media": []}).encode("utf-8")

CATEGORY = "CAL"
PRODUCT_TYPE_KEY = "calzado-calcetin"
PRODUCT_ID = "pid-cal-0001"
PRODUCT_KEY = "cal-0001"


def _at(seconds: int = 0) -> dt.datetime:
    return _T0 + dt.timedelta(seconds=seconds)


def _fault() -> CommerceOpsError:
    return CommerceOpsError(
        "injected fault",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": "injected_fault"},
    )


def _product_json(product_key: str) -> bytes:
    return json.dumps(
        {"product_key": product_key, "title": "Calcetines algodón", "price": 5990},
        ensure_ascii=False,
    ).encode("utf-8")


def _snapshot(
    product_key: str = PRODUCT_KEY,
    revision_id: str = "rev-0001",
) -> RevisionSnapshot:
    return RevisionSnapshot(
        product_key=product_key,
        revision_id=revision_id,
        product_json=_product_json(product_key),
        media_manifest_json=_MANIFEST,
    )


def _context(
    *,
    actor: str = "alice",
    source: Source = Source.WEB,
    capabilities: tuple[Capability, ...] = (Capability.READ, Capability.PRODUCT_WRITE),
    request_id: str = "req-0001",
    idempotency_key: str | None = None,
    triggered_by: str | None = None,
) -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=source,
        capabilities=list(capabilities),
        request_id=request_id,
        idempotency_key=idempotency_key,
        triggered_by=triggered_by,
    )


def _core_product(product_key: str = PRODUCT_KEY) -> Product:
    style = Style(
        "style-id-1",
        "style-1",
        name="Estilo clasico",
        variants=[
            Variant("v-1", "NEGRO-42", legacy_key=True, status=ItemStatus.ACTIVE, dimensions=VariantDims(color="negro", size="m")),
            Variant("v-2", "NEGRO-40", legacy_key=True, status=ItemStatus.ACTIVE, dimensions=VariantDims(color="negro", size="l")),
        ],
    )
    return Product(
        product_id=PRODUCT_ID if product_key == PRODUCT_KEY else f"pid-{product_key}",
        product_key=product_key,
        product_type_key=PRODUCT_TYPE_KEY,
        adapter_version="1.0",
        legacy_key=True,
        name="Calcetines algodón",
        styles=[style],
    )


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


def _sku_variant(**overrides: object) -> SkuVariantRequest:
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


def _sku_request(
    *,
    product_key: str = PRODUCT_KEY,
    product_id: str = PRODUCT_ID,
    variants: list[SkuVariantRequest] | None = None,
    product_legacy_key: bool = True,
) -> SkuAllocationRequest:
    return SkuAllocationRequest(
        product_id=product_id,
        product_key=product_key,
        product_type_key=PRODUCT_TYPE_KEY,
        category_code=CATEGORY,
        variants=(
            variants
            if variants is not None
            else [
                _sku_variant(),
                _sku_variant(variant_id="v-2", variant_key="NEGRO-40", size="talla 40", size_code="40"),
            ]
        ),
        product_legacy_key=product_legacy_key,
    )


def _apply_request(
    *,
    mutation_id: str = "mut-0001",
    context: ExecutionContext | None = None,
    snapshot: RevisionSnapshot | None = None,
    product: Product | None = None,
    sku_request: SkuAllocationRequest | None = None,
    change_reason: str = "Aplicar producto",
) -> ProductApplyRequest:
    resolved_snapshot = snapshot if snapshot is not None else _snapshot()
    resolved_product = product if product is not None else _core_product(resolved_snapshot.product_key)
    resolved_sku = (
        sku_request
        if sku_request is not None
        else _sku_request(
            product_key=resolved_product.product_key,
            product_id=resolved_product.product_id,
        )
    )
    return ProductApplyRequest(
        mutation_id=mutation_id,
        context=context if context is not None else _context(),
        product=resolved_product,
        snapshot=resolved_snapshot,
        sku_request=resolved_sku,
        change_reason=change_reason,
    )


# ---------------------------------------------------------------- 最小测试替身


class _QueueClock:
    """显式确定性时钟：按队列逐次弹出 aware UTC 时间；意外多读即失败。"""

    def __init__(self, *values: dt.datetime) -> None:
        self._values = list(values)

    def now(self) -> dt.datetime:
        if not self._values:
            raise AssertionError("unexpected clock read during this execution path")
        return self._values.pop(0)


class _AllowGate:
    """允许全部写（门禁语义属 S1-05/executor 另一测试面）。"""

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        return None


class _DenyGate:
    """复刻真实 MaintenanceWriteGate 在维护只读下对 product.apply 的拒绝。"""

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        raise PermissionDeniedError(
            "operation is not allowed while the system is in maintenance read-only mode",
            details={"reason": "maintenance_read_only"},
        )


class _AllowProductPrecondition:
    def check(self, request: ProductApplyRequest, latest: RevisionMetadata | None) -> None:
        return None


# ---------------------------------------------------------------- 真实栈


@dataclass
class _Stack:
    tmp_path: Path
    paths: DataPaths
    database: SQLiteDatabase
    journal: SQLiteMutationJournalRepository
    metadata: SQLiteRevisionMetadataRepository
    audit: SQLiteAuditEventRepository
    uow: SQLiteMutationUnitOfWork
    sku_intents: SQLiteProductApplyIntentRepository
    files: RevisionFileRepository
    lock: GlobalWriteLock

    def product_apply_executor(self, clock: _QueueClock, *, gate=None) -> ProductApplyExecutor:
        return ProductApplyExecutor(
            write_lock=self.lock,
            maintenance_gate=gate if gate is not None else _AllowGate(),
            journal_repository=self.journal,
            intent_repository=self.uow,
            product_apply_intent_repository=self.sku_intents,
            revision_metadata_repository=self.metadata,
            snapshot_repository=self.files,
            unit_of_work=self.uow,
            precondition_checker=_AllowProductPrecondition(),
            clock=clock,
        )

    def recovery(self, clock: _QueueClock) -> MutationRecoveryService:
        return MutationRecoveryService(
            write_lock=self.lock,
            journal_repository=self.journal,
            intent_repository=self.uow,
            revision_metadata_repository=self.metadata,
            snapshot_repository=self.files,
            audit_event_repository=self.audit,
            recovery_unit_of_work=self.uow,
            clock=clock,
        )


@pytest.fixture
def stack(tmp_path) -> _Stack:
    data_root = tmp_path / "data-root"
    secrets_root = tmp_path / "secrets-root"
    config = RuntimeConfig(data_root=str(data_root), secrets_root=str(secrets_root))
    paths = DataPaths(config)
    paths.initialize()
    database = SQLiteDatabase(paths.db_path)
    # 当前尾版本预期：追加 migration 7/8（S3-03B/S3-03D）；migrations 1–6 保持冻结。
    assert database.migrate() == (1, 2, 3, 4, 5, 6, 7, 8)
    return _Stack(
        tmp_path=tmp_path,
        paths=paths,
        database=database,
        journal=SQLiteMutationJournalRepository(database),
        metadata=SQLiteRevisionMetadataRepository(database),
        audit=SQLiteAuditEventRepository(database),
        uow=SQLiteMutationUnitOfWork(database),
        sku_intents=SQLiteProductApplyIntentRepository(database),
        files=RevisionFileRepository(paths),
        lock=GlobalWriteLock(Path(paths.db_path + ".lock")),
    )


# ---------------------------------------------------------------- 故障注入工具


def _install_oneshot_error(monkeypatch, obj: object, name: str) -> None:
    original = getattr(obj, name)
    state = {"armed": True}

    def wrapper(*args, **kwargs):  # type: ignore[no-untyped-def]
        if state["armed"]:
            state["armed"] = False
            raise _fault()
        return original(*args, **kwargs)

    monkeypatch.setattr(obj, name, wrapper)


def _install_oneshot_sql_failure(monkeypatch, database: SQLiteDatabase, prefix: str) -> None:
    real_connect = database.connect
    state = {"armed": True}

    class _ProxyConnection:
        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn

        def __getattr__(self, name: str):  # type: ignore[no-untyped-def]
            return getattr(self._conn, name)

        def execute(self, sql: object, *parameters: object):  # type: ignore[no-untyped-def]
            if state["armed"] and isinstance(sql, str) and sql.lstrip().startswith(prefix):
                state["armed"] = False
                raise sqlite3.OperationalError("injected mid-transaction failure")
            return self._conn.execute(sql, *parameters)

    def failing_connect():  # type: ignore[no-untyped-def]
        return _ProxyConnection(real_connect())

    monkeypatch.setattr(database, "connect", failing_connect)


def _rows(db: SQLiteDatabase, sql: str, params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db.path, autocommit=True)
    try:
        conn.row_factory = sqlite3.Row
        return list(conn.execute(sql, params))
    finally:
        conn.close()


def _count(db: SQLiteDatabase, table: str) -> int:
    return len(_rows(db, f"SELECT 1 FROM {table}"))


def _pending(db: SQLiteDatabase) -> int:
    return len(_rows(db, "SELECT 1 FROM mutation_journal WHERE status = 'pending'"))


def _journal_status(db: SQLiteDatabase, mutation_id: str) -> MutationStatus:
    rows = _rows(db, "SELECT status FROM mutation_journal WHERE mutation_id = ?", (mutation_id,))
    return MutationStatus(str(rows[0]["status"]))


def _sku_numbers(db: SQLiteDatabase) -> set[int]:
    rows = _rows(db, "SELECT product_number FROM sku_product_allocations")
    return {int(r[0]) for r in rows}


def _assert_durable_product_apply(db: SQLiteDatabase, mutation_id: str = "mut-0001") -> None:
    """一个成功商品 Apply 的完整持久不变量：completed journal + 1 Revision +
    完成 Audit + SKU allocation + 全量 assignment + 计数器。"""
    assert _journal_status(db, mutation_id) is MutationStatus.COMPLETED
    assert _count(db, "product_revisions") == 1
    assert _count(db, "audit_events") == 1
    assert _count(db, "sku_product_allocations") == 1
    assert _count(db, "sku_assignments") == 2
    assert _sku_numbers(db) == {1}
    counters = _rows(db, "SELECT last_product_number FROM sku_counters")
    assert len(counters) == 1 and int(counters[0]["last_product_number"]) == 1
    assert _pending(db) == 0


# ================================================================ 维护只读门禁


def test_maintenance_read_only_denies_product_apply_on_real_stack(stack: _Stack) -> None:
    with pytest.raises(PermissionDeniedError) as exc:
        stack.product_apply_executor(_QueueClock(_at(10), _at(20)), gate=_DenyGate()).execute(
            _apply_request()
        )
    assert exc.value.details == {"reason": "maintenance_read_only"}
    assert _count(stack.database, "mutation_journal") == 0
    assert _count(stack.database, "sku_product_allocations") == 0
    assert _count(stack.database, "product_revisions") == 0
    # 恢复链路在只读期间不得发明新写入。
    summary = stack.recovery(_QueueClock()).recover_pending()
    assert summary.scanned == 0


# ================================================================ 中断点矩阵


def test_crash_before_pending_keeps_zero_observable_state(stack: _Stack, monkeypatch) -> None:
    _install_oneshot_sql_failure(monkeypatch, stack.database, "INSERT INTO mutation_intents")
    with pytest.raises(CommerceOpsError):
        stack.product_apply_executor(_QueueClock(_at(10), _at(20))).execute(_apply_request())
    assert _count(stack.database, "mutation_journal") == 0
    assert _count(stack.database, "mutation_intents") == 0
    assert _count(stack.database, "product_apply_intents") == 0
    summary = stack.recovery(_QueueClock()).recover_pending()
    assert summary.scanned == 0


def test_crash_after_pending_before_stage_lands_needs_review_without_skus(
    stack: _Stack, monkeypatch
) -> None:
    _install_oneshot_error(monkeypatch, stack.files, "stage")
    with pytest.raises(CommerceOpsError):
        stack.product_apply_executor(_QueueClock(_at(10), _at(20))).execute(_apply_request())
    assert _pending(stack.database) == 1
    assert _count(stack.database, "product_apply_intents") == 1
    summary = stack.recovery(_QueueClock(_at(30))).recover_pending()
    assert summary.scanned == 1
    item = summary.items[0]
    assert item.status is MutationRecoveryStatus.NEEDS_REVIEW
    assert item.reason_code == "staged_missing"
    assert _count(stack.database, "sku_product_allocations") == 0
    assert _count(stack.database, "product_revisions") == 0
    # 再次恢复不重处理。
    assert stack.recovery(_QueueClock()).recover_pending().scanned == 0


def test_crash_after_stage_before_promote_recovers_with_sku_fill(stack: _Stack, monkeypatch) -> None:
    _install_oneshot_error(monkeypatch, stack.files, "promote")
    with pytest.raises(CommerceOpsError):
        stack.product_apply_executor(_QueueClock(_at(10), _at(20))).execute(_apply_request())
    assert _pending(stack.database) == 1
    summary = stack.recovery(_QueueClock(_at(30))).recover_pending()
    assert summary.scanned == 1
    assert summary.items[0].status is MutationRecoveryStatus.COMPLETED
    assert summary.items[0].reason_code == "ready_to_commit"
    _assert_durable_product_apply(stack.database)
    # 权威 Revision 内容已落库（真实 Files promote）。
    from commerce_ops.application.contracts import RevisionSnapshot

    authority = stack.files.get(PRODUCT_KEY, "rev-0001")
    assert authority is not None
    assert isinstance(authority, RevisionSnapshot)
    assert authority.product_sha256 == _snapshot().product_sha256
    # 恢复幂等：重复 recover_pending 不再扫描。
    assert stack.recovery(_QueueClock()).recover_pending().scanned == 0


def test_crash_after_promote_before_finalize_recovers_without_double_promote(
    stack: _Stack, monkeypatch
) -> None:
    _install_oneshot_error(monkeypatch, stack.uow, "finalize_product_success")
    with pytest.raises(CommerceOpsError):
        stack.product_apply_executor(_QueueClock(_at(10), _at(20))).execute(_apply_request())
    assert _pending(stack.database) == 1
    summary = stack.recovery(_QueueClock(_at(30))).recover_pending()
    assert summary.items[0].status is MutationRecoveryStatus.COMPLETED
    assert summary.items[0].reason_code == "metadata_pending"
    _assert_durable_product_apply(stack.database)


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
def test_finalize_mid_transaction_failure_never_leaves_partial_state(
    stack: _Stack, monkeypatch, fail_prefix: str
) -> None:
    _install_oneshot_sql_failure(monkeypatch, stack.database, fail_prefix)
    with pytest.raises(CommerceOpsError):
        stack.product_apply_executor(_QueueClock(_at(10), _at(20))).execute(_apply_request())
    # 外部可观察状态恒为：journal 仍 pending、零 SKU/metadata/audit/计数器。
    assert _pending(stack.database) == 1
    assert _count(stack.database, "sku_product_allocations") == 0
    assert _count(stack.database, "sku_assignments") == 0
    assert _count(stack.database, "sku_counters") == 0
    assert _count(stack.database, "product_revisions") == 0
    assert _count(stack.database, "audit_events") == 0
    # 随后一次真实恢复收敛为新完整。
    summary = stack.recovery(_QueueClock(_at(30))).recover_pending()
    assert summary.items[0].status is MutationRecoveryStatus.COMPLETED
    _assert_durable_product_apply(stack.database)


def test_completed_apply_replay_is_idempotent_and_recovery_noop(stack: _Stack) -> None:
    executor = stack.product_apply_executor(_QueueClock(_at(10), _at(20)))
    request = _apply_request(context=_context(idempotency_key="ik-0001"))
    first = executor.execute(request)
    assert first.replayed is False
    _assert_durable_product_apply(stack.database)
    snapshots_before = _count(stack.database, "product_revisions")
    audits_before = _count(stack.database, "audit_events")
    skus_before = _count(stack.database, "sku_assignments")
    # 相同请求重放：返回同一完成结果且不增加任何计数。
    replay = executor.execute(request)
    assert replay.replayed is True
    assert replay.status is MutationStatus.COMPLETED
    assert replay.completed_at == first.completed_at
    assert _count(stack.database, "product_revisions") == snapshots_before
    assert _count(stack.database, "audit_events") == audits_before
    assert _count(stack.database, "sku_assignments") == skus_before
    assert _sku_numbers(stack.database) == {1}
    # 恢复不重处理 completed。
    assert stack.recovery(_QueueClock()).recover_pending().scanned == 0
    # 幂等键冲突：相同幂等键但不同 mutation → stable conflict。
    other = _apply_request(
        mutation_id="mut-0009",
        context=_context(idempotency_key="ik-0001"),
    )
    with pytest.raises(Exception) as exc:
        executor.execute(other)
    assert type(exc.value).__name__ == "IdempotencyConflictError"


def test_different_sku_basis_for_same_mutation_stably_conflicts(stack: _Stack) -> None:
    executor = stack.product_apply_executor(_QueueClock(_at(10), _at(20)))
    request = _apply_request(context=_context(idempotency_key="ik-0001"))
    executor.execute(request)
    tampered = _apply_request(
        mutation_id="mut-0001",
        context=_context(idempotency_key="ik-0001"),
        sku_request=_sku_request(
            variants=[
                _sku_variant(basis=_basis(color="rojo", color_code="ROJ")),
                _sku_variant(variant_id="v-2", variant_key="NEGRO-40", basis=_basis(color="rojo", color_code="ROJ", size="talla 40", size_code="40")),
            ]
        ),
    )
    with pytest.raises(ConflictError) as exc:
        executor.execute(tampered)
    assert exc.value.details == {"reason": "sku_request_mismatch"}
    assert _count(stack.database, "sku_assignments") == 2


def test_sku_conflict_during_recovery_marks_needs_review_without_overwrite(
    stack: _Stack, monkeypatch
) -> None:
    """外部（绕过 product apply）先行分配同一 Product：恢复不猜测不覆盖。"""
    _install_oneshot_error(monkeypatch, stack.uow, "finalize_product_success")
    with pytest.raises(CommerceOpsError):
        stack.product_apply_executor(_QueueClock(_at(10), _at(20))).execute(_apply_request())
    assert _pending(stack.database) == 1
    # 外部先用独立 SKU 仓库分配同一 Product（1 条 allocation + 2 assignment）。
    external = SQLiteSkuRegistryRepository(
        stack.database,
        clock=lambda: _at(1),
        write_guard=lambda: None,
    )
    external.allocate_batch(_sku_request())
    summary = stack.recovery(_QueueClock(_at(30), _at(31))).recover_pending()
    assert summary.items[0].status is MutationRecoveryStatus.NEEDS_REVIEW
    assert summary.items[0].reason_code == "recovery_processing_error"
    assert _count(stack.database, "sku_product_allocations") == 1  # 只有外部那一条
    assert _count(stack.database, "sku_assignments") == 2
    assert _count(stack.database, "product_revisions") == 0
    assert _journal_status(stack.database, "mut-0001") is MutationStatus.NEEDS_REVIEW


def test_corrupt_sku_intent_during_recovery_marks_needs_review(stack: _Stack, monkeypatch) -> None:
    _install_oneshot_error(monkeypatch, stack.uow, "finalize_product_success")
    with pytest.raises(CommerceOpsError):
        stack.product_apply_executor(_QueueClock(_at(10), _at(20))).execute(_apply_request())
    assert _pending(stack.database) == 1
    conn = sqlite3.connect(stack.database.path, autocommit=True)
    try:
        conn.execute("DROP TRIGGER product_apply_intents_no_update")
        conn.execute("DROP TRIGGER product_apply_intents_no_delete")
        conn.execute(
            "UPDATE product_apply_intents SET sku_request_json = ? WHERE mutation_id = ?",
            ("{\"product_key\":\"cal-0001\",\"variants\":[{\"bad\":true}]}", "mut-0001"),
        )
    finally:
        conn.close()
    summary = stack.recovery(_QueueClock(_at(30), _at(31))).recover_pending()
    assert summary.items[0].status is MutationRecoveryStatus.NEEDS_REVIEW
    assert summary.items[0].reason_code == "recovery_processing_error"
    assert _count(stack.database, "sku_product_allocations") == 0
    assert _journal_status(stack.database, "mut-0001") is MutationStatus.NEEDS_REVIEW


def test_second_product_of_same_category_gets_contiguous_number(stack: _Stack) -> None:
    executor = stack.product_apply_executor(_QueueClock(_at(10), _at(20), _at(30), _at(40)))
    first = executor.execute(_apply_request())
    assert first.allocation is not None and first.allocation.product_number == 1
    second_request = _apply_request(
        mutation_id="mut-0002",
        context=_context(idempotency_key="ik-0002"),
        snapshot=_snapshot(product_key="cal-0002", revision_id="rev-0002"),
    )
    second = executor.execute(second_request)
    assert second.allocation is not None and second.allocation.product_number == 2
    assert second.allocation.assignments[0].internal_sku.startswith("CAL-0002-")
    assert _sku_numbers(stack.database) == {1, 2}
    assert _pending(stack.database) == 0


def test_concurrent_same_product_only_one_completes(stack: _Stack) -> None:
    """真实全局写锁下两个线程对同一 Product 的首次 Apply：一方完成、另一方
    latest_revision_exists 稳定冲突，零半写（SKU 只有一份）。

    每个线程使用指向同一锁文件的独立 GlobalWriteLock 实例（同一实例并发再进入
    属编程错误），模拟跨进程竞争。"""
    outcomes: list[str] = []
    lock_path = Path(str(stack.paths.db_path) + ".lock")

    def runner(mutation_id: str, revision_id: str, idempotency_key: str) -> None:
        try:
            executor = ProductApplyExecutor(
                write_lock=GlobalWriteLock(lock_path),
                maintenance_gate=_AllowGate(),
                journal_repository=stack.journal,
                intent_repository=stack.uow,
                product_apply_intent_repository=stack.sku_intents,
                revision_metadata_repository=stack.metadata,
                snapshot_repository=stack.files,
                unit_of_work=stack.uow,
                precondition_checker=_AllowProductPrecondition(),
                clock=_QueueClock(_at(10), _at(20)),
            )
            request = _apply_request(
                mutation_id=mutation_id,
                context=_context(idempotency_key=idempotency_key),
                snapshot=_snapshot(revision_id=revision_id),
            )
            result = executor.execute(request)
            outcomes.append("ok" if result.status is MutationStatus.COMPLETED else "other")
        except ConflictError:
            outcomes.append("conflict")

    threads = [
        threading.Thread(target=runner, args=("mut-a-1", "rev-a-1", "ik-a-1")),
        threading.Thread(target=runner, args=("mut-a-2", "rev-a-2", "ik-a-2")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert sorted(outcomes) == ["conflict", "ok"]
    assert _count(stack.database, "sku_product_allocations") == 1
    assert _count(stack.database, "sku_assignments") == 2
    assert _count(stack.database, "product_revisions") == 1
    assert _count(stack.database, "sku_counters") == 1
    assert int(_rows(stack.database, "SELECT last_product_number FROM sku_counters")[0][0]) == 1
    # 只有一个完成者（无半写残留 journal）。
    rows = _rows(stack.database, "SELECT mutation_id, status FROM mutation_journal")
    assert len(rows) == 1
    assert str(rows[0]["status"]) == "completed"
    assert str(rows[0]["mutation_id"]) in ("mut-a-1", "mut-a-2")
    assert _pending(stack.database) == 0
