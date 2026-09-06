"""SQLite migration 4（S2-02B）SKU 注册表 schema 测试。

覆盖：注册表尾部连续追加 ``create-sku-registry``（versions 1–3 冻结）、
``sku_counters`` / ``sku_product_allocations`` / ``sku_assignments`` 的表结构、
唯一索引、外键、immutable trigger、category_code 与 identity token/basis_json
的数据库层约束、version 3→4 升级、version 4 故障整批回滚与 checksum 漂移。

本文件只做小规模确定性 schema 测试；Repository/UoW、并发压测与 fuzz 不属于
S2-02B 范围（应用层 SKU 完整格式与字段语义由 S2-02A/Repository 校验）。
"""

from __future__ import annotations

import sqlite3

import pytest

from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.infrastructure.sqlite import SQLiteDatabase, get_migrations
from commerce_ops.infrastructure.sqlite import migrations as migrations_module

_FIXED_TS = "2026-01-01T00:00:00.000000+00:00"

_COUNTER_COLUMNS = ("product_type_key", "last_product_number", "updated_at")
_ALLOCATION_COLUMNS = (
    "product_id",
    "product_key",
    "product_type_key",
    "category_code",
    "product_number",
    "legacy_key",
    "created_at",
)
_ASSIGNMENT_COLUMNS = (
    "internal_sku",
    "product_id",
    "variant_id",
    "variant_key",
    "variant_legacy_key",
    "basis_json",
    "created_at",
)

_V1_NAME = "create-mutation-journal-and-product-revisions"
_V2_NAME = "create-audit-and-system-state"
_V3_NAME = "create-mutation-intents"
_V4_NAME = "create-sku-registry"
_V5_NAME = "create-product-apply-intents"
_V6_NAME = "create-product-v1-migration-evidence"

_SKU_TABLES = {
    "sku_counters",
    "sku_product_allocations",
    "sku_assignments",
}

# S2-04C3A migration 6 追加的证据表/trigger（本文件只更新当前尾版本预期，1–5 不改写）
_EVIDENCE_TABLES = {"migration_run_intents", "migration_product_evidence"}
_EVIDENCE_TRIGGERS = {
    "migration_run_intents_no_rewrite",
    "migration_run_intents_status_transition",
    "migration_run_intents_require_all_products",
    "migration_run_intents_terminal_immutable",
    "migration_run_intents_no_delete",
    "migration_product_evidence_no_rewrite",
    "migration_product_evidence_status_transition",
    "migration_product_evidence_terminal_immutable",
    "migration_product_evidence_no_delete",
}

