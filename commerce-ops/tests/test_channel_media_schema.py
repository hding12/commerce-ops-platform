"""SQLite migration 16（S7-01g3）``create-channel-media-uploads`` schema 测试。

覆盖（真实 tmp_path SQLite + 显式迁移；确定性小规模正反例，无 fuzz）：

- 注册表：migration 16 名称 ``create-channel-media-uploads`` 连续追加在
  index 15（版本连续、无重复、名称唯一）；历史 migration 1–15 的语句/checksum
  不改写（重建校验与注册一致）；当前尾版已推进到 migration 22
  （``create-channel-command-idempotency``，并保留
  ``create-write-authorization`` 的 ``write_authorization`` 表，见
  ``test_sqlite_database.py``/write-authorization 测试）。本文件仍验证 v16 自身
  命名阶段增量语义。
- fresh 0→当前尾版 v22：整批应用、幂等重跑、schema_version、单张 STRICT
  ``channel_media_uploads`` 表列形状、UNIQUE (channel_account_key, sha256)、
  integrity 与 foreign_key_check。
- v15 旧台账升级：只追加应用 version 16，旧台账行 name/checksum 不动。
- 行级 CHECK 矩阵：四状态合法值；跨字段不变量（READY 必须有外部 id 且无失败
  分类、FAILED 必须有固定分类且无外部 id、PENDING/UNKNOWN 两者皆无）；sha256
  形状；身份 token（空/空白/控制字符）；failure_kind 闭合三值；updated_at 不早于
  created_at；(channel_account_key, sha256) 唯一；STRICT 类型拒绝。
- trigger 矩阵：只能以 pending 创建（绕过 Repository 直接写终态行拒绝）；任意行
  拒绝 DELETE（无删除路径）；UPDATE 只允许一次 pending → ready/failed/unknown
  落终态（身份/created_at 不可改写、updated_at 不倒退、终态行完全冻结）。
- 迁移失败整批回滚（非法语句）与 checksum 漂移 fail-closed 由
  ``test_sqlite_database.py`` 通用迁移器测试覆盖，此处不再重复。

本文件只用 tmp_path SQLite 与标准库；不读取或写入任何正式 data root / workspace /
state / secrets / 日志。
"""

from __future__ import annotations

import sqlite3

import pytest

from commerce_ops.infrastructure.sqlite import SQLiteDatabase, get_migrations
from commerce_ops.infrastructure.sqlite import migrations as migrations_module
from commerce_ops.infrastructure.sqlite.migrations import SchemaMigration

_FIXED_TS = "2026-01-01T00:00:00.000000+00:00"
_LATER_TS = "2026-01-02T00:00:00.000000+00:00"
_EARLIER_TS = "2025-01-01T00:00:00.000000+00:00"
_HEX64 = "1eb2c388e0c16bfaf65f9073e14ab237a24b35aece35a689fe90d7ad7a4269e8"
_HEX64_OTHER = "5c4f51d0d8e02af09a1d3d6ffde4f4d9a2d02f88d8697d52d9965946c0b243f4"
_HEX64_THIRD = "9" * 64

_V16_NAME = "create-channel-media-uploads"
_V17_NAME = "create-write-authorization"
_UPLOAD_TABLE = "channel_media_uploads"
_WRITE_AUTH_TABLE = "write_authorization"

_UPLOAD_COLUMNS = (
    "upload_id",
    "channel_account_key",
    "media_id",
    "sha256",
    "status",
    "created_at",
    "updated_at",
    "external_picture_id",
    "failure_kind",
)

_UPLOAD_TRIGGERS = frozenset(
    {
        "channel_media_uploads_pending_only_insert",
        "channel_media_uploads_no_delete",
        "channel_media_uploads_settle_only_update",
    }
)


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "channel_media.db")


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


def _insert_pending(
    path: str,
    *,
    upload_id: str = "upl-1",
    account: str = "acct-1",
    media: str = "m-sku-a-hero",
    sha256: str = _HEX64,
    created_at: str = _FIXED_TS,
    updated_at: str = _FIXED_TS,
    status: str = "pending",
    external_picture_id: object = None,
    failure_kind: object = None,
) -> None:
    conn = _raw(path)
    try:
        conn.execute(
            "INSERT INTO channel_media_uploads (upload_id, channel_account_key,"
            " media_id, sha256, status, created_at, updated_at,"
            " external_picture_id, failure_kind)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                upload_id,
                account,
                media,
                sha256,
                status,
                created_at,
                updated_at,
                external_picture_id,
                failure_kind,
            ),
        )
    finally:
        conn.close()


