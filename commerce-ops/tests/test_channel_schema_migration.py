"""SQLite migration 13（S6-04A）渠道运营统一 schema 测试。

覆盖（真实 tmp_path SQLite + 显式迁移；确定性小规模正反例，无 fuzz）：

- 注册表：migration 13 名称固定 ``create-channel-account-listing-submission-storage``
  且在 index 12 冻结、内容未漂移（checksum/语句条数冻结）；完整连续范围与当前
  尾版一律从权威注册表 ``get_migrations()`` 派生（不硬编码）；历史 migration 1–12
  名称/checksum/语句继续冻结（重建校验）。
- fresh 0→权威尾版：整批应用、幂等重跑、schema_version、十一张渠道表结构
  （列形状/主键/外键/唯一/部分唯一索引）、23 个 trigger、integrity 与
  foreign_key_check。
- v12→v13 单步升级：仅注册表冻结到 v13 时只追加应用 version 13（旧版软件数据不动）。
- FK 追溯断言：listing_plans / channel_listings → product 分配与修订；
  plan/member/listing/member → sku_assignments；listing → plan；
  submission → listing/plan/修订；attempt/job → submission；job 部分唯一索引；
  observed snapshot → listing。
- append-only / 身份不可改写 / 外部 ID 一次性 / 只删 draft 的 trigger 矩阵。
- 非法行矩阵（token/枚举/金额/时间/状态/冻结 payload 形状/Attempt 形状）。
- v13 失败整批回滚、checksum 漂移 fail-closed。
- **secret 缺席**：所有渠道表列名不允许承载真实 secret（只允许
  ``channel_accounts.credential_ref`` 一处不透明引用）。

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

_V13_NAME = "create-channel-account-listing-submission-storage"

_ACCOUNT_TABLE = "channel_accounts"
_PRICE_TABLE = "channel_price_records"
_PLAN_TABLE = "listing_plans"
_PLAN_SNAPSHOT_TABLE = "listing_plan_snapshots"
_PLAN_MEMBER_TABLE = "listing_plan_members"
_LISTING_TABLE = "channel_listings"
_LISTING_MEMBER_TABLE = "channel_listing_members"
_SUBMISSION_TABLE = "submissions"
_ATTEMPT_TABLE = "submission_attempts"
_JOB_TABLE = "channel_jobs"
_SNAPSHOT_TABLE = "channel_observed_snapshots"

_CHANNEL_TABLES = {
    _ACCOUNT_TABLE,
    _PRICE_TABLE,
    _PLAN_TABLE,
    _PLAN_SNAPSHOT_TABLE,
    _PLAN_MEMBER_TABLE,
    _LISTING_TABLE,
    _LISTING_MEMBER_TABLE,
    _SUBMISSION_TABLE,
    _ATTEMPT_TABLE,
    _JOB_TABLE,
    _SNAPSHOT_TABLE,
}

_V13_TRIGGERS = frozenset(
    {
        "channel_accounts_no_rewrite",
        "channel_accounts_no_delete",
        "channel_price_records_no_update",
        "channel_price_records_no_delete",
        "listing_plans_no_rewrite",
        "listing_plans_guarded_delete",
        "listing_plan_snapshots_no_update",
        "listing_plan_snapshots_no_delete",
        "listing_plan_members_no_update",
        "listing_plan_members_no_delete",
        "channel_listings_no_rewrite",
        "channel_listings_external_id_once",
        "channel_listings_no_delete",
        "channel_listing_members_no_rewrite",
        "channel_listing_members_external_id_once",
        "channel_listing_members_no_delete",
        "submissions_no_rewrite",
        "submissions_draft_only_delete",
        "submission_attempts_no_update",
        "submission_attempts_no_delete",
        "channel_jobs_no_rewrite",
        "channel_jobs_no_delete",
        "channel_observed_snapshots_no_delete",
    }
)

_ACCOUNT_COLUMNS = (
    "channel_account_key",
    "channel",
    "display_name",
    "status",
    "credential_ref",
    "config_profile",
    "created_at",
)
_PRICE_COLUMNS = (
    "channel_account_key",
    "channel",
    "internal_sku",
    "price_record_seq",
    "amount",
    "currency",
    "set_by",
    "occurred_at",
    "note",
    "packaging_id",
)
_PLAN_COLUMNS = (
    "plan_id",
    "channel",
    "channel_account_key",
    "product_key",
    "source_revision_id",
    "listing_mode",
    "adapter_version",
    "rules_version",
    "schema_version",
    "created_by",
    "created_at",
)
_PLAN_SNAPSHOT_COLUMNS = (
    "plan_id",
    "snapshot_seq",
    "status",
    "stale",
    "stale_reasons_json",
    "content_json",
    "account_config_json",
    "hero_version_refs_json",
    "validation_json",
    "updated_at",
    "frozen_payload_bytes",
    "frozen_payload_sha256",
    "payload_schema_version",
    "payload_frozen_at",
    "confirmed_by",
    "confirmed_at",
    "canceled_reason",
    "canceled_by",
    "canceled_at",
    "packaging_id",
    "packaging_version",
)
_PLAN_MEMBER_COLUMNS = (
    "plan_id",
    "snapshot_seq",
    "member_ordinal",
    "internal_sku",
    "variant_key",
    "price_clp",
    "publish_quantity",
    "units_per_sale",
    "seller_sku",
)
_LISTING_COLUMNS = (
    "channel_account_key",
    "listing_key",
    "channel",
    "listing_mode",
    "product_key",
    "source_revision_id",
    "created_from_plan_id",
    "created_by",
    "created_at",
    "lifecycle_status",
    "external_listing_id",
    "supersedes_listing_key",
)
_LISTING_MEMBER_COLUMNS = (
    "channel_account_key",
    "listing_key",
    "member_key",
    "product_key",
    "variant_key",
    "internal_sku",
    "seller_sku",
    "external_variant_id",
)
_SUBMISSION_COLUMNS = (
    "submission_id",
    "channel",
    "channel_account_key",
    "operation",
    "listing_key",
    "plan_id",
    "source_revision_id",
    "payload_bytes",
    "payload_sha256",
    "payload_schema",
    "payload_frozen_at",
    "idempotency_key",
    "resubmits_submission_id",
    "created_by",
    "created_at",
    "status",
    "updated_at",
    "confirmed_at",
    "queued_at",
    "sending_started_at",
    "blocked_reason",
    "blocked_at",
    "needs_review_reason",
    "canceled_reason",
    "canceled_by",
    "canceled_at",
)
_ATTEMPT_COLUMNS = (
    "attempt_id",
    "submission_id",
    "sequence",
    "kind",
    "outcome",
    "started_at",
    "finished_at",
    "exchange_json",
    "error_json",
    "uncertain_reason",
    "note",
)
_JOB_COLUMNS = (
    "job_id",
    "job_type",
    "submission_id",
    "created_by",
    "created_at",
    "status",
    "updated_at",
    "started_at",
    "finished_at",
    "note",
    "lease_owner",
    "lease_expires_at",
)
_SNAPSHOT_COLUMNS = (
    "channel_account_key",
    "listing_key",
    "channel",
    "external_listing_id",
    "observed_at",
    "values_json",
)

# 敏感列缺席检查：不允许任何承载真实 secret 的列名（只允许账号表的不透明
# credential_ref 引用；identity token 列（listing_key/member_key 等）与 JSON 内容
# 列名本身不属敏感命名）。
_SENSITIVE_FRAGMENTS = ("token", "secret", "password", "credential", "authorization")


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "channel.db")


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


def _fk_pairs(path: str, table: str) -> list[tuple[str, str, str]]:
    """(父表, 父列, 子列) 外键列表（确定性排序）。"""
    conn = _raw(path)
    try:
        rows = conn.execute(f"PRAGMA foreign_key_list({table!r})").fetchall()
        return sorted((str(r[2]), str(r[4]), str(r[3])) for r in rows)
    finally:
        conn.close()


def _insert(conn: sqlite3.Connection, table: str, row: dict[str, object]) -> None:
    columns = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
        tuple(row.values()),
    )


def _seed_sku(path: str, internal_sku: str, *, product_key: str = None,
              created_at: str = _FIXED_TS) -> None:
    """注册合成 SKU（allocation + assignment 同事务；v11 后自动开户）。"""
    product_key = product_key or f"pkey-{internal_sku}"
    conn = _raw(path, foreign_keys=True)
    try:
        with conn:
            conn.execute(
                "INSERT INTO sku_product_allocations"
                " (product_id, product_key, product_type_key, category_code,"
                "  product_number, legacy_key, created_at)"
                " VALUES (?, ?, ?, ?, 1, 0, ?)",
                (f"prod-{internal_sku}", product_key, f"type-{internal_sku}",
                 "ZZZZ", created_at),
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


def _valid_account_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "channel_account_key": "acct-1",
        "channel": "mercado_libre",
        "display_name": "Tienda Uno",
        "status": "enabled",
        "credential_ref": "cred-ref-001",
        "config_profile": '{"listing_type_id":"gold_pro"}',
        "created_at": _FIXED_TS,
    }
    row.update(overrides)
    return row


def _valid_price_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "channel_account_key": "acct-1",
        "channel": "mercado_libre",
        "internal_sku": "SKU-A",
        "price_record_seq": 1,
        "amount": 10990,
        "currency": "CLP",
        "set_by": "alice",
        "occurred_at": _FIXED_TS,
        "note": None,
    }
    row.update(overrides)
    return row


# ------------------------------------------------------------ 注册表（migration 13 冻结在 index 12；尾版从权威注册表派生）

#: migration 13（S6-04A 渠道存储）语句的冻结 checksum（由语句唯一决定；改写即漂移）。
_V13_CHECKSUM = "b52aa046c6aa73fc24f3213332c422fc5297f9d5b609504cecafea4be10583f6"
#: migration 13 语句条数（冻结）。
_V13_STATEMENT_COUNT = 35


def test_registry_is_contiguous_and_migration_13_stays_frozen_at_index_12() -> None:
    """注册表完整连续（版本 1..N）；migration 13 仍冻结在 index 12 且内容未漂移。

    当前尾版**不硬编码**（主线推进时可能大于 16）：版本必须 1..N 连续、名称唯一，
    index 12 之前的名称锚点与 v13 本身（语句条数/checksum）冻结；index 12 之后的
    追加（v14+）由各自领域 schema 测试负责冻结。
    """
    registered = get_migrations()
    tail = len(registered)
    assert [migration.version for migration in registered] == list(range(1, tail + 1))
    assert len({migration.name for migration in registered}) == tail
    # migration 13（渠道存储）仍冻结在 index 12；名称不被改写。
    assert registered[12].version == 13
    assert registered[12].name == _V13_NAME
    # 历史 v1/v4/v12 名称冻结（index 0/3/11；v13 尾部追加不触碰它们）。
    assert registered[0].name == "create-mutation-journal-and-product-revisions"
    assert registered[3].name == "create-sku-registry"
    assert registered[11].name == "create-channel-allocations-and-reallocation"
    # v13 内容未漂移：语句条数与 checksum 冻结（checksum 由语句唯一决定）。
    assert len(registered[12].statements) == _V13_STATEMENT_COUNT
    assert registered[12].checksum == _V13_CHECKSUM
    rebuilt = tuple(
        SchemaMigration(version=m.version, name=m.name, statements=m.statements)
        for m in registered
    )
    assert [r.checksum for r in rebuilt] == [m.checksum for m in registered]


def test_migration_13_statements_cover_all_channel_tables_and_triggers() -> None:
    migration = get_migrations()[12]
    assert migration.name == _V13_NAME
    text = "\n".join(migration.statements)
    for fragment in (
        "CREATE TABLE channel_accounts",
        "CREATE TABLE channel_price_records",
        "CREATE TABLE listing_plans",
        "CREATE TABLE listing_plan_snapshots",
        "CREATE TABLE listing_plan_members",
        "CREATE TABLE channel_listings",
        "CREATE TABLE channel_listing_members",
        "CREATE TABLE submissions",
        "CREATE TABLE submission_attempts",
        "CREATE TABLE channel_jobs",
        "CREATE TABLE channel_observed_snapshots",
        "CREATE TRIGGER channel_price_records_no_update",
        "CREATE TRIGGER listing_plan_snapshots_no_delete",
        "CREATE TRIGGER channel_listings_external_id_once",
        "CREATE TRIGGER submissions_no_rewrite",
        "CREATE TRIGGER submission_attempts_no_delete",
        "CREATE TRIGGER channel_observed_snapshots_no_delete",
        "CREATE UNIQUE INDEX uq_channel_jobs_active_submission",
    ):
        assert fragment in text, fragment


def test_variation_attributes_ride_canonical_content_json_without_schema_change(db_path) -> None:
    """S7-01t 不新增 SQL 列或 schema migration：每 SKU 变体组合属于既有
    ``listing_plan_snapshots.content_json`` canonical 快照（新第六键）。"""
    SQLiteDatabase(db_path).migrate()
    # 任何渠道表都没有 variation_attributes 列（字段只存在于 content_json 文档内）。
    for table in sorted(_CHANNEL_TABLES):
        columns = {column for column, *_ in _table_columns(db_path, table)}
        assert "variation_attributes" not in columns, table
    # 任意 migration 语句都不引用该名字（不含新建列/触发器/索引）。
    for migration in get_migrations():
        text = "\n".join(migration.statements).lower()
        assert "variation_attributes" not in text, migration.version
    # content_json 继续是 Plan 快照承载内容的 JSON 列（列形状不变）。
    assert "content_json" in {
        column for column, *_ in _table_columns(db_path, _PLAN_SNAPSHOT_TABLE)
    }


# ------------------------------------------------------------ fresh 0→权威注册表尾版


def test_fresh_migrate_applies_through_authoritative_tail_and_is_idempotent(db_path) -> None:
    """fresh migrate 完整应用至**权威注册表尾版**；渠道表/trigger 齐备且幂等、只读 ok。"""
    expected = tuple(migration.version for migration in get_migrations())
    assert expected == tuple(range(1, len(expected) + 1))
    tail = expected[-1]
    database = SQLiteDatabase(db_path)
    assert database.schema_version() == 0
    assert database.migrate() == expected
    assert database.schema_version() == tail
    assert _CHANNEL_TABLES <= _tables(db_path)
    assert _V13_TRIGGERS <= _triggers(db_path)
    assert {name for name in _tables(db_path) if name.endswith("_old") or name.endswith("_new")} == set()
    assert database.integrity_check()[0].detail == "ok"
    assert database.foreign_key_check() == ()
    assert database.migrate() == ()
    assert [row[0] for row in _ledger(db_path)] == list(expected)
    assert sum(_count(db_path, table) for table in _CHANNEL_TABLES) == 0


def test_v12_era_ledger_upgrades_cleanly_to_v13_only(db_path, monkeypatch) -> None:
    """v12 旧台账升级只追加应用 version 13（channel），旧版软件数据不动。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:12])
    db = SQLiteDatabase(db_path)
    assert db.migrate() == tuple(range(1, 13))
    assert db.schema_version() == 12
    assert not (_CHANNEL_TABLES & _tables(db_path))
    _seed_sku(db_path, "SKU-A")
    # 新软件（channel v13 时代）只认到 v13：v12 → v13 保持单步升级断言。
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:13])
    assert db.migrate() == (13,)
    assert db.schema_version() == 13
    assert _CHANNEL_TABLES <= _tables(db_path)
    assert db.migrate() == ()
    assert db.foreign_key_check() == ()


