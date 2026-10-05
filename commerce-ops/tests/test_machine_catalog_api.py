"""机器分类 API 与浏览器 Application 合同的合成集成测试。"""

from __future__ import annotations

from dataclasses import dataclass
from threading import RLock
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import ExecutionContext, Role, Source
from commerce_ops.application.product.catalog_classification import CatalogClassificationService
from commerce_ops.infrastructure.sqlite.catalog_classification import SQLiteCatalogClassificationStore
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.web.app import create_app
from commerce_ops.web.security.gate import X_AUTHENTICATED_USER, X_CSRF_TOKEN, X_IDEMPOTENCY_KEY
from commerce_ops.web.security.roles import FixedUserAccessResolver


MACHINE_TOKEN = "synthetic-machine-token-0123456789abcdef"
CSRF_SECRET = "machine-catalog-test-secret-0123456789abcdef"
MACHINE_HEADERS = {
    "Host": "machine.internal",
    "X-Commerce-Machine-Transport": "loopback-proxy-v1",
    "Authorization": f"Bearer {MACHINE_TOKEN}",
}


@dataclass(frozen=True)
class SyntheticSummary:
    product_key: str
    name: str
    product_type_key: str = "ai-unclassified"
    status: str = "active"
    revision_id: str = "synthetic-r1"
    revision_number: int = 1
    style_count: int = 1
    variant_count: int = 1
    active_variant_count: int = 1
    thumbnail_sha256: str | None = None

    def to_public(self) -> dict[str, object]:
        return self.__dict__.copy()


class SyntheticProducts:
    def __init__(self, count: int = 11) -> None:
        self.items = tuple(SyntheticSummary(f"synthetic-{index:03}", f"Synthetic product {index}") for index in range(count))

    def list_products(self, context: ExecutionContext) -> SimpleNamespace:
        return SimpleNamespace(items=self.items, to_public=lambda: {"items": [item.to_public() for item in self.items]})

    def get_product(self, product_key: object, context: ExecutionContext) -> object:
        return next(item for item in self.items if item.product_key == product_key)


class WriteGate:
    def __init__(self) -> None:
        self.allowed = True

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        if not self.allowed:
            from commerce_ops.application.contracts import PermissionDeniedError

            raise PermissionDeniedError("maintenance", details={"reason": "maintenance_read_only"})


class SyntheticMachineIdentity:
    def authenticate(self, token: str) -> object | None:
        if token != MACHINE_TOKEN:
            return None
        return SimpleNamespace(actor="machine:test", role=Role.EDITOR, scopes=frozenset({"catalog.read", "catalog.classify", "catalog.manage"}))


class ScopedMachineIdentity:
    def __init__(self, role: Role, scopes: frozenset[str]) -> None:
        self.identity = SimpleNamespace(actor="machine:test", role=role, scopes=scopes)

    def authenticate(self, token: str) -> object | None:
        return self.identity if token == MACHINE_TOKEN else None


@dataclass
class Harness:
    app: object
    client: TestClient
    gate: WriteGate
    products: SyntheticProducts


def make_harness(tmp_path, *, count: int = 11, identity: object | None = None, trusted: set[str] | None = None) -> Harness:
    tmp_path.mkdir(parents=True, exist_ok=True)
    database = SQLiteDatabase(tmp_path / "synthetic-catalog.sqlite3")
    database.migrate()
    products = SyntheticProducts(count)
    write_gate = WriteGate()
    classification = CatalogClassificationService(
        store=SQLiteCatalogClassificationStore(database),
        gate=write_gate,
        write_lock=RLock(),
        product_catalog=products,
    )
    app = create_app(
        resolve_user_role=FixedUserAccessResolver({"editor": Role.EDITOR}),
        csrf_secret=CSRF_SECRET,
        trusted_proxy_hosts=trusted or {"testclient"},
        allowed_hosts={"testserver", "machine.internal"},
        catalog_classification=classification,
        product_catalog=products,
        machine_identity=identity or SyntheticMachineIdentity(),
    )
    return Harness(app, TestClient(app), write_gate, products)


def machine_get(client: TestClient, path: str = "/machine/v1/catalog/classifications", **kwargs):
    headers = {**MACHINE_HEADERS, **kwargs.pop("headers", {})}
    return client.get(path, headers=headers, **kwargs)


def machine_post(client: TestClient, path: str, body: object, key: str = "synthetic-key-001", **headers):
    return client.post(path, headers={**MACHINE_HEADERS, X_IDEMPOTENCY_KEY: key, **headers}, json=body)


