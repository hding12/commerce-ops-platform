"""SQLite migration 10（S4-02F1）统一媒体 mutation schema 测试。

覆盖（真实 tmp_path SQLite + 显式迁移；确定性小规模正反例，无 fuzz）：

- 注册表：migration 10 名称固定 ``enable-independent-media-mutations`` 且只冻结在
  历史下标 9（不再假设它是全局尾版本）；历史 migration 1–9 名称/checksum/语句继续
  冻结（重建校验），当前完整版本序列由权威 get_migrations 派生。
- fresh：从空库整批应用到当前完整版本序列（由 get_migrations 派生）、幂等重跑，
  在最终 schema 上严格校验 v10 重建结构；与既有 9→10 升级、回滚等专项独立。
- 9→10 无损升级：含既有 Product Apply 初始 Hero（READY + 绑定）与 Gallery
  事实/关联行的 v9 库逐字段/逐绑定/逐 Gallery 事实完全一致（旧 source_mutation_id
  保持原值、source_hero_mutation_id 为 NULL），外键仍指向新 hero_versions。
- 故障回滚：真实 v9 库上应用必然失败的 v10 → 整批回滚（无 media_mutations 半
  ledger、无 *_old/临时表、hero 数据与台账回到 v9 原状），修复后干净升级。
- checksum 冻结与漂移 fail-closed、并发 migrate。
- media_mutations：列/主键/(operation, idempotency_key) 唯一、operation/action
  严格映射 CHECK、request_fingerprint 64 位小写 sha256、ExecutionContext 审计字段
  （worker 必须有 triggered_by）、status/needs_review_reason 配对、UPDATE/DELETE
  append-only trigger 拒绝。
- hero_versions 重建等价：两种来源恰好一个非空 CHECK（零/双来源拒绝）、两列各自
  唯一、FK（mutation_intents / media_mutations）、NULL 来源不可改写（IS 语义，
  双向改写均 ABORT）、DRAFT-only insert、状态机、终态冻结/不可删除、绑定不可变与
  draft-parent 规则等价 migration 8。
- Hero 来源身份 trigger：独立 Hero 来源必须引用同 product_key/object_id 的
  media.hero.mutate completed create_draft/clone_draft 记录（跨商品/跨版本/错误
  action/非 completed/错误 operation 一律拒绝）。
- SQLiteHeroVersionRepository 回归：Product Apply 来源 create_draft 行为/错误码
  兼容；独立 Hero 来源行可严格解码且不向公开领域对象暴露 provenance；零来源/双
  来源/错误 Hero mutation 来源 fail-closed（corrupt_stored_record）。

本文件只用 tmp_path SQLite 与标准库线程；不读取或写入任何正式 data root /
workspace / state / secrets / 日志 / 媒体文件。
"""

from __future__ import annotations

import sqlite3
import threading

import pytest

from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    ErrorCode,
    NotFoundError,
)
from commerce_ops.application.media import HeroVersion, HeroVersionStatus
from commerce_ops.application.product.hero import HeroVersionBinding
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteHeroVersionRepository,
    get_migrations,
)
from commerce_ops.infrastructure.sqlite import migrations as migrations_module
from commerce_ops.infrastructure.sqlite.migrations import SchemaMigration

_FIXED_TS = "2026-01-01T00:00:00.000000+00:00"
_LATER_TS = "2026-01-02T00:00:00.000000+00:00"
_HEX64 = "a" * 64
_HEX64_B = "b" * 64

_V10_NAME = "enable-independent-media-mutations"

_MEDIA_TABLE = "media_mutations"
_VERSION_TABLE = "hero_versions"
_BINDING_TABLE = "hero_version_bindings"

# media_mutations 全列（显式冻结断言；不含 bytes/路径/basename/正文/凭证/异常）。
_MEDIA_COLUMNS = (
    "mutation_id",
    "operation",
    "action",
    "idempotency_key",
    "request_fingerprint",
    "actor",
    "source",
    "request_id",
    "triggered_by",
    "product_key",
    "object_id",
    "status",
    "needs_review_reason",
    "occurred_at",
)

# v10 重建后 hero_versions 全列（两种来源恰好一个非空）。
_VERSION_COLUMNS = (
    "hero_version_id",
    "product_key",
    "version_name",
    "name_key",
    "source_mutation_id",
    "source_hero_mutation_id",
    "status",
    "created_by",
    "created_at",
    "updated_at",
)

# v10 新增/重建的 trigger（media append-only + hero 重建等价 + 来源身份）。
_V10_TRIGGERS = frozenset(
    {
        "media_mutations_no_update",
        "media_mutations_no_delete",
        "hero_versions_no_rewrite",
        "hero_versions_draft_only_insert",
        "hero_versions_status_transition",
        "hero_versions_non_draft_frozen",
        "hero_versions_terminal_no_delete",
        "hero_version_bindings_draft_parent_insert",
        "hero_version_bindings_no_update",
        "hero_version_bindings_draft_parent_delete",
        "hero_versions_hero_source_identity_insert",
        "hero_versions_hero_source_identity_update",
    }
)


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "media-schema.db")


@pytest.fixture
def database(db_path) -> SQLiteDatabase:
    database = SQLiteDatabase(db_path)
    database.migrate()
    return database


# ---------------------------------------------------------------- SQL 辅助