# S3-03D migration 8 追加的 Hero 表/trigger（本文件只更新当前尾版本预期，1–7 不改写）
_HERO_TABLES = {
    "product_initial_hero_intents",
    "hero_versions",
    "hero_version_bindings",
}
_HERO_TRIGGERS = {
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
    return str(tmp_path / "sku.db")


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


def _index_column_sets(path: str, table: str) -> set[tuple[str, ...]]:
    """返回表上每个索引（含 PK/UNIQUE 自动索引）的列元组集合。"""
    conn = _raw(path)
    try:
        indexes = conn.execute(f"PRAGMA index_list({table!r})").fetchall()
        result: set[tuple[str, ...]] = set()
        for index in indexes:
            columns = conn.execute(
                f"PRAGMA index_info({index[1]!r})"
            ).fetchall()
            result.add(tuple(str(row[2]) for row in columns))
        return result
    finally:
        conn.close()


def _table_columns(path: str, table: str) -> list[tuple[str, str, bool, int]]:
    conn = _raw(path)
    try:
        rows = conn.execute(f"PRAGMA table_info({table!r})").fetchall()
        return [(str(r[1]), str(r[2]), bool(r[3]), int(r[5])) for r in rows]
    finally:
        conn.close()


# ------------------------------------------------------------ 注册表（version 4 尾部）


def test_migration_registry_tail_is_contiguous_and_frozen() -> None:
    registered = get_migrations()
    assert [migration.version for migration in registered] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert len({migration.name for migration in registered}) == 8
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
    # 已发布 version 4/5/6/7 名称稳定（登记表使用该名称，版本一经发布不改写）；
    # 尾部只允许连续追加 v8。
    assert registered[3].version == 4
    assert registered[3].name == "create-sku-registry"
    assert registered[4].version == 5
    assert registered[4].name == "create-product-apply-intents"
    assert registered[5].version == 6
    assert registered[5].name == "create-product-v1-migration-evidence"
    assert registered[6].version == 7
    assert registered[6].name == "create-intake-sessions"
    assert registered[7].version == 8
    assert registered[7].name == "create-initial-hero-versions"
    # checksum 只由语句决定：重建结果与注册表一致（稳定性契约，含追加 v5/v6/v7/v8）
    rebuilt = tuple(
        type(m)(version=m.version, name=m.name, statements=m.statements)
        for m in registered
    )
    assert [r.checksum for r in rebuilt] == [m.checksum for m in registered]


# ------------------------------------------------------------ 迁移与结构


def test_fresh_migrate_creates_full_schema_and_is_idempotent(db_path) -> None:
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2, 3, 4, 5, 6, 7, 8)
    assert db.schema_version() == 8
    assert {
        "schema_migrations",
        "mutation_journal",
        "product_revisions",
        "audit_events",
        "system_state",
        "mutation_intents",
        "intake_sessions",
    } | _SKU_TABLES | {"product_apply_intents"} | _EVIDENCE_TABLES | _HERO_TABLES <= _tables(db_path)
    assert _triggers(db_path) == {
        "audit_events_no_update",
        "audit_events_no_delete",
        "mutation_intents_no_update",
        "mutation_intents_no_delete",
        "sku_product_allocations_no_update",
        "sku_product_allocations_no_delete",
        "sku_assignments_no_update",
        "sku_assignments_no_delete",
        "product_apply_intents_no_update",
        "product_apply_intents_no_delete",
    } | _EVIDENCE_TRIGGERS | _HERO_TRIGGERS
    assert db.migrate() == ()  # 幂等
    ledger = _ledger(db_path)
    assert [row[0] for row in ledger] == [1, 2, 3, 4, 5, 6, 7, 8]
    # 已发布 v1–v7 断言不改写；追加 v8 名称/checksum 与注册表一致。
    real = get_migrations()
    for index in range(7):
        assert ledger[index][1] == real[index].name
        assert ledger[index][2] == real[index].checksum
    assert ledger[7][1] == real[7].name
    assert ledger[7][2] == real[7].checksum