def test_channel_table_column_shapes_pks_and_types(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    expected: dict[str, tuple[str, ...]] = {
        _ACCOUNT_TABLE: _ACCOUNT_COLUMNS,
        _PRICE_TABLE: _PRICE_COLUMNS,
        _PLAN_TABLE: _PLAN_COLUMNS,
        _PLAN_SNAPSHOT_TABLE: _PLAN_SNAPSHOT_COLUMNS,
        _PLAN_MEMBER_TABLE: _PLAN_MEMBER_COLUMNS,
        _LISTING_TABLE: _LISTING_COLUMNS,
        _LISTING_MEMBER_TABLE: _LISTING_MEMBER_COLUMNS,
        _SUBMISSION_TABLE: _SUBMISSION_COLUMNS,
        _ATTEMPT_TABLE: _ATTEMPT_COLUMNS,
        _JOB_TABLE: _JOB_COLUMNS,
        _SNAPSHOT_TABLE: _SNAPSHOT_COLUMNS,
    }
    pk_sets: dict[str, tuple[str, ...]] = {
        _ACCOUNT_TABLE: ("channel_account_key",),
        _PRICE_TABLE: ("channel_account_key", "internal_sku", "price_record_seq"),
        _PLAN_TABLE: ("plan_id",),
        _PLAN_SNAPSHOT_TABLE: ("plan_id", "snapshot_seq"),
        _PLAN_MEMBER_TABLE: ("plan_id", "snapshot_seq", "member_ordinal"),
        _LISTING_TABLE: ("channel_account_key", "listing_key"),
        _LISTING_MEMBER_TABLE: ("channel_account_key", "listing_key", "member_key"),
        _SUBMISSION_TABLE: ("submission_id",),
        _ATTEMPT_TABLE: ("attempt_id",),
        _JOB_TABLE: ("job_id",),
        _SNAPSHOT_TABLE: ("channel_account_key", "listing_key"),
    }
    for table, columns in expected.items():
        info = _table_columns(db_path, table)
        assert [column[0] for column in info] == list(columns), table
        pk_columns = tuple(
            name for name, _, _, pk_ordinal in info if pk_ordinal > 0
        )
        assert pk_columns == pk_sets[table], table
        # 全部列 STRICT 声明（INTEGER/TEXT/BLOB），NOT NULL 除可空列。
    # STRICT：抽查数值列声明为 INTEGER。
    for table, column in (
        (_PRICE_TABLE, "amount"),
        (_PRICE_TABLE, "price_record_seq"),
        (_PLAN_SNAPSHOT_TABLE, "stale"),
        (_PLAN_MEMBER_TABLE, "price_clp"),
        (_JOB_TABLE, "status"),
    ):
        info = {c[0]: c for c in _table_columns(db_path, table)}
        if column == "status":
            assert info[column][1] == "TEXT"
        else:
            assert info[column][1] == "INTEGER", (table, column)


def test_channel_no_sensitive_columns_anywhere(db_path) -> None:
    """secret 缺席：除 channel_accounts.credential_ref（不透明引用）外，任何渠道表
    列名都不得形如 token/secret/password/credential/api/key。"""
    SQLiteDatabase(db_path).migrate()
    allowed = {(_ACCOUNT_TABLE, "credential_ref")}
    for table in _CHANNEL_TABLES:
        for name, _, _, _ in _table_columns(db_path, table):
            lowered = name.lower().replace("_", "")
            if (table, name) in allowed:
                continue
            assert not any(fragment in lowered for fragment in _SENSITIVE_FRAGMENTS), (
                table,
                name,
            )


def test_channel_fk_traceability_chain(db_path) -> None:
    """Product→Revision→Plan→Member→Listing→Submission→Attempt 的 FK 声明。"""
    SQLiteDatabase(db_path).migrate()
    assert _fk_pairs(db_path, _PRICE_TABLE) == [
        ("channel_accounts", "channel_account_key", "channel_account_key"),
        ("sku_assignments", "internal_sku", "internal_sku"),
    ]
    assert _fk_pairs(db_path, _PLAN_TABLE) == [
        ("channel_accounts", "channel_account_key", "channel_account_key"),
        ("product_revisions", "product_key", "product_key"),
        ("product_revisions", "revision_id", "source_revision_id"),
        ("sku_product_allocations", "product_key", "product_key"),
    ]
    assert _fk_pairs(db_path, _PLAN_SNAPSHOT_TABLE) == [
        ("listing_plans", "plan_id", "plan_id"),
    ]
    assert _fk_pairs(db_path, _PLAN_MEMBER_TABLE) == [
        ("listing_plan_snapshots", "plan_id", "plan_id"),
        ("listing_plan_snapshots", "snapshot_seq", "snapshot_seq"),
        ("sku_assignments", "internal_sku", "internal_sku"),
    ]
    assert _fk_pairs(db_path, _LISTING_TABLE) == [
        ("channel_accounts", "channel_account_key", "channel_account_key"),
        ("channel_listings", "channel_account_key", "channel_account_key"),
        ("channel_listings", "listing_key", "supersedes_listing_key"),
        ("listing_plans", "plan_id", "created_from_plan_id"),
        ("product_revisions", "product_key", "product_key"),
        ("product_revisions", "revision_id", "source_revision_id"),
        ("sku_product_allocations", "product_key", "product_key"),
    ]
    assert _fk_pairs(db_path, _LISTING_MEMBER_TABLE) == [
        ("channel_listings", "channel_account_key", "channel_account_key"),
        ("channel_listings", "listing_key", "listing_key"),
        ("sku_assignments", "internal_sku", "internal_sku"),
    ]
    assert _fk_pairs(db_path, _SUBMISSION_TABLE) == [
        ("channel_listings", "channel_account_key", "channel_account_key"),
        ("channel_listings", "listing_key", "listing_key"),
        ("listing_plans", "plan_id", "plan_id"),
        ("product_revisions", "revision_id", "source_revision_id"),
        ("submissions", "submission_id", "resubmits_submission_id"),
    ]
    assert _fk_pairs(db_path, _ATTEMPT_TABLE) == [
        ("submissions", "submission_id", "submission_id"),
    ]
    assert _fk_pairs(db_path, _JOB_TABLE) == [
        ("submissions", "submission_id", "submission_id"),
    ]
    assert _fk_pairs(db_path, _SNAPSHOT_TABLE) == [
        ("channel_listings", "channel_account_key", "channel_account_key"),
        ("channel_listings", "listing_key", "listing_key"),
    ]


def test_channel_unique_and_partial_indexes(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    assert _index_column_sets(db_path, _PRICE_TABLE) == {
        ("channel_account_key", "internal_sku", "price_record_seq"),
        ("channel_account_key", "internal_sku", "packaging_id", "price_record_seq"),
    }
    assert _index_column_sets(db_path, _PLAN_SNAPSHOT_TABLE) == {
        ("plan_id", "snapshot_seq"),
    }
    assert _index_column_sets(db_path, _PLAN_MEMBER_TABLE) == {
        ("plan_id", "snapshot_seq", "member_ordinal"),
        ("plan_id", "snapshot_seq", "internal_sku"),
    }
    assert _index_column_sets(db_path, _LISTING_MEMBER_TABLE) == {
        ("channel_account_key", "listing_key", "member_key"),
        ("channel_account_key", "listing_key", "internal_sku"),
    }
    assert _index_column_sets(db_path, _ATTEMPT_TABLE) == {
        ("attempt_id",),
        ("submission_id", "sequence"),
    }
    # Job 部分唯一索引：同一 submission 同时至多一个 pending/running。
    conn = _raw(db_path)
    try:
        partial = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'index'"
            " AND name = 'uq_channel_jobs_active_submission'"
        ).fetchone()
    finally:
        conn.close()
    assert partial is not None
    assert "status IN ('pending', 'running')" in str(partial[1])


def test_channel_fk_rejects_orphan_references(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    _seed_sku(db_path, "SKU-A")
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(conn, _ACCOUNT_TABLE, _valid_account_row())
        # price：孤儿账号 / 孤儿 SKU 拒绝。
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _PRICE_TABLE, _valid_price_row(channel_account_key="ghost"))
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _PRICE_TABLE, _valid_price_row(internal_sku="SKU-NOPE"))
        # account：paris / 未知渠道被 CHECK 拒绝。
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, _ACCOUNT_TABLE, _valid_account_row(
                channel_account_key="acct-2", channel="falabella"))
        # observed snapshot 孤儿 listing 拒绝。
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                _SNAPSHOT_TABLE,
                {"channel_account_key": "acct-1", "listing_key": "L-1",
                 "channel": "mercado_libre", "external_listing_id": None,
                 "observed_at": _FIXED_TS, "values_json": "{}"},
            )
    finally:
        conn.close()
    assert _count(db_path, _PRICE_TABLE) == 0
    assert _count(db_path, _SNAPSHOT_TABLE) == 0