# ------------------------------------------------------------ 注册表（v16 index15 / v17 历史 / v22 尾版）


def test_registry_is_contiguous_and_v17_write_authorization_is_preserved() -> None:
    """完整注册表连续；migration 16/17/19 历史身份保留，当前尾版为 migration 22。"""
    registered = get_migrations()
    assert [migration.version for migration in registered] == list(range(1, len(registered) + 1))
    assert len({migration.name for migration in registered}) == len(registered)
    # migration 16（本文件命名阶段）在 index 15，identity 冻结未被改写。
    assert registered[15].version == 16
    assert registered[15].name == _V16_NAME
    # v15（guarded delete）在 index 14 保持冻结，名称不被改写。
    assert registered[14].version == 15
    assert registered[14].name == "enable-discard-of-unstarted-reallocation-plans"
    # migration 17（S7-05A）在 index 16 保留为历史版本。
    assert registered[16].version == 17
    assert registered[16].name == _V17_NAME
    assert registered[18].version == 19
    assert registered[18].name == "enable-aborted-product-apply-mutations"
    assert registered[-1].version == 22
    assert registered[-1].name == "create-channel-command-idempotency"
    # 重建校验：checksum 由语句文本稳定派生，注册与重建一致（历史不改写）。
    rebuilt = tuple(
        SchemaMigration(version=m.version, name=m.name, statements=m.statements)
        for m in registered
    )
    assert [r.checksum for r in rebuilt] == [m.checksum for m in registered]


def test_migration_16_statements_cover_table_triggers_and_constraints() -> None:
    migration = get_migrations()[15]
    assert migration.name == _V16_NAME
    text = "\n".join(migration.statements)
    for fragment in (
        "CREATE TABLE channel_media_uploads",
        "upload_id           TEXT PRIMARY KEY NOT NULL",
        "channel_account_key TEXT NOT NULL",
        "UNIQUE (channel_account_key, sha256)",
        "CHECK (status IN ('pending', 'ready', 'failed'",
        "CHECK (updated_at >= created_at)",
        "CHECK ((status = 'pending' AND external_picture_id IS NULL",
        "CREATE TRIGGER channel_media_uploads_pending_only_insert",
        "CREATE TRIGGER channel_media_uploads_no_delete",
        "CREATE TRIGGER channel_media_uploads_settle_only_update",
        ") STRICT",
    ):
        assert fragment in text, fragment


# ------------------------------------------------------------ fresh 0→当前尾版（v19）


def test_fresh_migrate_applies_through_current_tail_and_is_idempotent(db_path) -> None:
    """fresh migrate 完整应用至当前尾版 v19（保留 v16/v17 表）；表/trigger
    齐备且幂等、只读检查 ok。"""
    database = SQLiteDatabase(db_path)
    assert database.schema_version() == 0
    expected = tuple(migration.version for migration in get_migrations())
    assert database.migrate() == expected
    assert database.schema_version() == expected[-1]
    assert _UPLOAD_TABLE in _tables(db_path)
    assert _UPLOAD_TRIGGERS <= _triggers(db_path)
    assert _WRITE_AUTH_TABLE in _tables(db_path)
    assert {name for name in _tables(db_path) if name.endswith("_old") or name.endswith("_new")} == set()
    assert database.integrity_check()[0].detail == "ok"
    assert database.foreign_key_check() == ()
    assert database.migrate() == ()
    assert len(_ledger(db_path)) == len(expected)
    assert _count(db_path) == 0