def test_sku_schema_column_shapes_pk_and_fk(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    counters = _table_columns(db_path, "sku_counters")
    allocations = _table_columns(db_path, "sku_product_allocations")
    assignments = _table_columns(db_path, "sku_assignments")
    assert [column[0] for column in counters] == list(_COUNTER_COLUMNS)
    assert [column[0] for column in allocations] == list(_ALLOCATION_COLUMNS)
    assert [column[0] for column in assignments] == list(_ASSIGNMENT_COLUMNS)
    # 主键：每张表恰好一个单列主键
    assert [column[3] for column in counters] == [1, 0, 0]
    assert [column[3] for column in allocations] == [1, 0, 0, 0, 0, 0, 0]
    assert [column[3] for column in assignments] == [1, 0, 0, 0, 0, 0, 0]
    # 全部列 NOT NULL
    for table, columns in (
        ("sku_counters", counters),
        ("sku_product_allocations", allocations),
        ("sku_assignments", assignments),
    ):
        assert all(column[2] for column in columns), table
    # 外键：仅 sku_assignments.product_id -> sku_product_allocations(product_id)
    conn = _raw(db_path)
    try:
        assert conn.execute("PRAGMA foreign_key_list(sku_counters)").fetchall() == []
        assert (
            conn.execute("PRAGMA foreign_key_list(sku_product_allocations)").fetchall()
            == []
        )
        fks = conn.execute("PRAGMA foreign_key_list(sku_assignments)").fetchall()
    finally:
        conn.close()
    assert len(fks) == 1
    assert str(fks[0][2]) == "sku_product_allocations"
    assert str(fks[0][3]) == "product_id"
    assert str(fks[0][4]) == "product_id"
    assert str(fks[0][5]).upper() == "NO ACTION"
    assert str(fks[0][6]).upper() == "NO ACTION"


def test_sku_schema_unique_indexes(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    assert _index_column_sets(db_path, "sku_counters") == {
        ("product_type_key",)
    }
    assert _index_column_sets(db_path, "sku_product_allocations") == {
        ("product_id",),
        ("product_key",),
        ("product_type_key", "product_number"),
    }
    assert _index_column_sets(db_path, "sku_assignments") == {
        ("internal_sku",),
        ("product_id", "variant_id"),
        ("product_id", "variant_key"),
    }


# ------------------------------------------------------------ 合法行


def _valid_counter_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "product_type_key": "CALZADO-CALCETIN",
        "last_product_number": 7,
        "updated_at": _FIXED_TS,
    }
    row.update(overrides)
    return row


def _valid_allocation_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "product_id": "prod-cal-0001",
        "product_key": "CAL-0001",
        "product_type_key": "CALZADO-CALCETIN",
        "category_code": "CAL",
        "product_number": 1,
        "legacy_key": 0,
        "created_at": _FIXED_TS,
    }
    row.update(overrides)
    return row


def _valid_assignment_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "internal_sku": "CAL-0001-NEGRO-40",
        "product_id": "prod-cal-0001",
        "variant_id": "var-cal-0001-negro-40",
        "variant_key": "NEGRO-40",
        "variant_legacy_key": 0,
        "basis_json": '{"color":"NEGRO","talle":"40","seller_sku":null}',
        "created_at": _FIXED_TS,
    }
    row.update(overrides)
    return row


def _insert(conn: sqlite3.Connection, table: str, row: dict[str, object]) -> None:
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
        tuple(row.values()),
    )


def _count(path: str, table: str) -> int:
    conn = _raw(path)
    try:
        row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0])


