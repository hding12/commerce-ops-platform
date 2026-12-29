from __future__ import annotations

from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Role
from commerce_ops.application.contracts.errors import PermissionDeniedError
from commerce_ops.application.system.machine_identity import MACHINE_SCOPES, validate_scopes
from commerce_ops.application.system.machine_operations import MACHINE_OPERATIONS, get_machine_operation
from commerce_ops.web.security.machine import MACHINE_HOST, TRANSPORT_HEADER, TRANSPORT_VALUE

MACHINE_TOKEN = "synthetic-machine-token-0123456789abcdef"
MACHINE_HEADERS = {
    "Host": MACHINE_HOST,
    TRANSPORT_HEADER: TRANSPORT_VALUE,
    "Authorization": f"Bearer {MACHINE_TOKEN}",
}


class _Identity:
    def __init__(self, role: Role, scopes: frozenset[str]) -> None:
        self.role = role
        self.scopes = scopes

    def authenticate(self, token: str):
        return SimpleNamespace(actor="machine:sizes-test", role=self.role, scopes=self.scopes)


def test_structure_size_scope_allowlist_role_grants_and_legacy_credentials():
    assert {"product.structure.read", "product.sizes.write"} <= MACHINE_SCOPES
    assert validate_scopes({"product.structure.read"}, Role.VIEWER) == {"product.structure.read"}
    assert validate_scopes({"product.structure.read", "product.sizes.write"}, Role.EDITOR) == {
        "product.structure.read", "product.sizes.write",
    }
    assert validate_scopes({"product.sizes.write"}, Role.PUBLISHER) == {"product.sizes.write"}
    assert validate_scopes({"product.structure.read", "product.sizes.write"}, Role.ADMIN) == {
        "product.structure.read", "product.sizes.write",
    }
    for role, scopes in (
        (Role.VIEWER, {"product.sizes.write"}),
        (Role.EDITOR, {"product.structure.read", "product.sizes.write", "size_grid.publish"}),
    ):
        with pytest.raises(Exception):
            validate_scopes(scopes, role)

    legacy = _Identity(Role.PUBLISHER, frozenset({"channel.publish", "inventory.write"}))
    from commerce_ops.web.security.machine import MachineSecurityGate

    gate = MachineSecurityGate(legacy, frozenset({"testclient"}))
    gate.register_operations(MACHINE_OPERATIONS)
    scope = {
        "type": "http", "method": "POST",
        "path": "/machine/v1/products/p/structure/configure-sizes",
        "raw_path": b"/machine/v1/products/p/structure/configure-sizes",
        "headers": [(b"host", MACHINE_HOST.encode()),
                    (TRANSPORT_HEADER.encode(), TRANSPORT_VALUE.encode()),
                    (b"authorization", f"Bearer {MACHINE_TOKEN}".encode()),
                    (b"idempotency-key", b"legacy-key")],
        "client": ("testclient", 1), "state": {},
    }
    denied, error = gate.inspect(scope, body={})
    assert denied is None and error is not None and error.reason == "machine_scope_denied"

    sizes_only = _Identity(Role.EDITOR, frozenset({"product.sizes.write"}))
    gate = MachineSecurityGate(sizes_only, frozenset({"testclient"}))
    gate.register_operations(MACHINE_OPERATIONS)
    inventory_scope = {
        **scope,
        "path": "/machine/v1/products/p/inventory/actions",
        "raw_path": b"/machine/v1/products/p/inventory/actions",
    }
    denied, error = gate.inspect(inventory_scope, body={"action": "record_cost"})
    assert denied is None and error is not None and error.reason == "machine_scope_denied"


def test_registry_exposes_structure_create_and_size_configuration_with_separate_scopes():
    options = get_machine_operation("GET", "/machine/v1/products/{product_key}/structure/options")
    configure = get_machine_operation("POST", "/machine/v1/products/{product_key}/structure/configure-sizes")
    assert options is not None and options.name == "products.structure_options"
    assert options.source_route_name == "product-structure:options"
    assert options.required_scopes == frozenset({"product.structure.read"})
    assert configure is not None and configure.name == "products.configure_sizes"
    assert configure.source_route_name == "product-structure:configure_sizes"
    assert configure.required_scopes == frozenset({"product.sizes.write"})
    create = get_machine_operation("POST", "/machine/v1/products/{product_key}/structure")
    assert create is not None and create.name == "products.structure_create"
    assert create.required_scopes == frozenset({"product.structure.write"})
    for method, path in (
        ("POST", "/machine/v1/products/p/structure"),
        ("POST", "/machine/v1/products/p/structure/size-variants"),
        ("POST", "/machine/v1/products/p/structure/archive-variant"),
    ):
        if path.endswith("/structure"):
            assert get_machine_operation(method, path).name == "products.structure_create"
        else:
            assert get_machine_operation(method, path) is None


