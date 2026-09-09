"""SQLite migration 12（S5-02B）渠道占用/重分配/对账 schema 测试。

覆盖（真实 tmp_path SQLite + 显式迁移；确定性小规模正反例，无 fuzz）：

- 注册表：migration 12 名称固定 ``create-channel-allocations-and-reallocation`` 且
  只冻结在历史下标 11（不再假设它是全局尾版本）；历史 migration 1–11 名称/
  checksum/语句继续冻结（重建校验），当前完整版本序列由权威 get_migrations 派生。
- fresh：从空库整批应用到当前完整版本序列（由 get_migrations 派生）、幂等重跑，在
  最终 schema 上严格校验六张新表结构（列形状/主键/外键/唯一索引）、append-only
  trigger、integrity 与 foreign_key_check。
- migration 15 guarded delete：migration 12 建在三张 reallocation plan 表上的无条
  件 no-delete trigger 在最终 schema 被替换为 guarded delete——仅未启动
  （DRAFT/APPROVED）且从未入队任何 occupancy change 的计划可按子表到父表顺序在
  单事务内删除；执行态/终态/任何已留命令历史（occupancy_change_history 以
  operation_id 关联计划）的计划仍由数据库 fail-closed 拒绝；history 行只允许随未
  启动父计划一起移除，无单独清除审计推进历史的入口。
- 数值列约束：数量/下标为 SQLite INTEGER（STRICT 存储）；文本/浮点/NULL/负数在
  数据库层被拒（bool 由 Repository/合同层在绑定前以类型检查拒绝——SQLite 无法在
  存储层区分 bool(1) 与 int(1)，本文件相应只断言 DB 能拒的形态）。
- 状态/身份/形状非法行矩阵：未知枚举（change/plan/evidence writer_type）、零/负
  数量差、非法指纹形状、非法时间、参考对半缺、缓存 writer 指向非法状态等。
- 旧库升级：v11 时代库升到 v12 只追加缺失版本，不重复写、不回放历史；恢复到当前
  完整注册表后允许继续应用 v12 之后的已批准迁移到当前尾。
- v12 故障整批回滚与 checksum 漂移 fail-closed（沿用运行器语义；漂移测试只构造
  v12 及其历史前缀，避免未来尾迁移掩盖目标断言）。

本文件只用 tmp_path SQLite 与标准库；不读取或写入任何正式 data root /
workspace / state / secrets / 日志。
"""

from __future__ import annotations

import sqlite3

import pytest

from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.infrastructure.sqlite import SQLiteDatabase, get_migrations
from commerce_ops.infrastructure.sqlite import migrations as migrations_module
from commerce_ops.infrastructure.sqlite.migrations import SchemaMigration

_FIXED_TS = "2026-01-01T00:00:00.000000+00:00"
_HEX64 = "1eb2c388e0c16bfaf65f9073e14ab237a24b35aece35a689fe90d7ad7a4269e8"

_V12_NAME = "create-channel-allocations-and-reallocation"

_ALLOCATION_TABLE = "channel_allocations"
_CHANGE_HISTORY_TABLE = "occupancy_change_history"
_PLAN_TABLE = "reallocation_plans"
_STEP_TABLE = "reallocation_plan_steps"
_PLAN_HISTORY_TABLE = "reallocation_plan_history"
_EVIDENCE_TABLE = "reconcile_evidence"

_V12_TABLES = {
    _ALLOCATION_TABLE,
    _CHANGE_HISTORY_TABLE,
    _PLAN_TABLE,
    _STEP_TABLE,
    _PLAN_HISTORY_TABLE,
    _EVIDENCE_TABLE,
}
# v12 新增 trigger（既有 1–11 的 trigger 断言由其它 schema 测试文件维护）。
_V12_TRIGGERS = frozenset(
    {
        "channel_allocations_no_delete",
        "occupancy_change_history_no_update",
        "occupancy_change_history_no_delete",
        "reallocation_plans_no_delete",
        "reallocation_plan_steps_no_update",
        "reallocation_plan_steps_no_delete",
        "reallocation_plan_history_no_update",
        "reallocation_plan_history_no_delete",
        "reconcile_evidence_no_update",
        "reconcile_evidence_no_delete",
    }
)

# migration 15 把下面三个无条件 no-delete trigger 替换为 guarded delete（仅未启动
# 且无 occupancy_change_history 的计划可删），最终 schema 中旧名不再存在。
_V15_REPLACED_PLAN_TRIGGERS = frozenset(
    {
        "reallocation_plans_no_delete",
        "reallocation_plan_steps_no_delete",
        "reallocation_plan_history_no_delete",
    }
)
_V15_GUARDED_DELETE_TRIGGERS = frozenset(
    {
        "reallocation_plans_guarded_delete",
        "reallocation_plan_steps_guarded_delete",
        "reallocation_plan_history_guarded_delete",
    }
)