def _raw(path: str, *, foreign_keys: bool = False,
         ignore_checks: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(path, autocommit=True)
    conn.row_factory = sqlite3.Row
    if foreign_keys:
        conn.execute("PRAGMA foreign_keys = ON")
    if ignore_checks:
        conn.execute("PRAGMA ignore_check_constraints = ON")
    return conn


def _tables(path: str) -> set[str]:
    conn = _raw(path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {str(row[0]) for row in rows}
    finally:
        conn.close()


def _triggers(path: str) -> set[str]:
    conn = _raw(path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger'"
        ).fetchall()
        return {str(row[0]) for row in rows}
    finally:
        conn.close()


def _ledger(path: str) -> list[tuple[int, str, str]]:
    conn = _raw(path)
    try:
        rows = conn.execute(
            "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()
        return [(int(r[0]), str(r[1]), str(r[2])) for r in rows]
    finally:
        conn.close()


def _table_columns(path: str, table: str) -> list[tuple[str, str, int, int]]:
    conn = _raw(path)
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return [(str(r[1]), str(r[2]), int(r[3]), int(r[5])) for r in rows]
    finally:
        conn.close()


def _index_column_sets(path: str, table: str) -> set[tuple[str, ...]]:
    conn = _raw(path)
    try:
        result: set[tuple[str, ...]] = set()
        indexes = conn.execute(f"PRAGMA index_list({table!r})").fetchall()
        for index in indexes:
            columns = conn.execute(f"PRAGMA index_info({index[1]!r})").fetchall()
            result.add(tuple(str(row[2]) for row in columns))
        return result
    finally:
        conn.close()


def _count(path: str, table: str,
           where: str | None = None, params: tuple[object, ...] = ()) -> int:
    sql = f"SELECT count(*) FROM {table}"
    if where is not None:
        sql += f" WHERE {where}"
    conn = _raw(path)
    try:
        row = conn.execute(sql, params).fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0])


def _select(path: str, sql: str,
            params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
    conn = _raw(path)
    try:
        return list(conn.execute(sql, params))
    finally:
        conn.close()


def _drop_table_triggers(path: str, table: str) -> None:
    conn = _raw(path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger'"
            " AND tbl_name = ?",
            (table,),
        ).fetchall()
        for row in rows:
            conn.execute(f"DROP TRIGGER {row['name']}")
    finally:
        conn.close()


def _insert(conn: sqlite3.Connection, table: str,
            row: dict[str, object]) -> None:
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
        tuple(row.values()),
    )


# ---------------------------------------------------------------- 行构造器


def _valid_media_row(**overrides: object) -> dict[str, object]:
    """合法 media_mutations 终态行（completed hero create_draft）。"""
    row: dict[str, object] = {
        "mutation_id": "mm-hero-0001",
        "operation": "media.hero.mutate",
        "action": "create_draft",
        "idempotency_key": "idem-hero-0001",
        "request_fingerprint": "f" * 64,
        "actor": "alice@example.com",
        "source": "web",
        "request_id": "req-media-1",
        "triggered_by": None,
        "product_key": "cal-0001",
        "object_id": "hv-0001",
        "status": "completed",
        "needs_review_reason": None,
        "occurred_at": _FIXED_TS,
    }
    row.update(overrides)
    return row


def _valid_version_row(**overrides: object) -> dict[str, object]:
    """合法 v10 hero_versions 行（Product Apply 来源：source_mutation_id 设置、
    source_hero_mutation_id 为 NULL）。"""
    row: dict[str, object] = {
        "hero_version_id": "hv-0001",
        "product_key": "cal-0001",
        "version_name": "首版主图",
        "name_key": "首版主图".casefold(),
        "source_mutation_id": "mut-apply-0001",
        "source_hero_mutation_id": None,
        "status": "draft",
        "created_by": "alice@example.com",
        "created_at": _FIXED_TS,
        "updated_at": _FIXED_TS,
    }
    row.update(overrides)
    return row


def _seed_product_apply_mutation(conn: sqlite3.Connection,
                                 mutation_id: str,
                                 product_key: str = "cal-0001") -> None:
    """预置 mutation_journal + mutation_intents（Product Apply 来源 FK 用）。"""
    conn.execute(
        "INSERT INTO mutation_journal (mutation_id, operation, status,"
        " idempotency_key, payload_ref, created_at, updated_at, completed_at,"
        " needs_review_reason) VALUES (?, 'product.apply', 'pending', NULL,"
        " NULL, ?, ?, NULL, NULL)",
        (mutation_id, _FIXED_TS, _FIXED_TS),
    )
    conn.execute(
        "INSERT INTO mutation_intents (mutation_id, operation, actor, source,"
        " capabilities_json, request_id, idempotency_key, triggered_by,"
        " product_key, revision_id, revision_number, parent_revision_id,"
        " product_sha256, media_manifest_sha256, change_reason,"
        " restored_from_revision_id) VALUES (?, 'product.apply', 'alice',"
        " 'web', '[\"read\",\"product.write\"]', 'req-1', NULL, NULL, ?,"
        " 'rev-0001', 1, NULL, ?, ?, 'initial', NULL)",
        (mutation_id, product_key, _HEX64, _HEX64_B),
    )


def _seed_v9_business_rows(path: str) -> None:
    """在已迁移到 v9 的库写入 Product Apply 初始 Hero（READY + 两条绑定）与
    Gallery 事实/关联行（代表既有正式业务行）。v9 hero_versions 还没有
    source_hero_mutation_id 列（其 schema 与 migration 8 一致）。"""
    conn = _raw(path, foreign_keys=True)
    try:
        _seed_product_apply_mutation(conn, "mut-apply-0001")
        _seed_product_apply_mutation(conn, "mut-apply-0002", product_key="cal-0002")

        def v9_version_row(**overrides: object) -> dict[str, object]:
            row: dict[str, object] = {
                "hero_version_id": "hv-0001",
                "product_key": "cal-0001",
                "version_name": "首版主图",
                "name_key": "首版主图",
                "source_mutation_id": "mut-apply-0001",
                "status": "draft",
                "created_by": "alice@example.com",
                "created_at": _FIXED_TS,
                "updated_at": _FIXED_TS,
            }
            row.update(overrides)
            return row

        # 初始 Hero：同一 finalize 事务先建 DRAFT + 绑定，再提交为 READY。
        _insert(conn, _VERSION_TABLE, v9_version_row())
        _insert(
            conn,
            _BINDING_TABLE,
            {
                "hero_version_id": "hv-0001",
                "variant_id": "var-0001",
                "sort_order": 0,
                "media_sha256": _HEX64,
                "created_at": _FIXED_TS,
            },
        )
        _insert(
            conn,
            _BINDING_TABLE,
            {
                "hero_version_id": "hv-0001",
                "variant_id": "var-0002",
                "sort_order": 0,
                "media_sha256": _HEX64_B,
                "created_at": _FIXED_TS,
            },
        )
        conn.execute(
            "UPDATE hero_versions SET status = 'ready', updated_at = ?"
            " WHERE hero_version_id = 'hv-0001'",
            (_LATER_TS,),
        )
        # 第二个商品保留一个 DRAFT 版本（DRAFT 期可改名/删除路径也参与迁移）。
        _insert(
            conn,
            _VERSION_TABLE,
            v9_version_row(
                hero_version_id="hv-0002",
                product_key="cal-0002",
                version_name="Hero_principal",
                name_key="hero_principal",
                source_mutation_id="mut-apply-0002",
            ),
        )
        # Gallery 事实 + Product 关联（v9 业务行）。
        conn.execute(
            "INSERT INTO media_asset_facts (sha256, image_format, width,"
            " height, byte_size, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (_HEX64, "jpeg", 800, 800, 1234, _FIXED_TS),
        )
        conn.execute(
            "INSERT INTO product_gallery_assets (product_key, sha256, basename,"
            " created_by, created_at) VALUES (?, ?, ?, ?, ?)",
            ("cal-0001", _HEX64, "hero.jpg", "alice@example.com", _FIXED_TS),
        )
    finally:
        conn.close()


# ---------------------------------------------------------------- 注册表冻结


def test_migration_10_registry_prefix_through_10_is_contiguous_and_frozen() -> None:
    """migration 10 是权威注册表中一个冻结的历史前缀成员（下标 9），不再假设它是
    全局尾版本：当前完整版本序列从 get_migrations 派生，v10 之后的已批准迁移可继续
    追加在它后面而 v10 的名称/checksum/位置保持不变。当前全局尾由
    ``test_sqlite_database`` 负责。"""
    registered = get_migrations()
    # 权威注册表：1..current 连续、无重复、不重排（历史前缀冻结契约随全局尾派生）。
    assert [migration.version for migration in registered] == list(
        range(1, len(registered) + 1)
    )
    assert len(registered) >= 10
    # v10 固定在历史下标 9（之后追加更晚迁移不改动 v10 位置）。
    assert registered[9].version == 10
    assert registered[9].name == _V10_NAME
    # 历史 1-9 名称冻结（不被改写、不被重排）。
    assert registered[0].name == "create-mutation-journal-and-product-revisions"
    assert registered[7].name == "create-initial-hero-versions"
    assert registered[8].name == "create-product-gallery-assets"
    # 通过 v10 的历史前缀名称唯一；checksum 只由语句决定，同语句重建即稳定（契约）。
    prefix = registered[:10]
    assert len({migration.name for migration in prefix}) == 10
    rebuilt = tuple(
        SchemaMigration(version=m.version, name=m.name, statements=m.statements)
        for m in prefix
    )
    assert [r.checksum for r in rebuilt] == [m.checksum for m in prefix]


def test_migration_10_statements_rebuild_hero_tables_and_ledger() -> None:
    """v10 语句集合包含：media_mutations 建表与 append-only trigger、hero 表
    rename/建新/拷贝/drop 重建序列与 v10 语义 trigger 重建。"""
    migration = get_migrations()[9]
    assert migration.name == _V10_NAME
    text = "\n".join(migration.statements)
    assert "CREATE TABLE media_mutations" in text
    assert "CREATE TRIGGER media_mutations_no_update" in text
    assert "CREATE TRIGGER media_mutations_no_delete" in text
    assert "ALTER TABLE hero_versions RENAME TO hero_versions_old" in text
    assert "CREATE TABLE hero_versions" in text
    assert "INSERT INTO hero_versions" in text
    assert "SELECT hero_version_id, product_key, version_name, name_key," in text
    assert "source_hero_mutation_id" in text
    assert "ALTER TABLE hero_version_bindings RENAME TO hero_version_bindings_old" in text
    assert "DROP TABLE hero_version_bindings_old" in text
    assert "DROP TABLE hero_versions_old" in text
    assert "CREATE TRIGGER hero_versions_hero_source_identity_insert" in text
    assert "CREATE TRIGGER hero_versions_hero_source_identity_update" in text
    # 不修改 migration 1-9：历史名称与 checksum 冻结断言。
    history = get_migrations()[:9]
    for migration_index, historical in enumerate(history):
        rebuilt = type(historical)(
            version=historical.version,
            name=historical.name,
            statements=historical.statements,
        )
        assert rebuilt.checksum == historical.checksum, migration_index
        assert historical.checksum == (
            migrations_module.MIGRATIONS[migration_index].checksum
        )


# ---------------------------------------------------------------- fresh 0->10


def test_fresh_migrate_applies_current_tail_with_v10_invariants(db_path) -> None:
    """空库上整批迁移到权威注册表派生的当前完整版本序列（不再冻结为以 v10 为全局
    尾），幂等重跑；v10 重建产物的结构不变式在最终 schema 上仍严格成立。"""
    current = tuple(migration.version for migration in get_migrations())
    database = SQLiteDatabase(db_path)
    assert database.schema_version() == 0
    assert database.migrate() == current
    assert database.schema_version() == current[-1]
    assert {_MEDIA_TABLE, _VERSION_TABLE, _BINDING_TABLE} <= _tables(db_path)
    assert _V10_TRIGGERS <= _triggers(db_path)
    # 无临时表残留（*_old / *_new）。
    leftover = {
        name for name in _tables(db_path)
        if name.endswith("_old") or name.endswith("_new")
    }
    assert leftover == set()
    # 重建后的 hero_versions 列形状：保留旧列名 + 新增可空 source_hero_mutation_id。
    version_columns = _table_columns(db_path, _VERSION_TABLE)
    assert [column[0] for column in version_columns] == list(_VERSION_COLUMNS)
    notnull = {column[0] for column in version_columns if column[2] == 1}
    assert notnull == set(_VERSION_COLUMNS) - {
        "source_mutation_id", "source_hero_mutation_id",
    }
    # integrity / 外键全部通过（重建无孤儿/坏引用）。
    assert database.integrity_check()[0].detail == "ok"
    assert database.foreign_key_check() == ()
    # 幂等重跑。
    assert database.migrate() == ()
    assert len(_ledger(db_path)) == len(current)
    assert database.schema_version() == current[-1]


def test_v10_hero_columns_uniques_and_fks(db_path) -> None:
    """v10 hero_versions：两来源唯一约束、FK 到 mutation_intents/media_mutations、
    恰好一个非空 CHECK（行级不变式由 CHECK/唯一/FK 共同表达）。"""
    SQLiteDatabase(db_path).migrate()
    assert _index_column_sets(db_path, _VERSION_TABLE) == {
        ("hero_version_id",),
        ("product_key", "name_key"),
        ("source_mutation_id",),
        ("source_hero_mutation_id",),
    }
    conn = _raw(db_path)
    try:
        fks = conn.execute(f"PRAGMA foreign_key_list({_VERSION_TABLE})").fetchall()
    finally:
        conn.close()
    assert len(fks) == 2
    parents = {str(fk[2]) for fk in fks}
    assert parents == {"mutation_intents", "media_mutations"}
    # 两来源必须恰好一个非空（含 NULL 行级 CHECK）。
    conn = _raw(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _VERSION_TABLE,
                _valid_version_row(source_mutation_id=None),
            )
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _VERSION_TABLE,
                _valid_version_row(
                    source_mutation_id="mut-x", source_hero_mutation_id="mm-x"
                ),
            )
    finally:
        conn.close()
    assert _count(db_path, _VERSION_TABLE) == 0


