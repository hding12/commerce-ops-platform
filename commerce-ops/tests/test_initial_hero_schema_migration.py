"""SQLite migration 8（S3-03D）初始主图 Hero schema 测试。

覆盖：注册表尾部连续追加 ``create-initial-hero-versions``（versions 1–7 的名称/
SQL/checksum 一律不改写）、三张新表的结构（``product_initial_hero_intents`` /
``hero_versions`` / ``hero_version_bindings``：列/主键/外键/唯一约束）、immutable
与状态 trigger（intent 不可改写或删除；版本基础身份与创建审计不可改写；版本只能
以 DRAFT 创建并沿 DRAFT→READY→ARCHIVED 单向推进；READY/ARCHIVED 后名称与绑定
不可再改）、数据库层 CHECK（sha256 小写 64 位、非空 token、状态三值、sort_order、
时间线）、初始 Apply 的单事务 DRAFT+绑定→READY 流程、version 7→8 升级、version 8
重跑幂等、version 8 故障整批回滚与 checksum 漂移。

本文件只做小规模确定性 schema 测试；不实现 Repository/UoW/Intake 编排或 Stage 4
API；只使用 tmp_path SQLite，不读取或写入任何正式 data root / workspace / state /
secrets / 日志 / 媒体。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.infrastructure.sqlite import SQLiteDatabase, get_migrations
from commerce_ops.infrastructure.sqlite import migrations as migrations_module

_FIXED_TS = "2026-01-01T00:00:00.000000+00:00"
_LATER_TS = "2026-01-01T00:00:01.000000+00:00"
_HEX64 = "a" * 64
_HEX64_B = "b" * 64

_V8_NAME = "create-initial-hero-versions"

_INTENT_TABLE = "product_initial_hero_intents"
_VERSION_TABLE = "hero_versions"
_BINDING_TABLE = "hero_version_bindings"

_INTENT_COLUMNS = ("mutation_id", "hero_intent_json")
_VERSION_COLUMNS = (
    "hero_version_id",
    "product_key",
    "version_name",
    "name_key",
    "source_mutation_id",
    "status",
    "created_by",
    "created_at",
    "updated_at",
)
_BINDING_COLUMNS = (
    "hero_version_id",
    "variant_id",
    "sort_order",
    "media_sha256",
    "created_at",
)

# 全部 1–8 迁移名称（冻结断言）。
_ALL_NAMES = (
    "create-mutation-journal-and-product-revisions",
    "create-audit-and-system-state",
    "create-mutation-intents",
    "create-sku-registry",
    "create-product-apply-intents",
    "create-product-v1-migration-evidence",
    "create-intake-sessions",
    _V8_NAME,
)

# migration 8 追加的全部 trigger（表级不变式）。
_V8_TRIGGERS = frozenset(
    {
        "product_initial_hero_intents_no_update",
        "product_initial_hero_intents_no_delete",
        "hero_versions_no_rewrite",
        "hero_versions_draft_only_insert",
        "hero_versions_status_transition",
        "hero_versions_non_draft_frozen",
        "hero_versions_terminal_no_delete",
        "hero_version_bindings_draft_parent_insert",
        "hero_version_bindings_no_update",
        "hero_version_bindings_draft_parent_delete",
    }
)

_MISSING = object()


@pytest.fixture

def db_path(tmp_path):
    return str(tmp_path / "hero-schema.db")


@pytest.fixture(autouse=True)
def _era8_migrations(monkeypatch):
    """历史 migration 8 测试：显式把注册表截取到 version 8 尾部（本文件所有测试
    都验证 migration 8 时代的契约），测试结束自动恢复当前软件注册表；不依赖当前
    尾版本，也不把历史断言改成期望当前尾部。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:8])


def _raw(path: str, *, foreign_keys: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(path, autocommit=True)
    conn.row_factory = sqlite3.Row
    if foreign_keys:
        conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _tables(path: str) -> set[str]:
    conn = _raw(path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {str(row[0]) for row in rows}
    finally:
        conn.close()


def _triggers(path: str) -> set[str]:
    conn = _raw(path)
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall()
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


def _table_columns(path: str, table: str) -> list[tuple[str, str, bool, int]]:
    conn = _raw(path)
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return [(str(r[1]), str(r[2]), bool(r[3]), int(r[5])) for r in rows]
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


def _row_count(path: str, table: str) -> int:
    conn = _raw(path)
    try:
        row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0])


def _insert(conn: sqlite3.Connection, table: str, row: dict[str, object]) -> None:
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
        tuple(row.values()),
    )


