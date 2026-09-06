"""SQLite migration 7（S3-03B）intake_sessions schema 测试。

覆盖：注册表尾部连续追加 ``create-intake-sessions``（versions 1–6 的名称/SQL/
checksum 一律不改写）、``intake_sessions`` 的表结构（session_id 单列主键、
version 非负整数 CHECK、mutation_id 部分唯一索引、canonical_document 非空
BLOB/TEXT）、数据库层 CHECK（identity token/version/document 形状）、version
6→7 升级、version 7 重跑幂等、version 7 故障整批回滚与 checksum 漂移。

本文件只做小规模确定性 schema 测试；只使用 tmp_path SQLite，不读取或写入任何正式
data root / workspace / state / secrets / 日志 / 媒体。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.application.intake import IntakeSession, encode_session
from commerce_ops.infrastructure.sqlite import SQLiteDatabase, get_migrations
from commerce_ops.infrastructure.sqlite import migrations as migrations_module

_V1_NAME = "create-mutation-journal-and-product-revisions"
_V2_NAME = "create-audit-and-system-state"
_V3_NAME = "create-mutation-intents"
_V4_NAME = "create-sku-registry"
_V5_NAME = "create-product-apply-intents"
_V6_NAME = "create-product-v1-migration-evidence"
_V7_NAME = "create-intake-sessions"
_V8_NAME = "create-initial-hero-versions"

_SESSION_COLUMNS = ("session_id", "version", "mutation_id", "canonical_document")

_ALL_NAMES = [
    _V1_NAME,
    _V2_NAME,
    _V3_NAME,
    _V4_NAME,
    _V5_NAME,
    _V6_NAME,
    _V7_NAME,
    _V8_NAME,
]

# 显式默认哨兵：允许调用方显式传 None（测试 NOT NULL/空约束）。
_MISSING = object()


# ---- 历史 migration 合同：权威 schema era 冻结（migration 1–8）----
# 本文件固定校验 versions 1–8（尾版本 8 = create-initial-hero-versions）的连续
# 追加、checksum、DDL、升级/回滚与故障回滚路径，不再跟随注册表当前尾版本号。
# S4-02C1 起 registry 追加 migration 9+（product gallery assets 等 S4 媒体表），
# 由独立 S4 媒体/图库 schema 测试覆盖；autouse monkeypatch 把生效注册表冻结在
# 本文件权威 era（1–8），未来 migration 10+ 追加也不扰动本文件。用例结束自动恢复。
_SCHEMA_ERA_LAST_VERSION = 8


@pytest.fixture(autouse=True)
def _freeze_schema_era():
    # 用独立 MonkeyPatch 实例冻结注册表：pytest 的 monkeypatch fixture 与测试共享
    # 同一实例，测试内 .undo() 会连带撤销 autouse 补丁；自建实例使本 era 边界不受
    # 局部 era 切换（setattr + undo）影响，并随用例结束自动恢复真实注册表。
    registered = get_migrations()
    patch = pytest.MonkeyPatch()
    patch.setattr(
        migrations_module,
        "MIGRATIONS",
        registered[:_SCHEMA_ERA_LAST_VERSION],
    )
    try:
        yield
    finally:
        patch.undo()


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "intake-schema.db")


def _raw(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, autocommit=True)
    conn.row_factory = sqlite3.Row
    return conn


def _draft_doc(
    *,
    session_id: str = "isn-0001",
    created_by: str = "user-42",
    version: int = 0,
) -> bytes:
    """构造 DRAFT v0 Session 的 canonical 文档字节（真实可入库内容）。"""
    manifest = json.dumps({"lang": "es-CL", "media": []}).encode("utf-8")
    return encode_session(
        IntakeSession(
            session_id=session_id,
            created_by=created_by,
            input_manifest_json=manifest,
            version=version,
        )
    )


def _insert(
    conn: sqlite3.Connection,
    *,
    session_id: str = "isn-0001",
    version: object = 0,
    mutation_id: object = None,
    canonical_document: object = _MISSING,
) -> None:
    doc = _draft_doc() if canonical_document is _MISSING else canonical_document
    conn.execute(
        "INSERT INTO intake_sessions (session_id, version, mutation_id,"
        " canonical_document) VALUES (?, ?, ?, ?)",
        (session_id, version, mutation_id, doc),
    )


def _tables(path: str) -> set[str]:
    conn = _raw(path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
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


def _table_columns(path: str, table: str) -> list[tuple[str, str, bool, int]]:
    conn = _raw(path)
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return [(str(r[1]), str(r[2]), bool(r[3]), int(r[5])) for r in rows]
    finally:
        conn.close()


def _indexes(path: str, table: str) -> list[tuple[str, bool, tuple[str, ...]]]:
    """返回表上每个索引 (name, partial, columns) 列表。"""
    conn = _raw(path)
    try:
        indexes = conn.execute(f"PRAGMA index_list({table!r})").fetchall()
        result: list[tuple[str, bool, tuple[str, ...]]] = []
        for index in indexes:
            name = str(index[1])
            partial = bool(index[3])
            columns = conn.execute(f"PRAGMA index_info({name!r})").fetchall()
            result.append((name, partial, tuple(str(row[2]) for row in columns)))
        return result
    finally:
        conn.close()


def _row_count(path: str) -> int:
    conn = _raw(path)
    try:
        row = conn.execute("SELECT count(*) FROM intake_sessions").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0])


# ---------------------------------------------------------------- 注册表尾部


def test_migration_7_registry_tail_is_contiguous_and_frozen() -> None:
    registered = get_migrations()
    assert [migration.version for migration in registered] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert [migration.name for migration in registered] == _ALL_NAMES
    assert len({migration.name for migration in registered}) == 8
    # 已发布 migration 1–7 不被改写：注册表对象与语句都不变（checksum 由语句唯一决定）。
    assert registered[6].version == 7
    assert registered[6].name == _V7_NAME
    assert registered[7].version == 8
    assert registered[7].name == _V8_NAME
    rebuilt = tuple(
        type(m)(version=m.version, name=m.name, statements=m.statements)
        for m in registered
    )
    assert [r.checksum for r in rebuilt] == [m.checksum for m in registered]


# ---------------------------------------------------------------- 迁移与结构


def test_fresh_migrate_applies_through_v8_and_is_idempotent(db_path) -> None:
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2, 3, 4, 5, 6, 7, 8)
    assert db.schema_version() == 8
    assert "intake_sessions" in _tables(db_path)
    assert db.migrate() == ()  # 幂等：重复执行不重复写
    ledger = _ledger(db_path)
    assert [row[0] for row in ledger] == [1, 2, 3, 4, 5, 6, 7, 8]
    real = get_migrations()
    # 已发布 v1–v7 断言不改写；v8 登记与注册表一致。
    for index in range(7):
        assert ledger[index][1] == real[index].name
        assert ledger[index][2] == real[index].checksum
    assert ledger[7][1] == real[7].name
    assert ledger[7][2] == real[7].checksum
    assert len(_ledger(db_path)) == 8


def test_intake_sessions_column_shapes_pk_and_indexes(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    columns = _table_columns(db_path, "intake_sessions")
    assert [column[0] for column in columns] == list(_SESSION_COLUMNS)
    assert [column[1] for column in columns] == ["TEXT", "INTEGER", "TEXT", "BLOB"]
    assert [column[2] for column in columns] == [True, True, False, True]  # NOT NULL
    # 主键只落在 session_id（单一主键，不参与任何 UNIQUE 复合）。
    assert [column[3] for column in columns] == [1, 0, 0, 0]
    index_info = _indexes(db_path, "intake_sessions")
    names = {name for name, _, _ in index_info}
    assert "uq_intake_sessions_mutation_id" in names
    # 主键自动索引列集 = {session_id}；mutation_id 为部分唯一索引（partial=1）。
    by_name = {name: (partial, cols) for name, partial, cols in index_info}
    assert by_name["uq_intake_sessions_mutation_id"] == (True, ("mutation_id",))
    primary = [
        cols
        for name, partial, cols in index_info
        if name.startswith("sqlite_autoindex_intake_sessions")
    ]
    assert primary == [("session_id",)]


def test_intake_sessions_accepts_valid_rows_and_reads_document_back(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    doc = _draft_doc(session_id="isn-0001")
    conn = _raw(db_path)
    try:
        _insert(conn, session_id="isn-0001", canonical_document=doc)
        # NULL mutation_id 与文本形 canonical_document（BLOB/TEXT 均允许）也合法。
        _insert(
            conn,
            session_id="isn-0002",
            canonical_document=_draft_doc(session_id="isn-0002").decode("utf-8"),
        )
    finally:
        conn.close()
    assert _row_count(db_path) == 2
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT session_id, version, mutation_id, canonical_document"
            " FROM intake_sessions WHERE session_id = 'isn-0001'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row["version"] == 0
    assert row["mutation_id"] is None
    assert bytes(row["canonical_document"]) == doc


@pytest.mark.parametrize(
    ("case_id", "overrides"),
    [
        ("empty_session_id", {"session_id": ""}),
        ("whitespace_session_id", {"session_id": "isn-0001 "}),
        ("control_session_id", {"session_id": "isn\u00010001"}),
        ("negative_version", {"version": -1}),
        ("float_version", {"version": 1.5}),
        ("null_version", {"version": None}),
        ("empty_mutation_id", {"mutation_id": ""}),
        ("empty_document", {"canonical_document": b""}),
        ("empty_text_document", {"canonical_document": ""}),
        ("null_document", {"canonical_document": None}),
        ("integer_document", {"canonical_document": 12345}),
    ],
)
def test_intake_sessions_rejects_illegal_rows(
    db_path, case_id: str, overrides: dict[str, object]
) -> None:
    del case_id  # 仅用于参数化可读 id
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, **overrides)  # type: ignore[arg-type]
    finally:
        conn.close()
    assert _row_count(db_path) == 0


def test_intake_sessions_pk_rejects_duplicate_session_id(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        _insert(conn, session_id="isn-0001")
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, session_id="isn-0001", mutation_id="mut-x")
    finally:
        conn.close()
    assert _row_count(db_path) == 1


def test_intake_sessions_mutation_id_partial_unique_index(db_path) -> None:
    """mutation_id 非空时唯一；NULL 不参与（多条 DRAFT 行可并存）。"""
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        _insert(conn, session_id="isn-0001", mutation_id=None)
        _insert(conn, session_id="isn-0002", mutation_id=None)
        _insert(conn, session_id="isn-0003", mutation_id="mut-x")
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, session_id="isn-0004", mutation_id="mut-x")
    finally:
        conn.close()
    assert _row_count(db_path) == 3


# ---------------------------------------------------------------- v6 -> v7 升级与回滚


def test_v6_ledger_upgrades_to_v8_and_v7_rerun_is_idempotent(
    db_path, monkeypatch
) -> None:
    """旧软件（只认识 version 1–6）迁移到 version 6 后，升级版软件追加 v7/v8。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:6])
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2, 3, 4, 5, 6)
    assert db.schema_version() == 6
    assert "intake_sessions" not in _tables(db_path)
    ledger_v6 = _ledger(db_path)
    monkeypatch.undo()
    assert db.migrate() == (7, 8)
    assert db.schema_version() == 8
    assert "intake_sessions" in _tables(db_path)
    ledger = _ledger(db_path)
    assert [row[0] for row in ledger] == [1, 2, 3, 4, 5, 6, 7, 8]
    # 已发布版本 1–6 的名称与 checksum 未被改写。
    assert ledger[:6] == ledger_v6
    for index, migration in enumerate(real[:6]):
        assert ledger[index][1] == migration.name
        assert ledger[index][2] == migration.checksum
    assert ledger[6][1] == real[6].name
    assert ledger[6][2] == real[6].checksum
    assert ledger[7][1] == real[7].name
    assert ledger[7][2] == real[7].checksum
    # 重跑幂等：不新增版本、不重复写。
    assert db.migrate() == ()
    assert len(_ledger(db_path)) == 8
    assert db.schema_version() == 8