# ---------------------------------------------------------------- 9->10 无损升级


def test_v9_ledger_upgrades_to_v10_losslessly(db_path, monkeypatch) -> None:
    """含 Product Apply 初始 Hero/Gallery 业务行的 v9 库升级到 v10：逐字段/逐绑定/
    逐 Gallery 事实完全一致，旧 source_mutation_id 保持原值、source_hero_mutation_id
    为 NULL，外键仍指向新 hero_versions。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:9])
    database = SQLiteDatabase(db_path)
    assert database.migrate() == (1, 2, 3, 4, 5, 6, 7, 8, 9)
    assert database.schema_version() == 9
    _seed_v9_business_rows(db_path)
    # 升级前逐行快照（显式列）。
    version_sql = (
        "SELECT hero_version_id, product_key, version_name, name_key,"
        " source_mutation_id, status, created_by, created_at, updated_at"
        f" FROM {_VERSION_TABLE} ORDER BY hero_version_id"
    )
    binding_sql = (
        "SELECT hero_version_id, variant_id, sort_order, media_sha256,"
        " created_at FROM hero_version_bindings"
        " ORDER BY hero_version_id, variant_id"
    )
    before_versions = _select(db_path, version_sql)
    before_bindings = _select(db_path, binding_sql)
    before_gallery = _select(
        db_path,
        "SELECT product_key, sha256, basename, created_by, created_at"
        " FROM product_gallery_assets ORDER BY product_key, sha256",
    )
    before_facts = _select(
        db_path,
        "SELECT sha256, image_format, width, height, byte_size, created_at"
        " FROM media_asset_facts ORDER BY sha256",
    )
    ledger_v9 = _ledger(db_path)
    assert len(before_versions) == 2
    assert len(before_bindings) == 2

    # 恢复到 v10 历史尾（real[:10]，由权威 get_migrations 派生）：无损升级断言在
    # “恰好 v10”的 schema 上执行，不依赖后续尾迁移是否存在。
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:10])
    assert database.migrate() == (10,)
    assert database.schema_version() == 10
    # 台账 1-9 不被改写；v10 与注册表一致。
    ledger = _ledger(db_path)
    assert ledger[:9] == ledger_v9
    assert ledger[9][1] == real[9].name
    assert ledger[9][2] == real[9].checksum
    # 版本行逐字段一致（唯一差 = 新增列 source_hero_mutation_id 为 NULL）。
    after_versions = _select(
        db_path,
        "SELECT hero_version_id, product_key, version_name, name_key,"
        " source_mutation_id, source_hero_mutation_id, status, created_by,"
        " created_at, updated_at FROM hero_versions"
        " ORDER BY hero_version_id",
    )
    assert [tuple(row) for row in after_versions] == [
        (
            "hv-0001", "cal-0001", "首版主图", "首版主图", "mut-apply-0001",
            None, "ready", "alice@example.com", _FIXED_TS, _LATER_TS,
        ),
        (
            "hv-0002", "cal-0002", "Hero_principal", "hero_principal",
            "mut-apply-0002", None, "draft", "alice@example.com",
            _FIXED_TS, _FIXED_TS,
        ),
    ]
    # 绑定逐行一致。
    after_bindings = _select(db_path, binding_sql)
    assert [tuple(row) for row in after_bindings] == [
        tuple(row) for row in before_bindings
    ]
    # Gallery 事实与关联逐行一致。
    after_gallery = _select(
        db_path,
        "SELECT product_key, sha256, basename, created_by, created_at"
        " FROM product_gallery_assets ORDER BY product_key, sha256",
    )
    after_facts = _select(
        db_path,
        "SELECT sha256, image_format, width, height, byte_size, created_at"
        " FROM media_asset_facts ORDER BY sha256",
    )
    assert [tuple(row) for row in after_gallery] == [
        tuple(row) for row in before_gallery
    ]
    assert [tuple(row) for row in after_facts] == [
        tuple(row) for row in before_facts
    ]
    # 无临时表残留；完整性/外键全通过；幂等重跑。
    leftover = {
        name for name in _tables(db_path)
        if name.endswith("_old") or name.endswith("_new")
    }
    assert leftover == set()
    assert database.integrity_check()[0].detail == "ok"
    assert database.foreign_key_check() == ()
    assert database.migrate() == ()
    # 恢复到当前完整注册表后，允许继续应用 v10 之后的已批准迁移（11..current）到
    # 当前尾：clean continuation、幂等、台账长度与权威注册表一致。
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real)
    assert database.migrate() == tuple(
        migration.version for migration in real[10:]
    )
    assert database.schema_version() == real[-1].version
    assert database.migrate() == ()
    assert len(_ledger(db_path)) == len(real)


def test_v10_failure_rolls_back_whole_batch_without_partial_rebuild(
    db_path, monkeypatch,
) -> None:
    """真实 v9 库（含业务行）上应用必然失败的 v10 → 整批回滚：无 media_mutations
    半 ledger、无 *_old/临时表/部分重建，v9 台账与业务数据原状；修复后干净升级。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:9])
    database = SQLiteDatabase(db_path)
    assert database.migrate() == (1, 2, 3, 4, 5, 6, 7, 8, 9)
    _seed_v9_business_rows(db_path)
    ledger_v9 = _ledger(db_path)
    version_sql = (
        "SELECT hero_version_id, product_key, version_name, name_key,"
        " source_mutation_id, status, created_by, created_at, updated_at"
        f" FROM {_VERSION_TABLE} ORDER BY hero_version_id"
    )
    before_versions = _select(db_path, version_sql)

    # 构造「先跑一段真实 v10 语句再失败」的迁移：验证无半版残留。
    broken = type(real[9])(
        version=10,
        name=_V10_NAME,
        statements=(*real[9].statements, "THIS IS NOT VALID SQL;"),
    )
    monkeypatch.setattr(
        migrations_module, "MIGRATIONS", (*real[:9], broken)
    )
    with pytest.raises(ConfigurationError):
        database.migrate()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real)
    # v9 台账与结构原样；v10 无任何残留。
    assert _ledger(db_path) == ledger_v9
    assert database.schema_version() == 9
    assert _MEDIA_TABLE not in _tables(db_path)
    leftover = {
        name for name in _tables(db_path)
        if name.endswith("_old") or name.endswith("_new")
    }
    assert leftover == set()
    # hero 表仍是 v9 形状（无 source_hero_mutation_id 列），业务行原样。
    columns = _table_columns(db_path, _VERSION_TABLE)
    assert [column[0] for column in columns] == [
        "hero_version_id", "product_key", "version_name", "name_key",
        "source_mutation_id", "status", "created_by", "created_at",
        "updated_at",
    ]
    assert [tuple(row) for row in _select(db_path, version_sql)] == [
        tuple(row) for row in before_versions
    ]
    assert _count(db_path, _BINDING_TABLE) == 2
    assert _count(db_path, "product_gallery_assets") == 1
    assert _count(db_path, "media_asset_facts") == 1
    # 修复注册表（已恢复为当前完整注册表）后干净升级到当前尾：v10 先重建 hero 表，
    # 后续已批准迁移（11..current）继续应用，最终幂等可恢复。
    assert database.migrate() == tuple(
        migration.version for migration in real[9:]
    )
    assert database.schema_version() == real[-1].version
    assert _MEDIA_TABLE in _tables(db_path)
    leftover = {
        name for name in _tables(db_path)
        if name.endswith("_old") or name.endswith("_new")
    }
    assert leftover == set()


