"""SQLite migration 11（S5-01B）统一库存流水/余额缓存与采购成本 schema 测试。

覆盖（真实 tmp_path SQLite + 显式迁移；确定性小规模正反例，无 fuzz）：

- 注册表：migration 11 名称固定 ``create-inventory-ledger-and-purchase-cost`` 且
  只做一次尾部追加；历史 migration 1–10 名称/checksum/语句继续冻结（重建校验）。
- fresh 0→11：整批应用、幂等重跑、schema_version、inventory_operations /
  inventory_movements / inventory_balances / purchase_cost_records 结构（列形状/
  单列主键/外键/唯一索引）、append-only 与 no-delete trigger、integrity 与
  foreign_key_check。
- 数值列约束：数量与 CLP 为 SQLite INTEGER（STRICT 存储）；文本/浮点/NULL/负数
  在数据库层被拒（bool 由 Repository/合同层在绑定前以类型检查拒绝——SQLite 无法
  在存储层区分 bool(1) 与 int(1)，本文件相应只断言 DB 能拒的形态）。
- 既有 SKU backfill：v10 时代已存在的 sku_assignments 在 v11 应用时确定性建立
  INITIAL=0 开户（operation/movement/balance 三行一套，时间 = 各自 assigned_at/
  created_at，不依赖迁移执行时钟）；重复 migrate 不重复生成。
- 未来 SKU trigger：v11 之后每次 sku_assignments INSERT 在同一 SQLite 事务自动
  开户；事务回滚时开户行随之回滚。
- 类型-方向/参考对/身份/时间形状/未知 token 的非法行矩阵与 FK/不可变 trigger。
- v11 故障整批回滚与 checksum 漂移 fail-closed。

本文件只用 tmp_path SQLite 与标准库；不读取或写入任何正式 data root / workspace /
state / secrets / 日志。
"""

from __future__ import annotations

import sqlite3

import pytest

from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.infrastructure.sqlite import SQLiteDatabase, get_migrations
from commerce_ops.infrastructure.sqlite import migrations as migrations_module
from commerce_ops.infrastructure.sqlite.migrations import SchemaMigration

_FIXED_TS = "2026-01-01T00:00:00.000000+00:00"
_LATER_TS = "2026-01-02T00:00:00.000000+00:00"
_HEX64 = "1eb2c388e0c16bfaf65f9073e14ab237a24b35aece35a689fe90d7ad7a4269e8"

_V11_NAME = "create-inventory-ledger-and-purchase-cost"

_OPERATION_TABLE = "inventory_operations"
_MOVEMENT_TABLE = "inventory_movements"
_BALANCE_TABLE = "inventory_balances"
_COST_TABLE = "purchase_cost_records"
_SKU_TABLE = "sku_assignments"

_INVENTORY_TABLES = {
    _OPERATION_TABLE,
    _MOVEMENT_TABLE,
    _BALANCE_TABLE,
    _COST_TABLE,
}
# v11 新增/开户 trigger（既有 1–10 的 trigger 断言由其它 schema 测试文件维护）。
_V11_TRIGGERS = frozenset(
    {
        "inventory_operations_no_update",
        "inventory_operations_no_delete",
        "inventory_movements_no_update",
        "inventory_movements_no_delete",
        "inventory_balances_no_delete",
        "purchase_cost_records_no_update",
        "purchase_cost_records_no_delete",
        "sku_assignments_open_inventory_ledger",
    }
)

_OPERATION_COLUMNS = (
    "operation_id",
    "kind",
    "idempotency_key",
    "request_fingerprint",
    "occurred_at",
)
_MOVEMENT_COLUMNS = (
    "movement_id",
    "operation_id",
    "internal_sku",
    "movement_type",
    "quantity_delta",
    "resulting_balance",
    "reason",
    "actor_id",
    "idempotency_key",
    "occurred_at",
    "reference_type",
    "reference_id",
)
_BALANCE_COLUMNS = (
    "internal_sku",
    "on_hand",
    "revision",
    "updated_at",
)
_COST_COLUMNS = (
    "cost_record_id",
    "internal_sku",
    "amount",
    "currency",
    "effective_at",
    "recorded_by",
    "reason",
    "created_at",
    "receipt_reference",
    "set_as_current",
)


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "inventory.db")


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


def _count(path: str, table: str) -> int:
    conn = _raw(path)
    try:
        row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0])


