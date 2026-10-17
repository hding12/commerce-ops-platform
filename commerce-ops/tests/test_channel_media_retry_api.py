"""图片显式恢复的真实HTTP门禁；所有服务、身份及媒体均为合成。"""
import pytest
from test_channel_api import make_harness,media_action_url,PLAN_DRAFT

TOKEN='a'*64
KEY='media-retry-'+TOKEN

def harness_with_retry():
    harness=make_harness()
    calls=[]
    def retry(context,plan,*,expected_retry_token):
        calls.append((context.actor,context.idempotency_key,plan.plan_id,expected_retry_token))
        return harness.media._status(plan)
    harness.media.retry_failed=retry
    return harness,calls

@pytest.mark.parametrize('actor',['peter','dana'])
def test_retry_http_publishers_receive_safe_result(actor):
    h,calls=harness_with_retry()
    with h.client(actor) as client:
        response=client.post(media_action_url(),json={'action':'retry_failed','expected_retry_token':TOKEN},headers=h.write_headers(actor,idem=KEY))
    assert response.status_code==200,response.text
    assert response.json()['data']['media_preparation']['overall_ready'] is True
    assert calls==[(actor,KEY,PLAN_DRAFT,TOKEN)]

@pytest.mark.parametrize('actor',['alice','bob'])
def test_retry_http_readers_and_editors_cannot_upload(actor):
    h,calls=harness_with_retry()
    with h.client(actor) as client:
        response=client.post(media_action_url(),json={'action':'retry_failed','expected_retry_token':TOKEN},headers=h.write_headers(actor,idem=KEY))
    assert response.status_code==403,response.text
    assert not calls

@pytest.mark.parametrize('token',[None,'a'*63,'A'*64,'z'*64])
def test_retry_http_rejects_invalid_preview_token(token):
    h,calls=harness_with_retry()
    with h.client('peter') as client:
        response=client.post(media_action_url(),json={'action':'retry_failed','expected_retry_token':token},headers=h.write_headers('peter',idem=KEY))
    assert response.status_code==400,response.text
    assert not calls

def test_retry_http_does_not_expand_machine_publish_scope():
    h,calls=harness_with_retry()
    @h.app.middleware('http')
    async def machine_identity(request,call_next):
        request.state.machine_scopes=frozenset({'channel.publish','channel.read'})
        return await call_next(request)
    with h.client('peter') as client:
        response=client.post(media_action_url(),json={'action':'retry_failed','expected_retry_token':TOKEN},headers=h.write_headers('peter',idem=KEY))
    assert response.status_code==403,response.text
    assert response.json()['error']['details']['reason']=='machine_retry_forbidden'
    assert not calls

def test_retry_http_requires_valid_idempotency_header():
    h,calls=harness_with_retry()
    with h.client('peter') as client:
        for key in ('bad:key','x'*129):
            response=client.post(media_action_url(),json={'action':'retry_failed','expected_retry_token':TOKEN},headers=h.write_headers('peter',idem=key))
            assert response.status_code==400,response.text
    assert not calls