def browser_headers(app, *, write: bool = False) -> dict[str, str]:
    headers = {"Host": "testserver", X_AUTHENTICATED_USER: "editor"}
    if write:
        headers[X_CSRF_TOKEN] = app.state.csrf.issue(actor="editor", host="testserver")
    return headers


def test_machine_batch_browser_read_csrf_write_and_machine_reread(tmp_path) -> None:
    harness = make_harness(tmp_path)
    machine = harness.client
    updates = [
        {"product_key": item.product_key, "category_id": "floor-mats", "expected_version": 0}
        for item in harness.products.items
    ]

    response = machine_post(machine, "/machine/v1/catalog/classifications", {"updates": updates, "change_reason": "synthetic batch"})
    assert response.status_code == 200
    assert len(response.json()["data"]["items"]) == 11
    assert response.json()["data"]["items"][0]["category_path"] == ["home-textiles", "floor-mats"]

    browser_read = machine.get("/api/v1/catalog/classifications", headers=browser_headers(harness.app))
    assert browser_read.status_code == 200
    first = browser_read.json()["data"]["items"][0]
    assert first["classification_source"] == "manual" and first["classification_version"] == 1

    browser_write = machine.post(
        "/api/v1/catalog/classifications",
        headers={**browser_headers(harness.app, write=True), X_IDEMPOTENCY_KEY: "browser-classification-1"},
        json={"updates": [{"product_key": first["product_key"], "category_id": None, "expected_version": 1}], "change_reason": "browser review"},
    )
    assert browser_write.status_code == 200
    machine_read = machine_get(machine)
    assert machine_read.status_code == 200
    reread = next(item for item in machine_read.json()["data"]["items"] if item["product_key"] == first["product_key"])
    assert (reread["category_id"], reread["classification_version"], reread["needs_refinement"]) == (None, 2, True)


def test_machine_category_admin_editor_denial_and_capabilities(tmp_path) -> None:
    admin_identity = ScopedMachineIdentity(Role.ADMIN, frozenset({"catalog.read", "catalog.manage"}))
    admin = make_harness(tmp_path / "admin", identity=admin_identity)
    capabilities = machine_get(admin.client, "/machine/v1/capabilities")
    assert capabilities.status_code == 200
    assert {operation["scope"] for operation in capabilities.json()["data"]["operations"]} >= {"catalog.read", "catalog.manage"}
    created = machine_post(admin.client, "/machine/v1/catalog/categories", {
        "category_id": "synthetic-category", "parent_id": "home-textiles", "label": "合成类目",
        "sort_order": 99, "expected_taxonomy_version": 1,
    })
    assert created.status_code == 200
    assert created.json()["data"]["taxonomy_version"] == 2
    assert any(item["category_id"] == "synthetic-category" for item in created.json()["data"]["categories"])

    editor_identity = ScopedMachineIdentity(Role.EDITOR, frozenset({"catalog.read", "catalog.manage"}))
    editor = make_harness(tmp_path / "editor", identity=editor_identity)
    denied = machine_post(editor.client, "/machine/v1/catalog/categories", {
        "category_id": "synthetic-category", "parent_id": None, "label": "合成类目",
        "sort_order": 1, "expected_taxonomy_version": 1,
    })
    assert denied.status_code == 403
    assert denied.json()["error"]["details"]["reason"] == "machine_scope_denied"


def test_machine_product_catalog_alias_reuses_mounted_browser_handler_and_discovery(tmp_path) -> None:
    identity = ScopedMachineIdentity(
        Role.EDITOR, frozenset({"catalog.read", "channel.read"}),
    )
    harness = make_harness(tmp_path, identity=identity)
    effective_routes = []
    for registered in harness.app.routes:
        route_contexts = getattr(registered, "effective_route_contexts", None)
        if callable(route_contexts):
            effective_routes.extend(route_contexts())
        else:
            effective_routes.append(registered)
    browser_route = next(route for route in effective_routes if getattr(route, "name", None) == "catalog_list")
    machine_route = next(route for route in harness.app.routes if getattr(route, "name", None) == "machine.products.catalog")
    assert machine_route.endpoint is browser_route.endpoint
    assert machine_route.path == "/machine/v1/products/catalog"

    response = machine_get(harness.client, "/machine/v1/products/catalog")
    assert response.status_code == 200
    assert len(response.json()["data"]["items"]) == 11
    discovered = machine_get(harness.client, "/machine/v1/capabilities")
    assert discovered.status_code == 200
    operation = next(item for item in discovered.json()["data"]["operations"] if item.get("name") == "products.catalog")
    assert operation["source_route_name"] == "catalog_list"
    assert operation["scope"] == "channel.read"