def _table_columns(path: str, table: str) -> list[tuple[str, str, bool, int]]:
    conn = _raw(path)
    try:
        rows = conn.execute(f"PRAGMA table_info({table!r})").fetchall()
        return [(str(r[1]), str(r[2]), bool(r[3]), int(r[5])) for r in rows]
    finally:
        conn.close()


def _index_column_sets(path: str, table: str) -> set[tuple[str, ...]]:
    """返回表上每个索引（含 PK/UNIQUE 自动索引）的列元组集合。"""
    conn = _raw(path)
    try:
        indexes = conn.execute(f"PRAGMA index_list({table!r})").fetchall()
        result: set[tuple[str, ...]] = set()
        for index in indexes:
            columns = conn.execute(f"PRAGMA index_info({index[1]!r})").fetchall()
            result.add(tuple(str(row[2]) for row in columns))
        return result
    finally:
        conn.close()


def _seed_sku(path: str, internal_sku: str, *, created_at: str = _FIXED_TS) -> None:
    """注册一个合成 SKU（allocation + assignment 同事务；v11 后自动开户）。"""
    conn = _raw(path, foreign_keys=True)
    try:
        with conn:
            conn.execute(
                "INSERT INTO sku_product_allocations"
                " (product_id, product_key, product_type_key, category_code,"
                "  product_number, legacy_key, created_at)"
                " VALUES (?, ?, ?, ?, 1, 0, ?)",
                (f"prod-{internal_sku}", f"pkey-{internal_sku}",
                 f"type-{internal_sku}", "ZZZZ", created_at),
            )
            conn.execute(
                "INSERT INTO sku_assignments"
                " (internal_sku, product_id, variant_id, variant_key,"
                "  variant_legacy_key, basis_json, created_at)"
                " VALUES (?, ?, ?, ?, 0, '{}', ?)",
                (internal_sku, f"prod-{internal_sku}", f"var-{internal_sku}",
                 f"vkey-{internal_sku}", created_at),
            )
    finally:
        conn.close()


def _insert(conn: sqlite3.Connection, table: str, row: dict[str, object]) -> None:
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
        tuple(row.values()),
    )


# ------------------------------------------------------------ 注册表（version 11 尾部）


def test_migration_11_registry_tail_is_contiguous_and_frozen() -> None:
    registered = get_migrations()
    assert registered  # 注册表非空（至少含 v1..v11）。
    # 版本从 1 起连续尾部追加 1..N：当前全局最新版本 = 版本数 N（不硬编码 11），
    # 兼容后续只追加新版本（v11 无需再假定自己是全局末尾）。
    assert [migration.version for migration in registered] == list(
        range(1, len(registered) + 1)
    )
    assert len({migration.name for migration in registered}) == len(registered)
    # v11 按连续索引 position-1 == 10 精确命中；后续版本只允许在其后追加、不改写。
    assert registered[10].version == 11
    assert registered[10].name == _V11_NAME
    # 既有 1–10 名称冻结（v11 只做一次尾部追加，前 10 版不被改写）。
    assert registered[0].name == "create-mutation-journal-and-product-revisions"
    assert registered[3].name == "create-sku-registry"
    assert registered[9].name == "enable-independent-media-mutations"
    # checksum 只由语句决定：同语句重建得到的 checksum 与注册表一致（稳定性契约）。
    rebuilt = tuple(
        SchemaMigration(version=m.version, name=m.name, statements=m.statements)
        for m in registered
    )
    assert [r.checksum for r in rebuilt] == [m.checksum for m in registered]


def test_migration_11_statements_cover_tables_backfill_and_trigger() -> None:
    migration = get_migrations()[10]
    assert migration.name == _V11_NAME
    text = "\n".join(migration.statements)
    for fragment in (
        "CREATE TABLE inventory_operations",
        "CREATE TABLE inventory_movements",
        "CREATE TABLE inventory_balances",
        "CREATE TABLE purchase_cost_records",
        "CREATE TRIGGER inventory_movements_no_update",
        "CREATE TRIGGER inventory_movements_no_delete",
        "CREATE TRIGGER inventory_balances_no_delete",
        "CREATE TRIGGER purchase_cost_records_no_update",
        "CREATE TRIGGER purchase_cost_records_no_delete",
        "CREATE TRIGGER sku_assignments_open_inventory_ledger",
    ):
        assert fragment in text, fragment
    # 历史 migration 1-10 冻结：名称与 checksum 与注册表一致。
    for index, historical in enumerate(get_migrations()[:10]):
        rebuilt = type(historical)(
            version=historical.version,
            name=historical.name,
            statements=historical.statements,
        )
        assert rebuilt.checksum == historical.checksum, index


