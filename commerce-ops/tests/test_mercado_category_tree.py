"""ML 官方树窄查询的跨包契约；仅合成 transport，无真实 HTTP/凭证。"""
from datetime import datetime, timezone
import json
import pytest
from commerce_ops.adapters.channel.mercado import MercadoChannelAdapterBridge
from commerce_ops.adapters.channel.read_services import ChannelReadServices
from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.application.channel.adapter import MercadoCategoryTreeResult
from commerce_ops.application.contracts.errors import InvalidArgumentError
from mercado_ops.adapters.v2.adapter import MercadoChannelAdapter
from mercado_ops.adapters.v2.transport import FakeHttpTransport
from mercado_ops.adapters.v2.contracts import MercadoCategoryTreeResult as MirrorTree

PATH = [{"id": "MLC100", "name": "Ropa"}, {"id": "MLC101", "name": "Vestidos"}]
class Store:
    def put(self, snapshot): raise AssertionError("tree queries must not persist snapshots")
    def get(self, *args): raise AssertionError("tree queries must not read snapshots")
class Token:
    def token_for(self, ref): return "synthetic-token"

def test_real_adapter_bridge_service_preserves_tree_contract():
    documents = [[{"id": "MLC100", "name": "Ropa"}],
        {"id": "MLC101", "name": "Vestidos", "path_from_root": PATH,
         "children_categories": [], "settings": {"listing_allowed": True}}]
    transport = FakeHttpTransport(responses=[(200, {}, json.dumps(d).encode()) for d in documents])
    adapter = MercadoChannelAdapter(transport=transport, token_provider=Token(), api_base_url="https://api.mercadolibre.test")
    service = ChannelReadServices(adapters={Channel.MERCADO_LIBRE: MercadoChannelAdapterBridge(adapter=adapter)}, snapshot_store=Store())
    account = ChannelAccount(channel=Channel.MERCADO_LIBRE, channel_account_key="fixture-account", display_name="Fixture", credential_ref="fixture-ref", created_at=datetime.now(timezone.utc))
    root = service.mercado_category_tree(account).to_public()
    assert root["current_category"] is None
    assert root["children"] == [{"category_id": "MLC100", "name": "Ropa"}]
    leaf = service.mercado_category_tree(account, "MLC101").to_public()
    assert leaf["current_category"] == {"category_id": "MLC101", "name": "Vestidos", "path_from_root": PATH, "is_selectable": True}
    assert [(c["method"], c["url"].split('.test')[-1]) for c in transport.calls] == [("GET", "/sites/MLC/categories"), ("GET", "/categories/MLC101")]

@pytest.mark.parametrize("dto", [MercadoCategoryTreeResult, MirrorTree])
def test_tree_dto_freezes_input_and_rejects_cycles_and_duplicates(dto):
    current = {"category_id": "MLC101", "name": "Vestidos", "path_from_root": [dict(p) for p in PATH], "is_selectable": False}
    value = dto(site_id="MLC", current_category=current, children=(("MLC102", "Verano"),))
    current["path_from_root"][0]["name"] = "changed"
    assert value.to_public()["current_category"]["path_from_root"][0]["name"] == "Ropa"
    with pytest.raises(TypeError): value.current_category["name"] = "changed"
    current["path_from_root"] = PATH
    for children in ((("MLC100", "ancestor"),), (("MLC102", "X"), ("MLC102", "X")), (("MLB102", "foreign"),)):
        with pytest.raises((InvalidArgumentError, ValueError)):
            dto(site_id="MLC", current_category=current, children=children)
    current["path_from_root"] = [PATH[0], PATH[0], PATH[1]]
    with pytest.raises((InvalidArgumentError, ValueError)):
        dto(site_id="MLC", current_category=current, children=())

@pytest.mark.parametrize("settings,children,selectable", [({}, [], False), ({"listing_allowed": False}, [], False), ({"listing_allowed": True}, [{"id":"MLC102","name":"Child"}], False)])
def test_only_explicit_publishable_leaf_is_selectable(settings, children, selectable):
    doc={"id":"MLC101","name":"Vestidos","path_from_root":PATH,"children_categories":children,"settings":settings}
    transport=FakeHttpTransport(responses=[(200,{},json.dumps(doc).encode())])
    adapter=MercadoChannelAdapter(transport=transport,token_provider=Token(),api_base_url="https://api.mercadolibre.test")
    account=ChannelAccount(channel=Channel.MERCADO_LIBRE,channel_account_key="fixture-account",display_name="Fixture",credential_ref="fixture-ref",created_at=datetime.now(timezone.utc))
    assert adapter.get_mercado_category_tree(account,"MLC101").to_public()["current_category"]["is_selectable"] is selectable