def _seed_mutation(conn: sqlite3.Connection, mutation_id: str = "mut-0001") -> None:
    """预置 mutation_journal + mutation_intents（hero intent FK 测试用）。"""
    conn.execute(
        "INSERT INTO mutation_journal (mutation_id, operation, status, idempotency_key,"
        " payload_ref, created_at, updated_at, completed_at, needs_review_reason)"
        " VALUES (?, 'product.apply', 'pending', NULL, 'stage-0001', ?, ?, NULL, NULL)",
        (mutation_id, _FIXED_TS, _FIXED_TS),
    )
    conn.execute(
        "INSERT INTO mutation_intents (mutation_id, operation, actor, source,"
        " capabilities_json, request_id, idempotency_key, triggered_by, product_key,"
        " revision_id, revision_number, parent_revision_id, product_sha256,"
        " media_manifest_sha256, change_reason, restored_from_revision_id)"
        " VALUES (?, 'product.apply', 'alice', 'web', '[\"read\",\"product.write\"]',"
        " 'req-1', NULL, NULL, 'cal-0001', 'rev-0001', 1, NULL, ?, ?, NULL, NULL)",
        (mutation_id, _HEX64, _HEX64_B),
    )


def _canonical_intent_doc(**overrides: object) -> str:
    """合法（非空、无控制字符、顶层 object）hero intent JSON 文本。"""
    doc: dict[str, object] = {
        "hero_version_id": "hv-0001",
        "product_key": "cal-0001",
        "version_name": "首版主图",
        "bindings": [{"variant_id": "var-0001", "sha256": _HEX64}],
    }
    doc.update(overrides)
    return json.dumps(doc, ensure_ascii=False)


def _valid_intent_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "mutation_id": "mut-0001",
        "hero_intent_json": _canonical_intent_doc(),
    }
    row.update(overrides)
    return row


def _valid_version_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "hero_version_id": "hv-0001",
        "product_key": "cal-0001",
        "version_name": "首版主图",
        "name_key": "首版主图".casefold(),
        # 来源 Product Apply mutation：FK mutation_intents + 全局 UNIQUE（一个
        # Apply mutation 最多产生一个正式 Hero Version）。
        "source_mutation_id": "mut-0001",
        "status": "draft",
        "created_by": "alice@example.com",
        "created_at": _FIXED_TS,
        "updated_at": _FIXED_TS,
    }
    row.update(overrides)
    return row


def _valid_binding_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "hero_version_id": "hv-0001",
        "variant_id": "var-0001",
        "sort_order": 0,
        "media_sha256": _HEX64,
        "created_at": _FIXED_TS,
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------- 注册表历史冻结


def test_migration_8_registry_prefix_through_8_is_contiguous_and_frozen() -> None:
    """历史版本 1–8 连续且冻结（本文件只断言历史前缀；当前尾部由
    ``test_sqlite_database`` 负责）。"""
    registered = get_migrations()
    assert len(registered) >= 8
    prefix = registered[:8]
    assert [migration.version for migration in prefix] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert [migration.name for migration in prefix] == list(_ALL_NAMES)
    assert len({migration.name for migration in prefix}) == 8
    # 已发布 migration 1–7 不被改写：注册表对象与语句都不变（checksum 由语句唯一
    # 决定）；migration 8 名称/语句同样冻结。
    assert prefix[6].version == 7
    assert prefix[6].name == "create-intake-sessions"
    assert prefix[7].version == 8
    assert prefix[7].name == _V8_NAME
    rebuilt = tuple(
        type(m)(version=m.version, name=m.name, statements=m.statements)
        for m in prefix
    )
    assert [r.checksum for r in rebuilt] == [m.checksum for m in prefix]


# ---------------------------------------------------------------- 迁移与结构


