"""SQLite 基础设施（连接/事务/迁移/完整性检查）测试（S1-02）。"""

from __future__ import annotations

import datetime as dt
import sqlite3
import threading

import pytest

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ErrorCode,
)
from commerce_ops.infrastructure.sqlite import (
    ForeignKeyViolation,
    IntegrityIssue,
    SQLiteDatabase,
    get_migrations,
)
from commerce_ops.infrastructure.sqlite import migrations as migrations_module
from commerce_ops.infrastructure.sqlite.migrations import SchemaMigration

_FIXED_TS = "2026-01-01T00:00:00.000000+00:00"
_HEX64 = "a" * 64


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "infra.db")


def _raw(path: str, *, foreign_keys: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(path, autocommit=True)
    if foreign_keys:
        conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _seed_raw_mutation(path: str, mutation_id: str = "mut-1") -> None:
    conn = _raw(path)
    try:
        conn.execute(
            "INSERT INTO mutation_journal (mutation_id, operation, status, idempotency_key,"
            " payload_ref, created_at, updated_at, completed_at, needs_review_reason)"
            " VALUES (?, 'product.apply', 'pending', NULL, NULL, ?, ?, NULL, NULL)",
            (mutation_id, _FIXED_TS, _FIXED_TS),
        )
    finally:
        conn.close()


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


# ------------------------------------------------------------ 路径与构造


def test_database_requires_explicit_path() -> None:
    with pytest.raises(ConfigurationError):
        SQLiteDatabase(None)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError):
        SQLiteDatabase(123)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError):
        SQLiteDatabase("   ")
    with pytest.raises(ConfigurationError):
        SQLiteDatabase("bad\npath")


def test_database_path_is_stripped_to_canonical_value(tmp_path) -> None:
    target = str(tmp_path / "ok.db")
    db = SQLiteDatabase(f"  {target}  ")
    assert db.path == target  # 返回 stripped 规范值
    assert SQLiteDatabase("\t" + target + "\t").path == target
    with pytest.raises(ConfigurationError):
        SQLiteDatabase("   ")


def test_database_accepts_pathlike_and_validates_busy_timeout(tmp_path) -> None:
    db = SQLiteDatabase(tmp_path / "ok.db")
    assert db.path == str(tmp_path / "ok.db")
    assert SQLiteDatabase(str(tmp_path / "x.db"), busy_timeout_ms=0).path == str(tmp_path / "x.db")
    for bad in (True, -1, "5000", 1.5):
        with pytest.raises(ConfigurationError):
            SQLiteDatabase(str(tmp_path / "x.db"), busy_timeout_ms=bad)  # type: ignore[arg-type]


# ------------------------------------------------------------ 连接 factory


