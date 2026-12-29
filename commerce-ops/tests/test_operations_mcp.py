import asyncio
import json
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import test_channel_api as fake
from fastmcp.server.auth.providers.jwt import JWTVerifier, RSAKeyPair
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from test_machine_grants import env, issue
from test_machine_identity import _admin, identity_runtime
from test_mcp_native_oauth import CSRF_SECRET, ISSUER, RESOURCE, headers

from commerce_ops.application.contracts import (
    ConfigurationError,
    InvalidArgumentError,
    Role,
)
from commerce_ops.application.system.machine_identity import validate_scopes
from commerce_ops.application.system.product_access import supplement_identity
from commerce_ops.mcp.oauth import NativeOAuth, load_native_oauth
from commerce_ops.mcp.server import install
from commerce_ops.web.app import SecurityMiddleware, create_app
from commerce_ops.web.security.roles import FixedUserAccessResolver

SHOP = fake.ACCOUNT
SCOPE = "mcp.mlc.listing:" + SHOP
BASE = ["product.read.v2", "product.channel.read", "product.shop:" + SHOP]
EXTRA = ["mcp.mlc.p0:" + SHOP, "mcp.mlc.p1:" + SHOP, "mcp.sku.cost", "mcp.sku.movements"]


def test_binding(tmp_path):
    original, extra = "mg_" + "1" * 32, "mg_" + "2" * 32
    p = tmp_path / "auth"
    p.write_text(json.dumps(dict(issuer=ISSUER, resource=RESOURCE, bindings={"test": original})))
    p.chmod(0o600)
    assert not load_native_oauth(str(p)).supplements
    link = tmp_path / "auth.supplements"
    link.write_text(json.dumps({original: extra}))
    link.chmod(0o640)
    assert load_native_oauth(str(p)).supplements == {original: extra}
    link.chmod(0o666)
    with pytest.raises(ConfigurationError):
        load_native_oauth(str(p))
    link.chmod(0o600)
    link.write_text(json.dumps({extra: original}))
    with pytest.raises(ConfigurationError):
        load_native_oauth(str(p))
    for role, continuous in [(Role.EDITOR, True), (Role.ADMIN, False)]:
        with pytest.raises(InvalidArgumentError):
            validate_scopes(EXTRA, role, continuous=continuous)


