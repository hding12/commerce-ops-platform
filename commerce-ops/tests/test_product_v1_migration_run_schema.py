"""SQLite migration 6（S2-04C3A）product_v1 迁移运行证据 schema 测试。

覆盖：注册表尾部连续追加 ``create-product-v1-migration-evidence``（versions 1–5 的
名称/SQL/checksum 一律不改写）、``migration_run_intents`` /
``migration_product_evidence`` 的表结构（列/主键/外键/唯一索引）、immutable 与状态
转换 trigger（identity/指纹不可 UPDATE、拒绝 DELETE、只允许 pending → completed /
needs_review、run 仅在全部逐商品 completed 后才可 completed）、数据库层 CHECK
（状态三值、完成结果形状、时间线、sha256/标识最小约束）、version 5→6 升级、version
6 重跑幂等、version 6 故障整批回滚与 checksum 漂移。

本文件只做小规模确定性 schema 测试；只使用 tmp_path SQLite，不读取或写入任何正式
data root / workspace / state / secrets / 日志 / 媒体。
"""

from __future__ import annotations

import sqlite3

import pytest

from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.infrastructure.sqlite import SQLiteDatabase, get_migrations
from commerce_ops.infrastructure.sqlite import migrations as migrations_module

_FIXED_TS = "2026-01-01T00:00:00.000000+00:00"
_LATER_TS = "2026-01-01T00:00:01.000000+00:00"
_HEX64 = "a" * 64

_V1_NAME = "create-mutation-journal-and-product-revisions"
_V2_NAME = "create-audit-and-system-state"
_V3_NAME = "create-mutation-intents"
_V4_NAME = "create-sku-registry"
_V5_NAME = "create-product-apply-intents"
_V6_NAME = "create-product-v1-migration-evidence"

_RUN_TABLE = "migration_run_intents"
_ITEM_TABLE = "migration_product_evidence"

_RUN_COLUMNS = (
    "run_id",
    "source_inventory_sha256",
    "source_facts_sha256",
    "conversion_plan_sha256",
    "product_count",
    "status",
    "created_at",
    "updated_at",
    "completed_at",
    "needs_review_reason",
)
_ITEM_COLUMNS = (
    "run_id",
    "product_key",
    "source_sha256",
    "conversion_sha256",
    "mutation_id",
    "revision_id",
    "status",
    "created_at",
    "updated_at",
    "completed_at",
    "needs_review_reason",
    "product_number",
    "product_sha256",
    "media_manifest_sha256",
    "sku_allocation_sha256",
)

_RUN_TRIGGERS = {
    "migration_run_intents_no_rewrite",
    "migration_run_intents_status_transition",
    "migration_run_intents_require_all_products",
    "migration_run_intents_terminal_immutable",
    "migration_run_intents_no_delete",
}
_ITEM_TRIGGERS = {
    "migration_product_evidence_no_rewrite",
    "migration_product_evidence_status_transition",
    "migration_product_evidence_terminal_immutable",
    "migration_product_evidence_no_delete",
}

_NEW_TABLES = {_RUN_TABLE, _ITEM_TABLE}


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
    return str(tmp_path / "migration-evidence.db")


def _raw(path: str, *, foreign_keys: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(path, autocommit=True)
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


def _count(path: str, table: str) -> int:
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


def _valid_run_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "run_id": "run-0001",
        "source_inventory_sha256": _HEX64,
        "source_facts_sha256": "b" * 64,
        "conversion_plan_sha256": "c" * 64,
        "product_count": 1,
        "status": "pending",
        "created_at": _FIXED_TS,
        "updated_at": _FIXED_TS,
        "completed_at": None,
        "needs_review_reason": None,
    }
    row.update(overrides)
    return row


