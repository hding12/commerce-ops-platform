from __future__ import annotations

import hashlib
import json
import os
import stat

import pytest

from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source
from commerce_ops.application.contracts.errors import ConfigurationError, InvalidArgumentError, PermissionDeniedError
from commerce_ops.application.system.machine_identity import MachineIdentityService
from commerce_ops.cli.machine_identity import MachineIdentityCommandContext, machine_identity_command, run, write_token_file
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.machine_identity import SQLiteMachineIdentityStore


@pytest.fixture
def identity_runtime(tmp_path, monkeypatch):
    data_root = tmp_path / "data"
    secrets_root = tmp_path / "secrets"
    data_root.mkdir()
    secrets_root.mkdir(mode=0o700)
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(data_root))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(secrets_root))
    database = SQLiteDatabase(data_root / "commerce.db")
    database.migrate()
    service = MachineIdentityService(SQLiteMachineIdentityStore(database), clock=lambda: 1_000.0)
    return database, service, data_root, secrets_root


def _admin() -> ExecutionContext:
    return ExecutionContext("operator", Source.CLI, frozenset({Capability.ADMIN}))


@pytest.mark.parametrize(
    ("role", "scopes"),
    [
        (Role.VIEWER, {"catalog.read"}),
        (Role.EDITOR, {"catalog.read", "catalog.classify"}),
        (Role.PUBLISHER, {"catalog.classify"}),
        (Role.ADMIN, {"catalog.manage"}),
    ],
)
def test_issue_authenticate_and_persist_digest_only(identity_runtime, role, scopes):
    database, service, _, _ = identity_runtime
    issued = service.issue(
        context=_admin(), name="catalog-worker", role=role, scopes=scopes,
        expires_in_seconds=120, reason="approved integration",
    )
    assert issued.token not in repr(issued)
    identity = service.authenticate(issued.token)
    assert identity is not None
    assert (identity.actor, identity.role, identity.scopes, identity.credential_id) == (
        "machine:catalog-worker", role, frozenset(scopes), issued.credential.credential_id
    )
    assert service.authenticate(issued.token + "x") is None
    conn = database.connect()
    try:
        row = conn.execute("SELECT token_sha256 FROM machine_credentials").fetchone()
        assert row[0] == hashlib.sha256(issued.token.encode("ascii")).hexdigest()
        with open(database.path, "rb") as stored_file:
            assert issued.token.encode("ascii") not in stored_file.read()
        assert conn.execute("SELECT count(*) FROM machine_credential_audit WHERE event_type='issued'").fetchone()[0] == 1
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("role", "scopes"),
    [
        (Role.VIEWER, {"catalog.classify"}),
        (Role.EDITOR, {"catalog.manage"}),
        (Role.ADMIN, set()),
        (Role.ADMIN, {"catalog.unknown"}),
    ],
)
def test_role_scope_intersection_is_enforced(identity_runtime, role, scopes):
    _, service, _, _ = identity_runtime
    with pytest.raises(InvalidArgumentError):
        service.issue(context=_admin(), name="worker", role=role, scopes=scopes, expires_in_seconds=3, reason="approved")


@pytest.mark.parametrize(("role", "scope", "allowed"), [
    (Role.VIEWER, "channel.stock.read", True),
    (Role.VIEWER, "channel.stock.draft", False),
    (Role.EDITOR, "channel.stock.read", True),
    (Role.EDITOR, "channel.stock.draft", True),
    (Role.EDITOR, "channel.stock.execute", False),
    (Role.PUBLISHER, "channel.stock.execute", True),
    (Role.PUBLISHER, "channel.stock.draft", True),
])
def test_channel_stock_scope_role_grants(identity_runtime, role, scope, allowed):
    _, service, _, _ = identity_runtime
    if allowed:
        issued = service.issue(context=_admin(), name="stock-worker", role=role,
                               scopes={scope}, expires_in_seconds=30, reason="synthetic test")
        assert service.authenticate(issued.token).scopes == frozenset({scope})
    else:
        with pytest.raises(InvalidArgumentError):
            service.issue(context=_admin(), name="stock-worker", role=role,
                          scopes={scope}, expires_in_seconds=30, reason="synthetic test")


