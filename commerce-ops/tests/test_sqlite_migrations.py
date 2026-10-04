from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite import migrations as migrations_module
from commerce_ops.infrastructure.sqlite.migrations import current_schema_version, get_migrations


def test_migration21_machine_identity_is_atomic_and_idempotent(tmp_path):
    db = SQLiteDatabase(tmp_path / "catalog.db")
    assert current_schema_version() == 21
    assert db.migrate()[-1] == 21
    assert db.migrate() == ()
    conn = db.connect()
    try:
        assert conn.execute("select count(*) from catalog_categories").fetchone()[0] == 43
        assert conn.execute("select taxonomy_version from catalog_taxonomy_state where id=1").fetchone()[0] == 1
        assert [row[0] for row in conn.execute("select version from schema_migrations order by version")] == list(range(1, 22))
        assert conn.execute("select count(*) from machine_credentials").fetchone()[0] == 0
        assert conn.execute("select count(*) from machine_credential_audit").fetchone()[0] == 0
    finally:
        conn.close()


def test_migration_tail_has_stable_v21_name():
    migration = get_migrations()[-1]
    assert migration.version == 21
    assert migration.name == "create-machine-identity-credentials"


def test_schema19_database_upgrades_to21_without_history_drift(tmp_path, monkeypatch):
    db = SQLiteDatabase(tmp_path / "catalog.db")
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:19])
    assert db.migrate() == tuple(range(1, 20))
    conn = db.connect()
    try:
        conn.execute("INSERT INTO mutation_journal(mutation_id,operation,status,created_at,updated_at) VALUES('legacy','catalog.legacy','pending','2026-01-01T00:00:00.000000+00:00','2026-01-01T00:00:00.000000+00:00')")
    finally:
        conn.close()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real)
    assert db.migrate() == (20, 21)
    conn = db.connect()
    try:
        assert conn.execute("select status from mutation_journal where mutation_id='legacy'").fetchone()[0] == "pending"
    finally:
        conn.close()
    assert db.integrity_check()[0].detail == "ok"
    assert db.foreign_key_check() == ()
