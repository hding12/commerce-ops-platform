"""Synthetic schema 28 backup, upgrade and recovery rehearsal."""
import sqlite3
from commerce_ops.infrastructure.sqlite import migrations
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository
from commerce_ops.application.channel.accounts import Channel, ChannelAccount


def test_sales_upgrade_preserves_old_data_and_backup_is_restorable(tmp_path, monkeypatch):
    registry = migrations.get_migrations()
    monkeypatch.setattr(migrations, 'get_migrations', lambda: registry[:28])
    db = SQLiteDatabase(tmp_path / 'before.sqlite')
    db.migrate()
    SQLiteChannelAccountRepository(db).create(ChannelAccount(
        Channel.MERCADO_LIBRE, 'synthetic-upgrade', 'Synthetic', 'fake-ref',
        config_profile={'listing_type_id': 'gold_special'}))
    before = db.connect()
    old_accounts = [tuple(row) for row in before.execute('SELECT * FROM channel_accounts')]
    backup = sqlite3.connect(tmp_path / 'backup.sqlite')
    before.backup(backup)
    backup.close()
    before.close()
    monkeypatch.setattr(migrations, 'get_migrations', lambda: registry)
    assert db.migrate() == (29, 30, 31)
    assert db.migrate() == ()
    conn = db.connect()
    assert [tuple(row) for row in conn.execute('SELECT * FROM channel_accounts')] == old_accounts
    assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    assert conn.execute('SELECT count(*) FROM sales_inventory_order_items').fetchone()[0] == 0
    conn.close()
    restored = sqlite3.connect(tmp_path / 'restored.sqlite')
    backup = sqlite3.connect(tmp_path / 'backup.sqlite')
    backup.backup(restored)
    backup.close()
    assert restored.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 28
    assert restored.execute('SELECT * FROM channel_accounts').fetchall() == old_accounts
    assert restored.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    restored.close()
