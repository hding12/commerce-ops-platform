from fastapi import FastAPI
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Role
from commerce_ops.web.api.catalog_classification import create_catalog_classification_router
from commerce_ops.web.app import create_app
from commerce_ops.web.security.gate import X_AUTHENTICATED_USER, X_IDEMPOTENCY_KEY
from commerce_ops.web.security.roles import FixedUserAccessResolver


class Service:
    def list_classifications(self, context): return {}
    def apply_classifications(self, **kwargs): return {}
    def update_category(self, **kwargs): return {}
    def suggest(self, name, product_type_key, context): return {}


def test_router_exposes_frozen_catalog_endpoints():
    router = create_catalog_classification_router(Service())
    app = FastAPI()
    app.include_router(router)
    routes = {(route.path, tuple(sorted(route.methods))) for route in router.routes if hasattr(route, "methods")}
    assert ("/api/v1/catalog/classifications", ("GET",)) in routes
    assert ("/api/v1/catalog/classifications", ("POST",)) in routes
    assert ("/api/v1/catalog/categories", ("POST",)) in routes
    assert ("/api/v1/catalog/classification-suggestion", ("GET",)) in routes


def test_create_app_enforces_csrf_on_classification_write_and_returns_envelope():
    app = create_app(resolve_user_role=FixedUserAccessResolver({"viewer": Role.VIEWER}), csrf_secret="catalog-api-test-secret-0123456789abcdef", trusted_proxy_hosts={"testclient"}, allowed_hosts={"testserver"}, catalog_classification=Service())
    client = TestClient(app, headers={X_AUTHENTICATED_USER: "viewer"})
    read = client.get("/api/v1/catalog/classifications")
    assert read.status_code == 200 and read.json() == {"data": {}}
    rejected = client.post("/api/v1/catalog/classifications", headers={X_IDEMPOTENCY_KEY: "x"}, json={"updates": [], "change_reason": "x"})
    assert rejected.status_code == 403
    assert set(rejected.json()) == {"error"}
