"""S2-04C3B 离线迁移编排服务行为测试（真实 SQLite + Files + 全局写锁）。

只使用 ``tmp_path`` 与合成旧商品数据（脱敏）；显式临时
``COMMERCE_OPS_DATA_ROOT`` / ``COMMERCE_OPS_SECRETS_ROOT``；不读取正式运行态。
覆盖（任务合同验收清单；先写失败测试再实现）：

- 授权/来源/能力/模式拒绝（web/worker/viewer/editor、dry_run），空树、blocked
  inventory、root issue、product_keys 集合漂移 → 目标零写拒绝；
- 先全量转换：任一 blocked → 稳定 blocked 结果且目标（含新目标目录）零写；
- 两商品成功：run evidence → Blob → pending → stage/promote → 同事务 finalize
  （Revision metadata/全量 SKU/完成 Audit/journal 原子）→ item evidence → 整树
  复核 → run completed；数据库/文件不变量逐一核对；源树迁移前后不变；
- 确定性：同输入在两个独立新目标上 run_id 一致、身份派生稳定；
- 幂等重放：同一已完成 run 的相同请求 → ``already_migrated`` 且 Revision/SKU/
  Audit/journal/evidence/计数器/文件**零新增**；
- 故障注入（方法级 one-shot，真实 Repository/UoW）：Blob 后 / pending 后 /
  stage 前 / stage 后 / finalize 后但 evidence 前 / evidence 后但 run complete
  前 —— 配合既有 ``MutationRecoveryService`` 后重复运行只收敛为完整成功或明确
  needs_review；不出现可读半 Product、重复 Revision/SKU/Audit、跳号；
- needs_review 传播（item → run）；源漂移（媒体/整树）→ 受控 needs_review；
- 目标运行模式非 MAINTENANCE_READ_ONLY、guard 冲突/未知目标 → 写前拒绝。

测试纪律：失败注入只位于测试包装器；不修改生产实现；无 fuzz/万级随机。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from core.v2 import DimensionKey, ProductStatus

from commerce_ops.application.contracts import (
    Capability,
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
    Source,
)
from commerce_ops.application.migration.product_v1 import MigrationRunMode, MigrationRunStatus
from commerce_ops.application.migration.product_v1.apply_service import (
    MigrationApplyStatus,
    OfflineMigrationRequest,
    ProductV1MigrationApplyService,
    derive_apply_idempotency_key,
    derive_apply_mutation_id,
    derive_apply_revision_id,
    sku_allocation_sha256,
)
from commerce_ops.application.product import (
    ProductApplyPreconditionChecker,
    SkuAllocationResult,
    SkuAssignment,
    SkuGenerationBasis,
    build_internal_sku,
)
from commerce_ops.application.mutation import MutationClock, MutationRecoveryService
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.files import (
    MediaBlobFileRepository,
    RevisionFileRepository,
)
from commerce_ops.infrastructure.locking import GlobalWriteLock
from commerce_ops.infrastructure.migration.product_v1 import (
    MigrationTargetBootstrapperImpl,
    MigrationTargetSqliteFilesGuard,
)
from commerce_ops.infrastructure.paths import DataPaths
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteMigrationEvidenceRepository,
    SQLiteMutationUnitOfWork,
    SQLiteProductApplyIntentRepository,
    SQLiteSkuRegistryRepository,
)
from commerce_ops.infrastructure.sqlite.repositories import (
    SQLiteMutationJournalRepository,
    SQLiteRevisionMetadataRepository,
)
from commerce_ops.infrastructure.system import SQLiteSystemStateRepository

# 复用 S2-04B 测试 fixture 构造器（同一 tests 目录；确定性、纯内存）。
from test_product_v1_conversion import (
    _dim,
    _model_doc,
    _rule,
    _status_mapping,
    _style_codes,
    _type_mapping,
    LegacySupplementaryRule,
    MediaMetadataFact,
)

_T0 = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)


def _at(seconds: int) -> dt.datetime:
    return _T0 + dt.timedelta(seconds=seconds)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# 合成旧商品 fixture（只使用 tmp_path + 脱敏数据）
# ---------------------------------------------------------------------------


def _legacy_media() -> dict[str, bytes]:
    return {
        "media/raw/a1.png": b"png-a1",
        "media/raw/a2.png": b"png-a2",
        "media/raw/a3.png": b"png-a3",
    }


def _legacy_doc(product_key: str) -> dict[str, object]:
    """与 S2-04B 测试 fixture 同构的合成旧商品文档（确定性 READY 转换）。"""
    doc = _model_doc(product_key=product_key, media=_legacy_media())
    doc["media_assets"] = [
        {"asset_key": "a1", "source_path": "media/raw/a1.png", "sub_role": "hero", "variant_key": "azul-m"},
        {"asset_key": "a2", "source_path": "media/raw/a2.png", "sub_role": "detail", "variant_key": "azul-m"},
        {"asset_key": "a3", "source_path": "media/raw/a3.png", "sub_role": "detail", "variant_key": "azul-m"},
    ]
    return doc


def _product_json_bytes(product_key: str) -> bytes:
    return json.dumps(_legacy_doc(product_key), ensure_ascii=False, sort_keys=True).encode("utf-8")


def write_legacy_product(root: Path, product_key: str) -> None:
    """在源根写入一个可盘点商品目录（product.json + media 文件）。"""
    pdir = root / product_key
    pdir.mkdir(exist_ok=True)
    (pdir / "product.json").write_bytes(_product_json_bytes(product_key))
    for rel, data in _legacy_media().items():
        path = pdir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _media_facts() -> tuple[MediaMetadataFact, ...]:
    return tuple(
        MediaMetadataFact(sha256=_sha256(data), image_format="png", width=1200, height=1600)
        for data in sorted(_legacy_media().values())
    )


def conversion_config(**overrides: object) -> dict[str, object]:
    """显式旧数据解释表（READY 的确定性输入，与 S2-04B 测试默认一致）。"""
    from test_product_v1_conversion import _definition

    config: dict[str, object] = {
        "product_type_mappings": (_type_mapping(_definition(), token="chal"),),
        "status_mappings": _status_mapping(
            ("active", ProductStatus.ACTIVE),
            ("stopped", ProductStatus.STOPPED),
            ("archived", ProductStatus.ARCHIVED),
        ),
        "dimension_mappings": _dim(
            ("Azul", DimensionKey.COLOR, "azul", "AZU"),
            ("M", DimensionKey.SIZE, "m", "M"),
            ("L", DimensionKey.SIZE, "l", "L"),
        ),
        "style_code_mappings": _style_codes(("style-1", "EST")),
        "field_rules": (_rule("main_material", "main_material"), _rule("color_name", "color_name")),
        "media_metadata": _media_facts(),
        "name_localized_key": "title",
    }
    config.update(overrides)
    return config


def _admin_context(actor: str = "operator", source: Source = Source.CLI) -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=source,
        capabilities=[
            Capability.READ,
            Capability.PRODUCT_WRITE,
            Capability.PRICING_WRITE,
            Capability.AI_INVOKE,
            Capability.CHANNEL_SYNC,
            Capability.CHANNEL_PUBLISH,
            Capability.ADMIN,
        ],
        request_id="req-offline-0001",
    )


def migration_request(
    src: Path,
    target: Path,
    keys: tuple[str, ...],
    *,
    context: ExecutionContext | None = None,
    mode: MigrationRunMode = MigrationRunMode.APPLY,
    **config_overrides: object,
) -> OfflineMigrationRequest:
    return OfflineMigrationRequest(
        context=context if context is not None else _admin_context(),
        source_products_root=os.fspath(src),
        target_data_root=os.fspath(target),
        product_keys=keys,
        mode=mode,
        **conversion_config(**config_overrides),
    )


def write_two_products(source: Path) -> None:
    write_legacy_product(source, "chal-azul-001")
    write_legacy_product(source, "chal-azul-002")


# ---------------------------------------------------------------------------
# S7-04 异构树 fixture：属性键集合互不相交 + 媒体字节互不相同
# ---------------------------------------------------------------------------


def _write_heterogeneous_products(source: Path) -> None:
    """两个 READY 商品的异构整树（脱敏合成数据）：

    - ``chal-azul-001``：默认 attributes {main_material, color_name} + 默认媒体。
    - ``chal-azul-002``：attributes {tejido（字段）、cuello（补充事实）}（与 001
      互不相交）；媒体字节加 ``z2-`` 前缀（与 001 的 SHA 完全不相交）。
    """
    write_legacy_product(source, "chal-azul-001")
    pdir = source / "chal-azul-002"
    pdir.mkdir(exist_ok=True)
    doc = json.loads(_product_json_bytes("chal-azul-002"))
    doc["attributes"] = {
        "tejido": {"value": "lana de alpaca", "raw_value": "lana de alpaca"},
        "cuello": {"value": "redondo", "raw_value": "redondo"},
    }
    (pdir / "product.json").write_bytes(
        json.dumps(doc, ensure_ascii=False, sort_keys=True).encode("utf-8")
    )
    for rel, data in _legacy_media().items():
        path = pdir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"z2-" + data)


def _media_facts_for_product(
    source: Path, product_key: str
) -> tuple[MediaMetadataFact, ...]:
    """某商品目录三个媒体文件的元数据事实（固定文件顺序 → 确定性）。"""
    facts: list[MediaMetadataFact] = []
    for rel in ("media/raw/a1.png", "media/raw/a2.png", "media/raw/a3.png"):
        facts.append(
            MediaMetadataFact(
                sha256=_sha256((source / product_key / rel).read_bytes()),
                image_format="png",
                width=1200,
                height=1600,
            )
        )
    return tuple(facts)


def _heterogeneous_supplementary_rule() -> LegacySupplementaryRule:
    return LegacySupplementaryRule(
        legacy_key="cuello", key="cuello", name_es="Cuello", value_unwrap=True
    )


def heterogeneous_mapping_config(source: Path) -> dict[str, object]:
    """异构整树的显式解释表：全部声明都真实存在于源树（两商品并集）。

    field_rules = {main_material, color_name}(001) + {tejido→main_material}(002)；
    supplementary_rules = {cuello}(002)；media_metadata = 两商品各 3 个文件 SHA
    的并集（6 个，互不相交）。
    """
    base = conversion_config()
    shared: dict[str, object] = {
        "product_type_mappings": base["product_type_mappings"],
        "status_mappings": base["status_mappings"],
        "dimension_mappings": base["dimension_mappings"],
        "style_code_mappings": base["style_code_mappings"],
        "name_localized_key": base["name_localized_key"],
    }
    return {
        **shared,
        "field_rules": base["field_rules"] + (_rule("tejido", "main_material"),),
        "supplementary_rules": (_heterogeneous_supplementary_rule(),),
        "media_metadata": _media_facts_for_product(source, "chal-azul-001")
        + _media_facts_for_product(source, "chal-azul-002"),
    }


def _heterogeneous_request(stack: Stack) -> OfflineMigrationRequest:
    _write_heterogeneous_products(stack.source)
    return migration_request(
        stack.source,
        stack.target_path,
        ("chal-azul-001", "chal-azul-002"),
        **heterogeneous_mapping_config(stack.source),
    )


# ---------------------------------------------------------------------------
# 真实栈（SQLite + Files + 全局写锁；不以内存 fake 替换存储层）
# ---------------------------------------------------------------------------


@dataclass
class Stack:
    tmp_path: Path
    source: Path
    target_path: Path
    paths: DataPaths
    database: SQLiteDatabase
    journal: SQLiteMutationJournalRepository
    metadata: SQLiteRevisionMetadataRepository
    audit: SQLiteAuditEventRepository
    uow: SQLiteMutationUnitOfWork
    sku_intents: SQLiteProductApplyIntentRepository
    sku_registry: SQLiteSkuRegistryRepository
    files: RevisionFileRepository
    media: MediaBlobFileRepository
    evidence: SQLiteMigrationEvidenceRepository
    lock: GlobalWriteLock
    system: SQLiteSystemStateRepository
    clock: _TickClock
    precondition: "_RecordingPrecondition"

    def guard(self) -> MigrationTargetSqliteFilesGuard:
        return MigrationTargetSqliteFilesGuard(self.paths, self.database)

    def bootstrapper(self):
        return MigrationTargetBootstrapperImpl(self.paths, self.database)

    def service(self) -> ProductV1MigrationApplyService:
        return ProductV1MigrationApplyService(
            evidence_repository=self.evidence,
            journal_repository=self.journal,
            intent_repository=self.uow,
            product_apply_intent_repository=self.sku_intents,
            revision_metadata_repository=self.metadata,
            audit_event_repository=self.audit,
            snapshot_repository=self.files,
            media_blob_repository=self.media,
            sku_registry=self.sku_registry,
            unit_of_work=self.uow,
            target_guard=self.guard(),
            bootstrapper=self.bootstrapper(),
            write_lock=self.lock,
            system_state_repository=self.system,
            precondition_checker=self.precondition,
            clock=self.clock,
        )

    def recovery(self) -> MutationRecoveryService:
        return MutationRecoveryService(
            write_lock=self.lock,
            journal_repository=self.journal,
            intent_repository=self.uow,
            revision_metadata_repository=self.metadata,
            snapshot_repository=self.files,
            audit_event_repository=self.audit,
            recovery_unit_of_work=self.uow,
            clock=self.clock,
        )


class _TickClock(MutationClock):
    """显式单调确定性时钟（每次 now() 递增 1 秒；时间不进入任何确定性身份）。"""

    def __init__(self) -> None:
        self._current = _T0

    def now(self) -> dt.datetime:
        value = self._current
        self._current = value + dt.timedelta(seconds=1)
        return value


class _RecordingPrecondition(ProductApplyPreconditionChecker):
    """记录调用的允许 checker；可编程拒绝。"""

    def __init__(self, *, deny: bool = False) -> None:
        self.calls: list[Any] = []
        self._deny = deny

    def check(self, request: Any, latest: Any) -> None:
        self.calls.append((request, latest))
        if self._deny:
            raise InvalidStateError(
                "precondition denied this product apply",
                details={"reason": "precondition_denied"},
            )


def _make_stack(base: Path) -> Stack:
    base.mkdir(parents=True, exist_ok=True)
    source = base / "source-products"
    source.mkdir(exist_ok=True)
    data_root = base / "data-root"
    secrets_root = base / "secrets-root"
    config = RuntimeConfig(data_root=str(data_root), secrets_root=str(secrets_root))
    paths = DataPaths(config)
    database = SQLiteDatabase(paths.db_path)
    return Stack(
        tmp_path=base,
        source=source,
        target_path=Path(paths.data_root),
        paths=paths,
        database=database,
        journal=SQLiteMutationJournalRepository(database),
        metadata=SQLiteRevisionMetadataRepository(database),
        audit=SQLiteAuditEventRepository(database),
        uow=SQLiteMutationUnitOfWork(database),
        sku_intents=SQLiteProductApplyIntentRepository(database),
        sku_registry=SQLiteSkuRegistryRepository(
            database, clock=lambda: _at(0), write_guard=lambda: None
        ),
        files=RevisionFileRepository(paths),
        media=MediaBlobFileRepository(paths),
        evidence=SQLiteMigrationEvidenceRepository(database),
        lock=GlobalWriteLock(Path(paths.db_path + ".lock")),
        system=SQLiteSystemStateRepository(database),
        clock=_TickClock(),
        precondition=_RecordingPrecondition(),
    )


@pytest.fixture
def stack(tmp_path, monkeypatch) -> Stack:
    stack = _make_stack(tmp_path)
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(stack.target_path))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(tmp_path / "secrets-root"))
    return stack


# ---------------------------------------------------------------------------
# DB/文件只读断言工具
# ---------------------------------------------------------------------------


def _count(db: SQLiteDatabase, table: str) -> int:
    conn = db.connect()
    try:
        row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0])


def _rows(db: SQLiteDatabase, sql: str, params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db.path, autocommit=True)
    try:
        conn.row_factory = sqlite3.Row
        return list(conn.execute(sql, params))
    finally:
        conn.close()


def _journal_statuses(db: SQLiteDatabase) -> list[str]:
    return [str(row["status"]) for row in _rows(db, "SELECT status FROM mutation_journal ORDER BY mutation_id")]


def _evidence_items(db: SQLiteDatabase) -> list[tuple[str, str]]:
    return [
        (str(row["product_key"]), str(row["status"]))
        for row in _rows(db, "SELECT product_key, status FROM migration_product_evidence ORDER BY product_key")
    ]


def _db_counts(stack: Stack) -> tuple[int, ...]:
    return (
        _count(stack.database, "mutation_journal"),
        _count(stack.database, "mutation_intents"),
        _count(stack.database, "product_apply_intents"),
        _count(stack.database, "product_revisions"),
        _count(stack.database, "audit_events"),
        _count(stack.database, "sku_counters"),
        _count(stack.database, "sku_product_allocations"),
        _count(stack.database, "sku_assignments"),
        _count(stack.database, "migration_run_intents"),
        _count(stack.database, "migration_product_evidence"),
    )


def _tree_snapshot(root: Path) -> tuple[tuple[str, int], ...]:
    rows: list[tuple[str, int]] = []
    for base, _dirs, files in os.walk(root, followlinks=False):
        for name in sorted(files):
            path = os.path.join(base, name)
            rows.append((os.path.relpath(path, root), os.path.getsize(path)))
    return tuple(sorted(rows))


def _one_shot(monkeypatch, obj: object, name: str) -> None:
    """方法级 one-shot 故障注入（同 C2 矩阵测试包装器风格）。"""
    original = getattr(obj, name)
    state = {"armed": True}

    def wrapper(*args, **kwargs):  # type: ignore[no-untyped-def]
        if state["armed"]:
            state["armed"] = False
            raise CommerceOpsError(
                "injected migration fault",
                code=ErrorCode.INTERNAL_ERROR,
                details={"reason": "injected_fault"},
            )
        return original(*args, **kwargs)

    monkeypatch.setattr(obj, name, wrapper)


# ---------------------------------------------------------------------------
# 授权 / 模式 / 输入拒绝（目标零写）
# ---------------------------------------------------------------------------


class TestRequestRejections:
    def test_non_cli_source_rejected_zero_write(self, stack: Stack) -> None:
        write_two_products(stack.source)
        target = stack.target_path
        worker = ExecutionContext(
            actor="system:offline",
            source=Source.WORKER,
            capabilities=list(_admin_context().capabilities),
            triggered_by="root-user",
            request_id="req-0001",
        )
        for context in (_admin_context(source=Source.WEB), worker):
            with pytest.raises(PermissionDeniedError) as exc:
                stack.service().execute(migration_request(stack.source, target, ("chal-azul-001", "chal-azul-002"), context=context))
            assert exc.value.details["reason"] == "source_not_cli"
        assert not target.exists()

    def test_viewer_editor_publisher_rejected_zero_write(self, stack: Stack) -> None:
        write_two_products(stack.source)
        target = stack.target_path
        viewer = ExecutionContext(actor="viewer", source=Source.CLI, capabilities=[Capability.READ, Capability.CHANNEL_SYNC])
        with pytest.raises(PermissionDeniedError):
            stack.service().execute(migration_request(stack.source, target, ("chal-azul-001",), context=viewer))
        editor = ExecutionContext(
            actor="editor", source=Source.CLI,
            capabilities=[Capability.READ, Capability.PRODUCT_WRITE, Capability.PRICING_WRITE, Capability.AI_INVOKE],
        )
        with pytest.raises(PermissionDeniedError) as exc:
            stack.service().execute(migration_request(stack.source, target, ("chal-azul-001",), context=editor))
        assert exc.value.details["reason"] == "admin_capability_required"
        publisher = ExecutionContext(
            actor="publisher", source=Source.CLI,
            capabilities=[Capability.READ, Capability.PRODUCT_WRITE, Capability.PRICING_WRITE,
                          Capability.AI_INVOKE, Capability.CHANNEL_PUBLISH, Capability.CHANNEL_SYNC],
        )
        with pytest.raises(PermissionDeniedError):
            stack.service().execute(migration_request(stack.source, target, ("chal-azul-001",), context=publisher))
        assert not target.exists()

    def test_dry_run_rejected_zero_write(self, stack: Stack) -> None:
        write_legacy_product(stack.source, "chal-azul-001")
        target = stack.target_path
        request = migration_request(stack.source, target, ("chal-azul-001",), mode=MigrationRunMode.DRY_RUN)
        with pytest.raises(InvalidArgumentError) as exc:
            stack.service().execute(request)
        assert exc.value.details["reason"] == "mode_not_apply"
        assert not target.exists()

    def test_empty_inventory_rejected_zero_write(self, stack: Stack) -> None:
        target = stack.target_path
        with pytest.raises(InvalidArgumentError) as exc:
            stack.service().execute(migration_request(stack.source, target, ("chal-azul-001",)))
        assert exc.value.details["reason"] == "empty_inventory"
        assert not target.exists()

    def test_blocked_inventory_rejected_zero_write(self, stack: Stack) -> None:
        write_legacy_product(stack.source, "chal-azul-001")
        broken = stack.source / "chal-rotto-001"
        broken.mkdir()  # 缺 product.json → blocked
        target = stack.target_path
        with pytest.raises(InvalidStateError) as exc:
            stack.service().execute(migration_request(stack.source, target, ("chal-azul-001",)))
        assert exc.value.details["reason"] == "blocked_inventory"
        assert not target.exists()

    def test_root_issue_rejected_zero_write(self, stack: Stack) -> None:
        outside = stack.tmp_path / "outside-dir"
        outside.mkdir()
        (stack.source / "link-dir").symlink_to(outside, target_is_directory=True)
        target = stack.target_path
        with pytest.raises(InvalidStateError) as exc:
            stack.service().execute(migration_request(stack.source, target, ("chal-azul-001",)))
        assert exc.value.details["reason"] == "inventory_root_issues"
        assert not target.exists()

    def test_product_key_set_mismatch_rejected_zero_write(self, stack: Stack) -> None:
        write_two_products(stack.source)
        target = stack.target_path
        # 请求只声明一个商品（与 READY 全集合不一致）→ 拒绝（不静默迁移部分树）。
        with pytest.raises(InvalidArgumentError) as exc:
            stack.service().execute(migration_request(stack.source, target, ("chal-azul-001",)))
        assert exc.value.details["reason"] == "product_set_mismatch"
        assert not target.exists()

    def test_target_not_maintenance_read_only_rejected_zero_write(self, stack: Stack) -> None:
        from commerce_ops.application.system import SystemRuntimeMode, SystemRuntimeState

        write_legacy_product(stack.source, "chal-azul-001")
        target = stack.target_path
        stack.paths.initialize()
        stack.database.migrate()
        stack.system.replace(
            SystemRuntimeState(
                mode=SystemRuntimeMode.WRITE_ENABLED,
                updated_at=_at(1),
                updated_by="operator",
                reason="test enable",
            )
        )
        with pytest.raises(PermissionDeniedError) as exc:
            stack.service().execute(migration_request(stack.source, target, ("chal-azul-001",)))
        assert exc.value.details["reason"] == "target_runtime_mode_not_read_only"
        assert _db_counts(stack) == (0, 0, 0, 0, 0, 0, 0, 0, 0, 0)


# ---------------------------------------------------------------------------
# blocked 转换：稳定 blocked 结果且目标（含新目标）零写
# ---------------------------------------------------------------------------


def _write_doc_with_unknown_asset(source: Path) -> None:
    """product.json 引用快照中不存在的 asset → 确定性 blocked（media 层）。"""
    pdir = source / "chal-azul-001"
    pdir.mkdir(exist_ok=True)
    doc = _legacy_doc("chal-azul-001")
    doc["media_assets"] = doc["media_assets"] + [
        {"asset_key": "zz", "source_path": "media/raw/zz.png", "sub_role": "detail", "variant_key": "azul-m"}
    ]
    (pdir / "product.json").write_bytes(json.dumps(doc, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    media = dict(_legacy_media())
    media["media/raw/zz.png"] = b"png-zz"
    for rel, data in media.items():
        path = pdir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


class TestBlockedConversionsZeroTargetWrite:
    def test_blocked_conversion_returns_blocked_result_and_target_zero_write(self, stack: Stack) -> None:
        _write_doc_with_unknown_asset(stack.source)
        target = stack.target_path
        result = stack.service().execute(migration_request(stack.source, target, ("chal-azul-001",)))
        assert result.status == MigrationApplyStatus.BLOCKED
        assert result.run_id is None
        assert len(result.blocked_products) == 1
        assert result.blocked_products[0].product_key == "chal-azul-001"
        assert result.blocked_products[0].issues
        assert not target.exists()
        assert not os.path.exists(stack.paths.real_data_root)

    def test_blocked_plus_ready_product_all_blocked_zero_target_write(self, stack: Stack) -> None:
        _write_doc_with_unknown_asset(stack.source)
        write_legacy_product(stack.source, "chal-azul-002")
        target = stack.target_path
        result = stack.service().execute(
            migration_request(stack.source, target, ("chal-azul-001", "chal-azul-002"))
        )
        assert result.status == MigrationApplyStatus.BLOCKED
        assert len(result.blocked_products) == 1
        # 不允许部分迁移：即使另一个商品 READY，也零写目标。
        assert not target.exists()
        assert not os.path.exists(stack.paths.real_data_root)


# ---------------------------------------------------------------------------
# 成功 / 幂等重放 / 确定性
# ---------------------------------------------------------------------------


class TestSuccessAndReplay:
    def test_two_products_success_and_invariants(self, stack: Stack) -> None:
        write_two_products(stack.source)
        target = stack.target_path
        request = migration_request(stack.source, target, ("chal-azul-001", "chal-azul-002"))
        before_source = _tree_snapshot(stack.source)
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        assert result.run_id is not None and result.run_id == result.run_id
        assert result.product_count == 2
        assert result.completed_products == 2
        # DB 原子不变量：2 completed journal + 2 Revision metadata + 2 完成审计
        # + 2 SKU 分配 + 每商品 2 条 assignment + 单个计数器 + run/evidence。
        assert _journal_statuses(stack.database) == ["completed", "completed"]
        assert _count(stack.database, "product_revisions") == 2
        assert _count(stack.database, "audit_events") == 2
        assert _count(stack.database, "sku_product_allocations") == 2
        assert _count(stack.database, "sku_assignments") == 4
        assert _count(stack.database, "product_apply_intents") == 2
        counters = _rows(stack.database, "SELECT last_product_number FROM sku_counters")
        assert len(counters) == 1 and int(counters[0]["last_product_number"]) == 2
        run = stack.evidence.get_run(result.run_id)
        assert run is not None and run.status is MigrationRunStatus.COMPLETED
        assert _evidence_items(stack.database) == [
            ("chal-azul-001", "completed"),
            ("chal-azul-002", "completed"),
        ]
        # 权威/媒体文件：2 个 product 目录 × 1 revision + 3 blob；staging 已清理。
        assert sorted(os.listdir(stack.paths.revisions_root)) == ["chal-azul-001", "chal-azul-002"]
        assert len(os.listdir(stack.paths.media_blobs_root)) == 3
        assert os.listdir(os.path.join(stack.paths.staging_revisions_root)) == []
        # 源树迁移前后一致（canonical 字节/文件零写入）。
        assert _tree_snapshot(stack.source) == before_source
        # 不可出现跳号：product_number == {1,2}。
        numbers = sorted(int(r[0]) for r in _rows(stack.database, "SELECT product_number FROM sku_product_allocations"))
        assert numbers == [1, 2]

    def test_run_id_deterministic_across_independent_targets(self, stack: Stack) -> None:
        write_legacy_product(stack.source, "chal-azul-001")
        first = stack.service().execute(
            migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        )
        # 第二个完全独立的目标根（同一源/映射输入）。
        second = _make_stack(stack.tmp_path / "second-root")
        second_result = second.service().execute(
            migration_request(stack.source, second.target_path, ("chal-azul-001",))
        )
        assert first.status == MigrationApplyStatus.COMPLETED
        assert second_result.status == MigrationApplyStatus.COMPLETED
        assert first.run_id == second_result.run_id
        # 逐商品 mutation 身份亦一致（派生不依赖路径/时间）。
        row = _rows(stack.database, "SELECT mutation_id FROM mutation_journal LIMIT 1")
        row2 = _rows(second.database, "SELECT mutation_id FROM mutation_journal LIMIT 1")
        assert str(row[0]["mutation_id"]) == str(row2[0]["mutation_id"])

    def test_completed_run_replay_is_zero_new_write(self, stack: Stack) -> None:
        write_legacy_product(stack.source, "chal-azul-001")
        target = stack.target_path
        request = migration_request(stack.source, target, ("chal-azul-001",))
        first = stack.service().execute(request)
        assert first.status == MigrationApplyStatus.COMPLETED
        db_before = _db_counts(stack)
        files_before = _tree_snapshot(Path(stack.paths.real_data_root))
        replay = stack.service().execute(request)
        assert replay.status == MigrationApplyStatus.ALREADY_MIGRATED
        assert replay.run_id == first.run_id
        assert replay.completed_products == 1
        assert _db_counts(stack) == db_before
        assert _tree_snapshot(Path(stack.paths.real_data_root)) == files_before


# ---------------------------------------------------------------------------
# S7-04c 异构整树真实 apply（真实 ProductV1MigrationApplyService + 临时目标栈）
# ---------------------------------------------------------------------------


class TestHeterogeneousTreeRealApply:
    """异构（属性键互不相交 + 媒体 SHA 互不相交）整树必须经真实服务/真实栈真实
    completed：逐商品作用域收敛后，其他商品的规则/媒体不再误判本商品 blocked。"""

    def test_heterogeneous_attributes_and_media_real_apply_completes(
        self, stack: Stack
    ) -> None:
        request = _heterogeneous_request(stack)
        before_source = _tree_snapshot(stack.source)
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        assert result.run_id is not None
        assert result.product_count == 2
        assert result.completed_products == 2
        # DB 原子不变量与同构两商品一致：2 completed journal / 2 Revision / 2 审计
        # / 2 SKU 分配 / 4 assignment / 计数器 1..2 / run+evidence completed。
        assert _journal_statuses(stack.database) == ["completed", "completed"]
        assert _count(stack.database, "product_revisions") == 2
        assert _count(stack.database, "audit_events") == 2
        assert _count(stack.database, "sku_product_allocations") == 2
        assert _count(stack.database, "sku_assignments") == 4
        assert _count(stack.database, "product_apply_intents") == 2
        counters = _rows(stack.database, "SELECT last_product_number FROM sku_counters")
        assert len(counters) == 1 and int(counters[0]["last_product_number"]) == 2
        numbers = sorted(
            int(r[0])
            for r in _rows(
                stack.database, "SELECT product_number FROM sku_product_allocations"
            )
        )
        assert numbers == [1, 2]
        assert _evidence_items(stack.database) == [
            ("chal-azul-001", "completed"),
            ("chal-azul-002", "completed"),
        ]
        run = stack.evidence.get_run(result.run_id)
        assert run is not None and run.status is MigrationRunStatus.COMPLETED
        # 6 个互不相同的媒体 blob（每商品 3 个）；staging 已清理；源树零写。
        expected_blobs = sorted(
            _sha256(data)
            for product_key in ("chal-azul-001", "chal-azul-002")
            for rel in ("media/raw/a1.png", "media/raw/a2.png", "media/raw/a3.png")
            for data in [(stack.source / product_key / rel).read_bytes()]
        )
        assert sorted(os.listdir(stack.paths.media_blobs_root)) == expected_blobs
        assert len(os.listdir(stack.paths.media_blobs_root)) == 6
        assert os.listdir(os.path.join(stack.paths.staging_revisions_root)) == []
        assert sorted(os.listdir(stack.paths.revisions_root)) == [
            "chal-azul-001",
            "chal-azul-002",
        ]
        assert _tree_snapshot(stack.source) == before_source
        # 幂等重放：同一 run、completed_products=2（零新增语义已由应用层保证）。
        replay = stack.service().execute(request)
        assert replay.status == MigrationApplyStatus.ALREADY_MIGRATED
        assert replay.run_id == result.run_id
        assert replay.completed_products == 2

    def test_heterogeneous_run_id_deterministic_across_independent_targets(
        self, stack: Stack
    ) -> None:
        request = _heterogeneous_request(stack)
        first = stack.service().execute(request)
        second = _make_stack(stack.tmp_path / "second-hetero-root")
        second_result = second.service().execute(
            migration_request(
                stack.source,
                second.target_path,
                ("chal-azul-001", "chal-azul-002"),
                **heterogeneous_mapping_config(stack.source),
            )
        )
        assert first.status == MigrationApplyStatus.COMPLETED
        assert second_result.status == MigrationApplyStatus.COMPLETED
        assert first.run_id == second_result.run_id

    def test_each_conversion_request_receives_only_own_rules_and_media(
        self, stack: Stack, monkeypatch
    ) -> None:
        """每个 ConversionRequest 只接收当前 snapshot 实际存在的 field_rules /
        supplementary_rules / media_metadata，顺序确定（== 整树请求表顺序的子集
        投影）；另一商品的规则/媒体绝不进入本商品请求。"""
        import commerce_ops.application.migration.product_v1.apply_service as apply_module
        from commerce_ops.application.migration.product_v1 import ConversionRequest

        request = _heterogeneous_request(stack)
        captured: list[ConversionRequest] = []
        real_convert = apply_module.convert_product

        def spy(conversion_request: ConversionRequest) -> object:
            captured.append(conversion_request)
            return real_convert(conversion_request)

        monkeypatch.setattr(apply_module, "convert_product", spy)
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        by_key = {item.snapshot.product_key: item for item in captured}
        assert set(by_key) == {"chal-azul-001", "chal-azul-002"}
        # chal-azul-001：只含自身 attributes 的字段规则；002 的 tejido/cuello 不进。
        assert tuple(r.legacy_key for r in by_key["chal-azul-001"].field_rules) == (
            "main_material",
            "color_name",
        )
        assert by_key["chal-azul-001"].supplementary_rules == ()
        # chal-azul-002：只含 tejido（字段）+ cuello（补充事实）；001 的规则不进。
        assert tuple(
            r.legacy_key for r in by_key["chal-azul-002"].field_rules
        ) == ("tejido",)
        assert tuple(
            r.legacy_key for r in by_key["chal-azul-002"].supplementary_rules
        ) == ("cuello",)
        # 媒体：各商品只接收本 snapshot 的 3 个 SHA（顺序=请求表顺序投影）。
        request_order = [fact.sha256 for fact in request.media_metadata]
        for key in ("chal-azul-001", "chal-azul-002"):
            own = [fact.sha256 for fact in _media_facts_for_product(stack.source, key)]
            received = [fact.sha256 for fact in by_key[key].media_metadata]
            assert received == [sha for sha in request_order if sha in own]
            assert received == own
        shas_001 = {fact.sha256 for fact in by_key["chal-azul-001"].media_metadata}
        shas_002 = {fact.sha256 for fact in by_key["chal-azul-002"].media_metadata}
        assert not (shas_001 & shas_002)

    def test_direct_conversion_unknown_rule_and_media_semantics_unchanged(
        self,
    ) -> None:
        """直接 product_v1.convert_product 的既有单商品语义不变：请求带不属于该
        attributes 的规则 → attribute_value_missing；带不属于该 snapshot 的媒体
        SHA → media_evidence_unknown_file（本修复只收敛编排请求构造面）。"""
        from test_product_v1_conversion import _snapshot
        from commerce_ops.application.migration.product_v1 import (
            ConversionRequest,
            ConversionStatus,
            convert_product,
        )

        snapshot = _snapshot(_legacy_doc("chal-azul-001"), _legacy_media())
        config = conversion_config()
        unknown_rule = ConversionRequest(
            snapshot=snapshot,
            **{
                **config,
                "field_rules": config["field_rules"]
                + (_rule("estampado", "main_material"),),
            },
        )
        report = convert_product(unknown_rule)
        assert report.status is ConversionStatus.BLOCKED
        assert "attribute_value_missing" in [issue.code for issue in report.issues]
        stray = MediaMetadataFact(
            sha256=_sha256(b"stray-single-product-media"),
            image_format="png",
            width=1,
            height=1,
        )
        unknown_media = ConversionRequest(
            snapshot=snapshot,
            **{
                **config,
                "media_metadata": config["media_metadata"] + (stray,),
            },
        )
        report = convert_product(unknown_media)
        assert report.status is ConversionStatus.BLOCKED
        assert "media_evidence_unknown_file" in [issue.code for issue in report.issues]


class TestOutOfTreeDeclarationsFailClosed:
    """S7-04c：整树声明落在全部 READY snapshot 属性键/媒体 SHA 并集之外 → 写前
    稳定 fail-closed（不因逐商品筛选静默消失；单商品真正未知规则/媒体同样保持
    fail-closed），目标（含新目标）零写。"""

    def test_stray_media_metadata_fails_closed_zero_write(self, stack: Stack) -> None:
        _heterogeneous_request(stack)  # 写入异构源商品
        stray = MediaMetadataFact(
            sha256=_sha256(b"stray-media-not-in-tree"),
            image_format="png",
            width=1,
            height=1,
        )
        config = heterogeneous_mapping_config(stack.source)
        config["media_metadata"] = config["media_metadata"] + (stray,)
        target = stack.target_path
        with pytest.raises(InvalidArgumentError) as exc:
            stack.service().execute(
                migration_request(
                    stack.source,
                    target,
                    ("chal-azul-001", "chal-azul-002"),
                    **config,
                )
            )
        assert exc.value.details["field"] == "media_metadata"
        assert exc.value.details["reason"] == "media_metadata_out_of_tree"
        assert exc.value.details["count"] == 1
        assert not target.exists()
        assert not os.path.exists(stack.paths.real_data_root)

    def test_stray_field_rule_fails_closed_zero_write(self, stack: Stack) -> None:
        _heterogeneous_request(stack)  # 写入异构源商品
        config = heterogeneous_mapping_config(stack.source)
        config["field_rules"] = config["field_rules"] + (
            _rule("estampado", "main_material"),
        )
        target = stack.target_path
        with pytest.raises(InvalidArgumentError) as exc:
            stack.service().execute(
                migration_request(
                    stack.source,
                    target,
                    ("chal-azul-001", "chal-azul-002"),
                    **config,
                )
            )
        assert exc.value.details["field"] == "field_rules"
        assert exc.value.details["reason"] == "attribute_rule_out_of_tree"
        assert exc.value.details["count"] == 1
        assert not target.exists()
        assert not os.path.exists(stack.paths.real_data_root)

    def test_stray_supplementary_rule_fails_closed_zero_write(self, stack: Stack) -> None:
        _heterogeneous_request(stack)  # 写入异构源商品
        config = heterogeneous_mapping_config(stack.source)
        config["supplementary_rules"] = config["supplementary_rules"] + (
            LegacySupplementaryRule(
                legacy_key="marca", key="marca", name_es="Marca", value_unwrap=True
            ),
        )
        target = stack.target_path
        with pytest.raises(InvalidArgumentError) as exc:
            stack.service().execute(
                migration_request(
                    stack.source,
                    target,
                    ("chal-azul-001", "chal-azul-002"),
                    **config,
                )
            )
        assert exc.value.details["field"] == "supplementary_rules"
        assert exc.value.details["reason"] == "attribute_rule_out_of_tree"
        assert exc.value.details["count"] == 1
        assert not target.exists()
        assert not os.path.exists(stack.paths.real_data_root)

    def test_field_checked_before_supplementary_and_media(self, stack: Stack) -> None:
        """校验顺序确定：field → supplementary → media（两表同时含 stray 时先报
        field，不依赖构造顺序）。"""
        _heterogeneous_request(stack)  # 写入异构源商品
        config = heterogeneous_mapping_config(stack.source)
        config["field_rules"] = config["field_rules"] + (
            _rule("estampado", "main_material"),
        )
        config["supplementary_rules"] = config["supplementary_rules"] + (
            LegacySupplementaryRule(
                legacy_key="marca", key="marca", name_es="Marca", value_unwrap=True
            ),
        )
        config["media_metadata"] = config["media_metadata"] + (
            MediaMetadataFact(
                sha256=_sha256(b"stray-media-anywhere"),
                image_format="png",
                width=1,
                height=1,
            ),
        )
        with pytest.raises(InvalidArgumentError) as exc:
            stack.service().execute(
                migration_request(
                    stack.source,
                    stack.target_path,
                    ("chal-azul-001", "chal-azul-002"),
                    **config,
                )
            )
        assert exc.value.details["field"] == "field_rules"
        assert exc.value.details["reason"] == "attribute_rule_out_of_tree"
        assert not stack.target_path.exists()

    def test_single_product_unknown_rule_and_media_stay_fail_closed(
        self, stack: Stack
    ) -> None:
        """单商品真正未知规则/媒体仍保持 blocked/fail-closed（不静默消失）。"""
        write_legacy_product(stack.source, "chal-azul-001")
        target = stack.target_path
        base = conversion_config()
        config = dict(base)
        config["field_rules"] = base["field_rules"] + (
            _rule("estampado", "main_material"),
        )
        with pytest.raises(InvalidArgumentError) as exc:
            stack.service().execute(
                migration_request(stack.source, target, ("chal-azul-001",), **config)
            )
        assert exc.value.details["field"] == "field_rules"
        assert exc.value.details["reason"] == "attribute_rule_out_of_tree"
        assert not target.exists()
        config = dict(base)
        config["media_metadata"] = base["media_metadata"] + (
            MediaMetadataFact(
                sha256=_sha256(b"stray-single-product-media"),
                image_format="png",
                width=1,
                height=1,
            ),
        )
        with pytest.raises(InvalidArgumentError) as exc:
            stack.service().execute(
                migration_request(stack.source, target, ("chal-azul-001",), **config)
            )
        assert exc.value.details["field"] == "media_metadata"
        assert exc.value.details["reason"] == "media_metadata_out_of_tree"
        assert not target.exists()
        assert not os.path.exists(stack.paths.real_data_root)


# ---------------------------------------------------------------------------
# 故障注入：crash 后配合既有 recovery service 收敛
# ---------------------------------------------------------------------------


class TestInterruptionMatrix:
    def _request(self, stack: Stack) -> OfflineMigrationRequest:
        write_legacy_product(stack.source, "chal-azul-001")
        return migration_request(stack.source, stack.target_path, ("chal-azul-001",))

    def test_crash_after_blob_before_pending_is_idempotent(self, stack: Stack, monkeypatch) -> None:
        request = self._request(stack)
        _one_shot(monkeypatch, stack.uow, "create_product_pending")
        with pytest.raises(CommerceOpsError):
            stack.service().execute(request)
        # Blob 已写但无 mutation：同 run 证据可解释；重跑幂等收敛（不重复 blob）。
        blobs_before = sorted(os.listdir(stack.paths.media_blobs_root))
        assert blobs_before
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        assert sorted(os.listdir(stack.paths.media_blobs_root)) == blobs_before

    def test_crash_after_pending_requires_recovery_then_converges(self, stack: Stack, monkeypatch) -> None:
        request = self._request(stack)
        _one_shot(monkeypatch, stack.uow, "finalize_product_success")
        with pytest.raises(CommerceOpsError):
            stack.service().execute(request)
        # pending mutation → 续跑返回稳定 pending_recovery_required（不重复 promote/分配）。
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.PENDING_RECOVERY_REQUIRED
        assert _count(stack.database, "sku_assignments") == 0
        # 既有启动恢复补齐（SKU/metadata/audit/completed 同一事务）。
        summary = stack.recovery().recover_pending()
        assert summary.completed == 1
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        assert _count(stack.database, "sku_assignments") == 2
        assert _count(stack.database, "sku_product_allocations") == 1
        assert _count(stack.database, "product_revisions") == 1
        assert _count(stack.database, "audit_events") == 1

    def test_crash_before_stage_converges_to_needs_review(self, stack: Stack, monkeypatch) -> None:
        request = self._request(stack)
        _one_shot(monkeypatch, stack.files, "stage")
        with pytest.raises(CommerceOpsError):
            stack.service().execute(request)
        assert stack.service().execute(request).status == MigrationApplyStatus.PENDING_RECOVERY_REQUIRED
        summary = stack.recovery().recover_pending()
        assert summary.needs_review == 1
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.NEEDS_REVIEW
        assert _count(stack.database, "sku_assignments") == 0  # 不伪造 SKU

    def test_crash_after_stage_recovery_promotes_and_completes(self, stack: Stack, monkeypatch) -> None:
        request = self._request(stack)
        _one_shot(monkeypatch, stack.files, "promote")
        with pytest.raises(CommerceOpsError):
            stack.service().execute(request)
        assert stack.service().execute(request).status == MigrationApplyStatus.PENDING_RECOVERY_REQUIRED
        summary = stack.recovery().recover_pending()
        assert summary.completed == 1
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        assert _count(stack.database, "product_revisions") == 1
        assert _count(stack.database, "sku_assignments") == 2

    def test_crash_after_finalize_before_item_evidence_reconciles(self, stack: Stack, monkeypatch) -> None:
        request = self._request(stack)
        _one_shot(monkeypatch, stack.evidence, "mark_item_completed")
        with pytest.raises(CommerceOpsError):
            stack.service().execute(request)
        # journal completed 而 item evidence pending：续跑读侧重建并补齐 evidence。
        assert _journal_statuses(stack.database) == ["completed"]
        assert _count(stack.database, "sku_assignments") == 2
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        assert _evidence_items(stack.database) == [("chal-azul-001", "completed")]
        assert _count(stack.database, "sku_assignments") == 2  # 不重复分配

    def test_crash_after_item_evidence_before_run_complete(self, stack: Stack, monkeypatch) -> None:
        request = self._request(stack)
        _one_shot(monkeypatch, stack.evidence, "mark_run_completed")
        with pytest.raises(CommerceOpsError):
            stack.service().execute(request)
        assert _evidence_items(stack.database) == [("chal-azul-001", "completed")]
        run_id = _run_id_of(stack)
        assert stack.evidence.get_run(run_id).status is MigrationRunStatus.PENDING
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        assert stack.evidence.get_run(result.run_id).status is MigrationRunStatus.COMPLETED


def _run_id_of(stack: Stack) -> str:
    rows = _rows(stack.database, "SELECT run_id FROM migration_run_intents LIMIT 1")
    assert rows
    return str(rows[0]["run_id"])


# ---------------------------------------------------------------------------
# needs_review 传播 / 源漂移
# ---------------------------------------------------------------------------


class TestNeedsReviewAndDrift:
    def test_media_drift_before_apply_marks_item_and_run_needs_review(self, stack: Stack, monkeypatch) -> None:
        write_two_products(stack.source)
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001", "chal-azul-002"))
        service = stack.service()
        real = ProductV1MigrationApplyService._read_payload_verified
        state = {"armed": True}

        def drifted_read(self, source_root, expected):  # type: ignore[no-untyped-def]
            if state["armed"]:
                state["armed"] = False
                # 源媒体漂移：product 001 的 a2 字节在读取前改变。
                (stack.source / expected.product_key / "media" / "raw" / "a2.png").write_bytes(
                    b"tampered-a2"
                )
            return real(self, source_root, expected)

        monkeypatch.setattr(ProductV1MigrationApplyService, "_read_payload_verified", drifted_read)
        result = service.execute(request)
        assert result.status == MigrationApplyStatus.NEEDS_REVIEW
        assert result.completed_products == 1  # 001 review；002 正常完成
        run = stack.evidence.get_run(result.run_id)
        assert run is not None and run.status is MigrationRunStatus.NEEDS_REVIEW
        by_key = dict(_evidence_items(stack.database))
        assert by_key == {"chal-azul-001": "needs_review", "chal-azul-002": "completed"}
        assert _count(stack.database, "sku_assignments") == 2  # 只有 002 分配

    def test_source_tree_drift_at_final_rescan_marks_run_needs_review(self, stack: Stack, monkeypatch) -> None:
        write_legacy_product(stack.source, "chal-azul-001")
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        service = stack.service()
        real = ProductV1MigrationApplyService._rescan_source_matches
        state = {"armed": True}

        def drift_rescan(self, report):  # type: ignore[no-untyped-def]
            if state["armed"]:
                state["armed"] = False
                # 整树漂移：最终复核前源树新增商品目录。
                write_legacy_product(stack.source, "chal-add-099")
            return real(self, report)

        monkeypatch.setattr(ProductV1MigrationApplyService, "_rescan_source_matches", drift_rescan)
        result = service.execute(request)
        assert result.status == MigrationApplyStatus.NEEDS_REVIEW
        run = stack.evidence.get_run(result.run_id)
        assert run is not None and run.status is MigrationRunStatus.NEEDS_REVIEW
        assert run.needs_review_reason == "source_tree_drift"
        # item completed（事实已落库）但 run 不伪造 completed（受控 review）。
        assert _evidence_items(stack.database) == [("chal-azul-001", "completed")]


# ---------------------------------------------------------------------------
# target guard 冲突传播（写前拒绝）
# ---------------------------------------------------------------------------


class TestTargetGuardRejectionPropagation:
    def test_foreign_target_rejected_with_zero_writes(self, stack: Stack) -> None:
        write_legacy_product(stack.source, "chal-azul-001")
        target = stack.target_path
        stack.paths.initialize()
        stack.database.migrate()
        conn = stack.database.connect()
        try:
            with stack.database.transaction(conn):
                conn.execute(
                    "INSERT INTO mutation_journal (mutation_id, operation, status, created_at,"
                    " updated_at) VALUES ('foreign-0001', 'product.apply', 'pending',"
                    " '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
                )
        finally:
            conn.close()
        with pytest.raises(ConflictError) as exc:
            stack.service().execute(migration_request(stack.source, target, ("chal-azul-001",)))
        assert exc.value.details["reason"] in ("unknown_rows",)
        assert _count(stack.database, "migration_run_intents") == 0
        assert _count(stack.database, "mutation_journal") == 1  # 未被触碰

    def test_run_identity_conflict_raises_without_writes(self, stack: Stack) -> None:
        from commerce_ops.application.migration.product_v1 import (
            MigrationProductEvidence,
            MigrationRunIntent,
        )

        write_legacy_product(stack.source, "chal-azul-001")
        stack.paths.initialize()
        stack.database.migrate()
        ev = SQLiteMigrationEvidenceRepository(stack.database)
        foreign_run = MigrationRunIntent(
            run_id="run-foreign-0",
            source_inventory_sha256="0" * 64,
            source_facts_sha256="1" * 64,
            conversion_plan_sha256="2" * 64,
            product_count=1,
            created_at=_at(1),
        )
        item = MigrationProductEvidence(
            run_id=foreign_run.run_id,
            product_key="chal-zzz-000",
            source_sha256="0" * 64,
            conversion_sha256="1" * 64,
            mutation_id="mut-zzz-00000000000000000000000000000000000000000000000000000000000",
            revision_id="rev-zzz-00000000000000000000000000000000000000000000000000000000000",
            created_at=_at(1),
        )
        ev.create_run(foreign_run, (item,))
        target = stack.target_path
        with pytest.raises(ConflictError) as exc:
            stack.service().execute(migration_request(stack.source, target, ("chal-azul-001",)))
        assert exc.value.details["reason"] in ("run_identity_conflict", "run_items_conflict")
        assert _count(stack.database, "migration_run_intents") == 1
        assert _count(stack.database, "mutation_journal") == 0


class TestIdentityDerivation:
    def test_derivation_stable_input_sensitive_and_token_safe(self) -> None:
        a = _sha256(b"a")
        b = _sha256(b"b")
        base: dict[str, Any] = dict(product_key="chal-azul-001", source_sha256=a, conversion_sha256=b)
        mutation = derive_apply_mutation_id(**base)
        assert mutation == derive_apply_mutation_id(**base)
        assert mutation != derive_apply_mutation_id(product_key="chal-azul-002", source_sha256=a, conversion_sha256=b)
        assert mutation != derive_apply_mutation_id(**{**base, "source_sha256": b})
        # 三种身份不同（固定 domain 段区分）。
        assert mutation != derive_apply_revision_id(**base)
        assert derive_apply_revision_id(**base) != derive_apply_idempotency_key(**base)
        for value in (mutation, derive_apply_revision_id(**base), derive_apply_idempotency_key(**base)):
            assert len(value) == 64 and all(ch in "0123456789abcdef" for ch in value)


class TestTargetRootCorrespondence:
    """服务端到端：报告指向 A 而 guard/依赖指向 B → 任何 SQLite/Files/Blob/
    evidence 写入前以稳定安全错误拒绝（错误不回显路径）。"""

    def test_report_target_mismatch_rejected_zero_write(self, stack: Stack) -> None:
        write_legacy_product(stack.source, "chal-azul-001")
        # 请求目标（A）与 guard 注入的目标根（stack.paths，B）不一致。
        other = stack.tmp_path / "other-target"
        other.mkdir()
        request = migration_request(stack.source, other, ("chal-azul-001",))
        with pytest.raises(ConfigurationError) as exc:
            stack.service().execute(request)
        assert exc.value.details["reason"] == "target_root_mismatch"
        # 零写：guard 的目标根未被创建；请求目标未被创建/触碰。
        assert not os.path.exists(stack.paths.real_data_root)
        assert sorted(os.listdir(other)) == []

    def test_report_target_mismatch_error_never_echoes_paths(self, stack: Stack) -> None:
        write_legacy_product(stack.source, "chal-azul-001")
        marker = stack.tmp_path / "unique-target-secret-name"
        marker.mkdir()
        with pytest.raises(ConfigurationError) as exc:
            stack.service().execute(migration_request(stack.source, marker, ("chal-azul-001",)))
        public = json.dumps(exc.value.to_public(), sort_keys=True)
        assert "unique-target-secret-name" not in public
        assert "secret" not in public.lower() or "secret-name" not in public


class TestContinuationReusesStoredEvidence:
    """续跑不因重新构造 created_at/updated_at 产生假冲突：时间不是确定性 run
    身份；已有证据读取后核对冻结指纹/身份并复用（不改写 identity 时间）。"""

    def test_rerun_after_crash_reuses_stored_evidence_times(self, stack: Stack, monkeypatch) -> None:
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        write_legacy_product(stack.source, "chal-azul-001")
        # 第一次 run：create_run 成功后在媒体阶段崩溃（journal/evidence 未写）。
        _one_shot(monkeypatch, stack.media, "put")
        with pytest.raises(CommerceOpsError):
            stack.service().execute(request)
        run_before = _run_id_of(stack)
        stored_run_before = stack.evidence.get_run(run_before)
        items_before = stack.evidence.list_items(run_before)
        assert stored_run_before is not None and stored_run_before.status is MigrationRunStatus.PENDING
        assert items_before[0].status is MigrationRunStatus.PENDING
        # 第二次 run（同一请求，新时钟刻度）必须匹配既有证据并复用其身份时间，
        # 而不是按重建的 created_at 报假冲突。
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        assert result.run_id == run_before
        stored_run_after = stack.evidence.get_run(run_before)
        assert stored_run_after is not None
        # run 行只有一条；immutable identity（含 created_at）未被改写。
        assert _count(stack.database, "migration_run_intents") == 1
        assert stored_run_after.created_at == stored_run_before.created_at
        assert stored_run_after.source_inventory_sha256 == stored_run_before.source_inventory_sha256
        assert stored_run_after.conversion_plan_sha256 == stored_run_before.conversion_plan_sha256
        items_after = stack.evidence.list_items(run_before)
        assert len(items_after) == 1
        assert items_after[0].created_at == items_before[0].created_at
        assert items_after[0].source_sha256 == items_before[0].source_sha256
        assert items_after[0].conversion_sha256 == items_before[0].conversion_sha256
        assert items_after[0].mutation_id == items_before[0].mutation_id
        assert items_after[0].revision_id == items_before[0].revision_id
        assert items_after[0].status is MigrationRunStatus.COMPLETED

    def test_crash_after_pending_rerun_returns_pending_required_without_rewriting_run(
        self, stack: Stack, monkeypatch
    ) -> None:
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        write_legacy_product(stack.source, "chal-azul-001")
        # finalize 前崩溃：pending journal 已持久（证据复用路径），但 run 行未完成。
        _one_shot(monkeypatch, stack.uow, "finalize_product_success")
        with pytest.raises(CommerceOpsError):
            stack.service().execute(request)
        run_before = _run_id_of(stack)
        stored_before = stack.evidence.get_run(run_before)
        assert stored_before is not None
        result = stack.service().execute(request)  # pending mutation → 不重复写入
        assert result.status == MigrationApplyStatus.PENDING_RECOVERY_REQUIRED
        assert result.run_id == run_before
        stored_after = stack.evidence.get_run(run_before)
        assert stored_after.created_at == stored_before.created_at
        assert _count(stack.database, "migration_run_intents") == 1
        # 随后既有恢复服务收敛，续跑复用同一 run 身份完成。
        summary = stack.recovery().recover_pending()
        assert summary.completed == 1
        final = stack.service().execute(request)
        assert final.status == MigrationApplyStatus.COMPLETED
        assert final.run_id == run_before
        assert stack.evidence.get_run(run_before).created_at == stored_before.created_at


# ---------------------------------------------------------------------------
# 回归：必选 ProductApplyPreconditionChecker（#1）
# ---------------------------------------------------------------------------


class TestRequiredPreconditionChecker:
    def test_constructor_requires_runtime_checkable_precondition(self, stack: Stack) -> None:
        from commerce_ops.application.migration.product_v1.apply_service import (
            ProductV1MigrationApplyService as Svc,
        )

        base = {
            "evidence_repository": stack.evidence,
            "journal_repository": stack.journal,
            "intent_repository": stack.uow,
            "product_apply_intent_repository": stack.sku_intents,
            "revision_metadata_repository": stack.metadata,
            "audit_event_repository": stack.audit,
            "snapshot_repository": stack.files,
            "media_blob_repository": stack.media,
            "sku_registry": stack.sku_registry,
            "unit_of_work": stack.uow,
            "target_guard": stack.guard(),
            "bootstrapper": stack.bootstrapper(),
            "write_lock": stack.lock,
            "system_state_repository": stack.system,
            "clock": stack.clock,
        }
        with pytest.raises(TypeError):
            Svc(**base)  # precondition_checker 缺省必填
        with pytest.raises(InvalidArgumentError) as exc:
            Svc(**base, precondition_checker=None)  # type: ignore[arg-type]
        assert exc.value.details["reason"] == "invalid_type"
        with pytest.raises(InvalidArgumentError):
            Svc(**base, precondition_checker=object())  # type: ignore[arg-type]

    def test_precondition_called_once_per_product_apply(self, stack: Stack) -> None:
        write_two_products(stack.source)
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001", "chal-azul-002"))
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        assert len(stack.precondition.calls) == 2
        # 重放（already_migrated）不触发新业务前置（只读对账）。
        assert stack.service().execute(request).status == MigrationApplyStatus.ALREADY_MIGRATED
        assert len(stack.precondition.calls) == 2

    def test_precondition_denial_leads_to_controlled_needs_review(self, stack: Stack) -> None:
        write_legacy_product(stack.source, "chal-azul-001")
        deny = _RecordingPrecondition(deny=True)
        service = ProductV1MigrationApplyService(
            evidence_repository=stack.evidence,
            journal_repository=stack.journal,
            intent_repository=stack.uow,
            product_apply_intent_repository=stack.sku_intents,
            revision_metadata_repository=stack.metadata,
            audit_event_repository=stack.audit,
            snapshot_repository=stack.files,
            media_blob_repository=stack.media,
            sku_registry=stack.sku_registry,
            unit_of_work=stack.uow,
            target_guard=stack.guard(),
            bootstrapper=stack.bootstrapper(),
            write_lock=stack.lock,
            system_state_repository=stack.system,
            precondition_checker=deny,
            clock=stack.clock,
        )
        result = service.execute(
            migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        )
        assert result.status == MigrationApplyStatus.NEEDS_REVIEW
        assert len(deny.calls) == 1
        by_key = dict(_evidence_items(stack.database))
        assert by_key == {"chal-azul-001": "needs_review"}
        assert _count(stack.database, "mutation_journal") == 0
        assert _count(stack.database, "sku_assignments") == 0


# ---------------------------------------------------------------------------
# 回归：媒体按计划 relative_path 精确匹配（#2）
# ---------------------------------------------------------------------------


class TestMediaExactPathResolution:
    def _payload(self) -> SourceProductPayload:
        from commerce_ops.application.migration.product_v1.source_payload import (
            MediaFilePayload,
            SourceProductPayload,
        )

        content = b"identical-bytes"
        entries = (
            MediaFilePayload(relative_path="media/raw/a1.png", content=content),
            MediaFilePayload(relative_path="media/raw/a1dup.png", content=content),
        )
        return SourceProductPayload(
            product_key="chal-azul-001",
            product_json=json.dumps({"product_key": "chal-azul-001"}).encode("utf-8"),
            media=entries,
        )

    def test_exact_path_resolves_content(self) -> None:
        from commerce_ops.application.migration.product_v1.apply_service import (
            resolve_payload_media_content,
        )
        from commerce_ops.application.migration.product_v1 import LegacyAssetMedia

        content = b"identical-bytes"
        payload = self._payload()
        asset = LegacyAssetMedia(
            asset_key="a1", relative_path="media/raw/a1.png", sha256=_sha256(content)
        )
        assert resolve_payload_media_content(payload, asset) == content

    def test_planned_path_missing_rejected_even_with_identical_bytes_elsewhere(self) -> None:
        """反例：另一路径存在完全相同的字节，但计划路径缺失/错位 → fail-closed。"""
        from commerce_ops.application.migration.product_v1.apply_service import (
            resolve_payload_media_content,
        )
        from commerce_ops.application.migration.product_v1 import LegacyAssetMedia

        content = b"identical-bytes"
        payload = self._payload()
        asset = LegacyAssetMedia(
            asset_key="a1", relative_path="media/raw/missing.png", sha256=_sha256(content)
        )
        with pytest.raises(InvalidStateError) as exc:
            resolve_payload_media_content(payload, asset)
        assert exc.value.details["reason"] == "media_path_missing"

    def test_path_present_but_content_mismatch_rejected(self) -> None:
        from commerce_ops.application.migration.product_v1.apply_service import (
            resolve_payload_media_content,
        )
        from commerce_ops.application.migration.product_v1 import LegacyAssetMedia

        content = b"identical-bytes"
        payload = self._payload()
        asset = LegacyAssetMedia(
            asset_key="a1", relative_path="media/raw/a1.png", sha256=_sha256(b"other-bytes")
        )
        with pytest.raises(InvalidStateError) as exc:
            resolve_payload_media_content(payload, asset)
        assert exc.value.details["reason"] == "media_path_content_mismatch"


# ---------------------------------------------------------------------------
# 回归：completed journal 对账 / SKU allocation 精确核对（#3/#4）
# ---------------------------------------------------------------------------


def _drop_immutability_triggers(db: SQLiteDatabase) -> sqlite3.Connection:
    conn = sqlite3.connect(db.path, autocommit=True)
    conn.row_factory = sqlite3.Row
    for trigger in (
        "mutation_intents_no_update",
        "product_apply_intents_no_update",
        "sku_product_allocations_no_update",
        "sku_assignments_no_update",
    ):
        conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
    return conn


def _complete_journal_with_pending_evidence(stack: Stack, monkeypatch) -> OfflineMigrationRequest:
    """finalize 后、item evidence 前中断：journal completed + evidence pending。"""
    request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
    write_legacy_product(stack.source, "chal-azul-001")
    _one_shot(monkeypatch, stack.evidence, "mark_item_completed")
    with pytest.raises(CommerceOpsError):
        stack.service().execute(request)
    assert _journal_statuses(stack.database) == ["completed"]
    return request


class TestReconcileStrictness:
    def _tamper_intent_product_hash(self, stack: Stack) -> None:
        conn = _drop_immutability_triggers(stack.database)
        try:
            conn.execute(
                "UPDATE mutation_intents SET product_sha256 = ?",
                ("f" * 64,),
            )
        finally:
            conn.close()

    def _tamper_assignment_basis(self, stack: Stack) -> None:
        """只篡改不影响 internal_sku 派生的 basis 事实（color 标签）：Registry 解码
        仍成功，从而精确落到 allocation/plan 的 basis 核对。"""
        conn = _drop_immutability_triggers(stack.database)
        try:
            rows = conn.execute(
                "SELECT basis_json, variant_id FROM sku_assignments"
            ).fetchall()
            for row in rows:
                parsed = json.loads(str(row["basis_json"]))
                parsed["color"] = "verde"
                conn.execute(
                    "UPDATE sku_assignments SET basis_json = ? WHERE variant_id = ?",
                    (json.dumps(parsed, sort_keys=True, separators=(",", ":")), str(row["variant_id"])),
                )
        finally:
            conn.close()

    def _tamper_product_type(self, stack: Stack) -> None:
        conn = _drop_immutability_triggers(stack.database)
        try:
            conn.execute(
                "UPDATE sku_product_allocations SET product_type_key = 'zap'"
            )
        finally:
            conn.close()

    def _tamper_category(self, stack: Stack) -> None:
        """category 参与 internal_sku 派生：同步重算每个 assignment 的 internal_sku，
        使 Registry 解码仍成功，从而只触发 allocation/plan 级精确核对。"""
        from commerce_ops.application.product.sku import (
            SkuGenerationBasis,
            build_internal_sku,
        )

        conn = _drop_immutability_triggers(stack.database)
        try:
            rows = conn.execute(
                "SELECT p.product_number, a.internal_sku, a.basis_json, a.variant_id"
                " FROM sku_assignments AS a"
                " JOIN sku_product_allocations AS p ON p.product_id = a.product_id"
                " WHERE p.product_key = 'chal-azul-001'"
            ).fetchall()
            conn.execute(
                "UPDATE sku_product_allocations SET category_code = 'ZZZ'"
                " WHERE product_key = 'chal-azul-001'"
            )
            for row in rows:
                basis = SkuGenerationBasis(**json.loads(str(row["basis_json"])))
                new_sku = build_internal_sku("ZZZ", int(row["product_number"]), basis)
                conn.execute(
                    "UPDATE sku_assignments SET internal_sku = ? WHERE variant_id = ?",
                    (new_sku, str(row["variant_id"])),
                )
        finally:
            conn.close()

    def test_pending_reconcile_tampered_intent_goes_needs_review(
        self, stack: Stack, monkeypatch
    ) -> None:
        request = _complete_journal_with_pending_evidence(stack, monkeypatch)
        self._tamper_intent_product_hash(stack)
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.NEEDS_REVIEW
        assert _evidence_items(stack.database) == [("chal-azul-001", "needs_review")]

    def test_pending_reconcile_tampered_basis_goes_needs_review(self, stack: Stack, monkeypatch) -> None:
        request = _complete_journal_with_pending_evidence(stack, monkeypatch)
        self._tamper_assignment_basis(stack)
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.NEEDS_REVIEW
        assert _evidence_items(stack.database) == [("chal-azul-001", "needs_review")]

    def test_pending_reconcile_tampered_category_rejected_by_guard(self, stack: Stack, monkeypatch) -> None:
        """pending reconcile + category 篡改：重写 assignment internal_sku 使 run 派生
        的 inventory ledger（balances/movements/operations，行键=internal_sku）失配。
        migration 11 起该篡改在续跑 guard 预检即以 ConfigurationError
        ``unknown_target_content`` fail-closed（零写），不再走到服务层 reconcile
        分类——不破坏 ledger 归属的 basis/type/intent 篡改仍由服务层 needs_review 覆盖。"""
        request = _complete_journal_with_pending_evidence(stack, monkeypatch)
        self._tamper_category(stack)
        with pytest.raises(ConfigurationError) as exc:
            stack.service().execute(request)
        assert exc.value.details["reason"] == "unknown_target_content"
        # 零新增：guard 只读拒绝，journal/evidence 未被改写。
        assert _journal_statuses(stack.database) == ["completed"]
        assert _count(stack.database, "migration_run_intents") == 1
        assert _count(stack.database, "migration_product_evidence") == 1

    def test_pending_reconcile_tampered_product_identity_goes_needs_review(
        self, stack: Stack, monkeypatch
    ) -> None:
        request = _complete_journal_with_pending_evidence(stack, monkeypatch)
        self._tamper_product_type(stack)
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.NEEDS_REVIEW
        assert _evidence_items(stack.database) == [("chal-azul-001", "needs_review")]

    def test_completed_item_tamper_fails_closed_public_error(self, stack: Stack) -> None:
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        write_legacy_product(stack.source, "chal-azul-001")
        first = stack.service().execute(request)
        assert first.status == MigrationApplyStatus.COMPLETED
        self._tamper_assignment_basis(stack)
        with pytest.raises(InvalidStateError) as exc:
            stack.service().execute(request)
        assert exc.value.details["reason"] == "completed_apply_inconsistent"
        # 公开错误不回显路径/正文，且不是内部 review 类型。
        assert "chal-azul-001" not in json.dumps(exc.value.to_public())
        assert type(exc.value).__name__ not in ("_ProductReview", "_VerifyMismatch")

    def test_completed_item_missing_media_blob_fails_closed(self, stack: Stack) -> None:
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        write_legacy_product(stack.source, "chal-azul-001")
        assert stack.service().execute(request).status == MigrationApplyStatus.COMPLETED
        blob = os.listdir(stack.paths.media_blobs_root)[0]
        os.remove(os.path.join(stack.paths.media_blobs_root, blob))
        with pytest.raises(InvalidStateError) as exc:
            stack.service().execute(request)
        assert exc.value.details["reason"] == "completed_apply_inconsistent"


# ---------------------------------------------------------------------------
# 回归：bootstrap 例外（锁外纯布局/schema 引导）——幂等、二次锁内 guard、
# 半初始化/并发可重复收敛（#7）
# ---------------------------------------------------------------------------


    def test_completed_item_tamper_category_fails_closed(self, stack: Stack) -> None:
        """已完成 run 重放 + category 篡改：internal_sku 重写使 run 派生的 inventory
        ledger 失配 → guard 预检以 ConfigurationError ``unknown_target_content``
        fail-closed（零写）——不产生服务层 completed_apply_inconsistent；后者仍由
        不破坏 ledger 归属的 basis/类型等篡改覆盖。"""
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        write_legacy_product(stack.source, "chal-azul-001")
        assert stack.service().execute(request).status == MigrationApplyStatus.COMPLETED
        self._tamper_category(stack)
        with pytest.raises(ConfigurationError) as exc:
            stack.service().execute(request)
        assert exc.value.details["reason"] == "unknown_target_content"
        # 重放零写：guard 拒绝发生在任何写入前。
        assert _count(stack.database, "migration_run_intents") == 1
        assert _count(stack.database, "migration_product_evidence") == 1

    def test_completed_run_replay_corrupt_blob_not_already_migrated(self, stack: Stack) -> None:
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        write_legacy_product(stack.source, "chal-azul-001")
        assert stack.service().execute(request).status == MigrationApplyStatus.COMPLETED
        blob_dir = Path(stack.paths.media_blobs_root)
        blob_name = os.listdir(blob_dir)[0]
        # 覆盖为与文件名不符的内容（内容哈希失效）。
        (blob_dir / blob_name).write_bytes(b"corrupted-content")
        with pytest.raises(CommerceOpsError):
            stack.service().execute(request)
        # 计数器/evidence 未被新增或改写（重放零写）。
        assert _count(stack.database, "migration_run_intents") == 1
        assert _count(stack.database, "migration_product_evidence") == 1

class TestBootstrapExceptionConvergence:
    def test_partial_layout_without_db_converges(self, stack: Stack) -> None:
        write_legacy_product(stack.source, "chal-azul-001")
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        # 半初始化：只有受管根 + db 目录（无其它目录/无 db 文件）。
        Path(stack.paths.real_data_root).mkdir()
        (Path(stack.paths.real_data_root) / "db").mkdir()
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        # 布局已补齐；重复执行幂等收敛到 already_migrated（零新增）。
        assert os.path.isdir(stack.paths.revisions_root)
        assert os.path.isdir(stack.paths.media_blobs_root)
        assert stack.service().execute(request).status == MigrationApplyStatus.ALREADY_MIGRATED
        assert _count(stack.database, "migration_run_intents") == 1

    def test_empty_unmigrated_db_file_converges(self, stack: Stack) -> None:
        from commerce_ops.infrastructure.sqlite import get_migrations

        write_legacy_product(stack.source, "chal-azul-001")
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        stack.paths.initialize()
        conn = sqlite3.connect(stack.database.path)  # 空 SQLite 文件（无表）
        conn.close()
        result = stack.service().execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        # 跟随正式 migration registry，不硬编码迁移数量（当前注册表 1..current）。
        assert _count(stack.database, "schema_migrations") == len(get_migrations())
        assert stack.service().execute(request).status == MigrationApplyStatus.ALREADY_MIGRATED

    def test_concurrent_identical_requests_converge(self, stack: Stack) -> None:
        import threading

        write_two_products(stack.source)
        request = migration_request(
            stack.source, stack.target_path, ("chal-azul-001", "chal-azul-002")
        )
        lock_path = Path(stack.paths.db_path + ".lock")
        results: list[str] = []

        def make_service() -> ProductV1MigrationApplyService:
            return ProductV1MigrationApplyService(
                evidence_repository=stack.evidence,
                journal_repository=stack.journal,
                intent_repository=stack.uow,
                product_apply_intent_repository=stack.sku_intents,
                revision_metadata_repository=stack.metadata,
                audit_event_repository=stack.audit,
                snapshot_repository=stack.files,
                media_blob_repository=stack.media,
                sku_registry=stack.sku_registry,
                unit_of_work=stack.uow,
                target_guard=stack.guard(),
                bootstrapper=stack.bootstrapper(),
                write_lock=GlobalWriteLock(lock_path),
                system_state_repository=stack.system,
                precondition_checker=_RecordingPrecondition(),
                clock=_TickClock(),
            )

        def run() -> None:
            try:
                outcome = make_service().execute(request)
                results.append(outcome.status)
            except CommerceOpsError as exc:  # pragma: no cover - 期望收敛
                results.append("error:" + str(exc.details.get("reason", "?")))

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert sorted(results) == ["already_migrated", "completed"]
        # 收敛为单个已完成 run，无重复 SKU/evidence。
        assert _count(stack.database, "migration_run_intents") == 1
        assert _count(stack.database, "sku_product_allocations") == 2
        assert _count(stack.database, "sku_assignments") == 4
        run_id = _run_id_of(stack)
        run_row = stack.evidence.get_run(run_id)
        assert run_row is not None and run_row.status is MigrationRunStatus.COMPLETED



# ---------------------------------------------------------------------------
# S7-04d：sku_allocation_sha256 只覆盖稳定业务分配事实（不含 assigned_at）
# ---------------------------------------------------------------------------


class TestSkuAllocationFingerprintStability:
    """最小直接指纹稳定性测试：业务分配内容完全相同、仅 assigned_at（运行时
    时间）不同 → sku_allocation_sha256 必须相同（时间不进入证据指纹）。"""

    def test_fingerprint_identical_when_only_assigned_at_differs(self) -> None:
        basis = SkuGenerationBasis(
            style_key="style-1",
            style_code="EST",
            color="azul",
            color_code="AZU",
            size="m",
            size_code="M",
        )

        def make(assigned_at: dt.datetime) -> SkuAllocationResult:
            return SkuAllocationResult(
                product_id="pid-chal-azul-001",
                product_key="chal-azul-001",
                product_type_key="chal",
                category_code="CHA",
                product_number=1,
                product_legacy_key=True,
                assignments=(
                    SkuAssignment(
                        internal_sku=build_internal_sku("CHA", 1, basis),
                        product_id="pid-chal-azul-001",
                        product_key="chal-azul-001",
                        product_type_key="chal",
                        variant_id="v-azul-m",
                        variant_key="azul-m",
                        category_code="CHA",
                        product_number=1,
                        basis=basis,
                        product_legacy_key=True,
                        variant_legacy_key=True,
                        assigned_at=assigned_at,
                    ),
                ),
            )

        digest = sku_allocation_sha256(make(_at(60)))
        assert make(_at(61)).assignments[0].assigned_at != make(_at(60)).assignments[0].assigned_at
        assert sku_allocation_sha256(make(_at(61))) == digest
        assert (
            sku_allocation_sha256(make(_at(60) + dt.timedelta(microseconds=1))) == digest
        )

# ---------------------------------------------------------------------------
# S7-04f：迁移 Gallery seed（注入真实 SQLiteProductGalleryRepository）
# ---------------------------------------------------------------------------


def _seeded_service(stack: Stack):
    """注入真实 SQLiteProductGalleryRepository 的迁移服务（既有 Stack.service()
    保持不注入 → 既有真实栈/重放语义零回归；本助手只供 Gallery seed 定向测试）。"""
    from commerce_ops.infrastructure.sqlite.gallery_repository import (
        SQLiteProductGalleryRepository,
    )

    gallery = SQLiteProductGalleryRepository(stack.database)
    service = ProductV1MigrationApplyService(
        evidence_repository=stack.evidence,
        journal_repository=stack.journal,
        intent_repository=stack.uow,
        product_apply_intent_repository=stack.sku_intents,
        revision_metadata_repository=stack.metadata,
        audit_event_repository=stack.audit,
        snapshot_repository=stack.files,
        media_blob_repository=stack.media,
        sku_registry=stack.sku_registry,
        unit_of_work=stack.uow,
        target_guard=stack.guard(),
        bootstrapper=stack.bootstrapper(),
        write_lock=stack.lock,
        system_state_repository=stack.system,
        precondition_checker=_RecordingPrecondition(),
        clock=stack.clock,
        gallery_repository=gallery,
    )
    return service, gallery


class TestMigrationGallerySeed:
    """S7-04f Gallery seed 代表性子集：真实栈成功主链路 + 幂等恢复 + 缺 metadata
    fail-closed（不注入 Gallery 的既有 88 项语义由既有回归覆盖，此处不重复）。"""

    def test_seeded_apply_writes_gallery_rows_and_query_reads_revision_media(
        self, stack: Stack
    ) -> None:
        """成功主链路：真实双商品 apply completed 后每个源媒体 SHA 均有全局
        media_asset_facts + 对应 product_gallery_assets，Gallery list/read 可读到
        Revision 引用的媒体（内容与源字节一致）。"""
        from commerce_ops.application.contracts import Capability as _Capability
        from commerce_ops.application.media.gallery_service import GalleryQueryService

        write_two_products(stack.source)
        request = migration_request(
            stack.source, stack.target_path, ("chal-azul-001", "chal-azul-002")
        )
        service, gallery = _seeded_service(stack)
        result = service.execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        assert result.product_count == 2 and result.completed_products == 2
        assert _journal_statuses(stack.database) == ["completed", "completed"]
        assert _count(stack.database, "media_asset_facts") == 3  # 共享内容 SHA
        assert _count(stack.database, "product_gallery_assets") == 6

        class _Exists:
            def exists(self, product_key: object) -> bool:
                return bool(
                    _rows(
                        stack.database,
                        "SELECT 1 FROM product_revisions WHERE product_key = ?",
                        (str(product_key),),
                    )
                )

        query = GalleryQueryService(
            gallery=gallery, media_blobs=stack.media, existence=_Exists()
        )
        read_ctx = ExecutionContext(
            actor="viewer-1", source=Source.CLI,
            capabilities=[_Capability.READ], request_id="req-1",
        )
        source_001 = stack.source / "chal-azul-001"
        listed = query.list("chal-azul-001", read_ctx)
        assert sorted(view.basename for view in listed) == [
            "a1.png", "a2.png", "a3.png",
        ]
        for view in listed:
            content = query.read("chal-azul-001", view.sha256, read_ctx)
            expected = (source_001 / ("media/raw/" + view.basename)).read_bytes()
            assert content.content == expected
            assert (content.image_format, view.width, view.height) == ("png", 1200, 1600)

    def test_crash_before_seed_reconciles_and_converges(
        self, stack: Stack, monkeypatch
    ) -> None:
        """幂等/恢复：seed 前崩溃留 journal completed + evidence pending + 零
        seed 行（不误报 completed）；续跑经对账路径补齐 seed 与 evidence 收敛。"""
        write_legacy_product(stack.source, "chal-azul-001")
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        service, gallery = _seeded_service(stack)
        _one_shot(monkeypatch, gallery, "register")
        with pytest.raises(CommerceOpsError):
            service.execute(request)
        assert _journal_statuses(stack.database) == ["completed"]
        assert _count(stack.database, "product_gallery_assets") == 0
        result = service.execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        assert _evidence_items(stack.database) == [("chal-azul-001", "completed")]
        assert _count(stack.database, "product_gallery_assets") == 3
        assert _count(stack.database, "sku_assignments") == 2  # 不重复分配

    def test_incomplete_media_metadata_fails_closed_zero_write(self, stack: Stack) -> None:
        """fail-closed：任一计划媒体缺 mapping 事实 → 转换层 blocked 目标零写；
        build_gallery_seed_assets 对同一输入直接稳定拒绝（gallery_metadata_missing，
        只带 count，不回显 sha）。"""
        from commerce_ops.application.migration.product_v1 import (
            ConversionRequest,
            ConversionStatus,
            convert_product,
        )
        from commerce_ops.application.migration.product_v1.apply_service import (
            build_gallery_seed_assets,
        )
        from test_product_v1_conversion import _snapshot

        write_legacy_product(stack.source, "chal-azul-001")
        target = stack.target_path
        config = dict(conversion_config())
        config["media_metadata"] = tuple(config["media_metadata"])[1:]  # 缺 a1 事实
        outcome = _seeded_service(stack)[0].execute(
            migration_request(stack.source, target, ("chal-azul-001",), **config)
        )
        assert outcome.status == MigrationApplyStatus.BLOCKED
        assert "media_missing_metadata" in [
            issue.code for blocked in outcome.blocked_products for issue in blocked.issues
        ]
        assert not target.exists()
        snapshot = _snapshot(_legacy_doc("chal-azul-001"), _legacy_media())
        report = convert_product(
            ConversionRequest(snapshot=snapshot, **conversion_config())
        )
        assert report.status is ConversionStatus.READY and report.media_plan is not None
        with pytest.raises(InvalidArgumentError) as exc:
            build_gallery_seed_assets(
                product_key="chal-azul-001",
                media_plan=report.media_plan,
                source_snapshot=snapshot,
                media_metadata=config["media_metadata"],
                created_by="operator",
                created_at=_at(1),
            )
        assert exc.value.details == {
            "field": "media_metadata",
            "reason": "gallery_metadata_missing",
            "count": 1,
        }

    def test_duplicate_relative_paths_share_sha_emit_single_asset_first_basename(
        self, stack: Stack
    ) -> None:
        """回归（S7-04f gallery_conflict 误报）：同一 product_key 下两个不同
        relative_path 内容 SHA 相同（同字节媒体被复制/多处引用）时，Gallery 身份
        (product_key, sha256) 决定只登记一条 ``ProductGalleryAsset``——取
        ``MediaConversionPlan.assets`` 稳定顺序（按 asset_key 升序）中该 sha256
        首个相对路径的 basename 作规范文件名；不同 SHA 仍各自登记。结果确定性、
        跨目标一致，不再向 register 提交同 (product_key, sha256) 而 basename
        漂移的重复行（即原误报 gallery_conflict 的来源）。"""
        from commerce_ops.application.migration.product_v1 import (
            LegacyAssetMedia,
            MediaConversionPlan,
            VariantMediaBinding,
        )
        from commerce_ops.application.migration.product_v1.apply_service import (
            build_gallery_seed_assets,
        )
        from test_product_v1_conversion import _snapshot

        shared = b"png-shared"
        other = b"png-other"
        shared_sha = _sha256(shared)
        other_sha = _sha256(other)
        # asset_key 升序 = media_plan 稳定顺序：a1 是该 sha256 首个相对路径。
        plan = MediaConversionPlan(
            assets=(
                LegacyAssetMedia(
                    asset_key="a1",
                    relative_path="media/raw/a1.png",
                    sha256=shared_sha,
                ),
                LegacyAssetMedia(
                    asset_key="a2",
                    relative_path="media/raw/a1dup.png",
                    sha256=shared_sha,
                ),
                LegacyAssetMedia(
                    asset_key="a3",
                    relative_path="media/raw/a3.png",
                    sha256=other_sha,
                ),
            ),
            variant_bindings=(
                VariantMediaBinding(
                    variant_key="azul-m",
                    hero_asset_keys=(),
                    detail_asset_keys=("a1", "a2", "a3"),
                ),
            ),
        )
        snapshot = _snapshot(
            _legacy_doc("chal-azul-001"),
            {
                "media/raw/a1.png": shared,
                "media/raw/a1dup.png": shared,
                "media/raw/a3.png": other,
            },
        )
        metadata = (
            MediaMetadataFact(
                sha256=shared_sha, image_format="png", width=1200, height=1600
            ),
            MediaMetadataFact(
                sha256=other_sha, image_format="png", width=1200, height=1600
            ),
        )
        assets = build_gallery_seed_assets(
            product_key="chal-azul-001",
            media_plan=plan,
            source_snapshot=snapshot,
            media_metadata=metadata,
            created_by="operator",
            created_at=_at(1),
        )
        assert [asset.sha256 for asset in assets] == [shared_sha, other_sha]
        # 同 sha 两个相对路径 → 只登记一条，basename = 稳定顺序首个相对路径末段。
        assert len(assets) == 2
        by_sha = {asset.sha256: asset for asset in assets}
        assert by_sha[shared_sha].basename == "a1.png"
        assert by_sha[shared_sha].byte_size == len(shared)
        assert by_sha[other_sha].basename == "a3.png"
        assert by_sha[other_sha].byte_size == len(other)
        # 确定性：同一输入重复调用 → 同一产物（跨目标/续跑一致）。
        again = build_gallery_seed_assets(
            product_key="chal-azul-001",
            media_plan=plan,
            source_snapshot=snapshot,
            media_metadata=metadata,
            created_by="operator",
            created_at=_at(1),
        )
        assert again == assets



# ---------------------------------------------------------------------------
# S7-04i：gallery_seed_required 显式目标归属合同（注入 vs 未注入互相不误放行）
# ---------------------------------------------------------------------------


class TestMigrationGalleryExpectationContract:
    """``TargetExpectation.gallery_seed_required`` 由服务按是否注入
    ``gallery_repository`` 显式设置（S7-04i）：

    - 字段不进入 run_id/evidence/业务指纹：注入与未注入执行器对同一请求在两个
      独立目标上的 run_id 完全一致；
    - 同一目标由另一执行器复跑必须 fail-closed（注入执行器不能放行无 seed 目标，
      未注入执行器不能放行 seed 目标）——guard 按显式字段而非表内容判定；
    - 各自 completed 目标可幂等复跑（未注入：三媒体表全空；注入：full seed）。
    """

    def test_run_id_identical_across_injected_and_plain_executors(
        self, stack: Stack
    ) -> None:
        """字段不进入 run identity：同一请求在注入/未注入两个独立目标上的
        run_id 完全一致（双目标业务快照一致；仅 Gallery 派生行不同）。"""
        write_legacy_product(stack.source, "chal-azul-001")
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        plain = stack.service().execute(request)
        assert plain.status == MigrationApplyStatus.COMPLETED
        assert _count(stack.database, "media_asset_facts") == 0
        assert _count(stack.database, "product_gallery_assets") == 0
        # 第二个独立目标根复用**同一源树**（run_id 派生自源路径/事实/计划指纹，
        # 与目标根、是否注入 Gallery、时钟无关）。
        second = _make_stack(stack.tmp_path / "gallery-expect-second")
        seeded, _gallery = _seeded_service(second)
        gallery_result = seeded.execute(
            migration_request(stack.source, second.target_path, ("chal-azul-001",))
        )
        assert gallery_result.status == MigrationApplyStatus.COMPLETED
        assert _count(second.database, "media_asset_facts") == 3
        assert _count(second.database, "product_gallery_assets") == 3
        assert gallery_result.run_id == plain.run_id

    def test_plain_completed_target_replayed_by_seeded_executor_fail_closed(
        self, stack: Stack
    ) -> None:
        """注入 Gallery 的执行器不能放行无 seed 的 completed 目标（seed-less 旧
        目标应重新迁移）：复跑必须 unknown_rows fail-closed 且零新增。"""
        write_legacy_product(stack.source, "chal-azul-001")
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        first = stack.service().execute(request)
        assert first.status == MigrationApplyStatus.COMPLETED
        db_before = _db_counts(stack)
        seeded, _gallery = _seeded_service(stack)
        with pytest.raises(ConflictError) as exc:
            seeded.execute(request)
        assert exc.value.details["reason"] == "unknown_rows"
        assert _db_counts(stack) == db_before
        assert _count(stack.database, "media_asset_facts") == 0
        assert _count(stack.database, "product_gallery_assets") == 0

    def test_seeded_completed_target_replayed_by_plain_executor_fail_closed(
        self, stack: Stack
    ) -> None:
        """未注入 Gallery 的执行器不能放行 seed 目标：复跑必须 unknown_rows
        fail-closed 且零新增（run/媒体行均不被触碰）。"""
        write_legacy_product(stack.source, "chal-azul-001")
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        seeded, _gallery = _seeded_service(stack)
        first = seeded.execute(request)
        assert first.status == MigrationApplyStatus.COMPLETED
        db_before = _db_counts(stack)
        with pytest.raises(ConflictError) as exc:
            stack.service().execute(request)
        assert exc.value.details["reason"] == "unknown_rows"
        assert _db_counts(stack) == db_before
        assert _count(stack.database, "media_asset_facts") == 3
        assert _count(stack.database, "product_gallery_assets") == 3

# ---------------------------------------------------------------------------
# S7-04k：迁移初始主图 seed（hero_seed_required=True 的真实服务）
# ---------------------------------------------------------------------------


def _hero_seed_service(stack: Stack):
    """S7-04k 开启初始主图 seed 的迁移服务（既有 ``Stack.service()`` 保持默认
    关闭 → 既有真实栈/重放语义零回归；本助手只供初始主图 seed 定向测试）。

    ``SQLiteProductApplyIntentRepository`` 提供 Hero intent 读取面（对账/重放读回
    持久 intent），满足服务构造要求（``hero_seed_required=True``）。"""
    service = ProductV1MigrationApplyService(
        evidence_repository=stack.evidence,
        journal_repository=stack.journal,
        intent_repository=stack.uow,
        product_apply_intent_repository=stack.sku_intents,
        revision_metadata_repository=stack.metadata,
        audit_event_repository=stack.audit,
        snapshot_repository=stack.files,
        media_blob_repository=stack.media,
        sku_registry=stack.sku_registry,
        unit_of_work=stack.uow,
        target_guard=stack.guard(),
        bootstrapper=stack.bootstrapper(),
        write_lock=stack.lock,
        system_state_repository=stack.system,
        precondition_checker=_RecordingPrecondition(),
        clock=stack.clock,
        hero_seed_required=True,
    )
    return service


def _hero_rows(db: SQLiteDatabase) -> tuple[list[dict[str, object]], ...]:
    """Hero 三表行（字典；去掉时间列外的字段原样保留）。"""
    from commerce_ops.infrastructure.sqlite import SQLiteDatabase as _DB

    conn = sqlite3.connect(db.path, autocommit=True)
    try:
        conn.row_factory = sqlite3.Row
        intents = [
            dict(row)
            for row in conn.execute(
                "SELECT mutation_id, hero_intent_json FROM product_initial_hero_intents"
            )
        ]
        versions = [
            dict(row)
            for row in conn.execute(
                "SELECT hero_version_id, product_key, version_name, name_key,"
                " source_mutation_id, status, created_by FROM hero_versions"
            )
        ]
        bindings = [
            dict(row)
            for row in conn.execute(
                "SELECT hero_version_id, variant_id, sort_order, media_sha256"
                " FROM hero_version_bindings"
            )
        ]
    finally:
        conn.close()
    return intents, versions, bindings


class TestMigrationHeroSeed:
    """S7-04k 初始主图 seed 代表性子集：真实栈成功主链路 + 确定性派生 +
    幂等重放 + 崩溃恢复（pending/evidence 两窗口）+ 显式主图/首 detail 回退/
    无任何图片与多主图 fail-closed + 构造契约。"""

    def test_hero_seeded_apply_writes_one_ready_inicial_version_per_product(
        self, stack: Stack
    ) -> None:
        """成功主链路：真实双商品 hero-seeded apply completed 后每个商品产生且只
        产生一个名称为 ``Inicial`` 的 READY Hero Version；每活动 Variant 恰一条
        hero 绑定（sha == 计划唯一 hero 资产 a1），intent 行/版本行/绑定行与
        SKU/intent/journal 同事务落库。"""
        from commerce_ops.application.migration.product_v1.apply_service import (
            derive_hero_version_id,
        )

        write_two_products(stack.source)
        request = migration_request(
            stack.source, stack.target_path, ("chal-azul-001", "chal-azul-002")
        )
        result = _hero_seed_service(stack).execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        intents, versions, bindings = _hero_rows(stack.database)
        assert len(intents) == 2 and len(versions) == 2
        hero_sha = _sha256(b"png-a1")  # fixture 唯一 hero 资产 a1
        run = stack.evidence.get_run(result.run_id)
        items = stack.evidence.list_items(result.run_id)
        assert run is not None
        by_key = {item.product_key: item for item in items}
        for product_key in ("chal-azul-001", "chal-azul-002"):
            item = by_key[product_key]
            expected_id = derive_hero_version_id(
                product_key=product_key,
                source_sha256=item.source_sha256,
                conversion_sha256=item.conversion_sha256,
            )
            version = next(v for v in versions if v["product_key"] == product_key)
            assert version["hero_version_id"] == expected_id
            assert version["version_name"] == "Inicial"
            assert version["name_key"] == "inicial"
            assert version["status"] == "ready"
            assert version["created_by"] == "operator"
            assert version["source_mutation_id"] == item.mutation_id
            intent = next(
                i for i in intents if i["mutation_id"] == item.mutation_id
            )
            assert f'"hero_version_id":"{expected_id}"' in str(intent["hero_intent_json"])
            assert f'"product_key":"{product_key}"' in str(intent["hero_intent_json"])
        # 每活动 Variant 恰一条绑定：绑定 variant 集合 == SKU 分配 variant 集合，
        # 绑定 sha 全部来自计划唯一 hero 资产。
        product_bindings: dict[str, list[dict[str, object]]] = {}
        for version in versions:
            key = str(version["product_key"])
            product_bindings.setdefault(key, []).extend(
                b for b in bindings if b["hero_version_id"] == version["hero_version_id"]
            )
        for product_key in ("chal-azul-001", "chal-azul-002"):
            product_shas = {b["media_sha256"] for b in product_bindings[product_key]}
            assert product_shas == {hero_sha}
            sku_variant_ids = {
                str(row["variant_id"])
                for row in _rows(
                    stack.database,
                    "SELECT a.variant_id FROM sku_assignments AS a"
                    " JOIN sku_product_allocations AS p USING (product_id)"
                    " WHERE p.product_key = ?",
                    (product_key,),
                )
            }
            binding_variant_ids = {b["variant_id"] for b in product_bindings[product_key]}
            assert binding_variant_ids == sku_variant_ids
            assert len(product_bindings[product_key]) == len(sku_variant_ids)

    def test_hero_identity_deterministic_across_independent_targets(
        self, stack: Stack
    ) -> None:
        """确定性：同一源在两个独立 hero-seeded 目标上的 run_id 与逐商品
        hero_version_id/bindings 完全一致（不依赖时钟/目标根）。"""
        from commerce_ops.application.migration.product_v1.apply_service import (
            derive_hero_version_id,
        )

        write_two_products(stack.source)
        request = migration_request(
            stack.source, stack.target_path, ("chal-azul-001", "chal-azul-002")
        )
        first = _hero_seed_service(stack).execute(request)
        assert first.status == MigrationApplyStatus.COMPLETED
        second_stack = _make_stack(stack.tmp_path / "hero-second")
        second = _hero_seed_service(second_stack).execute(
            migration_request(stack.source, second_stack.target_path, ("chal-azul-001", "chal-azul-002"))
        )
        assert second.status == MigrationApplyStatus.COMPLETED
        assert second.run_id == first.run_id
        _, first_versions, first_bindings = _hero_rows(stack.database)
        _, second_versions, second_bindings = _hero_rows(second_stack.database)
        assert sorted(
            (v["product_key"], v["hero_version_id"], v["version_name"])
            for v in first_versions
        ) == sorted(
            (v["product_key"], v["hero_version_id"], v["version_name"])
            for v in second_versions
        )
        assert sorted(tuple(sorted(b.items())) for b in first_bindings) == sorted(
            tuple(sorted(b.items())) for b in second_bindings
        )
        items = stack.evidence.list_items(first.run_id)
        for item in items:
            expected_id = derive_hero_version_id(
                product_key=item.product_key,
                source_sha256=item.source_sha256,
                conversion_sha256=item.conversion_sha256,
            )
            assert any(v["hero_version_id"] == expected_id for v in first_versions)

    def test_hero_seeded_completed_replay_zero_write(self, stack: Stack) -> None:
        """幂等重放：hero-seeded completed 目标二次 execute → already_migrated；
        Hero 三表行/DB 计数/journal 时间戳零变化（guard MATCHING_RUN 精确验证本
        run Hero 三表后零写重放）。"""
        write_legacy_product(stack.source, "chal-azul-001")
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        service = _hero_seed_service(stack)
        first = service.execute(request)
        assert first.status == MigrationApplyStatus.COMPLETED
        intents_before, versions_before, bindings_before = _hero_rows(stack.database)
        journal_before = _rows(
            stack.database,
            "SELECT status, created_at, updated_at, completed_at FROM mutation_journal",
        )
        db_before = _db_counts(stack)
        replay = service.execute(request)
        assert replay.status == MigrationApplyStatus.ALREADY_MIGRATED
        assert _hero_rows(stack.database) == (intents_before, versions_before, bindings_before)
        assert _rows(
            stack.database,
            "SELECT status, created_at, updated_at, completed_at FROM mutation_journal",
        ) == journal_before
        assert _db_counts(stack) == db_before

    def test_crash_after_finalize_before_evidence_reconciles_hero_rows(
        self, stack: Stack, monkeypatch
    ) -> None:
        """恢复窗口 C：journal completed + 全套 Hero 行 + evidence pending 时续跑
        经对账补齐 evidence 收敛（Hero 行不重复、不漂移）。"""
        write_legacy_product(stack.source, "chal-azul-001")
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        service = _hero_seed_service(stack)
        _one_shot(monkeypatch, stack.evidence, "mark_item_completed")
        with pytest.raises(CommerceOpsError):
            service.execute(request)
        assert _journal_statuses(stack.database) == ["completed"]
        _, versions_before, bindings_before = _hero_rows(stack.database)
        assert len(versions_before) == 1 and len(bindings_before) == 2
        result = service.execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        _, versions_after, bindings_after = _hero_rows(stack.database)
        assert versions_after == versions_before and bindings_after == bindings_before
        assert _evidence_items(stack.database) == [("chal-azul-001", "completed")]
        assert _count(stack.database, "sku_assignments") == 2  # 不重复分配

    def test_crash_after_pending_hero_intent_recovers_then_completes(
        self, stack: Stack, monkeypatch
    ) -> None:
        """恢复窗口 B：finalize 前崩溃留 journal pending + immutable intent 行
        （无版本行）；迁移续跑返回 pending_recovery_required；既有启动恢复在同一
        事务补齐 READY Hero Version/绑定后，迁移重放经对账 completed。"""
        write_legacy_product(stack.source, "chal-azul-001")
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        service = _hero_seed_service(stack)
        _one_shot(monkeypatch, stack.uow, "finalize_product_success")
        with pytest.raises(CommerceOpsError):
            service.execute(request)
        intents, versions, _bindings = _hero_rows(stack.database)
        assert len(intents) == 1 and len(versions) == 0  # 崩溃窗口 B：intent 先行
        result = service.execute(request)
        assert result.status == MigrationApplyStatus.PENDING_RECOVERY_REQUIRED
        summary = stack.recovery().recover_pending()
        assert summary.completed == 1
        _intents, versions, bindings = _hero_rows(stack.database)
        assert len(versions) == 1 and len(bindings) == 2  # 恢复补齐 READY 版本
        assert versions[0]["status"] == "ready"
        result = service.execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        assert _count(stack.database, "sku_assignments") == 2
        assert _evidence_items(stack.database) == [("chal-azul-001", "completed")]

    def test_hero_seed_constructor_requires_hero_capable_repository(
        self, stack: Stack
    ) -> None:
        """构造契约：hero_seed_required=True 必须落在提供 Hero intent 读取面的
        product-apply intent 仓储上（fail-closed，防止 Hero 意图被静默丢弃）。"""
        from commerce_ops.application.migration.product_v1.apply_service import (
            ProductV1MigrationApplyService as _Service,
        )

        class _SkuOnlyIntentRepository:
            """只提供 SKU intent 读取面的仓储（无 get_hero_intent）。"""

            def get(self, mutation_id: str):
                return None

        with pytest.raises(InvalidArgumentError) as exc:
            _Service(
                evidence_repository=stack.evidence,
                journal_repository=stack.journal,
                intent_repository=stack.uow,
                product_apply_intent_repository=_SkuOnlyIntentRepository(),
                revision_metadata_repository=stack.metadata,
                audit_event_repository=stack.audit,
                snapshot_repository=stack.files,
                media_blob_repository=stack.media,
                sku_registry=stack.sku_registry,
                unit_of_work=stack.uow,
                target_guard=stack.guard(),
                bootstrapper=stack.bootstrapper(),
                write_lock=stack.lock,
                system_state_repository=stack.system,
                precondition_checker=_RecordingPrecondition(),
                clock=stack.clock,
                hero_seed_required=True,
            )
        assert exc.value.details["reason"] == "hero_intent_repository_required"

    def test_hero_seed_builder_explicit_hero_and_first_detail_fallback(
        self, stack: Stack
    ) -> None:
        """确定性规则（Codex 复核真实源数据后的冻结合同）：hero_asset_keys 恰 1
        个 → 用显式主图；为空 → 确定性回退到有序 detail_asset_keys[0] 的 SHA
        （detail 列表保持不变，同 SHA 可跨 hero/detail 角色复用）。"""
        from commerce_ops.application.migration.product_v1 import (
            ConversionRequest,
            ConversionStatus,
            convert_product,
        )
        from commerce_ops.application.migration.product_v1.apply_service import (
            build_initial_hero_version_intent,
        )
        from test_product_v1_conversion import _snapshot

        write_legacy_product(stack.source, "chal-azul-001")
        # 显式主图 fixture：两个 Variant 的 hero_asset_keys 都是 ('a1',)。
        snapshot = _snapshot(_legacy_doc("chal-azul-001"), _legacy_media())
        report = convert_product(
            ConversionRequest(snapshot=snapshot, **conversion_config())
        )
        assert report.status is ConversionStatus.READY and report.media_plan is not None
        assert report.product is not None
        source_sha = _sha256(report.product.product_key.encode("utf-8"))
        conversion_sha = _sha256(report.product.product_key.encode("utf-8") + b"c")
        explicit = build_initial_hero_version_intent(
            product_key="chal-azul-001",
            product=report.product,
            media_plan=report.media_plan,
            source_sha256=source_sha,
            conversion_sha256=conversion_sha,
        )
        a1_sha = _sha256(b"png-a1")
        # 每个活动 Variant 恰一条显式主图绑定（都引用唯一 hero 资产 a1）。
        assert len(explicit.bindings) == 2
        assert {binding.sha256 for binding in explicit.bindings} == {a1_sha}
        # 变体 azul-l 去掉显式主图（hero_asset_keys 为空）但有序 detail 保持
        # （a2, a3）→ 初始 hero 确定性回退到 detail_asset_keys[0]（a2）的 SHA。
        # （商品生命周期置 stopped：ProductValidator 对该形态放行——真实源数据
        # 中 girls-briefs-pattern 的零 hero Variant 即此类非 live 商品。）
        fallback_doc = _legacy_doc("chal-azul-001")
        fallback_doc["status"] = "stopped"
        for size in fallback_doc["catalog_model"]["styles"][0]["colors"][0]["sizes"]:
            if size["variant_key"] == "azul-l":
                size["hero_asset_keys"] = []
        for variant in fallback_doc["catalog_structure"]["styles"][0]["variants"]:
            if variant["variant_key"] == "azul-l":
                variant["hero_asset_keys"] = []
        fallback_report = convert_product(
            ConversionRequest(
                snapshot=_snapshot(fallback_doc, _legacy_media()),
                **conversion_config(),
            )
        )
        assert (
            fallback_report.status is ConversionStatus.READY
            and fallback_report.media_plan is not None
            and fallback_report.product is not None
        )
        by_key = {
            binding.variant_key: binding
            for binding in fallback_report.media_plan.variant_bindings
        }
        assert by_key["azul-l"].hero_asset_keys == ()
        assert by_key["azul-l"].detail_asset_keys == ("a2", "a3")
        intent = build_initial_hero_version_intent(
            product_key="chal-azul-001",
            product=fallback_report.product,
            media_plan=fallback_report.media_plan,
            source_sha256=source_sha,
            conversion_sha256=conversion_sha,
        )
        assert len(intent.bindings) == 2
        by_variant_id = {}
        # 按 product 遍历顺序给每个活动 Variant 的 (variant_key → binding)。
        from commerce_ops.application.migration.product_v1.apply_service import (
            _active_variant_pairs,
        )

        traversal = _active_variant_pairs(fallback_report.product)
        assert [key for _vid, key in traversal] == ["azul-m", "azul-l"]
        for binding in intent.bindings:
            by_variant_id[binding.variant_id] = binding.sha256
        shas = dict(zip([key for _vid, key in traversal],
                        [by_variant_id[vid] for vid, _key in traversal]))
        # azul-m：显式主图 a1；azul-l：无主图 → 回退到有序首张 detail a2。
        assert shas == {"azul-m": _sha256(b"png-a1"), "azul-l": _sha256(b"png-a2")}

    def test_hero_seed_builder_fails_closed_without_images_or_multiple_heroes(
        self, stack: Stack
    ) -> None:
        """fail-closed：hero 多于 1 个（多主图，不做选择）或 hero 与 detail 均为空
        （无任何图片可作初始主图）→ 构造 intent 时稳定拒绝（R_HERO_IMAGE_MULTIPLE /
        R_HERO_IMAGE_MISSING）；计划缺活动 Variant 绑定 → R_HERO_VARIANT_UNBOUND。"""
        from commerce_ops.application.migration.product_v1 import (
            ConversionRequest,
            ConversionStatus,
            MediaConversionPlan,
            VariantMediaBinding,
            convert_product,
        )
        from commerce_ops.application.migration.product_v1.apply_service import (
            build_initial_hero_version_intent,
        )
        from test_product_v1_conversion import _snapshot

        write_legacy_product(stack.source, "chal-azul-001")
        snapshot = _snapshot(_legacy_doc("chal-azul-001"), _legacy_media())
        report = convert_product(
            ConversionRequest(snapshot=snapshot, **conversion_config())
        )
        assert report.status is ConversionStatus.READY and report.media_plan is not None
        assert report.product is not None
        source_sha = _sha256(report.product.product_key.encode("utf-8"))
        conversion_sha = _sha256(report.product.product_key.encode("utf-8") + b"c")

        def _build(plan: MediaConversionPlan):
            return build_initial_hero_version_intent(
                product_key="chal-azul-001",
                product=report.product,
                media_plan=plan,
                source_sha256=source_sha,
                conversion_sha256=conversion_sha,
            )

        # 多主图：任一绑定 hero 角色给两个不同资产 → 稳定拒绝（不做选择）。
        multiple_plan = MediaConversionPlan(
            assets=report.media_plan.assets,
            variant_bindings=tuple(
                VariantMediaBinding(
                    variant_key=binding.variant_key,
                    hero_asset_keys=("a1", "a2"),
                    detail_asset_keys=binding.detail_asset_keys,
                )
                for binding in report.media_plan.variant_bindings
            ),
        )
        with pytest.raises(InvalidStateError) as exc:
            _build(multiple_plan)
        assert exc.value.details["reason"] == "hero_image_multiple"
        # 无任何图片：第一个绑定保持显式主图 + 全部 detail（计划不变量：每个资产
        # 至少被一个绑定引用），第二个绑定 hero/detail 均为空 → 稳定拒绝。
        ordered = list(report.media_plan.variant_bindings)
        no_image_plan = MediaConversionPlan(
            assets=report.media_plan.assets,
            variant_bindings=(
                VariantMediaBinding(
                    variant_key=ordered[0].variant_key,
                    hero_asset_keys=("a1",),
                    detail_asset_keys=(
                        "a2",
                        "a3",
                    ),
                ),
                VariantMediaBinding(
                    variant_key=ordered[1].variant_key,
                    hero_asset_keys=(),
                    detail_asset_keys=(),
                ),
            ),
        )
        with pytest.raises(InvalidStateError) as exc:
            _build(no_image_plan)
        assert exc.value.details["reason"] == "hero_image_missing"
        # 计划缺活动 Variant 绑定（bindings 只覆盖一个 Variant）→ 稳定拒绝。
        missing_binding_plan = MediaConversionPlan(
            assets=report.media_plan.assets,
            variant_bindings=(
                VariantMediaBinding(
                    variant_key=ordered[0].variant_key,
                    hero_asset_keys=("a1",),
                    detail_asset_keys=("a2", "a3"),
                ),
            ),
        )
        with pytest.raises(InvalidStateError) as exc:
            _build(missing_binding_plan)
        assert exc.value.details["reason"] == "hero_variant_unbound"

    def test_hero_seed_apply_falls_back_to_first_detail_without_explicit_hero(
        self, stack: Stack
    ) -> None:
        """端到端：真实源数据形态（girls-briefs-pattern 类：活动 Variant 无显式主图
        但有多张有序 detail）——hero-seeded 迁移 completed，该 Variant 的 READY 绑定
        SHA == 有序首张 detail（azul-l → a2），另一 Variant 用显式主图（azul-m →
        a1）；每活动 Variant 恰一条绑定。"""
        import json as _json

        write_legacy_product(stack.source, "chal-azul-001")
        pdir = stack.source / "chal-azul-001"
        doc = _legacy_doc("chal-azul-001")
        doc["status"] = "stopped"
        for size in doc["catalog_model"]["styles"][0]["colors"][0]["sizes"]:
            if size["variant_key"] == "azul-l":
                size["hero_asset_keys"] = []
        for variant in doc["catalog_structure"]["styles"][0]["variants"]:
            if variant["variant_key"] == "azul-l":
                variant["hero_asset_keys"] = []
        (pdir / "product.json").write_bytes(
            _json.dumps(doc, ensure_ascii=False, sort_keys=True).encode("utf-8")
        )
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        result = _hero_seed_service(stack).execute(request)
        assert result.status == MigrationApplyStatus.COMPLETED
        _intents, versions, bindings = _hero_rows(stack.database)
        assert len(versions) == 1
        assert versions[0]["status"] == "ready"
        assert versions[0]["version_name"] == "Inicial"
        # azul-m 显式主图 a1；azul-l 无显式主图 → 回退到有序 detail 首张 a2。
        assert {b["media_sha256"] for b in bindings} == {
            _sha256(b"png-a1"),
            _sha256(b"png-a2"),
        }
        assert len(bindings) == 2
        sku_variant_ids = {
            str(row["variant_id"])
            for row in _rows(
                stack.database,
                "SELECT a.variant_id FROM sku_assignments AS a"
                " JOIN sku_product_allocations AS p USING (product_id)"
                " WHERE p.product_key = ?",
                ("chal-azul-001",),
            )
        }
        assert {b["variant_id"] for b in bindings} == sku_variant_ids


class TestMigrationHeroExpectationContract:
    """``TargetExpectation.hero_seed_required``（S7-04k）由服务按执行器合同显式
    设置：

    - 字段与逐商品 Hero 期望不进入 run_id/evidence/业务指纹：hero-seeded 与未
      seed 执行器对同一请求的 run_id 完全一致；
    - 同一目标由另一执行器复跑必须 fail-closed（hero 执行器不能放行 seed-less
      目标，未 seed 执行器不能放行带 Hero 行目标）——guard 按显式字段而非表
      内容判定；
    - 各自 completed 目标可幂等复跑（未 seed：Hero 三表全空；seed：全套匹配）。
    """

    def test_run_id_identical_across_hero_and_plain_executors(self, stack: Stack) -> None:
        """字段不进入 run identity：同一请求在 hero-seeded/plain 两个独立目标上
        run_id 完全一致（双目标业务快照一致；仅 Hero 派生行不同）。"""
        write_legacy_product(stack.source, "chal-azul-001")
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        plain = stack.service().execute(request)
        assert plain.status == MigrationApplyStatus.COMPLETED
        assert _count(stack.database, "hero_versions") == 0
        assert _count(stack.database, "product_initial_hero_intents") == 0
        second = _make_stack(stack.tmp_path / "hero-expect-second")
        hero_result = _hero_seed_service(second).execute(
            migration_request(stack.source, second.target_path, ("chal-azul-001",))
        )
        assert hero_result.status == MigrationApplyStatus.COMPLETED
        assert _count(second.database, "hero_versions") == 1
        assert _count(second.database, "hero_version_bindings") == 2
        assert hero_result.run_id == plain.run_id

    def test_plain_completed_target_replayed_by_hero_executor_fail_closed(
        self, stack: Stack
    ) -> None:
        """开启 seed 的执行器不能放行无 Hero 行的 completed 目标（seed-less 旧
        目标应重新迁移）：复跑必须 unknown_rows fail-closed 且零新增。"""
        write_legacy_product(stack.source, "chal-azul-001")
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        first = stack.service().execute(request)
        assert first.status == MigrationApplyStatus.COMPLETED
        db_before = _db_counts(stack)
        with pytest.raises(ConflictError) as exc:
            _hero_seed_service(stack).execute(request)
        assert exc.value.details["reason"] == "unknown_rows"
        assert _db_counts(stack) == db_before
        assert _count(stack.database, "hero_versions") == 0

    def test_hero_completed_target_replayed_by_plain_executor_fail_closed(
        self, stack: Stack
    ) -> None:
        """未开启 seed 的执行器不能放行带 Hero 行的目标：复跑必须 unknown_rows
        fail-closed 且零新增（run/Hero 行均不被触碰）。"""
        write_legacy_product(stack.source, "chal-azul-001")
        request = migration_request(stack.source, stack.target_path, ("chal-azul-001",))
        first = _hero_seed_service(stack).execute(request)
        assert first.status == MigrationApplyStatus.COMPLETED
        db_before = _db_counts(stack)
        with pytest.raises(ConflictError) as exc:
            stack.service().execute(request)
        assert exc.value.details["reason"] == "unknown_rows"
        assert _db_counts(stack) == db_before
        assert _count(stack.database, "hero_versions") == 1
        assert _count(stack.database, "hero_version_bindings") == 2