def test_operations_oauth(env):
    with closing(env.db.connect()) as db:
        db.execute("UPDATE users SET role='admin' WHERE username='owner'")
    grant = issue(env, role="admin", scopes=BASE + [SCOPE])
    addon = issue(env, name="ops", role="admin", scopes=EXTRA)
    gid = grant.credential.grant_id
    aid = addon.credential.grant_id
    base = env.api.external_identity(gid)
    extra = env.api.external_identity(aid)
    assert supplement_identity(base, replace(extra, owner="someone")) == base
    assert supplement_identity(base, replace(extra, scopes=frozenset({"mcp.mlc.p1:other"}))) == base
    assert supplement_identity(base, replace(extra, scopes=frozenset({"channel.publish"}))) == base
    keys = RSAKeyPair.generate()
    verifier = JWTVerifier(
        public_key=keys.public_key,
        issuer=ISSUER,
        audience=RESOURCE,
        algorithm="RS256",
        required_scopes=["mcp.access"],
    )
    oauth = NativeOAuth(
        issuer=ISSUER, resource=RESOURCE, bindings={"test": gid}, supplements={gid: aid}, verifier=verifier
    )
    token = keys.create_token(subject="test", issuer=ISSUER, audience=RESOURCE, scopes=["mcp.access"])
    h = fake.make_harness()
    h.store.plans.clear()
    h.store.listings.clear()
    h.store.submissions.clear()
    h.store.jobs.clear()
    svc = SimpleNamespace(
        query=h.queries,
        commands=h.commands,
        clock=h.clock,
        media_preparation=h.media,
        plan_checks=h.plan_checks,
        payload_composer=h.composer,
        publish_recovery=None,
        external_listing_associations=None,
        catalog=h.catalog,
        size_grid_management=Mock(),
    )
    stock = Mock()
    plan = dict(account_key=SHOP, status="PREVIEW", plan_id="synthetic", version=1)
    stock.preview.return_value = stock.get.return_value = plan
    stock.confirm.return_value = {"ok": True}
    inv = SimpleNamespace(
        inventory_commands=Mock(), inventory_query=Mock(), clock=h.clock, channel_stock=stock
    )
    inv.inventory_query.get_product_inventory.return_value = [
        SimpleNamespace(internal_sku=fake.SKU_1, cost_current=None)
    ]
    inv.inventory_commands.record_cost.side_effect = lambda c, p, r: r
    inv.inventory_query.get_sku_movements.return_value = ()
    pricing = Mock()
    pricing.rules.return_value = dict(revision=1, rules=[])
    app = create_app(
        machine_identity=env.service,
        native_oauth=oauth,
        resolve_user_role=FixedUserAccessResolver({"owner": Role.ADMIN}),
        csrf_secret=CSRF_SECRET,
        trusted_proxy_hosts={"testclient"},
        allowed_hosts={"machine.internal", "testserver"},
    )
    gate = next(m.kwargs["machine_gate"] for m in app.user_middleware if m.cls is SecurityMiddleware)
    install(
        app,
        gate,
        SimpleNamespace(),
        None,
        channels=svc,
        inventory=inv,
        costing=pricing,
        family=Mock(),
        release=Mock(),
        hero=Mock(),
        content=Mock(),
    )

    async def exercise(session, allowed):
        await session.initialize()
        names = {t.name for t in (await session.list_tools()).tools}
        assert "listing_status" in names
        expected = {
            "sku_cost_record",
            "sku_movements",
            "listing_media_retry",
            "listing_live",
            "listing_job",
            "listing_plan_cancel",
            "listing_submission_action",
            "listing_search",
            "listing_associate",
            "listing_description_backfill",
            "listing_recovery_draft",
            "listing_release_closed",
            "costing_calculate",
            "costing_history",
            "costing_rules",
            "size_grid_query",
            "size_grid_draft",
            "size_grid_preview",
            "size_grid_publish",
            "size_grid_status",
            "shop_stock_read",
            "shop_stock_preview",
            "shop_content_read",
            "shop_content_preview",
            "shop_hero_preview",
            "shop_family_preview",
            "shop_update_confirm",
            "shop_update_status",
        }
        assert expected & names == (expected if allowed else set())

        async def invoke(name, error=False, **args):
            res = await session.call_tool(name, args)
            assert res.isError == error, (name, res.content)
            return res.structuredContent

        await invoke("listing_search", shop="other", error=True)
        if not allowed:
            await invoke("listing_search", shop=SHOP, error=True)
            return
        for topic in ["maintenance", "inventory", "costing", "pack_listing"]:
            info = await invoke("product_help", topic=topic)
            assert info["operation_permissions"][EXTRA[1]]
        assert (await invoke("costing_rules", shop=SHOP))["revision"] == 1
        assert pricing.rules.call_args.args[0].account_key == SHOP
        await invoke("sku_movements", product_key=fake.PRODUCT, internal_sku=fake.SKU_1)
        change = dict(
            action="record_cost",
            internal_sku=fake.SKU_1,
            amount=100,
            currency="CLP",
            reason="prueba",
            set_as_current=True,
        )
        cost = await invoke("sku_cost_record", product_key=fake.PRODUCT, change=change)
        await invoke(
            "sku_cost_record",
            product_key=fake.PRODUCT,
            change=dict(change, amount=200),
            confirmation_id=cost["confirmation_id"],
            error=True,
        )
        inv.inventory_commands.record_cost.assert_not_called()
        await invoke(
            "sku_cost_record",
            product_key=fake.PRODUCT,
            change=change,
            confirmation_id=cost["confirmation_id"],
        )
        inv.inventory_commands.record_cost.assert_called_once()
        update = await invoke(
            "shop_stock_preview",
            shop=SHOP,
            request_id="r1",
            request=dict(targets=[dict(item_id="MLC123", expected_quantity=0, quantity=1)], reason="prueba"),
        )
        args = dict(shop=SHOP, confirm=True, confirmation_id=update["confirmation_id"], **update["proposal"])
        await invoke("shop_update_confirm", error=True, **dict(args, paused_action="resume"))
        stock.confirm.assert_not_called()
        await invoke("shop_update_confirm", **args)
        stock.confirm.assert_called_once()
        plan.update(status="UNKNOWN")
        await invoke("shop_update_confirm", error=True, **args)
        stock.confirm.assert_called_once()
        draft = dict(
            product_key=fake.PRODUCT,
            source_revision_id="rev-0001",
            internal_sku=fake.SKU_1,
            variant_key="var-001",
            price_clp=12990,
            publish_quantity=2,
            category_id=fake.CATEGORY,
            title="Ejemplo",
            description="Muestra",
            attributes={},
            hero_version_refs=["hero-0001"],
        )
        code = (await invoke("listing_draft_save", shop=SHOP, draft=draft))["confirmation_id"]
        pid = (await invoke("listing_draft_save", shop=SHOP, draft=draft, confirmation_id=code))["plan"][
            "plan_id"
        ]
        assert (await invoke("listing_search", shop=SHOP, kind="plans"))["total"] == 1
        packed = dict(draft)
        member = {k: packed.pop(k) for k in ["internal_sku", "variant_key", "price_clp", "publish_quantity"]}
        packed.update(packaging_id="test", packaging_version=1, member=dict(member, units_per_sale=2))
        await invoke("listing_draft_save", shop=SHOP, draft=packed)
        h.media.state = "unknown"
        await invoke("listing_media_retry", shop=SHOP, plan_id=pid, error=True)
        h.media.state = "failed"
        h.media.inspect = lambda p: replace(h.media._status(p), retryable_failed=1, retry_token="a" * 64)

        def retry(c, p, expected_retry_token):
            assert expected_retry_token == "a" * 64
            h.media.state = "ready"
            return h.media._status(p)

        h.media.retry_failed = Mock(side_effect=retry)
        code = (await invoke("listing_media_retry", shop=SHOP, plan_id=pid))["confirmation_id"]
        h.media.retry_failed.assert_not_called()
        await invoke("listing_media_retry", shop=SHOP, plan_id=pid, confirmation_id=code)
        h.media.retry_failed.assert_called_once()
        h.store.submissions["u1"] = fake._submission("u1", "l1", fake.SubmissionStatus.UNKNOWN, plan_id=pid)
        h.store.jobs["j1"] = fake._job("j1", "u1", fake.JobStatus.PENDING)
        for kind in ["jobs", "submissions"]:
            assert (await invoke("listing_search", shop=SHOP, kind=kind))["total"] == 1
        assert (await invoke("listing_job", shop=SHOP, job_id="j1"))["submission"]["status"] == "unknown"
        for action in ["cancel", "requeue", "resubmit"]:
            await invoke(
                "listing_submission_action", shop=SHOP, submission_id="u1", action=action, error=True
            )
        await invoke("listing_recovery_draft", shop=SHOP, plan_id=pid, error=True)
        svc.size_grid_management.get_draft.return_value = {"channel_account_key": "other"}
        await invoke(
            "size_grid_publish",
            shop=SHOP,
            draft_id="d",
            expected_version=1,
            preview_id="test",
            confirm=True,
            error=True,
        )
        svc.size_grid_management.publish.assert_not_called()
        await invoke("costing_rules", shop=SHOP, expected_revision=0, rules=[], error=True)
        pricing.save_rules.assert_not_called()

    async def run():
        async with app.router.lifespan_context(app):
            for bearer, allowed in [
                (env.api.refresh(grant.token).access_token, False),
                (token, True),
                (token, False),
            ]:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app, client=("testclient", 1)), headers=headers(bearer)
                ) as client:
                    async with streamable_http_client(RESOURCE, http_client=client) as (r, w, _):
                        async with ClientSession(r, w) as session:
                            await exercise(session, allowed)
                if allowed:
                    env.api.revoke(context=_admin(), credential_id=aid, reason="test revoke")

    asyncio.run(run())


def test_scoped_costing_gate_and_replay(tmp_path, monkeypatch):
    from test_costing_core import _fixture

    from commerce_ops.application.contracts import (
        Capability,
        PermissionDeniedError,
        Source,
    )
    from commerce_ops.application.system.product_access import CostingGrantContext

    _, service, repo, *_ = _fixture(tmp_path, monkeypatch)
    c = CostingGrantContext(
        actor="machine:grant:mg_" + "a" * 32,
        source=Source.WEB,
        capabilities=frozenset({Capability.ADMIN, Capability.READ}),
        account_key="seller-ref",
    )
    with pytest.raises(PermissionDeniedError):
        service.save_rules(replace(c, account_key="other"), "seller-ref", [], 0, "wrong-store")
    rules = [dict(kind="percent", value="10", label="Prueba")]
    assert service.save_rules(c, "seller-ref", rules, 0, "ops-rules")["revision"] == 1
    assert service.save_rules(c, "seller-ref", rules, 0, "ops-rules")["replayed"]
    assert repo.list_rules("seller-ref")["revision"] == 1