def test_sku_registry_accepts_valid_rows_and_round_trips(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    counter = _valid_counter_row()
    # 两个不同 product_type_key 的商品可使用相同 product_number（唯一是类型内复合键）
    first = _valid_allocation_row()
    second = _valid_allocation_row(
        product_id="prod-pol-0001",
        product_key="POL-0001",
        product_type_key="POLERAS-ALGODON",
        category_code="POL",
        product_number=1,
        legacy_key=1,
    )
    # 同一 variant_id / variant_key 允许出现在不同商品下（唯一约束限定在 product 内）；
    # variant_legacy_key 显式取 0/1（V2 Variant.legacy_key 布尔语义）
    assignment_a = _valid_assignment_row(
        internal_sku="CAL-0001-NEGRO-40",
        variant_key="NEGRO-40",
        variant_id="var-cal-negro-40",
        variant_legacy_key=0,
    )
    assignment_b = _valid_assignment_row(
        product_id="prod-pol-0001",
        internal_sku="POL-0001-NEGRO-40",
        variant_key="NEGRO-40",
        variant_id="var-cal-negro-40",
        variant_legacy_key=1,
        basis_json='{"color":"NEGRO","talle":"40","seller_sku":"POL-1"}',
    )
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(conn, "sku_counters", counter)
        _insert(conn, "sku_product_allocations", first)
        _insert(conn, "sku_product_allocations", second)
        _insert(conn, "sku_assignments", assignment_a)
        _insert(conn, "sku_assignments", assignment_b)
    finally:
        conn.close()
    # 字段原样读回（basis_json 为确定性 JSON 文本，不被改写）
    conn = _raw(db_path)
    try:
        assert conn.execute("SELECT * FROM sku_counters").fetchone() == tuple(
            counter.values()
        )
        assert conn.execute(
            "SELECT * FROM sku_product_allocations WHERE product_id = 'prod-pol-0001'"
        ).fetchone() == tuple(second.values())
        stored = conn.execute(
            "SELECT * FROM sku_assignments WHERE internal_sku = 'POL-0001-NEGRO-40'"
        ).fetchone()
    finally:
        conn.close()
    assert tuple(stored) == tuple(assignment_b.values())
    assert _count(db_path, "sku_assignments") == 2


def test_sku_counters_allow_controlled_update_only(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        _insert(conn, "sku_counters", _valid_counter_row())
        # 受控 UPDATE 允许（计数器递增由后续 UoW 在事务内完成）
        conn.execute(
            "UPDATE sku_counters SET last_product_number = last_product_number + 1,"
            " updated_at = ? WHERE product_type_key = ?",
            (_FIXED_TS, "CALZADO-CALCETIN"),
        )
    finally:
        conn.close()
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT last_product_number FROM sku_counters"
            " WHERE product_type_key = 'CALZADO-CALCETIN'"
        ).fetchone()
    finally:
        conn.close()
    assert tuple(row) == (8,)


# ------------------------------------------------------------ 唯一约束 / 外键 / 不可变


def test_sku_unique_constraints_reject_duplicates(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        # 种子：计数器一行；同一类型下两个已分配序号；一个不同类型产品
        _insert(conn, "sku_counters", _valid_counter_row())
        _insert(
            conn,
            "sku_product_allocations",
            _valid_allocation_row(product_id="prod-cal-0001", product_number=1),
        )
        _insert(
            conn,
            "sku_product_allocations",
            _valid_allocation_row(
                product_id="prod-cal-0002",
                product_key="CAL-0002",
                product_number=2,
            ),
        )
        _insert(
            conn,
            "sku_product_allocations",
            _valid_allocation_row(
                product_id="prod-pol-0001",
                product_key="POL-0001",
                product_type_key="POLERAS-ALGODON",
                category_code="POL",
            ),
        )
        _insert(
            conn,
            "sku_assignments",
            _valid_assignment_row(internal_sku="CAL-0001-NEGRO-40"),
        )
        cases = [
            # 同 product_type_key 计数器重复
            ("counter_dup_type", "sku_counters", _valid_counter_row()),
            # 同 product_key（不同 product_id/序号）
            (
                "allocation_dup_product_key",
                "sku_product_allocations",
                _valid_allocation_row(
                    product_id="prod-cal-0009",
                    product_key="CAL-0001",
                    product_number=9,
                ),
            ),
            # 同 product_type_key + product_number（不同 product_id/product_key）
            (
                "allocation_dup_type_number",
                "sku_product_allocations",
                _valid_allocation_row(
                    product_id="prod-cal-0009",
                    product_key="CAL-0009",
                    product_type_key="CALZADO-CALCETIN",
                    product_number=1,
                ),
            ),
            # 同 internal_sku（不同 variant）
            (
                "assignment_dup_internal_sku",
                "sku_assignments",
                _valid_assignment_row(
                    internal_sku="CAL-0001-NEGRO-40",
                    variant_id="var-otro",
                    variant_key="OTRO",
                ),
            ),
            # 同 product_id + variant_id（不同 internal_sku/variant_key）
            (
                "assignment_dup_product_variant_id",
                "sku_assignments",
                _valid_assignment_row(
                    internal_sku="CAL-0001-OTRO-40",
                    variant_id="var-cal-0001-negro-40",
                    variant_key="OTRO",
                ),
            ),
            # 同 product_id + variant_key（不同 internal_sku/variant_id）
            (
                "assignment_dup_product_variant_key",
                "sku_assignments",
                _valid_assignment_row(
                    internal_sku="CAL-0001-NEGRO-41",
                    variant_id="var-otro",
                    variant_key="NEGRO-40",
                ),
            ),
        ]
        counts: dict[str, int] = {}
        for case_id, table, row in cases:
            counts[case_id] = _count(db_path, table)
        for case_id, table, row in cases:
            try:
                _insert(conn, table, row)
            except sqlite3.IntegrityError:
                pass
            else:
                pytest.fail(f"{case_id} was NOT rejected")
            assert _count(db_path, table) == counts[case_id], case_id
    finally:
        conn.close()


def test_sku_assignment_requires_existing_product_allocation(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    orphan = _valid_assignment_row(product_id="prod-unknown")
    # 外键开启：assignment 必须引用已存在的 Product allocation
    conn = _raw(db_path, foreign_keys=True)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, "sku_assignments", orphan)
        # 合法引用可插入
        _insert(conn, "sku_product_allocations", _valid_allocation_row())
        _insert(
            conn,
            "sku_assignments",
            _valid_assignment_row(internal_sku="CAL-0001-NEGRO-40"),
        )
    finally:
        conn.close()
    assert _count(db_path, "sku_assignments") == 1
    # 外键关闭时表级约束不拦 orphan（隔离证明拦截来自外键而非表内约束）
    conn = _raw(db_path)
    try:
        _insert(
            conn,
            "sku_assignments",
            _valid_assignment_row(product_id="prod-unknown", internal_sku="ORPHAN-1"),
        )
    finally:
        conn.close()
    assert _count(db_path, "sku_assignments") == 2


def test_sku_product_allocations_and_assignments_are_immutable(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(conn, "sku_product_allocations", _valid_allocation_row())
        _insert(conn, "sku_assignments", _valid_assignment_row())
        for table, where in (
            ("sku_product_allocations", "product_id = 'prod-cal-0001'"),
            ("sku_assignments", "internal_sku = 'CAL-0001-NEGRO-40'"),
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    f"UPDATE {table} SET created_at = ? WHERE {where}", (_FIXED_TS,)
                )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(f"DELETE FROM {table} WHERE {where}")
    finally:
        conn.close()
    # UPDATE/DELETE 均被拒：行原样保留
    assert _count(db_path, "sku_product_allocations") == 1
    assert _count(db_path, "sku_assignments") == 1


# ------------------------------------------------------------ 非法行矩阵（表级约束）


_ILLEGAL_COUNTER_ROWS: list[tuple[str, dict[str, object]]] = [
    ("empty_product_type_key", {"product_type_key": ""}),
    ("control_product_type_key", {"product_type_key": "CALZADO\nCALCETIN"}),
    ("negative_last_number", {"last_product_number": -1}),
    ("real_last_number", {"last_product_number": 1.5}),
    ("null_last_number", {"last_product_number": None}),
]

_ILLEGAL_ALLOCATION_ROWS: list[tuple[str, dict[str, object]]] = [
    ("empty_product_id", {"product_id": ""}),
    ("control_product_id", {"product_id": "prod\tcal-0001"}),
    ("empty_product_key", {"product_key": ""}),
    ("control_product_key", {"product_key": "CAL\n0001"}),
    ("empty_product_type_key", {"product_type_key": ""}),
    ("control_product_type_key", {"product_type_key": "CALZADO\rCALCETIN"}),
    ("empty_category_code", {"category_code": ""}),
    ("short_category_code", {"category_code": "A"}),
    ("long_category_code", {"category_code": "ABCDEF"}),
    ("lowercase_category_code", {"category_code": "cal"}),
    ("digit_category_code", {"category_code": "CA1"}),
    ("zero_product_number", {"product_number": 0}),
    ("negative_product_number", {"product_number": -3}),
    ("real_product_number", {"product_number": 2.5}),
    ("negative_legacy_key", {"legacy_key": -1}),
    ("out_of_range_legacy_key", {"legacy_key": 2}),
    ("null_created_at", {"created_at": None}),
]

_ILLEGAL_ASSIGNMENT_ROWS: list[tuple[str, dict[str, object]]] = [
    ("empty_internal_sku", {"internal_sku": ""}),
    ("control_internal_sku", {"internal_sku": "CAL-0001-NEGRO\n40"}),
    ("empty_product_id", {"product_id": ""}),
    ("control_product_id", {"product_id": "prod\x01cal-0001"}),
    ("empty_variant_id", {"variant_id": ""}),
    ("control_variant_id", {"variant_id": "var-negro\t40"}),
    ("empty_variant_key", {"variant_key": ""}),
    ("control_variant_key", {"variant_key": "NEGRO\n40"}),
    ("negative_variant_legacy_key", {"variant_legacy_key": -1}),
    ("out_of_range_variant_legacy_key", {"variant_legacy_key": 2}),
    ("real_variant_legacy_key", {"variant_legacy_key": 1.5}),
    ("null_variant_legacy_key", {"variant_legacy_key": None}),
    ("empty_basis_json", {"basis_json": ""}),
    ("array_basis_json", {"basis_json": "[]"}),
    ("string_basis_json", {"basis_json": '"negro-40"'}),
    ("number_basis_json", {"basis_json": "42"}),
    ("null_basis_json", {"basis_json": "null"}),
    ("bool_basis_json", {"basis_json": "true"}),
    ("malformed_basis_json", {"basis_json": "{]"}),
    ("non_json_basis_json", {"basis_json": "not json"}),
    ("trailing_newline_basis_json", {"basis_json": '{"color":"NEGRO"}\n'}),
    ("multiline_basis_json", {"basis_json": '{\n"color":"NEGRO"\n}'}),
    ("null_created_at", {"created_at": None}),
]


@pytest.mark.parametrize(
    ("case_id", "overrides"), _ILLEGAL_COUNTER_ROWS
)
def test_sku_counters_reject_illegal_rows(
    db_path, case_id: str, overrides: dict[str, object]
) -> None:
    del case_id  # 仅用于参数化可读 id
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, "sku_counters", _valid_counter_row(**overrides))
    finally:
        conn.close()
    assert _count(db_path, "sku_counters") == 0


@pytest.mark.parametrize(
    ("case_id", "overrides"), _ILLEGAL_ALLOCATION_ROWS
)
def test_sku_product_allocations_reject_illegal_rows(
    db_path, case_id: str, overrides: dict[str, object]
) -> None:
    del case_id
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, "sku_product_allocations", _valid_allocation_row(**overrides))
    finally:
        conn.close()
    assert _count(db_path, "sku_product_allocations") == 0


@pytest.mark.parametrize(
    ("case_id", "overrides"), _ILLEGAL_ASSIGNMENT_ROWS
)
def test_sku_assignments_reject_illegal_rows(
    db_path, case_id: str, overrides: dict[str, object]
) -> None:
    del case_id
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, "sku_assignments", _valid_assignment_row(**overrides))
    finally:
        conn.close()
    assert _count(db_path, "sku_assignments") == 0


