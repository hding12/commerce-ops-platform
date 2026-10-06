"""Real shared HTTP handlers + machine middleware + Application/SQLite, synthetic Port."""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import test_channel_api as channel_tests
from test_size_grid_management_service import setup
from commerce_ops.application.contracts import Role
from commerce_ops.web.api import ChannelApiServices
from commerce_ops.web.app import create_app
from commerce_ops.web.security.roles import FixedUserAccessResolver
from commerce_ops.web.security.machine import MACHINE_HOST, TRANSPORT_HEADER, TRANSPORT_VALUE

BASE = '/machine/v1/channel/size-grids'
HEADERS = {'Host': MACHINE_HOST, TRANSPORT_HEADER: TRANSPORT_VALUE,
           'Authorization': 'Bearer synthetic-machine-token-0123456789abcdef'}


def client_for(tmp_path, role, scopes):
    _, _, gate, adapter, service, _ = setup(tmp_path)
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
        allowed_hosts={MACHINE_HOST}, channel_services=services, machine_identity=Identity())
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
