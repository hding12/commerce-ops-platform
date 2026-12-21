"""合成用户、临时数据库、真实 Web 装配及命令行授权续期。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace
import time
import pytest

from commerce_ops.application.contracts import Role
from commerce_ops.application.contracts.errors import InvalidArgumentError, PermissionDeniedError
from commerce_ops.application.system.machine_identity import MachineIdentityService
from commerce_ops.infrastructure.sqlite.machine_identity import SQLiteMachineIdentityStore
from commerce_ops.cli import ops_client
from commerce_ops.cli.machine_identity import MachineIdentityCommandContext, run, write_token_file
from test_machine_identity import identity_runtime, _admin
from test_machine_catalog_api import make_harness, MACHINE_HEADERS

REFRESH = "/machine/v1/identity/refresh"


@pytest.fixture
def env(identity_runtime):
    db, _, data, private = identity_runtime
    with closing(db.connect()) as conn:
        conn.execute("INSERT INTO users VALUES('owner','editor',1,'2026','admin','2026','admin')")
    state = SimpleNamespace(now=time.time(), blocked=False, private=private, db=db, data=data)

    def check(ctx, operation, conn):
        assert conn.in_transaction and operation == "machine.grant"
        if state.blocked:
            raise PermissionDeniedError("maintenance")

    state.service = MachineIdentityService(SQLiteMachineIdentityStore(db), lambda: state.now,
        gate=SimpleNamespace(require_write_allowed_in_transaction=check))
    state.api = state.service.grants
    return state


def issue(e, **kw):
    args = dict(context=_admin(), name="app", owner="owner", role="viewer", scopes=["catalog.read"],
                expires_in_seconds=8640000, reason="synthetic")
    return e.api.issue(**{**args, **kw})


def test_lifetime_and_rotation(env):
    grant = issue(env)
    assert not env.service.authenticate(grant.token)
    first = env.api.refresh(grant.token)
    assert first.expires_at == env.now + 900
    identity = env.service.authenticate(first.access_token)
    assert identity.role is Role.VIEWER and identity.actor.startswith("machine:")
    assert not env.api.refresh(first.access_token)
    assert first.access_token not in repr(first) and grant.token not in repr(grant)
    env.now += 900
    assert not env.service.authenticate(first.access_token)
    second = env.api.refresh(first.refresh_token)
    assert env.service.authenticate(second.access_token) == identity
    assert not env.api.refresh(grant.token)
    assert not env.service.authenticate(second.access_token)
    assert not env.api.refresh(second.refresh_token)
    with closing(env.db.connect()) as db:
        assert [r[0] for r in db.execute("SELECT event FROM machine_grant_events ORDER BY id")] == [
            "grant","refresh","refresh","replay"]
        dump = "".join(db.iterdump())
        for secret in (grant.token, first.refresh_token, first.access_token, second.refresh_token):
            assert secret not in dump


@pytest.mark.parametrize("change", ["role='viewer'", "enabled=0"])
def test_user_change_is_permanent(env, change):
    session = env.api.refresh(issue(env,role="editor").token)
    with closing(env.db.connect()) as db:
        db.execute("UPDATE users SET "+change)
        db.execute("UPDATE users SET enabled=1,role='editor'")
    assert not env.service.authenticate(session.access_token)
    assert not env.api.refresh(session.refresh_token)


def test_limits_and_maintenance(env):
    for overrides in (dict(owner="missing"),dict(role="publisher"),dict(scopes=["catalog.manage"]),
                      dict(role="editor",scopes=["sales.read"]),dict(expires_in_seconds=0)):
        with pytest.raises((InvalidArgumentError,PermissionDeniedError)):
            issue(env, **overrides)
    grant = issue(env, expires_in_seconds=40)
    env.blocked = True
    with pytest.raises(PermissionDeniedError):
        env.api.refresh(grant.token)
    with pytest.raises(PermissionDeniedError):
        issue(env)
    env.blocked = False
    session = env.api.refresh(grant.token)
    assert session.expires_at == env.now+40
    env.now += 40
    assert not env.service.authenticate(session.access_token)
    assert not env.api.refresh(session.refresh_token)


def test_concurrent_replay_fails_closed(env):
    grant = issue(env)
    with ThreadPoolExecutor(2) as pool:
        sessions = list(pool.map(env.api.refresh, [grant.token]*2))
    winner, = [s for s in sessions if s]
    assert not env.service.authenticate(winner.access_token)


def test_web_transport_and_legacy(env):
    client = make_harness(env.data, identity=env.service).client
    grant = issue(env)
    headers = {**MACHINE_HEADERS,"Authorization":"Bearer "+grant.token}
    for extra in ({"Cookie":"bad"},{"Origin":"https://invalid"},{"Host":"invalid"}):
        assert client.post(REFRESH, headers={**headers,**extra}).status_code in (401,403)
    assert client.post(REFRESH+"?scope=admin",headers=headers).status_code == 400
    assert client.post(REFRESH,headers=headers,json={}).status_code == 400
    assert client.get("/machine/v1/products",headers=headers).status_code == 401
    result = client.post(REFRESH,headers=headers)
    assert result.status_code == 200 and result.headers["cache-control"]=="no-store"
    access = {**headers,"Authorization":"Bearer "+result.json()["access_token"]}
    assert client.get("/machine/v1/products",headers=access).status_code == 200
    assert client.post("/machine/v1/catalog/categories",headers=access).status_code == 403
    legacy = env.service.issue(context=_admin(),name="legacy",role="viewer",scopes=["catalog.read"],
                               expires_in_seconds=300,reason="synthetic")
    assert client.post(REFRESH,headers={**headers,"Authorization":"Bearer "+legacy.token}).status_code==401
    assert env.service.authenticate(legacy.token)
    env.api.revoke(context=_admin(),credential_id=grant.credential.grant_id,reason="stop")
    assert client.get("/machine/v1/products",headers=access).status_code==401


def test_cli_shared_file(env,monkeypatch,capsys):
    factory = lambda: MachineIdentityCommandContext(env.service,
        SimpleNamespace(require_system_operator=lambda:None),lambda:"operator")
    path = str(env.private/"test.token")
    assert run(["grant","--owner","owner","--name","app","--role","viewer","--scope","catalog.read",
                "--reason","test","--expires-in-seconds","2000","--token-file",path],factory)==0
    initial = ops_client._read_token(path)
    assert initial not in capsys.readouterr().out
    calls = []
    def request(self, method, url):
        assert method == "POST" and url == REFRESH
        calls.append(url)
        return vars(env.api.refresh(self.token))
    monkeypatch.setattr(ops_client._HttpClient,"request",request)
    def read(_):
        return ops_client._session_token("http://127.0.0.1",path)
    with ThreadPoolExecutor(4) as pool:
        tokens = list(pool.map(read,range(4)))
    assert len(set(tokens)) == len(calls) == 1
    assert env.service.authenticate(tokens[0])
    env.now += 880
    monkeypatch.setattr(time,"time",lambda:env.now)
    assert read(0) != tokens[0] and len(calls)==2
    assert run(["grants"],factory)==0
    assert run(["revoke-grant","--grant-id",initial.split(".")[1],"--reason","stop"],factory)==0
    assert initial not in capsys.readouterr().out


def test_no_blind_retry_after_disconnect(env, monkeypatch):
    path = str(env.private/"lost.token")
    write_token_file(path, issue(env).token)
    calls = []
    def disconnect(self, method, url):
        calls.append(url)
        assert env.api.refresh(self.token)
        raise ops_client._ClientError("断线")
    monkeypatch.setattr(ops_client._HttpClient,"request",disconnect)
    for _ in range(2):
        with pytest.raises(ops_client._ClientError):
            ops_client._session_token("http://127.0.0.1",path)
    assert calls == [REFRESH]


def test_audit_failure_rolls_back_rotation(env):
    import sqlite3
    token = issue(env).token
    with closing(env.db.connect()) as db:
        db.execute("""CREATE TRIGGER test_fault BEFORE INSERT ON machine_grant_events
                      BEGIN SELECT RAISE(ABORT,'synthetic'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        env.api.refresh(token)
    with closing(env.db.connect()) as db:
        db.execute("DROP TRIGGER test_fault")
    assert env.api.refresh(token)


def test_migration_preserves_legacy_and_retries(tmp_path, monkeypatch):
    from dataclasses import replace
    from commerce_ops.infrastructure.sqlite import migrations, SQLiteDatabase
    from commerce_ops.application.contracts.errors import ConfigurationError
    db = SQLiteDatabase(str(tmp_path/"synthetic.db"))
    all_versions = migrations.get_migrations()
    monkeypatch.setattr(migrations,"MIGRATIONS",all_versions[:62])
    db.migrate()
    service = MachineIdentityService(SQLiteMachineIdentityStore(db))
    legacy = service.issue(context=_admin(),name="old",role="viewer",scopes=["catalog.read"],
                           expires_in_seconds=900,reason="synthetic")
    migration = all_versions[62]
    fault = replace(migration,statements=migration.statements+("SELECT * FROM missing_for_test",))
    monkeypatch.setattr(migrations,"MIGRATIONS",all_versions[:62]+(fault,))
    with pytest.raises(ConfigurationError):
        db.migrate()
    with closing(db.connect()) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='machine_grants'").fetchone()
    monkeypatch.setattr(migrations,"MIGRATIONS",all_versions)
    assert db.migrate()[0]==63
    assert db.migrate()==()
    assert service.authenticate(legacy.token)
    assert not service.grants.refresh(legacy.token)


def test_real_write_gate_blocks_issue_by_default(env):
    from commerce_ops.application.system.write_gate import MaintenanceWriteGate
    from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
    from commerce_ops.infrastructure.system import SQLiteSystemStateAuditRepository, SQLiteSystemStateRepository
    env.api.gate = MaintenanceWriteGate(system_state_repository=SQLiteSystemStateRepository(env.db),
        state_audit_repository=SQLiteSystemStateAuditRepository(env.db),
        audit_repository=SQLiteAuditEventRepository(env.db))
    with pytest.raises(PermissionDeniedError):
        issue(env)


def test_maintenance_retry_and_invalid_secret(env, monkeypatch):
    grant = issue(env)
    path = str(env.private/"retry.token")
    write_token_file(path,grant.token)
    forged = grant.token[:-1]+("a" if grant.token[-1]!="a" else "b")
    assert not env.api.refresh(forged)
    def blocked(*args):
        raise ops_client._RefreshBlocked("维护期")
    monkeypatch.setattr(ops_client._HttpClient, "request",blocked)
    with pytest.raises(ops_client._RefreshBlocked):
        ops_client._session_token("http://127.0.0.1",path)
    assert ops_client._read_token(path) == grant.token
    assert env.api.refresh(grant.token)


def test_no_grant_left_active_after_cli_file_failure(env):
    path = env.private/"used.token"
    path.write_text("occupied")
    factory = lambda: MachineIdentityCommandContext(env.service,
        SimpleNamespace(require_system_operator=lambda:None),lambda:"operator")
    assert run(["grant","--owner","owner","--name","app","--role","viewer","--scope","catalog.read",
                "--reason","test","--expires-in-seconds","2000","--token-file",str(path)],factory)!=0
    assert env.api.list(context=_admin())[0].revoked is not None
    assert path.read_text()=="occupied"


def test_cli_to_web_refresh_and_discovery(env,monkeypatch,capsys):
    from email.message import Message
    from io import BytesIO
    from urllib.request import OpenerDirector
    import argparse

    client = make_harness(env.data, identity=env.service).client
    path = str(env.private/"session.token")
    grant = issue(env)
    write_token_file(path,grant.token)
    routes = []

    def send(self, request, **kwargs):
        routes.append(request.selector)
        headers = {**MACHINE_HEADERS, "Authorization":request.get_header("Authorization")}
        result = client.request(request.method,request.selector,headers=headers,content=request.data)
        assert result.status_code==200
        payload = BytesIO(result.content)
        payload.headers = Message()
        payload.headers["Content-Type"] = "application/json"
        return payload

    monkeypatch.setattr(OpenerDirector,"open",send)
    args = argparse.Namespace(base_url="http://127.0.0.1:18081",token_file=path,action="discover")
    assert ops_client._handler(args)==0
    assert ops_client._handler(args)==0
    assert routes == [REFRESH,"/machine/v1/capabilities","/machine/v1/capabilities"]
    output = capsys.readouterr().out
    assert grant.credential.actor in output and "r2." not in output and "a2." not in output


def test_product_operating_scopes_are_explicit_and_shop_bound(env):
    base = "product.read.v2"
    scopes = {base, "product.profit.read", "product.shop:test-1"}
    for invalid in (scopes - {base}, scopes - {"product.shop:test-1"}, {base, "product.shop:test-1"}):
        with pytest.raises(InvalidArgumentError):
            issue(env, role="editor", scopes=invalid)
    with pytest.raises(InvalidArgumentError):
        issue(env, scopes=scopes)
    grant = issue(env, role="editor", scopes=scopes)
    session = env.api.refresh(grant.token)
    identity = env.service.authenticate(session.access_token)
    assert identity.owner == "owner" and not identity.owner_admin
    assert identity.scopes == scopes | {"product.read"}
    assert "sales.read" not in identity.scopes and "channel.read" not in identity.scopes
    assert "owner_admin" not in grant.credential.to_public()
    with closing(env.db.connect()) as db:
        db.execute("UPDATE users SET enabled=0 WHERE username='owner'")
    assert env.service.authenticate(session.access_token) is None


def test_mcp_edit_requires_new_continuous_admin_grant(env):
    from commerce_ops.application.system.product_access import MCP_EDITS
    from commerce_ops.application.system.machine_identity import validate_scopes
    for scope in MCP_EDITS:
        for role in Role:
            with pytest.raises(InvalidArgumentError):
                validate_scopes([scope], role)
            if role != Role.ADMIN:
                with pytest.raises(InvalidArgumentError):
                    validate_scopes([scope], role, continuous=True)
    with closing(env.db.connect()) as conn:
        conn.execute("INSERT INTO users VALUES('editadmin','admin',1,'2026','admin','2026','admin')")
    grant = issue(env, owner="editadmin", role="admin", scopes=list(MCP_EDITS))
    session = env.api.refresh(grant.token)
    identity = env.service.authenticate(session.access_token)
    assert identity.scopes == set(MCP_EDITS) | {"product.read"}
    assert identity.owner == "editadmin"
    env.api.revoke(context=_admin(), credential_id=grant.credential.grant_id, reason="stop")
    assert not env.service.authenticate(session.access_token)
