"""S7-05A migration 17（``create-write-authorization``）SQLite schema 定向测试。

覆盖（真实 tmp_path SQLite + 显式迁移；确定性小规模断言，无 fuzz）：

- 注册表：migration 17 名称固定 ``create-write-authorization``，并保留在当前
  v24 注册表中；名称/语句数/checksum 冻结（checksum 由语句唯一决定）；历史
  migration 16 名称继续冻结（重建校验）。
- fresh 0→权威尾版：整批应用、幂等重跑、schema_version == 权威尾版、
  ``write_authorization`` 表结构（单行 id=1 CHECK、report_sha256 /
  bundle_manifest_sha256 64 位小写十六进制 CHECK、非空文本列）、integrity 与
  foreign_key_check。
- 单行语义：``id`` 只能 = 1（第二行拒绝）；同 id 内容 upsert（last-write-wins）
  不产生第二行；非法 hex / 空值由 DB CHECK 拒绝。
- v16→v17 单步升级：仅冻结注册表到 v16 建库后，新软件只追加应用 version 17；
  升级后 **write_authorization 无行**且 system_state 保持 maintenance_read_only
  默认（旧库升级绝不自动变可写；不存在活动授权）。
- 本文件只使用 tmp_path SQLite；不读取/写入任何正式 data root / workspace /
  state / secrets / 日志。
"""

from __future__ import annotations

import sqlite3

import pytest

from commerce_ops.application.contracts.errors import CommerceOpsError
from commerce_ops.application.system import SystemRuntimeMode, SystemRuntimeState
from commerce_ops.infrastructure.sqlite import SQLiteDatabase, get_migrations
from commerce_ops.infrastructure.sqlite import migrations as migrations_module
from commerce_ops.infrastructure.sqlite.migrations import SchemaMigration
from commerce_ops.infrastructure.system import (
    SQLiteSystemStateRepository,
    SQLiteWriteAuthorizationStore,
)

_V17_INDEX = 16  # 权威注册表索引 16 == migration version 17
_V17_NAME = "create-write-authorization"
_V17_STATEMENT_COUNT = 1

_TABLE = "write_authorization"
_COLUMNS = (
    "id",
    "report_sha256",
    "binding_json",
    "bundle_dir",
    "bundle_manifest_sha256",
    "authorized_by",
    "authorized_at",
    "reason",
)

_HEX64 = "1eb2c388e0c16bfaf65f9073e14ab237a24b35aece35a689fe90d7ad7a4269e8"
_TS = "2026-01-01T00:00:00.000000+00:00"


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "schema.db")


def _tables(path: str) -> set[str]:
    conn = sqlite3.connect(path, autocommit=True)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name <> 'schema_migrations'"
        ).fetchall()
        return {str(row[0]) for row in rows}
    finally:
        conn.close()


def _table_columns(path: str, table: str) -> list[tuple[str, str, int, str]]:
    conn = sqlite3.connect(path, autocommit=True)
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return [(str(row[1]), str(row[2]), int(row[3]), str(row[5])) for row in rows]
    finally:
        conn.close()


