"""S2-04C3B target guard 行为测试（DataPaths + SQLiteDatabase 只读）。

只使用 ``tmp_path`` + 合成证据值（显式临时 COMMERCE_OPS_DATA_ROOT /
COMMERCE_OPS_SECRETS_ROOT）；不读取正式运行态。覆盖：

- 目标缺失/空目录 → ``new_empty``；已初始化空 schema → ``new_empty``；
- 目标含任意未知内容（顶层杂项文件/symlink/未知 blob/未知 staging/残缺权威
  revision）→ fail-closed 拒绝；
- DB 未知表 / schema 版本漂移 / business 行无 run evidence → 拒绝；
- 单 run 且与期望 identity（run_id/三指纹/product_count/逐商品 key+source+
  conversion+mutation+revision——时间无关）完全一致 → ``matching_run``；
  MATCHING_RUN 媒体三表语义按 ``TargetExpectation.gallery_seed_required`` 显式
  决定（S7-04i，不按表内容猜测）：true 只放行 run 自身 Gallery seed（S7-04f）
  派生媒体行——关联必须属于对应商品期望媒体且引用存在的事实、事实必须被合法
  关联引用、completed 商品必须精确覆盖期望 SHA 集（pending/needs_review 允许
  合法子集，media_mutations 始终零行）；false 三表必须全空（completed 目标幂等
  复跑，任何媒体行 fail-closed）；
- identity/items 冲突、多 run、损坏证据（SQLiteMigrationEvidenceRepository
  解码失败）→ 稳定冲突/损坏拒绝，零写；
- media blob 内容与文件名不一致 → ``corrupt_target``；
- migration 11-13 新增业务域表、migration 14 平台用户账号域（``users``）、
  migration 16 账号级渠道媒体上传运行态（``channel_media_uploads``）与
  migration 17 写入授权运行态（``write_authorization``）被识别为受管空结构
  （不误报 schema_mismatch），NEW_EMPTY/MATCHING_RUN 出现任何行 → 稳定
  ``unknown_target_content``。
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
    InvalidArgumentError,
)
from commerce_ops.application.migration.product_v1.apply_service import (
    ExpectedInitialHeroVersion,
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


def _sorted_shas(*tokens: str) -> tuple[str, ...]:
    """从 tokens 派生确定性且严格升序的 64 位 hex 集合（期望 media_blob_sha256
    要求唯一且严格排序）。"""
    return tuple(sorted({_sha(token) for token in tokens}))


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
    gallery_seed_required: bool = False,
    hero_seed_required: bool = False,
    hero_bindings: tuple[tuple[str, str], ...] = (),
    hero_created_by: str = "migration-bot",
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
    hero: ExpectedInitialHeroVersion | None = None
    if hero_seed_required:
        hero = ExpectedInitialHeroVersion(
            hero_version_id=_sha("hero-version" + product_key),
            version_name="Inicial",
            created_by=hero_created_by,
            bindings=hero_bindings
            or (("v-" + product_key, _sha("hero-" + product_key)),),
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
        initial_hero_version=hero,
    )
    return TargetExpectation(
        run=run,
        target_data_root=resolved_target,
        items=(item,),
        products=(product,),
        gallery_seed_required=gallery_seed_required,
        hero_seed_required=hero_seed_required,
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


def _seed_gallery_rows(
    database: SQLiteDatabase,
    *,
    product_key: str,
    shas: tuple[str, ...],
    with_facts: bool = True,
) -> None:
    """登记某商品的 Gallery seed 行（facts + associations；与 S7-04f 迁移 seed
    同形写路径，guard 只按归属/引用/覆盖判定、不校验事实字段）。

    FK 关闭的裸连接允许 ``with_facts=False`` 受控构造孤儿关联（无全局事实）。
    """
    conn = sqlite3.connect(database.path, autocommit=True)
    try:
        for index, sha in enumerate(shas):
            if with_facts:
                conn.execute(
                    "INSERT INTO media_asset_facts (sha256, image_format, width,"
                    " height, byte_size, created_at) VALUES (?, 'png', 800, 800, 1, ?)",
                    (sha, _TS),
                )
            conn.execute(
                "INSERT INTO product_gallery_assets (product_key, sha256, basename,"
                " created_by, created_at) VALUES (?, ?, ?, 'migration-bot', ?)",
                (product_key, sha, f"gallery-{index}.png", _TS),
            )
    finally:
        conn.close()


def _seed_gallery_facts_only(database: SQLiteDatabase, shas: tuple[str, ...]) -> None:
    """只登记全局事实（无任何 Gallery 关联引用 → dangling fact 受控构造）。"""
    conn = sqlite3.connect(database.path, autocommit=True)
    try:
        for sha in shas:
            conn.execute(
                "INSERT INTO media_asset_facts (sha256, image_format, width,"
                " height, byte_size, created_at) VALUES (?, 'png', 800, 800, 1, ?)",
                (sha, _TS),
            )
    finally:
        conn.close()


def _mark_items_completed(
    database: SQLiteDatabase, expectation: TargetExpectation, keys: tuple[str, ...]
) -> None:
    """把若干期望商品 evidence 转 completed（run 保持 pending；同真实流 seed 在
    evidence 完成前写入，guard 测试先 seed 后 mark 顺序无关）。"""
    from commerce_ops.infrastructure.sqlite import SQLiteMigrationEvidenceRepository

    repo = SQLiteMigrationEvidenceRepository(database)
    by_key = {product.product_key: product for product in expectation.products}
    for index, key in enumerate(keys, start=1):
        product = by_key[key]
        repo.mark_item_completed(
            expectation.run.run_id,
            key,
            product_number=index,
            product_sha256=product.product_sha256,
            media_manifest_sha256=product.media_manifest_sha256,
            sku_allocation_sha256=_sha("skualloc-" + key),
            completed_at=_T0 + dt.timedelta(seconds=index),
        )


def _two_product_media_expectation(
    first_shas: tuple[str, ...] = (),
    second_shas: tuple[str, ...] = (),
    gallery_seed_required: bool = False,
) -> TargetExpectation:
    """两个期望商品（001/002），可逐商品指定期望媒体 SHA。"""
    run = MigrationRunIntent(
        run_id="run-media-0001",
        source_inventory_sha256=_sha("inv-media"),
        source_facts_sha256=_sha("facts-media"),
        conversion_plan_sha256=_sha("plan-media"),
        product_count=2,
        created_at=_T0,
    )
    items: list[MigrationProductEvidence] = []
    products: list[ExpectedProductApply] = []
    for index, (key, pid, shas) in enumerate(
        (
            ("chal-azul-001", "pid-001", first_shas),
            ("chal-azul-002", "pid-002", second_shas),
        ),
        start=1,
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
                payload_ref=f"stage-payload-media-{index}",
                product_sha256=_sha("product-" + key),
                media_manifest_sha256=_sha("manifest-" + key),
                sku_category_code="CHA",
                media_blob_sha256=shas,
            )
        )
    return TargetExpectation(
        run=run,
        target_data_root=_CURRENT_TARGET_ROOT,
        items=tuple(items),
        products=tuple(products),
        gallery_seed_required=gallery_seed_required,
    )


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

    def test_fixed_bundle_sales_facts_are_known_schema_but_foreign_rows_are_rejected(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        paths, database = self._prepared(tmp_path, monkeypatch)
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            conn.execute(
                "INSERT INTO sales_inventory_bundle_facts "
                "(account_key,order_id,item_id,variation_id,source_fingerprint,facts_fingerprint,"
                "facts_json,mapping_fingerprint,product_key,hero_sha256,detail_sha256s_json,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "acct-synthetic", "order-synthetic", "item-synthetic", "", "a" * 64,
                    "b" * 64, "{}", "c" * 64, "product-synthetic", None, "[]",
                    "2026-10-11T00:00:00.000000+00:00",
                ),
            )
        finally:
            conn.close()

        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "unknown_target_content"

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
        """NEW_EMPTY：migration 9/10 媒体三表存在任何行 → unknown_rows。

        NEW_EMPTY 无 run 即无 Gallery seed：media asset 事实 / gallery 关联 /
        media mutation 台账三表都必须零行（run 派生行只可能在 MATCHING_RUN 出现，
        见 TestMatchingRunGallerySeed）。当前完整 schema（迁移 1..17）被 guard
        认识，不再误报 schema_mismatch，而由行级 zero-row 门禁稳定拒绝。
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
        """MATCHING_RUN：run 期望之外的媒体行 → unknown_rows。

        S7-04f 起 run 自身 Gallery seed 写 media_asset_facts /
        product_gallery_assets（MATCHING_RUN 只放行属于 expectation 对应商品
        media_blob_sha256 的关联与引用合法的事实；正例见
        TestMatchingRunGallerySeed）。这里种子落在 run 之外：facts（无任何关联
        引用的 dangling）、gallery（未知商品 cal-0001）、mutations（media_mutations
        始终零行）——即使该 run 的 evidence 完全匹配也必须拒绝。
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


class TestMatchingRunGallerySeed:
    """MATCHING_RUN + ``gallery_seed_required=True``（S7-04i）：run 自身 Gallery
    seed（S7-04f）派生行的只读归属/覆盖。

    ``media_asset_facts`` / ``product_gallery_assets`` 允许属于本 run 期望媒体的
    行（关联 ``(product_key, sha256)`` 必须属于对应商品 ``media_blob_sha256``
    且引用存在的事实；每个事实必须被至少一条合法关联引用）；``media_mutations``
    始终零行。pending/needs_review 商品允许崩溃恢复的合法子集；**completed** 商品
    无条件要求精确覆盖其期望 SHA 集（缺覆盖/零行都 fail-closed，不允许整表删除
    后绕过；seed-less 旧目标应重新迁移）。其它任何形态 fail-closed。
    gallery_seed_required=False 的对应语义（三表全空 + completed 幂等复跑）见
    ``TestMatchingRunWithoutGallerySeed``。
    """

    def _store_run(self, database: SQLiteDatabase, expectation: TargetExpectation) -> None:
        from commerce_ops.infrastructure.sqlite import SQLiteMigrationEvidenceRepository

        SQLiteMigrationEvidenceRepository(database).create_run(expectation.run, expectation.items)

    def test_completed_product_full_gallery_rows_match(self, tmp_path, monkeypatch) -> None:
        """正例：completed 商品 Gallery 关联精确覆盖期望媒体 SHA 集 → matching_run。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        shas = _sorted_shas("g1", "g2", "g3")
        expectation = _expectation(blob_shas=shas, gallery_seed_required=True)
        self._store_run(database, expectation)
        _seed_gallery_rows(database, product_key="chal-azul-001", shas=shas)
        _mark_items_completed(database, expectation, ("chal-azul-001",))
        inspection = _guard(paths, database).inspect(expectation)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN

    def test_pending_partial_gallery_rows_are_recoverable_subset(
        self, tmp_path, monkeypatch
    ) -> None:
        """正例：pending 商品（seed 中途崩溃）允许期望 SHA 集的合法子集。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        shas = _sorted_shas("g1", "g2", "g3")
        expectation = _expectation(blob_shas=shas, gallery_seed_required=True)
        self._store_run(database, expectation)
        _seed_gallery_rows(database, product_key="chal-azul-001", shas=shas[:2])
        inspection = _guard(paths, database).inspect(expectation)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN

    def test_needs_review_partial_gallery_rows_are_recoverable_subset(
        self, tmp_path, monkeypatch
    ) -> None:
        """正例：needs_review 商品（受控冲突/崩溃）允许合法子集。"""
        from commerce_ops.infrastructure.sqlite import SQLiteMigrationEvidenceRepository

        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        shas = _sorted_shas("g1", "g2", "g3")
        expectation = _expectation(blob_shas=shas, gallery_seed_required=True)
        self._store_run(database, expectation)
        repo = SQLiteMigrationEvidenceRepository(database)
        repo.mark_item_needs_review(
            expectation.run.run_id,
            "chal-azul-001",
            reason="gallery_conflict",
            at=_T0 + dt.timedelta(seconds=1),
        )
        _seed_gallery_rows(database, product_key="chal-azul-001", shas=shas[:1])
        inspection = _guard(paths, database).inspect(expectation)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN

    def test_pending_product_without_gallery_rows_yet_matches(
        self, tmp_path, monkeypatch
    ) -> None:
        """正例：pending 商品（seed 前崩溃）零 Gallery 行仍可续跑。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(
            blob_shas=_sorted_shas("g1", "g2"), gallery_seed_required=True
        )
        self._store_run(database, expectation)
        inspection = _guard(paths, database).inspect(expectation)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN

    def test_completed_product_missing_gallery_association_fail_closed(
        self, tmp_path, monkeypatch
    ) -> None:
        """反例：completed 商品缺一条关联（seed 不完整）→ unknown_rows fail-closed。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        shas = _sorted_shas("g1", "g2", "g3")
        expectation = _expectation(blob_shas=shas, gallery_seed_required=True)
        self._store_run(database, expectation)
        _seed_gallery_rows(database, product_key="chal-azul-001", shas=shas[:2])
        _mark_items_completed(database, expectation, ("chal-azul-001",))
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_completed_product_without_gallery_rows_fail_closed(
        self, tmp_path, monkeypatch
    ) -> None:
        """反例：completed 商品（期望媒体非空）零 Gallery 行 → unknown_rows。

        即使 media_asset_facts / product_gallery_assets 两表整体为空也必须
        fail-closed（seed-less 旧目标应重新迁移；不允许整表删除后绕过）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(
            blob_shas=_sorted_shas("g1", "g2"), gallery_seed_required=True
        )
        self._store_run(database, expectation)
        _mark_items_completed(database, expectation, ("chal-azul-001",))
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_completed_missing_rows_fail_closed_even_with_other_products_seeded(
        self, tmp_path, monkeypatch
    ) -> None:
        """反例：另一 pending 商品的合法 Gallery 行不 rescue 本 completed 商品——
        completed 商品（期望媒体非空）缺覆盖 → unknown_rows（逐商品独立判定）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        g1, g2 = _sorted_shas("g1", "g2")
        expectation = _two_product_media_expectation(
            first_shas=(g1,), second_shas=(g2,), gallery_seed_required=True
        )
        self._store_run(database, expectation)
        # 001 仍 pending 且已合法 seed；002 completed 但零 Gallery 行。
        _seed_gallery_rows(database, product_key="chal-azul-001", shas=(g1,))
        _mark_items_completed(database, expectation, ("chal-azul-002",))
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_extra_association_sha_rejected(self, tmp_path, monkeypatch) -> None:
        """反例：期望无媒体但目标有关联行（额外 SHA）→ unknown_rows。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(gallery_seed_required=True)  # media_blob_sha256 = ()
        self._store_run(database, expectation)
        _seed_gallery_rows(database, product_key="chal-azul-001", shas=(_sha("g1"),))
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_wrong_product_association_rejected(self, tmp_path, monkeypatch) -> None:
        """反例：SHA 属于商品 001 的期望媒体却关联到商品 002（错商品关联）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        g1 = _sha("g1")
        expectation = _two_product_media_expectation(
            first_shas=(g1,), gallery_seed_required=True
        )
        self._store_run(database, expectation)
        _seed_gallery_rows(database, product_key="chal-azul-002", shas=(g1,))
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    @pytest.mark.parametrize("in_expectation", [True, False])
    def test_dangling_asset_fact_rejected(
        self, tmp_path, monkeypatch, in_expectation: bool
    ) -> None:
        """反例：全局事实无任何合法 Gallery 关联引用（期望媒体内的 dangling /
        期望媒体之外的额外事实）→ unknown_rows。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        g1 = _sha("g1")
        expectation = _expectation(
            blob_shas=(g1,) if in_expectation else (), gallery_seed_required=True
        )
        self._store_run(database, expectation)
        _seed_gallery_facts_only(database, (g1,))
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_orphan_association_without_fact_rejected(self, tmp_path, monkeypatch) -> None:
        """反例：关联行属于期望商品/SHA 但缺全局事实（孤儿关联）→ corrupt_target。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        g1 = _sha("g1")
        expectation = _expectation(blob_shas=(g1,), gallery_seed_required=True)
        self._store_run(database, expectation)
        _seed_gallery_rows(database, product_key="chal-azul-001", shas=(g1,), with_facts=False)
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "corrupt_target"

    def test_completed_shared_fact_covered_across_products(self, tmp_path, monkeypatch) -> None:
        """正例：两商品期望同一内容 SHA：一个全局事实 + 每商品一条关联（复用），
        都 completed 且精确覆盖 → matching_run。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        g1 = _sha("g1")
        expectation = _two_product_media_expectation(
            first_shas=(g1,), second_shas=(g1,), gallery_seed_required=True
        )
        self._store_run(database, expectation)
        _seed_gallery_rows(database, product_key="chal-azul-001", shas=(g1,))
        _seed_gallery_rows(
            database, product_key="chal-azul-002", shas=(g1,), with_facts=False
        )
        _mark_items_completed(database, expectation, ("chal-azul-001", "chal-azul-002"))
        inspection = _guard(paths, database).inspect(expectation)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN
        assert _count(database, "media_asset_facts") == 1
        assert _count(database, "product_gallery_assets") == 2