def _valid_item_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "run_id": "run-0001",
        "product_key": "cal-0001",
        "source_sha256": _HEX64,
        "conversion_sha256": "b" * 64,
        "mutation_id": "mut-0001",
        "revision_id": "rev-0001",
        "status": "pending",
        "created_at": _FIXED_TS,
        "updated_at": _FIXED_TS,
        "completed_at": None,
        "needs_review_reason": None,
        "product_number": None,
        "product_sha256": None,
        "media_manifest_sha256": None,
        "sku_allocation_sha256": None,
    }
    row.update(overrides)
    return row


def _completed_item_row(**overrides: object) -> dict[str, object]:
    row = _valid_item_row(
        status="completed",
        updated_at=_LATER_TS,
        completed_at=_LATER_TS,
        product_number=1,
        product_sha256="d" * 64,
        media_manifest_sha256="e" * 64,
        sku_allocation_sha256="f" * 64,
    )
    row.update(overrides)
    return row


# ---------------------------------------------------------------- 注册表尾部


def test_migration_6_registry_tail_is_contiguous_and_frozen() -> None:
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


def test_fresh_migrate_applies_through_v8_and_is_idempotent(db_path) -> None:
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2, 3, 4, 5, 6, 7, 8)
    assert db.schema_version() == 8
    assert _NEW_TABLES <= _tables(db_path)
    assert "intake_sessions" in _tables(db_path)
    assert db.migrate() == ()  # 幂等
    ledger = _ledger(db_path)
    assert [row[0] for row in ledger] == [1, 2, 3, 4, 5, 6, 7, 8]
    real = get_migrations()
    # 已发布 v1–v7 断言不改写；v8 登记与注册表一致。
    for index in range(7):
        assert ledger[index][1] == real[index].name
        assert ledger[index][2] == real[index].checksum
    assert ledger[7][1] == real[7].name
    assert ledger[7][2] == real[7].checksum


