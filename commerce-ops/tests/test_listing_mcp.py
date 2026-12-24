import asyncio
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

import test_channel_api as fake
from test_machine_grants import env, issue
from test_machine_identity import identity_runtime
from test_mcp_native_oauth import headers, RESOURCE, CSRF_SECRET
from commerce_ops.application.contracts import Role, InvalidArgumentError
from commerce_ops.application.system.machine_identity import validate_scopes
from commerce_ops.mcp.server import install
from commerce_ops.web.app import create_app, SecurityMiddleware
from commerce_ops.web.security.roles import FixedUserAccessResolver

SHOP = fake.ACCOUNT
SCOPE = "mcp.mlc.listing:" + SHOP
BASE = ["product.read.v2", "product.channel.read", "product.shop:" + SHOP]


def test_scope_is_continuous_admin_shop_only():
    for scopes, role, continuous in [(BASE+[SCOPE], Role.ADMIN, False),
                                      (BASE+[SCOPE], Role.EDITOR, True),
                                      ([SCOPE], Role.ADMIN, True)]:
        with pytest.raises(InvalidArgumentError):
            validate_scopes(scopes, role, continuous=continuous)


@pytest.mark.parametrize("allowed", [True, False])
def test_mlc_tools(env, allowed):
    with closing(env.db.connect()) as db:
        db.execute("UPDATE users SET role='admin' WHERE username='owner'")
    grant = issue(env, role='admin', scopes=BASE+([SCOPE] if allowed else []))
    token = env.api.refresh(grant.token).access_token
    h = fake.make_harness()
    h.store.plans.clear()
    h.store.listings.clear()
    h.store.submissions.clear()
    h.store.jobs.clear()
    h.media.state = "missing"
    for name in ["confirm_plan", "update_plan_draft"]:
        original = getattr(h.commands, name)
        def checked(ctx, *, expected_plan, original=original, **kw):
            assert h.store.plans[kw["plan_id"]] == expected_plan
            return original(ctx, **kw)
        setattr(h.commands, name, checked)
    services = SimpleNamespace(query=h.queries, commands=h.commands, clock=h.clock,
        media_preparation=h.media, plan_checks=h.plan_checks, payload_composer=h.composer,
        publish_recovery=None, external_listing_associations=None, catalog=h.catalog)
    app = create_app(machine_identity=env.service,
        resolve_user_role=FixedUserAccessResolver({'owner':Role.ADMIN}), csrf_secret=CSRF_SECRET,
        trusted_proxy_hosts={'testclient'}, allowed_hosts={'machine.internal','testserver'})
    gate = next(m.kwargs['machine_gate'] for m in app.user_middleware if m.cls is SecurityMiddleware)
    install(app, gate, SimpleNamespace(), None, channels=services)

    async def exercise(session):
        await session.initialize()
        tools = [t.name for t in (await session.list_tools()).tools if t.name.startswith("listing_")]
        assert len(tools) == (10 if allowed else 0)
        async def invoke(name, error=False, shop=SHOP, **args):
            res = await session.call_tool("listing_"+name, dict(shop=shop, **args))
            assert res.isError == error, res.content
            return res.structuredContent
        await invoke("context", product_key=fake.PRODUCT, shop="other", error=True)
        await invoke("context", product_key=fake.PRODUCT, error=not allowed)
        if not allowed:
            return
        await invoke("category_search", query="calza")
        await invoke("category_requirements", category_id=fake.CATEGORY)
        draft = dict(product_key=fake.PRODUCT, source_revision_id="rev-0001",
                     internal_sku=fake.SKU_1, variant_key="var-001", price_clp=12990,
                     publish_quantity=2, category_id=fake.CATEGORY, title="Ejemplo",
                     description="Muestra", attributes={}, hero_version_refs=["hero-0001"])
        async def apply(name, **args):
            preview = await invoke(name, **args)
            return await invoke(name, confirmation_id=preview["confirmation_id"], **args)
        await invoke("draft_save", draft=dict(draft, clone_of_plan_id="x"), error=True)
        await apply("price_set", internal_sku=fake.SKU_1, amount_clp=12990)
        saved = await apply("draft_save", draft=draft)
        plan_id = saved["plan"]["plan_id"]
        assert (await invoke("preview", plan_id=plan_id))["blockers"]
        assert not h.media.prepare_calls
        await apply("media_prepare", plan_id=plan_id)
        missing = "item.attribute.missing.seller.package.dimensions"
        h.commands.validate_official_payloads = lambda *a, **kw: (dict(ok=False, cause_codes=[missing]),)
        blocked = await invoke("preview", plan_id=plan_id)
        assert blocked["official_cause_codes"] == [missing]
        assert "SELLER_PACKAGE_WEIGHT" in blocked["blockers"][0]
        assert "confirmation_id" not in blocked and not h.store.submissions
        h.commands.validate_official_payloads = lambda *a, **kw: ()
        assert "confirmation_id" not in await invoke("preview", plan_id=plan_id)
        h.commands.validate_official_payloads = lambda *a, **kw: (dict(ok=True),)
        old = (await invoke("preview", plan_id=plan_id))["confirmation_id"]
        await apply("draft_save", plan_id=plan_id, draft=dict(draft, title="Modificado"))
        await invoke("publish", plan_id=plan_id, confirmation_id=old, confirm_publish=True, error=True)
        assert not h.store.submissions
        code = (await invoke("preview", plan_id=plan_id))["confirmation_id"]
        await invoke("publish", plan_id=plan_id, confirmation_id=code, confirm_publish=True)
        await invoke("publish", plan_id=plan_id, confirmation_id=code, confirm_publish=True, error=True)
        assert len(h.store.submissions) == 1
        await invoke("status", plan_id=plan_id)
        submission = next(iter(h.store.submissions.values()))
        await invoke("reconcile", plan_id=plan_id, submission_id=submission.submission_id, error=True)
        h.store.submissions["unknown"] = fake._submission(
            "unknown", submission.listing_key, fake.SubmissionStatus.UNKNOWN, plan_id=plan_id)
        await apply("reconcile", plan_id=plan_id, submission_id="unknown")
        assert h.store.submissions["unknown"].status == fake.SubmissionStatus.RECONCILING
        assert h.commands.write_calls.count("confirm_plan") == 1

    async def run():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app,client=('testclient',1)),
                                         headers=headers(token)) as client:
                async with streamable_http_client(RESOURCE,http_client=client) as (r,w,_):
                    async with ClientSession(r,w) as session:
                        await exercise(session)
    asyncio.run(run())


def test_family_context_rebound_sku_and_shop_isolation():
    from commerce_ops.mcp.listing import _known_listings, _conflict
    rows = [dict(channel_account_key=SHOP, external_listing_id="MLC01",
                 members=[dict(internal_sku="origin", seller_sku="remote")],
                 effective_members=[dict(internal_sku="bound", private="hidden")]),
            dict(channel_account_key="other", external_listing_id="MLC02",
                 members=[dict(internal_sku="new")])]
    known = dict(listings=_known_listings(rows, SHOP), plans=[])
    assert len(known["listings"]) == 1 and "private" not in str(known)
    def blocked(sku, seller=None):
        return _conflict(known, SimpleNamespace(internal_sku=sku, effective_seller_sku=seller or sku))
    assert not blocked("new")
    assert all(blocked(k) for k in ("bound", "origin", "remote"))
    assert blocked("new", "remote")
    known["plans"] = [dict(status="confirmed", skus=["old", "other-sku"])]
    assert not blocked("new") and blocked("other-sku")
    known["plans"].append(dict(status="draft", skus=["new"]))
    assert not blocked("new")
    known["listings"].append(dict(external_listing_id="MLC03"))
    assert blocked("new")