def test_expiry_revoke_and_admin_context(identity_runtime):
    database, service, _, _ = identity_runtime
    issued = service.issue(context=_admin(), name="worker", role="viewer", scopes={"catalog.read"}, expires_in_seconds=2, reason="approved")
    assert service.authenticate(issued.token) is not None
    service._clock = lambda: 1_002.0
    assert service.authenticate(issued.token) is None
    service._clock = lambda: 1_001.0
    revoked = service.revoke(context=_admin(), credential_id=issued.credential.credential_id, reason="retired")
    assert revoked.revoked_at == 1_001.0
    assert service.authenticate(issued.token) is None
    conn = database.connect()
    try:
        assert conn.execute("SELECT event_type FROM machine_credential_audit ORDER BY occurred_at").fetchall()[-1][0] == "revoked"
    finally:
        conn.close()
    viewer_context = ExecutionContext("viewer", Source.CLI)
    with pytest.raises(PermissionDeniedError):
        service.list(context=viewer_context)


def test_authentication_rejects_clock_before_issue_time(identity_runtime):
    _, service, _, _ = identity_runtime
    issued = service.issue(context=_admin(), name="worker", role="viewer", scopes={"catalog.read"}, expires_in_seconds=10, reason="approved")
    service._clock = lambda: 999.0
    assert service.authenticate(issued.token) is None
    service._clock = lambda: -1.0
    assert service.authenticate(issued.token) is None


def test_issue_and_revoke_audit_are_atomic(identity_runtime):
    database, service, _, _ = identity_runtime
    conn = database.connect()
    try:
        conn.execute("CREATE TRIGGER fail_issue_audit BEFORE INSERT ON machine_credential_audit WHEN NEW.event_type='issued' BEGIN SELECT RAISE(ABORT, 'blocked'); END")
    finally:
        conn.close()
    with pytest.raises(ConfigurationError):
        service.issue(context=_admin(), name="worker", role="viewer", scopes={"catalog.read"}, expires_in_seconds=10, reason="approved")
    conn = database.connect()
    try:
        assert conn.execute("SELECT count(*) FROM machine_credentials").fetchone()[0] == 0
        conn.execute("DROP TRIGGER fail_issue_audit")
    finally:
        conn.close()
    issued = service.issue(context=_admin(), name="worker", role="viewer", scopes={"catalog.read"}, expires_in_seconds=10, reason="approved")
    conn = database.connect()
    try:
        conn.execute("CREATE TRIGGER fail_revoke_audit BEFORE INSERT ON machine_credential_audit WHEN NEW.event_type='revoked' BEGIN SELECT RAISE(ABORT, 'blocked'); END")
    finally:
        conn.close()
    with pytest.raises(ConfigurationError):
        service.revoke(context=_admin(), credential_id=issued.credential.credential_id, reason="retired")
    assert service.list(context=_admin())[0].revoked_at is None


def test_cli_writes_private_token_file_and_never_prints_token(identity_runtime, tmp_path, capsys):
    _, service, _, _ = identity_runtime

    class Authorization:
        def require_system_operator(self):
            return None

    context = MachineIdentityCommandContext(service, Authorization(), lambda: "os-admin")
    token_path = tmp_path / "private" / "identity.token"
    token_path.parent.mkdir(mode=0o700)
    code = run(
        ["issue", "--name", "worker", "--role", "viewer", "--scope", "catalog.read", "--expires-in-seconds", "60", "--reason", "approved", "--token-file", str(token_path)],
        lambda: context,
    )
    captured = capsys.readouterr()
    output = captured.out
    assert code == 0, captured.err
    result = json.loads(output)
    token = token_path.read_text().strip()
    assert token not in output
    assert "token_sha256" not in output
    assert result["credential"]["name"] == "worker"
    assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
    with pytest.raises(ConfigurationError):
        write_token_file(str(token_path), "another-secret")
    assert token_path.read_text().strip() == token
    assert run(["revoke", "--credential-id", result["credential"]["credential_id"], "--reason", "retired"], lambda: context) == 0
    revoke_output = capsys.readouterr().out
    assert "token_sha256" not in revoke_output and token not in revoke_output