class TestMatchingRunWithoutGallerySeed:
    """MATCHING_RUN + ``gallery_seed_required=False``（S7-04i）：未注入 Gallery
    的执行器（测试/旧可选 service）对目标的归属合同。

    guard 只按 expectation 的显式字段判定（绝不根据表内容猜测）：false 时三张
    媒体表（media_asset_facts / product_gallery_assets / media_mutations）必须
    全空——completed 目标（其自身从不写 seed 行）可幂等复跑；任一媒体行都意味着
    目标被其它执行器（注入 Gallery 的 seed / 交互媒体运行态）写过，同一 run_id
    也互相不能误放行 → 稳定 unknown_rows fail-closed。
    """

    def _store_run(self, database: SQLiteDatabase, expectation: TargetExpectation) -> None:
        from commerce_ops.infrastructure.sqlite import SQLiteMigrationEvidenceRepository

        SQLiteMigrationEvidenceRepository(database).create_run(expectation.run, expectation.items)

    def test_completed_product_without_gallery_rows_matches(self, tmp_path, monkeypatch) -> None:
        """正例：未注入 Gallery 的执行器 completed 目标（期望媒体非空但三表全空）
        → matching_run（幂等复跑/verify 放行）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(blob_shas=_sorted_shas("g1", "g2"), gallery_seed_required=False)
        self._store_run(database, expectation)
        _mark_items_completed(database, expectation, ("chal-azul-001",))
        inspection = _guard(paths, database).inspect(expectation)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN
        assert _count(database, "media_asset_facts") == 0
        assert _count(database, "product_gallery_assets") == 0
        assert _count(database, "media_mutations") == 0

    def test_pending_product_without_gallery_rows_matches(self, tmp_path, monkeypatch) -> None:
        """正例：pending 商品零媒体行 → matching_run（续跑继续 apply，无 seed）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(blob_shas=_sorted_shas("g1"), gallery_seed_required=False)
        self._store_run(database, expectation)
        inspection = _guard(paths, database).inspect(expectation)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN

    @pytest.mark.parametrize("kind", ["facts", "gallery", "mutations"])
    def test_any_media_row_fail_closed(self, tmp_path, monkeypatch, kind: str) -> None:
        """反例：completed 目标三表存在任一媒体行（含 run 派生形 seed）→
        unknown_rows fail-closed——该目标只能由注入 Gallery 的执行器归属。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(gallery_seed_required=False)
        self._store_run(database, expectation)
        _mark_items_completed(database, expectation, ("chal-azul-001",))
        if kind == "facts":
            _seed_gallery_facts_only(database, (_sha("g1"),))
        elif kind == "gallery":
            _seed_gallery_rows(database, product_key="chal-azul-001", shas=(_sha("g1"),))
        else:
            _seed_media_family(database, "mutations")
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_completed_seeded_target_rejected_for_non_gallery_executor(
        self, tmp_path, monkeypatch
    ) -> None:
        """正反例边界（互相不能误放行）：同一 run_id 的 Gallery seed 目标（其它
        注入 Gallery 执行器所写）对 gallery_seed_required=False 期望 → 任何媒体
        行 unknown_rows fail-closed；而同一目标对 True 期望可放行（对照，证明
        guard 按显式字段而非表内容猜测）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        shas = _sorted_shas("g1")
        false_expectation = _expectation(blob_shas=shas, gallery_seed_required=False)
        true_expectation = _expectation(blob_shas=shas, gallery_seed_required=True)
        self._store_run(database, false_expectation)
        _seed_gallery_rows(database, product_key="chal-azul-001", shas=shas)
        _mark_items_completed(database, false_expectation, ("chal-azul-001",))
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(false_expectation)
        assert exc.value.details["reason"] == "unknown_rows"
        # 同一目标、同一 run 身份，只是执行器声明了 Gallery seed → 放行。
        inspection = _guard(paths, database).inspect(true_expectation)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN

    def test_seedless_completed_target_rejected_for_gallery_executor(
        self, tmp_path, monkeypatch
    ) -> None:
        """反向误放行边界：无 seed 内容的 completed 目标（seed-less 旧目标/其它
        未注入执行器所写）对 gallery_seed_required=True 期望 → completed 缺覆盖
        unknown_rows fail-closed（应重新迁移）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(blob_shas=_sorted_shas("g1"), gallery_seed_required=True)
        self._store_run(database, expectation)
        _mark_items_completed(database, expectation, ("chal-azul-001",))
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"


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
        # 幂等引导收敛：migrate 到当前完整 schema（迁移 1..17，含 migration 16
        # 的 channel_media_uploads 与 migration 17 的 write_authorization 表）
        # 后 guard 仍判 NEW_EMPTY（业务零写），且不再误报 schema_mismatch。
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


# ---------------------------------------------------------------------------
# 回归：migration 11-13 运营业务域表 + migration 16 账号级渠道媒体上传运行态
# （S5 库存/成本、S6 渠道运营、S7-01g 渠道媒体上传）；migration 17 写入授权域
# 由 TestWriteAuthorizationDomainSchema17 单独覆盖
# ---------------------------------------------------------------------------


def _operational_domain_tables() -> tuple[str, ...]:
    """guard 认定的运营/渠道运行态域表全集（migration 11-13 + migration 16 的
    ``channel_media_uploads``；与守卫实现单一来源对照）。migration 17 的
    ``write_authorization`` 属写入授权域（
    ``guard_mod._AUTHORIZATION_DOMAIN_TABLES``），不在此列。"""
    import commerce_ops.infrastructure.migration.product_v1.target_guard as guard_mod

    return tuple(guard_mod._OPERATIONAL_DOMAIN_TABLES)


#: 每张运营/渠道运行态域表的最小合法合成行（裸连接 FK 关闭；guard 只按行数/
#: 归属判定，种子无需满足祖先链）。值 = (sql, params)。
_NEW_DOMAIN_SEED: dict[str, tuple[str, tuple]] = {
    "stock_requests": ("INSERT INTO stock_requests VALUES(?,?,?,?)", ("2026-01-01",1,1,1)),
    "inventory_balances": (
        "INSERT INTO inventory_balances (internal_sku, on_hand, revision,"
        " updated_at) VALUES (?, ?, ?, ?)",
        ("CHA-0000001", 0, 1, _TS),
    ),
    "inventory_movements": (
        "INSERT INTO inventory_movements (movement_id, operation_id, internal_sku,"
        " movement_type, quantity_delta, resulting_balance, reason, actor_id,"
        " idempotency_key, occurred_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("mov-0001", "op-0001", "CHA-0000001", "initial", 0, 0,
         "opening balance", "inv-bot", "idem-0001", _TS),
    ),
    "inventory_operations": (
        "INSERT INTO inventory_operations (operation_id, kind, idempotency_key,"
        " request_fingerprint, occurred_at) VALUES (?, ?, ?, ?, ?)",
        ("op-0001", "stocktake", "idem-op-0001", _sha("fingerprint-op"), _TS),
    ),
    "purchase_cost_records": (
        "INSERT INTO purchase_cost_records (cost_record_id, internal_sku, amount,"
        " currency, effective_at, recorded_by, reason, created_at,"
        " receipt_reference, set_as_current) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("cost-0001", "CHA-0000001", 100, "CLP", _TS, "buyer-1", "restock", _TS,
         None, 1),
    ),
    "reconcile_evidence": (
        "INSERT INTO reconcile_evidence (reconcile_id, internal_sku,"
        " channel_account_key, outcome, reason, actor_id, occurred_at,"
        " reference_type, reference_id, request_fingerprint)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("rec-0001", "CHA-0000001", "ml-0001", "confirmed", "ok", "recon-bot",
         _TS, None, None, _sha("fingerprint-recon")),
    ),
    "reallocation_plans": (
        "INSERT INTO reallocation_plans (plan_id, operation_id, internal_sku,"
        " status, step_index, content_fingerprint) VALUES (?, ?, ?, ?, ?, ?)",
        ("plan-0001", "op-0001", "CHA-0000001", "draft", 0, _sha("fingerprint-plan")),
    ),
    "reallocation_plan_steps": (
        "INSERT INTO reallocation_plan_steps (plan_id, ordinal,"
        " channel_account_key, quantity_delta) VALUES (?, ?, ?, ?)",
        ("plan-0001", 0, "ml-0001", 5),
    ),
    "reallocation_plan_history": (
        "INSERT INTO reallocation_plan_history (plan_id, status, step_index,"
        " channel_account_key, confirmed_after, unknown_after,"
        " request_fingerprint) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("plan-0001", "draft", 0, None, None, None, _sha("fingerprint-hist")),
    ),
    "occupancy_change_history": (
        "INSERT INTO occupancy_change_history (change_id, status, operation_id,"
        " internal_sku, channel_account_key, quantity_delta, confirmed_after,"
        " unknown_after, request_fingerprint) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("occ-0001", "draft", "op-0001", "CHA-0000001", "ml-0001", 5, 5, 0,
         _sha("fingerprint-occ")),
    ),
    "channel_accounts": (
        "INSERT INTO channel_accounts (channel_account_key, channel, display_name,"
        " status, credential_ref, config_profile, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("ml-0001", "mercado_libre", "Cuenta ML", "enabled", "cred-ref-0001",
         "{}", _TS),
    ),
    "channel_allocations": (
        "INSERT INTO channel_allocations (internal_sku, channel_account_key,"
        " confirmed_quantity, unknown_exposure_quantity, writer_type, writer_id,"
        " writer_state) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("CHA-0000001", "ml-0001", 5, 0, "plan", "plan-0001", "approved"),
    ),
    "channel_price_records": (
        "INSERT INTO channel_price_records (channel_account_key, channel,"
        " internal_sku, price_record_seq, amount, currency, set_by, occurred_at,"
        " note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("ml-0001", "mercado_libre", "CHA-0000001", 1, 100, "CLP", "", _TS, None),
    ),
    "channel_listings": (
        "INSERT INTO channel_listings (channel_account_key, listing_key, channel,"
        " listing_mode, product_key, source_revision_id, created_from_plan_id,"
        " created_by, created_at, lifecycle_status, external_listing_id,"
        " supersedes_listing_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("ml-0001", "lst-0001", "mercado_libre", "one_listing_per_sku",
         "chal-azul-001", "rev-0001", "plan-0001", "operator", _TS, "active",
         None, None),
    ),
    "channel_listing_members": (
        "INSERT INTO channel_listing_members (channel_account_key, listing_key,"
        " member_key, product_key, variant_key, internal_sku, seller_sku,"
        " external_variant_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("ml-0001", "lst-0001", "mem-0001", "chal-azul-001", "var-0001",
         "CHA-0000001", None, None),
    ),
    "channel_observed_snapshots": (
        "INSERT INTO channel_observed_snapshots (channel_account_key, listing_key,"
        " channel, external_listing_id, observed_at, values_json)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        ("ml-0001", "lst-0001", "mercado_libre", None, _TS, "{}"),
    ),
    "listing_plans": (
        "INSERT INTO listing_plans (plan_id, channel, channel_account_key,"
        " product_key, source_revision_id, listing_mode, adapter_version,"
        " rules_version, schema_version, created_by, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("plan-0001", "mercado_libre", "ml-0001", "chal-azul-001", "rev-0001",
         "one_listing_per_sku", "adapter-v1", "rules-v1", "schema-v1",
         "operator", _TS),
    ),
    "listing_plan_members": (
        "INSERT INTO listing_plan_members (plan_id, snapshot_seq, member_ordinal,"
        " internal_sku, variant_key, price_clp, publish_quantity, units_per_sale,"
        " seller_sku) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("plan-0001", 1, 1, "CHA-0000001", "var-0001", 100, 1, 1, None),
    ),
    "listing_plan_snapshots": (
        "INSERT INTO listing_plan_snapshots (plan_id, snapshot_seq, status, stale,"
        " stale_reasons_json, content_json, account_config_json,"
        " hero_version_refs_json, validation_json, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("plan-0001", 1, "draft", 0, "[]", "{}", "{}", "[]", "[]", _TS),
    ),
    "submissions": (
        "INSERT INTO submissions (submission_id, channel, channel_account_key,"
        " operation, listing_key, plan_id, source_revision_id, payload_bytes,"
        " payload_sha256, payload_schema, payload_frozen_at, idempotency_key,"
        " resubmits_submission_id, created_by, created_at, status, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("sub-0001", "mercado_libre", "ml-0001", "publish", "lst-0001", None, None,
         b"{}", _sha("fingerprint-sub"), "schema-v1", _TS, None, None,
         "operator", _TS, "succeeded", _TS),
    ),
    "submission_attempts": (
        "INSERT INTO submission_attempts (attempt_id, submission_id, sequence,"
        " kind, outcome, started_at, finished_at, exchange_json, error_json,"
        " uncertain_reason, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("att-0001", "sub-0001", 1, "send", "succeeded", _TS, _TS, "{}", None,
         None, None),
    ),
    "channel_jobs": (
        "INSERT INTO channel_jobs (job_id, job_type, submission_id, created_by,"
        " created_at, status, updated_at, started_at, finished_at, note,"
        " lease_owner, lease_expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
        " ?, ?)",
        ("job-0001", "publish", "sub-0001", "operator", _TS, "pending", _TS, None,
         None, None, None, None),
    ),
    # migration 16 账号级渠道媒体上传记录：最小合法 claim（pending）行。行级
    # trigger 只允许 pending insert，终态只能经 settle；guard 只按行数判定
    # 零行不变量，因此一个合法 pending 行即可代表任意合法形状的非空上传记录。
    "channel_media_uploads": (
        "INSERT INTO channel_media_uploads (upload_id, channel_account_key,"
        " media_id, sha256, status, created_at, updated_at, external_picture_id,"
        " failure_kind) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("up-0001", "ml-0001", "media-0001", "a" * 64, "pending", _TS, _TS,
         None, None),
    ),
    "sales_packaging_identities": (
        "INSERT INTO sales_packaging_identities (packaging_id, product_key,"
        " units_per_sale, current_version, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        ("pack-0001", "chal-azul-001", 3, 0, _TS, _TS),
    ),
    "sales_packaging_versions": (
        "INSERT INTO sales_packaging_versions (packaging_id, product_key, version,"
        " internal_skus_json, hero_version_id, active, created_at, updated_at,"
        " created_by, source_revision_id, unit_basis_revision_id, basis_evidence_json)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("pack-0001", "chal-azul-001", 1, '["CHA-0000001"]', None, 1,
         _TS, _TS, "operator", "rev-0001", "rev-0001", "{}"),
    ),
    "sales_packaging_idempotency": (
        "INSERT INTO sales_packaging_idempotency (operation, idempotency_key,"
        " request_fingerprint, response_json, created_at) VALUES (?, ?, ?, ?, ?)",
        ("packaging.save", "idem-pack-1", _sha("packaging-request"), "{}", _TS),
    ),
    "channel_link_occupancy": (
        "INSERT INTO channel_link_occupancy (channel_account_key, listing_key,"
        " member_key, internal_sku, packaging_id, plan_id, snapshot_seq,"
        " units_per_sale, confirmed_base_units, unknown_base_units, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("ml-0001", "lst-0001", "mem-0001", "CHA-0000001", "pack-0001",
         "plan-0001", 1, 3, 3, 0, _TS),
    ),
    "channel_link_occupancy_effects": (
        "INSERT INTO channel_link_occupancy_effects (effect_id, channel_account_key,"
        " listing_key, member_key, internal_sku, packaging_id, plan_id, snapshot_seq,"
        " units_per_sale, effect_kind, base_units, fingerprint, occurred_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("effect-0001", "ml-0001", "lst-0001", "mem-0001", "CHA-0000001",
         "pack-0001", "plan-0001", 1, 3, "CONFIRM", 3,
         _sha("occupancy-effect"), _TS),
    ),
}

_NEW_DOMAIN_PREREQUISITES: dict[str, tuple[str, tuple]] = {
    "sales_packaging_versions": _NEW_DOMAIN_SEED["sales_packaging_identities"],
}

assert set(_NEW_DOMAIN_SEED) <= set(_operational_domain_tables())


class TestOperationalDomainTablesSchemaCurrent:
    """当前迁移注册表的运营域表在 guard 下的空结构识别：空表
    作为受管结构被识别（不误报 schema_mismatch）；NEW_EMPTY / MATCHING_RUN
    出现任何行都以稳定 ConfigurationError reason=``unknown_target_content``
    fail-closed。

    注：MATCHING_RUN 中 run 自己派生的 SKU 开户台账行（assignment INSERT 触发
    器生成的 inventory balances/movements/operations）合法存在；本类种子行都不
    属于 run（无 SKU assignment），因此对三张台账表也稳定触发归属拒绝。migration
    14 新增的 ``users`` 账号域表与 migration 17 新增的 ``write_authorization``
    写入授权表分别由 ``TestUsersAccountDomainSchema17`` 与
    ``TestWriteAuthorizationDomainSchema17`` 单独覆盖。
    """

    def test_guard_recognizes_exact_current_schema_table_set(self, tmp_path, monkeypatch) -> None:
        """防漂移：guard 期望表集 == 当前权威 migration 注册表产出的真实表集
        （未来追加 migration 时本测试先于运行期误判暴露缺口）。"""
        import commerce_ops.infrastructure.migration.product_v1.target_guard as guard_mod

        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            actual = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                    " AND name NOT LIKE 'sqlite_%'"
                )
            }
        finally:
            conn.close()
        assert actual == set(guard_mod._EXPECTED_TABLES)
        assert set(_operational_domain_tables()) <= actual
        assert set(guard_mod._ACCOUNT_DOMAIN_TABLES) <= actual
        assert set(guard_mod._AUTHORIZATION_DOMAIN_TABLES) <= actual
        assert set(guard_mod._AUTHORIZATION_DOMAIN_TABLES).isdisjoint(
            set(_operational_domain_tables())
        )

    def test_latest_registered_business_table_rows_are_rejected(self, tmp_path, monkeypatch) -> None:
        """Migration 53 binding-batch state is schema-owned but not migration-owned."""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            conn.execute(
                "INSERT INTO existing_listing_binding_batch_idempotency "
                "(actor, idempotency_key, request_fingerprint, migration_id, created_at) "
                "VALUES ('admin:test', 'idem-1', ?, 'binding-1', '2026-11-02T00:00:00Z')",
                ("a" * 64,),
            )
        finally:
            conn.close()

        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "unknown_target_content"
        assert _count(database, "existing_listing_binding_batch_idempotency") == 1
        assert _count(database, "migration_run_intents") == 0

    def test_unknown_schema_table_is_still_rejected(self, tmp_path, monkeypatch) -> None:
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            conn.execute("CREATE TABLE unexpected_unregistered_table (id TEXT)")
        finally:
            conn.close()

        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "schema_mismatch"
        assert _count(database, "migration_run_intents") == 0

    @pytest.mark.parametrize(
        "sql, params",
        [
            (
                "UPDATE catalog_categories SET label = ? WHERE category_id = ?",
                ("伪造类目名称", "home-textiles"),
            ),
            (
                "UPDATE catalog_taxonomy_state SET taxonomy_version = ? WHERE id = 1",
                (2,),
            ),
            (
                "INSERT INTO catalog_categories (category_id, parent_id, label, sort_order)"
                " VALUES (?, NULL, ?, ?)",
                ("forged-category", "伪造类目", 999),
            ),
        ],
    )
    def test_catalog_seed_must_match_registered_migration_exactly(
        self, tmp_path, monkeypatch, sql: str, params: tuple
    ) -> None:
        """固定分类种子逐字段匹配 migration；不能仅以行数或表名放行。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            conn.execute(sql, params)
        finally:
            conn.close()

        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "unknown_target_content"
        assert _count(database, "migration_run_intents") == 0

    @pytest.mark.parametrize("table", sorted(_NEW_DOMAIN_SEED))
    def test_new_empty_operational_row_rejected(self, tmp_path, monkeypatch, table: str) -> None:
        """NEW_EMPTY：任一运营/渠道运行态域表存在行 → unknown_target_content。

        覆盖 migration 11-13 运营域表（含 SKU 开户台账三表）与 migration 16
        的 ``channel_media_uploads``（账号级渠道媒体上传运行态）。零写：guard
        只读拒绝后行数与 run 证据都不变。
        """
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            if table in _NEW_DOMAIN_PREREQUISITES:
                conn.execute(*_NEW_DOMAIN_PREREQUISITES[table])
            conn.execute(*_NEW_DOMAIN_SEED[table])
        finally:
            conn.close()
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "unknown_target_content"
        assert _count(database, table) == 1
        assert _count(database, "migration_run_intents") == 0

    @pytest.mark.parametrize("table", sorted(_NEW_DOMAIN_SEED))
    def test_matching_run_operational_row_rejected(self, tmp_path, monkeypatch, table: str) -> None:
        """MATCHING_RUN：单 run 目标混入任一运营/渠道运行态域行 →
        unknown_target_content（含 migration 16 ``channel_media_uploads``）。

        即使 run evidence 完全匹配也必须拒绝；guard 只读拒绝后零新增。
        """
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation()
        from commerce_ops.infrastructure.sqlite import SQLiteMigrationEvidenceRepository

        SQLiteMigrationEvidenceRepository(database).create_run(
            expectation.run, expectation.items
        )
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            if table in _NEW_DOMAIN_PREREQUISITES:
                conn.execute(*_NEW_DOMAIN_PREREQUISITES[table])
            conn.execute(*_NEW_DOMAIN_SEED[table])
        finally:
            conn.close()
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_target_content"
        assert _count(database, table) == 1
        assert _count(database, "migration_run_intents") == 1


