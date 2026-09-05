"""SQLiteMutationUnitOfWork 初始 Hero intent 持久化测试（S3-03D1B2）。

覆盖（真实 tmp_path SQLite；确定性小规模故障注入，无 fuzz）：

- ``SQLiteMutationUnitOfWork.create_product_pending`` 接受可选
  ``InitialHeroVersionIntent``：非 None 时与 Mutation intent / pending journal /
  SKU intent 在**同一 BEGIN IMMEDIATE 事务**保存 canonical Hero intent
  （``product_initial_hero_intents``），任一写边界注入失败整体回滚（不留下单侧
  记录）；None 保持既有普通 Product Apply / V1 迁移行为（零 Hero 业务行）。
  写入前（连接数据库前、零 IO）先做输入一致性校验：intent / SKU request /
  Hero intent 的 product_key 三者一致且 Hero bindings 与 SKU request 的完整
  Variant 集合完全一致（无缺失/额外/重复）——输入不一致抛稳定
  ``InvalidArgumentError``（不回显动态值），零写入（不落库成无法 finalize 的
  pending 记录）。
- ``SQLiteProductApplyIntentRepository`` 同时满足 ``ProductApplyHeroIntentRepository``
  runtime Protocol：``get_hero_intent`` 按 mutation_id 严格读取 canonical Hero
  intent（不存在返回 None；损坏、非 canonical、缺失配对关系全部 fail-closed 为
  稳定 ConfigurationError，公开错误不回显动态值）。
- ``finalize_product_success``：带 Hero intent 时在既有同一事务内从持久
  ``MutationIntent.actor`` 与显式 ``completed_at`` 构造 DRAFT Hero Version、写入
  每个活动 Variant 恰好一条 ``sort_order=0`` 的绑定并提交为 READY；Hero 绑定与
  持久 SKU request 的完整 Variant 集合完全一致；任一 Hero 写入/校验失败（含
  预存在漂移行）时 SKU / Revision metadata / Audit / journal completed 与 Hero
  全部整体回滚。
- ``resume_success`` Product Apply 分支：同一恢复事务创建或**严格核对** READY
  Hero Version——既有 Hero 行只允许与确定性预期逐字段完全一致（缺失、多余、损坏
  或任何漂移 fail-closed，不覆盖、不猜测、不重复创建）。
- 普通无 Hero Product Apply 不新增三张 Hero 表的业务行；普通 ``finalize_success``
  不能完成带 Hero intent 的 pending（fail-closed）。

本测试只用 tmp_path SQLite（显式迁移）与 threading 标准库；不读取或写入任何正式
data root / workspace / state / secrets / 日志 / 媒体文件。
"""

from __future__ import annotations

import datetime as dt
import sqlite3

import pytest

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidArgumentError,
    MutationJournalRecord,
    MutationStatus,
    RevisionMetadata,
    Source,
    StagedRevisionArtifact,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    InvalidStateError,
)
from commerce_ops.application.mutation import MutationIntent, build_completion_audit_event
from commerce_ops.application.product import (
    HeroVersionBinding,
    InitialHeroVersionIntent,
    ProductApplyHeroIntentRepository,
    ProductApplyIntentRepository,
    ProductApplyUnitOfWork,
    SkuAllocationRequest,
    SkuAllocationResult,
    SkuGenerationBasis,
    SkuVariantRequest,
    decode_initial_hero_version_intent,
    derive_hero_version_name_key,
    encode_initial_hero_version_intent,
)
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteMutationUnitOfWork,
    SQLiteProductApplyIntentRepository,
)
from commerce_ops.infrastructure.sqlite.repositories import SQLiteRevisionMetadataRepository
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository

_SHA_A = "a" * 64
_SHA_B = "b" * 64
CATEGORY = "CAL"
PRODUCT_TYPE_KEY = "calzado-calcetin"
PRODUCT_ID = "pid-cal-0001"
PRODUCT_KEY = "cal-0001"
VERSION_NAME = "首版主图"
NAME_KEY = VERSION_NAME.casefold()

# 三张 Hero 表（migration 8）。
_HERO_INTENT_TABLE = "product_initial_hero_intents"
_HERO_VERSION_TABLE = "hero_versions"
_HERO_BINDING_TABLE = "hero_version_bindings"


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


def _hero_binding(variant_id: str, sha256: str) -> HeroVersionBinding:
    return HeroVersionBinding(variant_id=variant_id, sha256=sha256)


def _hero_intent(**overrides: object) -> InitialHeroVersionIntent:
    defaults: dict[str, object] = {
        "hero_version_id": "hv-0001",
        "product_key": PRODUCT_KEY,
        "version_name": VERSION_NAME,
        "bindings": (_hero_binding("v-1", _SHA_A), _hero_binding("v-2", _SHA_B)),
    }
    defaults.update(overrides)
    return InitialHeroVersionIntent(**defaults)  # type: ignore[arg-type]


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


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "hero-apply.db")


def _migrated_database(db_path: str) -> SQLiteDatabase:
    database = SQLiteDatabase(db_path)
    database.migrate()
    return database


