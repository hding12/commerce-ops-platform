from __future__ import annotations

from fastapi.testclient import TestClient

from support.sales_packaging_sales_fixture import (
    ACCOUNT_KEY,
    ACTOR,
    ORDER_PACK_ID,
    ORDER_SINGLE_ID,
    SHIPMENT_ID,
    build_sales_packaging_fixture,
    validate_fixture_environment,
)


def test_sales_packaging_browser_fixture_serves_exact_synthetic_projection(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(tmp_path / "secrets"))
    validate_fixture_environment()
    app, service = build_sales_packaging_fixture()
    headers = {"X-Authenticated-User": ACTOR}

    with TestClient(app, headers=headers) as client:
        page = client.get("/sales?view=pending")
        shipments_response = client.get("/api/v1/sales/shipments", params={
            "account_key": ACCOUNT_KEY, "bucket": "awaiting_shipment",
        })
        pack_detail_response = client.get(
            f"/api/v1/sales/orders/{ORDER_PACK_ID}", params={"account_key": ACCOUNT_KEY})
        single_detail_response = client.get(
            f"/api/v1/sales/orders/{ORDER_SINGLE_ID}", params={"account_key": ACCOUNT_KEY})

    assert page.status_code == 200 and "/static/js/sales.js" in page.text
    assert shipments_response.status_code == pack_detail_response.status_code == single_detail_response.status_code == 200
    shipment = shipments_response.json()["data"]["items"][0]
    assert shipment["shipment_id"] == SHIPMENT_ID
    assert shipment["order_ids"] == [ORDER_PACK_ID, ORDER_SINGLE_ID]
    assert [row["order_id"] for row in shipment["item_rows"]] == [ORDER_PACK_ID, ORDER_SINGLE_ID]
    assert [row["inventory_item"]["issue_quantity"] for row in shipment["item_rows"]] == [6, 1]

    pack_order = pack_detail_response.json()["data"]["order"]
    pack_item = pack_order["item_rows"][0]
    pack_projection = pack_order["inventory_status"]["items"][0]
    assert (pack_item["item_id"], pack_projection["item_id"]) == ("SYNTH-ITEM-PACK", "SYNTH-ITEM-PACK")
    assert (pack_item["quantity"], pack_projection["units_per_sale"], pack_projection["issue_quantity"]) == (2, 3, 6)
    assert pack_projection["cost_status"] == "unknown"
    assert pack_projection["unit_cost_amount"] is pack_projection["line_cost_amount"] is None

    single_order = single_detail_response.json()["data"]["order"]
    single_item = single_order["item_rows"][0]
    single_projection = single_order["inventory_status"]["items"][0]
    assert (single_item["quantity"], single_projection["units_per_sale"],
            single_projection["issue_quantity"]) == (1, 1, 1)
    assert single_projection["cost_status"] == "unknown"
    assert single_projection["unit_cost_amount"] is single_projection["line_cost_amount"] is None
    assert all(call[1][0].actor == ACTOR for call in service.calls)