def test_connect_returns_independent_connections_with_required_pragmas(db_path) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    first = db.connect()
    second = db.connect()
    try:
        assert first is not second
        assert not first.in_transaction
        assert int(first.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
        assert int(first.execute("PRAGMA busy_timeout").fetchone()[0]) == 5_000
        assert int(second.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
        # 行工厂支持按列名读取
        row = first.execute(
            "SELECT version, name FROM schema_migrations WHERE version = 1"
        ).fetchone()
        assert row["version"] == 1
        assert row["name"].startswith("create-")
    finally:
        first.close()
        second.close()


# ------------------------------------------------------------ 事务助手


def test_transaction_commits_on_success_and_rolls_back_on_error(db_path) -> None:
    db = SQLiteDatabase(db_path)
    conn = _raw(db_path)
    conn.execute("CREATE TABLE scratch (v TEXT)")
    conn.close()

    c1 = db.connect()
    try:
        with db.transaction(c1):
            c1.execute("INSERT INTO scratch VALUES ('kept')")
        assert not c1.in_transaction
        # 提交对其他连接可见
        other = _raw(db_path)
        try:
            assert other.execute("SELECT count(*) FROM scratch").fetchone()[0] == 1
        finally:
            other.close()

        with pytest.raises(RuntimeError, match="boom"):
            with db.transaction(c1):
                c1.execute("INSERT INTO scratch VALUES ('discarded')")
                raise RuntimeError("boom")
        assert not c1.in_transaction
        other = _raw(db_path)
        try:
            assert other.execute("SELECT count(*) FROM scratch").fetchone()[0] == 1
        finally:
            other.close()
    finally:
        c1.close()


def test_transaction_rejects_nesting_and_leaves_no_open_transaction(db_path) -> None:
    db = SQLiteDatabase(db_path)
    conn = _raw(db_path)
    conn.execute("CREATE TABLE scratch (v TEXT)")
    conn.close()
    c1 = db.connect()
    try:
        with db.transaction(c1):
            with pytest.raises(CommerceOpsError):
                with db.transaction(c1):
                    c1.execute("INSERT INTO scratch VALUES ('x')")
        assert not c1.in_transaction
    finally:
        c1.close()


# ------------------------------------------------------------ 迁移


def test_migrate_is_idempotent_and_creates_only_frozen_tables(db_path) -> None:
    db = SQLiteDatabase(db_path)
    assert db.schema_version() == 0
    assert db.migrate() == (1, 2)
    assert db.schema_version() == 2
    # S1-02 三张表 + S1-05A 两张表；audit 追加式 trigger 不属于 table
    assert _tables(db_path) == {
        "schema_migrations",
        "mutation_journal",
        "product_revisions",
        "audit_events",
        "system_state",
    }
    assert _triggers(db_path) == {"audit_events_no_update", "audit_events_no_delete"}
    assert db.migrate() == ()  # 幂等：重复执行不重复写
    ledger = _ledger(db_path)
    assert len(ledger) == 2
    version, name, checksum = ledger[0]
    assert version == 1
    assert name == "create-mutation-journal-and-product-revisions"
    registered = get_migrations()
    assert registered[0].version == 1
    assert checksum == registered[0].checksum
    assert name == registered[0].name
    version, name, checksum = ledger[1]
    assert version == 2
    assert name == "create-audit-and-system-state"
    assert registered[1].version == 2
    assert checksum == registered[1].checksum
    assert name == registered[1].name

    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT applied_at FROM schema_migrations WHERE version = 1"
        ).fetchone()
        parsed = dt.datetime.fromisoformat(str(row[0]))
        assert parsed.tzinfo is not None
        assert parsed.utcoffset() == dt.timedelta(0)
    finally:
        conn.close()


def test_migrate_fails_closed_on_unknown_higher_version(db_path) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    conn = _raw(db_path)
    conn.execute(
        "INSERT INTO schema_migrations (version, name, checksum, applied_at) VALUES (?, ?, ?, ?)",
        (99, "future-version", "f" * 64, _FIXED_TS),
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        db.migrate()
    error = exc_info.value
    assert error.code is ErrorCode.CONFIGURATION
    assert error.details["reason"] == "unknown_schema_version"
    assert str(db_path) not in str(error)
    assert str(db_path) not in repr(error)
    # fail-closed：台账保持原状，没有部分写入
    assert [row[0] for row in _ledger(db_path)] == [1, 2, 99]


def test_migrate_fails_closed_on_checksum_drift(db_path) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    conn = _raw(db_path)
    conn.execute(
        "UPDATE schema_migrations SET checksum = ? WHERE version = 1", ("d" * 64,)
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        db.migrate()
    assert exc_info.value.details["reason"] == "checksum_drift"


def test_migrate_fails_closed_on_name_drift(db_path) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    conn = _raw(db_path)
    conn.execute("UPDATE schema_migrations SET name = 'tampered-name' WHERE version = 1")
    conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        db.migrate()
    assert exc_info.value.details["reason"] == "checksum_drift"


def test_migrate_fails_closed_on_ledger_gap(db_path, monkeypatch) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    real = get_migrations()
    fake = lambda version: SchemaMigration(  # noqa: E731
        version=version, name=f"fake-v{version}", statements=("SELECT 1",)
    )
    patched = (real[0], real[1], fake(3), fake(4))
    monkeypatch.setattr(migrations_module, "MIGRATIONS", patched)
    fourth = patched[3]
    conn = _raw(db_path)
    conn.execute(
        "INSERT INTO schema_migrations (version, name, checksum, applied_at) VALUES (?, ?, ?, ?)",
        (4, fourth.name, fourth.checksum, _FIXED_TS),
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        db.migrate()
    assert exc_info.value.details["reason"] == "migration_gap"


def test_migrate_fails_closed_on_invalid_registry(db_path, monkeypatch) -> None:
    real = get_migrations()
    fake = lambda version: SchemaMigration(  # noqa: E731
        version=version, name=f"fake-v{version}", statements=("SELECT 1",)
    )
    cases = {
        "registry_empty": (),
        "registry_duplicate_version": (real[0], real[0]),
        "registry_versions_must_start_at_one": (fake(2),),
        "registry_versions_not_contiguous": (real[0], fake(3)),
    }
    for reason, patched in cases.items():
        db = SQLiteDatabase(db_path + f".{reason}.db")
        monkeypatch.setattr(migrations_module, "MIGRATIONS", patched)
        with pytest.raises(ConfigurationError) as exc_info:
            db.migrate()
        assert exc_info.value.details["reason"] == reason


def test_migrate_rolls_back_failed_version(db_path, monkeypatch) -> None:
    db = SQLiteDatabase(db_path)
    monkeypatch.setattr(
        migrations_module,
        "MIGRATIONS",
        (
            SchemaMigration(
                version=1,
                name="broken-migration",
                statements=(
                    "CREATE TABLE partial_mig_test (v INTEGER)",
                    "THIS IS NOT VALID SQL;",
                ),
            ),
        ),
    )
    with pytest.raises(ConfigurationError):
        db.migrate()
    # 事务回滚：失败版本的 DDL 不留半版，台账无该版本
    assert "partial_mig_test" not in _tables(db_path)
    assert _ledger(db_path) == []
    monkeypatch.undo()
    # 恢复真实注册表后可正常迁移（不残留半版状态）
    assert db.migrate() == (1, 2)
    assert "partial_mig_test" not in _tables(db_path)


def test_concurrent_migrate_is_idempotent_and_both_succeed(db_path) -> None:
    """两个并发 migrate() 都成功，且只有一个返回新应用版本（IMMEDIATE 锁内重读台账）。"""
    database_a = SQLiteDatabase(db_path)
    database_b = SQLiteDatabase(db_path)
    results: list[object] = []
    errors: list[Exception] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def run(database: SQLiteDatabase) -> None:
        try:
            barrier.wait(timeout=10)
            newly = database.migrate()
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
            return
        with lock:
            results.append(newly)

    threads = [
        threading.Thread(target=run, args=(database_a,)),
        threading.Thread(target=run, args=(database_b,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert sorted(results) == [(), (1, 2)]
    # 台账只有两行，schema 就绪；再次 migrate 仍幂等
    assert len(_ledger(db_path)) == 2
    assert database_a.schema_version() == 2
    assert SQLiteDatabase(db_path).migrate() == ()


# ------------------------------------------------------------ migration 2（S1-05A）


def test_v1_ledger_upgrades_to_v2_without_reapplying_v1(db_path, monkeypatch) -> None:
    """旧软件（只认识 version 1）迁移到 version 1 后，升级版软件只追加 version 2。"""
    real = get_migrations()
    v1 = real[0]
    monkeypatch.setattr(migrations_module, "MIGRATIONS", (v1,))
    db = SQLiteDatabase(db_path)
    assert db.migrate() == (1,)
    assert db.schema_version() == 1
    monkeypatch.undo()
    # 升级到当前软件：只应用 version 2，不重放 version 1
    assert db.migrate() == (2,)
    assert db.schema_version() == 2
    ledger = _ledger(db_path)
    assert [row[0] for row in ledger] == [1, 2]
    # version 1 的名称与 checksum 未变（已发布 migration 不被改写）
    assert ledger[0][1] == real[0].name
    assert ledger[0][2] == real[0].checksum
    assert ledger[1][1] == "create-audit-and-system-state"
    assert ledger[1][2] == real[1].checksum
    assert _tables(db_path) == {
        "schema_migrations",
        "mutation_journal",
        "product_revisions",
        "audit_events",
        "system_state",
    }


def test_migrate_fails_closed_on_v2_checksum_drift(db_path) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    conn = _raw(db_path)
    conn.execute(
        "UPDATE schema_migrations SET checksum = ? WHERE version = 2", ("d" * 64,)
    )
    conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        db.migrate()
    assert exc_info.value.details == {"reason": "checksum_drift", "version": 2}
    # 台账未被部分改写
    assert len(_ledger(db_path)) == 2


def test_migrate_rolls_back_failed_v2_as_whole_batch(db_path, monkeypatch) -> None:
    """version 2 失败时整批回滚：v1 的 DDL 与台账登记都不残留。"""
    real = get_migrations()
    v1 = SchemaMigration(
        version=1,
        name=real[0].name,
        statements=real[0].statements,
    )
    broken_v2 = SchemaMigration(
        version=2,
        name="create-audit-and-system-state",
        statements=(
            "CREATE TABLE partial_v2_table (v INTEGER)",
            "THIS IS NOT VALID SQL;",
        ),
    )
    monkeypatch.setattr(migrations_module, "MIGRATIONS", (v1, broken_v2))
    db = SQLiteDatabase(db_path)
    with pytest.raises(ConfigurationError):
        db.migrate()
    # 整批回滚：无半版表、无任何台账登记
    assert "partial_v2_table" not in _tables(db_path)
    assert "audit_events" not in _tables(db_path)
    assert "system_state" not in _tables(db_path)
    assert _ledger(db_path) == []
    monkeypatch.undo()
    # 恢复真实注册表后可完整迁移到 2
    assert db.migrate() == (1, 2)
    assert "partial_v2_table" not in _tables(db_path)
    assert {"audit_events", "system_state"} <= _tables(db_path)
    assert [row[0] for row in _ledger(db_path)] == [1, 2]


# ------------------------------------------------------------ 完整性检查（只读）


def test_integrity_and_foreign_key_checks_are_read_only_and_structured(db_path) -> None:
    db = SQLiteDatabase(db_path)
    db.migrate()
    import pathlib

    database_file = pathlib.Path(db_path)

    # 只读检查本身不改文件
    before_reads = database_file.read_bytes()
    assert db.integrity_check() == (IntegrityIssue(detail="ok"),)
    assert db.foreign_key_check() == ()
    assert database_file.read_bytes() == before_reads

    # 先建合法 mutation，使唯一剩余失效引用为「同商品 parent 缺失」
    _seed_raw_mutation(db_path, mutation_id="mut-1")
    conn = _raw(db_path, foreign_keys=False)
    try:
        conn.execute(
            "INSERT INTO product_revisions"
            " (revision_id, product_key, revision_number, parent_revision_id,"
            "  product_sha256, media_manifest_sha256, mutation_id, changed_by,"
            "  change_reason, restored_from_revision_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("rev-orphan", "cal-0001", 1, "missing-parent", _HEX64, _HEX64, "mut-1", "alice", None, None, _FIXED_TS),
        )
    finally:
        conn.close()

    before_checks = database_file.read_bytes()
    violations = db.foreign_key_check()
    assert len(violations) == 1
    violation = violations[0]
    assert isinstance(violation, ForeignKeyViolation)
    assert violation.table == "product_revisions"
    assert violation.parent == "product_revisions"
    assert isinstance(violation.fkid, int)
    assert isinstance(violation.rowid, int)
    # integrity_check 检查 b-tree 完整性，仍应为 ok
    assert db.integrity_check() == (IntegrityIssue(detail="ok"),)
    # 只读检查不修改文件、不产生 sidecar 文件
    assert database_file.read_bytes() == before_checks
    leftover = [p.name for p in database_file.parent.iterdir() if p.name != database_file.name]
    assert leftover == []


def test_schema_version_does_not_create_missing_database(db_path) -> None:
    import pathlib

    target = pathlib.Path(db_path)
    assert not target.exists()
    db = SQLiteDatabase(db_path)
    assert db.schema_version() == 0
    # 只读查询：文件不存在时直接返回 0，不创建文件、无 sidecar、不抛错、不泄漏路径
    assert not target.exists()
    assert list(target.parent.iterdir()) == []
    # 已迁移库仍返回正确版本（经只读连接查询）
    db.migrate()
    assert target.exists()
    assert db.schema_version() == 2
    assert SQLiteDatabase(db_path).schema_version() == 2


def test_schema_version_reads_existing_unmigrated_database(db_path) -> None:
    import pathlib

    # 制造一个已存在但从未迁移的空库文件（等价于外部预创建场景）
    SQLiteDatabase(db_path).connect().close()
    target = pathlib.Path(db_path)
    assert target.exists()
    assert SQLiteDatabase(db_path).schema_version() == 0


def test_read_only_checks_require_existing_database(db_path) -> None:
    db = SQLiteDatabase(db_path)
    with pytest.raises(ConfigurationError) as exc_info:
        db.integrity_check()
    assert exc_info.value.details["reason"] == "missing_database"
    with pytest.raises(ConfigurationError):
        db.foreign_key_check()