def test_migration_6_column_shapes_pk_and_fk(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    runs = _table_columns(db_path, _RUN_TABLE)
    items = _table_columns(db_path, _ITEM_TABLE)
    assert [column[0] for column in runs] == list(_RUN_COLUMNS)
    assert [column[0] for column in items] == list(_ITEM_COLUMNS)
    # 类型：run 计数为 INTEGER，其余文本列 TEXT
    assert [column[1] for column in runs] == [
        "TEXT",
        "TEXT",
        "TEXT",
        "TEXT",
        "INTEGER",
        "TEXT",
        "TEXT",
        "TEXT",
        "TEXT",
        "TEXT",
    ]
    # 主键：run 单列主键 run_id；item 复合主键 (run_id, product_key)（pk 为复合内位置）
    assert [column[3] for column in runs] == [1, 0, 0, 0, 0, 0, 0, 0, 0, 0]
    assert [column[3] for column in items] == [1, 2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
    # 全部必填列 NOT NULL（run：除 completed_at/needs_review_reason 外全 NOT NULL）
    run_by_name = {column[0]: column for column in runs}
    for name, column in run_by_name.items():
        if name in ("completed_at", "needs_review_reason"):
            assert column[2] == 0, name
        else:
            assert column[2] == 1, name
    for name in (
        "run_id",
        "product_key",
        "source_sha256",
        "conversion_sha256",
        "mutation_id",
        "revision_id",
        "status",
        "created_at",
        "updated_at",
    ):
        by_name = {column[0]: column for column in items}[name]
        assert by_name[2] == 1, name
    for name in (
        "completed_at",
        "needs_review_reason",
        "product_number",
        "product_sha256",
        "media_manifest_sha256",
        "sku_allocation_sha256",
    ):
        by_name = {column[0]: column for column in items}[name]
        assert by_name[2] == 0, name
    # 外键：item.run_id -> migration_run_intents(run_id)；run 无外键
    conn = _raw(db_path)
    try:
        assert conn.execute(f"PRAGMA foreign_key_list({_RUN_TABLE})").fetchall() == []
        fks = conn.execute(f"PRAGMA foreign_key_list({_ITEM_TABLE})").fetchall()
    finally:
        conn.close()
    assert len(fks) == 1
    assert str(fks[0][2]) == _RUN_TABLE
    assert str(fks[0][3]) == "run_id"
    assert str(fks[0][4]) == "run_id"
    assert str(fks[0][5]).upper() == "NO ACTION"
    assert str(fks[0][6]).upper() == "NO ACTION"


def test_migration_6_unique_indexes_and_triggers(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    assert _index_column_sets(db_path, _RUN_TABLE) == {("run_id",)}
    assert _index_column_sets(db_path, _ITEM_TABLE) == {
        ("run_id", "product_key"),
        ("mutation_id",),
        ("revision_id",),
    }
    assert _RUN_TRIGGERS | _ITEM_TRIGGERS <= _triggers(db_path)


# ---------------------------------------------------------------- 合法行


def test_valid_rows_round_trip(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(conn, _RUN_TABLE, _valid_run_row())
        _insert(conn, _ITEM_TABLE, _valid_item_row())
        _insert(
            conn,
            _RUN_TABLE,
            _valid_run_row(run_id="run-0002", product_count=2),
        )
        _insert(
            conn,
            _ITEM_TABLE,
            _valid_item_row(
                run_id="run-0002",
                product_key="pol-0001",
                mutation_id="mut-0002",
                revision_id="rev-0002",
            ),
        )
        _insert(
            conn,
            _ITEM_TABLE,
            _completed_item_row(
                run_id="run-0002",
                product_key="buzo-0001",
                mutation_id="mut-0003",
                revision_id="rev-0003",
            ),
        )
    finally:
        conn.close()
    assert _count(db_path, _RUN_TABLE) == 2
    assert _count(db_path, _ITEM_TABLE) == 3


def test_run_pending_to_completed_transition_is_allowed_by_trigger(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(conn, _RUN_TABLE, _valid_run_row())
        _insert(conn, _ITEM_TABLE, _completed_item_row())
        conn.execute(
            "UPDATE migration_run_intents SET status = 'completed', updated_at = ?,"
            " completed_at = ? WHERE run_id = 'run-0001'",
            (_LATER_TS, _LATER_TS),
        )
    finally:
        conn.close()
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT status FROM migration_run_intents WHERE run_id = 'run-0001'"
        ).fetchone()
    finally:
        conn.close()
    assert tuple(row) == ("completed",)


# ---------------------------------------------------------------- 非法行/非法转换


def _assert_raises_integrity(db_path, statement: str, params: tuple[object, ...] = ()) -> None:
    conn = _raw(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(statement, params)
    finally:
        conn.close()


_ILLEGAL_RUN_ROWS: list[tuple[str, dict[str, object]]] = [
    ("empty_run_id", {"run_id": ""}),
    ("space_run_id", {"run_id": "run 0001"}),
    ("tab_run_id", {"run_id": "run\t0001"}),
    ("control_run_id", {"run_id": "run\x01"}),
    ("bad_status", {"status": "done"}),
    ("zero_count", {"product_count": 0}),
    ("negative_count", {"product_count": -1}),
    ("real_count", {"product_count": 1.5}),
    ("null_count", {"product_count": None}),
    ("upper_inventory_sha", {"source_inventory_sha256": "A" * 64}),
    ("short_inventory_sha", {"source_inventory_sha256": "a" * 63}),
    ("nonhex_facts_sha", {"source_facts_sha256": "g" * 64}),
    ("short_plan_sha", {"conversion_plan_sha256": "c" * 63}),
    ("empty_completed_at", {"status": "completed", "completed_at": ""}),
    ("early_updated_at", {"updated_at": "2025-12-31T00:00:00.000000+00:00"}),
    ("early_completed_at", {"completed_at": "2025-12-31T00:00:00.000000+00:00"}),
]

_ILLEGAL_ITEM_ROWS: list[tuple[str, dict[str, object]]] = [
    ("empty_product_key", {"product_key": ""}),
    ("space_product_key", {"product_key": "cal 0001"}),
    ("control_product_key", {"product_key": "cal\x01"}),
    ("empty_mutation_id", {"mutation_id": ""}),
    ("space_mutation_id", {"mutation_id": "mut 1"}),
    ("empty_revision_id", {"revision_id": ""}),
    ("space_revision_id", {"revision_id": "rev 1"}),
    ("bad_status", {"status": "waiting"}),
    ("short_source_sha", {"source_sha256": "a" * 63}),
    ("upper_conversion_sha", {"conversion_sha256": "B" * 64}),
    ("zero_product_number", {"status": "completed", "product_number": 0}),
    ("negative_product_number", {"status": "completed", "product_number": -2}),
    ("real_product_number", {"status": "completed", "product_number": 1.5}),
    ("completed_missing_number", {"status": "completed", "completed_at": _LATER_TS}),
    ("completed_missing_sha", {"status": "completed", "completed_at": _LATER_TS, "product_number": 1}),
    ("pending_with_completed_at", {"completed_at": _LATER_TS}),
    ("pending_with_product_number", {"product_number": 1}),
    ("pending_with_product_sha", {"product_sha256": "d" * 64}),
    ("needs_review_missing_reason", {"status": "needs_review"}),
    ("pending_with_reason", {"needs_review_reason": "blocked"}),
    ("completed_with_reason", {"status": "completed", "completed_at": _LATER_TS, "product_number": 1, "product_sha256": "d" * 64, "media_manifest_sha256": "e" * 64, "sku_allocation_sha256": "f" * 64, "needs_review_reason": "blocked"}),
    ("bad_product_sha", {"status": "completed", "completed_at": _LATER_TS, "product_number": 1, "product_sha256": "D" * 64, "media_manifest_sha256": "e" * 64, "sku_allocation_sha256": "f" * 64}),
    ("early_updated_at", {"updated_at": "2025-12-31T00:00:00.000000+00:00"}),
    ("early_completed_at", {"status": "completed", "completed_at": "2025-12-31T00:00:00.000000+00:00", "product_number": 1, "product_sha256": "d" * 64, "media_manifest_sha256": "e" * 64, "sku_allocation_sha256": "f" * 64}),
    ("empty_completed_at", {"status": "completed", "completed_at": "", "product_number": 1, "product_sha256": "d" * 64, "media_manifest_sha256": "e" * 64, "sku_allocation_sha256": "f" * 64}),
]


@pytest.mark.parametrize(("case_id", "overrides"), _ILLEGAL_RUN_ROWS)
def test_migration_run_intents_reject_illegal_rows(
    db_path, case_id: str, overrides: dict[str, object]
) -> None:
    del case_id
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _RUN_TABLE, _valid_run_row(**overrides))
    finally:
        conn.close()
    assert _count(db_path, _RUN_TABLE) == 0


@pytest.mark.parametrize(("case_id", "overrides"), _ILLEGAL_ITEM_ROWS)
def test_migration_product_evidence_reject_illegal_rows(
    db_path, case_id: str, overrides: dict[str, object]
) -> None:
    del case_id
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        # 需要 run 存在才可测表内约束（FK 关闭时与 run 无关）。
        _insert(conn, _RUN_TABLE, _valid_run_row())
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _ITEM_TABLE, _valid_item_row(**overrides))
    finally:
        conn.close()
    assert _count(db_path, _ITEM_TABLE) == 0


def test_evidence_requires_existing_run_row(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _ITEM_TABLE, _valid_item_row())
    finally:
        conn.close()
    assert _count(db_path, _ITEM_TABLE) == 0


def test_duplicate_keys_and_mutation_revision_uniqueness(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(conn, _RUN_TABLE, _valid_run_row(product_count=2))
        _insert(conn, _ITEM_TABLE, _valid_item_row())
        # 同 run 内重复 product_key 被复合主键拒绝
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _ITEM_TABLE, _valid_item_row(mutation_id="mut-x", revision_id="rev-x"))
        # 跨 run 重复 mutation_id / revision_id 被唯一索引拒绝（同 mutation 只允许一条证据）
        _insert(conn, _RUN_TABLE, _valid_run_row(run_id="run-0002"))
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _ITEM_TABLE,
                _valid_item_row(
                    run_id="run-0002",
                    product_key="pol-0001",
                    mutation_id="mut-0001",
                    revision_id="rev-0002",
                ),
            )
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _ITEM_TABLE,
                _valid_item_row(
                    run_id="run-0002",
                    product_key="pol-0001",
                    mutation_id="mut-0002",
                    revision_id="rev-0001",
                ),
            )
    finally:
        conn.close()
    assert _count(db_path, _ITEM_TABLE) == 1
    assert _count(db_path, _RUN_TABLE) == 2


# ---------------------------------------------------------------- immutable / 状态转换


def test_run_identity_and_fingerprints_cannot_be_updated(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        _insert(conn, _RUN_TABLE, _valid_run_row())
        for column, value in (
            ("run_id", "run-9999"),
            ("source_inventory_sha256", "b" * 64),
            ("source_facts_sha256", "c" * 64),
            ("conversion_plan_sha256", "d" * 64),
            ("product_count", 9),
            ("created_at", _LATER_TS),
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    f"UPDATE migration_run_intents SET {column} = ? WHERE run_id = 'run-0001'",
                    (value,),
                )
    finally:
        conn.close()


def test_evidence_identity_and_fingerprints_cannot_be_updated(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        _insert(conn, _RUN_TABLE, _valid_run_row())
        _insert(conn, _ITEM_TABLE, _valid_item_row())
        for column, value in (
            ("run_id", "run-9999"),
            ("product_key", "pol-0001"),
            ("source_sha256", "b" * 64),
            ("conversion_sha256", "c" * 64),
            ("mutation_id", "mut-9999"),
            ("revision_id", "rev-9999"),
            ("created_at", _LATER_TS),
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    f"UPDATE migration_product_evidence SET {column} = ?"
                    " WHERE run_id = 'run-0001' AND product_key = 'cal-0001'",
                    (value,),
                )
    finally:
        conn.close()


def test_illegal_status_transitions_are_rejected(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        _insert(conn, _RUN_TABLE, _valid_run_row())
        _insert(conn, _ITEM_TABLE, _completed_item_row())
        # 直接需求回退（completed -> pending / needs_review）被状态转换 trigger 拒绝
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE migration_product_evidence SET status = 'pending'"
                " WHERE run_id = 'run-0001' AND product_key = 'cal-0001'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE migration_product_evidence SET status = 'needs_review',"
                " needs_review_reason = 'late'"
                " WHERE run_id = 'run-0001' AND product_key = 'cal-0001'"
            )
    finally:
        conn.close()


def test_run_cannot_be_completed_while_items_unfinished(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        # 全 pending 的 run：completed 被 require_all_products trigger 拒绝
        _insert(conn, _RUN_TABLE, _valid_run_row())
        _insert(conn, _ITEM_TABLE, _valid_item_row())
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE migration_run_intents SET status = 'completed', updated_at = ?,"
                " completed_at = ? WHERE run_id = 'run-0001'",
                (_LATER_TS, _LATER_TS),
            )
        # 全部逐商品 completed 后才允许（见 test_run_pending_to_completed_transition）
    finally:
        conn.close()


def test_run_completed_rejected_when_evidence_row_is_missing(db_path) -> None:
    """逐商品证据行被删（缺一行）后 run → completed 必须被 trigger 拒绝（行数 != product_count）。"""
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(conn, _RUN_TABLE, _valid_run_row(product_count=2))
        _insert(conn, _ITEM_TABLE, _completed_item_row(product_key="cal-0001", mutation_id="mut-0001", revision_id="rev-0001"))
        _insert(conn, _ITEM_TABLE, _completed_item_row(product_key="pol-0001", mutation_id="mut-0002", revision_id="rev-0002"))
        # 模拟“直接 SQL 覆盖缺行”：拆掉证据 no_delete trigger 后删除其中一行。
        conn.execute("DROP TRIGGER migration_product_evidence_no_delete")
        conn.execute(
            "DELETE FROM migration_product_evidence"
            " WHERE run_id = 'run-0001' AND product_key = 'pol-0001'"
        )
        # 剩余一行全部 completed，但行数(1) != product_count(2)：完成必须被拒。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE migration_run_intents SET status = 'completed', updated_at = ?,"
                " completed_at = ? WHERE run_id = 'run-0001'",
                (_LATER_TS, _LATER_TS),
            )
    finally:
        conn.close()
    # run 仍为 pending，证据行已删（缺行状态不产生伪造 completed）
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT status FROM migration_run_intents WHERE run_id = 'run-0001'"
        ).fetchone()
    finally:
        conn.close()
    assert tuple(row) == ("pending",)


def test_run_completed_rejected_when_zero_evidence_rows(db_path) -> None:
    """全部逐商品证据行被删（零行）后 run → completed 必须被 trigger 拒绝。"""
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(conn, _RUN_TABLE, _valid_run_row(product_count=1))
        _insert(conn, _ITEM_TABLE, _completed_item_row())
        conn.execute("DROP TRIGGER migration_product_evidence_no_delete")
        conn.execute(
            "DELETE FROM migration_product_evidence"
            " WHERE run_id = 'run-0001' AND product_key = 'cal-0001'"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE migration_run_intents SET status = 'completed', updated_at = ?,"
                " completed_at = ? WHERE run_id = 'run-0001'",
                (_LATER_TS, _LATER_TS),
            )
    finally:
        conn.close()
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT status FROM migration_run_intents WHERE run_id = 'run-0001'"
        ).fetchone()
    finally:
        conn.close()
    assert tuple(row) == ("pending",)


