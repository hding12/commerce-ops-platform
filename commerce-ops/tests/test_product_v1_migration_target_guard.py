"""S2-04C3B target guard 行为测试（DataPaths + SQLiteDatabase 只读）。

只使用 ``tmp_path`` + 合成证据值（显式临时 COMMERCE_OPS_DATA_ROOT /
COMMERCE_OPS_SECRETS_ROOT）；不读取正式运行态。覆盖：

- 目标缺失/空目录 → ``new_empty``；已初始化空 schema → ``new_empty``；
- 目标含任意未知内容（顶层杂项文件/symlink/未知 blob/未知 staging/残缺权威
  revision）→ fail-closed 拒绝；
- DB 未知表 / schema 版本漂移 / business 行无 run evidence → 拒绝；
- 单 run 且与期望 identity（run_id/三指纹/product_count/逐商品 key+source+
  conversion+mutation+revision——时间无关）完全一致 → ``matching_run``；
- identity/items 冲突、多 run、损坏证据（SQLiteMigrationEvidenceRepository
  解码失败）→ 稳定冲突/损坏拒绝，零写；
- media blob 内容与文件名不一致 → ``corrupt_target``。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pytest

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
)
from commerce_ops.application.migration.product_v1.apply_service import (
    ExpectedProductApply,
    TargetExpectation,
    TargetVerdict,
)
from commerce_ops.application.migration.product_v1.run_evidence import (
    MigrationProductEvidence,
    MigrationRunIntent,
)
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.migration.product_v1 import (
    MigrationTargetBootstrapperImpl,
    MigrationTargetSqliteFilesGuard,
)
from commerce_ops.infrastructure.paths import DataPaths
from commerce_ops.infrastructure.sqlite import SQLiteDatabase

_T0 = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)

#: 每测试最近一次 _create_target 的目标根（expectation 默认对齐 guard 的 DataPaths）。
_CURRENT_TARGET_ROOT: str = ""


def _sha(token: str, length: int = 64) -> str:
    """从 token 派生确定性 hex（只用于合成测试值）。"""
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return (digest * 3)[:length]


def _expectation(
    *,
    run_id: str = "run-0001",
    product_key: str = "chal-azul-001",
    product_id: str = "pid-001",
    inventory_sha: str | None = None,
    facts_sha: str | None = None,
    plan_sha: str | None = None,
    payload_ref: str = "stage-0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    blob_shas: tuple[str, ...] = (),
    target_data_root: str | None = None,
) -> TargetExpectation:
    resolved_target = target_data_root if target_data_root is not None else _CURRENT_TARGET_ROOT
    inventory_sha = inventory_sha or _sha("inventory")
    facts_sha = facts_sha or _sha("facts")
    plan_sha = plan_sha or _sha("plan")
    run = MigrationRunIntent(
        run_id=run_id,
        source_inventory_sha256=inventory_sha,
        source_facts_sha256=facts_sha,
        conversion_plan_sha256=plan_sha,
        product_count=1,
        created_at=_T0,
    )
    item = MigrationProductEvidence(
        run_id=run_id,
        product_key=product_key,
        source_sha256=_sha("source" + product_key),
        conversion_sha256=_sha("conversion" + product_key),
        mutation_id=_sha("mutation" + product_key),
        revision_id=_sha("revision" + product_key),
        created_at=_T0,
    )
    product = ExpectedProductApply(
        product_key=product_key,
        product_id=product_id,
        product_type_key="chal",
        mutation_id=item.mutation_id,
        revision_id=item.revision_id,
        source_sha256=item.source_sha256,
        conversion_sha256=item.conversion_sha256,
        payload_ref=payload_ref,
        product_sha256=_sha("product"),
        media_manifest_sha256=_sha("manifest"),
        sku_category_code="CHA",
        media_blob_sha256=blob_shas,
    )
    return TargetExpectation(
        run=run,
        target_data_root=resolved_target,
        items=(item,),
        products=(product,),
    )


def _create_target(tmp_path: Path, monkeypatch) -> tuple[DataPaths, SQLiteDatabase]:
    global _CURRENT_TARGET_ROOT
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(tmp_path / "data-root"))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(tmp_path / "secrets-root"))
    config = RuntimeConfig(data_root=str(tmp_path / "data-root"), secrets_root=str(tmp_path / "secrets-root"))
    paths = DataPaths(config)
    _CURRENT_TARGET_ROOT = paths.data_root
    database = SQLiteDatabase(paths.db_path)
    return paths, database


def _guard(paths: DataPaths, database: SQLiteDatabase) -> MigrationTargetSqliteFilesGuard:
    return MigrationTargetSqliteFilesGuard(paths, database)


def _boot(paths: DataPaths, database: SQLiteDatabase) -> None:
    MigrationTargetBootstrapperImpl(paths, database).ensure_initialized()


def _count(db: SQLiteDatabase, table: str) -> int:
    conn = db.connect()
    try:
        row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0])


_TS = "2026-01-01T00:00:00.000000+00:00"


def _seed_hero_family(db: SQLiteDatabase, kind: str) -> None:
    """向目标插入一条 migration 8 Hero 族行（version/binding/intent）。

    使用 FK 关闭的裸连接：guard 只按行数判定零行不变量，种子无需满足祖先链
    （binding 的 draft-parent trigger 仍要求父版本先存在）。
    """
    conn = sqlite3.connect(db.path, autocommit=True)
    try:
        if kind in ("version", "binding"):
            conn.execute(
                "INSERT INTO hero_versions (hero_version_id, product_key,"
                " version_name, name_key, source_mutation_id, status, created_by,"
                " created_at, updated_at) VALUES ('hvr-0001', 'cal-0001', '首版主图',"
                " '首版主图', 'mut-hero-0001', 'draft', 'migration-bot', ?, ?)",
                (_TS, _TS),
            )
        if kind == "binding":
            conn.execute(
                "INSERT INTO hero_version_bindings (hero_version_id, variant_id,"
                " sort_order, media_sha256, created_at)"
                " VALUES ('hvr-0001', 'var-0001', 0, ?, ?)",
                ("a" * 64, _TS),
            )
        if kind == "intent":
            conn.execute(
                "INSERT INTO mutation_journal (mutation_id, operation, status,"
                " idempotency_key, payload_ref, created_at, updated_at,"
                " completed_at, needs_review_reason) VALUES ('mut-hero-0001',"
                " 'product.apply', 'pending', NULL, NULL, ?, ?, NULL, NULL)",
                (_TS, _TS),
            )
            conn.execute(
                "INSERT INTO mutation_intents (mutation_id, operation, actor,"
                " source, capabilities_json, request_id, idempotency_key,"
                " triggered_by, product_key, revision_id, revision_number,"
                " parent_revision_id, product_sha256, media_manifest_sha256,"
                " change_reason, restored_from_revision_id) VALUES"
                " ('mut-hero-0001', 'product.apply', 'alice', 'web',"
                " '[\"product.write\"]', NULL, NULL, NULL, 'cal-0001',"
                " 'rev-hero-0001', 1, NULL, ?, ?, NULL, NULL)",
                ("b" * 64, "c" * 64),
            )
            conn.execute(
                "INSERT INTO product_initial_hero_intents (mutation_id,"
                " hero_intent_json) VALUES ('mut-hero-0001',"
                " '{\"hero_version_id\":\"hv-0001\"}')"
            )
    finally:
        conn.close()


#: migration 9/10 交互媒体族：kind → 表名。
_MEDIA_TABLE_BY_KIND = {
    "facts": "media_asset_facts",
    "gallery": "product_gallery_assets",
    "mutations": "media_mutations",
}


def _seed_media_family(db: SQLiteDatabase, kind: str) -> None:
    """向目标插入一条 migration 9/10 交互媒体族行（asset fact / gallery / mutation）。

    每种 kind 只写自己的那张表：facts case 只插 media_asset_facts、gallery case 只插
    product_gallery_assets、mutations case 只插 media_mutations——这样守卫对目标表
    zero-row 分支被**独立**触发，不会被更早遍历的其它表行提前截获（NEW_EMPTY 的
    empty_tables 顺序中 media_asset_facts 排在 product_gallery_assets 之前）。裸
    sqlite 连接默认 foreign_keys 关闭：gallery 行可不插 facts 父行即被接受；这是用于
    隔离 guard 行计数分支的受控种子，不反映真实交互入库的引用完整写路径。
    media_mutations 有 CHECK 约束，给全合法列即可。
    """
    conn = sqlite3.connect(db.path, autocommit=True)
    try:
        if kind == "facts":
            conn.execute(
                "INSERT INTO media_asset_facts (sha256, image_format, width,"
                " height, byte_size, created_at) VALUES (?, 'png', 1, 1, 1, ?)",
                ("a" * 64, _TS),
            )
        elif kind == "gallery":
            conn.execute(
                "INSERT INTO product_gallery_assets (product_key, sha256, basename,"
                " created_by, created_at) VALUES ('cal-0001', ?, 'gallery.png',"
                " 'media-bot', ?)",
                ("a" * 64, _TS),
            )
        elif kind == "mutations":
            conn.execute(
                "INSERT INTO media_mutations (mutation_id, operation, action,"
                " idempotency_key, request_fingerprint, actor, source, product_key,"
                " object_id, status, occurred_at) VALUES ('mut-media-0001',"
                " 'media.gallery.register', 'register', 'idem-media-0001', ?,"
                " 'media-bot', 'cli', 'cal-0001', 'gal-0001', 'completed', ?)",
                ("b" * 64, _TS),
            )
    finally:
        conn.close()


class TestNewEmptyTargets:
    def test_missing_target_is_new_empty(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = _create_target(tmp_path, monkeypatch)
        inspection = _guard(paths, database).inspect(_expectation())
        assert inspection.verdict == TargetVerdict.NEW_EMPTY

    def test_existing_empty_directory_is_new_empty(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = _create_target(tmp_path, monkeypatch)
        Path(paths.data_root).mkdir()
        inspection = _guard(paths, database).inspect(_expectation())
        assert inspection.verdict == TargetVerdict.NEW_EMPTY

    def test_initialized_schema_only_is_new_empty(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        inspection = _guard(paths, database).inspect(_expectation())
        assert inspection.verdict == TargetVerdict.NEW_EMPTY
        assert _count(database, "migration_run_intents") == 0

    def test_random_file_in_empty_target_rejected(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = _create_target(tmp_path, monkeypatch)
        Path(paths.data_root).mkdir()
        (Path(paths.data_root) / "stale.bin").write_bytes(b"x")
        with pytest.raises(CommerceOpsError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "unknown_target_content"

    def test_root_symlink_rejected(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = _create_target(tmp_path, monkeypatch)
        outside = tmp_path / "outside"
        outside.mkdir()
        (Path(paths.data_root)).symlink_to(outside, target_is_directory=True)
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(_expectation())
        # 根在 DataPaths 构造后被替换为 symlink：canonical 复核（报告目标 realpath
        # 漂移）或数据库/布局 symlink 检查都会 fail-closed。
        assert exc.value.details["reason"] in (
            "target_root_mismatch",
            "target_symlink",
            "database_path_mismatch",
        )


class TestUnknownDatabaseContent:
    def _prepared(self, tmp_path: Path, monkeypatch) -> tuple[DataPaths, SQLiteDatabase]:
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        return paths, database

    def test_unknown_table_rejected(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = self._prepared(tmp_path, monkeypatch)
        conn = database.connect()
        try:
            conn.execute("CREATE TABLE rogue_rows (x TEXT)")
        finally:
            conn.close()
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "schema_mismatch"

    def test_schema_version_drift_rejected(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = self._prepared(tmp_path, monkeypatch)
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            conn.execute("DELETE FROM schema_migrations WHERE version = 6")
        finally:
            conn.close()
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "schema_mismatch"

    def test_journal_row_without_run_rejected(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = self._prepared(tmp_path, monkeypatch)
        conn = database.connect()
        try:
            with database.transaction(conn):
                conn.execute(
                    "INSERT INTO mutation_journal (mutation_id, operation, status,"
                    " created_at, updated_at) VALUES ('foreign-1', 'product.apply',"
                    " 'pending', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
                )
        finally:
            conn.close()
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "unknown_rows"

    def test_media_blob_without_run_rejected(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = self._prepared(tmp_path, monkeypatch)
        blob_dir = Path(paths.media_blobs_root)
        blob_dir.mkdir(exist_ok=True)
        (blob_dir / ("a" * 64)).write_bytes(b"blob")
        with pytest.raises(CommerceOpsError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] in ("unknown_target_content", "corrupt_target")

    def test_intake_row_without_run_rejected(self, tmp_path: Path, monkeypatch) -> None:
        """NEW_EMPTY：intake_sessions 存在任何行（交互入库运行态）→ unknown_rows。

        离线迁移目标必须零 Intake 行；v7 迁移新增的 intake_sessions 是交互入库
        运行态，不能与离线迁移目标混用——即使没有 migration run 证据也拒绝。
        """
        paths, database = self._prepared(tmp_path, monkeypatch)
        conn = database.connect()
        try:
            with database.transaction(conn):
                conn.execute(
                    "INSERT INTO intake_sessions (session_id, version, mutation_id,"
                    " canonical_document) VALUES ('sess-0001', 0, NULL, x'7b7d')"
                )
        finally:
            conn.close()
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "unknown_rows"
        # 零写：guard 只读复核后仍未触碰任何业务行。
        assert _count(database, "intake_sessions") == 1
        assert _count(database, "migration_run_intents") == 0

    @pytest.mark.parametrize("kind", ["version", "binding", "intent"])
    def test_hero_row_without_run_rejected(
        self, tmp_path: Path, monkeypatch, kind: str
    ) -> None:
        """NEW_EMPTY：migration 8 三张 Hero 表存在任何行 → unknown_rows。

        离线迁移目标对三张新表同样要求零行（初始 Hero intent/版本/绑定属于交互
        入库 Apply 运行态，不与离线迁移目标混用）。
        """
        tables = {
            "version": "hero_versions",
            "binding": "hero_version_bindings",
            "intent": "product_initial_hero_intents",
        }
        paths, database = self._prepared(tmp_path, monkeypatch)
        _seed_hero_family(database, kind)
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "unknown_rows"
        # 零写：guard 只读复核后仍未触碰任何业务行。
        assert _count(database, tables[kind]) == 1
        assert _count(database, "migration_run_intents") == 0

    @pytest.mark.parametrize("kind", ["facts", "gallery", "mutations"])
    def test_media_row_without_run_rejected(
        self, tmp_path: Path, monkeypatch, kind: str
    ) -> None:
        """NEW_EMPTY：migration 9/10 三张交互媒体表存在任何行 → unknown_rows。

        离线迁移目标对三张新表同样要求零行（media asset 事实 / gallery 关联 /
        media mutation 台账属交互媒体编辑/入库运行态，不与离线迁移目标混用）。
        当前完整 schema（迁移 1..10）被 guard 认识，不再误报 schema_mismatch，
        而由行级 zero-row 门禁稳定拒绝。
        """
        paths, database = self._prepared(tmp_path, monkeypatch)
        _seed_media_family(database, kind)
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "unknown_rows"
        # 零写：guard 只读复核后仍未触碰任何业务行。
        assert _count(database, _MEDIA_TABLE_BY_KIND[kind]) == 1
        assert _count(database, "migration_run_intents") == 0


class TestMatchingRun:
    def _store_run(self, database: SQLiteDatabase, expectation: TargetExpectation) -> None:
        from commerce_ops.infrastructure.sqlite import SQLiteMigrationEvidenceRepository

        repo = SQLiteMigrationEvidenceRepository(database)
        repo.create_run(expectation.run, expectation.items)

    def test_matching_run_is_continuation(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation()
        self._store_run(database, expectation)
        inspection = _guard(paths, database).inspect(expectation)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN
        assert inspection.run == expectation.run
        assert len(inspection.items) == 1

    def test_time_independent_matching(self, tmp_path: Path, monkeypatch) -> None:
        """续跑判定与 created_at/状态无关（仅 immutable intent 参与比较）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation()
        self._store_run(database, expectation)
        stored_run = expectation.run
        stored_item = expectation.items[0]
        later = dt.datetime(2030, 6, 1, tzinfo=dt.timezone.utc)
        rerun = MigrationRunIntent(
            run_id=stored_run.run_id,
            source_inventory_sha256=stored_run.source_inventory_sha256,
            source_facts_sha256=stored_run.source_facts_sha256,
            conversion_plan_sha256=stored_run.conversion_plan_sha256,
            product_count=stored_run.product_count,
            created_at=later,
        )
        item = MigrationProductEvidence(
            run_id=stored_item.run_id,
            product_key=stored_item.product_key,
            source_sha256=stored_item.source_sha256,
            conversion_sha256=stored_item.conversion_sha256,
            mutation_id=stored_item.mutation_id,
            revision_id=stored_item.revision_id,
            created_at=later,
        )
        from commerce_ops.application.migration.product_v1.apply_service import TargetExpectation as TE

        altered = TE(run=rerun, target_data_root=paths.data_root, items=(item,), products=expectation.products)
        inspection = _guard(paths, database).inspect(altered)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN

    def test_matching_run_with_intake_row_rejected(self, tmp_path: Path, monkeypatch) -> None:
        """MATCHING_RUN：单 run 目标混入 intake_sessions 行 → unknown_rows。

        续跑目标必须零 Intake 行：离线迁移目标与交互入库运行态不得混用，即使
        该 run 的 evidence 完全匹配也必须拒绝。
        """
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation()
        self._store_run(database, expectation)
        conn = database.connect()
        try:
            with database.transaction(conn):
                conn.execute(
                    "INSERT INTO intake_sessions (session_id, version, mutation_id,"
                    " canonical_document) VALUES ('sess-0001', 0, NULL, x'7b7d')"
                )
        finally:
            conn.close()
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    @pytest.mark.parametrize("kind", ["version", "binding", "intent"])
    def test_matching_run_with_hero_rows_rejected(
        self, tmp_path: Path, monkeypatch, kind: str
    ) -> None:
        """MATCHING_RUN：单 run 目标混入 migration 8 Hero 行 → unknown_rows。

        续跑目标对三张新表同样要求零行：离线迁移目标不得携带任何初始 Hero
        intent/版本/绑定，即使该 run 的 evidence 完全匹配也必须拒绝。
        """
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation()
        self._store_run(database, expectation)
        _seed_hero_family(database, kind)
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    @pytest.mark.parametrize("kind", ["facts", "gallery", "mutations"])
    def test_matching_run_with_media_rows_rejected(
        self, tmp_path: Path, monkeypatch, kind: str
    ) -> None:
        """MATCHING_RUN：单 run 目标混入 migration 9/10 交互媒体行 → unknown_rows。

        续跑目标对三张新表同样要求零行：离线迁移目标不得携带任何 media asset
        事实/gallery 关联/media mutation 台账，即使该 run 的 evidence 完全匹配
        也必须拒绝。
        """
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation()
        self._store_run(database, expectation)
        _seed_media_family(database, kind)
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"
        # 零写：guard 只读复核后仍未触碰任何业务行 / run evidence。
        assert _count(database, _MEDIA_TABLE_BY_KIND[kind]) == 1
        assert _count(database, "migration_run_intents") == 1

    def test_identity_conflict_raises(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        stored = _expectation()
        self._store_run(database, stored)
        altered = _expectation(inventory_sha=_sha("other-inventory"), run_id="run-other")
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(altered)
        assert exc.value.details["reason"] in ("run_identity_conflict", "run_items_conflict")

    def test_multiple_runs_rejected(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        first = _expectation()
        second = _expectation(
            run_id="run-0002",
            product_key="chal-azul-002",
            product_id="pid-002",
            inventory_sha=_sha("i2"),
            facts_sha=_sha("f2"),
            plan_sha=_sha("p2"),
        )
        self._store_run(database, first)
        self._store_run(database, second)
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "multiple_runs"

    def test_unknown_blob_in_matching_target_rejected(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        content = b"expected-content-blob"
        blob_sha = hashlib.sha256(content).hexdigest()
        expectation = _expectation(blob_shas=(blob_sha,))
        self._store_run(database, expectation)
        blob_dir = Path(paths.media_blobs_root)
        (blob_dir / blob_sha).write_bytes(content)
        rogue = hashlib.sha256(b"rogue").hexdigest()
        (blob_dir / rogue).write_bytes(b"rogue")
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_target_content"

    def test_corrupt_blob_content_rejected(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        content = b"expected-content-blob"
        blob_sha = hashlib.sha256(content).hexdigest()
        expectation = _expectation(blob_shas=(blob_sha,))
        self._store_run(database, expectation)
        blob_dir = Path(paths.media_blobs_root)
        (blob_dir / blob_sha).write_bytes(b"not-the-hash-content")
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "corrupt_target"

    def test_unknown_staging_dir_rejected(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation()
        self._store_run(database, expectation)
        staging = Path(paths.staging_revisions_root)
        staging.mkdir(parents=True, exist_ok=True)
        (staging / "stage-unknown00000000000000000000000000000000000000000000000").mkdir()
        with pytest.raises(CommerceOpsError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] in ("unknown_target_content", "corrupt_target")


class TestTargetRootCorrespondence:
    """C3B 路径不变量：报告目标根与 guard 注入 DataPaths/SQLiteDatabase 精确对应。"""

    def test_report_target_mismatch_rejected_before_any_write(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = _create_target(tmp_path, monkeypatch)
        # 报告指向 A（另一个目标根），guard 注入 DataPaths 指向 B（data-root）。
        other = tmp_path / "other-target"
        other.mkdir()
        expectation = _expectation(target_data_root=str(other))
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "target_root_mismatch"
        # 零写：guard 的目标根未被创建/触碰；其它目标未被触碰。
        assert not os.path.exists(paths.real_data_root)
        assert sorted(os.listdir(other)) == []

    def test_mismatch_error_never_echoes_paths(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = _create_target(tmp_path, monkeypatch)
        marker_a = tmp_path / "unique-a-secret-target"
        marker_a.mkdir()
        expectation = _expectation(target_data_root=str(marker_a))
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(expectation)
        public = json.dumps(exc.value.to_public(), sort_keys=True)
        assert "unique-a-secret-target" not in public
        assert "data-root" not in public

    def test_database_path_mismatch_rejected_at_construction(self, tmp_path: Path, monkeypatch) -> None:
        paths, _database = _create_target(tmp_path, monkeypatch)
        _boot(paths, _database)
        # 注入一个指向另一目标的 SQLiteDatabase：构造期即 fail-closed。
        other = tmp_path / "other-root"
        other.mkdir()
        other_db = SQLiteDatabase(str(other / "db" / "commerce-ops.sqlite3"))
        with pytest.raises(ConfigurationError) as exc:
            MigrationTargetSqliteFilesGuard(paths, other_db)
        assert exc.value.details["reason"] == "database_path_mismatch"
        public = json.dumps(exc.value.to_public(), sort_keys=True)
        assert "other-root" not in public


# ---------------------------------------------------------------------------
# 回归：SKU 归属 product_key→product_id 精确配对 + 媒体 blob nofollow 读取
# ---------------------------------------------------------------------------


def _two_product_expectation() -> TargetExpectation:
    """两个期望商品（chal-azul-001/pid-001, chal-azul-002/pid-002）。"""
    from commerce_ops.application.migration.product_v1.apply_service import (
        ExpectedProductApply,
        TargetExpectation,
    )

    run = MigrationRunIntent(
        run_id="run-two-0001",
        source_inventory_sha256=_sha("inv"),
        source_facts_sha256=_sha("facts"),
        conversion_plan_sha256=_sha("plan"),
        product_count=2,
        created_at=_T0,
    )
    items: list[MigrationProductEvidence] = []
    products: list[ExpectedProductApply] = []
    for index, (key, pid) in enumerate(
        (("chal-azul-001", "pid-001"), ("chal-azul-002", "pid-002")), start=1
    ):
        item = MigrationProductEvidence(
            run_id=run.run_id,
            product_key=key,
            source_sha256=_sha("source-" + key),
            conversion_sha256=_sha("conversion-" + key),
            mutation_id=_sha("mutation-" + key),
            revision_id=_sha("revision-" + key),
            created_at=_T0,
        )
        items.append(item)
        products.append(
            ExpectedProductApply(
                product_key=key,
                product_id=pid,
                product_type_key="chal",
                mutation_id=item.mutation_id,
                revision_id=item.revision_id,
                source_sha256=item.source_sha256,
                conversion_sha256=item.conversion_sha256,
                payload_ref=f"stage-payload-{index}",
                product_sha256=_sha("product-" + key),
                media_manifest_sha256=_sha("manifest-" + key),
                sku_category_code="CHA",
                media_blob_sha256=(),
            )
        )
    return TargetExpectation(
        run=run,
        target_data_root=_CURRENT_TARGET_ROOT,
        items=tuple(items),
        products=tuple(products),
    )


class TestSkuPairingAndBlobRead:
    def test_sku_allocation_paired_by_key_and_id(self, tmp_path: Path, monkeypatch) -> None:
        """反例：product_key 属于期望集合、product_id 也属于期望集合，但**不是同一
        商品**的配对（key A + id B）→ 精确配对拒绝（独立集合判定会放行）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _two_product_expectation()
        from commerce_ops.infrastructure.sqlite import SQLiteMigrationEvidenceRepository

        SQLiteMigrationEvidenceRepository(database).create_run(
            expectation.run, expectation.items
        )
        conn = database.connect()
        try:
            with database.transaction(conn):
                conn.execute(
                    "INSERT INTO sku_product_allocations (product_id, product_key,"
                    " product_type_key, category_code, product_number, legacy_key,"
                    " created_at) VALUES ('pid-002', 'chal-azul-001', 'chal', 'CHA',"
                    " 9, 0, '2026-01-01T00:00:00+00:00')"
                )
        finally:
            conn.close()
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_blob_read_helper_rejects_symlink(self, tmp_path: Path) -> None:
        import commerce_ops.infrastructure.migration.product_v1.target_guard as guard_mod

        secret = tmp_path / "secret.bin"
        secret.write_bytes(b"secret")
        link = tmp_path / "blob-link"
        link.symlink_to(secret)
        with pytest.raises(ConfigurationError) as exc:
            guard_mod._read_blob_regular_file(str(link))
        assert exc.value.details["reason"] == "corrupt_target"
        # 普通文件可读；目录/缺失同样 fail-closed。
        regular = tmp_path / "regular.bin"
        regular.write_bytes(b"data")
        assert guard_mod._read_blob_regular_file(str(regular)) == b"data"
        with pytest.raises(ConfigurationError):
            guard_mod._read_blob_regular_file(str(tmp_path))
        with pytest.raises(ConfigurationError):
            guard_mod._read_blob_regular_file(str(tmp_path / "missing.bin"))

    def test_symlink_blob_entry_rejected_in_matching_target(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        content = b"expected-content"
        blob_sha = hashlib.sha256(content).hexdigest()
        expectation = _expectation(blob_shas=(blob_sha,))
        from commerce_ops.infrastructure.sqlite import SQLiteMigrationEvidenceRepository

        SQLiteMigrationEvidenceRepository(database).create_run(expectation.run, expectation.items)
        blob_dir = Path(paths.media_blobs_root)
        target = blob_dir.parent / "real-blob.bin"
        target.write_bytes(content)
        (blob_dir / blob_sha).symlink_to(target)
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] in ("unknown_target_content", "corrupt_target")


# ---------------------------------------------------------------------------
# 回归：尚未迁移的空 SQLite 文件 → NEW_EMPTY（bootstrap 例外，幂等收敛）
# ---------------------------------------------------------------------------


class TestEmptyDatabaseBootstrappable:
    def test_unmigrated_empty_db_file_is_new_empty(self, tmp_path: Path, monkeypatch) -> None:
        paths, database = _create_target(tmp_path, monkeypatch)
        paths.initialize()
        conn = sqlite3.connect(database.path)  # 创建空 SQLite 文件（无任何表）
        conn.close()
        inspection = _guard(paths, database).inspect(_expectation())
        assert inspection.verdict == TargetVerdict.NEW_EMPTY
        # 幂等引导收敛：migrate 到当前完整 schema（迁移 1..10）后 guard 仍判
        # NEW_EMPTY（业务零写），且不再误报 schema_mismatch——guard 完整认识
        # migrations 9/10 新增的三张交互媒体表。
        MigrationTargetBootstrapperImpl(paths, database).ensure_initialized()
        from commerce_ops.infrastructure.sqlite.migrations import get_migrations

        assert _count(database, "schema_migrations") == len(get_migrations())
        assert _guard(paths, database).inspect(_expectation()).verdict == TargetVerdict.NEW_EMPTY


# ---------------------------------------------------------------------------
# 回归：Stage 3 受管 staging/intake 目录与离线迁移守卫集成
# ---------------------------------------------------------------------------


class TestStagingIntakeManagedLayout:
    """受管 ``staging/intake`` 目录（交互入库会话暂存根）与离线迁移守卫集成。

    ``DataPaths.initialize()`` 现在固定创建 ``staging/revisions`` 与
    ``staging/intake``。空 intake 是**合法受管布局**：NEW_EMPTY（布局未初始化 /
    仅 revisions / 无 db 全受管布局 / db 无 run）与 MATCHING_RUN 都接受；
    intake 内任何文件、目录或符号链接，或 intake 被符号链接/文件占位，一律
    fail-closed（稳定 ``unknown_target_content`` / ``target_symlink`` /
    ``not_a_directory``），不因空 intake 合法而放宽文件侧 Intake 门禁。
    """

    @staticmethod
    def _full_managed_layout(paths) -> None:
        """db 文件缺失的完整受管布局（所有顶层目录 + staging/revisions +
        staging/intake，均为真实空目录）。"""
        root = Path(paths.real_data_root)
        for relative in ("db", "revisions", "media-blobs", "staging"):
            (root / relative).mkdir(parents=True, exist_ok=True)
        (root / "staging" / "revisions").mkdir(exist_ok=True)
        (root / "staging" / "intake").mkdir(exist_ok=True)

    @staticmethod
    def _seed_run(database, expectation) -> None:
        from commerce_ops.infrastructure.sqlite import SQLiteMigrationEvidenceRepository

        SQLiteMigrationEvidenceRepository(database).create_run(expectation.run, expectation.items)

    # ---------------- 空 intake 合法（NEW_EMPTY / MATCHING_RUN） ----------------

    def test_revisions_only_staging_is_new_empty(self, tmp_path, monkeypatch) -> None:
        paths, database = _create_target(tmp_path, monkeypatch)
        (Path(paths.real_data_root) / "staging" / "revisions").mkdir(parents=True)
        inspection = _guard(paths, database).inspect(_expectation())
        assert inspection.verdict == TargetVerdict.NEW_EMPTY

    def test_full_managed_layout_with_empty_intake_is_new_empty(
        self, tmp_path, monkeypatch
    ) -> None:
        """无 db 文件 + revisions + 空 intake 的真实受管布局 → NEW_EMPTY。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        self._full_managed_layout(paths)
        intake = Path(paths.real_data_root) / "staging" / "intake"
        assert intake.is_dir() and os.listdir(intake) == []
        inspection = _guard(paths, database).inspect(_expectation())
        assert inspection.verdict == TargetVerdict.NEW_EMPTY

    def test_schema_only_target_with_empty_intake_is_new_empty(
        self, tmp_path, monkeypatch
    ) -> None:
        """db 有表无 run：受管 intake 空目录存在仍为 NEW_EMPTY（Stage 3 布局）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        assert (Path(paths.real_data_root) / "staging" / "intake").is_dir()
        assert _count(database, "migration_run_intents") == 0
        inspection = _guard(paths, database).inspect(_expectation())
        assert inspection.verdict == TargetVerdict.NEW_EMPTY

    def test_matching_run_with_empty_intake_managed_dir_is_continuation(
        self, tmp_path, monkeypatch
    ) -> None:
        """MATCHING_RUN：受管 intake 空目录存在且与期望 run 一致 → 续跑。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation()
        self._seed_run(database, expectation)
        intake = Path(paths.real_data_root) / "staging" / "intake"
        assert intake.is_dir() and os.listdir(intake) == []
        inspection = _guard(paths, database).inspect(expectation)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN

    # ---------------- intake 内容 fail-closed（全部 verdict 形态） ----------------

    @pytest.mark.parametrize(
        "maker",
        [
            lambda intake: (intake / "sess-0001").mkdir(),  # 会话子目录
            lambda intake: (intake / "stray.bin").write_bytes(b"x"),  # 直接文件
            lambda intake: (intake / "link").symlink_to(intake / "target"),  # 内部链接
        ],
        ids=["session_dir", "stray_file", "inner_symlink"],
    )
    def test_intake_content_rejected_without_db(self, tmp_path, monkeypatch, maker) -> None:
        """无 db：staging/intake 内任何文件/目录/符号链接 → 拒绝（NEW_EMPTY 前置）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        self._full_managed_layout(paths)
        maker(Path(paths.real_data_root) / "staging" / "intake")
        with pytest.raises(CommerceOpsError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "unknown_target_content"

    @pytest.mark.parametrize(
        "maker",
        [
            lambda intake: (intake / "sess-0001").mkdir(),
            lambda intake: (intake / "stray.bin").write_bytes(b"x"),
        ],
        ids=["session_dir", "stray_file"],
    )
    def test_intake_content_rejected_unmigrated_db_file(
        self, tmp_path, monkeypatch, maker
    ) -> None:
        """空 SQLite 文件 + intake 内容 → 拒绝（空 db 幂等引导不再吞掉文件侧内容）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        paths.initialize()
        conn = sqlite3.connect(database.path)
        conn.close()
        maker(Path(paths.real_data_root) / "staging" / "intake")
        with pytest.raises(CommerceOpsError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "unknown_target_content"

    @pytest.mark.parametrize(
        "maker",
        [
            lambda intake: (intake / "sess-0001").mkdir(),
            lambda intake: (intake / "stray.bin").write_bytes(b"x"),
        ],
        ids=["session_dir", "stray_file"],
    )
    def test_intake_content_rejected_schema_without_run(
        self, tmp_path, monkeypatch, maker
    ) -> None:
        """db 有表无 run（原 fail-open 形态）：intake 会话暂存内容必须拒绝。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        maker(Path(paths.real_data_root) / "staging" / "intake")
        with pytest.raises(CommerceOpsError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "unknown_target_content"

    @pytest.mark.parametrize(
        "maker",
        [
            lambda intake: (intake / "sess-0001").mkdir(),
            lambda intake: (intake / "stray.bin").write_bytes(b"x"),
        ],
        ids=["session_dir", "stray_file"],
    )
    def test_matching_run_with_intake_content_rejected(
        self, tmp_path, monkeypatch, maker
    ) -> None:
        """MATCHING_RUN：单 run 目标混入 intake 会话暂存内容 → 拒绝（不与交互
        入库运行态混用；即使 run evidence 完全匹配也必须拒绝）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation()
        self._seed_run(database, expectation)
        maker(Path(paths.real_data_root) / "staging" / "intake")
        with pytest.raises(CommerceOpsError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_target_content"

    # ---------------- intake 占位 / 未知 staging 条目 ----------------

    def test_intake_bucket_symlink_rejected(self, tmp_path, monkeypatch) -> None:
        """staging/intake 自身是符号链接 → 既有更严格 target_symlink（lstat 不跟随）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        self._full_managed_layout(paths)
        outside = Path(paths.real_data_root) / ".." / "outside"
        outside.mkdir(exist_ok=True)
        (Path(paths.real_data_root) / "staging" / "intake").rmdir()
        (Path(paths.real_data_root) / "staging" / "intake").symlink_to(outside, target_is_directory=True)
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "target_symlink"

    def test_intake_bucket_regular_file_placeholder_rejected(
        self, tmp_path, monkeypatch
    ) -> None:
        """staging/intake 被普通文件占位 → not_a_directory（非目录占位 fail-closed）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        self._full_managed_layout(paths)
        (Path(paths.real_data_root) / "staging" / "intake").rmdir()
        (Path(paths.real_data_root) / "staging" / "intake").write_bytes(b"not-a-dir")
        with pytest.raises(CommerceOpsError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "not_a_directory"

    def test_intake_only_staging_rejected(self, tmp_path, monkeypatch) -> None:
        """“仅 intake、无 revisions” 不可能是 initialize() 引导产物 → 拒绝。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        (Path(paths.real_data_root) / "staging" / "intake").mkdir(parents=True)
        with pytest.raises(CommerceOpsError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "unknown_target_content"

    def test_unknown_staging_root_entry_rejected_without_db(
        self, tmp_path, monkeypatch
    ) -> None:
        """无 db：staging 顶层未知条目（非受管名称）→ 既有 unknown_target_content。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        self._full_managed_layout(paths)
        (Path(paths.real_data_root) / "staging" / "rogue.bin").write_bytes(b"x")
        with pytest.raises(CommerceOpsError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "unknown_target_content"

    def test_unknown_staging_root_entry_rejected_in_matching_run(
        self, tmp_path, monkeypatch
    ) -> None:
        """MATCHING_RUN：staging 顶层未知条目仍拒绝（未知 staging 校验不变）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation()
        self._seed_run(database, expectation)
        (Path(paths.real_data_root) / "staging" / "rogue.bin").write_bytes(b"x")
        with pytest.raises(CommerceOpsError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_target_content"
