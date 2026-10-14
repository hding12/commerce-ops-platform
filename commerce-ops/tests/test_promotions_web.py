from __future__ import annotations

from itertools import count
from typing import Any

from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Role
from commerce_ops.web import FixedUserAccessResolver, X_AUTHENTICATED_USER, X_CSRF_TOKEN, X_IDEMPOTENCY_KEY, create_app
from commerce_ops.web.api.promotions import create_promotions_router
from commerce_ops.web.pages.promotions import create_promotions_pages


SECRET = "promotions-web-test-secret-0123456789"
_csrf_ids = count(1)


class PromotionsService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def accounts(self, context: object) -> list[dict[str, object]]:
        self.calls.append(("accounts", (context,), {}))
        return [{"account_key": "ml-main", "label": "Chile", "can_draft": True, "can_execute": True}]

    def catalog(self, context: object, account_key: str, *, cursor: str | None = None, limit: int = 20) -> dict[str, object]:
        self.calls.append(("catalog", (context, account_key), {"cursor": cursor, "limit": limit}))
        return {"items": [], "next_cursor": None, "complete": True, "total": 0, "queried_at": "2026-10-12T00:00:00Z", "errors": []}

    def preview(self, context: object, account_key: str, **kwargs: Any) -> dict[str, object]:
        self.calls.append(("preview", (context, account_key), kwargs))
        return {"plan_id": "plan-1", "account_key": account_key, "version": 1, "state": "DRAFT", "rows": [], "can_execute": True}

    def get_plan(self, context: object, plan_id: str) -> dict[str, object]:
        self.calls.append(("get_plan", (context, plan_id), {}))
        return {"plan_id": plan_id, "version": 1, "state": "DRAFT", "rows": []}

    def history(self, context: object, account_key: str) -> list[dict[str, object]]:
        self.calls.append(("history", (context, account_key), {}))
        return []

    def confirm(self, context: object, plan_id: str, **kwargs: Any) -> dict[str, object]:
        self.calls.append(("confirm", (context, plan_id), kwargs))
        return {"plan_id": plan_id, "version": 2, "state": "CONFIRMED", "rows": []}

    def execute_next(self, context: object, plan_id: str) -> dict[str, object]:
        self.calls.append(("execute_next", (context, plan_id), {}))
        return {"plan_id": plan_id, "state": "COMPLETED", "rows": []}

    def reconcile(self, context: object, plan_id: str) -> dict[str, object]:
        self.calls.append(("reconcile", (context, plan_id), {}))
        return {"plan_id": plan_id, "state": "DRAFT", "rows": []}


def build_client(service: PromotionsService, user: str = "alice") -> TestClient:
    app = create_app(
        resolve_user_role=FixedUserAccessResolver({"alice": Role.ADMIN, "editor": Role.EDITOR, "viewer": Role.VIEWER}),
        csrf_secret=SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
    )
    app.include_router(create_promotions_router(service))
    app.include_router(create_promotions_pages())
    app.state.csrf_secret = SECRET
    client = TestClient(app, headers={X_AUTHENTICATED_USER: user})
    return client


def csrf(client: TestClient, actor: str = "alice") -> dict[str, str]:
    return {
        X_CSRF_TOKEN: client.app.state.csrf.issue(actor=actor, host="testserver"),
        X_IDEMPOTENCY_KEY: f"promotions-test-idempotency-{next(_csrf_ids):08d}",
        "Origin": "http://testserver",
    }


def test_promotions_get_routes_forward_fixed_pagination_and_context() -> None:
    service = PromotionsService()
    with build_client(service) as client:
        accounts = client.get("/api/promotions/accounts")
        catalog = client.get("/api/promotions/catalog", params={"account_key": "ml-main", "cursor": "cursor-2", "limit": 50})
        history = client.get("/api/promotions/history", params={"account_key": "ml-main"})
        plan = client.get("/api/promotions/plans/plan-1")

    assert accounts.status_code == catalog.status_code == history.status_code == plan.status_code == 200
    assert accounts.json()["data"][0]["can_execute"] is True
    assert service.calls[1][2] == {"cursor": "cursor-2", "limit": 50}
    assert [call[0] for call in service.calls] == ["accounts", "catalog", "history", "get_plan"]
    assert all(call[1][0].actor == "alice" for call in service.calls)


