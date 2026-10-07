"""Real shared HTTP handlers + machine middleware + Application/SQLite, synthetic Port."""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import test_channel_api as channel_tests
from test_size_grid_management_service import (
    AdapterFailure, FailingSchemaAdapter, setup,
)
from commerce_ops.application.contracts import Role
from commerce_ops.web.api import ChannelApiServices
from commerce_ops.web.app import create_app
from commerce_ops.web.security.roles import FixedUserAccessResolver
from commerce_ops.web.security.machine import MACHINE_HOST, TRANSPORT_HEADER, TRANSPORT_VALUE

BASE = '/machine/v1/channel/size-grids'
HEADERS = {'Host': MACHINE_HOST, TRANSPORT_HEADER: TRANSPORT_VALUE,
           'Authorization': 'Bearer synthetic-machine-token-0123456789abcdef'}


def client_for(tmp_path, role, scopes, *, related=None, adapter=None):
    _, _, gate, adapter, service, _ = setup(tmp_path, adapter=adapter)
    service._related_products = related
    source = channel_tests._Harness(channel_tests.make_store())
    services = ChannelApiServices(query=source.queries, commands=source.commands,
        account_checks=source.checks, live_queries=source.live, catalog=source.catalog,
        plan_checks=source.plan_checks, payload_composer=source.composer, ai=source.ai,
        media_preparation=source.media, clock=source.clock, size_grid_management=service)
    class Identity:
        def authenticate(self, token):
            return SimpleNamespace(actor='machine:synthetic', role=role, scopes=frozenset(scopes))
    app = create_app(resolve_user_role=FixedUserAccessResolver(dict(channel_tests.USERS)),
        csrf_secret=channel_tests.SECRET, trusted_proxy_hosts={'testclient'},
        allowed_hosts={MACHINE_HOST, 'testserver'}, channel_services=services, machine_identity=Identity())
    return TestClient(app), gate, adapter


def data(response):
    assert response.status_code == 200, response.text
    return response.json().get('data', response.json())


def draft_body():
    return {'channel_account_key':'acct-a', 'category_id':'MLC158467', 'name':'Tallas tienda',
            'template_attributes':{'GENDER':'female'}, 'rows':[{'SIZE':'S', 'FILTRABLE_SIZE':['size-s'],
            'CHEST_FROM':{'value':82,'unit':'cm'}}], 'measure_type':'BODY_MEASURE'}


def test_viewer_size_grid_read_reaches_real_service_without_channel_sync(tmp_path):
    client, _, _ = client_for(tmp_path, Role.VIEWER, {'size_grid.read'})
    query = {'channel_account_key':'acct-a', 'category_id':'MLC158467'}
    assert data(client.get(BASE+'/schema', params=query, headers=HEADERS))['schema']['supported']
    assert data(client.get(BASE+'/search', params=query, headers=HEADERS))['grids'] == []
    assert data(client.get(BASE+'/managed', params=query, headers=HEADERS))['items'] == []


def test_channel_authentication_failure_is_safe_and_actionable_over_http(tmp_path):
    adapter = FailingSchemaAdapter(AdapterFailure({
        "kind": "authentication", "message": "ignored response body",
        "details": {"http_status": 401},
    }))
    client, _, _ = client_for(tmp_path, Role.VIEWER, {"size_grid.read"}, adapter=adapter)

    response = client.get(BASE+"/schema", params={"channel_account_key":"acct-a",
                            "category_id":"MLC158467"}, headers=HEADERS)

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "configuration_error"
    assert response.json()["error"]["message"] == "无法使用渠道授权，请检查店铺连接后重试"
    assert response.json()["error"]["details"]["reason"] == "credential_unavailable"
    assert "ignored response body" not in response.text


