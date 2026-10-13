from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite import migrations as migrations_module
from commerce_ops.infrastructure.sqlite.migrations import current_schema_version, get_migrations


def test_migration24_intake_deferred_notes_is_atomic_and_idempotent(tmp_path):
    db = SQLiteDatabase(tmp_path / "catalog.db")
    assert current_schema_version() >= 26
    assert db.migrate()[-1] == current_schema_version()
    assert db.migrate() == ()
    conn = db.connect()
    try:
        assert conn.execute("select count(*) from catalog_categories").fetchone()[0] == 43
        assert conn.execute("select taxonomy_version from catalog_taxonomy_state where id=1").fetchone()[0] == 1
        assert [row[0] for row in conn.execute("select version from schema_migrations order by version")] == list(range(1, current_schema_version() + 1))
        assert conn.execute("select count(*) from machine_credentials").fetchone()[0] == 0
        assert conn.execute("select count(*) from machine_credential_audit").fetchone()[0] == 0
        assert conn.execute("select count(*) from channel_command_idempotency").fetchone()[0] == 0
        assert conn.execute("select count(*) from intake_deferred_reviews").fetchone()[0] == 0
        assert conn.execute("select count(*) from intake_deferred_review_idempotency").fetchone()[0] == 0
        assert conn.execute("select count(*) from inventory_distributions").fetchone()[0] == 0
        assert conn.execute("select count(*) from inventory_distribution_history").fetchone()[0] == 0
        assert conn.execute("select count(*) from inventory_distribution_idempotency").fetchone()[0] == 0
    finally:
        conn.close()


def test_migration_tail_has_stable_v24_name():
    migration = get_migrations()[23]
    assert migration.version == 24
    assert migration.name == "create-intake-deferred-reviews"
    previous = get_migrations()[22]
    assert previous.version == 23
    assert previous.name == "create-size-grid-management-state"


def test_schema19_database_upgrades_to24_without_history_drift(tmp_path, monkeypatch):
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
    assert db.migrate() == tuple(m.version for m in real[19:])
    conn = db.connect()
    try:
        assert conn.execute("select status from mutation_journal where mutation_id='legacy'").fetchone()[0] == "pending"
    finally:
        conn.close()
    assert db.integrity_check()[0].detail == "ok"
    assert db.foreign_key_check() == ()


def test_schema21_backup_restore_then_upgrade_preserves_existing_state(tmp_path, monkeypatch):
    import shutil

    db_path = tmp_path / "legacy.db"
    backup_path = tmp_path / "legacy-backup.db"
    db = SQLiteDatabase(db_path)
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:21])
    assert db.migrate() == tuple(range(1, 22))
    shutil.copy2(db_path, backup_path)
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real)
    assert db.migrate() == tuple(m.version for m in real[21:])
    assert db.schema_version() == current_schema_version()
    assert db.integrity_check()[0].detail == "ok"
    # A pre-migration backup remains independently readable and can restore the prior schema.
    restored = SQLiteDatabase(backup_path)
    assert restored.schema_version() == 21
    assert restored.integrity_check()[0].detail == "ok"
    conn = restored.connect()
    try:
        assert conn.execute(
            "SELECT taxonomy_version FROM catalog_taxonomy_state WHERE id=1"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table'"
            " AND name='channel_command_idempotency'"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_schema43_cost_and_discount_upgrade_preserves_history_and_backup(tmp_path, monkeypatch):
    import shutil
    db_path = tmp_path / 'before.db'
    backup_path = tmp_path / 'backup.db'
    db = SQLiteDatabase(db_path)
    real = get_migrations()
    monkeypatch.setattr(migrations_module, 'MIGRATIONS', real[:43])
    db.migrate()
    conn = db.connect()
    try:
        conn.execute("INSERT INTO mutation_journal(mutation_id,operation,status,created_at,updated_at) VALUES('legacy-cost-test','catalog.legacy','pending','2026-01-01T00:00:00.000000+00:00','2026-01-01T00:00:00.000000+00:00')")
        before = conn.execute('SELECT * FROM schema_migrations ORDER BY version').fetchall()
    finally:
        conn.close()
    shutil.copy2(db_path, backup_path)
    monkeypatch.setattr(migrations_module, 'MIGRATIONS', real)
    assert db.migrate() == tuple(m.version for m in real[43:])
    assert db.migrate() == ()
    conn = db.connect()
    try:
        assert conn.execute('SELECT * FROM schema_migrations WHERE version<=43 ORDER BY version').fetchall() == before
        assert conn.execute("SELECT status FROM mutation_journal WHERE mutation_id='legacy-cost-test'").fetchone()[0] == 'pending'
        assert conn.execute('SELECT count(*) FROM costing_estimates').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM sales_order_discount_snapshots').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM published_content_plans').fetchone()[0] == 0
    finally:
        conn.close()
    assert db.integrity_check()[0].detail == 'ok'
    assert db.foreign_key_check() == ()
    restored = SQLiteDatabase(backup_path)
    assert restored.schema_version() == 43
    assert restored.integrity_check()[0].detail == 'ok'