def _synthetic_machine_app(tmp_path, monkeypatch, identity: _Identity):
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    tests_dir = Path(__file__).parent
    sys.path.insert(0, str(tests_dir))
    try:
        import test_channel_api as channel_tests
        import test_product_size_variants as size_tests
    finally:
        sys.path.remove(str(tests_dir))
    runtime, _, service = size_tests._fixture(tmp_path, monkeypatch, with_app=True)
    app = _machine_app(service, identity, channel_tests)
    return runtime, service, app, size_tests


def _machine_app(service, identity: _Identity, channel_tests):
    from commerce_ops.web import FixedUserAccessResolver, create_app

    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(channel_tests.USERS)),
        csrf_secret=channel_tests.SECRET,
        trusted_proxy_hosts={"testclient"}, allowed_hosts={"testserver", MACHINE_HOST},
        product_structure=service, machine_identity=identity,
    )
    return app


def test_real_machine_configure_sizes_replays_once_and_browser_reads_options(tmp_path, monkeypatch):
    identity = _Identity(Role.EDITOR, frozenset({"product.structure.read", "product.sizes.write"}))
    runtime, service, app, size_tests = _synthetic_machine_app(tmp_path, monkeypatch, identity)
    product_key = "calzas-rojas"
    product_url = f"/api/v1/products/{product_key}/structure/options"
    machine_url = f"/machine/v1/products/{product_key}/structure/options"
    write_url = f"/machine/v1/products/{product_key}/structure/configure-sizes"
    initial = service.options(product_key, size_tests._context("test-read"))
    body = size_tests._api_body(initial["revision_id"], size="3xl")

    class MaintenanceGate:
        enabled = True

        def require_write_allowed(self, context, operation):
            if self.enabled:
                raise PermissionDeniedError(
                    "synthetic maintenance lock", details={"reason": "maintenance_read_only"},
                )

    maintenance_gate = MaintenanceGate()
    service._gate = maintenance_gate

    with TestClient(app) as client:
        capabilities = client.get("/machine/v1/capabilities", headers=MACHINE_HEADERS)
        assert capabilities.status_code == 200
        operations = {
            item["name"]: item for item in capabilities.json()["data"]["operations"]
            if isinstance(item, dict) and "name" in item
        }
        assert operations["products.configure_sizes"]["input_schema"]["additionalProperties"] is False
        schema = operations["products.configure_sizes"]["input_schema"]
        assert set(schema["required"]) >= {
            "expected_revision_id", "source_variant_ids", "sizes", "hero_version_id",
        }
        assert set(schema["properties"]) == {
            "expected_revision_id", "source_variant_ids", "sizes", "hero_version_id",
            "source_colors", "retire_variant_ids",
        }
        mounted = {operation.name: operation for operation in app.state.machine_operations}
        assert {name for name in mounted if name.startswith("products.")} == {
            "products.structure_options", "products.configure_sizes", "products.structure_create", "products.facts",
        }
        route_contexts = []
        for registered in app.routes:
            contexts_factory = getattr(registered, "effective_route_contexts", None)
            if callable(contexts_factory):
                route_contexts.extend(contexts_factory())
            elif hasattr(registered, "endpoint"):
                route_contexts.append(registered)
        route_by_name = {route.name: route for route in route_contexts if getattr(route, "name", None)}
        structure_create = mounted["products.structure_create"]
        assert structure_create.input_schema["additionalProperties"] is False
        assert set(structure_create.input_schema["required"]) == {"expected_revision_id", "kind"}
        assert route_by_name["machine.products.structure_create"].endpoint is route_by_name[
            "product-structure:create"
        ].endpoint
        assert route_by_name["machine.products.configure_sizes"].endpoint is route_by_name[
            "product-structure:configure_sizes"
        ].endpoint
        assert route_by_name["machine.products.structure_options"].endpoint is route_by_name[
            "product-structure:options"
        ].endpoint

        no_key = client.post(write_url, headers=MACHINE_HEADERS, json=body)
        assert no_key.status_code == 400
        assert no_key.json()["error"]["details"]["reason"] == "invalid_idempotency_key"
        maintenance = client.post(
            write_url, headers={**MACHINE_HEADERS, "Idempotency-Key": "sizes-maintenance"}, json=body,
        )
        assert maintenance.status_code == 403
        assert maintenance.json()["error"]["details"]["reason"] == "maintenance_read_only"
        maintenance_gate.enabled = False
        first = client.post(write_url, headers={**MACHINE_HEADERS, "Idempotency-Key": "sizes-machine-1"}, json=body)
        assert first.status_code == 200, first.text
        replay = client.post(write_url, headers={**MACHINE_HEADERS, "Idempotency-Key": "sizes-machine-1"}, json=body)
        assert replay.status_code == 200, replay.text
        assert replay.json()["data"]["revision_id"] == first.json()["data"]["revision_id"]
        assert replay.json()["data"]["assignments"] == first.json()["data"]["assignments"]
        assert replay.json()["data"]["replayed"] is True
        assert len(service._sku.get_product_allocation(product_key).assignments) == 4
        changed_body = client.post(
            write_url, headers={**MACHINE_HEADERS, "Idempotency-Key": "sizes-machine-1"},
            json={**body, "sizes": ["4xl"]},
        )
        assert changed_body.status_code == 409

        machine_read = client.get(machine_url, headers=MACHINE_HEADERS)
        browser_read = client.get(product_url, headers={
            "X-Authenticated-User": "bob", "Origin": "http://testserver",
            "X-CSRF-Token": app.state.csrf.issue(actor="bob", host="testserver"),
        })
        assert machine_read.status_code == browser_read.status_code == 200
        assert machine_read.json() == browser_read.json()
        assert first.json()["data"]["revision_id"] == browser_read.json()["data"]["revision_id"]

        stale = client.post(
            write_url, headers={**MACHINE_HEADERS, "Idempotency-Key": "sizes-machine-stale"},
            json={**body, "expected_revision_id": initial["revision_id"]},
        )
        assert stale.status_code == 409