def test_v10_checksum_drift_fails_closed(db_path, monkeypatch) -> None:
    """台账已登记 version 10 后再运行改动过的 version 10 → checksum_drift。本测试只
    构造 v10 及其历史前缀（registry 截取到 real[:10]），使台账恰好到 v10，避免未来
    尾迁移以 unknown_schema_version 掩盖目标断言。"""
    real = get_migrations()
    # 只在 v10 历史前缀上迁移：台账登记恰好到 v10，不含任何更晚尾版本。
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:10])
    database = SQLiteDatabase(db_path)
    database.migrate()
    ledger = _ledger(db_path)
    assert [row[0] for row in ledger] == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    assert ledger[9][0] == 10
    drifted = type(real[9])(
        version=10,
        name=_V10_NAME,
        statements=(real[9].statements[0] + " -- drift", *real[9].statements[1:]),
    )
    # 换成同一历史前缀但 v10 语句被改写的注册表：台账真实 v10 checksum vs 新 drifted
    # checksum → checksum_drift(10)（仍无 unknown_schema_version 干扰）。
    monkeypatch.setattr(
        migrations_module, "MIGRATIONS", (*real[:9], drifted)
    )
    with pytest.raises(ConfigurationError) as exc:
        database.migrate()
    assert exc.value.details["reason"] == "checksum_drift"
    assert exc.value.details["version"] == 10
    # 漂移不改写台账。
    assert _ledger(db_path) == ledger