def test_fresh_migrate_applies_through_v8_and_is_idempotent(db_path,
                                                            monkeypatch) -> None:
    """旧软件（只认识 version 1–8）在空库上迁移到 version 8：整批应用且幂等。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:8])
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2, 3, 4, 5, 6, 7, 8)
    assert db.schema_version() == 8
    tables = _tables(db_path)
    assert {_INTENT_TABLE, _VERSION_TABLE, _BINDING_TABLE} <= tables
    assert db.migrate() == ()  # 幂等：重复执行不重复写
    ledger = _ledger(db_path)
    assert [row[0] for row in ledger] == [1, 2, 3, 4, 5, 6, 7, 8]
    era = get_migrations()  # 截取后的 era 注册表（monkeypatch 生效期间）。
    # 已发布 v1–v7 断言不改写；v8 登记与注册表一致。
    for index in range(7):
        assert ledger[index][1] == era[index].name
        assert ledger[index][2] == era[index].checksum
    assert ledger[7][1] == era[7].name
    assert ledger[7][2] == era[7].checksum
    assert len(_ledger(db_path)) == 8


def test_hero_table_column_shapes_pks_and_fks(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    intents = _table_columns(db_path, _INTENT_TABLE)
    versions = _table_columns(db_path, _VERSION_TABLE)
    bindings = _table_columns(db_path, _BINDING_TABLE)
    assert [column[0] for column in intents] == list(_INTENT_COLUMNS)
    assert [column[0] for column in versions] == list(_VERSION_COLUMNS)
    assert [column[0] for column in bindings] == list(_BINDING_COLUMNS)
    # 类型：除 sort_order 为 INTEGER 外全部 TEXT。
    assert all(column[1] == "TEXT" for column in intents)
    assert all(column[1] == "TEXT" for column in versions)
    assert [column[1] for column in bindings] == ["TEXT", "TEXT", "INTEGER", "TEXT", "TEXT"]
    # 全部列 NOT NULL。
    for table, columns in (
        (_INTENT_TABLE, intents),
        (_VERSION_TABLE, versions),
        (_BINDING_TABLE, bindings),
    ):
        assert all(column[2] for column in columns), table
    # 主键：intent/version 单列主键；binding 复合主键 (hero_version_id, variant_id)。
    assert [column[3] for column in intents] == [1, 0]
    assert [column[3] for column in versions] == [1, 0, 0, 0, 0, 0, 0, 0, 0]
    assert [column[3] for column in bindings] == [1, 2, 0, 0, 0]
    # 唯一约束：version 的 (product_key, name_key) 与全局 source_mutation_id
    # （一个 Product Apply mutation 最多产生一个正式 Hero Version）。
    assert _index_column_sets(db_path, _VERSION_TABLE) == {
        ("hero_version_id",),
        ("product_key", "name_key"),
        ("source_mutation_id",),
    }
    assert _index_column_sets(db_path, _BINDING_TABLE) == {("hero_version_id", "variant_id")}
    assert _index_column_sets(db_path, _INTENT_TABLE) == {("mutation_id",)}
    # 外键：intent.mutation_id -> mutation_intents；binding.hero_version_id ->
    # hero_versions（无级联）；version.source_mutation_id -> mutation_intents。
    conn = _raw(db_path)
    try:
        version_fks = conn.execute(f"PRAGMA foreign_key_list({_VERSION_TABLE})").fetchall()
        intent_fks = conn.execute(f"PRAGMA foreign_key_list({_INTENT_TABLE})").fetchall()
        binding_fks = conn.execute(f"PRAGMA foreign_key_list({_BINDING_TABLE})").fetchall()
    finally:
        conn.close()
    assert len(intent_fks) == 1
    assert str(intent_fks[0][2]) == "mutation_intents"
    assert str(intent_fks[0][3]) == "mutation_id"
    assert str(intent_fks[0][4]) == "mutation_id"
    assert str(intent_fks[0][5]).upper() == "NO ACTION"
    assert str(intent_fks[0][6]).upper() == "NO ACTION"
    assert len(binding_fks) == 1
    assert str(binding_fks[0][2]) == _VERSION_TABLE
    assert str(binding_fks[0][3]) == "hero_version_id"
    assert str(binding_fks[0][4]) == "hero_version_id"
    assert str(binding_fks[0][5]).upper() == "NO ACTION"
    assert str(binding_fks[0][6]).upper() == "NO ACTION"
    assert len(version_fks) == 1
    assert str(version_fks[0][2]) == "mutation_intents"
    assert str(version_fks[0][3]) == "source_mutation_id"
    assert str(version_fks[0][4]) == "mutation_id"
    assert str(version_fks[0][5]).upper() == "NO ACTION"
    assert str(version_fks[0][6]).upper() == "NO ACTION"


def test_migration_8_triggers_are_registered(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    assert _V8_TRIGGERS <= _triggers(db_path)


# ---------------------------------------------------------------- 初始 Apply 单事务流程


def test_initial_apply_can_create_draft_bind_then_ready_in_one_transaction(
    db_path,
) -> None:
    """初始 Apply 同一事务：pending hero intent + DRAFT 版本 + 绑定 → READY。"""
    db = SQLiteDatabase(db_path)
    db.migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        with db.transaction(conn):
            _seed_mutation(conn)
            _insert(conn, _INTENT_TABLE, _valid_intent_row())
            _insert(
                conn,
                _VERSION_TABLE,
                _valid_version_row(
                    version_name="Hero_principal",
                    name_key="hero_principal".casefold(),
                ),
            )
            _insert(conn, _BINDING_TABLE, _valid_binding_row())
            _insert(
                conn,
                _BINDING_TABLE,
                _valid_binding_row(
                    variant_id="var-0002",
                    media_sha256=_HEX64_B,
                ),
            )
            # 初始版本在同一 finalize 事务内先绑定完整再提交为 READY。
            conn.execute(
                "UPDATE hero_versions SET status = 'ready', updated_at = ?"
                " WHERE hero_version_id = 'hv-0001'",
                (_LATER_TS,),
            )
    finally:
        conn.close()
    # READY 版本 + 每条活动 Variant 恰好一条绑定（sort_order 固定 0）；
    # 版本可审计关联到来源 Apply mutation（source_mutation_id）。
    assert _row_count(db_path, _VERSION_TABLE) == 1
    assert _row_count(db_path, _BINDING_TABLE) == 2
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT status, updated_at, source_mutation_id FROM hero_versions"
            " WHERE hero_version_id = 'hv-0001'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row["status"] == "ready"
    assert row["updated_at"] == _LATER_TS
    assert row["source_mutation_id"] == "mut-0001"


def test_valid_rows_round_trip_and_intent_read_back(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    doc = _canonical_intent_doc()
    conn = _raw(db_path, foreign_keys=True)
    try:
        _seed_mutation(conn)
        _insert(conn, _INTENT_TABLE, _valid_intent_row())
        _insert(conn, _VERSION_TABLE, _valid_version_row())
        _insert(conn, _BINDING_TABLE, _valid_binding_row())
    finally:
        conn.close()
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT hero_intent_json FROM product_initial_hero_intents"
            " WHERE mutation_id = 'mut-0001'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert json.loads(str(row["hero_intent_json"]))["hero_version_id"] == "hv-0001"
    assert _row_count(db_path, _INTENT_TABLE) == 1
    assert _row_count(db_path, _VERSION_TABLE) == 1
    assert _row_count(db_path, _BINDING_TABLE) == 1


# ---------------------------------------------------------------- 状态机与不可变性


@pytest.mark.parametrize(
    ("case_id", "old_status", "new_status"),
    [
        ("draft_to_archived", "draft", "archived"),
        ("ready_to_draft", "ready", "draft"),
        ("archived_to_ready", "archived", "ready"),
        ("archived_to_draft", "archived", "draft"),
        ("ready_to_draft_via_noop_timestamp", "ready", "ready"),
    ],
)
def test_hero_versions_reject_illegal_status_changes(
    db_path, case_id: str, old_status: str, new_status: str
) -> None:
    del case_id
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        # 经合法路径把版本推进到 old_status。
        _seed_mutation(conn)
        _insert(conn, _VERSION_TABLE, _valid_version_row())
        if old_status in ("ready", "archived"):
            conn.execute(
                "UPDATE hero_versions SET status = 'ready', updated_at = ?"
                " WHERE hero_version_id = 'hv-0001'",
                (_LATER_TS,),
            )
        if old_status == "archived":
            conn.execute(
                "UPDATE hero_versions SET status = 'archived', updated_at = ?"
                " WHERE hero_version_id = 'hv-0001'",
                ("2026-01-01T00:00:02.000000+00:00",),
            )
        # 非法/终态迁移一律拒绝（含 ready 行无意义的时间戳改写）。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE hero_versions SET status = ?, updated_at = ?"
                " WHERE hero_version_id = 'hv-0001'",
                (new_status, "2026-01-01T00:00:03.000000+00:00"),
            )
    finally:
        conn.close()
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT status FROM hero_versions WHERE hero_version_id = 'hv-0001'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row["status"] == old_status


def test_hero_versions_must_be_inserted_as_draft(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        for status in ("ready", "archived"):
            with pytest.raises(sqlite3.IntegrityError):
                _insert(
                    conn,
                    _VERSION_TABLE,
                    _valid_version_row(
                        hero_version_id=f"hv-{status}",
                        status=status,
                    ),
                )
    finally:
        conn.close()
    assert _row_count(db_path, _VERSION_TABLE) == 0


def test_version_identity_and_creation_audit_are_immutable(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        _insert(conn, _VERSION_TABLE, _valid_version_row())
        # 基础身份、来源 mutation 与创建审计：任何改写一律 ABORT（即使状态仍是
        # draft；source_mutation_id 属不可改写身份，纳入 no_rewrite）。
        for column, value in (
            ("hero_version_id", "hv-0002"),
            ("product_key", "cal-0002"),
            ("source_mutation_id", "mut-0002"),
            ("created_by", "mallory@example.com"),
            ("created_at", "2030-01-01T00:00:00.000000+00:00"),
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    f"UPDATE hero_versions SET {column} = ?"
                    " WHERE hero_version_id = 'hv-0001'",
                    (value,),
                )
    finally:
        conn.close()
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT hero_version_id, product_key, source_mutation_id, created_by,"
            " created_at FROM hero_versions"
        ).fetchone()
    finally:
        conn.close()
    assert tuple(row) == (
        "hv-0001",
        "cal-0001",
        "mut-0001",
        "alice@example.com",
        _FIXED_TS,
    )
    assert _row_count(db_path, _VERSION_TABLE) == 1


def test_draft_version_can_be_renamed_but_ready_version_cannot(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        _seed_mutation(conn)
        _insert(conn, _VERSION_TABLE, _valid_version_row())
        # DRAFT：改名（换 name_key）允许。
        conn.execute(
            "UPDATE hero_versions SET version_name = 'Segunda', name_key = 'segunda',"
            " updated_at = ? WHERE hero_version_id = 'hv-0001'",
            (_LATER_TS,),
        )
        conn.execute(
            "UPDATE hero_versions SET status = 'ready', updated_at = ?"
            " WHERE hero_version_id = 'hv-0001'",
            ("2026-01-01T00:00:02.000000+00:00",),
        )
        # READY：名称/name_key 不可再改（READY 后不可改名，改动 = 克隆新版本）。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE hero_versions SET version_name = 'Tercera', name_key = 'tercera'"
                " WHERE hero_version_id = 'hv-0001'"
            )
    finally:
        conn.close()
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT version_name, name_key, status FROM hero_versions"
            " WHERE hero_version_id = 'hv-0001'"
        ).fetchone()
    finally:
        conn.close()
    assert tuple(row) == ("Segunda", "segunda", "ready")


def test_ready_version_bindings_are_immutable(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        _seed_mutation(conn)
        _insert(conn, _VERSION_TABLE, _valid_version_row())
        _insert(conn, _BINDING_TABLE, _valid_binding_row())
        conn.execute(
            "UPDATE hero_versions SET status = 'ready', updated_at = ?"
            " WHERE hero_version_id = 'hv-0001'",
            (_LATER_TS,),
        )
        # READY 后绑定不可变：新增/删除/改写一律拒绝。
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _BINDING_TABLE, _valid_binding_row(variant_id="var-0002"))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM hero_version_bindings WHERE hero_version_id = 'hv-0001'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE hero_version_bindings SET media_sha256 = ?"
                " WHERE hero_version_id = 'hv-0001'",
                (_HEX64_B,),
            )
    finally:
        conn.close()
    assert _row_count(db_path, _BINDING_TABLE) == 1
    # READY 版本行本身不可删除。
    conn = _raw(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM hero_versions WHERE hero_version_id = 'hv-0001'")
    finally:
        conn.close()
    assert _row_count(db_path, _VERSION_TABLE) == 1


def test_archived_version_is_fully_immutable(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        _insert(conn, _VERSION_TABLE, _valid_version_row())
        conn.execute(
            "UPDATE hero_versions SET status = 'ready', updated_at = ?"
            " WHERE hero_version_id = 'hv-0001'",
            (_LATER_TS,),
        )
        conn.execute(
            "UPDATE hero_versions SET status = 'archived', updated_at = ?"
            " WHERE hero_version_id = 'hv-0001'",
            ("2026-01-01T00:00:02.000000+00:00",),
        )
        # 归档后任何 UPDATE/DELETE 都拒绝（整理状态；被计划引用时不可删除）。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE hero_versions SET updated_at = '2026-01-01T00:00:03.000000+00:00'"
                " WHERE hero_version_id = 'hv-0001'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM hero_versions WHERE hero_version_id = 'hv-0001'")
    finally:
        conn.close()
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT status FROM hero_versions WHERE hero_version_id = 'hv-0001'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row["status"] == "archived"


# ---------------------------------------------------------------- 数据库层 CHECK


@pytest.mark.parametrize(
    ("case_id", "overrides"),
    [
        ("empty_hero_version_id", {"hero_version_id": ""}),
        ("space_hero_version_id", {"hero_version_id": "hv-0001 "}),
        ("control_hero_version_id", {"hero_version_id": "hv\u00010001"}),
        ("empty_product_key", {"product_key": ""}),
        ("control_product_key", {"product_key": "cal\u00010001"}),
        ("empty_version_name", {"version_name": ""}),
        ("space_version_name", {"version_name": "Hero principal"}),
        ("control_version_name", {"version_name": "Hero\u0001"}),
        ("empty_name_key", {"name_key": ""}),
        ("space_name_key", {"name_key": "hero principal"}),
        ("empty_source_mutation_id", {"source_mutation_id": ""}),
        ("space_source_mutation_id", {"source_mutation_id": "mut-0001 "}),
        ("control_source_mutation_id", {"source_mutation_id": "mut\u00010001"}),
        ("null_source_mutation_id", {"source_mutation_id": None}),
        ("empty_created_by", {"created_by": ""}),
        ("invalid_status", {"status": "published"}),
        ("null_created_at", {"created_at": None}),
        ("null_updated_at", {"updated_at": None}),
        ("updated_before_created", {"updated_at": "2025-12-31T23:59:59.000000+00:00"}),
    ],
)
def test_hero_versions_rejects_illegal_rows(
    db_path, case_id: str, overrides: dict[str, object]
) -> None:
    del case_id  # 仅用于参数化可读 id
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _VERSION_TABLE, _valid_version_row(**overrides))
    finally:
        conn.close()
    assert _row_count(db_path, _VERSION_TABLE) == 0


def test_version_pk_and_name_key_uniqueness(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        _insert(conn, _VERSION_TABLE, _valid_version_row())
        # 全局 hero_version_id 主键重复拒绝（换用未占用的 source 隔离约束）。
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _VERSION_TABLE,
                _valid_version_row(
                    product_key="cal-0002",
                    name_key="otro",
                    source_mutation_id="mut-0004",
                ),
            )
        # 同 product 内 (product_key, name_key) 唯一（不区分大小写由 name_key 表达）。
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _VERSION_TABLE,
                _valid_version_row(
                    hero_version_id="hv-0002",
                    version_name="首版主图",
                    name_key="首版主图".casefold(),
                    source_mutation_id="mut-0002",
                ),
            )
        # 不同 product 允许同名（名称唯一性限定在单 Product 内）。
        _insert(
            conn,
            _VERSION_TABLE,
            _valid_version_row(
                hero_version_id="hv-0003",
                product_key="cal-0002",
                version_name="首版主图",
                name_key="首版主图".casefold(),
                source_mutation_id="mut-0003",
            ),
        )
    finally:
        conn.close()
    assert _row_count(db_path, _VERSION_TABLE) == 2


# ---------------------------------------------------------------- source_mutation_id


def test_version_source_mutation_fk_requires_existing_mutation(db_path) -> None:
    """正例/反例：source_mutation_id 必须引用一条已存在的 mutation_intents。"""
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        # 反例：孤儿版本（无对应 Product Apply mutation intent）→ FK 拒绝。
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _VERSION_TABLE, _valid_version_row())
        # 正例：来源 mutation 已建档后版本可创建。
        _seed_mutation(conn)
        _insert(conn, _VERSION_TABLE, _valid_version_row())
    finally:
        conn.close()
    assert _row_count(db_path, _VERSION_TABLE) == 1


def test_version_source_mutation_unique_limits_one_version_per_apply(db_path) -> None:
    """UNIQUE(source_mutation_id)：一个 Product Apply mutation 最多产生一个正式
    Hero Version（可审计/恢复关联不允许同一 mutation 派生两个版本）。"""
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        _seed_mutation(conn)
        _insert(conn, _VERSION_TABLE, _valid_version_row())
        # 反例：同一 source mutation 的第二个版本（不同 id/名称/product）→ UNIQUE 拒绝。
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _VERSION_TABLE,
                _valid_version_row(
                    hero_version_id="hv-0002",
                    product_key="cal-0002",
                    version_name="Segundo",
                    name_key="segundo",
                ),
            )
        # 正例：不同 Apply mutation 可各自产生版本。
        _seed_mutation(conn, mutation_id="mut-0002")
        _insert(
            conn,
            _VERSION_TABLE,
            _valid_version_row(
                hero_version_id="hv-0003",
                product_key="cal-0002",
                version_name="Segundo",
                name_key="segundo",
                source_mutation_id="mut-0002",
            ),
        )
    finally:
        conn.close()
    assert _row_count(db_path, _VERSION_TABLE) == 2
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT hero_version_id, source_mutation_id FROM hero_versions"
            " WHERE hero_version_id = 'hv-0003'"
        ).fetchone()
    finally:
        conn.close()
    assert tuple(row) == ("hv-0003", "mut-0002")


@pytest.mark.parametrize(
    ("case_id", "overrides"),
    [
        ("empty_hero_version_id", {"hero_version_id": ""}),
        ("control_hero_version_id", {"hero_version_id": "hv\u00010001"}),
        ("empty_variant_id", {"variant_id": ""}),
        ("space_variant_id", {"variant_id": "var-0001 "}),
        ("negative_sort_order", {"sort_order": -1}),
        ("float_sort_order", {"sort_order": 0.5}),
        ("text_sort_order", {"sort_order": "zero"}),
        ("short_media_sha256", {"media_sha256": "a" * 63}),
        ("long_media_sha256", {"media_sha256": "a" * 65}),
        ("uppercase_media_sha256", {"media_sha256": "A" + "a" * 63}),
        ("nonhex_media_sha256", {"media_sha256": "z" + "a" * 63}),
        ("null_created_at", {"created_at": None}),
    ],
)
def test_hero_version_bindings_rejects_illegal_rows(
    db_path, case_id: str, overrides: dict[str, object]
) -> None:
    del case_id  # 仅用于参数化可读 id
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        _insert(conn, _VERSION_TABLE, _valid_version_row())
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _BINDING_TABLE, _valid_binding_row(**overrides))
    finally:
        conn.close()
    assert _row_count(db_path, _BINDING_TABLE) == 0


def test_binding_row_is_unique_per_version_variant_and_supports_multiple_variants(
    db_path,
) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        _insert(conn, _VERSION_TABLE, _valid_version_row())
        _insert(conn, _BINDING_TABLE, _valid_binding_row())
        _insert(
            conn,
            _BINDING_TABLE,
            _valid_binding_row(
                variant_id="var-0002",
                media_sha256=_HEX64_B,
                sort_order=0,
            ),
        )
        # 同一版本同一 Variant 重复绑定（换 sort_order/换图）拒绝。
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _BINDING_TABLE,
                _valid_binding_row(sort_order=1),
            )
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _BINDING_TABLE,
                _valid_binding_row(media_sha256=_HEX64_B),
            )
    finally:
        conn.close()
    assert _row_count(db_path, _BINDING_TABLE) == 2


def test_binding_requires_existing_draft_version(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        # 无父版本（孤儿绑定）：FK 与 draft-parent trigger 双保险拒绝。
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _BINDING_TABLE, _valid_binding_row())
        # 父版本 READY：绑定行拒绝新增/删除（READY 后绑定不可变）。
        _seed_mutation(conn)
        _insert(conn, _VERSION_TABLE, _valid_version_row())
        conn.execute(
            "UPDATE hero_versions SET status = 'ready', updated_at = ?"
            " WHERE hero_version_id = 'hv-0001'",
            (_LATER_TS,),
        )
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _BINDING_TABLE, _valid_binding_row(variant_id="var-0002"))
    finally:
        conn.close()
    assert _row_count(db_path, _BINDING_TABLE) == 0


def test_intent_fk_orphan_and_duplicate_rejected(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        # FK：无 mutation_intents 引用 → 拒绝（不提供级联清理）。
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _INTENT_TABLE, _valid_intent_row(mutation_id="mut-orphan"))
        # 1:1：同一 mutation 只允许一条 hero intent。
        _seed_mutation(conn)
        _insert(conn, _INTENT_TABLE, _valid_intent_row())
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _INTENT_TABLE, _valid_intent_row())
    finally:
        conn.close()
    assert _row_count(db_path, _INTENT_TABLE) == 1


@pytest.mark.parametrize(
    ("case_id", "document"),
    [
        ("empty_document", ""),
        ("not_json", "not json at all"),
        ("array_document", "[1, 2]"),
        ("text_document", '"text"'),
        ("integer_document", "42"),
        ("null_document", "null"),
        ("control_char_document", '{"a":\n1}'),
    ],
)
def test_intent_rejects_non_canonical_or_malformed_json(
    db_path, case_id: str, document: str
) -> None:
    del case_id  # 仅用于参数化可读 id
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        _seed_mutation(conn)
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _INTENT_TABLE,
                _valid_intent_row(hero_intent_json=document),
            )
    finally:
        conn.close()
    assert _row_count(db_path, _INTENT_TABLE) == 0


def test_intent_is_immutable(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        _seed_mutation(conn)
        _insert(conn, _INTENT_TABLE, _valid_intent_row())
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE product_initial_hero_intents SET hero_intent_json = ?"
                " WHERE mutation_id = 'mut-0001'",
                (_canonical_intent_doc(version_name="改写"),),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "DELETE FROM product_initial_hero_intents WHERE mutation_id = 'mut-0001'"
            )
    finally:
        conn.close()
    assert _row_count(db_path, _INTENT_TABLE) == 1


# ---------------------------------------------------------------- v7 -> v8 升级与回滚


def test_v7_ledger_upgrades_to_v8_and_v8_rerun_is_idempotent(
    db_path, monkeypatch
) -> None:
    """旧软件（只认识 version 1–7）迁移到 version 7 后，migration-8 时代软件只
    追加 version 8（era 注册表显式截取到 8；monkeypatch 生命周期内恢复）。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:7])
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2, 3, 4, 5, 6, 7)
    assert db.schema_version() == 7
    assert not ({_INTENT_TABLE, _VERSION_TABLE, _BINDING_TABLE} & _tables(db_path))
    ledger_v7 = _ledger(db_path)
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:8])
    assert db.migrate() == (8,)
    assert db.schema_version() == 8
    assert {_INTENT_TABLE, _VERSION_TABLE, _BINDING_TABLE} <= _tables(db_path)
    ledger = _ledger(db_path)
    assert [row[0] for row in ledger] == [1, 2, 3, 4, 5, 6, 7, 8]
    # 已发布版本 1–7 的名称与 checksum 未被改写。
    assert ledger[:7] == ledger_v7
    for index, migration in enumerate(real[:7]):
        assert ledger[index][1] == migration.name
        assert ledger[index][2] == migration.checksum
    assert ledger[7][1] == real[7].name
    assert ledger[7][2] == real[7].checksum
    # v8 重跑幂等：不新增版本、不重复写。
    assert db.migrate() == ()
    assert len(_ledger(db_path)) == 8
    assert db.schema_version() == 8