class TestUsersAccountDomainSchema17:
    """migration 14 ``users`` 表在当前 schema 17 guard 下的空结构识别：空表被识别
    为受管结构（NEW_EMPTY / MATCHING_RUN 都接受，不误报 schema_mismatch）；出现
    任意用户行（目标承载了平台身份/账号事实）→ 稳定 ConfigurationError reason=
    ``unknown_target_content`` fail-closed，guard 只读（零写）。
    """

    @staticmethod
    def _seed_user(database: SQLiteDatabase) -> None:
        """插入一条最小合法用户行（合成；guard 只按行数判定，无需真实账号语义）。"""
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            conn.execute(
                "INSERT INTO users (username, role, enabled, created_at, created_by,"
                " updated_at, updated_by) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("migrator", "admin", 1, _TS, "system:seed", _TS, "system:seed"),
            )
        finally:
            conn.close()

    def test_new_empty_empty_users_accepted(self, tmp_path, monkeypatch) -> None:
        """NEW_EMPTY：当前 schema 下空 ``users`` 表（受管结构）被接受 → new_empty。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        assert _count(database, "users") == 0
        inspection = _guard(paths, database).inspect(_expectation())
        assert inspection.verdict == TargetVerdict.NEW_EMPTY

    def test_matching_run_empty_users_accepted(self, tmp_path, monkeypatch) -> None:
        """MATCHING_RUN：续跑目标空 ``users`` 表（受管结构）被接受 → matching_run。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation()
        from commerce_ops.infrastructure.sqlite import SQLiteMigrationEvidenceRepository

        SQLiteMigrationEvidenceRepository(database).create_run(
            expectation.run, expectation.items
        )
        inspection = _guard(paths, database).inspect(expectation)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN

    def test_new_empty_user_row_rejected(self, tmp_path, monkeypatch) -> None:
        """NEW_EMPTY：空目标混入任意用户行 → unknown_target_content（业务漂移）。

        零写：guard 只读拒绝后行数与 run 证据都不变。
        """
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        self._seed_user(database)
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "unknown_target_content"
        assert _count(database, "users") == 1
        assert _count(database, "migration_run_intents") == 0

    def test_matching_run_user_row_rejected(self, tmp_path, monkeypatch) -> None:
        """MATCHING_RUN：单 run 目标混入任意用户行 → unknown_target_content。

        即使 run evidence 完全匹配也必须拒绝；guard 只读拒绝后零新增。
        """
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation()
        from commerce_ops.infrastructure.sqlite import SQLiteMigrationEvidenceRepository

        SQLiteMigrationEvidenceRepository(database).create_run(
            expectation.run, expectation.items
        )
        self._seed_user(database)
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_target_content"
        assert _count(database, "users") == 1
        assert _count(database, "migration_run_intents") == 1