# ------------------------------------------------------------ trigger 语义


def test_channel_append_only_via_triggers(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    _seed_sku(db_path, "SKU-A")
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(conn, _ACCOUNT_TABLE, _valid_account_row())
        _insert(conn, _PRICE_TABLE, _valid_price_row())
    finally:
        conn.close()
    # attempt 行以 FK-off 连接直接插入（隔离 trigger 断言；FK 链由 schema 测试单独验）。
    conn = _raw(db_path)
    try:
        _insert(conn, _ATTEMPT_TABLE, _valid_attempt_row())
    finally:
        conn.close()
    conn = _raw(db_path, foreign_keys=True)
    try:
        for statement in (
            f"UPDATE {_PRICE_TABLE} SET amount = 1",
            f"DELETE FROM {_PRICE_TABLE}",
            f"UPDATE {_ATTEMPT_TABLE} SET outcome = 'succeeded'",
            f"DELETE FROM {_ATTEMPT_TABLE}",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(statement)
    finally:
        conn.close()
    assert _count(db_path, _PRICE_TABLE) == 1
    assert _count(db_path, _ATTEMPT_TABLE) == 1


def test_channel_identity_immutable_via_triggers(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    _seed_sku(db_path, "SKU-A")
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(conn, _ACCOUNT_TABLE, _valid_account_row())
    finally:
        conn.close()
    conn = _raw(db_path, foreign_keys=True)
    try:
        # 账号身份/创建时间不可改写（受控字段 update 合法）。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"UPDATE {_ACCOUNT_TABLE} SET channel_account_key = 'acct-2'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"UPDATE {_ACCOUNT_TABLE} SET created_at = ?", (_LATER_TS,)
            )
        conn.execute(
            f"UPDATE {_ACCOUNT_TABLE} SET status = 'disabled'"
        )
    finally:
        conn.close()
    conn = _raw(db_path)
    try:
        row = conn.execute(
            f"SELECT status FROM {_ACCOUNT_TABLE} WHERE channel_account_key = 'acct-1'"
        ).fetchone()
    finally:
        conn.close()
    assert str(row[0]) == "disabled"


def test_channel_accounts_no_delete(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(conn, _ACCOUNT_TABLE, _valid_account_row())
    finally:
        conn.close()
    conn = _raw(db_path, foreign_keys=True)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"DELETE FROM {_ACCOUNT_TABLE}")
    finally:
        conn.close()


def _seed_revision(db_path: str, *, mutation_id: str = "mut-1",
                   revision_id: str = "rev-1", product_key: str = "pkey-1") -> None:
    conn = _raw(db_path, foreign_keys=True)
    try:
        with conn:
            conn.execute(
                "INSERT INTO mutation_journal (mutation_id, operation, status,"
                " idempotency_key, payload_ref, created_at, updated_at,"
                " completed_at, needs_review_reason)"
                " VALUES (?, 'product.apply', 'completed', ?, NULL, ?, ?, ?, NULL)",
                (mutation_id, f"idem-{mutation_id}", _FIXED_TS, _FIXED_TS, _FIXED_TS),
            )
            conn.execute(
                "INSERT INTO product_revisions (revision_id, product_key,"
                " revision_number, parent_revision_id, product_sha256,"
                " media_manifest_sha256, mutation_id, changed_by, change_reason,"
                " restored_from_revision_id, created_at)"
                " VALUES (?, ?, 1, NULL, ?, ?, ?, 'alice', NULL, NULL, ?)",
                (revision_id, product_key, _HEX64, _HEX64, mutation_id, _FIXED_TS),
            )
    finally:
        conn.close()


def test_listing_plan_identity_and_draft_delete_guard(db_path) -> None:
    """Plan 身份行不可改写；快照不可 UPDATE；只允许删除仍为纯 DRAFT 的计划。"""
    SQLiteDatabase(db_path).migrate()
    _seed_sku(db_path, "SKU-A", product_key="pkey-1")
    _seed_revision(db_path)
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(conn, _ACCOUNT_TABLE, _valid_account_row())
        _insert(conn, _PLAN_TABLE, _valid_plan_row())
        _insert(conn, _PLAN_SNAPSHOT_TABLE, _valid_draft_snapshot_row())
        _insert(
            conn,
            _PLAN_MEMBER_TABLE,
            {"plan_id": "plan-1", "snapshot_seq": 1, "member_ordinal": 1,
             "internal_sku": "SKU-A", "variant_key": "var-A", "price_clp": 10990,
             "publish_quantity": 1, "units_per_sale": 1, "seller_sku": None},
        )
    finally:
        conn.close()
    conn = _raw(db_path, foreign_keys=True)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"UPDATE {_PLAN_TABLE} SET product_key = 'pkey-2'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"UPDATE {_PLAN_SNAPSHOT_TABLE} SET status = 'confirmed'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"UPDATE {_PLAN_MEMBER_TABLE} SET price_clp = 1")
        # 纯 draft 计划允许物理删除（成员 → 快照 → 身份）。
        conn.execute(f"DELETE FROM {_PLAN_MEMBER_TABLE} WHERE plan_id = 'plan-1'")
        conn.execute(f"DELETE FROM {_PLAN_SNAPSHOT_TABLE} WHERE plan_id = 'plan-1'")
        conn.execute(f"DELETE FROM {_PLAN_TABLE} WHERE plan_id = 'plan-1'")
    finally:
        conn.close()
    assert _count(db_path, _PLAN_TABLE) == 0
    # 非 draft 快照存在时：快照/成员/身份行一律不可删（guarded delete trigger）。
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(conn, _PLAN_TABLE, _valid_plan_row())
        _insert(conn, _PLAN_SNAPSHOT_TABLE, _valid_draft_snapshot_row(status="confirmed",
                 payload_extra=True))
    finally:
        conn.close()
    conn = _raw(db_path, foreign_keys=True)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"DELETE FROM {_PLAN_SNAPSHOT_TABLE}")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"DELETE FROM {_PLAN_TABLE} WHERE plan_id = 'plan-1'")
    finally:
        conn.close()