def _ledger(path: str) -> list[tuple[int, str]]:
    conn = sqlite3.connect(path, autocommit=True)
    try:
        return [
            (int(row[0]), str(row[1]))
            for row in conn.execute(
                "SELECT version, name FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
    finally:
        conn.close()


def _row(path: str) -> sqlite3.Row | None:
    conn = sqlite3.connect(path, autocommit=True)
    try:
        return conn.execute("SELECT * FROM write_authorization WHERE id = 1").fetchone()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 注册表冻结
# ---------------------------------------------------------------------------


def test_registry_preserves_version_17_write_authorization() -> None:
    registered = get_migrations()
    assert registered[22].version == 23
    assert registered[22].name == "create-size-grid-management-state"
    assert registered[23].version == 24
    assert registered[23].name == "create-intake-deferred-reviews"
    assert registered[19].version == 20
    assert registered[19].name == "create-catalog-taxonomy-classifications"
    assert registered[18].version == 19
    assert registered[18].name == "enable-aborted-product-apply-mutations"
    assert registered[20].version == 21
    assert registered[20].name == "create-machine-identity-credentials"
    assert registered[17].version == 18
    assert registered[17].name == "create-product-structure-intents"
    assert registered[_V17_INDEX].version == 17
    assert registered[_V17_INDEX].name == _V17_NAME
    assert [m.version for m in registered] == list(range(1, len(registered) + 1))
    assert len(registered[_V17_INDEX].statements) == _V17_STATEMENT_COUNT
    # 历史迁移（index 15 == version 16）名称/内容不被改写（重建校验）。
    assert registered[15].version == 16
    assert registered[15].name == "create-channel-media-uploads"
    rebuilt = tuple(
        SchemaMigration(version=m.version, name=m.name, statements=m.statements)
        for m in registered
    )
    assert [r.checksum for r in rebuilt] == [m.checksum for m in registered]


def test_migration_17_statement_creates_single_row_authorization_table() -> None:
    text = "\n".join(get_migrations()[16].statements)
    assert "CREATE TABLE write_authorization" in text
    assert "id" in text and "CHECK (id = 1)" in text
    assert "report_sha256" in text and "length(report_sha256) = 64" in text
    assert "bundle_manifest_sha256" in text
    assert "authorized_by" in text and "authorized_at" in text and "reason" in text


# ---------------------------------------------------------------------------
# fresh 0→权威尾版（v24；v23 size-grid 迁移仍保留在尾版之前）
# ---------------------------------------------------------------------------


def test_fresh_migrate_applies_through_authoritative_tail_and_is_idempotent(db_path) -> None:
    expected = tuple(migration.version for migration in get_migrations())
    database = SQLiteDatabase(db_path)
    assert database.schema_version() == 0
    assert database.migrate() == expected
    assert database.schema_version() == expected[-1]
    assert _TABLE in _tables(db_path)
    assert database.migrate() == ()
    assert database.integrity_check()[0].detail == "ok"
    assert database.foreign_key_check() == ()


def test_authorization_table_columns_and_checks(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    columns = _table_columns(db_path, _TABLE)
    assert [name for name, *_ in columns] == list(_COLUMNS)
    type_map = {name: kind for name, kind, *_ in columns}
    assert type_map["id"] == "INTEGER"
    for name in _COLUMNS[1:]:
        assert type_map[name] == "TEXT", name
    notnull = {name for name, _, flag, _ in columns if flag}
    assert set(_COLUMNS) <= notnull  # 全部 NOT NULL
    ddl = next(
        row[4]
        for row in sqlite3.connect(db_path, autocommit=True)
        .execute("SELECT * FROM sqlite_master WHERE type='table' AND name='write_authorization'")
        .fetchall()
    )
    assert "CHECK (id = 1)" in ddl
    assert "length(report_sha256) = 64" in ddl
    assert "report_sha256 NOT GLOB '*[^0-9a-f]*'" in ddl
    assert "length(bundle_manifest_sha256) = 64" in ddl
    assert "bundle_manifest_sha256 NOT GLOB '*[^0-9a-f]*'" in ddl
    assert "binding_json <> ''" in ddl
    assert "authorized_by <> ''" in ddl
    assert "reason <> ''" in ddl


def test_single_row_constraints_and_upsert(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        base = (
            1,
            _HEX64,
            '{"source_commit":"%s"}' % ("0" * 40),
            "/evidence/bundle",
            _HEX64,
            "admin-1",
            _TS,
            "all gates passed",
        )
        conn.execute(
            "INSERT INTO write_authorization (id, report_sha256, binding_json, bundle_dir,"
            " bundle_manifest_sha256, authorized_by, authorized_at, reason)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            base,
        )
        # 第二行（id=2 / 或重复 id=1）都被主键/CHECK 拒绝 → 单一活动授权结构保证。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO write_authorization (id, report_sha256, binding_json, bundle_dir,"
                " bundle_manifest_sha256, authorized_by, authorized_at, reason)"
                " VALUES (2, ?, '{}', '/x', ?, 'a', ?, 'r')",
                (_HEX64, _HEX64, _TS),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO write_authorization (id, report_sha256, binding_json, bundle_dir,"
                " bundle_manifest_sha256, authorized_by, authorized_at, reason)"
                " VALUES (1, ?, '{}', '/x', ?, 'a', ?, 'r')",
                (_HEX64, _HEX64, _TS),
            )
        # 同 id 内容 upsert：不产生第二行，last-write-wins。
        conn.execute(
            "INSERT INTO write_authorization (id, report_sha256, binding_json, bundle_dir,"
            " bundle_manifest_sha256, authorized_by, authorized_at, reason)"
            " VALUES (1, ?, ?, '/new', ?, 'admin-2', ?, 're-authorized')"
            " ON CONFLICT(id) DO UPDATE SET report_sha256 = excluded.report_sha256,"
            " binding_json = excluded.binding_json, bundle_dir = excluded.bundle_dir,"
            " bundle_manifest_sha256 = excluded.bundle_manifest_sha256,"
            " authorized_by = excluded.authorized_by, authorized_at = excluded.authorized_at,"
            " reason = excluded.reason",
            ("b" * 64, "{}", _HEX64, _TS),
        )
        assert sqlite3.connect(db_path).execute("SELECT count(*) FROM write_authorization").fetchone()[0] == 1
        # 非法 hex / 空 token 被 DB CHECK 拒绝。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO write_authorization (id, report_sha256, binding_json, bundle_dir,"
                " bundle_manifest_sha256, authorized_by, authorized_at, reason)"
                " VALUES (1, 'not-hex', '{}', '/x', ?, 'a', ?, 'r')",
                (_HEX64, _TS),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO write_authorization (id, report_sha256, binding_json, bundle_dir,"
                " bundle_manifest_sha256, authorized_by, authorized_at, reason)"
                " VALUES (1, ?, '{}', '', ?, 'a', ?, 'r')",
                (_HEX64, _HEX64, _TS),
            )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# v16 旧库 → v17 单步升级：无授权行、绝不自动可写
# ---------------------------------------------------------------------------


def test_v16_era_ledger_upgrades_to_v17_only_and_stays_read_only(db_path, monkeypatch) -> None:
    """v16 旧台账升级只追加应用 version 17；升级后无授权行、system_state 仍只读。"""
    real = get_migrations()[:17]  # 独立保留历史 v16 -> v17 的单步升级门禁。
    assert real[-1].version == 17
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:-1])
    db = SQLiteDatabase(db_path)
    assert db.migrate() == tuple(range(1, 17))
    assert db.schema_version() == 16
    assert _TABLE not in _tables(db_path)
    # 旧库写入一条 maintenance 历史状态（模拟曾显式进入维护）。
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        conn.execute(
            "INSERT INTO system_state (id, mode, updated_at, updated_by, reason)"
            " VALUES (1, 'maintenance_read_only', ?, 'admin-0', 'maintenance window')",
            (_TS,),
        )
    finally:
        conn.close()
    # 新软件（v17 时代）只认到完整注册表：恢复权威 registry 后再迁移 → v16 → v17 单步。
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real)
    reopened = SQLiteDatabase(db_path)
    assert reopened.migrate() == (17,)
    assert reopened.schema_version() == 17
    assert _TABLE in _tables(db_path)
    assert _row(db_path) is None  # 无活动授权行
    state = SQLiteSystemStateRepository(reopened).get()
    assert state.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert state.reason == "maintenance window"
    # 升级幂等：再跑一次无动作。
    assert reopened.migrate() == ()
    # 全量 ledger 连续 1..17。
    assert [version for version, _ in _ledger(db_path)] == list(range(1, 18))


def test_store_reads_empty_after_fresh_migration(db_path) -> None:
    """fresh 迁移后 store.get_active() == None（不存在活动授权 → 只读）。"""
    database = SQLiteDatabase(db_path)
    database.migrate()
    store = SQLiteWriteAuthorizationStore(database)
    assert store.get_active() is None
    assert SQLiteSystemStateRepository(database).get() == SystemRuntimeState.default()


def test_unknown_schema_version_still_fails_closed(db_path, monkeypatch) -> None:
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:-1])
    database = SQLiteDatabase(db_path)
    database.migrate()
    # 新软件注册表不含某个已应用版本（模拟未来回退）：fail-closed。
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        conn.execute("INSERT INTO schema_migrations (version, name, checksum, applied_at) VALUES (99, 'future', 'x', ?)", (_TS,))
    finally:
        conn.close()
    database = SQLiteDatabase(db_path)
    with pytest.raises(CommerceOpsError):
        database.migrate()