def test_existing_catalog_credential_does_not_gain_product_or_channel_scopes(tmp_path) -> None:
    harness = make_harness(tmp_path)
    product_alias = machine_get(harness.client, "/machine/v1/products/catalog")
    assert product_alias.status_code == 403
    assert product_alias.json()["error"]["details"]["reason"] == "machine_scope_denied"
    discovery = machine_get(harness.client, "/machine/v1/capabilities")
    names = {item.get("name") for item in discovery.json()["data"]["operations"]}
    assert "products.catalog" not in names


@pytest.mark.parametrize(
    ("headers", "status", "reason"),
    [
        ({"Authorization": "Bearer too-short"}, 401, "machine_credential_invalid"),
        ({"X-Commerce-Machine-Transport": "wrong"}, 401, "machine_transport_required"),
        ({"Host": "testserver"}, 401, "machine_transport_required"),
        ({"Origin": "https://machine.internal"}, 403, "machine_ambient_identity_forbidden"),
        ({"Cookie": "session=synthetic"}, 403, "machine_ambient_identity_forbidden"),
        ({X_AUTHENTICATED_USER: "editor"}, 403, "machine_ambient_identity_forbidden"),
    ],
)
def test_machine_transport_rejects_ambient_or_invalid_identity(tmp_path, headers, status, reason) -> None:
    harness = make_harness(tmp_path)
    response = machine_get(harness.client, headers=headers)
    assert response.status_code == status
    assert response.json()["error"]["details"]["reason"] == reason


def test_machine_duplicate_auth_unknown_path_scope_and_missing_idempotency(tmp_path) -> None:
    harness = make_harness(tmp_path)
    duplicate_auth = harness.client.get(
        "/machine/v1/catalog/classifications",
        headers=[*MACHINE_HEADERS.items(), ("Authorization", f"Bearer {MACHINE_TOKEN}")],
    )
    assert duplicate_auth.status_code == 401

    unknown = machine_get(harness.client, "/machine/v1/catalog/not-allowed")
    assert unknown.status_code == 403
    assert unknown.json()["error"]["details"]["reason"] == "machine_operation_not_allowed"

    viewer = make_harness(tmp_path / "viewer", identity=ScopedMachineIdentity(Role.VIEWER, frozenset({"catalog.read"})))
    denied = machine_post(viewer.client, "/machine/v1/catalog/classifications", {"updates": [], "change_reason": "x"})
    assert denied.status_code == 403
    assert denied.json()["error"]["details"]["reason"] == "machine_scope_denied"

    missing_key = harness.client.post(
        "/machine/v1/catalog/classifications", headers=MACHINE_HEADERS,
        json={"updates": [], "change_reason": "x"},
    )
    assert missing_key.status_code == 400
    assert missing_key.json()["error"]["details"]["reason"] == "invalid_idempotency_key"


def test_machine_route_keeps_browser_csrf_gate_and_rejects_untrusted_peer(tmp_path) -> None:
    harness = make_harness(tmp_path)
    no_csrf = harness.client.post(
        "/api/v1/catalog/classifications",
        headers={"Host": "testserver", X_AUTHENTICATED_USER: "editor", X_IDEMPOTENCY_KEY: "no-csrf"},
        json={"updates": [], "change_reason": "x"},
    )
    assert no_csrf.status_code == 403
    assert no_csrf.json()["error"]["details"]["reason"] == "csrf_missing"

    untrusted_app = make_harness(tmp_path / "untrusted").app
    client = TestClient(untrusted_app, client=("198.51.100.20", 4312))
    denied = machine_get(client)
    assert denied.status_code == 401
    assert denied.json()["error"]["details"]["reason"] == "untrusted_source"