def test_submission_draft_only_delete_and_job_immutable_columns(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    _seed_sku(db_path, "SKU-A", product_key="pkey-1")
    _seed_revision(db_path)
    conn = _raw(db_path, foreign_keys=True)
    try:
        _insert(conn, _ACCOUNT_TABLE, _valid_account_row())
        _insert(conn, _PLAN_TABLE, _valid_plan_row())
        _insert(conn, _PLAN_SNAPSHOT_TABLE, _valid_draft_snapshot_row())
        _insert(conn, _LISTING_TABLE, _valid_listing_row())
        _insert(conn, _SUBMISSION_TABLE, _valid_submission_row(status="draft"))
    finally:
        conn.close()
    conn = _raw(db_path, foreign_keys=True)
    try:
        # draft 可删；非 draft（queued）不可删。
        conn.execute(f"DELETE FROM {_SUBMISSION_TABLE} WHERE submission_id = 'sub-1'")
        _insert(conn, _SUBMISSION_TABLE, _valid_submission_row(status="queued"))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"DELETE FROM {_SUBMISSION_TABLE}")
        # payload/身份列不可改写；状态列可更新。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"UPDATE {_SUBMISSION_TABLE} SET payload_sha256 = ?", ("d" * 64,)
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"UPDATE {_SUBMISSION_TABLE} SET listing_key = 'L-2'")
        conn.execute(
            f"UPDATE {_SUBMISSION_TABLE} SET status = 'sending', updated_at = ?",
            (_FIXED_TS,),
        )
    finally:
        conn.close()


