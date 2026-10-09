from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from commerce_ops.application.contracts import Role
from commerce_ops.web import FixedUserAccessResolver, X_AUTHENTICATED_USER, create_app
from commerce_ops.web.api.sales import create_sales_router, sales_execution_context
from commerce_ops.web.pages.sales import create_sales_pages

SECRET = "synthetic-sales-web-test-secret-0123456789"
USERS = {"admin": Role.ADMIN, "editor": Role.EDITOR, "viewer": Role.VIEWER}


class FakeSalesService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def accounts(self, context: object) -> list[dict[str, object]]:
        self.calls.append(("accounts", (context,), {}))
        return [{"channel_account_key": "ml-cl-synthetic", "display_name": "测试店铺", "coverage": {"status": "never_synced"}}]

    def orders(self, context: object, account_key: str, **filters: object) -> dict[str, object]:
        self.calls.append(("orders", (context, account_key), filters))
        return {"items": [], "page": filters["page"], "page_size": filters["page_size"], "total": 0,
                "coverage": {"status": "complete"}}

    def shipments(self, context: object, account_key: str, **filters: object) -> dict[str, object]:
        self.calls.append(("shipments", (context, account_key), filters))
        return {"items": [], "page": filters["page"], "page_size": filters["page_size"], "total": 0,
                "coverage": {"status": "complete"}}

    def aftersales(self, context: object, account_key: str, **filters: object) -> dict[str, object]:
        self.calls.append(("aftersales", (context, account_key), filters))
        return {"items": [], "page": filters["page"], "page_size": filters["page_size"], "total": 0,
                "coverage": {"status": "complete"}}

    def detail(self, context: object, account_key: str, order_id: str) -> dict[str, object]:
        self.calls.append(("detail", (context, account_key, order_id), {}))
        return {"order": {"order_id": order_id, "item_rows": []}, "shipment": None, "pictures": []}

    def export_csv(self, context: object, account_key: str, **filters: object) -> str:
        self.calls.append(("export_csv", (context, account_key), filters))
        return "order_id,status\r\nsynthetic-1,paid\r\n"

    def labels(self, context: object, account_key: str, shipment_ids: list[str]) -> bytes:
        self.calls.append(("labels", (context, account_key, shipment_ids), {}))
        return b"%PDF-1.4\nsynthetic\n%%EOF"


def build_client(service: FakeSalesService, user: str = "admin") -> tuple[TestClient, Any]:
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(USERS)),
        csrf_secret=SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
    )
    app.include_router(create_sales_router(service))
    app.include_router(create_sales_pages())
    return TestClient(app, headers={X_AUTHENTICATED_USER: user}), app


def test_sales_read_routes_forward_frozen_filters_and_disable_cache() -> None:
    service = FakeSalesService()
    with build_client(service)[0] as client:
        accounts = client.get("/api/v1/sales/accounts")
        orders = client.get("/api/v1/sales/orders", params=[
            ("account_key", "ml-cl-synthetic"), ("date_from", "2026-09-01"),
            ("date_to", "2026-10-01"), ("date_field", "date_closed"), ("statuses", "paid"),
            ("payment_status", "approved"), ("logistic_type", "fulfillment"),
            ("bucket", "all"), ("search", "SKU-42"), ("page", "2"), ("page_size", "25"),
        ])
        shipments = client.get("/api/v1/sales/shipments", params={
            "account_key": "ml-cl-synthetic", "date_from": "2026-09-01", "date_to": "2026-10-01",
            "date_field": "date_created", "bucket": "due_soon", "logistic_type": "fulfillment",
            "search": "PK-42", "page": 1, "page_size": 30,
        })
        exported = client.get("/api/v1/sales/export", params={
            "account_key": "ml-cl-synthetic", "kind": "items", "date_from": "2026-09-01",
            "date_to": "2026-10-01", "date_field": "date_created", "statuses": "paid",
            "payment_status": "approved", "logistic_type": "fulfillment", "bucket": "all", "search": "SKU-42",
        })

    assert accounts.status_code == orders.status_code == shipments.status_code == exported.status_code == 200
    assert accounts.headers["cache-control"] == "private, no-store"
    assert orders.headers["cache-control"] == "private, no-store"
    assert shipments.headers["cache-control"] == "private, no-store"
    assert exported.headers["cache-control"] == "private, no-store"
    assert exported.headers["content-type"].startswith("text/csv")
    assert 'filename="sales-items.csv"' in exported.headers["content-disposition"]
    order_call = next(call for call in service.calls if call[0] == "orders")
    assert order_call[1][1] == "ml-cl-synthetic"
    assert order_call[2] == {
        "date_from": "2026-09-01", "date_to": "2026-10-01", "date_field": "date_closed",
        "statuses": ["paid"], "payment_status": "approved", "logistic_type": "fulfillment",
        "bucket": "all", "search": "SKU-42", "page": 2, "page_size": 25,
    }
    shipment_call = next(call for call in service.calls if call[0] == "shipments")
    assert "payment_status" not in shipment_call[2]
    assert shipment_call[2]["bucket"] == "due_soon"
    assert all(call[1][0].actor == "admin" for call in service.calls)