# ------------------------------------------------------------ 升级与回滚


def test_v3_ledger_upgrades_to_current_appending_missing_versions(
    db_path, monkeypatch
) -> None:
    """旧软件（只认识 version 1–3）迁移到 version 3 后，升级版软件只追加缺失版本。"""
    real = get_migrations()
    monkeypatch.setattr(
        "commerce_ops.infrastructure.sqlite.migrations.MIGRATIONS", real[:3]
    )
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2, 3)
    assert db.schema_version() == 3
    ledger_v3 = _ledger(db_path)
    monkeypatch.undo()
    assert db.migrate() == (4, 5, 6, 7, 8)
    assert db.schema_version() == 8
    ledger = _ledger(db_path)
    assert [row[0] for row in ledger] == [1, 2, 3, 4, 5, 6, 7, 8]
    # 已发布版本 1–3 的名称与 checksum 未被改写；version 4/5/6/7/8 与注册表一致
    assert ledger_v3 == ledger[:3]
    assert ledger[0][1:] == (real[0].name, real[0].checksum)
    assert ledger[1][1:] == (real[1].name, real[1].checksum)
    assert ledger[2][1:] == (real[2].name, real[2].checksum)
    assert ledger[3][1:] == (real[3].name, real[3].checksum)
    assert ledger[4][1:] == (real[4].name, real[4].checksum)
    assert ledger[5][1:] == (real[5].name, real[5].checksum)
    assert ledger[6][1:] == (real[6].name, real[6].checksum)
    assert ledger[7][1:] == (real[7].name, real[7].checksum)
    assert _SKU_TABLES | {"product_apply_intents"} | _EVIDENCE_TABLES <= _tables(db_path)
    assert "intake_sessions" in _tables(db_path)
    assert _HERO_TABLES <= _tables(db_path)
    assert db.migrate() == ()