def _seed_pending(
    database: SQLiteDatabase,
    *,
    hero_intent: InitialHeroVersionIntent | None = None,
    sku_request: SkuAllocationRequest | None = None,
    intent: MutationIntent | None = None,
    journal: MutationJournalRecord | None = None,
) -> SQLiteMutationUnitOfWork:
    """用 create_product_pending 预置一条（可选带 Hero intent 的）pending 记录。"""
    uow = SQLiteMutationUnitOfWork(database)
    intent = intent if intent is not None else _intent()
    journal = journal if journal is not None else _journal()
    artifact = _artifact()
    request = sku_request if sku_request is not None else _request()
    pending = uow.create_product_pending(
        intent, journal, artifact, request, hero_intent=hero_intent
    )
    assert pending == journal
    return uow


def _select(db_path: str, sql: str, params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        conn.row_factory = sqlite3.Row
        return list(conn.execute(sql, params))
    finally:
        conn.close()


def _raw(db_path: str, *, foreign_keys: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.row_factory = sqlite3.Row
    if foreign_keys:
        conn.execute("PRAGMA foreign_keys = ON")
    return conn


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


def _drop_table_triggers(db_path: str, table: str) -> None:
    """只出现在测试里：删除目标表全部 trigger（绕过 immutable 行防护装配漂移态）。"""
    conn = _raw(db_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = ?",
            (table,),
        ).fetchall()
        for row in rows:
            conn.execute(f"DROP TRIGGER {row['name']}")
    finally:
        conn.close()


# ---------------------------------------------------------------- 种子行辅助（直接装配）

_TIMESTAMP = "2026-01-01T00:00:10.000000+00:00"


def _insert_ready_hero(
    db_path: str,
    *,
    mutation_id: str = "mut-0001",
    hero_intent: InitialHeroVersionIntent | None = None,
    created_by: str = "alice",
    created_at: str = _TIMESTAMP,
    updated_at: str | None = None,
    status: str = "ready",
    bindings: tuple[tuple[str, str], ...] | None = None,
    version_name: str | None = None,
    name_key: str | None = None,
    product_key: str = PRODUCT_KEY,
) -> None:
    """直接向 hero_versions/hero_version_bindings 装配（先 DRAFT+绑定再 READY）。

    ``updated_at`` 缺省时等于 ``created_at``（满足 CHECK updated_at >= created_at；
    需要漂移时间时显式传入）。
    """
    intent = hero_intent if hero_intent is not None else _hero_intent()
    resolved_version_name = version_name if version_name is not None else intent.version_name
    resolved_name_key = name_key if name_key is not None else derive_hero_version_name_key(
        resolved_version_name
    )
    resolved_updated_at = updated_at if updated_at is not None else created_at
    resolved_bindings = (
        bindings
        if bindings is not None
        else tuple((b.variant_id, b.sha256) for b in intent.bindings)
    )
    conn = _raw(db_path, foreign_keys=True)
    try:
        conn.execute(
            "INSERT INTO hero_versions (hero_version_id, product_key, version_name,"
            " name_key, source_mutation_id, status, created_by, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, 'draft', ?, ?, ?)",
            (
                intent.hero_version_id,
                product_key,
                resolved_version_name,
                resolved_name_key,
                mutation_id,
                created_by,
                created_at,
                created_at,
            ),
        )
        for variant_id, media_sha256 in resolved_bindings:
            conn.execute(
                "INSERT INTO hero_version_bindings (hero_version_id, variant_id,"
                " sort_order, media_sha256, created_at) VALUES (?, ?, 0, ?, ?)",
                (intent.hero_version_id, variant_id, media_sha256, created_at),
            )
        if status == "ready":
            conn.execute(
                "UPDATE hero_versions SET status = 'ready', updated_at = ?"
                " WHERE hero_version_id = ?",
                (resolved_updated_at, intent.hero_version_id),
            )
    finally:
        conn.close()


def _drop_hero_intent_row(db_path: str, mutation_id: str = "mut-0001") -> None:
    """测试专用：删除 immutable product_initial_hero_intents 行（装配漂移态）。"""
    _drop_table_triggers(db_path, _HERO_INTENT_TABLE)
    conn = _raw(db_path)
    try:
        conn.execute(
            "DELETE FROM product_initial_hero_intents WHERE mutation_id = ?", (mutation_id,)
        )
    finally:
        conn.close()


def _drop_sku_intent_row(db_path: str, mutation_id: str = "mut-0001") -> None:
    """测试专用：删除 immutable product_apply_intents 行（装配漂移态）。"""
    _drop_table_triggers(db_path, "product_apply_intents")
    conn = _raw(db_path)
    try:
        conn.execute(
            "DELETE FROM product_apply_intents WHERE mutation_id = ?", (mutation_id,)
        )
    finally:
        conn.close()


# ================================================================ Protocol / 公共面


def test_uow_and_repo_satisfy_hero_ports(db_path) -> None:
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    repo = SQLiteProductApplyIntentRepository(database)
    # 同一仓储对象同时满足 SKU 与 Hero 两个 Product Apply intent 读取 Port。
    assert isinstance(uow, ProductApplyUnitOfWork)
    assert isinstance(repo, ProductApplyIntentRepository)
    assert isinstance(repo, ProductApplyHeroIntentRepository)
    assert repo.get_hero_intent is not None
    # create_product_pending 的可选 Hero 透传（默认 None 保持既有调用形状）。
    import inspect

    parameters = inspect.signature(uow.create_product_pending).parameters
    assert "hero_intent" in parameters
    assert parameters["hero_intent"].default is None


def test_unmigrated_database_fails_closed(db_path) -> None:
    database = SQLiteDatabase(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    with pytest.raises(CommerceOpsError) as exc:
        uow.create_product_pending(_intent(), _journal(), _artifact(), _request(), hero_intent=_hero_intent())
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "schema_not_initialized"}


# ================================================================ create_product_pending


def test_create_product_pending_with_hero_persists_canonical_hero_intent(db_path) -> None:
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    hero_intent = _hero_intent()
    _seed_pending(database, hero_intent=hero_intent)
    # Hero intent 行以 canonical JSON 保存（与 SKU intent 同一纪律）。
    rows = _select(
        db_path,
        "SELECT mutation_id, hero_intent_json FROM product_initial_hero_intents"
        " WHERE mutation_id = ?",
        ("mut-0001",),
    )
    assert len(rows) == 1
    assert str(rows[0]["hero_intent_json"]) == encode_initial_hero_version_intent(hero_intent)
    # 读取侧完整解码 roundtrip。
    repo = SQLiteProductApplyIntentRepository(database)
    assert repo.get_hero_intent("mut-0001") == hero_intent
    # pending 阶段不产生版本/绑定业务行（READY 只在 finalize/resume 同事务提交）。
    assert _count(db_path, _HERO_VERSION_TABLE) == 0
    assert _count(db_path, _HERO_BINDING_TABLE) == 0
    assert _count(db_path, "mutation_journal") == 1
    assert _count(db_path, "mutation_intents") == 1
    assert _count(db_path, "product_apply_intents") == 1


def test_create_product_pending_without_hero_writes_no_hero_rows(db_path) -> None:
    database = _migrated_database(db_path)
    _seed_pending(database, hero_intent=None)
    # 普通（无 Hero）Product Apply：三张 Hero 表一律零业务行。
    assert _count(db_path, _HERO_INTENT_TABLE) == 0
    assert _count(db_path, _HERO_VERSION_TABLE) == 0
    assert _count(db_path, _HERO_BINDING_TABLE) == 0
    assert SQLiteProductApplyIntentRepository(database).get_hero_intent("mut-0001") is None


def test_create_product_pending_rejects_invalid_hero_intent(db_path) -> None:
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    with pytest.raises(InvalidArgumentError) as exc:
        uow.create_product_pending(
            _intent(), _journal(), _artifact(), _request(), hero_intent=object()  # type: ignore[arg-type]
        )
    assert exc.value.details == {"field": "hero_intent", "reason": "invalid_type"}
    assert _count(db_path, _HERO_INTENT_TABLE) == 0


def _assert_pending_tables_zero(db_path: str) -> None:
    """输入一致性校验失败必须发生在任何持久化之前：pending 四联全部为零。"""
    assert _count(db_path, "mutation_journal") == 0
    assert _count(db_path, "mutation_intents") == 0
    assert _count(db_path, "product_apply_intents") == 0
    assert _count(db_path, _HERO_INTENT_TABLE) == 0


def test_create_product_pending_rejects_inconsistent_product_keys_before_write(db_path) -> None:
    """写入前输入一致性：Hero intent 存在时 intent / SKU request / Hero intent 的
    product_key 必须三者一致——任一不一致抛稳定 InvalidArgumentError 且零写入
    （不得伪装成 corrupt_stored_record、不回显动态值）。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    # SKU request 的 product_key 与 Mutation intent 不一致。
    with pytest.raises(InvalidArgumentError) as exc:
        uow.create_product_pending(
            _intent(),
            _journal(),
            _artifact(),
            _request(product_id="pid-cal-0002", product_key="cal-0002"),
            hero_intent=_hero_intent(),
        )
    assert exc.value.details == {"field": "sku_request", "reason": "product_key_mismatch"}
    _assert_pending_tables_zero(db_path)
    # Hero intent 的 product_key 与 Mutation intent 不一致。
    with pytest.raises(InvalidArgumentError) as exc:
        uow.create_product_pending(
            _intent(),
            _journal(),
            _artifact(),
            _request(),
            hero_intent=_hero_intent(product_key="cal-0002"),
        )
    assert exc.value.details == {"field": "hero_intent", "reason": "product_key_mismatch"}
    _assert_pending_tables_zero(db_path)


@pytest.mark.parametrize(
    ("case_id", "bindings"),
    [
        # 缺少 Variant：SKU 有 v-1/v-2 而 Hero 只绑 v-1。
        ("missing_variant", (_hero_binding("v-1", _SHA_A),)),
        # 额外 Variant：Hero 多绑 SKU 之外的 v-9。
        (
            "extra_variant",
            (
                _hero_binding("v-1", _SHA_A),
                _hero_binding("v-2", _SHA_B),
                _hero_binding("v-9", _SHA_A),
            ),
        ),
        # 重复绑定：同一 Variant 出现两次（DTO 允许构造，UoW 必须拒绝）。
        (
            "duplicate_variant",
            (
                _hero_binding("v-1", _SHA_A),
                _hero_binding("v-1", _SHA_B),
                _hero_binding("v-2", _SHA_B),
            ),
        ),
    ],
)
def test_create_product_pending_rejects_nonmatching_hero_binding_coverage(
    db_path, case_id: str, bindings: tuple[HeroVersionBinding, ...]
) -> None:
    """写入前输入一致性：Hero bindings 的 variant_id 集合必须与 SKU request 的完整
    Variant 集合完全一致（无缺失、额外、重复）——不一致抛稳定 InvalidArgumentError
    且四联零写入（不落库成无法 finalize 的 pending）。"""
    del case_id
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    with pytest.raises(InvalidArgumentError) as exc:
        uow.create_product_pending(
            _intent(),
            _journal(),
            _artifact(),
            _request(),
            hero_intent=_hero_intent(bindings=bindings),
        )
    assert exc.value.details == {"field": "hero_intent", "reason": "variant_coverage_mismatch"}
    _assert_pending_tables_zero(db_path)
    rendered = f"{exc.value}"
    assert "v-9" not in rendered and "v-1" not in rendered


def test_create_product_pending_hero_without_sku_request_rejected_before_write(db_path) -> None:
    """Hero intent 只能随 Product Apply SKU intent 持久化：缺 SKU request 时
    写入前稳定拒绝且零写入。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    with pytest.raises(InvalidArgumentError) as exc:
        uow.create_product_pending(
            _intent(), _journal(), _artifact(), None, hero_intent=_hero_intent()  # type: ignore[arg-type]
        )
    assert exc.value.details == {"field": "sku_request", "reason": "missing"}
    _assert_pending_tables_zero(db_path)


@pytest.mark.parametrize(
    "fail_prefix",
    [
        "INSERT INTO mutation_journal",
        "INSERT INTO mutation_intents",
        "INSERT INTO product_apply_intents",
        "INSERT INTO product_initial_hero_intents",
    ],
)
def test_create_product_pending_with_hero_mid_transaction_failure_rolls_back_everything(
    db_path, monkeypatch, fail_prefix: str
) -> None:
    database = _migrated_database(db_path)
    _install_oneshot_sql_failure(monkeypatch, database, fail_prefix)
    uow = SQLiteMutationUnitOfWork(database)
    with pytest.raises(CommerceOpsError):
        uow.create_product_pending(
            _intent(), _journal(), _artifact(), _request(), hero_intent=_hero_intent()
        )
    # 单侧记录不允许存在：journal / intent / SKU intent / Hero intent 全部为零。
    assert _count(db_path, "mutation_journal") == 0
    assert _count(db_path, "mutation_intents") == 0
    assert _count(db_path, "product_apply_intents") == 0
    assert _count(db_path, _HERO_INTENT_TABLE) == 0


# ================================================================ get_hero_intent


def test_get_hero_intent_missing_returns_none(db_path) -> None:
    database = _migrated_database(db_path)
    repo = SQLiteProductApplyIntentRepository(database)
    assert repo.get_hero_intent("nope") is None


def test_get_hero_intent_on_plain_product_apply_returns_none(db_path) -> None:
    database = _migrated_database(db_path)
    _seed_pending(database, hero_intent=None)
    assert SQLiteProductApplyIntentRepository(database).get_hero_intent("mut-0001") is None


@pytest.mark.parametrize(
    ("case_id", "document"),
    [
        ("object_bindings", '{"hero_version_id":"hv-1","product_key":"cal-0001",'
                            '"version_name":"首版主图","bindings":{"variant_id":"v-1",'
                            '"sha256":"' + "a" * 64 + '"}}'),
        ("missing_bindings", '{"hero_version_id":"hv-1","product_key":"cal-0001",'
                              '"version_name":"首版主图"}'),
        ("unknown_key", '{"hero_version_id":"hv-1","product_key":"cal-0001",'
                        '"version_name":"首版主图","bindings":[],"extra":1}'),
        ("trailing_space", '{"hero_version_id":"hv-1","product_key":"cal-0001",'
                           '"version_name":"首版主图","bindings":[]} '),
        ("duplicate_key", '{"hero_version_id":"hv-1","hero_version_id":"hv-2",'
                          '"product_key":"cal-0001","version_name":"首版主图","bindings":[]}'),
    ],
)
def test_get_hero_intent_corrupt_or_noncanonical_row_fails_closed(
    db_path, case_id: str, document: str
) -> None:
    del case_id
    database = _migrated_database(db_path)
    _seed_pending(database, hero_intent=_hero_intent())
    _drop_table_triggers(db_path, _HERO_INTENT_TABLE)
    conn = _raw(db_path)
    try:
        conn.execute(
            "UPDATE product_initial_hero_intents SET hero_intent_json = ? WHERE mutation_id = ?",
            (document, "mut-0001"),
        )
    finally:
        conn.close()
    repo = SQLiteProductApplyIntentRepository(database)
    with pytest.raises(ConfigurationError) as exc:
        repo.get_hero_intent("mut-0001")
    assert exc.value.details == {"reason": "corrupt_stored_record"}
    rendered = f"{exc.value}"
    assert "mut-0001" not in rendered
    assert "hv-0001" not in rendered


def test_get_hero_intent_missing_pairing_fails_closed(db_path) -> None:
    """Hero intent 行存在但其 immutable mutation intent / SKU intent 配对缺失
    （绕过 trigger 的漂移态）：fail-closed，不返回半配对结果。"""
    database = _migrated_database(db_path)
    _seed_pending(database, hero_intent=_hero_intent())
    # 删除 sku intent 行（配对缺失）。
    _drop_sku_intent_row(db_path)
    with pytest.raises(ConfigurationError) as exc:
        SQLiteProductApplyIntentRepository(database).get_hero_intent("mut-0001")
    assert exc.value.details == {"reason": "corrupt_stored_record"}
    # 删除 mutation intent 行（FK 外键在普通连接不强制，绕过 trigger 后可达）。
    _drop_hero_intent_row(db_path)
    _drop_table_triggers(db_path, "mutation_intents")
    conn = _raw(db_path)
    try:
        conn.execute(
            "DELETE FROM mutation_intents WHERE mutation_id = ?", ("mut-0001",)
        )
    finally:
        conn.close()
    conn = _raw(db_path)
    try:
        conn.execute(
            "INSERT INTO product_initial_hero_intents (mutation_id, hero_intent_json)"
            " VALUES (?, ?)",
            ("mut-0001", encode_initial_hero_version_intent(_hero_intent())),
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc:
        SQLiteProductApplyIntentRepository(database).get_hero_intent("mut-0001")
    assert exc.value.details == {"reason": "corrupt_stored_record"}


# ================================================================ finalize_product_success


def test_finalize_product_success_commits_ready_hero_version(db_path) -> None:
    """正常 finalize：同一事务内从持久 actor + 显式 completed_at 构造 DRAFT Hero
    Version、写入每个活动 Variant 恰好一条 sort_order=0 的绑定并提交为 READY。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent(context=_context(actor="alice"))
    journal = _journal()
    hero_intent = _hero_intent()
    sku_request = _request()
    uow.create_product_pending(intent, journal, _artifact(), sku_request, hero_intent=hero_intent)
    completed_at = _at(10)
    completed, allocation = uow.finalize_product_success(
        _metadata(intent, journal), _audit(intent, journal), completed_at
    )
    assert completed.status is MutationStatus.COMPLETED
    assert completed.completed_at == completed_at
    assert isinstance(allocation, SkuAllocationResult)
    assert allocation.product_key == PRODUCT_KEY
    assert len(allocation.assignments) == 2
    # READY 版本行：身份/名称/来源 mutation/创建审计全部来自持久数据。
    versions = _select(
        db_path,
        "SELECT hero_version_id, product_key, version_name, name_key,"
        " source_mutation_id, status, created_by, created_at, updated_at"
        " FROM hero_versions",
    )
    assert len(versions) == 1
    row = versions[0]
    assert str(row["hero_version_id"]) == "hv-0001"
    assert str(row["product_key"]) == PRODUCT_KEY
    assert str(row["version_name"]) == VERSION_NAME
    assert str(row["name_key"]) == NAME_KEY
    assert str(row["source_mutation_id"]) == "mut-0001"
    assert str(row["status"]) == "ready"
    # created_by 必须来自持久 MutationIntent.actor，created_at/updated_at 必须等于
    # 执行器传入的同一个显式 completed_at（Repository 不另读时钟）。
    assert str(row["created_by"]) == "alice"
    assert str(row["created_at"]) == "2026-01-01T00:00:10.000000+00:00"
    assert str(row["updated_at"]) == "2026-01-01T00:00:10.000000+00:00"
    # 绑定：每个活动 Variant 恰好一条，sort_order 固定 0，created_at == completed_at。
    bindings = _select(
        db_path,
        "SELECT variant_id, sort_order, media_sha256, created_at"
        " FROM hero_version_bindings ORDER BY variant_id",
    )
    assert [(str(b["variant_id"]), int(b["sort_order"])) for b in bindings] == [("v-1", 0), ("v-2", 0)]
    assert str(bindings[0]["media_sha256"]) == _SHA_A
    assert str(bindings[1]["media_sha256"]) == _SHA_B
    assert all(str(b["created_at"]) == "2026-01-01T00:00:10.000000+00:00" for b in bindings)
    # 其余 Product Apply 持久不变量不变。
    assert _count(db_path, "sku_product_allocations") == 1
    assert _count(db_path, "sku_assignments") == 2
    assert _count(db_path, "product_revisions") == 1
    assert _count(db_path, "audit_events") == 1
    assert _count(db_path, _HERO_INTENT_TABLE) == 1
    assert _pending_count(db_path) == 0


def test_finalize_product_success_created_by_uses_persisted_actor(db_path) -> None:
    """created_by 只能来自持久 mutation_intents.actor（而非任何调用方参数）。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent(context=_context(actor="sistemas@example.com"))
    journal = _journal()
    uow.create_product_pending(
        intent, journal, _artifact(), _request(), hero_intent=_hero_intent()
    )
    uow.finalize_product_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    rows = _select(db_path, "SELECT created_by FROM hero_versions")
    assert str(rows[0]["created_by"]) == "sistemas@example.com"


def test_finalize_product_success_hero_bindings_equal_sku_variant_set(db_path) -> None:
    """Hero 绑定必须与持久 SKU request 的完整 Variant 集合完全一致。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    sku_request = _request(
        variants=[
            _variant(),
            _variant(variant_id="v-2", variant_key="NEGRO-40", size="talla 40", size_code="40"),
        ]
    )
    hero_intent = _hero_intent()
    uow.create_product_pending(intent, journal, _artifact(), sku_request, hero_intent=hero_intent)
    uow.finalize_product_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    rows = _select(db_path, "SELECT variant_id FROM hero_version_bindings")
    assert sorted(str(r["variant_id"]) for r in rows) == ["v-1", "v-2"]


def test_finalize_product_success_without_hero_writes_no_hero_rows(db_path) -> None:
    """普通无 Hero Product Apply 不新增三张 Hero 表的业务行。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(intent, journal, _artifact(), _request())
    uow.finalize_product_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    assert _count(db_path, _HERO_INTENT_TABLE) == 0
    assert _count(db_path, _HERO_VERSION_TABLE) == 0
    assert _count(db_path, _HERO_BINDING_TABLE) == 0
    assert SQLiteProductApplyIntentRepository(database).get_hero_intent("mut-0001") is None


@pytest.mark.parametrize(
    "fail_prefix",
    [
        "INSERT INTO hero_versions",
        "INSERT INTO hero_version_bindings",
        "UPDATE hero_versions",
    ],
)
def test_finalize_product_success_hero_mid_transaction_failure_rolls_back_everything(
    db_path, monkeypatch, fail_prefix: str
) -> None:
    """Hero 写入边界失败时 SKU / metadata / audit / journal 与 Hero 全部整体回滚。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(
        intent, journal, _artifact(), _request(), hero_intent=_hero_intent()
    )
    _install_oneshot_sql_failure(monkeypatch, database, fail_prefix)
    with pytest.raises(CommerceOpsError):
        uow.finalize_product_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    # 外部可观察状态恒为零半态：Hero/SKU/计数器/metadata/audit 全部回滚。
    assert _count(db_path, _HERO_INTENT_TABLE) == 1  # pending intent 保留（immutable）
    assert _count(db_path, _HERO_VERSION_TABLE) == 0
    assert _count(db_path, _HERO_BINDING_TABLE) == 0
    assert _count(db_path, "sku_product_allocations") == 0
    assert _count(db_path, "sku_assignments") == 0
    assert _count(db_path, "sku_counters") == 0
    assert _count(db_path, "product_revisions") == 0
    assert _count(db_path, "audit_events") == 0
    assert _pending_count(db_path) == 1


def test_finalize_product_success_with_pre_existing_hero_version_conflicts(db_path) -> None:
    """正常 finalize 发现该 mutation 已有 Hero Version（漂移）：fail-closed 不覆盖，
    SKU/metadata/audit/journal 全部回滚，既有行原样保留。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(
        intent, journal, _artifact(), _request(), hero_intent=_hero_intent()
    )
    # 直接装配一条（匹配预期值的）READY Hero 行 —— 正常 finalize 仍是漂移。
    _insert_ready_hero(db_path, hero_intent=_hero_intent())
    with pytest.raises(ConflictError) as exc:
        uow.finalize_product_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    assert exc.value.details == {"reason": "hero_version_already_exists"}
    # 不覆盖、不重复创建：既有一行保留；其余写全部回滚。
    assert _count(db_path, _HERO_VERSION_TABLE) == 1
    assert _count(db_path, _HERO_BINDING_TABLE) == 2
    assert _count(db_path, "sku_product_allocations") == 0
    assert _count(db_path, "product_revisions") == 0
    assert _count(db_path, "audit_events") == 0
    assert _pending_count(db_path) == 1


def test_finalize_product_success_hero_version_without_intent_conflicts(db_path) -> None:
    """finalize 发现 READY Hero 行存在但其 Hero intent 行缺失（配对漂移）：fail-closed。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(
        intent, journal, _artifact(), _request(), hero_intent=_hero_intent()
    )
    _insert_ready_hero(db_path, hero_intent=_hero_intent())
    _drop_hero_intent_row(db_path)
    with pytest.raises(ConflictError) as exc:
        uow.finalize_product_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    assert exc.value.details == {"reason": "hero_version_without_intent"}
    assert _count(db_path, _HERO_VERSION_TABLE) == 1
    assert _count(db_path, "sku_product_allocations") == 0
    assert _pending_count(db_path) == 1


def test_finalize_product_success_hero_vs_sku_pairing_drift_fails_closed(db_path) -> None:
    """持久 Hero intent 与持久 SKU request 的 Variant 集合不一致（绕过 trigger 的
    配对漂移）：fail-closed（corrupt_stored_record），不猜测、不写入。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(
        intent, journal, _artifact(), _request(), hero_intent=_hero_intent()
    )
    # 改写 SKU intent 为不同 Variant 集合（合法 decode 但集合漂移）。
    _drop_sku_intent_row(db_path)
    conn = _raw(db_path)
    try:
        from commerce_ops.application.product import encode_sku_allocation_request

        drifted = _request(variants=[_variant(variant_id="v-9", variant_key="OTRO")])
        conn.execute(
            "INSERT INTO product_apply_intents (mutation_id, sku_request_json) VALUES (?, ?)",
            ("mut-0001", encode_sku_allocation_request(drifted)),
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc:
        uow.finalize_product_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    assert exc.value.details == {"reason": "corrupt_stored_record"}
    assert _count(db_path, _HERO_VERSION_TABLE) == 0
    assert _count(db_path, "sku_product_allocations") == 0
    assert _count(db_path, "product_revisions") == 0
    assert _pending_count(db_path) == 1


def test_ordinary_finalize_rejects_pending_with_dangling_hero_intent(db_path) -> None:
    """普通 finalize 不能完成带 Hero intent 的 pending（即使 SKU intent 行被外部
    移除）：fail-closed，不产生无 SKU/Hero 语义的 completed Product。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(
        intent, journal, _artifact(), _request(), hero_intent=_hero_intent()
    )
    _drop_sku_intent_row(db_path)
    with pytest.raises(ConflictError) as exc:
        uow.finalize_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    assert exc.value.details == {"reason": "hero_intent_present"}
    assert _count(db_path, "product_revisions") == 0
    assert _count(db_path, "audit_events") == 0
    assert _pending_count(db_path) == 1


# ================================================================ resume_success（Product Apply + Hero）


def test_resume_success_fills_hero_sku_metadata_audit_and_completed(db_path) -> None:
    """promote 后中断（无任何证据）：恢复在同一事务补齐 Hero + SKU + metadata +
    audit + completed。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(
        intent, journal, _artifact(), _request(), hero_intent=_hero_intent()
    )
    resumed = uow.resume_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    assert resumed.status is MutationStatus.COMPLETED
    assert resumed.completed_at == _at(10)
    versions = _select(db_path, "SELECT status, created_by, created_at FROM hero_versions")
    assert len(versions) == 1
    assert str(versions[0]["status"]) == "ready"
    assert str(versions[0]["created_by"]) == "alice"
    assert str(versions[0]["created_at"]) == "2026-01-01T00:00:10.000000+00:00"
    assert _count(db_path, _HERO_VERSION_TABLE) == 1
    assert _count(db_path, _HERO_BINDING_TABLE) == 2
    assert _count(db_path, "sku_product_allocations") == 1
    assert _count(db_path, "sku_assignments") == 2
    assert _count(db_path, "product_revisions") == 1
    assert _count(db_path, "audit_events") == 1
    assert _pending_count(db_path) == 0


def test_resume_success_replays_exact_existing_hero_version_without_rewrite(db_path) -> None:
    """恢复时既有 Hero 行与预期 READY 记录逐字段完全一致：只允许原样重放——不重复
    创建、不 UPDATE/覆盖，其余缺失证据在同一事务补齐。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(
        intent, journal, _artifact(), _request(), hero_intent=_hero_intent()
    )
    # 手工装配与确定性预期逐字段一致的 READY Hero 行（created_at == completed_at）。
    _insert_ready_hero(db_path, hero_intent=_hero_intent(), created_at="2026-01-01T00:00:10.000000+00:00")
    resumed = uow.resume_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    assert resumed.status is MutationStatus.COMPLETED
    # 不重复创建版本/绑定；不覆盖既有行。
    assert _count(db_path, _HERO_VERSION_TABLE) == 1
    assert _count(db_path, _HERO_BINDING_TABLE) == 2
    rows = _select(db_path, "SELECT version_name, name_key, status FROM hero_versions")
    assert str(rows[0]["version_name"]) == VERSION_NAME
    assert str(rows[0]["name_key"]) == NAME_KEY
    assert str(rows[0]["status"]) == "ready"
    # SKU/metadata/audit 补齐，journal completed。
    assert _count(db_path, "sku_product_allocations") == 1
    assert _count(db_path, "sku_assignments") == 2
    assert _count(db_path, "product_revisions") == 1
    assert _count(db_path, "audit_events") == 1
    assert _pending_count(db_path) == 0


@pytest.mark.parametrize(
    ("case_id", "overrides"),
    [
        ("draft_status", {"status": "draft"}),
        ("wrong_created_by", {"created_by": "mallory"}),
        ("wrong_created_at", {"created_at": "2026-01-01T00:00:11.000000+00:00"}),
        ("wrong_updated_at", {"updated_at": "2026-01-01T00:00:11.000000+00:00"}),
        ("wrong_version_name", {"version_name": "Otro_nombre", "name_key": "otro_nombre".casefold()}),
        ("wrong_name_key", {"name_key": "NOMBRE_ERRONEO".casefold()}),
        ("wrong_product_key", {"product_key": "cal-9999"}),
        ("missing_binding", {"bindings": (("v-1", _SHA_A),)}),
        ("extra_binding", {"bindings": (("v-1", _SHA_A), ("v-2", _SHA_B), ("v-3", _SHA_A))}),
        ("drifted_sha", {"bindings": (("v-1", _SHA_B), ("v-2", _SHA_B))}),
    ],
)
def test_resume_success_drifting_existing_hero_version_fails_closed(
    db_path, case_id: str, overrides: dict[str, object]
) -> None:
    """恢复时既有 Hero 行与预期不完全一致（状态/创建审计/名称/绑定任一漂移）：
    fail-closed——不覆盖、不猜测、不重复创建，SKU/metadata/audit/journal 整体回滚。"""
    del case_id
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(
        intent, journal, _artifact(), _request(), hero_intent=_hero_intent()
    )
    _insert_ready_hero(db_path, hero_intent=_hero_intent(), **overrides)  # type: ignore[arg-type]
    with pytest.raises(ConflictError) as exc:
        uow.resume_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    assert exc.value.details == {"reason": "hero_version_conflict"}
    # 既有漂移行原样保留（不覆盖）；缺失证据零写入；journal 保持 pending。
    assert _count(db_path, _HERO_VERSION_TABLE) == 1
    assert _count(db_path, _HERO_BINDING_TABLE) == len(
        overrides.get("bindings", tuple((b.variant_id, b.sha256) for b in _hero_intent().bindings))
    )
    assert _count(db_path, "sku_product_allocations") == 0
    assert _count(db_path, "product_revisions") == 0
    assert _count(db_path, "audit_events") == 0
    assert _pending_count(db_path) == 1


def test_resume_success_hero_version_without_intent_fails_closed(db_path) -> None:
    """恢复时 READY Hero 行存在但其 Hero intent 行缺失（配对漂移）：fail-closed。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(
        intent, journal, _artifact(), _request(), hero_intent=_hero_intent()
    )
    _insert_ready_hero(db_path, hero_intent=_hero_intent())
    _drop_hero_intent_row(db_path)
    with pytest.raises(ConflictError) as exc:
        uow.resume_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    assert exc.value.details == {"reason": "hero_version_without_intent"}
    assert _count(db_path, _HERO_VERSION_TABLE) == 1
    assert _count(db_path, "sku_product_allocations") == 0
    assert _count(db_path, "product_revisions") == 0
    assert _pending_count(db_path) == 1


def test_plain_resume_rejects_dangling_hero_intent(db_path) -> None:
    """普通（无 SKU intent）pending 的恢复若发现 Hero intent 行（绕过 trigger 的
    配对漂移）：fail-closed，不完成 journal。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(
        intent, journal, _artifact(), _request(), hero_intent=_hero_intent()
    )
    _drop_sku_intent_row(db_path)
    with pytest.raises(ConflictError) as exc:
        uow.resume_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    assert exc.value.details == {"reason": "hero_intent_present"}
    assert _count(db_path, "product_revisions") == 0
    assert _count(db_path, "audit_events") == 0
    assert _pending_count(db_path) == 1


def test_resume_success_with_corrupt_hero_intent_fails_closed(db_path) -> None:
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(
        intent, journal, _artifact(), _request(), hero_intent=_hero_intent()
    )
    _drop_table_triggers(db_path, _HERO_INTENT_TABLE)
    conn = _raw(db_path)
    try:
        conn.execute(
            "UPDATE product_initial_hero_intents SET hero_intent_json = ? WHERE mutation_id = ?",
            ("{\"hero_version_id\":\"hv-0001\",\"bindings\":\"broken\"}", "mut-0001"),
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc:
        uow.resume_success(_metadata(intent, journal), _audit(intent, journal), _at(10))
    assert exc.value.details == {"reason": "corrupt_stored_record"}
    assert _count(db_path, _HERO_VERSION_TABLE) == 0
    assert _count(db_path, "sku_product_allocations") == 0
    assert _count(db_path, "product_revisions") == 0
    assert _pending_count(db_path) == 1


def test_resume_success_metadata_and_audit_present_with_hero_adds_hero_and_skus(db_path) -> None:
    """metadata + audit 已落库、SKU/Hero 缺失的 pending：恢复只补 Hero + SKU 并完成
    journal，不重复插入 metadata/audit。"""
    database = _migrated_database(db_path)
    uow = SQLiteMutationUnitOfWork(database)
    intent = _intent()
    journal = _journal()
    uow.create_product_pending(
        intent, journal, _artifact(), _request(), hero_intent=_hero_intent()
    )
    metadata = _metadata(intent, journal)
    audit = _audit(intent, journal)
    SQLiteAuditEventRepository(database).append(audit)
    SQLiteRevisionMetadataRepository(database).create(metadata)
    resumed = uow.resume_success(metadata, audit, _at(10))
    assert resumed.status is MutationStatus.COMPLETED
    assert _count(db_path, _HERO_VERSION_TABLE) == 1
    assert _count(db_path, _HERO_BINDING_TABLE) == 2
    assert _count(db_path, "sku_product_allocations") == 1
    assert _count(db_path, "sku_assignments") == 2
    assert _count(db_path, "product_revisions") == 1
    assert _count(db_path, "audit_events") == 1
    assert _pending_count(db_path) == 0
