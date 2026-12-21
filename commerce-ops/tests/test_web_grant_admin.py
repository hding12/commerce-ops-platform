from contextlib import closing
import pytest
from fastapi.testclient import TestClient
from commerce_ops.application.contracts import Role, Source, ExecutionContext, Capability, PermissionDeniedError
from commerce_ops.application.system.grant_admin import WebGrantAdmin
from commerce_ops.web.app import create_app
from commerce_ops.web.security.roles import FixedUserAccessResolver
from test_machine_grants import env, identity_runtime
from test_machine_catalog_api import MACHINE_HEADERS, CSRF_SECRET

API = "/api/v1/admin/authorizations"
PAGE = "/preview/react/settings/authorizations"
BODY = dict(name="运营助手", owner="owner", scopes=["catalog.read"], days=30)


def make_client(env):
    roles = {role.value: role for role in Role}
    with closing(env.db.connect()) as db:
        db.executemany("INSERT INTO users VALUES(?,?,1,'2026','admin','2026','admin')",
                       [(name, role.value) for name, role in roles.items()])
    return TestClient(create_app(resolve_user_role=FixedUserAccessResolver(roles), csrf_secret=CSRF_SECRET,
        trusted_proxy_hosts={"testclient"}, allowed_hosts={"testserver","machine.internal"},
        machine_identity=env.service))


def headers(client, name="admin", key="create-1234"):
    return {"X-Authenticated-User":name, "Idempotency-Key":key,
            "X-CSRF-Token":client.app.state.csrf.issue(actor=name,host="testserver")}


@pytest.mark.parametrize("actor",["viewer","editor","publisher"])
def test_page_and_all_apis_forbidden(env,actor):
    client=make_client(env)
    h=headers(client,actor)
    for url in [PAGE,API]:
        assert client.get(url,headers=h).status_code==403
    for url in [API,API+"/any/revoke"]:
        assert client.post(url,headers=h,json=BODY).status_code==403
    assert not env.api.store.grants()


def test_machine_and_unauthenticated(env):
    client=make_client(env)
    assert client.get(API).status_code==401
    assert client.get(API,headers={**headers(client),**MACHINE_HEADERS}).status_code in (401,403)
    with pytest.raises(PermissionDeniedError):
        WebGrantAdmin(env.api).overview(ExecutionContext("machine:admin",Source.WEB,frozenset({Capability.ADMIN})))
    assert client.post(API,headers={"X-Authenticated-User":"admin"},json=BODY).status_code==403


@pytest.mark.parametrize("scope", ["catalog.read", "product.read"])
def test_issue_once_and_revoke(env, scope):
    body = {**BODY, "scopes": [scope]}
    client=make_client(env)
    h={**headers(client),"Authorization":"Basic synthetic"}
    result=client.get(API,headers=h)
    assert result.status_code==200 and result.headers["cache-control"]=="no-store"
    assert "owner" in [item["name"] for item in result.json()["data"]["owners"]]
    assert client.post(API,headers=h,json={**BODY,"role":"admin"}).status_code==400
    assert client.post(API,headers=h,json={**BODY,"scopes":["catalog.manage"]}).status_code==403
    assert client.post(API,headers=h,json={**BODY,"scopes":["sales.read"]}).status_code==400
    response=client.post(API,headers=h,json=body)
    assert response.status_code==200 and response.headers["cache-control"]=="no-store"
    data=response.json()["data"]
    assert data["grant"]["role"]=="viewer"
    session=env.api.refresh(data["token"])
    assert session and env.service.authenticate(session.access_token)
    assert env.service.authenticate(session.access_token).scopes == {scope}
    retry=client.post(API,headers=h,json=body)
    assert retry.status_code==409 and data["token"] not in retry.text
    rows=client.get(API,headers=h)
    assert data["token"] not in rows.text and len(rows.json()["data"]["grants"])==1
    url=API+"/"+data["grant"]["grant_id"]+"/revoke"
    for _ in range(2):
        assert client.post(url,headers=headers(client,key="revoke-1234")).status_code==200
    assert not env.service.authenticate(session.access_token) and not env.api.refresh(session.refresh_token)
    assert client.get(API,headers=h).json()["data"]["grants"][0]["revoked"]


def test_stale_admin_resolver_cannot_grant(env):
    client=make_client(env)
    with closing(env.db.connect()) as db:
        db.execute("UPDATE users SET enabled=0 WHERE username='admin'")
    assert client.post(API,headers=headers(client),json=BODY).status_code==403
    assert client.get(API,headers=headers(client)).status_code==403


def test_product_scopes_selected_by_admin_and_only_enabled_shop(env):
    from types import SimpleNamespace as NS
    from commerce_ops.application.contracts import InvalidArgumentError
    make_client(env)
    ctx = ExecutionContext("admin", Source.WEB, frozenset({Capability.ADMIN, Capability.READ}),
                           idempotency_key="synthetic-product-read")
    accounts = [NS(channel_account_key=key, status=NS(value=status), channel=NS(value="mercado_libre"),
                   display_name="synthetic") for key,status in (("a","enabled"),("b","disabled"))]
    manager = WebGrantAdmin(env.api, NS(list_accounts=lambda context: accounts))
    options = {o["scope"]:o["level"] for g in manager.overview(ctx)["groups"] for o in g["options"]}
    assert options["product.read.v2"] == 0 and options["product.profit.read"] == 1
    assert "product.shop:a" in options and "product.shop:b" not in options
    base = ["product.read.v2", "product.profit.read"]
    for extra in ([], ["product.shop:b"], ["product.shop:unknown"]):
        with pytest.raises(InvalidArgumentError):
            manager.create(ctx, {**BODY, "scopes":base+extra})
    issued = manager.create(ctx, {**BODY, "scopes":base+["product.shop:a"]})
    session = env.api.refresh(issued.token)
    identity = env.service.authenticate(session.access_token)
    assert identity.role is Role.EDITOR
    assert identity.scopes == {*base, "product.read", "product.shop:a"}
