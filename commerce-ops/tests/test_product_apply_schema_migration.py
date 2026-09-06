"""SQLite migration 5（S2-04C2）product_apply_intents schema 测试。

覆盖：注册表尾部连续追加 ``create-product-apply-intents``（versions 1–4 的名称/
SQL/checksum 一律不改写）、``product_apply_intents`` 的表结构（mutation_id 一对一
主键 + 外键引用 immutable ``mutation_intents``、sku_request_json 严格 canonical
JSON object 的数据库层最小约束）、immutable trigger（拒绝 UPDATE/DELETE）、version
4→5 升级、version 5 故障整批回滚与 checksum 漂移检测、失败时不留半版。

本文件只做小规模确定性 schema 测试；只使用 tmp_path SQLite，不读取或写入任何正式
data root / workspace / state / secrets / 日志 / 媒体。
"""

from __future__ import annotations

import sqlite3

import pytest

from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.infrastructure.sqlite import SQLiteDatabase, get_migrations
from commerce_ops.infrastructure.sqlite import migrations as migrations_module

_V1_NAME = "create-mutation-journal-and-product-revisions"
_V2_NAME = "create-audit-and-system-state"
_V3_NAME = "create-mutation-intents"
_V4_NAME = "create-sku-registry"
_V5_NAME = "create-product-apply-intents"
_V6_NAME = "create-product-v1-migration-evidence"

_APPLY_COLUMNS = ("mutation_id", "sku_request_json")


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
    return str(tmp_path / "apply.db")


def _raw(path: str, *, foreign_keys: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(path, autocommit=True)
    if foreign_keys:
        conn.execute("PRAGMA foreign_keys = ON")
    conn.row_factory = sqlite3.Row
    return conn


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


def _triggers(path: str) -> set[str]:
    conn = _raw(path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger'"
        ).fetchall()
        return {str(r[0]) for r in rows}
    finally:
        conn.close()


def _seed_mutation_rows(path: str) -> None:
    """为 FK/immutable 测试预置 mutation_journal + mutation_intents 行。"""
    conn = _raw(path)
    try:
        conn.execute(
            "INSERT INTO mutation_journal (mutation_id, operation, status,"
            " idempotency_key, payload_ref, created_at, updated_at)"
            " VALUES ('mut-0001', 'product.apply', 'pending', NULL, 'stage-0001',"
            " '2026-01-01T00:00:00.000000+00:00', '2026-01-01T00:00:00.000000+00:00')"
        )
        conn.execute(
            "INSERT INTO mutation_intents (mutation_id, operation, actor, source,"
            " capabilities_json, request_id, idempotency_key, triggered_by,"
            " product_key, revision_id, revision_number, parent_revision_id,"
            " product_sha256, media_manifest_sha256, change_reason,"
            " restored_from_revision_id)"
            " VALUES ('mut-0001', 'product.apply', 'alice', 'web',"
            " '[\"product.write\",\"read\"]', 'req-1', NULL, NULL, 'cal-0001',"
            " 'rev-0001', 1, NULL, ?, ?, NULL, NULL)",
            ("a" * 64, "b" * 64),
        )
    finally:
        conn.close()


# ---------------------------------------------------------------- 注册表


def test_migration_5_registry_tail_is_contiguous_and_does_not_rewrite_1_to_4() -> None:
    registered = get_migrations()
    assert [migration.version for migration in registered] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert [migration.name for migration in registered] == [
        _V1_NAME,
        _V2_NAME,
        _V3_NAME,
        _V4_NAME,
        _V5_NAME,
        _V6_NAME,
        "create-intake-sessions",
        "create-initial-hero-versions",
    ]
    assert len({migration.name for migration in registered}) == 8
    # 已发布 migration 1–7 不被改写：注册表对象与语句都不变（checksum 由语句唯一决定）。
    assert registered[4].version == 5
    assert registered[4].name == _V5_NAME
    assert registered[5].version == 6
    assert registered[5].name == _V6_NAME
    assert registered[6].version == 7
    assert registered[6].name == "create-intake-sessions"
    assert registered[7].version == 8
    assert registered[7].name == "create-initial-hero-versions"
    rebuilt = tuple(
        type(m)(version=m.version, name=m.name, statements=m.statements)
        for m in registered
    )
    assert [r.checksum for r in rebuilt] == [m.checksum for m in registered]


# ---------------------------------------------------------------- 迁移与结构


def test_migration_5_fresh_migrate_creates_apply_schema_and_is_idempotent(db_path) -> None:
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2, 3, 4, 5, 6, 7, 8)
    assert db.schema_version() == 8
    tables = {
        "schema_migrations",
        "mutation_journal",
        "product_revisions",
        "audit_events",
        "system_state",
        "mutation_intents",
        "sku_counters",
        "sku_product_allocations",
        "sku_assignments",
        "product_apply_intents",
        "migration_run_intents",
        "migration_product_evidence",
        "intake_sessions",
        "product_initial_hero_intents",
        "hero_versions",
        "hero_version_bindings",
    }
    conn = _raw(db_path)
    try:
        found = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    finally:
        conn.close()
    assert tables <= found
    assert db.migrate() == ()  # 幂等
    ledger = _ledger(db_path)
    assert [row[0] for row in ledger] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert ledger[4][1] == _V5_NAME
    assert ledger[4][2] == get_migrations()[4].checksum
    assert ledger[5][1] == _V6_NAME
    assert ledger[5][2] == get_migrations()[5].checksum
    assert ledger[6][1] == "create-intake-sessions"
    assert ledger[6][2] == get_migrations()[6].checksum
    assert ledger[7][1] == "create-initial-hero-versions"
    assert ledger[7][2] == get_migrations()[7].checksum
    assert "product_apply_intents_no_update" in _triggers(db_path)
    assert "product_apply_intents_no_delete" in _triggers(db_path)


