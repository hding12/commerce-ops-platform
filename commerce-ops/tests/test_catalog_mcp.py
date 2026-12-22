import asyncio
from types import SimpleNamespace

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from commerce_ops.mcp.server import install
from commerce_ops.web.app import SecurityMiddleware
from test_machine_catalog_api import MACHINE_HEADERS, ScopedMachineIdentity, Role, make_harness


def test_navigation_sdk(tmp_path):
    identity = ScopedMachineIdentity(Role.ADMIN, frozenset({"product.read", "catalog.read"}))
    actor = identity.identity
    actor.actor = "machine:grant:synthetic"
    actor.owner = "synthetic"
    h = make_harness(tmp_path, identity=identity)
    app = h.app
    gate = next(m.kwargs["machine_gate"] for m in app.user_middleware if m.cls is SecurityMiddleware)
    install(app, gate, SimpleNamespace(classification=app.state.catalog_classification), None)

    async def exercise(session):
        async def names():
            return {t.name for t in (await session.list_tools()).tools if t.name.startswith("catalog_")}

        async def invoke(name, /, **kw):
            result = await session.call_tool(name, kw)
            assert not result.isError, result
            return result.structuredContent

        assert await names() == {"catalog_list", "catalog_suggest"}
        await invoke("catalog_suggest", name="Alfombra")
        guide = await invoke("product_help", topic="catalog")
        assert guide["catalog_permissions"] == dict(read=True, classify=False, category=False)
        page = await invoke("catalog_list", limit=2)
        assert page["next_offset"] == 2
        proposal = dict(kind="classify", change_reason="synthetic", updates=[
            dict(product_key=i["product_key"], category_id="floor-mats", expected_version=0)
            for i in page["items"]])
        assert (await session.call_tool("catalog_preview", dict(proposal=proposal))).isError
        actor.scopes |= {"catalog.classify"}
        assert len(await names()) == 4
        preview = await invoke("catalog_preview", proposal=proposal)
        args = dict(proposal=proposal, confirmation_id=preview["confirmation_id"])
        assert (await session.call_tool("catalog_apply", {**args, "proposal":dict(proposal, change_reason="changed")})).isError
        assert not (await invoke("catalog_apply", **args))["replayed"]
        assert (await invoke("catalog_apply", **args))["replayed"]
        assert (await session.call_tool("catalog_preview", dict(proposal=proposal))).isError
        node = dict(kind="category", category_id="sample", label="Ejemplo", parent_id=None,
                    sort_order=2, expected_taxonomy_version=page["taxonomy_version"])
        assert (await session.call_tool("catalog_preview", dict(proposal=node))).isError
        actor.scopes |= {"catalog.manage"}
        for changes in [{}, dict(label="Nuevo", parent_id="home-textiles", sort_order=3)]:
            node.update(changes)
            preview = await invoke("catalog_preview", proposal=node)
            result = await invoke("catalog_apply", proposal=node, confirmation_id=preview["confirmation_id"])
            node["expected_taxonomy_version"] = result["taxonomy_version"]
        assert any(i["label"] == "Nuevo" for i in (await invoke("catalog_list"))["categories"])
        actor.scopes = frozenset({"product.read"})
        assert not await names()

    async def run():
        transport = httpx.ASGITransport(app=app, client=("testclient", 1))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=transport, headers=MACHINE_HEADERS) as http:
                async with streamable_http_client("http://machine.internal/machine/v1/mcp", http_client=http) as (r,w,_):
                    async with ClientSession(r,w) as session:
                        await session.initialize()
                        await exercise(session)
    asyncio.run(run())