# ------------------------------------------------------------ 非法行矩阵

_ILLEGAL_ACCOUNT_ROWS: list[tuple[str, dict[str, object]]] = [
    ("empty_key", {"channel_account_key": ""}),
    ("space_key", {"channel_account_key": "acct 1"}),
    ("control_key", {"channel_account_key": "acct\n1"}),
    ("unknown_channel", {"channel": "amazon"}),
    ("upper_channel", {"channel": "MERCADO_LIBRE"}),
    ("empty_channel", {"channel": ""}),
    ("unknown_status", {"status": "paused"}),
    ("empty_status", {"status": ""}),
    ("empty_display", {"display_name": ""}),
    ("control_display", {"display_name": "tienda\u0007uno"}),
    ("empty_credential_ref", {"credential_ref": ""}),
    ("space_credential_ref", {"credential_ref": "real secret value here"}),
    ("nonjson_config", {"config_profile": "not-json"}),
    ("array_config", {"config_profile": "[1,2]"}),
    ("naive_created_at", {"created_at": "2026-01-01T00:00:00"}),
    ("short_created_at", {"created_at": "2026-01-01T00:00:00.0+00:00"}),
]

_ILLEGAL_PRICE_ROWS: list[tuple[str, dict[str, object]]] = [
    ("empty_account", {"channel_account_key": ""}),
    ("unknown_channel", {"channel": "paris"}),
    ("bad_channel", {"channel": "falabella"}),
    ("zero_amount", {"amount": 0}),
    ("negative_amount", {"amount": -10}),
    ("text_amount", {"amount": "abc"}),
    ("unknown_currency", {"currency": "USD"}),
    ("lower_currency", {"currency": "clp"}),
    ("empty_set_by_space", {"set_by": "alice bob"}),
    ("naive_occurred_at", {"occurred_at": "2026-01-01T00:00:00"}),
    ("zero_seq", {"price_record_seq": 0}),
    ("negative_seq", {"price_record_seq": -1}),
]

