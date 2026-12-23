import json
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import PermissionDeniedError, Role
from commerce_ops.application.costing.contracts import CostingGatewayError
from commerce_ops.application.market_trends import MarketTrends, interpret
from commerce_ops.infrastructure.costing.mercado_gateway import MercadoCostingGateway
from commerce_ops.web import FixedUserAccessResolver, X_AUTHENTICATED_USER, create_app


def test_official_boundaries():
    rows = [{"keyword": f"luz {i}", "url": "https://listado.mercadolibre.cl/luz"} for i in range(50)]
    data = interpret("MLC1", rows)
    assert data["heat_index"] is None
    assert [x["band"] for x in data["rows"]] == [0]*10+[1]*20+[2]*20
    for n in (0,1,17,21,40,49):
        short = interpret("MLC1", rows[:n])["rows"]
        assert all(x["band"] is None for x in short)
        assert [x["position"] for x in short] == list(range(1,n+1))
    for bad in ({},[{}],rows+rows):
        with pytest.raises(CostingGatewayError):
            interpret("MLC1",bad)
    assert interpret("MLC1",[dict(keyword="a",url="https://listado.mercadolibre.cl.evil/")])["rows"][0]["url"] is None


def test_gateway():
    account=NS(credential_ref="synthetic",config_profile={"seller_id":"4"})
    transport=Mock()
    gateway=MercadoCostingGateway(NS(token_for=lambda _: "synthetic"),transport)
    def response(body):
        return NS(status=200,body_bytes=json.dumps(body).encode())
    transport.request.side_effect=[response(dict(id=4,site_id="MLC")),response([]),response(dict(id=3,site_id="MLC"))]
    with pytest.raises(CostingGatewayError):
        gateway.trends(account,"MLC1?q=foo")
    assert not transport.request.called
    assert gateway.trends(account,"MLC1")==[]
    assert transport.request.call_args.args==("GET","https://api.mercadolibre.com/trends/MLC/MLC1")
    with pytest.raises(CostingGatewayError):
        gateway.trends(account,"MLC1")


def test_app():
    access,store,gateway=Mock(),Mock(),Mock()
    access.market_trends.return_value=MarketTrends(access,store,gateway)
    store.list_plans_for_account.return_value=[NS(plan_id="p",content=NS(category_id="MLC1",title="Luz"))]
    store.list_listings_for_account.return_value=[NS(created_from_plan_id="p",listing_key="l",external_listing_id="MLC2",product_key="k",lifecycle_status=NS(value="active")),NS(external_listing_id=None)]
    gateway.trends.return_value=[dict(keyword="luz")]
    app=create_app(resolve_user_role=FixedUserAccessResolver({"viewer":Role.VIEWER}),
        csrf_secret="synthetic-test-01234567890123456789",trusted_proxy_hosts={"testclient","127.0.0.1"},
        allowed_hosts={"testserver"},costing_service=access)
    client=TestClient(app,headers={X_AUTHENTICATED_USER:"viewer"})
    assert client.get("/api/market/published?account=a").json()["groups"]["MLC1"][0]["product"]=="k"
    path="/api/market/trends?account=a&category=MLC1"
    assert client.get(path).json()["rows"][0]["keyword"]=="luz"
    gateway.trends.side_effect=CostingGatewayError("synthetic-private")
    error=client.get(path)
    assert error.status_code==503 and "synthetic-private" not in error.text
    access.authorized_ml_account.side_effect=PermissionDeniedError("denied")
    assert client.get(path).status_code==403
    assert client.get("/api/market/published?account=b").status_code==403
    assert gateway.trends.call_count==2