def test_product_apply_intents_column_shapes_pk_and_fk(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    columns = _table_columns(db_path, "product_apply_intents")
    assert [column[0] for column in columns] == list(_APPLY_COLUMNS)
    assert [column[1] for column in columns] == ["TEXT", "TEXT"]
    assert [column[2] for column in columns] == [1, 1]  # NOT NULL
    assert [column[3] for column in columns] == [1, 0]  # 单列主键在 mutation_id
    # 外键：mutation_id -> mutation_intents(mutation_id)
    conn = _raw(db_path, foreign_keys=True)
    try:
        rows = conn.execute("PRAGMA foreign_key_list(product_apply_intents)").fetchall()
        assert len(rows) == 1
        assert str(rows[0]["table"]) == "mutation_intents"
        assert str(rows[0]["from"]) == "mutation_id"
        assert str(rows[0]["to"]) == "mutation_id"
    finally:
        conn.close()


def test_mutation_id_one_to_one_rejects_duplicate_row(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    _seed_mutation_rows(db_path)
    conn = _raw(db_path, foreign_keys=True)
    try:
        payload = '{"product_key":"cal-0001"}'
        conn.execute(
            "INSERT INTO product_apply_intents (mutation_id, sku_request_json)"
            " VALUES ('mut-0001', ?)",
            (payload,),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO product_apply_intents (mutation_id, sku_request_json)"
                " VALUES ('mut-0001', ?)",
                (payload,),
            )
        # 孤儿行（无 mutation_intents 引用）被 FK 拒绝。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO product_apply_intents (mutation_id, sku_request_json)"
                " VALUES ('mut-9999', ?)",
                (payload,),
            )
    finally:
        conn.close()


def test_db_layer_rejects_non_json_or_non_object_sku_request(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    _seed_mutation_rows(db_path)
    conn = _raw(db_path, foreign_keys=True)
    try:
        for bad in (
            "not json at all",
            "[1, 2]",
            '"text"',
            "42",
            "null",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO product_apply_intents (mutation_id, sku_request_json)"
                    " VALUES ('mut-0001', ?)",
                    (bad,),
                )
        # 空/控制字符文本同样拒绝。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO product_apply_intents (mutation_id, sku_request_json)"
                " VALUES ('mut-0001', ?)",
                ("",),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO product_apply_intents (mutation_id, sku_request_json)"
                " VALUES ('mut-0001', ?)",
                ("{\"a\":1,}",),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO product_apply_intents (mutation_id, sku_request_json)"
                " VALUES ('mut-0001', ?)",
                ("{\"a\":\n1}",),
            )
        # 首尾空白虽为合法 JSON 文本但不是 canonical 存储形态：数据库层允许
        # （canonical 语义由应用层严格编解码拒绝）；先断言其可按 object 入库。
        conn.execute(
            "INSERT INTO product_apply_intents (mutation_id, sku_request_json)"
            " VALUES ('mut-0001', '{\"a\":1}') "
        )
    finally:
        conn.close()


def test_product_apply_intents_are_immutable(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    _seed_mutation_rows(db_path)
    conn = _raw(db_path, foreign_keys=True)
    try:
        conn.execute(
            "INSERT INTO product_apply_intents (mutation_id, sku_request_json)"
            " VALUES ('mut-0001', '{\"product_key\":\"cal-0001\"}')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE product_apply_intents SET sku_request_json = '{\"a\":1}'"
                " WHERE mutation_id = 'mut-0001'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM product_apply_intents WHERE mutation_id = 'mut-0001'")
    finally:
        conn.close()


def test_v4_ledger_upgrades_to_v5_without_reapplying(db_path, monkeypatch) -> None:
    """历史升级断言：v4 台账只追加缺失版本（v5/v6），不重放 1–4。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:4])
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2, 3, 4)
    assert db.schema_version() == 4
    monkeypatch.undo()
    assert db.migrate() == (5, 6, 7, 8)
    assert db.schema_version() == 8
    ledger = _ledger(db_path)
    assert [row[0] for row in ledger] == [1, 2, 3, 4, 5, 6, 7, 8]
    # 已应用 1–4 的名称与 checksum 未被改写。
    for index in range(4):
        assert ledger[index][1] == real[index].name
        assert ledger[index][2] == real[index].checksum
    assert ledger[4][1] == _V5_NAME
    assert ledger[4][2] == real[4].checksum
    assert ledger[5][1] == _V6_NAME
    assert ledger[5][2] == real[5].checksum
    assert ledger[6][1] == "create-intake-sessions"
    assert ledger[6][2] == real[6].checksum
    assert ledger[7][1] == "create-initial-hero-versions"
    assert ledger[7][2] == real[7].checksum


def test_v5_failure_rolls_back_the_whole_batch_without_half_ledger(db_path, monkeypatch) -> None:
    """在真实 v4 库上应用一个必然失败的 version 5 迁移 → 整批回滚：不登记版本、
    不留半表；原库状态（版本 4）不变。"""
    real = get_migrations()
    v1_to_v4 = real[:4]

    broken_statements = real[4].statements[:1] + ("THIS IS NOT SQL;",) + real[4].statements[1:]
    broken = type(real[4])(
        version=5,
        name=_V5_NAME,
        statements=broken_statements,
    )
    # 先以只认识 1–4 的注册表提交到 v4。
    monkeypatch.setattr(migrations_module, "MIGRATIONS", v1_to_v4)
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2, 3, 4)
    assert db.schema_version() == 4
    # 再以含坏 version 5 的注册表运行：失败整批回滚，台账 1–4 原样保留。
    monkeypatch.setattr(migrations_module, "MIGRATIONS", (*v1_to_v4, broken))
    with pytest.raises(ConfigurationError):
        db.migrate()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real)
    assert db.schema_version() == 4
    ledger = _ledger(db_path)
    assert [row[0] for row in ledger] == [1, 2, 3, 4]
    conn = _raw(db_path)
    try:
        found = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    finally:
        conn.close()
    assert "product_apply_intents" not in found
    assert "migration_run_intents" not in found
    # 修复注册表后干净升级到当前版本（v5/v6/v7/v8）。
    assert db.migrate() == (5, 6, 7, 8)
    assert db.schema_version() == 8


def test_v5_checksum_drift_fails_closed(db_path, monkeypatch) -> None:
    """台账已登记 version 5 后再运行改动过的 version 5 → checksum_drift。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real)
    db = SQLiteDatabase(db_path)
    db.migrate()
    ledger = _ledger(db_path)
    assert ledger[4][0] == 5
    drifted = type(real[4])(
        version=5,
        name=_V5_NAME,
        statements=(real[4].statements[0] + " -- drift", *real[4].statements[1:]),
    )
    monkeypatch.setattr(
        migrations_module, "MIGRATIONS", (*real[:4], drifted, real[5], real[6], real[7])
    )
    with pytest.raises(ConfigurationError) as exc:
        db.migrate()
    assert exc.value.details["reason"] == "checksum_drift"
    assert exc.value.details["version"] == 5