def test_machine_size_scope_does_not_authorize_other_structure_or_inventory_routes(tmp_path, monkeypatch):
    identity = _Identity(Role.EDITOR, frozenset({"product.sizes.write"}))
    _, _, app, _ = _synthetic_machine_app(tmp_path, monkeypatch, identity)
    with TestClient(app) as client:
        forbidden = (
            "/machine/v1/products/calzas-rojas/structure",
            "/machine/v1/products/calzas-rojas/structure/archive-variant",
            "/machine/v1/products/calzas-rojas/structure/size-variants",
            "/machine/v1/products/calzas-rojas/inventory/actions",
        )
        for path in forbidden:
            response = client.post(path, headers={**MACHINE_HEADERS, "Idempotency-Key": "not-allowed-1"}, json={})
            assert response.status_code == 403
            assert response.json()["error"]["details"]["reason"] == (
                "machine_scope_denied" if path.endswith("/structure") else "machine_operation_not_allowed"
            )

        options = client.get(
            "/machine/v1/products/calzas-rojas/structure/options", headers=MACHINE_HEADERS,
        )
        assert options.status_code == 403
        assert options.json()["error"]["details"]["reason"] == "machine_scope_denied"


def test_machine_configure_sizes_cannot_retire_inventory_occupied_variants(tmp_path, monkeypatch):
    tests_dir = Path(__file__).parent
    sys.path.insert(0, str(tests_dir))
    try:
        import test_channel_api as channel_tests
        import test_inventory_allocation_sqlite as inventory_tests
        import test_size_matrix_acceptance as matrix_tests
    finally:
        sys.path.remove(str(tests_dir))
    identity = _Identity(Role.EDITOR, frozenset({"product.sizes.write"}))
    runtime, service, variants = matrix_tests.one_size_fixture(tmp_path, monkeypatch)
    product_key = "one-size-shirt"
    allocation = service._sku.get_product_allocation(product_key)
    assert allocation is not None
    old_ids = tuple(item.variant_id for item in allocation.assignments)
    old_sku = allocation.assignments[0].internal_sku
    inventory_tests._set_on_hand(runtime.inventory_ledger, old_sku, 1, "machine-retire-stock")
    product = runtime.revision_metadata_repository.latest(product_key)
    body = {
        "expected_revision_id": product.revision_id,
        "source_variant_ids": [variant.variant_id for variant in variants],
        "sizes": ["M"], "hero_version_id": "hero-source",
        "retire_variant_ids": list(old_ids),
    }
    app = _machine_app(service, identity, channel_tests)
    with TestClient(app) as client:
        response = client.post(
            f"/machine/v1/products/{product_key}/structure/configure-sizes",
            headers={**MACHINE_HEADERS, "Idempotency-Key": "machine-retire-inventory"}, json=body,
        )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["details"]["reason"] == "inventory_not_zero"
    assert runtime.revision_metadata_repository.latest(product_key).revision_id == product.revision_id
