"""库存分配的 Web/机器共用入口、请求边界与旧凭证不扩权。仅合成服务。"""
import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import InvalidArgumentError, Role
from commerce_ops.application.system.machine_identity import validate_scopes
from commerce_ops.application.system.machine_operations import MACHINE_OPERATIONS
from commerce_ops.web.api import InventoryApiServices
from commerce_ops.web.app import create_app
from commerce_ops.web.security import FixedUserAccessResolver
from commerce_ops.web.security.machine import MachineSecurityGate
from test_inventory_api import make_harness, SECRET, USERS
from test_machine_channel_api import _Identity, _scope


class Distribution:
    def __init__(self):
        self.calls = []

    def channels(self, ctx, product_key):
        self.calls.append(("channels", ctx.source, product_key))
        return {"product_key": product_key, "accounts": [], "skus": []}

    def preview(self, ctx, product_key, payload):
        self.calls.append(("preview", ctx.source, product_key, payload))
        return {"distribution_id": "dist-1", "status": "PREVIEW", "items": []}

    def confirm(self, ctx, product_key, distribution_id):
        self.calls.append(("confirm", ctx.source, product_key, distribution_id))
        return {"distribution_id": distribution_id, "status": "QUEUED"}

    def get(self, ctx, product_key, distribution_id):
        return {"distribution_id": distribution_id, "status": "UNKNOWN"}

    def reconcile(self, ctx, product_key, distribution_id):
        return {"distribution_id": distribution_id, "status": "QUEUED"}


@pytest.fixture
def api():
    source = make_harness()
    service = Distribution()
    bundle = InventoryApiServices(source.queries, source.commands, source.alloc_query,
                                  source.alloc_commands, source.media_query, source.clock, service)
    scopes = frozenset({"inventory.read", "inventory.allocate", "inventory.sync", "channel.read", "channel.sync"})
    app = create_app(resolve_user_role=FixedUserAccessResolver({**USERS, "dana": Role.ADMIN}), csrf_secret=SECRET,
                     trusted_proxy_hosts={"testclient"}, allowed_hosts={"testserver", "machine.internal"},
                     inventory_services=bundle, machine_identity=_Identity(Role.PUBLISHER, scopes))
    return app, service


def _headers(app):
    return {"X-Authenticated-User": "dana", "X-CSRF-Token": app.state.csrf.issue(actor="dana", host="testserver"),
            "Origin": "http://testserver", "Idempotency-Key": "synthetic-dist-1"}


def test_aliases_use_same_handlers_and_have_strict_schemas(api):
    app, _ = api
    routes = []
    for registered in app.routes:
        factory = getattr(registered, "effective_route_contexts", None)
        routes.extend(factory() if callable(factory) else (registered,))
    for name in ("channels", "distribution_preview", "distribution_get", "distribution_confirm", "distribution_reconcile"):
        ui = next(r for r in routes if getattr(r, "name", "") == "inventory:" + name)
        machine = next(r for r in routes if getattr(r, "name", "") == "machine.inventory." + name)
        assert ui.endpoint is machine.endpoint
    op = next(op for op in app.state.machine_operations if op.name == "inventory.distribution_preview")
    assert op.input_schema["additionalProperties"] is False
    assert op.input_schema["properties"]["rows"]["maxItems"] == 100


@pytest.mark.parametrize("quantity", [-1, True, "10", 1.5])
def test_invalid_quantity_never_reaches_service(api, quantity):
    app, service = api
    response = TestClient(app).post("/api/v1/products/demo/inventory/distributions/preview", headers=_headers(app),
        json={"reason": "人工分配", "rows": [{"internal_sku": "SKU-1", "targets": [{"channel_account_key": "account-1", "quantity": quantity}]}]})
    assert response.status_code in (400, 422)
    assert service.calls == []


def test_confirm_rejects_injected_payload(api):
    app, service = api
    response = TestClient(app).post("/api/v1/products/demo/inventory/distributions/dist-1/confirm",
                                   headers=_headers(app), json={"quantity": 999})
    assert response.status_code in (400, 422)
    assert not service.calls


def test_confirm_only_enqueues_and_read_keeps_unknown(api):
    app, service = api
    client = TestClient(app)
    response = client.post("/api/v1/products/demo/inventory/distributions/dist-1/confirm", headers=_headers(app), json={})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == "QUEUED"
    response = client.get("/api/v1/products/demo/inventory/distributions/dist-1", headers={"X-Authenticated-User": "dana"})
    assert response.json()["data"]["status"] == "UNKNOWN"
    assert [call[0] for call in service.calls] == ["confirm"]


def test_old_publisher_credentials_cannot_sync_and_editor_cannot_gain_scope():
    old_scopes = frozenset({"inventory.read", "inventory.allocate", "inventory.write", "channel.read", "channel.sync", "channel.publish"})
    gate = MachineSecurityGate(_Identity(Role.PUBLISHER, old_scopes), frozenset({"testclient"}))
    gate.register_operations(MACHINE_OPERATIONS)
    _, error = gate.inspect(_scope("POST", "/machine/v1/products/demo/inventory/distributions/dist-1/confirm", key="synthetic-key"))
    assert error.reason == "machine_scope_denied"
    with pytest.raises(InvalidArgumentError):
        validate_scopes({"inventory.sync"}, Role.EDITOR)
    assert validate_scopes({"inventory.sync"}, Role.PUBLISHER) == frozenset({"inventory.sync"})
    gate = MachineSecurityGate(_Identity(Role.PUBLISHER, old_scopes | {"inventory.sync"}), frozenset({"testclient"}))
    gate.register_operations(MACHINE_OPERATIONS)
    _, error = gate.inspect(_scope("POST", "/machine/v1/products/demo/inventory/distributions/dist-1/confirm", key="synthetic-key"))
    assert error is None


@pytest.mark.parametrize("machine", [False, True])
def test_fixed_bundle_preview_preserves_identity_in_both_entries(api, machine):
    app, service = api
    payload = {"target_kind": "fixed_bundle", "reason": "合成整套调量",
               "bundle_target": {"channel_account_key": "account-1", "listing_key": "listing-1",
                                 "member_key": "member-1", "quantity": 0}}
    if machine:
        scope = _scope("POST", "/machine/v1/products/demo/inventory/distributions/preview", key="bundle-preview-1")
        headers = {k.decode(): v.decode() for k, v in scope["headers"]}
        path = scope["path"]
    else:
        headers = _headers(app)
        path = "/api/v1/products/demo/inventory/distributions/preview"
    response = TestClient(app).post(path, headers=headers, json=payload)
    assert response.status_code == 200, response.text
    assert service.calls[-1][3] == payload
    operation = next(op for op in app.state.machine_operations if op.name == "inventory.distribution_preview")
    assert "bundle_target" in operation.input_schema["properties"]


@pytest.mark.parametrize("extra", [
    {"rows": [{"internal_sku": "SKU-1", "targets": [{"channel_account_key": "account-1", "quantity": 1}]}]},
    {"components": [{"internal_sku": "SKU-INJECTED", "quantity": 1}]},
    {"target_kind": "single_sku"},
])
def test_bundle_preview_rejects_mixed_or_client_supplied_composition(api, extra):
    app, service = api
    payload = {"target_kind": "fixed_bundle", "reason": "合成校验",
               "bundle_target": {"channel_account_key": "account-1", "listing_key": "listing-1",
                                 "member_key": "member-1", "quantity": 2}, **extra}
    response = TestClient(app).post("/api/v1/products/demo/inventory/distributions/preview",
                                   headers=_headers(app), json=payload)
    assert response.status_code in (400, 422)
    assert not service.calls