def test_promotions_preview_uses_strict_payload_and_forwards_only_business_fields() -> None:
    service = PromotionsService()
    with build_client(service) as client:
        response = client.post("/api/promotions/previews", headers=csrf(client), json={
            "account_key": "ml-main", "promotion_id": "deal-1", "promotion_type": "DEAL", "action": "modify",
            "rows": [{"item_id": "MLC-123", "parameters": {"deal_price": 18000, "top_deal_price": 17000}}],
            "idempotency_key": "draft-key-123",
        })
        malformed = client.post("/api/promotions/previews", headers=csrf(client), json={
            "account_key": "ml-main", "promotion_id": "deal-1", "promotion_type": "UNKNOWN", "action": "join",
            "rows": [{"item_id": "MLC-123", "parameters": {}, "fingerprint": "client-value"}],
            "idempotency_key": "draft-key-124",
        })
        matching = client.post("/api/promotions/previews", headers=csrf(client), json={
            "account_key": "ml-main", "promotion_id": "pm-1", "promotion_type": "PRICE_MATCHING", "action": "join",
            "rows": [{"item_id": "MLC-123", "parameters": {}}],
            "idempotency_key": "draft-key-125",
        })
        automatic = client.post("/api/promotions/previews", headers=csrf(client), json={
            "account_key": "ml-main", "promotion_id": "auto-1", "promotion_type": "PRICE_MATCHING_MELI_ALL", "action": "join",
            "rows": [{"item_id": "MLC-123", "parameters": {}}],
            "idempotency_key": "draft-key-126",
        })
        unknown = client.post("/api/promotions/previews", headers=csrf(client), json={
            "account_key": "ml-main", "promotion_id": "future-1", "promotion_type": "FUTURE_TYPE", "action": "join",
            "rows": [{"item_id": "MLC-123", "parameters": {}}],
            "idempotency_key": "draft-key-127",
        })

    assert response.status_code == 200
    assert matching.status_code == 200
    assert response.json()["data"]["plan_id"] == "plan-1"
    assert service.calls[0][0] == "preview"
    assert service.calls[0][2]["rows"] == [{"item_id": "MLC-123", "parameters": {"deal_price": 18000, "top_deal_price": 17000}}]
    assert malformed.status_code == 400
    assert service.calls[1][2]["promotion_type"] == "PRICE_MATCHING"
    assert service.calls[1][2]["rows"] == [{"item_id": "MLC-123", "parameters": {}}]
    assert automatic.status_code == unknown.status_code == 400
    assert len(service.calls) == 2


def test_price_discount_preview_allows_platform_activity_without_promotion_id() -> None:
    service = PromotionsService()
    with build_client(service) as client:
        response = client.post("/api/promotions/previews", headers=csrf(client), json={
            "account_key": "ml-main", "promotion_id": "", "promotion_type": "PRICE_DISCOUNT", "action": "join",
            "rows": [{"item_id": "MLC-123", "parameters": {"deal_price": 18000, "start_date": "2026-10-12", "finish_date": "2026-10-20"}}],
            "idempotency_key": "discount-key-123",
        })
    assert response.status_code == 200
    assert service.calls[0][2]["promotion_id"] == ""


def test_promotions_confirm_execute_and_reconcile_use_fixed_service_methods() -> None:
    service = PromotionsService()
    with build_client(service) as client:
        confirmed = client.post("/api/promotions/plans/plan-1/confirm", headers=csrf(client), json={
            "expected_version": 1, "idempotency_key": "confirm-key-123", "confirm": True,
        })
        executed = client.post("/api/promotions/plans/plan-1/execute", headers=csrf(client), json={})
        reconciled = client.post("/api/promotions/plans/plan-1/reconcile", headers=csrf(client), json={})
        extra = client.post("/api/promotions/plans/plan-1/execute", headers=csrf(client), json={"retry": True})

    assert confirmed.status_code == executed.status_code == reconciled.status_code == 200
    assert extra.status_code == 400
    assert [call[0] for call in service.calls] == ["confirm", "execute_next", "reconcile"]
    assert service.calls[0][2] == {"expected_version": 1, "idempotency_key": "confirm-key-123", "confirm": True}


def test_promotions_page_is_read_only_shell_and_rejects_viewer() -> None:
    service = PromotionsService()
    with build_client(service) as client:
        page = client.get("/promotions")
    assert page.status_code == 200
    assert "活动中心" in page.text
    assert 'data-confirm-dialog' in page.text
    assert 'href="/promotions"' not in page.text or "活动" in page.text
    assert service.calls == []

    with build_client(service, "viewer") as client:
        denied = client.get("/promotions")
    assert denied.status_code == 403

