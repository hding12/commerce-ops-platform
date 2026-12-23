import asyncio
from types import SimpleNamespace

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from commerce_ops.mcp.server import install
from commerce_ops.web.app import SecurityMiddleware
from test_machine_catalog_api import MACHINE_HEADERS, ScopedMachineIdentity, Role, make_harness
from unittest.mock import Mock

import pytest
from commerce_ops.application.channel.accounts import Channel, ChannelAccountStatus
from commerce_ops.application.contracts import InvalidArgumentError
from commerce_ops.application.market_trends import MarketTrends
from commerce_ops.application.system.machine_identity import validate_scopes


def test_trends_sdk(tmp_path):
    scope = "market.trends.read"
    for role, continuous in [(Role.ADMIN, False), (Role.VIEWER, True)]:
        with pytest.raises(InvalidArgumentError):
            validate_scopes({scope},role,continuous=continuous)
    scopes = validate_scopes({"product.read","product.shop:test",scope},Role.ADMIN,continuous=True)
    identity = ScopedMachineIdentity(Role.ADMIN, scopes)
    actor = identity.identity
    actor.actor = "machine:grant:synthetic"
    actor.owner = "synthetic"
    actor.owner_admin = True
    app = make_harness(tmp_path, identity=identity).app
    gate = next(m.kwargs["machine_gate"] for m in app.user_middleware if m.cls is SecurityMiddleware)
    channels, gateway = Mock(), Mock()
    channels.get_account.return_value = SimpleNamespace(channel_account_key="test",config_profile={},
        channel=Channel.MERCADO_LIBRE,status=ChannelAccountStatus.ENABLED)
    service = MarketTrends(None,channels,gateway)
    install(app, gate, SimpleNamespace(), None, trends=service)

    async def exercise(session):
        async def visible():
            return "category_trends" in {t.name for t in (await session.list_tools()).tools}
        async def read(category="MLC161360"):
            return await session.call_tool("category_trends", {"category_id":category})
        assert await visible()
        assert (await read("MLC1?q=a")).isError
        for size in (50,17,0):
            gateway.trends.return_value = [dict(keyword=f"luz {i}") for i in range(size)]
            result = await read()
            assert not result.isError, result
            data = result.structuredContent
            assert data["count"] == size and data["heat_index"] is None
            assert all(bool(x["signal"]) == (size==50) for x in data["keywords"])
        channels.get_account.assert_called_with("test")
        channels.get_account.return_value=None
        assert (await read()).isError
        for denied in (scopes-{scope},scopes-{"product.shop:test"}):
            actor.scopes=denied
            assert not await visible() and (await read()).isError
        actor.scopes=scopes
        actor.owner_admin=False
        assert not await visible() and (await read()).isError
        assert gateway.trends.call_count==3

    async def run():
        transport = httpx.ASGITransport(app=app, client=("testclient", 1))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=transport, headers=MACHINE_HEADERS) as http:
                async with streamable_http_client("http://machine.internal/machine/v1/mcp", http_client=http) as (r,w,_):
                    async with ClientSession(r,w) as session:
                        await session.initialize()
                        await exercise(session)
    asyncio.run(run())
