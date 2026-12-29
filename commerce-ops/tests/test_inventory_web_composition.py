"""验证购买成本与流水可用，停用的库存动作在各入口均不可达。"""
from dataclasses import replace
import pytest
from fastapi.testclient import TestClient
from commerce_ops.application.contracts import ConfigurationError
from commerce_ops.web.app import create_app
from commerce_ops.web.api import InventoryApiServices
from commerce_ops.web.security.roles import FixedUserAccessResolver
from commerce_ops.application.system.machine_operations import MACHINE_OPERATIONS
from test_inventory_api import make_harness, SECRET, USERS, actions_url, workspace_url, movements_url, cost_payload

def build():
    h=make_harness()
    services=InventoryApiServices(h.queries,h.commands,h.alloc_query,h.media_query,h.clock)
    return h,services,dict(resolve_user_role=FixedUserAccessResolver(USERS),csrf_secret=SECRET,
        trusted_proxy_hosts={"testclient"},allowed_hosts={"testserver"})

def test_group_and_validation():
    h,services,kw=build()
    assert workspace_url() not in {r.path for r in create_app(**kw).routes if hasattr(r,"path")}
    for key in ["inventory_query","inventory_commands","allocation_query","product_workspace_query","clock"]:
        with pytest.raises(ConfigurationError):
            create_app(**kw,inventory_services=replace(services,**{key:object()}))
    app=create_app(**kw, inventory_services=services)
    with TestClient(app) as c:
        assert c.get(workspace_url()).status_code==401
        assert c.get(movements_url()).status_code==401
        assert c.post(actions_url(),json=cost_payload()).status_code==401
    names=set(app.openapi()["paths"])
    assert {"/api/v1/products/{product_key}/inventory-workspace","/api/v1/products/{product_key}/inventory/skus/{internal_sku}/movements","/api/v1/products/{product_key}/inventory/actions"}<=names
    assert all("distribution" not in n and "reallocat" not in n for n in names if n)

@pytest.mark.parametrize("action", ["receive","issue","stocktake"])
def test_decommissioned_writes(action):
    ops={o.name:o for o in MACHINE_OPERATIONS if o.name.startswith("inventory.")}
    assert not any("distribution" in k or "reallocation" in k for k in ops)
    assert ops["inventory.actions"].scope_for_body({"action": action}) is None
    h=make_harness()
    with h.client("bob") as client:
        r=client.post(actions_url(),json={"action":action,"quantity":1},headers=h.write_headers("bob",idem="legacy"))
        assert r.status_code in (400,422)
        assert client.get(workspace_url()).json()["data"]["capabilities"].keys()=={"record_cost"}