def test_v8_failure_rolls_back_whole_batch_without_half_ledger(
    db_path, monkeypatch
) -> None:
    """在真实 v7 库上应用一个必然失败的 version 8 迁移 → 整批回滚：不登记版本、
    不留半表；原库状态（version 7）不变。"""
    real = get_migrations()
    v1_to_v7 = real[:7]
    broken = type(real[7])(
        version=8,
        name=_V8_NAME,
        statements=(
            "CREATE TABLE partial_v8_table (v INTEGER)",
            "THIS IS NOT VALID SQL;",
        ),
    )
    monkeypatch.setattr(migrations_module, "MIGRATIONS", v1_to_v7)
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2, 3, 4, 5, 6, 7)
    assert db.schema_version() == 7
    monkeypatch.setattr(
        migrations_module, "MIGRATIONS", (*v1_to_v7, broken)
    )
    with pytest.raises(ConfigurationError):
        db.migrate()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:8])
    # 台账与 v7 表原样保留；v8 DDL 无半版残留。
    assert db.schema_version() == 7
    assert [row[0] for row in _ledger(db_path)] == [1, 2, 3, 4, 5, 6, 7]
    assert "partial_v8_table" not in _tables(db_path)
    assert not ({_INTENT_TABLE, _VERSION_TABLE, _BINDING_TABLE} & _tables(db_path))
    # 修复注册表后干净升级到 v8。
    assert db.migrate() == (8,)
    assert db.schema_version() == 8
    assert {_INTENT_TABLE, _VERSION_TABLE, _BINDING_TABLE} <= _tables(db_path)
    assert "partial_v8_table" not in _tables(db_path)


def test_v8_checksum_drift_fails_closed(db_path, monkeypatch) -> None:
    """台账已登记 version 8 后再运行改动过的 version 8 → checksum_drift。"""
    real = get_migrations()
    db = SQLiteDatabase(db_path)
    db.migrate()
    ledger = _ledger(db_path)
    assert ledger[7][0] == 8
    drifted = type(real[7])(
        version=8,
        name=_V8_NAME,
        statements=(real[7].statements[0] + " -- drift", *real[7].statements[1:]),
    )
    monkeypatch.setattr(
        migrations_module, "MIGRATIONS", (*real[:7], drifted)
    )
    with pytest.raises(ConfigurationError) as exc:
        db.migrate()
    assert exc.value.details["reason"] == "checksum_drift"
    assert exc.value.details["version"] == 8
