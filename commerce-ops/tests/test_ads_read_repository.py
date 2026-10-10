from datetime import datetime, timezone

import pytest

from commerce_ops.application.ads.access_service import AdsAccessService
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConfigurationError, ConflictError, IdempotencyConflictError, InvalidArgumentError, NotFoundError, PermissionDeniedError
from commerce_ops.infrastructure.sqlite.ads_read_repository import SQLiteAdsReadRepository
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite import migrations as migration_module


class Gate:
    def __init__(self): self.checks = 0
    def require_write_allowed(self, context, operation): self.checks += 1
    def require_write_allowed_in_transaction(self, context, operation, conn):
        assert conn.in_transaction
        self.checks += 1


def _seed(db):
    conn = db.connect()
    try:
        with db.transaction(conn):
            conn.execute("INSERT INTO users(username,role,enabled,created_at,created_by,updated_at,updated_by) VALUES('reader','viewer',1,'2026-01-01T00:00:00.000000+00:00','test','2026-01-01T00:00:00.000000+00:00','test')")
            conn.execute("INSERT INTO channel_accounts(channel_account_key,channel,display_name,status,credential_ref,config_profile,created_at) VALUES('ml-one','mercado_libre','Cuenta','enabled','ref-only','{}','2026-01-01T00:00:00.000000+00:00')")
            conn.execute("INSERT INTO channel_accounts(channel_account_key,channel,display_name,status,credential_ref,config_profile,created_at) VALUES('ml-off','mercado_libre','Disabled','disabled','ref-only','{}','2026-01-01T00:00:00.000000+00:00')")
            conn.execute("INSERT INTO channel_accounts(channel_account_key,channel,display_name,status,credential_ref,config_profile,created_at) VALUES('paris-one','paris','Paris','enabled','ref-only','{}','2026-01-01T00:00:00.000000+00:00')")
    finally:
        conn.close()


def test_ads_migration_25_and_snapshot_cache_are_idempotent(tmp_path):
    db = SQLiteDatabase(tmp_path / "ads.db")
    current_schema = migration_module.get_migrations()[-1].version
    assert db.migrate()[-1] == current_schema
    assert db.migrate() == ()
    _seed(db)
    repo = SQLiteAdsReadRepository(db)
    key = "a" * 64
    snapshot = {"status": "fresh", "channel_account_key": "ml-one", "date_from": "2026-10-01", "date_to": "2026-10-08",
                "campaign_id": None, "observed_at": "2026-10-08T00:00:00+00:00", "site_id": "MLC", "currency_id": "CLP",
                "advertiser_id": "adv-1", "campaigns": [], "groups": [], "items": [], "daily": [], "warnings": []}
    repo.save_snapshot("ml-one", key, snapshot)
    assert repo.load_snapshot("ml-one", key) == snapshot
    with pytest.raises(InvalidArgumentError):
        repo.save_snapshot("ml-one", "b" * 64, {**snapshot, "status": "partial"})
    newer = {**snapshot, "observed_at": "2026-10-08T01:00:00+00:00", "advertiser_id": "newer"}
    older = {**snapshot, "observed_at": "2026-10-08T00:30:00+00:00", "advertiser_id": "older"}
    repo.save_snapshot("ml-one", key, newer)
    repo.save_snapshot("ml-one", key, older)
    assert repo.load_snapshot("ml-one", key)["advertiser_id"] == "newer"
    conn = db.connect()
    try:
        corrupted = {**newer, "channel_account_key": "ml-two"}
        import json
        conn.execute("UPDATE ads_read_snapshots SET snapshot_json=? WHERE channel_account_key='ml-one' AND query_key=?",
                     (json.dumps(corrupted), key))
    finally:
        conn.close()
    with pytest.raises(ConfigurationError):
        repo.load_snapshot("ml-one", key)


def test_existing_schema_24_upgrades_remaining_registered_migrations(tmp_path, monkeypatch):
    db = SQLiteDatabase(tmp_path / "upgrade.db")
    complete_registry = migration_module.get_migrations()
    assert complete_registry[24].version == 25
    monkeypatch.setattr(migration_module, "get_migrations", lambda: complete_registry[:24])
    assert db.migrate() == tuple(range(1, 25))
    assert db.schema_version() == 24
    monkeypatch.setattr(migration_module, "get_migrations", lambda: complete_registry)
    assert db.migrate() == tuple(range(25, complete_registry[-1].version + 1))
    assert db.schema_version() == complete_registry[-1].version