class TestWriteAuthorizationDomainSchema17:
    """migration 17 ``write_authorization`` 表（S7-05A enable-writes 写入授权
    运行态）在当前 schema 17 guard 下的空结构识别：空表被识别为受管结构
    （NEW_EMPTY / MATCHING_RUN 都接受，不误报 schema_mismatch）——schema 17
    仅含空授权表的新目标仍可迁移/续跑；出现任意授权行（目标已执行迁移期后的
    enable-writes 写入授权，属不可迁移的业务/授权状态）→ 稳定
    ConfigurationError reason=``unknown_target_content`` fail-closed（加入
    精确表集只放宽结构识别，不放宽非空目标保护），guard 只读（零写）。
    """

    @staticmethod
    def _seed_authorization(database: SQLiteDatabase) -> None:
        """插入一条最小合法活动授权行（id=1 单行表；guard 只按行数判定，无需
        真实 bundle/报告语义，DB CHECK 约束只要求 hex 与非空文本形状）。"""
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            conn.execute(
                "INSERT INTO write_authorization (id, report_sha256, binding_json,"
                " bundle_dir, bundle_manifest_sha256, authorized_by, authorized_at,"
                " reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (1, _sha("report-1"), "{}", "/evidence/bundle", _sha("manifest-1"),
                 "admin-1", _TS, "all gates passed"),
            )
        finally:
            conn.close()

    def test_new_empty_empty_authorization_accepted(self, tmp_path, monkeypatch) -> None:
        """NEW_EMPTY：当前 schema 17 下空 ``write_authorization`` 表（受管结构）
        被接受 → new_empty（空的新 schema 17 目标可迁移）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        assert _count(database, "write_authorization") == 0
        inspection = _guard(paths, database).inspect(_expectation())
        assert inspection.verdict == TargetVerdict.NEW_EMPTY

    def test_matching_run_empty_authorization_accepted(self, tmp_path, monkeypatch) -> None:
        """MATCHING_RUN：续跑目标空 ``write_authorization`` 表（受管结构）被接受
        → matching_run（匹配 continuation 不受空授权表影响）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation()
        from commerce_ops.infrastructure.sqlite import SQLiteMigrationEvidenceRepository

        SQLiteMigrationEvidenceRepository(database).create_run(
            expectation.run, expectation.items
        )
        inspection = _guard(paths, database).inspect(expectation)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN

    def test_new_empty_authorization_row_rejected(self, tmp_path, monkeypatch) -> None:
        """NEW_EMPTY：空目标混入活动授权行（enable-writes 已授权）→
        unknown_target_content fail-closed（不能因加入表集合而放宽非空目标
        保护）。零写：guard 只读拒绝后行数与 run 证据都不变。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        self._seed_authorization(database)
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(_expectation())
        assert exc.value.details["reason"] == "unknown_target_content"
        assert _count(database, "write_authorization") == 1
        assert _count(database, "migration_run_intents") == 0

    def test_matching_run_authorization_row_rejected(self, tmp_path, monkeypatch) -> None:
        """MATCHING_RUN：单 run 目标混入活动授权行 → unknown_target_content。

        即使 run evidence 完全匹配也必须拒绝（授权行 = 迁移期后的写入授权/业务
        状态，不可迁移）；guard 只读拒绝后零新增。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation()
        from commerce_ops.infrastructure.sqlite import SQLiteMigrationEvidenceRepository

        SQLiteMigrationEvidenceRepository(database).create_run(
            expectation.run, expectation.items
        )
        self._seed_authorization(database)
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_target_content"
        assert _count(database, "write_authorization") == 1
        assert _count(database, "migration_run_intents") == 1