def test_publisher_machine_draft_preview_publish_replay_and_gate(tmp_path):
    client, gate, adapter = client_for(tmp_path, Role.PUBLISHER,
                                      {'size_grid.read','size_grid.draft','size_grid.publish'})
    def post(path, body, key):
        return client.post(BASE+path, json=body, headers={**HEADERS,'Idempotency-Key':key})
    draft = data(post('/drafts', draft_body(), 'draft-one'))['draft']
    path = '/drafts/'+draft['draft_id']
    preview = data(post(path+'/preview', {'expected_version':draft['version']}, 'preview-one'))['preview']
    request = {'expected_version':draft['version'],'preview_id':preview['preview_id']}
    operation = data(post(path+'/publish', request, 'publish-one'))['operation']
    assert operation['status'] == 'succeeded'
    replay = data(post(path+'/publish', request, 'publish-one'))['operation']
    assert replay['operation_id'] == operation['operation_id'] and adapter.create_calls == 1
    assert post(path+'/publish', request, 'publish-two').status_code == 409
    assert adapter.create_calls == 1
    gate.allowed = False
    assert post('/drafts', draft_body(), 'maintenance-write').status_code == 403


@pytest.mark.parametrize('field,value', [('expected_version', True),('expected_version','1')])
def test_machine_strict_version_rejected_before_service(tmp_path, field, value):
    client, _, adapter = client_for(tmp_path, Role.PUBLISHER, {'size_grid.publish'})
    response = client.post(BASE+'/drafts/missing/publish', json={field:value,'preview_id':'x'},
                           headers={**HEADERS,'Idempotency-Key':'invalid-version'})
    assert response.status_code in (400,422)
    assert adapter.create_calls == 0


@pytest.mark.parametrize("scopes,visible", [
    ({"size_grid.read"}, False),
    ({"size_grid.read", "catalog.read"}, False),
    ({"size_grid.read", "channel.read"}, False),
    ({"size_grid.read", "catalog.read", "channel.read"}, True),
])
def test_related_products_require_all_existing_read_scopes(tmp_path, scopes, visible):
    class Related:
        calls = 0
        def list_plans_for_account(self, context, account_key):
            self.calls += 1
            return (SimpleNamespace(plan_id="plan-visible", product_key="synthetic-product",
                channel_account_key="acct-a", status=SimpleNamespace(value="draft"),
                content=SimpleNamespace(category_id="MLC158467", title="Synthetic title",
                    attributes={"SIZE_GRID_ID":"grid-1"}, description="INTERNAL_DO_NOT_EXPOSE")),)
    related = Related()
    client, _, adapter = client_for(tmp_path, Role.VIEWER, scopes, related=related)
    preview = adapter.preview_size_grid(None, "MLC158467", name="Tallas tienda",
        template_attributes={"GENDER":"female"}, rows=[], measure_type="BODY_MEASURE")
    adapter.create_size_grid(None, preview)
    result = data(client.get(BASE+"/grids/grid-1", params={"channel_account_key":"acct-a",
                  "category_id":"MLC158467"}, headers=HEADERS))["grid"]
    assert result["related_products_visible"] is visible
    assert related.calls == int(visible)
    assert "INTERNAL_DO_NOT_EXPOSE" not in str(result)
    if visible:
        assert result["related_products"]["items"] == [{"plan_id":"plan-visible",
            "product_key":"synthetic-product","title":"Synthetic title","status":"draft"}]
    else:
        assert "related_products" not in result


def test_web_grid_details_use_real_web_capabilities(tmp_path):
    client, _, adapter = client_for(tmp_path, Role.PUBLISHER, {"size_grid.read"})
    preview = adapter.preview_size_grid(None, "MLC158467", name="Tallas tienda",
        template_attributes={"GENDER":"female"}, rows=[], measure_type="BODY_MEASURE")
    adapter.create_size_grid(None, preview)
    response = client.get("/api/v1/channel/size-grids/grids/grid-1", params={
        "channel_account_key":"acct-a", "category_id":"MLC158467"},
        headers={"Host":"testserver", "X-Authenticated-User":"peter"})
    assert data(response)["grid"]["related_products_visible"] is True
