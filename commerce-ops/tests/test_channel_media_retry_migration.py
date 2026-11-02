"""Schema 46→47 upgrade preserves synthetic historical upload evidence."""
import sqlite3
import pytest
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite import migrations
from commerce_ops.infrastructure.sqlite.channel_media_repository import SQLiteChannelMediaUploadRepository
from commerce_ops.application.channel.media_preparation import UploadStatus

def test_upgrade_preserves_failed_upload_and_is_idempotent(tmp_path,monkeypatch):
    db=SQLiteDatabase(str(tmp_path/'upgrade.sqlite3'))
    full=migrations.MIGRATIONS
    retry_index = next(i for i, migration in enumerate(full) if migration.version == 47)
    assert full[retry_index].version == 47
    with monkeypatch.context() as patch:
        patch.setattr(migrations,'MIGRATIONS',full[:retry_index])
        db.migrate()
    assert db.schema_version()==46
    conn=db.connect()
    try:
        conn.execute("INSERT INTO channel_media_uploads (upload_id,channel_account_key,media_id,sha256,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",('old-upload','synthetic-account','synthetic-media','a'*64,'pending','2026-01-01T00:00:00.000000+00:00','2026-01-01T00:00:00.000000+00:00'))
        conn.execute("UPDATE channel_media_uploads SET status='failed',failure_kind='channel_error' WHERE upload_id='old-upload'")
        before=tuple(conn.execute('SELECT * FROM channel_media_uploads').fetchone())
    finally:conn.close()
    with monkeypatch.context() as patch:
        patch.setattr(migrations,'MIGRATIONS',full[:retry_index + 1])
        assert db.migrate()==(47,)
    attr_index = next(i for i, migration in enumerate(full) if migration.version == 48)
    with monkeypatch.context() as patch:
        patch.setattr(migrations,'MIGRATIONS',full[:attr_index + 1])
        assert db.migrate()==(48,)
    assert db.migrate()==tuple(m.version for m in full if m.version > 48)
    assert db.migrate()==()
    conn=db.connect()
    try:
        assert tuple(conn.execute('SELECT * FROM channel_media_uploads').fetchone())==before
        for table in ('channel_media_retry_intents','channel_media_upload_attempts'):
            assert conn.execute('SELECT count(*) FROM '+table).fetchone()[0]==0
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE channel_media_uploads SET status='pending' WHERE upload_id='old-upload'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM channel_media_uploads WHERE upload_id='old-upload'")
    finally:conn.close()
    record=SQLiteChannelMediaUploadRepository(db).find_content(channel_account_key='synthetic-account',sha256='a'*64)
    assert record.status is UploadStatus.FAILED
    assert all(issue.detail=='ok' for issue in db.integrity_check())
    assert not db.foreign_key_check()