def test_migrate_rolls_back_failed_v4_as_whole_batch(db_path, monkeypatch) -> None:
    """version 4 失败时整批回滚：v1–v3 的 DDL 与台账登记都不残留。"""
    real = get_migrations()
    broken_v4 = type(real[3])(
        version=4,
        name="create-sku-registry",
        statements=(
            "CREATE TABLE partial_v4_table (v INTEGER)",
            "THIS IS NOT VALID SQL;",
        ),
    )
    monkeypatch.setattr(
        "commerce_ops.infrastructure.sqlite.migrations.MIGRATIONS",
        (*real[:3], broken_v4),
    )
    db = SQLiteDatabase(db_path)
    with pytest.raises(ConfigurationError):
        db.migrate()
    assert "partial_v4_table" not in _tables(db_path)
    assert not (_SKU_TABLES & _tables(db_path))
    assert _ledger(db_path) == []
    monkeypatch.undo()
    # 恢复真实注册表后可完整迁移到当前版本（不残留半版状态）
    assert db.migrate() == (1, 2, 3, 4, 5, 6, 7, 8)
    assert "partial_v4_table" not in _tables(db_path)
    assert _SKU_TABLES <= _tables(db_path)
    assert [row[0] for row in _ledger(db_path)] == [1, 2, 3, 4, 5, 6, 7, 8]