_ALLOCATION_COLUMNS = (
    "internal_sku",
    "channel_account_key",
    "confirmed_quantity",
    "unknown_exposure_quantity",
    "writer_type",
    "writer_id",
    "writer_state",
)
_CHANGE_HISTORY_COLUMNS = (
    "change_id",
    "status",
    "operation_id",
    "internal_sku",
    "channel_account_key",
    "quantity_delta",
    "confirmed_after",
    "unknown_after",
    "request_fingerprint",
)
_PLAN_COLUMNS = (
    "plan_id",
    "operation_id",
    "internal_sku",
    "status",
    "step_index",
    "content_fingerprint",
)
_STEP_COLUMNS = ("plan_id", "ordinal", "channel_account_key", "quantity_delta")
_PLAN_HISTORY_COLUMNS = (
    "plan_id",
    "status",
    "step_index",
    "channel_account_key",
    "confirmed_after",
    "unknown_after",
    "request_fingerprint",
)
_EVIDENCE_COLUMNS = (
    "reconcile_id",
    "internal_sku",
    "channel_account_key",
    "outcome",
    "reason",
    "actor_id",
    "occurred_at",
    "reference_type",
    "reference_id",
    "request_fingerprint",
)


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "allocation.db")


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


# ------------------------------------------------------------ 注册表（version 12 尾部）


def test_migration_12_registry_prefix_through_12_is_contiguous_and_frozen() -> None:
    """migration 12 是权威注册表中一个冻结的历史前缀成员（下标 11），不再假设它是
    全局尾版本：当前完整版本序列从 get_migrations 派生，v12 之后的已批准迁移可继续
    追加而 v12 的名称/checksum/位置不变。当前全局尾由 ``test_sqlite_database`` 负责。"""
    registered = get_migrations()
    # 权威注册表：1..current 连续、无重复、不重排。
    assert [migration.version for migration in registered] == list(
        range(1, len(registered) + 1)
    )
    assert len(registered) >= 12
    # v12 固定在历史下标 11（之后追加更晚迁移不改动 v12 位置）。
    assert registered[11].version == 12
    assert registered[11].name == _V12_NAME
    # v1-v11 名称冻结（尾部连续追加 v12，前 11 版不被改写）。
    assert registered[0].name == "create-mutation-journal-and-product-revisions"
    assert registered[3].name == "create-sku-registry"
    assert registered[10].name == "create-inventory-ledger-and-purchase-cost"
    # 通过 v12 的历史前缀名称唯一；checksum 只由语句决定，同语句重建即稳定（契约）。
    prefix = registered[:12]
    assert len({migration.name for migration in prefix}) == 12
    rebuilt = tuple(
        SchemaMigration(version=m.version, name=m.name, statements=m.statements)
        for m in prefix
    )
    assert [r.checksum for r in rebuilt] == [m.checksum for m in prefix]


def test_migration_12_statements_cover_tables_and_triggers() -> None:
    migration = get_migrations()[11]
    assert migration.name == _V12_NAME
    text = "\n".join(migration.statements)
    for fragment in (
        "CREATE TABLE channel_allocations",
        "CREATE TABLE occupancy_change_history",
        "CREATE TABLE reallocation_plans",
        "CREATE TABLE reallocation_plan_steps",
        "CREATE TABLE reallocation_plan_history",
        "CREATE TABLE reconcile_evidence",
        "CREATE TRIGGER occupancy_change_history_no_update",
        "CREATE TRIGGER occupancy_change_history_no_delete",
        "CREATE TRIGGER reallocation_plan_history_no_update",
        "CREATE TRIGGER reallocation_plan_history_no_delete",
        "CREATE TRIGGER reconcile_evidence_no_update",
        "CREATE TRIGGER reconcile_evidence_no_delete",
        "CREATE TRIGGER channel_allocations_no_delete",
    ):
        assert fragment in text, fragment
    # 历史 migration 1-11 冻结：名称与 checksum 与注册表一致。
    for index, historical in enumerate(get_migrations()[:11]):
        rebuilt = type(historical)(
            version=historical.version,
            name=historical.name,
            statements=historical.statements,
        )
        assert rebuilt.checksum == historical.checksum, index


# ------------------------------------------------------------ fresh 0→12