def test_v7_failure_rolls_back_whole_batch_without_half_ledger(
    db_path, monkeypatch
) -> None:
    """在真实 v6 库上应用一个必然失败的 version 7 迁移 → 整批回滚：不登记版本、
    不留半表；原库状态（version 6）不变。"""
    real = get_migrations()
    v1_to_v6 = real[:6]
    broken = type(real[6])(
        version=7,
        name=_V7_NAME,
        statements=(
            "CREATE TABLE partial_v7_table (v INTEGER)",
            "THIS IS NOT VALID SQL;",
        ),
    )
    monkeypatch.setattr(migrations_module, "MIGRATIONS", v1_to_v6)
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2, 3, 4, 5, 6)
    assert db.schema_version() == 6
    monkeypatch.setattr(migrations_module, "MIGRATIONS", (*v1_to_v6, broken))
    with pytest.raises(ConfigurationError):
        db.migrate()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real)
    # 台账与 v6 表原样保留；v7 DDL 无半版残留。
    assert db.schema_version() == 6
    assert [row[0] for row in _ledger(db_path)] == [1, 2, 3, 4, 5, 6]
    assert "partial_v7_table" not in _tables(db_path)
    assert "intake_sessions" not in _tables(db_path)
    # 修复注册表后干净升级到当前版本（v7/v8）。
    assert db.migrate() == (7, 8)
    assert db.schema_version() == 8
    assert "intake_sessions" in _tables(db_path)
    assert "partial_v7_table" not in _tables(db_path)


def test_v7_checksum_drift_fails_closed(db_path, monkeypatch) -> None:
    """台账已登记 version 7 后再运行改动过的 version 7 → checksum_drift。"""
    real = get_migrations()
    db = SQLiteDatabase(db_path)
    db.migrate()
    ledger = _ledger(db_path)
    assert ledger[6][0] == 7
    drifted = type(real[6])(
        version=7,
        name=_V7_NAME,
        statements=(real[6].statements[0] + " -- drift", *real[6].statements[1:]),
    )
    monkeypatch.setattr(migrations_module, "MIGRATIONS", (*real[:6], drifted, real[7]))
    with pytest.raises(ConfigurationError) as exc:
        db.migrate()
    assert exc.value.details["reason"] == "checksum_drift"
    assert exc.value.details["version"] == 7