def test_upgrade_to_v4_failure_keeps_v3_state_intact(db_path, monkeypatch) -> None:
    """已有 version 3 的库在 version 4 失败时整批回滚，台账与表结构回到升级前。"""
    real = get_migrations()
    monkeypatch.setattr(
        "commerce_ops.infrastructure.sqlite.migrations.MIGRATIONS", real[:3]
    )
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1, 2, 3)
    ledger_v3 = _ledger(db_path)
    broken_v4 = type(real[3])(
        version=4,
        name="create-sku-registry",
        statements=(
            "CREATE TABLE partial_v4_table (v INTEGER)",
            "THIS IS NOT VALID SQL;",
        ),
    )
    monkeypatch.setattr(
        "commerce_ops.infrastructure.sqlite.migrations.MIGRATIONS",
        (*real[:3], broken_v4),
    )
    with pytest.raises(ConfigurationError):
        db.migrate()
    monkeypatch.undo()
    # 台账与既有 v3 表原样保留；v4 DDL 无半版残留
    assert _ledger(db_path) == ledger_v3
    assert [row[0] for row in ledger_v3] == [1, 2, 3]
    assert "partial_v4_table" not in _tables(db_path)
    assert not (_SKU_TABLES & _tables(db_path))
    assert {"audit_events", "system_state", "mutation_intents"} <= _tables(db_path)
    # 恢复真实注册表后只追加缺失的 version 4/5/6/7/8
    assert db.migrate() == (4, 5, 6, 7, 8)
    assert db.schema_version() == 8
    assert _SKU_TABLES | {"product_apply_intents"} | _EVIDENCE_TABLES <= _tables(db_path)
    assert "intake_sessions" in _tables(db_path)


def test_migrate_fails_closed_on_v4_checksum_drift(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path)
    conn.execute(
        "UPDATE schema_migrations SET checksum = ? WHERE version = 4", ("d" * 64,)
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        SQLiteDatabase(db_path).migrate()
    assert exc_info.value.details == {"reason": "checksum_drift", "version": 4}
    # 台账未被部分改写
    assert len(_ledger(db_path)) == 8