def test_fresh_migrate_applies_current_tail_with_v12_invariants(db_path) -> None:
    """空库上整批迁移到权威注册表派生的当前完整版本序列（不再冻结为以 v12 为全局
    尾），幂等重跑；v12 六张新表的结构/trigger/空表不变式在最终 schema 上仍成立。"""
    current = tuple(migration.version for migration in get_migrations())
    database = SQLiteDatabase(db_path)
    assert database.schema_version() == 0
    assert database.migrate() == current
    assert database.schema_version() == current[-1]
    assert _V12_TABLES <= _tables(db_path)
    # migration 12 其余 trigger 在最终 schema 保持；三张 plan 表的无条件 no-delete
    # 由 migration 15 替换为 guarded delete（仅未启动且无命令历史的计划可删）。
    assert _V12_TRIGGERS - _V15_REPLACED_PLAN_TRIGGERS <= _triggers(db_path)
    assert _V15_GUARDED_DELETE_TRIGGERS <= _triggers(db_path)
    assert not (_V15_REPLACED_PLAN_TRIGGERS & _triggers(db_path))
    # 无临时表残留。
    assert {
        name for name in _tables(db_path)
        if name.endswith("_old") or name.endswith("_new")
    } == set()
    assert database.integrity_check()[0].detail == "ok"
    assert database.foreign_key_check() == ()
    # 幂等重跑：版本台账保证不重复执行、不重复生成任何行。
    assert database.migrate() == ()
    assert len(_ledger(db_path)) == len(current)
    for table in _V12_TABLES:
        assert _count(db_path, table) == 0