# ------------------------------------------------------------ fresh 0→11


def test_fresh_migrate_applies_through_v11_and_is_idempotent(db_path) -> None:
    # 全局最新版本由注册表派生（1..latest 连续追加），不硬编码 11，兼容后续只追加。
    latest = len(get_migrations())
    database = SQLiteDatabase(db_path)
    assert database.schema_version() == 0
    assert database.migrate() == tuple(range(1, latest + 1))
    assert database.schema_version() == latest
    assert _INVENTORY_TABLES <= _tables(db_path)
    assert _V11_TRIGGERS <= _triggers(db_path)
    # 无临时表残留。
    assert {
        name for name in _tables(db_path)
        if name.endswith("_old") or name.endswith("_new")
    } == set()
    assert database.integrity_check()[0].detail == "ok"
    assert database.foreign_key_check() == ()
    # 幂等重跑：版本台账保证不重复执行、不重复生成任何流水。
    assert database.migrate() == ()
    assert len(_ledger(db_path)) == latest
    assert _count(db_path, _OPERATION_TABLE) == 0
    assert _count(db_path, _MOVEMENT_TABLE) == 0
    assert _count(db_path, _BALANCE_TABLE) == 0
    assert _count(db_path, _COST_TABLE) == 0


def test_inventory_table_column_shapes_pk_and_types(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    operations = _table_columns(db_path, _OPERATION_TABLE)
    movements = _table_columns(db_path, _MOVEMENT_TABLE)
    balances = _table_columns(db_path, _BALANCE_TABLE)
    costs = _table_columns(db_path, _COST_TABLE)
    assert [column[0] for column in operations] == list(_OPERATION_COLUMNS)
    assert [column[0] for column in movements] == list(_MOVEMENT_COLUMNS)
    assert [column[0] for column in balances] == list(_BALANCE_COLUMNS)
    assert [column[0] for column in costs] == list(_COST_COLUMNS)
    # 每张表恰好一个单列主键。
    assert [column[3] for column in operations] == [1, 0, 0, 0, 0]
    assert [column[3] for column in movements] == [1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
    assert [column[3] for column in balances] == [1, 0, 0, 0]
    assert [column[3] for column in costs] == [1, 0, 0, 0, 0, 0, 0, 0, 0, 0]
    # 全部列 NOT NULL，例外：movement.reference_type/reference_id 与
    # cost.receipt_reference 为可空 TEXT（可选来源单据）。
    nullable = {
        (_MOVEMENT_TABLE, "reference_type"),
        (_MOVEMENT_TABLE, "reference_id"),
        (_COST_TABLE, "receipt_reference"),
    }
    for table, columns in (
        (_OPERATION_TABLE, operations),
        (_MOVEMENT_TABLE, movements),
        (_BALANCE_TABLE, balances),
        (_COST_TABLE, costs),
    ):
        for name, _, notnull, _ in columns:
            if (table, name) in nullable:
                assert notnull is False, (table, name)
            else:
                assert notnull is True, (table, name)
    # 数量与金额列声明的存储类型为 INTEGER（STRICT 表，文本/浮点/NULL 被列类型拒绝）。
    numeric_columns = {
        (_MOVEMENT_TABLE, "quantity_delta"),
        (_MOVEMENT_TABLE, "resulting_balance"),
        (_BALANCE_TABLE, "on_hand"),
        (_BALANCE_TABLE, "revision"),
        (_COST_TABLE, "amount"),
        (_COST_TABLE, "set_as_current"),
    }
    for table, columns in (
        (_MOVEMENT_TABLE, movements),
        (_BALANCE_TABLE, balances),
        (_COST_TABLE, costs),
    ):
        for name, declared, _, _ in columns:
            if (table, name) in numeric_columns:
                assert declared == "INTEGER", (table, name)


def test_inventory_fk_references_sku_assignments_and_operations(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        movements_fks = conn.execute(
            f"PRAGMA foreign_key_list({_MOVEMENT_TABLE})"
        ).fetchall()
        balance_fks = conn.execute(
            f"PRAGMA foreign_key_list({_BALANCE_TABLE})"
        ).fetchall()
        cost_fks = conn.execute(f"PRAGMA foreign_key_list({_COST_TABLE})").fetchall()
        operation_fks = conn.execute(
            f"PRAGMA foreign_key_list({_OPERATION_TABLE})"
        ).fetchall()
    finally:
        conn.close()
    # operation 行无外键；movements -> operations + sku_assignments；
    # balances / costs -> sku_assignments（全部 NO ACTION，无级联清理）。
    assert operation_fks == []
    assert sorted(tuple(fk[2:5]) for fk in movements_fks) == [
        ("inventory_operations", "operation_id", "operation_id"),
        ("sku_assignments", "internal_sku", "internal_sku"),
    ]
    assert all(str(fk[5]).upper() == "NO ACTION" for fk in movements_fks)
    assert [tuple(fk[2:5]) for fk in balance_fks] == [
        ("sku_assignments", "internal_sku", "internal_sku"),
    ]
    assert all(str(fk[5]).upper() == "NO ACTION" for fk in balance_fks)
    assert [tuple(fk[2:5]) for fk in cost_fks] == [
        ("sku_assignments", "internal_sku", "internal_sku"),
    ]
    assert all(str(fk[5]).upper() == "NO ACTION" for fk in cost_fks)


def test_inventory_unique_indexes(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    assert _index_column_sets(db_path, _OPERATION_TABLE) == {
        ("operation_id",),
        ("idempotency_key",),
    }
    assert _index_column_sets(db_path, _MOVEMENT_TABLE) == {("movement_id",)}
    assert _index_column_sets(db_path, _BALANCE_TABLE) == {("internal_sku",)}
    assert _index_column_sets(db_path, _COST_TABLE) == {("cost_record_id",)}


# ------------------------------------------------------------ 既有 SKU backfill


def test_v10_era_skus_are_backfilled_at_v11_with_assignment_time(db_path, monkeypatch) -> None:
    """v10 时代已存在的 sku_assignments：v11 应用时确定性建立 INITIAL=0 开户。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:10])
    db = SQLiteDatabase(db_path)
    assert db.migrate() == tuple(range(1, 11))
    assert db.schema_version() == 10
    _seed_sku(db_path, "SKU-A", created_at=_FIXED_TS)
    _seed_sku(db_path, "SKU-B", created_at=_LATER_TS)
    assert _count(db_path, _SKU_TABLE) == 2
    # 升级版软件一次同时应用缺失的 11..latest（v11 为既有 2 个 SKU backfill；
    # 更靠后的只追加版本不回放历史、不新增库存行）。
    latest = len(real)
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real)
    assert db.migrate() == tuple(range(11, latest + 1))
    assert db.schema_version() == latest
    assert _count(db_path, _OPERATION_TABLE) == 2
    assert _count(db_path, _MOVEMENT_TABLE) == 2
    assert _count(db_path, _BALANCE_TABLE) == 2
    # 重复 migrate 幂等：不重复生成任何流水/余额。
    assert db.migrate() == ()
    assert _count(db_path, _OPERATION_TABLE) == 2
    assert _count(db_path, _MOVEMENT_TABLE) == 2
    assert _count(db_path, _BALANCE_TABLE) == 2
    # 时间 = 各自 assigned_at/created_at（不依赖迁移执行时钟）。
    conn = _raw(db_path)
    try:
        rows = conn.execute(
            "SELECT m.internal_sku, m.movement_type, m.quantity_delta,"
            " m.resulting_balance, m.occurred_at, m.reason, m.actor_id,"
            " b.on_hand, b.revision, b.updated_at, o.idempotency_key, o.kind"
            " FROM inventory_movements AS m"
            " JOIN inventory_operations AS o ON o.operation_id = m.operation_id"
            " JOIN inventory_balances AS b ON b.internal_sku = m.internal_sku"
            " ORDER BY m.internal_sku"
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 2
    by_sku = {str(row[0]): row for row in rows}
    for sku, at in (("SKU-A", _FIXED_TS), ("SKU-B", _LATER_TS)):
        row = by_sku[sku]
        assert tuple(row[1:5]) == ("initial", 0, 0, at)
        assert str(row[5]) != ""
        assert str(row[6]) == "system:product-apply"
        assert tuple(row[7:10]) == (0, 1, at)
        assert str(row[10]) == f"inv-op-initial-{sku}"
        assert str(row[11]) == "adjustment"
    # 开户后余额与流水可被严格读取（余额缓存一致性）。
    assert db.foreign_key_check() == ()


# ------------------------------------------------------------ 未来 SKU trigger


def test_trigger_opens_future_skus_in_same_transaction(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    _seed_sku(db_path, "SKU-NEW", created_at=_LATER_TS)
    assert _count(db_path, _OPERATION_TABLE) == 1
    assert _count(db_path, _MOVEMENT_TABLE) == 1
    assert _count(db_path, _BALANCE_TABLE) == 1
    conn = _raw(db_path)
    try:
        movement = conn.execute(
            "SELECT m.movement_id, m.operation_id, m.internal_sku, m.movement_type,"
            " m.quantity_delta, m.resulting_balance, m.occurred_at,"
            " b.on_hand, b.revision, b.updated_at"
            " FROM inventory_movements AS m"
            " JOIN inventory_balances AS b ON b.internal_sku = m.internal_sku"
        ).fetchone()
    finally:
        conn.close()
    assert movement is not None
    assert tuple(movement[1:6]) == (
        "inv-op-initial-SKU-NEW",
        "SKU-NEW",
        "initial",
        0,
        0,
    )
    assert tuple(movement[6:10]) == (_LATER_TS, 0, 1, _LATER_TS)


def test_trigger_rows_roll_back_with_the_assignment_transaction(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO sku_product_allocations"
            " (product_id, product_key, product_type_key, category_code,"
            "  product_number, legacy_key, created_at)"
            " VALUES ('p-x', 'pk-x', 't-x', 'ZZZZ', 1, 0, ?)",
            (_FIXED_TS,),
        )
        conn.execute(
            "INSERT INTO sku_assignments"
            " (internal_sku, product_id, variant_id, variant_key,"
            "  variant_legacy_key, basis_json, created_at)"
            " VALUES ('SKU-X', 'p-x', 'v-x', 'vk-x', 0, '{}', ?)",
            (_FIXED_TS,),
        )
        # 同一事务回滚：开户三行必须随 assignment 一同消失。
        conn.execute("ROLLBACK")
    finally:
        conn.close()
    assert _count(db_path, _SKU_TABLE) == 0
    assert _count(db_path, _OPERATION_TABLE) == 0
    assert _count(db_path, _MOVEMENT_TABLE) == 0
    assert _count(db_path, _BALANCE_TABLE) == 0


def test_trigger_idempotent_across_many_skus_and_unique_ids(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    for index in range(3):
        _seed_sku(db_path, f"SKU-{index}")
    assert _count(db_path, _OPERATION_TABLE) == 3
    conn = _raw(db_path)
    try:
        assert conn.execute(
            "SELECT count(DISTINCT operation_id) FROM inventory_operations"
        ).fetchone()[0] == 3
        assert conn.execute(
            "SELECT count(DISTINCT idempotency_key) FROM inventory_operations"
        ).fetchone()[0] == 3
        assert conn.execute(
            "SELECT count(DISTINCT movement_id) FROM inventory_movements"
        ).fetchone()[0] == 3
    finally:
        conn.close()


# ------------------------------------------------------------ FK / 不可变 / 非法行


def test_inventory_fk_rejects_orphan_references(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    _seed_sku(db_path, "SKU-A")
    conn = _raw(db_path, foreign_keys=True)
    try:
        movement = {
            "movement_id": "mv-orphan-op",
            "operation_id": "op-does-not-exist",
            "internal_sku": "SKU-A",
            "movement_type": "receipt",
            "quantity_delta": 1,
            "resulting_balance": 1,
            "reason": "r",
            "actor_id": "alice",
            "idempotency_key": "k",
            "occurred_at": _FIXED_TS,
            "reference_type": None,
            "reference_id": None,
        }
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _MOVEMENT_TABLE, movement)
        movement["movement_id"] = "mv-orphan-sku"
        movement["operation_id"] = "inv-op-initial-SKU-A"
        movement["internal_sku"] = "SKU-NOPE"
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _MOVEMENT_TABLE, movement)
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _BALANCE_TABLE,
                {"internal_sku": "SKU-NOPE", "on_hand": 0, "revision": 1,
                 "updated_at": _FIXED_TS},
            )
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _COST_TABLE,
                {"cost_record_id": "c-1", "internal_sku": "SKU-NOPE", "amount": 10,
                 "currency": "CLP", "effective_at": _FIXED_TS, "recorded_by": "alice",
                 "reason": "r", "created_at": _FIXED_TS, "receipt_reference": None,
                 "set_as_current": 0},
            )
    finally:
        conn.close()
    assert _count(db_path, _MOVEMENT_TABLE) == 1  # 只保留 trigger 自动开户行
    assert _count(db_path, _BALANCE_TABLE) == 1
    assert _count(db_path, _COST_TABLE) == 0


def test_inventory_rows_append_only_via_triggers(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    _seed_sku(db_path, "SKU-A")
    # 合法补一条同 SKU/同 op 的 receipt 与一条成本行（验证 trigger 需要被触及的行；
    # 数量守恒由 Repository 维护，此处只验证 trigger）。
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(
            conn,
            _COST_TABLE,
            _valid_cost_row(),
        )
        _insert(
            conn,
            _MOVEMENT_TABLE,
            {"movement_id": "mv-extra", "operation_id": "inv-op-initial-SKU-A",
             "internal_sku": "SKU-A", "movement_type": "receipt",
             "quantity_delta": 1, "resulting_balance": 1, "reason": "r",
             "actor_id": "alice", "idempotency_key": "inv-op-initial-SKU-A",
             "occurred_at": _FIXED_TS, "reference_type": None, "reference_id": None},
        )
    finally:
        conn.close()
    # movements / operations / costs：UPDATE 与 DELETE 一律被 trigger 拒绝；
    # balances：DELETE 被拒绝但受控 UPDATE（Repository CAS）合法。
    conn = _raw(db_path, foreign_keys=True)
    try:
        for statement in (
            f"UPDATE {_MOVEMENT_TABLE} SET quantity_delta = 5 WHERE movement_id = 'mv-extra'",
            f"DELETE FROM {_MOVEMENT_TABLE} WHERE movement_id = 'mv-extra'",
            f"UPDATE {_OPERATION_TABLE} SET kind = 'stocktake'",
            f"DELETE FROM {_OPERATION_TABLE}",
            f"DELETE FROM {_BALANCE_TABLE}",
            f"UPDATE {_COST_TABLE} SET amount = 1",
            f"DELETE FROM {_COST_TABLE}",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(statement)
        conn.execute(
            f"UPDATE {_BALANCE_TABLE} SET on_hand = 0, revision = 2,"
            " updated_at = ? WHERE internal_sku = 'SKU-A'",
            (_FIXED_TS,),
        )
    finally:
        conn.close()
    assert _count(db_path, _MOVEMENT_TABLE) == 2
    assert _count(db_path, _BALANCE_TABLE) == 1


def _valid_operation_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "operation_id": "op-1",
        "kind": "adjustment",
        "idempotency_key": "idem-op-1",
        "request_fingerprint": _HEX64,
        "occurred_at": _FIXED_TS,
    }
    row.update(overrides)
    return row


def _valid_movement_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "movement_id": "mv-1",
        "operation_id": "op-1",
        "internal_sku": "SKU-A",
        "movement_type": "receipt",
        "quantity_delta": 5,
        "resulting_balance": 5,
        "reason": "入库 GRN-1",
        "actor_id": "alice",
        "idempotency_key": "idem-op-1",
        "occurred_at": _FIXED_TS,
        "reference_type": "goods.receipt",
        "reference_id": "GRN-1",
    }
    row.update(overrides)
    return row


def _valid_balance_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "internal_sku": "SKU-A",
        "on_hand": 5,
        "revision": 1,
        "updated_at": _FIXED_TS,
    }
    row.update(overrides)
    return row


def _valid_cost_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "cost_record_id": "c-1",
        "internal_sku": "SKU-A",
        "amount": 5000,
        "currency": "CLP",
        "effective_at": _FIXED_TS,
        "recorded_by": "alice",
        "reason": "进货成本",
        "created_at": _FIXED_TS,
        "receipt_reference": "GRN-1",
        "set_as_current": 1,
    }
    row.update(overrides)
    return row


_ILLEGAL_OPERATION_ROWS: list[tuple[str, dict[str, object]]] = [
    ("empty_operation_id", {"operation_id": ""}),
    ("space_operation_id", {"operation_id": "op 1"}),
    ("control_operation_id", {"operation_id": "op\n1"}),
    ("unknown_kind", {"kind": "channel"}),
    ("empty_kind", {"kind": ""}),
    ("empty_idempotency_key", {"idempotency_key": ""}),
    ("short_fingerprint", {"request_fingerprint": "a" * 63}),
    ("uppercase_fingerprint", {"request_fingerprint": "A" * 64}),
    ("nonhex_fingerprint", {"request_fingerprint": "g" + "a" * 63}),
    ("empty_fingerprint", {"request_fingerprint": ""}),
    ("naive_occurred_at", {"occurred_at": "2026-01-01T00:00:00.000000"}),
    ("space_occurred_at", {"occurred_at": "2026-01-01T00:00:00.000000 +00:00"}),
]

_ILLEGAL_MOVEMENT_ROWS: list[tuple[str, dict[str, object]]] = [
    ("empty_movement_id", {"movement_id": ""}),
    ("space_movement_id", {"movement_id": "mv 1"}),
    ("unknown_movement_type", {"movement_type": "sale_out"}),
    ("empty_movement_type", {"movement_type": ""}),
    ("text_quantity", {"quantity_delta": "abc"}),
    ("real_quantity", {"quantity_delta": 1.5}),
    ("null_quantity", {"quantity_delta": None}),
    ("text_resulting", {"resulting_balance": "abc"}),
    ("real_resulting", {"resulting_balance": 1.5}),
    ("negative_resulting", {"resulting_balance": -1}),
    ("receipt_zero_delta", {"movement_type": "receipt", "quantity_delta": 0,
                            "resulting_balance": 5}),
    ("receipt_negative_delta", {"movement_type": "receipt", "quantity_delta": -1,
                                "resulting_balance": 5}),
    ("initial_nonzero", {"movement_type": "initial", "quantity_delta": 1,
                         "resulting_balance": 1}),
    ("reclassify_out_positive", {"movement_type": "sku_reclassify_out",
                                 "quantity_delta": 1, "resulting_balance": 5}),
    ("reclassify_in_negative", {"movement_type": "sku_reclassify_in",
                                "quantity_delta": -1, "resulting_balance": 5}),
    ("empty_reason", {"reason": ""}),
    ("empty_actor_id", {"actor_id": ""}),
    ("space_actor_id", {"actor_id": "alice bob"}),
    ("empty_idempotency_key", {"idempotency_key": ""}),
    ("space_idempotency_key", {"idempotency_key": "idem op"}),
    ("naive_occurred_at", {"occurred_at": "2026-01-01 00:00:00"}),
    ("reference_type_without_id", {"reference_type": "goods.receipt",
                                   "reference_id": None}),
    ("reference_id_without_type", {"reference_id": "GRN-1", "reference_type": None}),
    ("space_reference_type", {"reference_type": "goods receipt",
                              "reference_id": "GRN-1"}),
]

_ILLEGAL_BALANCE_ROWS: list[tuple[str, dict[str, object]]] = [
    ("text_on_hand", {"on_hand": "abc"}),
    ("real_on_hand", {"on_hand": 1.5}),
    ("negative_on_hand", {"on_hand": -1}),
    ("zero_revision", {"revision": 0}),
    ("negative_revision", {"revision": -1}),
    ("text_revision", {"revision": "abc"}),
    ("real_revision", {"revision": 1.5}),
    ("naive_updated_at", {"updated_at": "2026-01-01T00:00:00"}),
]

_ILLEGAL_COST_ROWS: list[tuple[str, dict[str, object]]] = [
    ("empty_cost_record_id", {"cost_record_id": ""}),
    ("space_cost_record_id", {"cost_record_id": "c 1"}),
    ("zero_amount", {"amount": 0}),
    ("negative_amount", {"amount": -500}),
    ("text_amount", {"amount": "abc"}),
    ("real_amount", {"amount": 5000.5}),
    ("null_amount", {"amount": None}),
    ("unknown_currency", {"currency": "USD"}),
    ("empty_currency", {"currency": ""}),
    ("space_currency", {"currency": " CLP"}),
    ("empty_recorded_by", {"recorded_by": ""}),
    ("space_recorded_by", {"recorded_by": "alice bob"}),
    ("empty_reason", {"reason": ""}),
    ("bad_current_marker", {"set_as_current": 2}),
    ("negative_current_marker", {"set_as_current": -1}),
    ("real_current_marker", {"set_as_current": 1.5}),
    ("naive_created_at", {"created_at": "2026-01-01T00:00:00"}),
    ("naive_effective_at", {"effective_at": "2026-01-01T00:00:00"}),
]


@pytest.mark.parametrize(("case_id", "overrides"), _ILLEGAL_OPERATION_ROWS)
def test_inventory_operations_reject_illegal_rows(
    db_path, case_id: str, overrides: dict[str, object]
) -> None:
    del case_id
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _OPERATION_TABLE, _valid_operation_row(**overrides))
    finally:
        conn.close()
    assert _count(db_path, _OPERATION_TABLE) == 0


@pytest.mark.parametrize(("case_id", "overrides"), _ILLEGAL_MOVEMENT_ROWS)
def test_inventory_movements_reject_illegal_rows(
    db_path, case_id: str, overrides: dict[str, object]
) -> None:
    del case_id
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)  # 关闭外键：隔离验证表级 CHECK（不与 FK 抢先后）
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _MOVEMENT_TABLE, _valid_movement_row(**overrides))
    finally:
        conn.close()
    assert _count(db_path, _MOVEMENT_TABLE) == 0


@pytest.mark.parametrize(("case_id", "overrides"), _ILLEGAL_BALANCE_ROWS)
def test_inventory_balances_reject_illegal_rows(
    db_path, case_id: str, overrides: dict[str, object]
) -> None:
    del case_id
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _BALANCE_TABLE, _valid_balance_row(**overrides))
    finally:
        conn.close()
    assert _count(db_path, _BALANCE_TABLE) == 0


@pytest.mark.parametrize(("case_id", "overrides"), _ILLEGAL_COST_ROWS)
def test_purchase_cost_records_reject_illegal_rows(
    db_path, case_id: str, overrides: dict[str, object]
) -> None:
    del case_id
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _COST_TABLE, _valid_cost_row(**overrides))
    finally:
        conn.close()
    assert _count(db_path, _COST_TABLE) == 0


def test_inventory_operations_idempotency_key_is_globally_unique(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        _insert(conn, _OPERATION_TABLE, _valid_operation_row())
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _OPERATION_TABLE, _valid_operation_row(operation_id="op-2"))
        _insert(
            conn,
            _OPERATION_TABLE,
            _valid_operation_row(operation_id="op-3", idempotency_key="idem-op-3"),
        )
    finally:
        conn.close()
    assert _count(db_path, _OPERATION_TABLE) == 2


def test_sku_assignments_cannot_be_deleted_while_inventory_references_exist(
    db_path,
) -> None:
    SQLiteDatabase(db_path).migrate()
    _seed_sku(db_path, "SKU-A")
    conn = _raw(db_path, foreign_keys=True)
    try:
        # sku_assignments 本身不可变（trigger）——库存行不会因父行删除而孤儿化。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM sku_assignments WHERE internal_sku = 'SKU-A'")
    finally:
        conn.close()
    assert _count(db_path, _BALANCE_TABLE) == 1


# ------------------------------------------------------------ 升级与回滚


def test_v10_ledger_upgrades_cleanly_and_v11_rolls_back_as_whole_batch(
    db_path, monkeypatch
) -> None:
    """v11 失败整批回滚：v1-v10 的 DDL 与台账登记都不残留（半版不留）。"""
    real = get_migrations()
    broken_v11 = SchemaMigration(
        version=11,
        name=_V11_NAME,
        statements=(
            "CREATE TABLE partial_v11_table (v INTEGER)",
            "THIS IS NOT VALID SQL;",
        ),
    )
    monkeypatch.setattr(migrations_module, "MIGRATIONS", (*real[:10], broken_v11))
    db = SQLiteDatabase(db_path)
    with pytest.raises(ConfigurationError):
        db.migrate()
    assert "partial_v11_table" not in _tables(db_path)
    assert not (_INVENTORY_TABLES & _tables(db_path))
    assert _ledger(db_path) == []
    monkeypatch.undo()
    # 恢复真实注册表后一次完整迁移到当前全局最新版本（不残留半版状态）；
    # 全局版本与台账长度由注册表（1..latest 连续追加）派生，不硬编码 11。
    latest = len(real)
    assert db.migrate() == tuple(range(1, latest + 1))
    assert db.schema_version() == latest
    assert "partial_v11_table" not in _tables(db_path)
    assert _INVENTORY_TABLES <= _tables(db_path)
    assert [row[0] for row in _ledger(db_path)] == list(range(1, latest + 1))


def test_migrate_fails_closed_on_v11_checksum_drift(db_path) -> None:
    latest = len(get_migrations())
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    conn.execute(
        "UPDATE schema_migrations SET checksum = ? WHERE version = 11", ("d" * 64,)
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        SQLiteDatabase(db_path).migrate()
    # v11 漂移仍精确报告 version=11；台账长度按当前注册表（1..latest）验证。
    assert exc_info.value.details == {"reason": "checksum_drift", "version": 11}
    assert len(_ledger(db_path)) == latest