# ---------------------------------------------------------------------------
# 回归：migration 11 SKU 开户台账精确冻结（每个 assignment 恰一组自动开户行）
# ---------------------------------------------------------------------------


_TS_LATER = "2026-01-02T00:00:00.000000+00:00"


class TestSkuOpenLedgerExactAttribution:
    """MATCHING_RUN 的 SKU 开户台账：只允许每个 run assignment 恰一条自动开户
    balance/movement/operation（字段逐字节冻结 = 软件触发器产物）；任何缺失、
    额外（含合法 SKU 上的正式 receipt 流水）或字段漂移都以 ConfigurationError
    reason=unknown_target_content fail-closed，且 guard 只读（零写）。

    构造方式：裸 INSERT 一个 sku_assignment（created_at=_TS）即触发软件侧
    ``sku_assignments_open_inventory_ledger`` 触发器，自动生成与真实软件产物
    逐字节一致的 balance/movement/operation（id、时间、reason/actor/
    fingerprint 全部冻结）。
    """

    @staticmethod
    def _seed_assignment(
        database, sku: str, *, created_at: str = _TS, variant_key: str = "vkey-0001"
    ) -> None:
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            conn.execute(
                "INSERT INTO sku_assignments (internal_sku, product_id,"
                " variant_id, variant_key, variant_legacy_key, basis_json,"
                " created_at) VALUES (?, 'pid-001', ?, ?, 0, '{}', ?)",
                (sku, "var-" + variant_key, variant_key, created_at),
            )
        finally:
            conn.close()

    def _legit(self, tmp_path: Path, monkeypatch) -> tuple[DataPaths, SQLiteDatabase, TargetExpectation]:
        """run evidence + 一个合法 assignment（自动开户三行）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation()
        from commerce_ops.infrastructure.sqlite import SQLiteMigrationEvidenceRepository

        SQLiteMigrationEvidenceRepository(database).create_run(
            expectation.run, expectation.items
        )
        self._seed_assignment(database, "CHA-0001-EST-AZU-M")
        return paths, database, expectation

    @staticmethod
    def _drop_triggers(database: SQLiteDatabase, *names: str) -> None:
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            for name in names:
                conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        finally:
            conn.close()

    def test_matching_run_accepts_exact_auto_open_rows(self, tmp_path: Path, monkeypatch) -> None:
        """合法软件形状（assignment + 三表各一条自动开户行）→ MATCHING_RUN。"""
        paths, database, expectation = self._legit(tmp_path, monkeypatch)
        inspection = _guard(paths, database).inspect(expectation)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN
        assert _count(database, "inventory_balances") == 1
        assert _count(database, "inventory_movements") == 1
        assert _count(database, "inventory_operations") == 1

    def test_matching_run_accepts_per_sku_open_times(self, tmp_path: Path, monkeypatch) -> None:
        """多 SKU 且 created_at 各异：时间逐 assignment 耦合（不是统一时刻）。"""
        paths, database, expectation = self._legit(tmp_path, monkeypatch)
        self._seed_assignment(
            database, "CHA-0001-EST-AZU-L",
            created_at=_TS_LATER, variant_key="vkey-0002",
        )
        inspection = _guard(paths, database).inspect(expectation)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            rows = conn.execute(
                "SELECT b.internal_sku, b.updated_at, m.occurred_at,"
                " o.occurred_at FROM inventory_balances AS b"
                " JOIN inventory_movements AS m USING (internal_sku)"
                " JOIN inventory_operations AS o"
                " ON o.operation_id = 'inv-op-initial-' || b.internal_sku"
            ).fetchall()
        finally:
            conn.close()
        assert sorted((str(r[0]), str(r[1]), str(r[2]), str(r[3])) for r in rows) == [
            ("CHA-0001-EST-AZU-L", _TS_LATER, _TS_LATER, _TS_LATER),
            ("CHA-0001-EST-AZU-M", _TS, _TS, _TS),
        ]

    def test_matching_run_extra_receipt_rows_rejected(self, tmp_path: Path, monkeypatch) -> None:
        """反例（Codex 缺口）：同一合法 SKU 上额外正式 receipt operation + movement
        → unknown_target_content fail-closed；guard 零写。"""
        paths, database, expectation = self._legit(tmp_path, monkeypatch)
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            conn.execute(
                "INSERT INTO inventory_operations (operation_id, kind,"
                " idempotency_key, request_fingerprint, occurred_at)"
                " VALUES ('inv-op-receipt-CHA-0001-EST-AZU-M', 'adjustment',"
                " 'inv-op-receipt-CHA-0001-EST-AZU-M', ?, ?)",
                (_sha("receipt-fingerprint"), _TS),
            )
            conn.execute(
                "INSERT INTO inventory_movements (movement_id, operation_id,"
                " internal_sku, movement_type, quantity_delta, resulting_balance,"
                " reason, actor_id, idempotency_key, occurred_at,"
                " reference_type, reference_id) VALUES"
                " ('inv-mv-receipt-CHA-0001-EST-AZU-M',"
                " 'inv-op-receipt-CHA-0001-EST-AZU-M',"
                " 'CHA-0001-EST-AZU-M', 'receipt', 5, 5, 'GRN-0001', 'alice',"
                " 'inv-op-receipt-CHA-0001-EST-AZU-M', ?, NULL, NULL)",
                (_TS,),
            )
        finally:
            conn.close()
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_target_content"
        # 零写：guard 只读拒绝，额外行/自动开户行/run 证据都未被触碰。
        assert _count(database, "inventory_movements") == 2
        assert _count(database, "inventory_operations") == 2
        assert _count(database, "inventory_balances") == 1
        assert _count(database, "migration_run_intents") == 1

    @pytest.mark.parametrize(
        ("drop_triggers", "sql", "params"),
        [
            # balance 无 no_update 触发器：直接字段漂移。
            ((), "UPDATE inventory_balances SET on_hand = ?", (7,)),
            ((), "UPDATE inventory_balances SET revision = ?", (2,)),
            ((), "UPDATE inventory_balances SET updated_at = ?", (_TS_LATER,)),
            # movement / operation 有 no_update 触发器：测试先撤（镜像既有篡改测试）。
            (("inventory_movements_no_update",), "UPDATE inventory_movements SET reason = ?", ("tampered",)),
            (("inventory_movements_no_update",), "UPDATE inventory_movements SET occurred_at = ?", (_TS_LATER,)),
            (("inventory_movements_no_update",), "UPDATE inventory_movements SET reference_type = ?, reference_id = ?", ("po-0001", "po-0001")),
            (("inventory_operations_no_update",), "UPDATE inventory_operations SET kind = ?", ("stocktake",)),
            (("inventory_operations_no_update",), "UPDATE inventory_operations SET request_fingerprint = ?", ("f" * 64,)),
            (("inventory_operations_no_update",), "UPDATE inventory_operations SET occurred_at = ?", (_TS_LATER,)),
        ],
        ids=[
            "balance_on_hand",
            "balance_revision",
            "balance_updated_at",
            "movement_reason",
            "movement_occurred_at",
            "movement_reference",
            "operation_kind",
            "operation_fingerprint",
            "operation_occurred_at",
        ],
    )
    def test_matching_run_open_row_field_drift_rejected(
        self, tmp_path: Path, monkeypatch, drop_triggers: tuple[str, ...], sql: str, params: tuple
    ) -> None:
        """反例：自动开户行逐字段冻结——任一字段漂移 → unknown_target_content。"""
        paths, database, expectation = self._legit(tmp_path, monkeypatch)
        if drop_triggers:
            self._drop_triggers(database, *drop_triggers)
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            conn.execute(sql, params)
        finally:
            conn.close()
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_target_content"
        assert _count(database, "migration_run_intents") == 1
        assert _count(database, "migration_product_evidence") == 1

    def test_matching_run_missing_auto_open_row_rejected(self, tmp_path: Path, monkeypatch) -> None:
        """反例：自动开户行缺失（movement 被删）→ count 不匹配 fail-closed。"""
        paths, database, expectation = self._legit(tmp_path, monkeypatch)
        self._drop_triggers(database, "inventory_movements_no_delete")
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            conn.execute("DELETE FROM inventory_movements")
        finally:
            conn.close()
        with pytest.raises(ConfigurationError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_target_content"
        assert _count(database, "inventory_movements") == 0
        assert _count(database, "migration_run_intents") == 1


class TestGalleryExpectationDtoValidation:
    """``gallery_seed_required``（S7-04i）是严格 bool 的目标归属合同字段。"""

    def test_gallery_seed_required_rejects_non_bool(self) -> None:
        """DTO 构造即校验：只接受严格 True/False（拒绝 1/None/字符串等替身）。"""
        with pytest.raises(InvalidArgumentError) as exc:
            _expectation(
                target_data_root="/tmp/migration-dto-target", gallery_seed_required=1  # type: ignore[arg-type]
            )
        assert exc.value.details["reason"] == "invalid_type"
        for bad in (None, "true", 0.0):  # type: ignore[assignment]
            with pytest.raises(InvalidArgumentError):
                _expectation(
                    target_data_root="/tmp/migration-dto-target",
                    gallery_seed_required=bad,  # type: ignore[arg-type]
                )

    def test_gallery_seed_required_accepts_strict_bools(self) -> None:
        true_expectation = _expectation(
            target_data_root="/tmp/migration-dto-target", gallery_seed_required=True
        )
        assert true_expectation.gallery_seed_required is True
        false_expectation = _expectation(
            target_data_root="/tmp/migration-dto-target", gallery_seed_required=False
        )
        assert false_expectation.gallery_seed_required is False


# ---------------------------------------------------------------------------
# S7-04k：MATCHING_RUN + ``hero_seed_required=True`` 的 Hero 三表精确归属
# ---------------------------------------------------------------------------


def _hero_intent_canonical(product: ExpectedProductApply) -> str:
    """由期望商品（``initial_hero_version``）重建 deterministic canonical intent
    文本（与迁移 UoW 持久化同一编码纪律；guard 测试种子/期望共用同一函数）。"""
    from commerce_ops.application.product.hero import (
        HeroVersionBinding,
        InitialHeroVersionIntent,
        encode_initial_hero_version_intent,
    )

    expected = product.initial_hero_version
    assert expected is not None
    intent = InitialHeroVersionIntent(
        hero_version_id=expected.hero_version_id,
        product_key=product.product_key,
        version_name=expected.version_name,
        bindings=[
            HeroVersionBinding(variant_id=pair[0], sha256=pair[1])
            for pair in expected.bindings
        ],
    )
    return encode_initial_hero_version_intent(intent)


def _insert_journal(
    database: SQLiteDatabase,
    product: ExpectedProductApply,
    *,
    status: str,
    completed_at: str | None,
) -> None:
    conn = sqlite3.connect(database.path, autocommit=True)
    try:
        conn.execute(
            "INSERT INTO mutation_journal (mutation_id, operation, status,"
            " idempotency_key, payload_ref, created_at, updated_at, completed_at)"
            " VALUES (?, 'product.apply', ?, NULL, NULL, ?, ?, ?)",
            (product.mutation_id, status, _TS, _TS, completed_at),
        )
    finally:
        conn.close()


def _seed_completed_hero_family(
    database: SQLiteDatabase,
    product: ExpectedProductApply,
    *,
    completed_at: str = _TS,
    journal_status: str = "completed",
    version_status: str = "ready",
    version_name: str | None = None,
    name_key: str | None = None,
    created_by: str | None = None,
    version_created_at: str | None = None,
    bindings: tuple[tuple[str, str], ...] | None = None,
    binding_created_at: str | None = None,
    binding_sort_order: int = 0,
    intent_text: str | None = None,
    omit: tuple[str, ...] = (),
) -> None:
    """把一个期望商品写成 journal（默认 completed）+ 全套 Hero 三表行。

    参数可注入受控漂移（名称/name_key/创建者/时间/绑定/缺失行/损坏 intent）；
    版本行按 migration 8 trigger 顺序先 DRAFT + 绑定再转 READY（FK 关闭的裸
    sqlite 连接允许不写祖先 mutation_intents 行——guard 只按本 run 集合判定）。
    """
    expected = product.initial_hero_version
    assert expected is not None
    conn = sqlite3.connect(database.path, autocommit=True)
    try:
        journal_completed_at = completed_at if journal_status == "completed" else None
        _insert_journal(database, product, status=journal_status, completed_at=journal_completed_at)
        if "intent" not in omit:
            text = intent_text if intent_text is not None else _hero_intent_canonical(product)
            conn.execute(
                "INSERT INTO product_initial_hero_intents (mutation_id,"
                " hero_intent_json) VALUES (?, ?)",
                (product.mutation_id, text),
            )
        if "version" not in omit:
            created = version_created_at if version_created_at is not None else completed_at
            conn.execute(
                "INSERT INTO hero_versions (hero_version_id, product_key,"
                " version_name, name_key, source_mutation_id, status, created_by,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'draft', ?, ?, ?)",
                (
                    expected.hero_version_id,
                    product.product_key,
                    version_name if version_name is not None else expected.version_name,
                    name_key if name_key is not None else expected.version_name.casefold(),
                    product.mutation_id,
                    created_by if created_by is not None else expected.created_by,
                    created,
                    created,
                ),
            )
            for variant_id, sha256 in (
                bindings if bindings is not None else expected.bindings
            ):
                conn.execute(
                    "INSERT INTO hero_version_bindings (hero_version_id, variant_id,"
                    " sort_order, media_sha256, created_at) VALUES (?, ?, ?, ?, ?)",
                    (
                        expected.hero_version_id,
                        variant_id,
                        binding_sort_order,
                        sha256,
                        binding_created_at
                        if binding_created_at is not None
                        else completed_at,
                    ),
                )
            if version_status != "draft":
                conn.execute(
                    "UPDATE hero_versions SET status = 'ready', updated_at = ?"
                    " WHERE hero_version_id = ? AND status = 'draft'",
                    (created, expected.hero_version_id),
                )
    finally:
        conn.close()


def _seed_pending_hero_family(
    database: SQLiteDatabase,
    product: ExpectedProductApply,
    *,
    intent_text: str | None = None,
) -> None:
    """崩溃窗口 B：journal pending + 恰一条匹配 intent 行（无 version/binding）。"""
    conn = sqlite3.connect(database.path, autocommit=True)
    try:
        _insert_journal(database, product, status="pending", completed_at=None)
        text = intent_text if intent_text is not None else _hero_intent_canonical(product)
        conn.execute(
            "INSERT INTO product_initial_hero_intents (mutation_id, hero_intent_json)"
            " VALUES (?, ?)",
            (product.mutation_id, text),
        )
    finally:
        conn.close()


class TestMatchingRunHeroSeed:
    """MATCHING_RUN + ``hero_seed_required=True``（S7-04k）：run 自身初始主图
    seed（S7-04k）派生行的只读归属/生命周期校验。

    ``product_initial_hero_intents`` / ``hero_versions`` /
    ``hero_version_bindings`` 允许属于本 run 期望商品的行（intent 按 mutation_id、
    version/binding 按期望 hero_version_id 与 source mutation 配对；每行逐字段与
    确定性计划一致，时间锚 == journal completed_at）。逐商品状态与 journal 生命
    周期一致：无 journal → 零行；pending/needs_review journal → 恰一条匹配
    intent、无 version/binding；completed journal → intent + 恰一条 READY
    Version + 全部绑定。completed 商品缺行/全空、任何额外/跨商品/漂移行一律
    fail-closed（hero_seed_required=False 的三表全空语义见既有
    ``test_matching_run_with_hero_rows_rejected``）。
    """

    def _store_run(self, database: SQLiteDatabase, expectation: TargetExpectation) -> None:
        from commerce_ops.infrastructure.sqlite import SQLiteMigrationEvidenceRepository

        SQLiteMigrationEvidenceRepository(database).create_run(expectation.run, expectation.items)

    def test_completed_product_full_hero_family_matches(self, tmp_path, monkeypatch) -> None:
        """正例：completed journal + 全套 Hero 行（READY 'Inicial' + 全部绑定、
        created_at == journal completed_at）→ matching_run。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(hero_seed_required=True)
        self._store_run(database, expectation)
        _seed_completed_hero_family(database, expectation.products[0])
        inspection = _guard(paths, database).inspect(expectation)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN

    def test_pending_journal_with_intent_only_matches(self, tmp_path, monkeypatch) -> None:
        """正例：崩溃窗口 B（journal pending + 恰一条匹配 intent、无版本/绑定）→
        可续跑（启动恢复在重放后补齐 READY 版本）。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(hero_seed_required=True)
        self._store_run(database, expectation)
        _seed_pending_hero_family(database, expectation.products[0])
        inspection = _guard(paths, database).inspect(expectation)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN

    def test_product_without_journal_and_without_hero_rows_matches(
        self, tmp_path, monkeypatch
    ) -> None:
        """正例：商品 apply 尚未开始（无 journal、无任何 Hero 行）→ 可续跑。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(hero_seed_required=True)
        self._store_run(database, expectation)
        inspection = _guard(paths, database).inspect(expectation)
        assert inspection.verdict == TargetVerdict.MATCHING_RUN

    def test_completed_product_without_hero_rows_fail_closed(
        self, tmp_path, monkeypatch
    ) -> None:
        """反例：completed journal 但零 Hero 行（seed-less 旧目标 / 整表删除后
        绕过）→ unknown_rows fail-closed。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(hero_seed_required=True)
        self._store_run(database, expectation)
        _insert_journal(database, expectation.products[0], status="completed", completed_at=_TS)
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_completed_product_missing_intent_row_fail_closed(self, tmp_path, monkeypatch) -> None:
        """反例：completed 有 version/绑定但 intent 行缺失 → unknown_rows。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(hero_seed_required=True)
        self._store_run(database, expectation)
        _seed_completed_hero_family(database, expectation.products[0], omit=("intent",))
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_completed_product_missing_version_row_fail_closed(self, tmp_path, monkeypatch) -> None:
        """反例：completed 有 intent 但缺 READY Version 行 → unknown_rows。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(hero_seed_required=True)
        self._store_run(database, expectation)
        _seed_completed_hero_family(database, expectation.products[0], omit=("version",))
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_completed_product_missing_binding_fail_closed(self, tmp_path, monkeypatch) -> None:
        """反例：completed 版本缺一条绑定（绑定集不完整）→ unknown_rows。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        product_key = "chal-azul-001"
        first, second = ("v-" + product_key, _sha("hero-" + product_key)), (
            "v-extra-" + product_key,
            _sha("hero-extra-" + product_key),
        )
        expectation = _expectation(
            hero_seed_required=True, hero_bindings=(first, second)
        )
        self._store_run(database, expectation)
        # 只 seed 第一条绑定 → 绑定集不完整。
        _seed_completed_hero_family(database, expectation.products[0], bindings=(first,))
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_extra_binding_row_fail_closed(self, tmp_path, monkeypatch) -> None:
        """反例：期望只含一条绑定但目标多插一条（额外 variant/sha）→ unknown_rows。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        product_key = "chal-azul-001"
        expectation = _expectation(hero_seed_required=True)
        self._store_run(database, expectation)
        extra = (("v-extra-" + product_key, _sha("hero-extra-" + product_key)),)
        _seed_completed_hero_family(
            database,
            expectation.products[0],
            bindings=expectation.products[0].initial_hero_version.bindings + extra,
        )
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_version_name_drift_fail_closed(self, tmp_path, monkeypatch) -> None:
        """反例：READY 版本名/name_key 漂移（非 'Inicial'/'inicial'）→ unknown_rows。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(hero_seed_required=True)
        self._store_run(database, expectation)
        _seed_completed_hero_family(
            database, expectation.products[0], version_name="Otro", name_key="otro"
        )
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_version_status_not_ready_fail_closed(self, tmp_path, monkeypatch) -> None:
        """反例：版本行仍为 draft（未提交 READY）→ unknown_rows。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(hero_seed_required=True)
        self._store_run(database, expectation)
        _seed_completed_hero_family(database, expectation.products[0], version_status="draft")
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_version_time_drift_fail_closed(self, tmp_path, monkeypatch) -> None:
        """反例：版本 created_at 与 journal completed_at 漂移（时间漂移）→
        unknown_rows。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(hero_seed_required=True)
        self._store_run(database, expectation)
        _seed_completed_hero_family(
            database,
            expectation.products[0],
            version_created_at="2026-02-01T00:00:00.000000+00:00",
        )
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_hero_created_by_drift_fail_closed(self, tmp_path, monkeypatch) -> None:
        """反例：READY 版本创建者与期望 actor 漂移 → unknown_rows。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(hero_seed_required=True)
        self._store_run(database, expectation)
        _seed_completed_hero_family(
            database, expectation.products[0], created_by="someone-else"
        )
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_binding_time_drift_fail_closed(self, tmp_path, monkeypatch) -> None:
        """反例：绑定行 created_at 与 journal completed_at 漂移（时间漂移）→
        unknown_rows。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(hero_seed_required=True)
        self._store_run(database, expectation)
        _seed_completed_hero_family(
            database,
            expectation.products[0],
            binding_created_at="2026-02-01T00:00:00.000000+00:00",
        )
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_binding_sort_order_drift_fail_closed(self, tmp_path, monkeypatch) -> None:
        """反例：绑定行 sort_order 非 0（初始 Apply 固定 0）→ unknown_rows。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(hero_seed_required=True)
        self._store_run(database, expectation)
        _seed_completed_hero_family(
            database, expectation.products[0], binding_sort_order=1
        )
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_intent_text_drift_fail_closed(self, tmp_path, monkeypatch) -> None:
        """反例：intent 行 canonical 文本与期望计划漂移 → unknown_rows。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(hero_seed_required=True)
        self._store_run(database, expectation)
        drifted = _hero_intent_canonical(expectation.products[0]).replace(
            '"version_name":"Inicial"', '"version_name":"Otro"'
        )
        assert drifted != _hero_intent_canonical(expectation.products[0])
        _seed_completed_hero_family(
            database, expectation.products[0], intent_text=drifted
        )
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_pending_journal_with_ready_version_fail_closed(self, tmp_path, monkeypatch) -> None:
        """反例：journal pending 但存在 READY Version/绑定（finalize 未跑不该有
        版本行）→ unknown_rows。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(hero_seed_required=True)
        self._store_run(database, expectation)
        _seed_completed_hero_family(
            database,
            expectation.products[0],
            journal_status="pending",
            completed_at=_TS,
        )
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_hero_rows_without_any_journal_fail_closed(self, tmp_path, monkeypatch) -> None:
        """反例：无 journal（apply 未开始）却已有 intent/版本行 → unknown_rows。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(hero_seed_required=True)
        self._store_run(database, expectation)
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            conn.execute(
                "INSERT INTO product_initial_hero_intents (mutation_id,"
                " hero_intent_json) VALUES (?, ?)",
                (
                    expectation.products[0].mutation_id,
                    _hero_intent_canonical(expectation.products[0]),
                ),
            )
        finally:
            conn.close()
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_extra_intent_row_outside_run_fail_closed(self, tmp_path, monkeypatch) -> None:
        """反例：期望之外的 intent 行（额外 mutation）→ unknown_rows。"""
        paths, database = _create_target(tmp_path, monkeypatch)
        _boot(paths, database)
        expectation = _expectation(hero_seed_required=True)
        self._store_run(database, expectation)
        conn = sqlite3.connect(database.path, autocommit=True)
        try:
            conn.execute(
                "INSERT INTO product_initial_hero_intents (mutation_id,"
                " hero_intent_json) VALUES ('stray-hero-mutation', '{}')"
            )
        finally:
            conn.close()
        with pytest.raises(ConflictError) as exc:
            _guard(paths, database).inspect(expectation)
        assert exc.value.details["reason"] == "unknown_rows"

    def test_hero_rows_missing_from_expected_product_dto_fail_closed(
        self, tmp_path, monkeypatch
    ) -> None:
        """反例：hero_seed_required=True 但商品缺逐商品 Hero 期望 → 构造即拒绝
        （guard 不做猜测/隐式降级）。"""
        base = _expectation(hero_seed_required=True)
        with pytest.raises(InvalidArgumentError) as exc:
            TargetExpectation(
                run=base.run,
                target_data_root="/tmp/migration-dto-target",
                items=base.items,
                products=tuple(
                    ExpectedProductApply(
                        product_key=product.product_key,
                        product_id=product.product_id,
                        product_type_key=product.product_type_key,
                        mutation_id=product.mutation_id,
                        revision_id=product.revision_id,
                        source_sha256=product.source_sha256,
                        conversion_sha256=product.conversion_sha256,
                        payload_ref=product.payload_ref,
                        product_sha256=product.product_sha256,
                        media_manifest_sha256=product.media_manifest_sha256,
                        sku_category_code=product.sku_category_code,
                        media_blob_sha256=product.media_blob_sha256,
                        initial_hero_version=None,
                    )
                    for product in base.products
                ),
                gallery_seed_required=False,
                hero_seed_required=True,
            )
        assert exc.value.details["reason"] == "hero_expectation_mismatch"


