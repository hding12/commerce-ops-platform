"""Frozen schema 22 -> 23 upgrade and subsequent current-tail recovery."""
import sqlite3

from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.sqlite import migrations as migrations_module


def test_upgrade_preserves_old_schema_and_rows_and_backup_restores_v22(tmp_path, monkeypatch):
    latest = migrations_module.MIGRATIONS
    through_v22 = latest[:22]
    through_v23 = latest[:23]
    assert through_v22[-1].version == 22
    assert through_v23[-1].version == 23
    assert through_v23[-1].name == "create-size-grid-management-state"
    monkeypatch.setattr(migrations_module, 'MIGRATIONS', through_v22)
    database = SQLiteDatabase(tmp_path / 'synthetic.sqlite')
    database.migrate()
    assert database.schema_version() == 22
    conn = database.connect()
    old_schema = conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
    table_names = [row['name'] for row in old_schema if row['type']=='table' and row['name']!='schema_migrations']
    old_rows = {name:[tuple(row) for row in conn.execute('SELECT * FROM "'+name+'"')] for name in table_names}
    with sqlite3.connect(tmp_path / 'backup.sqlite') as backup:
        conn.backup(backup)
    conn.close()
    monkeypatch.setattr(migrations_module, 'MIGRATIONS', through_v23)
    assert database.migrate() == (23,)
    assert database.migrate() == ()
    conn = database.connect()
    new_schema = {row['name']:tuple(row) for row in conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master")}
    assert all(new_schema[row['name']] == tuple(row) for row in old_schema)
    assert {name:[tuple(row) for row in conn.execute('SELECT * FROM "'+name+'"')] for name in table_names} == old_rows
    assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name LIKE 'size_grid_%'").fetchone()[0] == 4
    conn.close()
    restored = SQLiteDatabase(tmp_path / 'backup.sqlite')
    assert restored.schema_version() == 22
    monkeypatch.setattr(migrations_module, 'MIGRATIONS', latest)
    assert database.migrate() == tuple(m.version for m in latest[23:])
    assert restored.migrate() == tuple(m.version for m in latest[22:])
    assert restored.schema_version() == latest[-1].version
