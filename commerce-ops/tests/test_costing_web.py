from __future__ import annotations

from itertools import count
from typing import Any

from fastapi.testclient import TestClient

from commerce_ops.application.contracts import PermissionDeniedError, Role
from commerce_ops.web import FixedUserAccessResolver, X_AUTHENTICATED_USER, X_CSRF_TOKEN, X_IDEMPOTENCY_KEY, create_app
from commerce_ops.web.api.costing import create_costing_router
from commerce_ops.web.costing_pages import create_costing_pages


SECRET = "costing-web-test-secret-0123456789abcdef"
KEYS = count(1)


class CostingService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def accounts(self, context: object) -> list[dict[str, str]]:
        self.calls.append(("accounts", (context,), {}))
        return [{"channel_account_key": "ml-main", "display_name": "合成店铺"}]

    def rules(self, context: object, account_key: str) -> dict[str, Any]:
        self.calls.append(("rules", (context, account_key), {}))
        return {"account_key": account_key, "revision": 2, "rules": [{"kind": "percent", "value": "4.5", "label": "包装损耗"}]}

    def save_rules(self, context: object, account_key: str, rules: list[dict[str, Any]], expected_revision: int, idempotency_key: str) -> dict[str, Any]:
        self.calls.append(("save_rules", (context, account_key), {"rules": rules, "expected_revision": expected_revision, "idempotency_key": idempotency_key}))
        return {"account_key": account_key, "revision": expected_revision + 1, "rules": rules}

    def calculate(self, context: object, account_key: str, subject: dict[str, Any], inputs: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        self.calls.append(("calculate", (context, account_key), {"subject": subject, "inputs": inputs, "idempotency_key": idempotency_key}))
        if account_key == "other-account":
            raise PermissionDeniedError("account grant required", details={"reason": "account_grant_required"})
        return {"calculation_id": "calc-synthetic", "account_key": account_key, "subject": subject, "scenario": inputs.get("scenario", "regular"), "price_clp": inputs.get("price_clp"), "cost": {"status": "unknown", "known_subtotal_clp": 350, "total_clp": None, "components": []}, "totals": {"known_subtotal_clp": 350, "total_clp": None, "gross_profit_clp": None}}

    def latest(self, context: object, account_key: str, subjects: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self.calls.append(("latest", (context, account_key), {"subjects": subjects}))
        return []

    def listing_estimates(self, context: object, account_key: str, item_ids: list[str]) -> list[dict[str, Any]]:
        self.calls.append(("listing_estimates", (context, account_key), {"item_ids": item_ids}))
        return []

    def history(self, context: object, account_key: str, subject: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls.append(("history", (context, account_key), {"subject": subject}))
        return []


def build_client(service: CostingService, user: str = "admin", machine: bool = False) -> TestClient:
    app = create_app(
        resolve_user_role=FixedUserAccessResolver({"admin": Role.ADMIN, "editor": Role.EDITOR, "viewer": Role.VIEWER}),
        csrf_secret=SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
    )
    app.include_router(create_costing_router(service))
    app.include_router(create_costing_pages())
    if machine:
        @app.middleware("http")
        async def mark_machine(request, call_next):
            request.state.machine_scopes = {"costing.read"}
            return await call_next(request)
    return TestClient(app, headers={X_AUTHENTICATED_USER: user})


def csrf(client: TestClient, actor: str = "admin") -> dict[str, str]:
    return {
        X_CSRF_TOKEN: client.app.state.csrf.issue(actor=actor, host="testserver"),
        X_IDEMPOTENCY_KEY: f"costing-test-idem-{next(KEYS):08d}",
        "Origin": "http://testserver",
    }


def test_costing_read_and_calculation_routes_forward_scoped_subjects() -> None:
    service = CostingService()
    with build_client(service) as client:
        assert client.get("/api/costing/accounts").status_code == 200
        assert client.get("/api/costing/accounts/ml-main/rules").status_code == 200
        calculated = client.post("/api/costing/accounts/ml-main/calculations", headers=csrf(client), json={
            "subject": {"kind": "plan", "plan_id": "plan-synthetic", "sale_key": "bundle-synthetic"},
            "inputs": {"price_clp": 8500, "scenario": "promotion"}, "idempotency_key": "calculate-idem-001",
        })
        latest = client.post("/api/costing/accounts/ml-main/latest", headers=csrf(client), json={"subjects": [{"kind": "listing", "item_id": "MLC-SYNTHETIC", "variation_id": "VAR-SYNTHETIC"}]})
        estimates = client.post("/api/costing/accounts/ml-main/listing-estimates", headers=csrf(client), json={"item_ids": ["MLC-SYNTHETIC"]})
        history = client.post("/api/costing/accounts/ml-main/history", headers=csrf(client), json={"subject": {"kind": "plan", "plan_id": "plan-synthetic", "internal_sku": "SKU-SYNTHETIC"}})

    assert calculated.status_code == 200
    assert calculated.json()["data"]["totals"]["total_clp"] is None
    assert latest.status_code == estimates.status_code == history.status_code == 200
    call = next(call for call in service.calls if call[0] == "calculate")
    assert call[2]["subject"] == {"kind": "plan", "plan_id": "plan-synthetic", "sale_key": "bundle-synthetic"}
    assert call[2]["inputs"] == {"price_clp": 8500, "scenario": "promotion"}


def test_costing_strict_payload_csrf_admin_rules_and_permission_failures() -> None:
    service = CostingService()
    with build_client(service, "editor") as client:
        denied_admin = client.put("/api/costing/accounts/ml-main/rules", headers=csrf(client, "editor"), json={
            "rules": [], "expected_revision": 2, "idempotency_key": "rule-save-key-001",
        })
        invalid_input = client.post("/api/costing/accounts/ml-main/calculations", headers=csrf(client, "editor"), json={
            "subject": {"kind": "listing", "item_id": "MLC-SYNTHETIC"}, "inputs": {"purchase_cost": 1}, "idempotency_key": "bad-input-key-001",
        })
        invalid_identity = client.post("/api/costing/accounts/ml-main/calculations", headers=csrf(client, "editor"), json={
            "subject": {"kind": "listing", "item_id": "MLC-SYNTHETIC", "association_id": "client-hint"}, "idempotency_key": "bad-identity-key-001",
        })
        client_item_id = client.post("/api/costing/accounts/ml-main/calculations", headers=csrf(client, "editor"), json={
            "subject": {"kind": "listing", "item_id": "MLC-SYNTHETIC"}, "inputs": {"shipping": {"item_id": "MLC999"}}, "idempotency_key": "client-item-key-001",
        })
        missing_csrf = client.post("/api/costing/accounts/ml-main/calculations", json={"subject": {"kind": "listing", "item_id": "MLC-SYNTHETIC"}, "idempotency_key": "missing-csrf-key-001"})
        duplicate_ids = client.post("/api/costing/accounts/ml-main/listing-estimates", headers=csrf(client, "editor"), json={"item_ids": ["MLC-SYNTHETIC", "MLC-SYNTHETIC"]})
        wrong_account = client.post("/api/costing/other-account/calculations", headers=csrf(client, "editor"), json={
            "subject": {"kind": "listing", "item_id": "MLC-SYNTHETIC"}, "idempotency_key": "wrong-account-key-001",
        })

    assert denied_admin.status_code == 403
    assert invalid_input.status_code == 400
    assert invalid_identity.status_code == 400
    assert client_item_id.status_code == 400
    assert missing_csrf.status_code == 403
    assert duplicate_ids.status_code == 400
    assert wrong_account.status_code in {403, 404}
    assert service.calls == []


def test_costing_machine_access_is_rejected_and_rules_save_requires_admin() -> None:
    service = CostingService()
    with build_client(service, machine=True) as client:
        machine_read = client.get("/api/costing/accounts")
    assert machine_read.status_code == 403
    assert service.calls == []

    with build_client(service) as client:
        saved = client.put("/api/costing/accounts/ml-main/rules", headers=csrf(client), json={
            "rules": [{"kind": "fixed_clp", "value": "250", "label": "包装"}],
            "expected_revision": 2, "idempotency_key": "rule-save-key-002",
        })
    assert saved.status_code == 200
    assert service.calls[-1][0] == "save_rules"


def test_costing_page_and_channel_overview_navigation_render() -> None:
    with build_client(CostingService()) as client:
        page = client.get("/channel/costing")
    assert page.status_code == 200
    assert "已发布商品成本核算" in page.text
    assert "缺少采购成本或平台费用" in page.text