_ILLEGAL_PLAN_SNAPSHOT_ROWS: list[tuple[str, dict[str, object]]] = [
    ("unknown_status", {"status": "pending"}),
    ("empty_status", {"status": ""}),
    ("bad_stale", {"stale": 2}),
    ("stale_without_reasons", {"stale": 1, "stale_reasons_json": "[]"}),
    ("confirmed_without_payload", {"status": "confirmed",
                                   "frozen_payload_bytes": None,
                                   "frozen_payload_sha256": None,
                                   "payload_schema_version": None,
                                   "payload_frozen_at": None}),
    ("confirmed_payload_wrong_sha", {"status": "confirmed",
                                     "payload_extra": True, "sha": "not-hex"}),
    ("draft_with_payload", {"payload_extra": True}),
    ("canceled_no_meta", {"status": "canceled", "canceled_reason": None,
                          "canceled_by": None, "canceled_at": None}),
    ("nonobject_content", {"content_json": "[]"}),
    ("nonarray_refs", {"hero_version_refs_json": "{}"}),
    ("nonarray_reasons", {"stale_reasons_json": "{}"}),
    ("nonarray_validation", {"validation_json": "{}"}),
    ("nonobject_config", {"account_config_json": "[]"}),
    ("zero_seq", {"snapshot_seq": 0}),
    ("naive_updated_at", {"updated_at": "2026-01-01T00:00:00"}),
    ("confirmed_missing_confirmed_meta", {"status": "confirmed"}),
]

