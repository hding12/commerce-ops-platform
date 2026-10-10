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
    assert db.migrate() == tuple(migration.version for migration in registry[28:])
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


def test_sales_aftersales_32_upgrade_keeps_v31_order_archive_and_backup_restorable(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from commerce_ops.application.contracts import Capability, ExecutionContext, Source
    from commerce_ops.infrastructure.sqlite.sales_repository import SQLiteSalesRepository

    class Gate:
        def require_write_allowed_in_transaction(self, context, operation, conn):
            assert operation == 'sales.sync'

    registry = migrations.get_migrations()
    monkeypatch.setattr(migrations, 'get_migrations', lambda: registry[:31])
    db = SQLiteDatabase(tmp_path / 'before-v32.sqlite')
    assert len(db.migrate()) == 31
    SQLiteChannelAccountRepository(db).create(ChannelAccount(
        Channel.MERCADO_LIBRE, 'synthetic-v31', 'Synthetic', 'fake-ref'))
    context = ExecutionContext('system:sales_sync', Source.WORKER,
                               frozenset({Capability.READ}), triggered_by='synthetic-upgrade')
    order_id = 'synthetic-order-1'
    updated = '2026-10-09T11:00:00Z'
    SQLiteSalesRepository(db).upsert_orders('synthetic-v31', [{
        'account_key': 'synthetic-v31', 'order_id': order_id, 'status': 'paid',
        'date_created': '2026-10-09T10:00:00Z', 'date_closed': None, 'date_last_updated': updated,
        'total_amount': '100', 'paid_amount': '100', 'currency_id': 'CLP', 'shipment_id': None,
        'pack_id': None, 'item_rows': [], 'payments': [], 'warnings': [],
        '_sales_raw_snapshot': {'account_key': 'synthetic-v31', 'resource_kind': 'order',
            'resource_id': order_id, 'payload': {'id': order_id, 'date_last_updated': updated},
            'upstream_updated_at': updated, 'auxiliary_responses': {}, 'source': 'order_detail', 'complete': True},
    }], datetime(2026, 10, 9, tzinfo=timezone.utc), context=context, write_gate=Gate())
    before = db.connect()
    old_order = tuple(before.execute('SELECT * FROM sales_orders WHERE account_key=? AND order_id=?',
                                     ('synthetic-v31', order_id)).fetchone())
    old_archive_count = before.execute('SELECT count(*) FROM sales_resource_snapshots').fetchone()[0]
    backup = sqlite3.connect(tmp_path / 'backup-v31.sqlite')
    before.backup(backup)
    backup.close()
    before.close()

    monkeypatch.setattr(migrations, 'get_migrations', lambda: registry)
    assert db.migrate() == tuple(migration.version for migration in registry[31:])
    upgraded = db.connect()
    assert tuple(upgraded.execute('SELECT * FROM sales_orders WHERE account_key=? AND order_id=?',
                                  ('synthetic-v31', order_id)).fetchone()) == old_order
    assert upgraded.execute('SELECT count(*) FROM sales_resource_snapshots').fetchone()[0] == old_archive_count
    assert upgraded.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    upgraded.close()

    restored = sqlite3.connect(tmp_path / 'restored-v31.sqlite')
    backup = sqlite3.connect(tmp_path / 'backup-v31.sqlite')
    backup.backup(restored)
    backup.close()
    assert restored.execute('SELECT count(*) FROM sales_resource_snapshots').fetchone()[0] == old_archive_count
    assert restored.execute('SELECT * FROM sales_orders WHERE account_key=? AND order_id=?',
                            ('synthetic-v31', order_id)).fetchone() == old_order
    assert restored.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    restored.close()