def test_leading_hyphen_random_id_component_remains_cli_revoke_safe(identity_runtime, tmp_path, monkeypatch, capsys):
    _, service, _, _ = identity_runtime

    generated = 0

    def leading_hyphen_token(length):
        nonlocal generated
        generated += 1
        return "-" + f"{generated:02d}" + ("a" * max(0, length * 4 // 3 - 3))

    monkeypatch.setattr("commerce_ops.application.system.machine_identity.secrets.token_urlsafe", leading_hyphen_token)

    class Authorization:
        def require_system_operator(self):
            return None

    context = MachineIdentityCommandContext(service, Authorization(), lambda: "os-admin")
    token_path = tmp_path / "private" / "identity.token"
    token_path.parent.mkdir(mode=0o700)
    assert run(
        ["issue", "--name", "worker", "--role", "viewer", "--scope", "catalog.read", "--expires-in-seconds", "60", "--reason", "approved", "--token-file", str(token_path)],
        lambda: context,
    ) == 0
    issued_output = capsys.readouterr().out
    credential_id = json.loads(issued_output)["credential"]["credential_id"]
    assert credential_id.startswith("mc_-")
    assert run(
        ["revoke", "--credential-id", credential_id, "--reason", "retired"],
        lambda: context,
    ) == 0
    assert json.loads(capsys.readouterr().out)["credential"]["revoked"] is True


def test_token_file_rejects_symlink_and_unsafe_parent(tmp_path):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    target = private / "target"
    target.write_text("existing")
    link = private / "link"
    link.symlink_to(target)
    with pytest.raises(ConfigurationError):
        write_token_file(str(link), "synthetic")
    public = tmp_path / "public"
    public.mkdir(mode=0o750)
    public.chmod(0o750)
    with pytest.raises(ConfigurationError):
        write_token_file(str(public / "token"), "synthetic")


def test_token_file_failure_revokes_credential_without_leaking_path_or_token(identity_runtime, tmp_path, capsys):
    _, service, _, _ = identity_runtime

    class Authorization:
        def require_system_operator(self):
            return None

    context = MachineIdentityCommandContext(service, Authorization(), lambda: "os-admin")
    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    token_path = parent / "existing.token"
    token_path.write_text("do not replace")
    code = run(
        ["issue", "--name", "worker", "--role", "viewer", "--scope", "catalog.read", "--expires-in-seconds", "60", "--reason", "approved", "--token-file", str(token_path)],
        lambda: context,
    )
    captured = capsys.readouterr()
    assert code == 3
    assert str(token_path) not in captured.err + captured.out
    assert "m1." not in captured.err + captured.out
    assert token_path.read_text() == "do not replace"
    credentials = service.list(context=_admin())
    assert len(credentials) == 1 and credentials[0].revoked_at is not None


def test_failed_compensating_revoke_reports_only_credential_id(identity_runtime, tmp_path, capsys):
    database, service, _, _ = identity_runtime
    conn = database.connect()
    try:
        conn.execute("CREATE TRIGGER fail_revoke BEFORE UPDATE ON machine_credentials BEGIN SELECT RAISE(ABORT, 'blocked'); END")
    finally:
        conn.close()

    class Authorization:
        def require_system_operator(self):
            return None

    context = MachineIdentityCommandContext(service, Authorization(), lambda: "os-admin")
    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    token_path = parent / "existing.token"
    token_path.write_text("do not replace")
    code = run(
        ["issue", "--name", "worker", "--role", "viewer", "--scope", "catalog.read", "--expires-in-seconds", "60", "--reason", "approved", "--token-file", str(token_path)],
        lambda: context,
    )
    captured = capsys.readouterr()
    assert code == 3
    assert "revoke machine credential " in captured.err
    assert str(token_path) not in captured.err
    assert "m1." not in captured.err
    assert "credential_revoke_required" not in captured.err
    assert len(service.list(context=_admin())) == 1


def test_help_and_command_construction_do_not_resolve_runtime(capsys):
    def forbidden_factory():
        raise AssertionError("runtime construction must remain lazy")

    command = machine_identity_command(forbidden_factory)
    assert command.name == "machine-identity"
    with pytest.raises(SystemExit) as exc:
        run(["--help"], forbidden_factory)
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    assert "machine-identity" in help_text or "usage:" in help_text


def test_migration_preserves_preexisting_data(tmp_path):
    database = SQLiteDatabase(tmp_path / "legacy.db")
    from commerce_ops.infrastructure.sqlite import migrations

    full = migrations.get_migrations()
    migrations.MIGRATIONS = full[:20]
    try:
        assert database.migrate() == tuple(range(1, 21))
        conn = database.connect()
        try:
            conn.execute("UPDATE catalog_taxonomy_state SET taxonomy_version=9 WHERE id=1")
        finally:
            conn.close()
    finally:
        migrations.MIGRATIONS = full
    assert database.migrate() == tuple(migration.version for migration in full[20:])
    conn = database.connect()
    try:
        assert conn.execute("SELECT taxonomy_version FROM catalog_taxonomy_state WHERE id=1").fetchone()[0] == 9
        assert conn.execute("SELECT count(*) FROM machine_credentials").fetchone()[0] == 0
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='size_grid_drafts'"
        ).fetchone() is not None
    finally:
        conn.close()
