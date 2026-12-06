"""机器正常确认与仅网页人工恢复的边界；全部为合成内存状态。"""
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.channel import Channel
from commerce_ops.application.channel.paris_publish_recovery import ParisPublishRecoveryService
from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import NotFoundError, PermissionDeniedError
from commerce_ops.web.api import ChannelApiServices
from commerce_ops.web.app import create_app
from commerce_ops.web.security.machine import MACHINE_HOST, TRANSPORT_HEADER, TRANSPORT_VALUE
from commerce_ops.web.security.roles import FixedUserAccessResolver

import test_channel_api as fixtures


def test_paris_recovery_allows_only_admin_cli_in_addition_to_existing_web_users():
    recovery = ParisPublishRecoveryService(store=SimpleNamespace(get_plan=lambda _: None), write_gate=object())
    admin_cli = ExecutionContext(actor="synthetic-admin", source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN), idempotency_key="admin-cli-recovery")
    with pytest.raises(NotFoundError):
        recovery.list_units(admin_cli, "synthetic-source")
    for ctx in (
        ExecutionContext(actor="synthetic-editor", source=Source.CLI,
            capabilities=capabilities_for_role(Role.EDITOR), idempotency_key="editor-cli-recovery"),
        ExecutionContext(actor="machine:synthetic-admin", source=Source.CLI,
            capabilities=frozenset({Capability.ADMIN, Capability.READ}), idempotency_key="machine-recovery"),
    ):
        with pytest.raises(PermissionDeniedError):
            recovery.list_units(ctx, "synthetic-source")
    web_admin = ExecutionContext(actor="synthetic-admin", source=Source.WEB,
        capabilities=capabilities_for_role(Role.ADMIN), idempotency_key="web-admin-recovery")
    with pytest.raises(NotFoundError):
        recovery.list_units(web_admin, "synthetic-source")


@pytest.mark.parametrize("channel,role,scopes,is_recovery,expected", [
    (Channel.PARIS, Role.PUBLISHER, {"channel.publish", "channel.draft"}, False, 200),
    (Channel.MERCADO_LIBRE, Role.PUBLISHER, {"channel.publish", "channel.draft"}, False, 200),
    (Channel.PARIS, Role.PUBLISHER, {"channel.read"}, False, 403),
    (Channel.PARIS, Role.EDITOR, {"channel.publish"}, False, 403),
    (Channel.PARIS, Role.PUBLISHER, {"channel.publish"}, True, 403),
    (Channel.PARIS, Role.ADMIN, {"channel.publish"}, True, 403),
])
def test_machine_confirmation_keeps_normal_publish_and_recovery_separate(channel, role, scopes, is_recovery, expected):
    source = fixtures._Harness(fixtures.make_store())
    if channel is Channel.PARIS:
        source.store.plans[fixtures.PLAN_DRAFT] = replace(
            source.store.plans[fixtures.PLAN_DRAFT], channel=channel,
            channel_account_key=fixtures.ACCOUNT_PARIS,
            adapter_version="paris.adapter.v1", schema_version="paris.publish.v2",
        )
    recovery = ParisPublishRecoveryService(
        store=SimpleNamespace(get_publish_recovery=lambda _: {} if is_recovery else None),
        write_gate=source.gate,
    )
    services = ChannelApiServices(
        query=source.queries, commands=source.commands, account_checks=source.checks,
        live_queries=source.live, catalog=source.catalog, plan_checks=source.plan_checks,
        payload_composer=source.composer, ai=source.ai,
        media_preparation=source.media, clock=source.clock, publish_recovery=recovery,
    )
    identity = SimpleNamespace(authenticate=lambda _: SimpleNamespace(
        actor="machine:synthetic-publisher", role=role, scopes=frozenset(scopes)))
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(fixtures.USERS)), csrf_secret=fixtures.SECRET,
        trusted_proxy_hosts={"testclient"}, allowed_hosts={MACHINE_HOST},
        channel_services=services, machine_identity=identity,
    )
    headers = {"Host": MACHINE_HOST, TRANSPORT_HEADER: TRANSPORT_VALUE,
               "Authorization": "Bearer synthetic-machine-token-0123456789abcdef",
               "Idempotency-Key": "synthetic-normal-confirm"}
    url = f"/machine/v1/channel/plans/{fixtures.PLAN_DRAFT}/actions"
    before = (len(source.store.submissions), len(source.store.jobs))
    with TestClient(app) as client:
        response = client.post(url, json={"action": "confirm"}, headers=headers)
        assert response.status_code == expected, response.text
        if expected == 200:
            data = response.json()["data"]
            assert data["plan"]["status"] == "confirmed"
            replay = client.post(url, json={"action": "confirm"}, headers=headers)
            assert replay.status_code == 200
            assert replay.json()["data"]["job"]["job_id"] == data["job"]["job_id"]
            assert (len(source.store.submissions), len(source.store.jobs)) == (before[0]+1, before[1]+1)
        else:
            assert source.store.plans[fixtures.PLAN_DRAFT].status.value == "draft"
            assert (len(source.store.submissions), len(source.store.jobs)) == before
            assert source.composer.calls == 0
    assert source.live.calls == []