def test_allocation_table_column_shapes_pk_and_types(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    expected = {
        _ALLOCATION_TABLE: _ALLOCATION_COLUMNS,
        _CHANGE_HISTORY_TABLE: _CHANGE_HISTORY_COLUMNS,
        _PLAN_TABLE: _PLAN_COLUMNS,
        _STEP_TABLE: _STEP_COLUMNS,
        _PLAN_HISTORY_TABLE: _PLAN_HISTORY_COLUMNS,
        _EVIDENCE_TABLE: _EVIDENCE_COLUMNS,
    }
    for table, columns in expected.items():
        assert [c[0] for c in _table_columns(db_path, table)] == list(columns), table
    # 数量/下标等数值列声明的存储类型为 INTEGER（STRICT 表，文本/浮点/NULL 被拒）。
    numeric_columns = {
        (_ALLOCATION_TABLE, "confirmed_quantity"),
        (_ALLOCATION_TABLE, "unknown_exposure_quantity"),
        (_CHANGE_HISTORY_TABLE, "quantity_delta"),
        (_CHANGE_HISTORY_TABLE, "confirmed_after"),
        (_CHANGE_HISTORY_TABLE, "unknown_after"),
        (_PLAN_TABLE, "step_index"),
        (_STEP_TABLE, "ordinal"),
        (_STEP_TABLE, "quantity_delta"),
        (_PLAN_HISTORY_TABLE, "step_index"),
    }
    for table, columns in expected.items():
        for name, declared, _, _ in _table_columns(db_path, table):
            if (table, name) in numeric_columns:
                assert declared == "INTEGER", (table, name)


def test_allocation_fk_references_and_unique_indexes(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        allocation_fks = conn.execute(
            f"PRAGMA foreign_key_list({_ALLOCATION_TABLE})"
        ).fetchall()
        change_fks = conn.execute(
            f"PRAGMA foreign_key_list({_CHANGE_HISTORY_TABLE})"
        ).fetchall()
        plan_fks = conn.execute(f"PRAGMA foreign_key_list({_PLAN_TABLE})").fetchall()
        step_fks = conn.execute(f"PRAGMA foreign_key_list({_STEP_TABLE})").fetchall()
        plan_history_fks = conn.execute(
            f"PRAGMA foreign_key_list({_PLAN_HISTORY_TABLE})"
        ).fetchall()
        evidence_fks = conn.execute(
            f"PRAGMA foreign_key_list({_EVIDENCE_TABLE})"
        ).fetchall()
    finally:
        conn.close()
    # 占用行/变更历史/计划/证据都引用不可变 sku_assignments；步骤引用 reallocation_plans。
    assert [tuple(fk[2:5]) for fk in allocation_fks] == [
        ("sku_assignments", "internal_sku", "internal_sku"),
    ]
    assert all(str(fk[5]).upper() == "NO ACTION" for fk in allocation_fks)
    assert [tuple(fk[2:5]) for fk in change_fks] == [
        ("sku_assignments", "internal_sku", "internal_sku"),
    ]
    assert [tuple(fk[2:5]) for fk in plan_fks] == [
        ("sku_assignments", "internal_sku", "internal_sku"),
    ]
    assert [tuple(fk[2:5]) for fk in step_fks] == [
        ("reallocation_plans", "plan_id", "plan_id"),
    ]
    assert all(str(fk[5]).upper() == "NO ACTION" for fk in step_fks)
    # plan 推进历史与 evidence 一样只带 internal_sku 外键（历史与缓存同事务写入，
    # 读侧以「缓存缺失 + 历史存在」判定孤儿并 fail-closed）。
    assert [tuple(fk[2:5]) for fk in plan_history_fks] == []
    assert [tuple(fk[2:5]) for fk in evidence_fks] == [
        ("sku_assignments", "internal_sku", "internal_sku"),
    ]
    # 唯一/主键索引形状。
    assert _index_column_sets(db_path, _ALLOCATION_TABLE) == {
        ("internal_sku", "channel_account_key"),
    }
    assert _index_column_sets(db_path, _CHANGE_HISTORY_TABLE) == {
        ("change_id", "status"),
    }
    assert _index_column_sets(db_path, _PLAN_TABLE) == {("plan_id",)}
    assert _index_column_sets(db_path, _STEP_TABLE) == {
        ("plan_id", "ordinal"),
        ("plan_id", "channel_account_key"),
    }
    assert _index_column_sets(db_path, _PLAN_HISTORY_TABLE) == {
        ("plan_id", "status", "step_index"),
    }
    assert _index_column_sets(db_path, _EVIDENCE_TABLE) == {("reconcile_id",)}


def test_allocation_history_and_evidence_are_append_only(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    _seed_sku(db_path, "SKU-A")
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(
            conn,
            _CHANGE_HISTORY_TABLE,
            {
                "change_id": "chg-1",
                "status": "draft",
                "operation_id": "op-1",
                "internal_sku": "SKU-A",
                "channel_account_key": "ml-1",
                "quantity_delta": 5,
                "confirmed_after": 0,
                "unknown_after": 0,
                "request_fingerprint": _HEX64,
            },
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"UPDATE {_CHANGE_HISTORY_TABLE} SET quantity_delta = 6"
                " WHERE change_id = 'chg-1'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"DELETE FROM {_CHANGE_HISTORY_TABLE} WHERE change_id = 'chg-1'"
            )
        _insert(
            conn,
            _EVIDENCE_TABLE,
            {
                "reconcile_id": "rec-1",
                "internal_sku": "SKU-A",
                "channel_account_key": "ml-1",
                "outcome": "confirmed",
                "reason": "reconciled",
                "actor_id": "alice",
                "occurred_at": _FIXED_TS,
                "request_fingerprint": _HEX64,
            },
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"UPDATE {_EVIDENCE_TABLE} SET outcome = 'unknown'"
                " WHERE reconcile_id = 'rec-1'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"DELETE FROM {_EVIDENCE_TABLE} WHERE reconcile_id = 'rec-1'")
        # 占用行不可删除；计划步骤不可改写。计划族（步骤/推进历史/缓存行）在最终
        # schema 受 migration 15 guarded delete 约束：把缓存行推进到终态
        # （succeeded）后，步骤/历史/缓存行删除一律被数据库拒绝（未启动计划可删的
        # 正向场景见下方 migration 15 专测）。
        _insert(
            conn,
            _ALLOCATION_TABLE,
            {
                "internal_sku": "SKU-A",
                "channel_account_key": "ml-1",
                "confirmed_quantity": 5,
                "unknown_exposure_quantity": 0,
                "writer_type": "change",
                "writer_id": "chg-1",
                "writer_state": "succeeded",
            },
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"DELETE FROM {_ALLOCATION_TABLE}"
                " WHERE internal_sku = 'SKU-A' AND channel_account_key = 'ml-1'"
            )
        _insert(
            conn,
            _PLAN_TABLE,
            {
                "plan_id": "plan-1",
                "operation_id": "op-plan-1",
                "internal_sku": "SKU-A",
                "status": "draft",
                "step_index": 0,
                "content_fingerprint": _HEX64,
            },
        )
        _insert(
            conn,
            _STEP_TABLE,
            {
                "plan_id": "plan-1",
                "ordinal": 0,
                "channel_account_key": "ml-1",
                "quantity_delta": -5,
            },
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"UPDATE {_STEP_TABLE} SET quantity_delta = -3 WHERE plan_id = 'plan-1'"
            )
        # 缓存状态推进到终态后计划族整体 fail-closed（guarded delete）。
        conn.execute(
            "UPDATE reallocation_plans SET status = 'succeeded' WHERE plan_id = 'plan-1'"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"DELETE FROM {_STEP_TABLE} WHERE plan_id = 'plan-1'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"DELETE FROM {_PLAN_TABLE} WHERE plan_id = 'plan-1'")
        # 计划推进历史不可改写；终态计划的历史行不可单独移除（无审计清理入口）。
        _insert(
            conn,
            _PLAN_HISTORY_TABLE,
            {
                "plan_id": "plan-1",
                "status": "succeeded",
                "step_index": 0,
                "channel_account_key": "ml-1",
                "confirmed_after": 2,
                "unknown_after": 0,
                "request_fingerprint": _HEX64,
            },
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"UPDATE {_PLAN_HISTORY_TABLE} SET step_index = 1"
                " WHERE plan_id = 'plan-1'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"DELETE FROM {_PLAN_HISTORY_TABLE} WHERE plan_id = 'plan-1'"
            )
    finally:
        conn.close()


# ------------------------------------------------------------ 非法行矩阵


@pytest.mark.parametrize(
    "row",
    [
        {"status": "queued_now"},            # 未知 change 状态
        {"status": "approved"},              # 越界 change 状态
        {"quantity_delta": 0},               # 零数量差
        {"confirmed_after": -1},             # 负数量快照
        {"unknown_after": -1},
        {"request_fingerprint": "not-a-fingerprint"},
        {"internal_sku": " "},               # 空白身份
        {"internal_sku": "SKU\nA"},          # 控制字符身份
        {"change_id": "chg 1"},              # 内部空白
        {"channel_account_key": ""},
    ],
)
def test_change_history_rejects_illegal_rows(db_path, row) -> None:
    SQLiteDatabase(db_path).migrate()
    _seed_sku(db_path, "SKU-A")
    conn = _raw(db_path, foreign_keys=True)
    try:
        base: dict[str, object] = {
            "change_id": "chg-1",
            "status": "draft",
            "operation_id": "op-1",
            "internal_sku": "SKU-A",
            "channel_account_key": "ml-1",
            "quantity_delta": 5,
            "confirmed_after": 0,
            "unknown_after": 0,
            "request_fingerprint": _HEX64,
        }
        base.update(row)
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _CHANGE_HISTORY_TABLE, base)
    finally:
        conn.close()


@pytest.mark.parametrize(
    "table, base, row",
    [
        (
            _ALLOCATION_TABLE,
            {
                "internal_sku": "SKU-A",
                "channel_account_key": "ml-1",
                "confirmed_quantity": 5,
                "unknown_exposure_quantity": 0,
                "writer_type": "change",
                "writer_id": "chg-1",
                "writer_state": "succeeded",
            },
            {"confirmed_quantity": -1},
        ),
        (
            _ALLOCATION_TABLE,
            {
                "internal_sku": "SKU-A",
                "channel_account_key": "ml-1",
                "confirmed_quantity": 5,
                "unknown_exposure_quantity": 0,
                "writer_type": "change",
                "writer_id": "chg-1",
                "writer_state": "succeeded",
            },
            {"writer_type": "other"},
        ),
        (
            _ALLOCATION_TABLE,
            {
                "internal_sku": "SKU-A",
                "channel_account_key": "ml-1",
                "confirmed_quantity": 5,
                "unknown_exposure_quantity": 0,
                "writer_type": "change",
                "writer_id": "chg-1",
                "writer_state": "succeeded",
            },
            {"writer_state": ""},
        ),
        (
            _PLAN_TABLE,
            {
                "plan_id": "plan-1",
                "operation_id": "op-plan-1",
                "internal_sku": "SKU-A",
                "status": "draft",
                "step_index": 0,
                "content_fingerprint": _HEX64,
            },
            {"status": "moving"},
        ),
        (
            _PLAN_TABLE,
            {
                "plan_id": "plan-1",
                "operation_id": "op-plan-1",
                "internal_sku": "SKU-A",
                "status": "draft",
                "step_index": 0,
                "content_fingerprint": _HEX64,
            },
            {"step_index": -1},
        ),
        (
            _STEP_TABLE,
            {
                "plan_id": "plan-1",
                "ordinal": 0,
                "channel_account_key": "ml-1",
                "quantity_delta": -5,
            },
            {"quantity_delta": 0},
        ),
        (
            _STEP_TABLE,
            {
                "plan_id": "plan-1",
                "ordinal": 0,
                "channel_account_key": "ml-1",
                "quantity_delta": -5,
            },
            {"ordinal": -1},
        ),
        (
            _PLAN_HISTORY_TABLE,
            {
                "plan_id": "plan-1",
                "status": "draft",
                "step_index": 0,
                "request_fingerprint": _HEX64,
            },
            {"status": "waiting"},
        ),
        (
            _PLAN_HISTORY_TABLE,
            {
                "plan_id": "plan-1",
                "status": "decreasing",
                "step_index": 0,
                "channel_account_key": "ml-1",
                "confirmed_after": 2,
                "unknown_after": 0,
                "request_fingerprint": _HEX64,
            },
            {"channel_account_key": None},  # 渠道与数量快照半缺
        ),
        (
            _PLAN_HISTORY_TABLE,
            {
                "plan_id": "plan-1",
                "status": "decreasing",
                "step_index": 0,
                "channel_account_key": "ml-1",
                "confirmed_after": 2,
                "unknown_after": 0,
                "request_fingerprint": _HEX64,
            },
            {"confirmed_after": None},  # 快照只缺一半
        ),
        (
            _EVIDENCE_TABLE,
            {
                "reconcile_id": "rec-1",
                "internal_sku": "SKU-A",
                "channel_account_key": "ml-1",
                "outcome": "confirmed",
                "reason": "reconciled",
                "actor_id": "alice",
                "occurred_at": _FIXED_TS,
                "request_fingerprint": _HEX64,
            },
            {"outcome": "pending"},
        ),
        (
            _EVIDENCE_TABLE,
            {
                "reconcile_id": "rec-1",
                "internal_sku": "SKU-A",
                "channel_account_key": "ml-1",
                "outcome": "confirmed",
                "reason": "reconciled",
                "actor_id": "alice",
                "occurred_at": _FIXED_TS,
                "request_fingerprint": _HEX64,
            },
            {"occurred_at": "2026-01-01T00:00:00Z"},  # 非定宽 UTC
        ),
        (
            _EVIDENCE_TABLE,
            {
                "reconcile_id": "rec-1",
                "internal_sku": "SKU-A",
                "channel_account_key": "ml-1",
                "outcome": "confirmed",
                "reason": "reconciled",
                "actor_id": "alice",
                "occurred_at": _FIXED_TS,
                "request_fingerprint": _HEX64,
            },
            {"reference_type": "goods.receipt"},  # 参考对半缺
        ),
    ],
)
def test_allocation_tables_reject_illegal_rows(db_path, table, base, row) -> None:
    SQLiteDatabase(db_path).migrate()
    _seed_sku(db_path, "SKU-A")
    conn = _raw(db_path, foreign_keys=True)
    try:
        payload = dict(base)
        payload.update(row)
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, table, payload)
    finally:
        conn.close()


def test_allocation_tables_reject_unknown_sku_references(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    _seed_sku(db_path, "SKU-A")
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(
            conn,
            _ALLOCATION_TABLE,
            {
                "internal_sku": "GHOST",
                "channel_account_key": "ml-1",
                "confirmed_quantity": 5,
                "unknown_exposure_quantity": 0,
                "writer_type": "change",
                "writer_id": "chg-1",
                "writer_state": "succeeded",
            },
        )
        assert False, "foreign key must reject an unknown internal_sku"
    except sqlite3.IntegrityError:
        pass
    finally:
        conn.close()


def test_plan_steps_reject_duplicate_ordinal_and_channel(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    _seed_sku(db_path, "SKU-A")
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(
            conn,
            _PLAN_TABLE,
            {
                "plan_id": "plan-1",
                "operation_id": "op-plan-1",
                "internal_sku": "SKU-A",
                "status": "draft",
                "step_index": 0,
                "content_fingerprint": _HEX64,
            },
        )
        _insert(
            conn,
            _STEP_TABLE,
            {
                "plan_id": "plan-1",
                "ordinal": 0,
                "channel_account_key": "ml-1",
                "quantity_delta": -5,
            },
        )
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _STEP_TABLE,
                {
                    "plan_id": "plan-1",
                    "ordinal": 0,
                    "channel_account_key": "ml-2",
                    "quantity_delta": 5,
                },
            )
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _STEP_TABLE,
                {
                    "plan_id": "plan-1",
                    "ordinal": 1,
                    "channel_account_key": "ml-1",
                    "quantity_delta": 5,
                },
            )
    finally:
        conn.close()


# ------------------------------------------------------------ 升级与失败回滚


def test_v11_ledger_upgrades_to_v12_without_replaying(db_path, monkeypatch) -> None:
    """既有 v11 库（含 SKU）升级到 v12 只追加缺失版本，不重复开户/回放历史；恢复
    到当前完整注册表后允许继续应用 v12 之后的已批准迁移到当前尾。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:11])
    db = SQLiteDatabase(db_path)
    assert db.migrate() == tuple(range(1, 12))
    assert db.schema_version() == 11
    _seed_sku(db_path, "SKU-A")
    # 恢复到 v12 历史尾（real[:12]，由权威 get_migrations 派生）：升级只追加 v12，
    # 不重复开户/回放历史（v12 之前已批准迁移不被重跑）。
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:12])
    assert db.migrate() == (12,)
    assert db.schema_version() == 12
    assert _V12_TABLES <= _tables(db_path)
    # 开户行未被重复生成（migration 12 不做任何 backfill）。
    assert _count(db_path, "inventory_operations") == 1
    assert _count(db_path, "inventory_movements") == 1
    assert _count(db_path, "inventory_balances") == 1
    assert db.migrate() == ()
    assert len(_ledger(db_path)) == 12
    # 恢复到当前完整注册表：允许继续应用 v12 之后的已批准迁移（13..current）到
    # 当前尾：clean continuation、幂等、台账长度与权威注册表一致。
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real)
    assert db.migrate() == tuple(migration.version for migration in real[12:])
    assert db.schema_version() == real[-1].version
    assert db.migrate() == ()
    assert len(_ledger(db_path)) == len(real)


def test_v12_failure_rolls_back_whole_batch(db_path, monkeypatch) -> None:
    """version 12 语句失败时整批回滚：v1–v11 的 DDL 与台账登记都不残留。"""
    real = get_migrations()
    broken_v12 = SchemaMigration(
        version=12,
        name=_V12_NAME,
        statements=(
            "CREATE TABLE partial_v12_table (v INTEGER)",
            "THIS IS NOT VALID SQL;",
        ),
    )
    monkeypatch.setattr(migrations_module, "MIGRATIONS", (*real[:11], broken_v12))
    db = SQLiteDatabase(db_path)
    with pytest.raises(ConfigurationError):
        db.migrate()
    assert "partial_v12_table" not in _tables(db_path)
    assert _CHANGE_HISTORY_TABLE not in _tables(db_path)
    assert _ledger(db_path) == []
    monkeypatch.undo()
    # 恢复到当前完整注册表后干净整批应用到当前尾（broken v12 已不在注册表）。
    assert db.migrate() == tuple(migration.version for migration in real)
    assert "partial_v12_table" not in _tables(db_path)


def test_v12_checksum_drift_fails_closed(db_path, monkeypatch) -> None:
    """台账已登记 version 12 后再运行改动过的 version 12 → checksum_drift。本测试只
    构造 v12 及其历史前缀（registry 截取到 real[:12]），使台账恰好到 v12，避免未来
    尾迁移以 unknown_schema_version 掩盖目标断言。"""
    real = get_migrations()
    # 只在 v12 历史前缀上迁移：台账登记恰好到 v12，不含任何更晚尾版本。
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:12])
    SQLiteDatabase(db_path).migrate()
    assert len(_ledger(db_path)) == 12
    conn = _raw(db_path)
    try:
        conn.execute(
            "UPDATE schema_migrations SET checksum = ? WHERE version = 12",
            ("d" * 64,),
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        SQLiteDatabase(db_path).migrate()
    assert exc_info.value.details == {"reason": "checksum_drift", "version": 12}
    # 漂移不改写台账。
    assert len(_ledger(db_path)) == 12


# ------------------------------------------------------------ migration 15（guarded delete）


_V15_NAME = "enable-discard-of-unstarted-reallocation-plans"


def _insert_plan_family(
    conn: sqlite3.Connection, plan_id: str, status: str
) -> None:
    """最小计划族：缓存行 + 一个有序步骤 + 一条推进历史（中性形状，三快照列全空）。"""
    _insert(
        conn,
        _PLAN_TABLE,
        {
            "plan_id": plan_id,
            "operation_id": f"op-{plan_id}",
            "internal_sku": "SKU-A",
            "status": status,
            "step_index": 0,
            "content_fingerprint": _HEX64,
        },
    )
    _insert(
        conn,
        _STEP_TABLE,
        {
            "plan_id": plan_id,
            "ordinal": 0,
            "channel_account_key": "ml-1",
            "quantity_delta": -5,
        },
    )
    _insert(
        conn,
        _PLAN_HISTORY_TABLE,
        {
            "plan_id": plan_id,
            "status": status,
            "step_index": 0,
            "channel_account_key": None,
            "confirmed_after": None,
            "unknown_after": None,
            "request_fingerprint": _HEX64,
        },
    )


def test_migration_15_registry_entry_replaces_plan_no_delete_triggers() -> None:
    """v15 在注册表 index 14 连续追加（不改写 v1-v14），不再是全局尾版本：其后的
    v16/v17 由权威 get_migrations 追加而 v15 名称/checksum/位置不变（当前全局尾是
    version 17，尾版本归属由 test_sqlite_database 负责）；语句按子表到父表顺序 DROP
    三张 plan 表的无条件 no-delete trigger 并重建 guarded delete。"""
    registered = get_migrations()
    assert len(registered) >= 15
    # v15 固定在历史下标 14（之后追加 v16/v17 不改动 v15 位置）。
    assert registered[14].version == 15
    migration = registered[14]
    assert migration.name == _V15_NAME
    text = "\n".join(migration.statements)
    for fragment in (
        "DROP TRIGGER reallocation_plan_steps_no_delete",
        "DROP TRIGGER reallocation_plan_history_no_delete",
        "DROP TRIGGER reallocation_plans_no_delete",
        "CREATE TRIGGER reallocation_plans_guarded_delete",
        "CREATE TRIGGER reallocation_plan_steps_guarded_delete",
        "CREATE TRIGGER reallocation_plan_history_guarded_delete",
    ):
        assert fragment in text, fragment
    # 历史 migration 1-14（registered[:14]，含 v1 起至 v15 前）名称/checksum 冻结（同
    # 语句重建即稳定）；冻结前缀由下标派生，不随 v15 之后的追加尾迁移变化。
    for index, historical in enumerate(registered[:14]):
        rebuilt = SchemaMigration(
            version=historical.version,
            name=historical.name,
            statements=historical.statements,
        )
        assert rebuilt.checksum == historical.checksum, index


def test_guarded_delete_removes_unstarted_plan_family_child_to_parent(db_path) -> None:
    """最终 schema 下 DRAFT/APPROVED（未启动）且从未入队命令的计划族可按子表到
    父表顺序在单事务内删除（steps → history → plans）；父子行守卫都在父计划仍可删
    时放行，删除后无孤儿残留。"""
    SQLiteDatabase(db_path).migrate()
    _seed_sku(db_path, "SKU-A")
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert_plan_family(conn, "plan-draft", "draft")
        _insert_plan_family(conn, "plan-approved", "approved")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "DELETE FROM reallocation_plan_steps"
            " WHERE plan_id IN ('plan-draft', 'plan-approved')"
        )
        conn.execute(
            "DELETE FROM reallocation_plan_history"
            " WHERE plan_id IN ('plan-draft', 'plan-approved')"
        )
        conn.execute(
            "DELETE FROM reallocation_plans"
            " WHERE plan_id IN ('plan-draft', 'plan-approved')"
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    assert _count(db_path, _PLAN_TABLE) == 0
    assert _count(db_path, _STEP_TABLE) == 0
    assert _count(db_path, _PLAN_HISTORY_TABLE) == 0


def test_guarded_delete_rejects_started_terminal_and_commanded_plans(db_path) -> None:
    """执行态（decreasing）、终态（succeeded）以及任何已留命令历史的计划（含缓存
    状态被篡改回 draft 但 occupancy_change_history 以 operation_id 关联命令的形
    状）删除一律被数据库拒绝且整批回滚，不产生部分删除；孤儿推进历史行不可单独
    清除（无通用审计清理入口）。"""
    SQLiteDatabase(db_path).migrate()
    _seed_sku(db_path, "SKU-A")
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert_plan_family(conn, "plan-terminal", "succeeded")
        _insert_plan_family(conn, "plan-exec", "decreasing")
        _insert_plan_family(conn, "plan-commanded", "draft")
        _insert(
            conn,
            _CHANGE_HISTORY_TABLE,
            {
                "change_id": "plan-commanded.step.0",
                "status": "queued",
                "operation_id": "op-plan-commanded",
                "internal_sku": "SKU-A",
                "channel_account_key": "ml-1",
                "quantity_delta": -5,
                "confirmed_after": 0,
                "unknown_after": 0,
                "request_fingerprint": _HEX64,
            },
        )
        for plan_id in ("plan-terminal", "plan-exec", "plan-commanded"):
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "DELETE FROM reallocation_plan_steps WHERE plan_id = ?",
                    (plan_id,),
                )
                conn.execute(
                    "DELETE FROM reallocation_plan_history WHERE plan_id = ?",
                    (plan_id,),
                )
                conn.execute(
                    "DELETE FROM reallocation_plans WHERE plan_id = ?", (plan_id,)
                )
                conn.execute("COMMIT")
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK")
            else:
                raise AssertionError(f"guarded delete must reject plan {plan_id}")
        # 全部拒绝且零部分删除：三计划族与命令历史行数保持。
        assert _count(db_path, _PLAN_TABLE) == 3
        assert _count(db_path, _STEP_TABLE) == 3
        assert _count(db_path, _PLAN_HISTORY_TABLE) == 3
        assert _count(db_path, _CHANGE_HISTORY_TABLE) == 1
        # 孤儿推进历史行（父计划不存在）不可单独清除。
        _insert(
            conn,
            _PLAN_HISTORY_TABLE,
            {
                "plan_id": "ghost-plan",
                "status": "draft",
                "step_index": 0,
                "request_fingerprint": _HEX64,
            },
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "DELETE FROM reallocation_plan_history WHERE plan_id = 'ghost-plan'"
            )
    finally:
        conn.close()