def test_concurrent_migrate_to_current_tail_is_idempotent(db_path) -> None:
    """两个并发 migrate() 都成功，且只有一个返回新应用版本（权威注册表派生的当前
    完整尾版本）。"""
    current = tuple(migration.version for migration in get_migrations())
    database_a = SQLiteDatabase(db_path)
    database_b = SQLiteDatabase(db_path)
    results: list[object] = []
    errors: list[Exception] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def run(database: SQLiteDatabase) -> None:
        try:
            barrier.wait(timeout=10)
            newly = database.migrate()
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
            return
        with lock:
            results.append(newly)

    threads = [
        threading.Thread(target=run, args=(database_a,)),
        threading.Thread(target=run, args=(database_b,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert errors == []
    assert sorted(results) == [(), current]
    assert len(_ledger(db_path)) == len(current)
    assert database_a.schema_version() == current[-1]
    assert SQLiteDatabase(db_path).migrate() == ()


# ---------------------------------------------------------------- media_mutations 结构


def test_media_mutations_column_shapes_pk_and_uniques(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    columns = _table_columns(db_path, _MEDIA_TABLE)
    assert [column[0] for column in columns] == list(_MEDIA_COLUMNS)
    # 类型：全部 TEXT。
    assert all(column[1] == "TEXT" for column in columns)
    # NOT NULL 集合（request_id / triggered_by / needs_review_reason 可空）。
    nullable = {column[0] for column in columns if column[2] == 0}
    assert nullable == {"request_id", "triggered_by", "needs_review_reason"}
    # 主键：mutation_id 唯一主键（单列 pk 标志 1）。
    assert [column[3] for column in columns] == [1, 0, 0, 0, 0, 0, 0, 0,
                                                 0, 0, 0, 0, 0, 0]
    # (operation, idempotency_key) 唯一（幂等重放判定）。
    assert _index_column_sets(db_path, _MEDIA_TABLE) == {
        ("mutation_id",),
        ("operation", "idempotency_key"),
    }
    # media_mutations 自身无外键；append-only trigger 已注册。
    conn = _raw(db_path)
    try:
        fks = conn.execute(f"PRAGMA foreign_key_list({_MEDIA_TABLE})").fetchall()
    finally:
        conn.close()
    assert len(fks) == 0
    assert {"media_mutations_no_update", "media_mutations_no_delete"} <= _triggers(
        db_path
    )
    # 不存媒体 bytes/路径/basename/正文/凭证/异常文本。
    forbidden_names = ("bytes", "path", "basename", "content", "json",
                       "secret", "error", "exception", "payload")
    column_names = [column[0] for column in columns]
    for name in forbidden_names:
        assert all(name not in column for column in column_names), name


def test_media_mutations_accepts_valid_terminal_rows(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        # hero mutate：八个动作全部合法（抽查 create/clone/promote）。
        for index, action in enumerate(
            ("create_draft", "clone_draft", "promote", "delete_draft")
        ):
            _insert(
                conn,
                _MEDIA_TABLE,
                _valid_media_row(
                    mutation_id=f"mm-hero-{action}",
                    action=action,
                    idempotency_key=f"idem-{action}",
                    object_id=f"hv-{index:04d}",
                ),
            )
        # gallery register。
        _insert(
            conn,
            _MEDIA_TABLE,
            _valid_media_row(
                mutation_id="mm-gallery-0001",
                operation="media.gallery.register",
                action="register",
                idempotency_key="idem-gallery-0001",
                product_key="cal-0001",
                object_id=_HEX64,
                request_fingerprint="e" * 64,
                occurred_at="2025-12-31T23:59:59.999999+00:00",
            ),
        )
        # worker 必须带 triggered_by（合法行）。
        _insert(
            conn,
            _MEDIA_TABLE,
            _valid_media_row(
                mutation_id="mm-worker-0001",
                action="archive",
                idempotency_key="idem-worker-0001",
                actor="system:media-job",
                source="worker",
                triggered_by="alice@example.com",
                object_id="hv-0099",
            ),
        )
        # needs_review 必须带原因（合法行）。
        _insert(
            conn,
            _MEDIA_TABLE,
            _valid_media_row(
                mutation_id="mm-review-0001",
                idempotency_key="idem-review-0001",
                object_id="hv-0098",
                status="needs_review",
                needs_review_reason="media policy review",
            ),
        )
    finally:
        conn.close()
    assert _count(db_path, _MEDIA_TABLE) == 7


@pytest.mark.parametrize(
    ("case_id", "overrides"),
    [
        ("empty_mutation_id", {"mutation_id": ""}),
        ("space_mutation_id", {"mutation_id": "mm-1 "}),
        ("control_mutation_id", {"mutation_id": "mm\u00010001"}),
        ("unknown_operation", {"operation": "media.detail.update"}),
        ("empty_operation", {"operation": ""}),
        ("hero_op_with_register_action", {
            "operation": "media.hero.mutate", "action": "register",
        }),
        ("hero_op_with_unknown_action", {
            "operation": "media.hero.mutate", "action": "reorder",
        }),
        ("gallery_op_with_hero_action", {
            "operation": "media.gallery.register", "action": "create_draft",
        }),
        ("gallery_op_with_unknown_action", {
            "operation": "media.gallery.register", "action": "upload",
        }),
        ("empty_action", {"action": ""}),
        ("empty_idempotency_key", {"idempotency_key": ""}),
        ("null_idempotency_key", {"idempotency_key": None}),
        ("space_idempotency_key", {"idempotency_key": "idem-1 "}),
        ("empty_request_fingerprint", {"request_fingerprint": ""}),
        ("short_fingerprint", {"request_fingerprint": "f" * 63}),
        ("long_fingerprint", {"request_fingerprint": "f" * 65}),
        ("uppercase_fingerprint", {"request_fingerprint": "F" * 64}),
        ("nonhex_fingerprint", {"request_fingerprint": "g" + "f" * 63}),
        ("empty_actor", {"actor": ""}),
        ("space_actor", {"actor": "alice "}),
        ("invalid_source", {"source": "root"}),
        ("empty_request_id", {"request_id": ""}),
        ("empty_triggered_by", {"triggered_by": ""}),
        ("worker_without_triggered_by", {
            "actor": "system:media-job", "source": "worker", "triggered_by": None,
        }),
        ("empty_product_key", {"product_key": ""}),
        ("space_product_key", {"product_key": "cal-0001 "}),
        ("empty_object_id", {"object_id": ""}),
        ("control_object_id", {"object_id": "hv\u00010001"}),
        ("invalid_status", {"status": "pending"}),
        ("reason_without_needs_review", {
            "status": "completed", "needs_review_reason": "unexpected",
        }),
        ("needs_review_without_reason", {
            "status": "needs_review", "needs_review_reason": None,
        }),
        ("empty_reason", {"status": "needs_review", "needs_review_reason": ""}),
        ("null_occurred_at", {"occurred_at": None}),
        ("empty_occurred_at", {"occurred_at": ""}),
        ("short_occurred_at", {"occurred_at": _FIXED_TS[:-1]}),
        ("trailing_occurred_at", {"occurred_at": _FIXED_TS + "0"}),
        ("space_instead_of_t", {
            "occurred_at": "2026-01-01 00:00:00.000000+00:00",
        }),
        ("lowercase_t", {
            "occurred_at": "2026-01-01t00:00:00.000000+00:00",
        }),
        ("no_microsecond_dot", {
            "occurred_at": "2026-01-01T00:00:00+00:00",
        }),
        ("missing_zone_suffix", {
            "occurred_at": "2026-01-01T00:00:00.000000",
        }),
        ("non_utc_zone_offset", {
            "occurred_at": "2026-01-01T00:00:00.000000+05:00",
        }),
        ("wrong_colon_positions", {
            "occurred_at": "2026-01-01T00:00:00.000000+0:000",
        }),
        ("non_digit_month", {
            "occurred_at": "2026-ab-01T00:00:00.000000+00:00",
        }),
        ("non_digit_micros", {
            "occurred_at": "2026-01-01T00:00:00.00abcd+00:00",
        }),
    ],
)
def test_media_mutations_rejects_illegal_rows(
    db_path, case_id: str, overrides: dict[str, object],
) -> None:
    del case_id  # 仅用于参数化可读 id
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _MEDIA_TABLE, _valid_media_row(**overrides))
    finally:
        conn.close()
    assert _count(db_path, _MEDIA_TABLE) == 0


def test_media_mutations_mutation_id_and_idempotency_uniqueness(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        _insert(conn, _MEDIA_TABLE, _valid_media_row())
        # mutation_id 全局唯一（主键）。
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _MEDIA_TABLE, _valid_media_row())
        # (operation, idempotency_key) 唯一：同 key 同 operation 拒绝。
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _MEDIA_TABLE,
                _valid_media_row(mutation_id="mm-dup-key"),
            )
        # 同 idempotency_key 不同 operation 允许（hero/gallery 各自幂等域）。
        _insert(
            conn,
            _MEDIA_TABLE,
            _valid_media_row(
                mutation_id="mm-gallery-same-key",
                operation="media.gallery.register",
                action="register",
                object_id=_HEX64,
                request_fingerprint="e" * 64,
            ),
        )
        # 同 operation 不同 idempotency_key 允许。
        _insert(
            conn,
            _MEDIA_TABLE,
            _valid_media_row(
                mutation_id="mm-hero-0002",
                idempotency_key="idem-hero-0002",
                object_id="hv-0002",
            ),
        )
    finally:
        conn.close()
    assert _count(db_path, _MEDIA_TABLE) == 3


def test_media_mutations_rows_are_append_only(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        _insert(conn, _MEDIA_TABLE, _valid_media_row())
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE media_mutations SET status = 'needs_review',"
                " needs_review_reason = 'tampered' WHERE mutation_id = ?",
                ("mm-hero-0001",),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "DELETE FROM media_mutations WHERE mutation_id = ?",
                ("mm-hero-0001",),
            )
    finally:
        conn.close()
    assert _count(db_path, _MEDIA_TABLE) == 1


# ---------------------------------------------------------------- hero 来源 trigger


def _seed_hero_media_source(path: str, **overrides: object) -> str:
    """写入一条 completed media.hero.mutate create_draft 台账行（返回 mutation_id）。"""
    mutation_id = str(overrides.get("mutation_id", "mm-source-0001"))
    row = dict(overrides)
    row.pop("mutation_id", None)
    row.setdefault("object_id", "hv-src-0001")
    row.setdefault("idempotency_key", f"idem-{mutation_id}")
    _insert_raw_media(path, mutation_id=mutation_id, **row)
    return mutation_id


def _insert_raw_media(path: str, *, mutation_id: str, **overrides: object) -> None:
    conn = _raw(path, foreign_keys=True)
    try:
        _insert(conn, _MEDIA_TABLE, _valid_media_row(mutation_id=mutation_id,
                                                     **overrides))
    finally:
        conn.close()


def _insert_hero_with_source(path: str, hero_mutation_id: str,
                             **overrides: object) -> None:
    """插入以独立 Hero mutation 为唯一来源的 hero_versions 行（status 默认 draft）。"""
    row = _valid_version_row(
        source_mutation_id=None,
        source_hero_mutation_id=hero_mutation_id,
        hero_version_id=overrides.pop("hero_version_id", "hv-src-0001"),
        **overrides,
    )
    conn = _raw(path, foreign_keys=True)
    try:
        _insert(conn, _VERSION_TABLE, row)
    finally:
        conn.close()


def test_hero_source_identity_trigger_accepts_matching_source(db_path) -> None:
    """正例：hero 来源 = 同 product_key/object_id 的 media.hero.mutate completed
    create_draft 记录。"""
    SQLiteDatabase(db_path).migrate()
    mutation_id = _seed_hero_media_source(db_path, product_key="cal-0001")
    _insert_hero_with_source(db_path, mutation_id, product_key="cal-0001")
    assert _count(db_path, _VERSION_TABLE) == 1
    # clone_draft 同样合法（台账 object_id = 新克隆版本 id）。
    mutation_id_clone = _seed_hero_media_source(
        db_path,
        mutation_id="mm-source-clone",
        action="clone_draft",
        idempotency_key="idem-clone",
        object_id="hv-clone-0001",
    )
    _insert_hero_with_source(
        db_path, mutation_id_clone,
        hero_version_id="hv-clone-0001",
        version_name="克隆版本",
        name_key="克隆版本",
    )
    assert _count(db_path, _VERSION_TABLE) == 2


@pytest.mark.parametrize(
    ("case_id", "source_overrides", "version_overrides"),
    [
        ("cross_product", {"product_key": "cal-0002"}, {}),
        ("cross_object", {"object_id": "hv-other"}, {}),
        ("wrong_action", {"action": "promote"}, {}),
        ("wrong_operation", {"operation": "media.gallery.register",
                             "action": "register", "object_id": "hv-src-0001"}, {}),
        ("not_completed", {"status": "needs_review",
                           "needs_review_reason": "policy"}, {}),
    ],
)
def test_hero_source_identity_trigger_rejects_forged_sources(
    db_path, case_id: str, source_overrides: dict[str, object],
    version_overrides: dict[str, object],
) -> None:
    """反例：跨商品/跨版本/错误 action/错误 operation/非 completed 来源一律拒绝。"""
    del case_id
    SQLiteDatabase(db_path).migrate()
    mutation_id = _seed_hero_media_source(db_path, **source_overrides)
    with pytest.raises(sqlite3.IntegrityError):
        _insert_hero_with_source(db_path, mutation_id, **version_overrides)
    assert _count(db_path, _VERSION_TABLE) == 0


def test_hero_source_identity_triggers_keep_single_product_predicate(db_path) -> None:
    """来源身份 trigger 的身份谓词（product_key/object_id）在每条 trigger 的
    CREATE 语句内恰好出现一次（回归锁：防止重复条件混入造成语义漂移）。"""
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"
            " AND name IN ('hero_versions_hero_source_identity_insert',"
            " 'hero_versions_hero_source_identity_update')"
        ).fetchall()
    finally:
        conn.close()
    assert {str(row[0]) for row in rows} == {
        "hero_versions_hero_source_identity_insert",
        "hero_versions_hero_source_identity_update",
    }
    for row in rows:
        body = str(row[1])
        assert body.count("product_key = NEW.product_key") == 1, row[0]
        assert body.count("object_id = NEW.hero_version_id") == 1, row[0]


def test_hero_source_product_identity_guard_positive_and_negative(db_path) -> None:
    """正反例对：同 product/同 object 的 completed create_draft 来源被接受；
    跨 product（action/status/object 均合法，仅 product 不同）来源被拒绝 ——
    反例只被 product 谓词拦截，锁定该身份条件必须存在且生效。"""
    SQLiteDatabase(db_path).migrate()
    # 正例：台账与版本同 product cal-0001、同 object hv-own → 接受。
    _insert_raw_media(db_path, mutation_id="mm-own",
                      object_id="hv-own", idempotency_key="idem-own")
    _insert_hero_with_source(db_path, "mm-own", hero_version_id="hv-own",
                             version_name="自身版本", name_key="自身版本")
    assert _count(db_path, _VERSION_TABLE) == 1
    # 反例：台账 product = cal-0002（action/status/op/object 均匹配），版本属
    # cal-0001 → 只有 product 谓词会拒绝。
    _insert_raw_media(db_path, mutation_id="mm-cross-prod",
                      product_key="cal-0002", object_id="hv-cross",
                      idempotency_key="idem-cross-prod")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_hero_with_source(
            db_path, "mm-cross-prod", hero_version_id="hv-cross",
            version_name="跨商品版本", name_key="跨商品版本",
        )
    assert _count(db_path, _VERSION_TABLE) == 1


def test_hero_source_fk_requires_existing_media_mutation(db_path) -> None:
    """FK：source_hero_mutation_id 必须引用一条已存在 media_mutations 行。"""
    SQLiteDatabase(db_path).migrate()
    with pytest.raises(sqlite3.IntegrityError):
        _insert_hero_with_source(db_path, "mm-missing-0001")
    assert _count(db_path, _VERSION_TABLE) == 0
def test_hero_source_unique_limits_one_version_per_media_mutation(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    mutation_id = _seed_hero_media_source(db_path)
    _insert_hero_with_source(db_path, mutation_id)
    # 同一 media mutation 不能派生第二个版本（UNIQUE(source_hero_mutation_id)）。
    with pytest.raises(sqlite3.IntegrityError):
        _insert_hero_with_source(
            db_path, mutation_id,
            hero_version_id="hv-second", version_name="第二个",
        )
    assert _count(db_path, _VERSION_TABLE) == 1


def test_hero_source_columns_cannot_be_rewritten_including_null(db_path) -> None:
    """NULL 来源不可改写：Product Apply 行不能改写 source_hero_mutation_id 为值；
    Hero 来源行不能改写为 NULL / 其它值（IS 语义，无三值逻辑绕过）。"""
    SQLiteDatabase(db_path).migrate()
    # Product Apply 来源行（source_mutation_id 非空，hero 列 NULL）。
    conn = _raw(db_path, foreign_keys=True)
    try:
        _seed_product_apply_mutation(conn, "mut-apply-0001")
        _insert(conn, _VERSION_TABLE, _valid_version_row())
    finally:
        conn.close()
    # 正向改写（NULL -> 值 / 值 -> NULL / 值 -> 值）全部 ABORT。
    for column, value in (
        ("source_hero_mutation_id", "mm-forged"),
        ("source_mutation_id", None),
        ("source_mutation_id", "mut-other"),
    ):
        conn = _raw(db_path)
        try:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    f"UPDATE hero_versions SET {column} = ?"
                    " WHERE hero_version_id = 'hv-0001'",
                    (value,),
                )
        finally:
            conn.close()
    # Hero 来源行同理（NULL 改写 / 其它值改写均拒绝）。
    mutation_id = _seed_hero_media_source(db_path)
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(conn, _VERSION_TABLE, _valid_version_row(
            hero_version_id="hv-src-0001",
            version_name="独立版本",
            name_key="独立版本",
            source_mutation_id=None,
            source_hero_mutation_id=mutation_id,
        ))
    finally:
        conn.close()
    conn = _raw(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE hero_versions SET source_mutation_id = 'mut-apply-0001'"
                " WHERE hero_version_id = 'hv-src-0001'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE hero_versions SET source_hero_mutation_id = NULL"
                " WHERE hero_version_id = 'hv-src-0001'"
            )
    finally:
        conn.close()
    assert _count(db_path, _VERSION_TABLE) == 2


def test_v10_state_machine_and_immutability_equivalent_to_v8(db_path) -> None:
    """重建后的状态机/绑定规则与 migration 8 等价（DRAFT-only insert、单向推进、
    终态冻结/不可删除、绑定只随 DRAFT 父版本增删、绑定行不可 UPDATE）。"""
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        _seed_product_apply_mutation(conn, "mut-apply-0001")
        # 只能以 DRAFT 插入。
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _VERSION_TABLE, _valid_version_row(status="ready"))
        _insert(conn, _VERSION_TABLE, _valid_version_row())
        _insert(
            conn,
            _BINDING_TABLE,
            {
                "hero_version_id": "hv-0001",
                "variant_id": "var-0001",
                "sort_order": 0,
                "media_sha256": _HEX64,
                "created_at": _FIXED_TS,
            },
        )
        # DRAFT 期改名允许；推进 ready 后一切冻结。
        conn.execute(
            "UPDATE hero_versions SET version_name = '第二版', name_key = ?,"
            " updated_at = ? WHERE hero_version_id = 'hv-0001'",
            ("第二版".casefold(), _LATER_TS),
        )
        conn.execute(
            "UPDATE hero_versions SET status = 'ready', updated_at = ?"
            " WHERE hero_version_id = 'hv-0001'",
            ("2026-01-03T00:00:00.000000+00:00",),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE hero_versions SET status = 'draft'"
                " WHERE hero_version_id = 'hv-0001'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE hero_versions SET version_name = '第三版'"
                " WHERE hero_version_id = 'hv-0001'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _BINDING_TABLE,
                {
                    "hero_version_id": "hv-0001",
                    "variant_id": "var-0002",
                    "sort_order": 0,
                    "media_sha256": _HEX64_B,
                    "created_at": _FIXED_TS,
                },
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE hero_version_bindings SET media_sha256 = ?"
                " WHERE hero_version_id = 'hv-0001'",
                (_HEX64_B,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "DELETE FROM hero_version_bindings WHERE hero_version_id = 'hv-0001'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "DELETE FROM hero_versions WHERE hero_version_id = 'hv-0001'"
            )
        # ready -> archived 允许；archived 后任何改写/删除拒绝。
        conn.execute(
            "UPDATE hero_versions SET status = 'archived', updated_at = ?"
            " WHERE hero_version_id = 'hv-0001'",
            ("2026-01-04T00:00:00.000000+00:00",),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE hero_versions SET updated_at = ?"
                " WHERE hero_version_id = 'hv-0001'",
                ("2026-01-05T00:00:00.000000+00:00",),
            )
    finally:
        conn.close()
    assert _count(db_path, _VERSION_TABLE) == 1
    assert _count(db_path, _BINDING_TABLE) == 1


def test_v10_bindings_still_require_draft_parent(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        # 孤儿绑定（无父版本）拒绝。
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _BINDING_TABLE,
                {
                    "hero_version_id": "hv-nobody",
                    "variant_id": "var-0001",
                    "sort_order": 0,
                    "media_sha256": _HEX64,
                    "created_at": _FIXED_TS,
                },
            )
        # DRAFT 父版本可删绑定（编辑语义）；READY 后删除被拒。
        _seed_product_apply_mutation(conn, "mut-apply-0001")
        _insert(conn, _VERSION_TABLE, _valid_version_row())
        _insert(
            conn,
            _BINDING_TABLE,
            {
                "hero_version_id": "hv-0001",
                "variant_id": "var-0001",
                "sort_order": 0,
                "media_sha256": _HEX64,
                "created_at": _FIXED_TS,
            },
        )
        conn.execute(
            "DELETE FROM hero_version_bindings WHERE hero_version_id = 'hv-0001'"
        )
        assert _count(db_path, _BINDING_TABLE) == 0
        # DRAFT 版本行可删除（无绑定引用时）。
        conn.execute("DELETE FROM hero_versions WHERE hero_version_id = 'hv-0001'")
        assert _count(db_path, _VERSION_TABLE) == 0
    finally:
        conn.close()


# ---------------------------------------------------------------- Repository 回归


def _seed_repo_mutation(path: str, mutation_id: str) -> None:
    conn = _raw(path, foreign_keys=True)
    try:
        _seed_product_apply_mutation(conn, mutation_id)
    finally:
        conn.close()


def _build_version(hero_version_id: str = "hero-9001",
                   **overrides: object) -> HeroVersion:
    from datetime import datetime, timezone

    fields: dict[str, object] = {
        "hero_version_id": hero_version_id,
        "product_key": "cal-0001",
        "version_name": "首版主图",
        "created_by": "alice@example.com",
        "created_at": datetime(2026, 2, 1, 8, 0, 0, tzinfo=timezone.utc),
        "bindings": (HeroVersionBinding("var-0001", _HEX64),),
    }
    fields.update(overrides)
    return HeroVersion(**fields)  # type: ignore[arg-type]


def test_repo_create_draft_product_apply_source_still_compatible(
    database, db_path,
) -> None:
    """既有 create_draft(source_mutation_id=...) 只走 Product Apply 来源：行为与
    错误码兼容（来源缺失 NotFoundError、来源占用 ConflictError、ID/名称冲突）。"""
    repo = SQLiteHeroVersionRepository(database)
    _seed_repo_mutation(db_path, "mut-create-1")
    version = _build_version()
    created = repo.create_draft(version, source_mutation_id="mut-create-1")
    assert created == version
    assert repo.get("hero-9001") == version
    # 独立 Hero 来源行不得通过 create_draft 写入 mutation_intents（FK 缺失）。
    with pytest.raises(NotFoundError) as exc:
        repo.create_draft(
            _build_version("hero-9002", version_name="克隆首版"),
            source_mutation_id="mm-ghost",
        )
    assert exc.value.details == {"reason": "source_mutation_not_found"}
    # 同一来源 mutation 二次使用 → 稳定 ConflictError（ID/名称冲突探测先于来源占用
    # 判定，故用不同 id/名称隔离）。
    with pytest.raises(ConflictError) as exc:
        repo.create_draft(
            _build_version("hero-9003", version_name="克隆首版"),
            source_mutation_id="mut-create-1",
        )
    assert exc.value.details == {"reason": "source_mutation_already_used"}
    # 未写 mutation_intents（mutation_intents 行数不增）。
    assert _count(db_path, "mutation_intents") == 1
    assert _count(db_path, _MEDIA_TABLE) == 0
    assert _count(db_path, _VERSION_TABLE) == 1


def test_repo_reads_hero_ledger_sourced_versions_without_exposing_provenance(
    database, db_path,
) -> None:
    """独立 Hero mutation 来源行可严格读取为公开 HeroVersion；provenance 不进领域
    快照。零来源/双来源/错误 Hero mutation 来源行一律 fail-closed。"""
    repo = SQLiteHeroVersionRepository(database)
    # 合法 Hero 来源行（completed create_draft，同商品同版本）。
    mutation_id = _seed_hero_media_source(
        db_path, product_key="cal-0001", object_id="hero-ledger-1"
    )
    _insert_hero_with_source(db_path, mutation_id, hero_version_id="hero-ledger-1")
    fetched = repo.get("hero-ledger-1")
    assert fetched is not None
    assert fetched.hero_version_id == "hero-ledger-1"
    assert fetched.product_key == "cal-0001"
    assert fetched.version_name == "首版主图"
    assert fetched.status is HeroVersionStatus.DRAFT
    assert fetched.bindings == ()
    assert repo.list("cal-0001") == (fetched,)
    # 领域对象不存在 provenance 字段（只含冻结领域字段）。
    assert "source_mutation" not in fetched.__dataclass_fields__
    assert "provenance" not in fetched.__dataclass_fields__
    # 双来源/零来源行（绕过行级 CHECK 与 trigger 制造损坏态）→ 读取 fail-closed。
    _drop_table_triggers(db_path, _VERSION_TABLE)
    conn = _raw(db_path, ignore_checks=True)
    try:
        conn.execute(
            "INSERT INTO hero_versions (hero_version_id, product_key,"
            " version_name, name_key, source_mutation_id,"
            " source_hero_mutation_id, status, created_by, created_at,"
            " updated_at) VALUES (?, 'cal-0001', '双来源', '双来源',"
            " 'mut-apply-x', 'mm-x', 'draft', 'alice@example.com', ?, ?)",
            ("hero-bad-double", _FIXED_TS, _FIXED_TS),
        )
        conn.execute(
            "INSERT INTO hero_versions (hero_version_id, product_key,"
            " version_name, name_key, source_mutation_id,"
            " source_hero_mutation_id, status, created_by, created_at,"
            " updated_at) VALUES (?, 'cal-0001', '零来源', '零来源',"
            " NULL, NULL, 'draft', 'alice@example.com', ?, ?)",
            ("hero-bad-zero", _FIXED_TS, _FIXED_TS),
        )
    finally:
        conn.close()
    for bad_id in ("hero-bad-double", "hero-bad-zero"):
        with pytest.raises(ConfigurationError) as exc:
            repo.get(bad_id)
        assert exc.value.code is ErrorCode.CONFIGURATION
        assert exc.value.details == {"reason": "corrupt_stored_record"}
    with pytest.raises(ConfigurationError) as exc:
        repo.list("cal-0001")
    assert exc.value.details == {"reason": "corrupt_stored_record"}


def test_repo_rejects_wrong_hero_mutation_provenance_rows(db_path) -> None:
    """错误 Hero mutation 来源（跨商品/跨版本/错误 action）即使绕过了 INSERT
    trigger 落入存储，读侧复核仍 fail-closed。"""
    database = SQLiteDatabase(db_path)
    database.migrate()
    repo = SQLiteHeroVersionRepository(database)
    # 源台账行：错误 action（promote，非 create/clone）。
    _seed_hero_media_source(
        db_path, product_key="cal-0001", action="promote",
        idempotency_key="idem-bad-action",
    )
    # 绕过 INSERT 来源身份 trigger 制造损坏行（FK 保留）。
    _drop_table_triggers(db_path, _VERSION_TABLE)
    conn = _raw(db_path, foreign_keys=True)
    try:
        conn.execute(
            "INSERT INTO hero_versions (hero_version_id, product_key,"
            " version_name, name_key, source_mutation_id,"
            " source_hero_mutation_id, status, created_by, created_at,"
            " updated_at) VALUES (?, 'cal-0001', '坏来源', '坏来源', NULL,"
            " ?, 'draft', 'alice@example.com', ?, ?)",
            ("hero-bad-source", "mm-source-0001", _FIXED_TS, _FIXED_TS),
        )
        # 跨商品台账引用（台账行 product_key 是 cal-0002）。
        _seed_product_apply_mutation_direct(conn, "mut-apply-0001")
        _seed_hero_media_source_direct(
            conn, mutation_id="mm-other-product",
            product_key="cal-0002", object_id="hero-cross",
        )
        conn.execute(
            "INSERT INTO hero_versions (hero_version_id, product_key,"
            " version_name, name_key, source_mutation_id,"
            " source_hero_mutation_id, status, created_by, created_at,"
            " updated_at) VALUES (?, 'cal-0001', '跨商品', '跨商品', NULL,"
            " ?, 'draft', 'alice@example.com', ?, ?)",
            ("hero-cross", "mm-other-product", _FIXED_TS, _FIXED_TS),
        )
    finally:
        conn.close()
    for bad_id in ("hero-bad-source", "hero-cross"):
        with pytest.raises(ConfigurationError) as exc:
            repo.get(bad_id)
        assert exc.value.details == {"reason": "corrupt_stored_record"}


def _seed_product_apply_mutation_direct(conn: sqlite3.Connection,
                                        mutation_id: str) -> None:
    """测试内联种子：直接对已打开的 FK 连接写入 Product Apply mutation。"""
    conn.execute(
        "INSERT INTO mutation_journal (mutation_id, operation, status,"
        " idempotency_key, payload_ref, created_at, updated_at, completed_at,"
        " needs_review_reason) VALUES (?, 'product.apply', 'pending', NULL,"
        " NULL, ?, ?, NULL, NULL)",
        (mutation_id, _FIXED_TS, _FIXED_TS),
    )
    conn.execute(
        "INSERT INTO mutation_intents (mutation_id, operation, actor, source,"
        " capabilities_json, request_id, idempotency_key, triggered_by,"
        " product_key, revision_id, revision_number, parent_revision_id,"
        " product_sha256, media_manifest_sha256, change_reason,"
        " restored_from_revision_id) VALUES (?, 'product.apply', 'alice',"
        " 'web', '[\"read\"]', 'req-1', NULL, NULL, ?, 'rev-0001', 1, NULL,"
        " ?, ?, 'initial', NULL)",
        (mutation_id, "cal-0001", _HEX64, _HEX64_B),
    )


def _seed_hero_media_source_direct(conn: sqlite3.Connection,
                                    mutation_id: str, **overrides: object) -> None:
    """测试内联种子：直接对已打开的 FK 连接写入 media_mutations 台账行。"""
    row = _valid_media_row(
        mutation_id=mutation_id,
        object_id=overrides.pop("object_id", "hv-src-0001"),
        idempotency_key=f"idem-{mutation_id}",
        **overrides,
    )
    _insert(conn, _MEDIA_TABLE, row)
