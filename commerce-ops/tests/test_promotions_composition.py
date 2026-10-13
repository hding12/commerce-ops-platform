"""Module boundary checks use only synthetic SQLite state and injected credentials."""
from types import SimpleNamespace

from commerce_ops.cli.promotions_composition import build_promotions_service
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite import migrations


class NoNetwork:
    def request(self, *args, **kwargs):
        raise AssertionError("composition must not contact a platform")


class NoCredentials:
    def token_for(self, credential_ref):
        raise AssertionError("composition must not read credentials")


def test_production_composition_is_lazy_and_has_complete_service(tmp_path):
    db = SQLiteDatabase(tmp_path / "test.db")
    db.migrate()
    runtime = SimpleNamespace(database=db, channel_store=SimpleNamespace(list_accounts=lambda: [], get_account=lambda key: None),
                              maintenance_gate=SimpleNamespace(require_write_allowed=lambda *args: None), audit_repository=SQLiteAuditEventRepository(db))
    service = build_promotions_service(runtime, credential_resolver=NoCredentials(), transport=NoNetwork())
    for method in ("accounts", "catalog", "preview", "get_plan", "history", "confirm", "execute_next", "reconcile"):
        assert callable(getattr(service, method))


def test_upgrade_41_preserves_history_and_migration_42_is_idempotent(tmp_path, monkeypatch):
    db = SQLiteDatabase(tmp_path / "test.db")
    full = migrations.get_migrations()
    monkeypatch.setattr(migrations, "get_migrations", lambda: tuple(m for m in full if m.version <= 41))
    db.migrate()
    conn = db.connect()
    try:
        before = list(conn.execute("SELECT version,name,checksum FROM schema_migrations ORDER BY version"))
    finally:
        conn.close()
    monkeypatch.setattr(migrations, "get_migrations", lambda: full)
    assert db.migrate() == tuple(m.version for m in full if m.version > 41)
    assert db.migrate() == ()
    conn = db.connect()
    try:
        after = list(conn.execute("SELECT version,name,checksum FROM schema_migrations WHERE version<=41 ORDER BY version"))
        assert before == after
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert list(conn.execute("PRAGMA foreign_key_check")) == []
    finally:
        conn.close()