def test_attention_filter_and_aftersales_export_forward_without_machine_schema_change() -> None:
    service = FakeSalesService()
    with build_client(service)[0] as client:
        order = client.get("/api/v1/sales/orders", params={"account_key": "ml-cl-synthetic", "needs_attention": "true"})
        shipment = client.get("/api/v1/sales/shipments", params={"account_key": "ml-cl-synthetic", "needs_attention": "true"})
        aftersales = client.get("/api/v1/sales/aftersales", params={"account_key": "ml-cl-synthetic", "needs_attention": "true"})
        exported = client.get("/api/v1/sales/export", params={
            "account_key": "ml-cl-synthetic", "kind": "aftersales", "needs_attention": "true",
        })
    assert order.status_code == shipment.status_code == aftersales.status_code == exported.status_code == 200
    assert next(call for call in service.calls if call[0] == "orders")[2]["needs_attention"] is True
    assert next(call for call in service.calls if call[0] == "shipments")[2]["needs_attention"] is True
    assert next(call for call in service.calls if call[0] == "aftersales")[2]["needs_attention"] is True
    export_call = next(call for call in service.calls if call[0] == "export_csv")
    assert export_call[2]["kind"] == "aftersales" and export_call[2]["needs_attention"] is True


def test_sales_page_requires_editor_and_uses_local_page_shell_only() -> None:
    service = FakeSalesService()
    with build_client(service, "editor")[0] as editor:
        page = editor.get("/sales?view=all&search=synthetic")
    with build_client(service, "viewer")[0] as viewer:
        denied = viewer.get("/sales")

    assert page.status_code == 200
    assert "正在读取销售数据" in page.text
    assert "全部订单" in page.text
    assert 'data-tab="pending"' in page.text
    assert 'data-tab="all"' in page.text
    assert "/static/js/sales.js" in page.text
    assert denied.status_code == 403
    assert service.calls == []


def test_machine_sales_identity_is_bound_to_credential_id_and_fails_closed() -> None:
    good = Request({"type": "http", "state": {
        "role": Role.ADMIN, "actor": "machine:reusable-name", "machine_scopes": frozenset({"sales.read"}),
        "machine_credential_id": "mc_credential-01", "request_id": "req-synthetic",
    }})
    context = sales_execution_context(good)
    assert context.actor == "machine:mc_credential-01"

    missing_id = Request({"type": "http", "state": {
        "role": Role.ADMIN, "actor": "machine:reusable-name", "machine_scopes": frozenset({"sales.read"}),
        "request_id": "req-synthetic",
    }})
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        sales_execution_context(missing_id)
    assert error.value.status_code == 403


def test_label_download_requires_explicit_csrf_confirmed_browser_post() -> None:
    service = FakeSalesService()
    client, app = build_client(service)
    token = app.state.csrf.issue(actor="admin", host="testserver")
    with client:
        response = client.post(
            "/api/v1/sales/labels",
            headers={"X-CSRF-Token": token, "Idempotency-Key": "sales-label-test-1"},
            json={"account_key": "ml-cl-synthetic", "shipment_ids": ["shipment-01"]},
        )
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.content.startswith(b"%PDF-")
    call = service.calls[0]
    assert call[0] == "labels"
    assert call[1][2] == ["shipment-01"]