def test_admin_grant_cas_audit_and_idempotent_replay(tmp_path):
    db = SQLiteDatabase(tmp_path / "ads.db")
    db.migrate()
    _seed(db)
    repo, gate = SQLiteAdsReadRepository(db), Gate()
    now = datetime(2026, 10, 8, tzinfo=timezone.utc)
    service = AdsAccessService(store=repo, write_gate=gate, clock=lambda: now, event_id_factory=lambda: "event-1")
    admin = ExecutionContext("operator", Source.CLI, frozenset({Capability.ADMIN}), idempotency_key="grant-1")
    result = service.grant(admin, "reader", "ml-one", expected_revision=0, idempotency_key="grant-reader")
    assert result["active"] is True and result["revision"] == 1
    assert repo.can_access("reader", "ml-one") is True
    replay = service.grant(admin, "reader", "ml-one", expected_revision=0, idempotency_key="grant-reader")
    assert replay["replayed"] is True
    assert len(repo.list_grants()) == 1
    assert gate.checks == 4  # outer gate plus locked recheck for each attempt
    conn = db.connect()
    try:
        assert conn.execute("SELECT count(*) FROM audit_events").fetchone()[0] == 1
    finally:
        conn.close()
    with pytest.raises(IdempotencyConflictError):
        service.grant(admin, "reader", "ml-one", expected_revision=1, idempotency_key="grant-reader")
    # Audit collision rolls back both the grant CAS and idempotency receipt.
    with pytest.raises(ConflictError):
        service.grant(admin, "reader", "ml-one", expected_revision=1, idempotency_key="audit-collision")
    assert repo.list_grants()[0]["revision"] == 1
    revoke = AdsAccessService(store=repo, write_gate=gate, clock=lambda: now, event_id_factory=lambda: "event-2")
    revoked = revoke.revoke(admin, "reader", "ml-one", expected_revision=1, idempotency_key="revoke-reader")
    assert revoked["active"] is False and revoked["revision"] == 2
    assert repo.can_access("reader", "ml-one") is False
def test_grant_requires_enabled_ml_account_and_expected_revision(tmp_path):
    db = SQLiteDatabase(tmp_path / "ads.db")
    db.migrate()
    _seed(db)
    repo = SQLiteAdsReadRepository(db)
    service = AdsAccessService(store=repo, write_gate=Gate())
    admin = ExecutionContext("operator", Source.CLI, frozenset({Capability.ADMIN}))
    for key in ("ml-off", "paris-one"):
        with pytest.raises(NotFoundError):
            service.grant(admin, "reader", key, expected_revision=0, idempotency_key=f"bad-{key}")
    service.grant(admin, "reader", "ml-one", expected_revision=0, idempotency_key="good")
    with pytest.raises(ConflictError):
        service.revoke(admin, "reader", "ml-one", expected_revision=0, idempotency_key="stale")
    assert repo.can_access("reader", "ml-one") is True


def test_revoke_remains_possible_after_user_and_account_are_disabled(tmp_path):
    db = SQLiteDatabase(tmp_path / "ads.db")
    db.migrate()
    _seed(db)
    repo = SQLiteAdsReadRepository(db)
    service = AdsAccessService(store=repo, write_gate=Gate())
    admin = ExecutionContext("operator", Source.CLI, frozenset({Capability.ADMIN}))
    service.grant(admin, "reader", "ml-one", expected_revision=0, idempotency_key="grant")
    conn = db.connect()
    try:
        with db.transaction(conn):
            conn.execute("UPDATE users SET enabled=0 WHERE username='reader'")
            conn.execute("UPDATE channel_accounts SET status='disabled' WHERE channel_account_key='ml-one'")
    finally:
        conn.close()
    result = service.revoke(admin, "reader", "ml-one", expected_revision=1, idempotency_key="revoke")
    assert result["active"] is False and result["revision"] == 2


def test_transactional_maintenance_recheck_rolls_back_grant_and_audit(tmp_path):
    class FlipGate(Gate):
        def require_write_allowed_in_transaction(self, context, operation, conn):
            assert conn.in_transaction
            self.checks += 1
            raise PermissionDeniedError("maintenance was enabled before commit")

    db = SQLiteDatabase(tmp_path / "ads.db")
    db.migrate()
    _seed(db)
    repo, gate = SQLiteAdsReadRepository(db), FlipGate()
    service = AdsAccessService(store=repo, write_gate=gate, event_id_factory=lambda: "never-committed")
    admin = ExecutionContext("operator", Source.CLI, frozenset({Capability.ADMIN}))
    with pytest.raises(PermissionDeniedError):
        service.grant(admin, "reader", "ml-one", expected_revision=0, idempotency_key="blocked")
    assert gate.checks == 2
    assert repo.can_access("reader", "ml-one") is False
    conn = db.connect()
    try:
        assert conn.execute("SELECT count(*) FROM ads_account_grants").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM audit_events").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM ads_access_idempotency").fetchone()[0] == 0
    finally:
        conn.close()