def test_terminal_rows_are_immutable_and_delete_is_rejected(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        _insert(conn, _RUN_TABLE, _valid_run_row())
        _insert(conn, _ITEM_TABLE, _completed_item_row())
        # 终态逐商品行不可改写（含 updated_at / completed_at；换用与当前不同的时间）
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE migration_product_evidence SET updated_at = ?"
                " WHERE run_id = 'run-0001' AND product_key = 'cal-0001'",
                ("2026-01-01T00:00:02.000000+00:00",),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE migration_product_evidence SET completed_at = ?"
                " WHERE run_id = 'run-0001' AND product_key = 'cal-0001'",
                ("2026-01-01T00:00:02.000000+00:00",),
            )
        # 任意表拒绝 DELETE
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "DELETE FROM migration_product_evidence"
                " WHERE run_id = 'run-0001' AND product_key = 'cal-0001'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM migration_run_intents WHERE run_id = 'run-0001'")
    finally:
        conn.close()
    assert _count(db_path, _ITEM_TABLE) == 1
    assert _count(db_path, _RUN_TABLE) == 1


def test_needs_review_transition_allowed_with_reason(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        _insert(conn, _RUN_TABLE, _valid_run_row())
        _insert(conn, _ITEM_TABLE, _valid_item_row())
        conn.execute(
            "UPDATE migration_product_evidence SET status = 'needs_review',"
            " needs_review_reason = 'blocked source', updated_at = ?"
            " WHERE run_id = 'run-0001' AND product_key = 'cal-0001'",
            (_LATER_TS,),
        )
    finally:
        conn.close()
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT status, needs_review_reason FROM migration_product_evidence"
            " WHERE run_id = 'run-0001' AND product_key = 'cal-0001'"
        ).fetchone()
    finally:
        conn.close()
    assert tuple(row) == ("needs_review", "blocked source")