_ILLEGAL_SUBMISSION_ROWS: list[tuple[str, dict[str, object]]] = [
    ("unknown_status", {"status": "cancelling"}),
    ("empty_operation", {"operation": ""}),
    ("unknown_operation", {"operation": "delete"}),
    ("empty_status_token", {"status": ""}),
    ("bad_payload_hash", {"payload_sha256": "xyz"}),
    ("upper_payload_hash", {"payload_sha256": "A" * 64}),
    ("zero_naive_frozen", {"payload_frozen_at": "2026-01-01T00:00:00"}),
    ("bad_channel", {"channel": "walmart"}),
    ("empty_payload_schema", {"payload_schema": ""}),
]

_ILLEGAL_JOB_ROWS: list[tuple[str, dict[str, object]]] = [
    ("unknown_status", {"status": "queued"}),
    ("running_without_lease", {"status": "running", "started_at": _FIXED_TS,
                               "lease_owner": None, "lease_expires_at": None}),
    ("terminal_without_finish", {"status": "succeeded", "finished_at": None}),
    ("terminal_without_start", {"status": "succeeded", "started_at": None}),
    ("naive_created_at", {"created_at": "2026-01-01T00:00:00"}),
    ("empty_job_type", {"job_type": ""}),
]


def _valid_attempt_row(**overrides: object) -> dict[str, object]:
    import json as _json

    exchange = {
        "request_headers": {"content-type": "application/json"},
        "request_body": None,
        "response_headers": {},
        "response_body": None,
        "occurred_at": _FIXED_TS,
        "request_id": None,
    }
    row: dict[str, object] = {
        "attempt_id": "att-1",
        "submission_id": "sub-1",
        "sequence": 1,
        "kind": "send",
        "outcome": "succeeded",
        "started_at": _FIXED_TS,
        "finished_at": _LATER_TS,
        "exchange_json": _json.dumps(exchange, sort_keys=True),
        "error_json": None,
        "uncertain_reason": None,
        "note": None,
    }
    row.update(overrides)
    return row