def test_v15_era_ledger_upgrades_cleanly_to_v16_only(db_path, monkeypatch) -> None:
    """v15 旧台账升级只追加应用 version 16（channel media uploads），旧行不动。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:15])
    db = SQLiteDatabase(db_path)
    assert db.migrate() == tuple(range(1, 16))
    assert db.schema_version() == 15
    assert _UPLOAD_TABLE not in _tables(db_path)
    # 本测试隔离 v16 单步增量：以「只认到 v16 的软件」复验升级（v16 之后追加的
    # v17 write_authorization 完整升级由 fresh/registry 断言另行覆盖），v15 → v16
    # 保持单步追加，v1–15 台账不改写。
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:16])
    assert db.migrate() == (16,)
    assert db.schema_version() == 16
    assert _UPLOAD_TABLE in _tables(db_path)
    assert _UPLOAD_TRIGGERS <= _triggers(db_path)
    assert db.migrate() == ()
    ledger = _ledger(db_path)
    assert [version for version, _, _ in ledger] == list(range(1, 17))
    assert ledger[14][1:] == (real[14].name, real[14].checksum)
    assert ledger[15][1:] == (real[15].name, real[15].checksum)
    assert db.foreign_key_check() == ()


def _count(path: str) -> int:
    conn = _raw(path)
    try:
        row = conn.execute("SELECT count(*) FROM channel_media_uploads").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0])


# ------------------------------------------------------------ 表结构


def test_upload_table_column_shapes_pks_types_and_unique(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    columns = _table_columns(db_path, _UPLOAD_TABLE)
    assert [column[0] for column in columns] == list(_UPLOAD_COLUMNS)
    # 全部 TEXT 且 NOT NULL（external_picture_id/failure_kind 为可空结果列）。
    for name, type_, notnull, pk in columns:
        assert type_ == "TEXT"
        if name in ("external_picture_id", "failure_kind"):
            assert notnull is False and pk == 0
        else:
            assert notnull is True
    assert [(name, pk) for name, _, _, pk in columns] == [
        ("upload_id", 1),
        ("channel_account_key", 0),
        ("media_id", 0),
        ("sha256", 0),
        ("status", 0),
        ("created_at", 0),
        ("updated_at", 0),
        ("external_picture_id", 0),
        ("failure_kind", 0),
    ]
    # READY 缓存键唯一：同账号同内容至多一行。
    assert ("channel_account_key", "sha256") in _index_column_sets(db_path, _UPLOAD_TABLE)


# ------------------------------------------------------------ 行级 CHECK 矩阵


def test_upload_row_level_checks_reject_invalid_rows(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    # 非法 status。
    with pytest.raises(sqlite3.IntegrityError):
        _insert_pending(db_path, status="uploading")
    # sha256 形状：长度必须 64 且只含小写十六进制。
    with pytest.raises(sqlite3.IntegrityError):
        _insert_pending(db_path, sha256="xyz")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_pending(db_path, sha256="G" * 64)
    with pytest.raises(sqlite3.IntegrityError):
        _insert_pending(db_path, sha256="")
    # 身份 token：拒绝空 / 空白 / 控制字符。
    with pytest.raises(sqlite3.IntegrityError):
        _insert_pending(db_path, upload_id="")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_pending(db_path, account="acct 1")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_pending(db_path, media="m-1\u0001hero")
    # 时间线：updated_at 不得早于 created_at。
    with pytest.raises(sqlite3.IntegrityError):
        _insert_pending(db_path, created_at=_LATER_TS, updated_at=_FIXED_TS)
    assert _count(db_path) == 0


def test_upload_unique_content_key_forbids_second_row(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    _insert_pending(db_path)
    # 同 (channel_account_key, sha256) 第二行（即使 media_id/upload_id 不同）拒绝。
    with pytest.raises(sqlite3.IntegrityError):
        _insert_pending(db_path, upload_id="upl-2", media="m-same-content")
    # 同账号不同 sha256 → 允许（不同内容各一行）。
    _insert_pending(db_path, upload_id="upl-2", sha256=_HEX64_OTHER)
    assert _count(db_path) == 2


def _settle(
    path: str,
    *,
    to_status: str,
    external: object = None,
    kind: object = None,
    upload_id: str = "upl-1",
) -> None:
    """把指定 pending 行以给定形状 settle（绕过 Repository，纯 DB 约束验证）。"""
    conn = _raw(path)
    try:
        conn.execute(
            "UPDATE channel_media_uploads SET status = ?, external_picture_id = ?,"
            " failure_kind = ?, updated_at = ? WHERE upload_id = ?",
            (to_status, external, kind, _LATER_TS, upload_id),
        )
    finally:
        conn.close()


def test_upload_cross_field_check_matrix(db_path) -> None:
    """跨字段不变量：READY 必须带外部 id、FAILED 必须带固定分类、其余两者皆无。"""
    SQLiteDatabase(db_path).migrate()
    # READY 缺外部 id / 带失败分类 → 拒绝。
    _insert_pending(db_path)
    for overrides in (
        dict(to_status="ready"),
        dict(to_status="ready", external="PIC-m-1", kind="rejected"),
    ):
        with pytest.raises(sqlite3.IntegrityError):
            _settle(db_path, **overrides)
    # FAILED 缺分类 / 带外部 id → 拒绝。
    with pytest.raises(sqlite3.IntegrityError):
        _settle(db_path, to_status="failed")
    with pytest.raises(sqlite3.IntegrityError):
        _settle(db_path, to_status="failed", external="PIC-m-1", kind="rejected")
    # 非法失败分类 → 拒绝。
    with pytest.raises(sqlite3.IntegrityError):
        _settle(db_path, to_status="failed", kind="expired")
    # PENDING/UNKNOWN 携带任何结果 → 拒绝（unknown 属“可能已发送”，无结果可写）。
    with pytest.raises(sqlite3.IntegrityError):
        _settle(db_path, to_status="unknown", external="PIC-m-1")
    with pytest.raises(sqlite3.IntegrityError):
        _settle(db_path, to_status="pending", external="PIC-m-1")
    # 合法形状逐一验证（每次基于新的 pending 行）。
    _settle(db_path, to_status="ready", external="PIC-m-1")
    _insert_pending(db_path, upload_id="upl-2", sha256=_HEX64_OTHER)
    _settle(db_path, to_status="failed", kind="channel_error", upload_id="upl-2")
    _insert_pending(db_path, upload_id="upl-3", sha256=_HEX64_THIRD)
    _settle(db_path, to_status="unknown", upload_id="upl-3")
    rows = _raw(db_path).execute(
        "SELECT upload_id, status, external_picture_id, failure_kind"
        " FROM channel_media_uploads ORDER BY upload_id"
    ).fetchall()
    assert [(str(r[0]), str(r[1]), r[2], r[3]) for r in rows] == [
        ("upl-1", "ready", "PIC-m-1", None),
        ("upl-2", "failed", None, "channel_error"),
        ("upl-3", "unknown", None, None),
    ]


# ------------------------------------------------------------ trigger 矩阵


def test_upload_trigger_matrix(db_path) -> None:
    """只能以 pending 创建；无 delete；UPDATE 只允许一次 pending→终态 settle。"""
    SQLiteDatabase(db_path).migrate()
    # 绕过 Repository 直接写非 pending 行 → 拒绝。
    for overrides in (
        dict(status="ready", external_picture_id="PIC-m-1", failure_kind=None),
        dict(status="failed", external_picture_id=None, failure_kind="rejected"),
        dict(status="unknown", external_picture_id=None, failure_kind=None),
    ):
        with pytest.raises(sqlite3.IntegrityError):
            _insert_pending(db_path, upload_id="raw-x", **overrides)
    # 合法 pending 创建后：
    _insert_pending(db_path)
    conn = _raw(db_path)
    try:
        # DELETE 一律拒绝（无删除路径）。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM channel_media_uploads WHERE upload_id = 'upl-1'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM channel_media_uploads")
        # pending 行身份/内容不可改写。
        for statement in (
            "UPDATE channel_media_uploads SET media_id = 'm-other'"
            " WHERE upload_id = 'upl-1'",
            "UPDATE channel_media_uploads SET channel_account_key = 'acct-2'"
            " WHERE upload_id = 'upl-1'",
            "UPDATE channel_media_uploads SET sha256 = '" + _HEX64_OTHER + "'"
            " WHERE upload_id = 'upl-1'",
            "UPDATE channel_media_uploads SET created_at = '" + _LATER_TS + "'"
            " WHERE upload_id = 'upl-1'",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(statement)
        # pending 保持 pending（只改 updated_at）→ 拒绝；updated_at 倒退 → 拒绝。
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE channel_media_uploads SET updated_at = '" + _LATER_TS + "'"
                " WHERE upload_id = 'upl-1'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE channel_media_uploads SET status = 'failed',"
                " failure_kind = 'rejected', updated_at = '" + _EARLIER_TS + "'"
                " WHERE upload_id = 'upl-1'"
            )
        # 合法 settle：pending → ready 一次。
        conn.execute(
            "UPDATE channel_media_uploads SET status = 'ready',"
            " external_picture_id = 'PIC-m-1', updated_at = '" + _LATER_TS + "'"
            " WHERE upload_id = 'upl-1'"
        )
    finally:
        conn.close()
    # 终态完全冻结：ready 行的任何 UPDATE（含换状态/改结果/推进时间）一律拒绝。
    conn = _raw(db_path)
    try:
        for statement in (
            "UPDATE channel_media_uploads SET status = 'failed',"
            " failure_kind = 'rejected' WHERE upload_id = 'upl-1'",
            "UPDATE channel_media_uploads SET external_picture_id = 'PIC-other'"
            " WHERE upload_id = 'upl-1'",
            "UPDATE channel_media_uploads SET updated_at = '" + _LATER_TS + "'"
            " WHERE upload_id = 'upl-1'",
            "UPDATE channel_media_uploads SET status = 'ready'"
            " WHERE upload_id = 'upl-1'",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(statement)
    finally:
        conn.close()