# ---------------------------------------------------------------- v5 -> v6 升级与回滚


def test_v5_ledger_upgrades_to_current_and_v6_rerun_is_idempotent(db_path, monkeypatch) -> None:
    """旧软件（只认识 version 1–5）迁移到 version 5 后，升级版软件只追加缺失版本。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:5])
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2, 3, 4, 5)
    assert db.schema_version() == 5
    assert not (_NEW_TABLES & _tables(db_path))
    ledger_v5 = _ledger(db_path)
    monkeypatch.undo()
    assert db.migrate() == (6, 7, 8)
    assert db.schema_version() == 8
    assert _NEW_TABLES <= _tables(db_path)
    assert "intake_sessions" in _tables(db_path)
    ledger = _ledger(db_path)
    assert [row[0] for row in ledger] == [1, 2, 3, 4, 5, 6, 7, 8]
    # 已发布版本 1–5 的名称与 checksum 未被改写。
    assert ledger[:5] == ledger_v5
    for index, migration in enumerate(real[:5]):
        assert ledger[index][1] == migration.name
        assert ledger[index][2] == migration.checksum
    assert ledger[5][1] == real[5].name
    assert ledger[5][2] == real[5].checksum
    assert ledger[6][1] == real[6].name
    assert ledger[6][2] == real[6].checksum
    assert ledger[7][1] == real[7].name
    assert ledger[7][2] == real[7].checksum
    # 重跑幂等：不新增版本、不重复写。
    assert db.migrate() == ()
    assert len(_ledger(db_path)) == 8
    assert db.schema_version() == 8


def test_v6_failure_rolls_back_whole_batch_without_half_ledger(db_path, monkeypatch) -> None:
    """在真实 v5 库上应用一个必然失败的 version 6 迁移 → 整批回滚：不登记版本、
    不留半表；原库状态（version 5）不变。"""
    real = get_migrations()
    v1_to_v5 = real[:5]
    broken = type(real[5])(
        version=6,
        name=_V6_NAME,
        statements=(
            "CREATE TABLE partial_v6_table (v INTEGER)",
            "THIS IS NOT VALID SQL;",
        ),
    )
    monkeypatch.setattr(migrations_module, "MIGRATIONS", v1_to_v5)
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2, 3, 4, 5)
    assert db.schema_version() == 5
    monkeypatch.setattr(migrations_module, "MIGRATIONS", (*v1_to_v5, broken))
    with pytest.raises(ConfigurationError):
        db.migrate()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real)
    # 台账与 v5 表原样保留；v6 DDL 无半版残留。
    assert db.schema_version() == 5
    assert [row[0] for row in _ledger(db_path)] == [1, 2, 3, 4, 5]
    assert "partial_v6_table" not in _tables(db_path)
    assert not (_NEW_TABLES & _tables(db_path))
    # 修复注册表后干净升级到当前版本（v6/v7/v8）。
    assert db.migrate() == (6, 7, 8)
    assert db.schema_version() == 8
    assert _NEW_TABLES <= _tables(db_path)
    assert "intake_sessions" in _tables(db_path)
    assert "partial_v6_table" not in _tables(db_path)


def test_v6_checksum_drift_fails_closed(db_path, monkeypatch) -> None:
    """台账已登记 version 6 后再运行改动过的 version 6 → checksum_drift。"""
    real = get_migrations()
    db = SQLiteDatabase(db_path)
    db.migrate()
    ledger = _ledger(db_path)
    assert ledger[5][0] == 6
    drifted = type(real[5])(
        version=6,
        name=_V6_NAME,
        statements=(real[5].statements[0] + " -- drift", *real[5].statements[1:]),
    )
    monkeypatch.setattr(migrations_module, "MIGRATIONS", (*real[:5], drifted, real[6], real[7]))
    with pytest.raises(ConfigurationError) as exc:
        db.migrate()
    assert exc.value.details["reason"] == "checksum_drift"
    assert exc.value.details["version"] == 6