class TestHeroExpectationDtoValidation:
    """``hero_seed_required``（S7-04k）是严格 bool 的目标归属合同字段。"""

    def test_hero_seed_required_rejects_non_bool(self) -> None:
        """DTO 构造即校验：只接受严格 True/False（拒绝 1/None/字符串等替身）。"""
        for bad in (1, None, "true", 0.0):  # type: ignore[assignment]
            with pytest.raises(InvalidArgumentError):
                _expectation(
                    target_data_root="/tmp/migration-dto-target",
                    hero_seed_required=bad,  # type: ignore[arg-type]
                )

    def test_hero_seed_required_accepts_strict_bools(self) -> None:
        true_expectation = _expectation(
            target_data_root="/tmp/migration-dto-target", hero_seed_required=True
        )
        assert true_expectation.hero_seed_required is True
        assert true_expectation.products[0].initial_hero_version is not None
        false_expectation = _expectation(
            target_data_root="/tmp/migration-dto-target", hero_seed_required=False
        )
        assert false_expectation.hero_seed_required is False
        assert false_expectation.products[0].initial_hero_version is None

    def test_hero_created_by_and_version_name_validated(self) -> None:
        """期望 Hero DTO 构造即校验：created_by 非空身份 token；version_name 走
        V2 10.3 名称规则（稳定拒绝，不回显名称正文）。"""
        with pytest.raises(InvalidArgumentError):
            _expectation(
                target_data_root="/tmp/migration-dto-target",
                hero_seed_required=True,
                hero_created_by="",
            )