def test_machine_cas_batch_idempotency_and_maintenance_gate(tmp_path) -> None:
    harness = make_harness(tmp_path)
    updates = [{"product_key": "synthetic-000", "category_id": "floor-mats", "expected_version": 0}]
    body = {"updates": updates, "change_reason": "synthetic idempotency"}
    first = machine_post(harness.client, "/machine/v1/catalog/classifications", body, "same-request-001")
    assert first.status_code == 200 and first.json()["data"]["replayed"] is False
    replay = machine_post(harness.client, "/machine/v1/catalog/classifications", body, "same-request-001")
    assert replay.status_code == 200 and replay.json()["data"] == {**first.json()["data"], "replayed": True}
    mismatch = machine_post(harness.client, "/machine/v1/catalog/classifications", {**body, "change_reason": "changed"}, "same-request-001")
    assert mismatch.status_code == 409
    assert mismatch.json()["error"]["details"]["reason"] == "fingerprint_conflict"

    batch = [
        {"product_key": "synthetic-000", "category_id": "home-textiles", "expected_version": 1},
        {"product_key": "synthetic-001", "category_id": "floor-mats", "expected_version": 7},
    ]
    conflict = machine_post(harness.client, "/machine/v1/catalog/classifications", {"updates": batch, "change_reason": "CAS rollback"}, "cas-batch-001")
    assert conflict.status_code == 409
    after = machine_get(harness.client).json()["data"]["items"]
    first_item = next(item for item in after if item["product_key"] == "synthetic-000")
    second_item = next(item for item in after if item["product_key"] == "synthetic-001")
    assert (first_item["category_id"], first_item["classification_version"]) == ("floor-mats", 1)
    assert (second_item["category_id"], second_item["classification_version"]) == (None, 0)

    harness.gate.allowed = False
    gated = machine_post(harness.client, "/machine/v1/catalog/classifications", {"updates": [{"product_key": "synthetic-002", "category_id": None, "expected_version": 0}], "change_reason": "gated"}, "gate-key-001")
    assert gated.status_code == 403
    assert gated.json()["error"]["details"]["reason"] == "maintenance_read_only"


def test_machine_batch_limit_and_category_tree_rules(tmp_path) -> None:
    oversized = make_harness(tmp_path / "oversized", count=101)
    updates = [{"product_key": item.product_key, "category_id": None, "expected_version": 0} for item in oversized.products.items]
    response = machine_post(oversized.client, "/machine/v1/catalog/classifications", {"updates": updates, "change_reason": "too many"}, "oversized-key-001")
    assert response.status_code == 400
    assert response.json()["error"]["details"]["reason"] == "invalid_length"

    harness = make_harness(tmp_path / "tree", identity=ScopedMachineIdentity(Role.ADMIN, frozenset({"catalog.read", "catalog.manage"})))
    invalid_candidates = [
        {"category_id": "bad_ID", "parent_id": None, "label": "非法ID", "sort_order": 90},
        {"category_id": "duplicate-label", "parent_id": "home-textiles", "label": "地垫", "sort_order": 90},
        {"category_id": "home-textiles", "parent_id": "floor-mats", "label": "循环根", "sort_order": 90},
        {"category_id": "too-deep", "parent_id": "boys-underpants", "label": "第四级", "sort_order": 90},
        {"category_id": "long-label", "parent_id": None, "label": "x" * 121, "sort_order": 90},
    ]
    for index, category in enumerate(invalid_candidates):
        body = {**category, "expected_taxonomy_version": 1}
        rejected = machine_post(harness.client, "/machine/v1/catalog/categories", body, f"tree-invalid-{index:03}")
        assert rejected.status_code == 400, (index, category, rejected.json())
        assert rejected.json()["error"]["details"]["reason"] in {"invalid_taxonomy", "invalid"}


def test_machine_products_search_category_filter_and_pagination(tmp_path) -> None:
    harness = make_harness(tmp_path)
    updates = [
        {"product_key": "synthetic-000", "category_id": "floor-mats", "expected_version": 0},
        {"product_key": "synthetic-001", "category_id": None, "expected_version": 0},
    ]
    assert machine_post(harness.client, "/machine/v1/catalog/classifications", {"updates": updates, "change_reason": "filter fixture"}).status_code == 200
    response = machine_get(harness.client, "/machine/v1/products?q=synthetic&limit=1&offset=0")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["total"] == 11 and len(data["items"]) == 1 and data["next_offset"] == 1
    unclassified = machine_get(harness.client, "/machine/v1/products?category_id=__unclassified__")
    assert unclassified.status_code == 200
    unclassified_items = unclassified.json()["data"]["items"]
    assert len(unclassified_items) == 10
    assert {item["product_key"] for item in unclassified_items} == {f"synthetic-{index:03}" for index in range(1, 11)}