def _valid_plan_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "plan_id": "plan-1",
        "channel": "mercado_libre",
        "channel_account_key": "acct-1",
        "product_key": "pkey-1",
        "source_revision_id": "rev-1",
        "listing_mode": "one_listing_with_variations",
        "adapter_version": "mercado.adapter.v1",
        "rules_version": "rules.v3",
        "schema_version": "mercado.publish.v1",
        "created_by": "alice",
        "created_at": _FIXED_TS,
    }
    row.update(overrides)
    return row


def _valid_draft_snapshot_row(**overrides: object) -> dict[str, object]:
    import json as _json

    overrides = dict(overrides)
    payload_extra = bool(overrides.pop("payload_extra", False))
    sha = overrides.pop("sha", None)
    status = str(overrides.get("status", "draft"))
    has_payload = status != "draft" or payload_extra
    row: dict[str, object] = {
        "plan_id": "plan-1",
        "snapshot_seq": 1,
        "status": status,
        "stale": 0,
        "stale_reasons_json": "[]",
        "content_json": _json.dumps(
            {
                "category_id": "MLU465187",
                "title": "Polerón",
                "description": "",
                "attributes": {"color": "azul"},
                "catalog_snapshot_hash": None,
            },
            sort_keys=True,
        ),
        "account_config_json": _json.dumps(
            {"listing_type_id": "gold_pro"}, sort_keys=True
        ),
        "hero_version_refs_json": _json.dumps(["hero-v1"]),
        "validation_json": _json.dumps(
            [
                {
                    "check": "category_schema",
                    "ok": True,
                    "checked_at": _FIXED_TS,
                    "message": None,
                }
            ],
            sort_keys=True,
        ),
        "updated_at": _FIXED_TS,
        "frozen_payload_bytes": b'{"price_clp":10990}' if has_payload else None,
        "frozen_payload_sha256": (sha if sha is not None else _HEX64)
        if has_payload
        else None,
        "payload_schema_version": "mercado.publish.v1" if has_payload else None,
        "payload_frozen_at": _LATER_TS if has_payload else None,
        "confirmed_by": None,
        "confirmed_at": None,
        "canceled_reason": None,
        "canceled_by": None,
        "canceled_at": None,
    }
    if status == "confirmed":
        row["confirmed_by"] = "alice"
        row["confirmed_at"] = _LATER_TS
    if status in ("canceled", "partially_canceled"):
        row["canceled_reason"] = "r"
        row["canceled_by"] = "alice"
        row["canceled_at"] = _LATER_TS
    row.update(overrides)
    return row


def _valid_listing_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "channel_account_key": "acct-1",
        "listing_key": "L-1",
        "channel": "mercado_libre",
        "listing_mode": "one_listing_with_variations",
        "product_key": "pkey-1",
        "source_revision_id": "rev-1",
        "created_from_plan_id": "plan-1",
        "created_by": "alice",
        "created_at": _FIXED_TS,
        "lifecycle_status": "active",
        "external_listing_id": None,
        "supersedes_listing_key": None,
    }
    row.update(overrides)
    return row


def _valid_submission_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "submission_id": "sub-1",
        "channel": "mercado_libre",
        "channel_account_key": "acct-1",
        "operation": "publish",
        "listing_key": "L-1",
        "plan_id": "plan-1",
        "source_revision_id": "rev-1",
        "payload_bytes": b'{"price_clp":10990}',
        "payload_sha256": _HEX64,
        "payload_schema": "mercado.publish.v1",
        "payload_frozen_at": _FIXED_TS,
        "idempotency_key": None,
        "resubmits_submission_id": None,
        "created_by": "alice",
        "created_at": _FIXED_TS,
        "status": "draft",
        "updated_at": _FIXED_TS,
        "confirmed_at": None,
        "queued_at": None,
        "sending_started_at": None,
        "blocked_reason": None,
        "blocked_at": None,
        "needs_review_reason": None,
        "canceled_reason": None,
        "canceled_by": None,
        "canceled_at": None,
    }
    status = str(row["status"])
    if "status" in overrides:
        status = str(overrides["status"])
    if status == "queued":
        row["queued_at"] = _LATER_TS
    row.update(overrides)
    return row


def _valid_job_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "job_id": "job-1",
        "job_type": "channel.publish",
        "submission_id": "sub-1",
        "created_by": "alice",
        "created_at": _FIXED_TS,
        "status": "pending",
        "updated_at": _FIXED_TS,
        "started_at": None,
        "finished_at": None,
        "note": None,
        "lease_owner": None,
        "lease_expires_at": None,
    }
    status = str(overrides.get("status", row["status"]))
    if status == "running":
        row["started_at"] = _FIXED_TS
        row["lease_owner"] = "worker-1"
        row["lease_expires_at"] = _LATER_TS
    if status in ("succeeded", "failed", "unknown", "canceled"):
        row["started_at"] = _FIXED_TS
        row["finished_at"] = _LATER_TS
    row.update(overrides)
    return row
