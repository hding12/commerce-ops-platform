from __future__ import annotations

from types import SimpleNamespace
from pathlib import Path
import sys

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Capability, Role
from commerce_ops.application.system.machine_identity import validate_scopes
from commerce_ops.application.system.machine_operations import (
    MACHINE_OPERATIONS,
    get_machine_operation,
)
from commerce_ops.web.security.machine import MACHINE_HOST, TRANSPORT_HEADER, TRANSPORT_VALUE, MachineSecurityGate

MACHINE_TOKEN = "synthetic-machine-token-0123456789abcdef"


def _scope(method: str, path: str, *, key: str | None = None) -> dict:
    headers = [
        (b"host", MACHINE_HOST.encode()),
        (TRANSPORT_HEADER.encode(), TRANSPORT_VALUE.encode()),
        (b"authorization", b"Bearer synthetic-machine-token-0123456789abcdef"),
    ]
    if key is not None:
        headers.append((b"idempotency-key", key.encode()))
    return {"type": "http", "method": method, "path": path, "raw_path": path.encode(),
            "headers": headers, "client": ("testclient", 10), "state": {}}


class _Identity:
    def __init__(self, role: Role, scopes: frozenset[str]) -> None:
        self.identity = SimpleNamespace(actor="machine:test", role=role, scopes=scopes)

    def authenticate(self, token: str):
        return self.identity


def test_role_scope_grants_keep_legacy_and_apply_machine_scope_caps() -> None:
    assert validate_scopes({"catalog.read"}, Role.VIEWER) == frozenset({"catalog.read"})
    assert "channel.sync" in validate_scopes({"channel.read", "channel.sync"}, Role.VIEWER)
    with pytest.raises(Exception):
        validate_scopes({"channel.publish"}, Role.EDITOR)
    assert validate_scopes({"channel.publish"}, Role.PUBLISHER) == frozenset({"channel.publish"})


def test_registry_has_exact_alias_routes_and_gates_inventory_cost_write() -> None:
    operation = get_machine_operation("POST", "/machine/v1/channel/plans/{plan_id}/media/actions")
    assert operation.name == "channel.media_actions"
    assert operation.source_route_name == "channel:media_actions"
    assert operation.required_scopes == frozenset({"channel.publish"})
    assert operation.path_params == ("plan_id",)
    assert get_machine_operation("POST", "/machine/v1/products/{product_key}/inventory/actions").name == "inventory.actions"
    inventory = get_machine_operation("POST", "/machine/v1/products/{product_key}/inventory/actions")
    assert inventory.scope_for_body({"action": "record_cost"}) == (
        frozenset({"inventory.write", "inventory.cost.write"}),
        frozenset({Capability.PRODUCT_WRITE, Capability.PRICING_WRITE}),
    )
    assert inventory.scope_for_body({"action": "unknown"}) is None
    assert get_machine_operation("GET", "/machine/v1/products/catalog").source_route_name == "catalog_list"
    assert get_machine_operation("GET", "/machine/v1/channel/categories/search").allowed_query_fields == (
        "channel_account_key", "q",
    )
    assert get_machine_operation("GET", "/machine/v1/channel/categories/{category_id}/size-grids").allowed_query_fields == (
        "channel_account_key", "gender", "grid_id",
    )


def test_gate_requires_scope_role_method_and_idempotency_for_all_writes() -> None:
    viewer = MachineSecurityGate(_Identity(Role.VIEWER, frozenset({"channel.sync"})), frozenset({"testclient"}))
    viewer.register_operations(MACHINE_OPERATIONS)
    ok, error = viewer.inspect(_scope("GET", "/machine/v1/channel/overview"))
    assert error is None and ok is not None
    denied, error = viewer.inspect(_scope("POST", "/machine/v1/channel/prices", key="write-key-1"))
    assert denied is None and error is not None and error.reason == "machine_scope_denied"

    publisher = MachineSecurityGate(_Identity(Role.PUBLISHER, frozenset({"channel.publish", "channel.draft"})), frozenset({"testclient"}))
    publisher.register_operations(MACHINE_OPERATIONS)
    denied, error = publisher.inspect(_scope("PATCH", "/machine/v1/channel/plans/draft-1"))
    assert denied is None and error is not None and error.reason == "invalid_idempotency_key"
    allowed, error = publisher.inspect(_scope("PATCH", "/machine/v1/channel/plans/draft-1", key="write-key-1"))
    assert error is None and allowed is not None


def test_channel_stock_operations_require_read_scope_in_addition_to_write_scope() -> None:
    preview = get_machine_operation("POST", "/machine/v1/channel/inventory/accounts/{account_key}/preview")
    confirm = get_machine_operation("POST", "/machine/v1/channel/inventory/accounts/{account_key}/plans/{plan_id}/confirm")
    reconcile = get_machine_operation("POST", "/machine/v1/channel/inventory/accounts/{account_key}/plans/{plan_id}/reconcile")
    assert preview.required_scopes == frozenset({"channel.stock.read", "channel.stock.draft"})
    assert confirm.required_scopes == frozenset({"channel.stock.read", "channel.stock.execute"})
    assert reconcile.required_scopes == frozenset({"channel.stock.read", "channel.stock.execute"})
    editor_without_read = MachineSecurityGate(_Identity(Role.EDITOR, frozenset({"channel.stock.draft"})), frozenset({"testclient"}))
    editor_without_read.register_operations(MACHINE_OPERATIONS)
    denied, error = editor_without_read.inspect(_scope("POST", "/machine/v1/channel/inventory/accounts/a/preview", key="preview-key"))
    assert denied is None and error is not None and error.reason == "machine_scope_denied"


@pytest.mark.parametrize("path", [
    "/machine/v1/channel/plans/a%2Fb",
    "/machine/v1/channel/plans/a/b",
    "/machine/v1/channel/unknown",
])
def test_gate_rejects_unregistered_or_ambiguous_paths(path: str) -> None:
    identity = _Identity(Role.ADMIN, frozenset({"channel.publish", "channel.read"}))
    gate = MachineSecurityGate(identity, frozenset({"testclient"}))
    gate.register_operations(MACHINE_OPERATIONS)
    _, error = gate.inspect(_scope("GET", path))
    assert error is not None
    assert error.reason in {"machine_operation_not_allowed", "machine_path_invalid"}


def test_body_action_scope_resolves_mixed_submission_and_plan_routes() -> None:
    operation = get_machine_operation("POST", "/machine/v1/channel/submissions/{submission_id}/actions")
    assert operation.scope_for_body({"action": "reconcile"}) == (
        frozenset({"channel.sync"}), frozenset({Capability.CHANNEL_SYNC}),
    )
    assert operation.scope_for_body({"action": "resubmit"}) == (
        frozenset({"channel.sync", "channel.publish"}),
        frozenset({Capability.CHANNEL_SYNC, Capability.CHANNEL_PUBLISH}),
    )
    create = get_machine_operation("POST", "/machine/v1/channel/plans")
    assert create.scope_for_body({"product_key": "x"}) == (
        frozenset({"channel.draft"}), frozenset({Capability.PRODUCT_WRITE}),
    )
    assert create.scope_for_body({"clone_of_plan_id": "p1"}) == (
        frozenset({"channel.draft", "channel.publish"}),
        frozenset({Capability.PRODUCT_WRITE, Capability.CHANNEL_PUBLISH}),
    )


def test_gate_applies_action_scopes_and_gates_cost_write() -> None:
    viewer = MachineSecurityGate(_Identity(Role.VIEWER, frozenset({"channel.sync"})), frozenset({"testclient"}))
    viewer.register_operations(MACHINE_OPERATIONS)
    allowed, error = viewer.inspect(
        _scope("POST", "/machine/v1/channel/submissions/sub-1/actions", key="action-key-1"),
        body={"action": "reconcile"},
    )
    assert error is None and allowed is not None
    denied, error = viewer.inspect(
        _scope("POST", "/machine/v1/channel/submissions/sub-1/actions", key="action-key-2"),
        body={"action": "resubmit"},
    )
    assert denied is None and error is not None and error.reason == "machine_scope_denied"

    editor = MachineSecurityGate(_Identity(Role.EDITOR, frozenset({"inventory.write"})), frozenset({"testclient"}))
    editor.register_operations(MACHINE_OPERATIONS)
    denied, error = editor.inspect(
        _scope("POST", "/machine/v1/products/p1/inventory/actions", key="inventory-key"),
        body={"action": "record_cost"},
    )
    assert denied is None and error is not None and error.reason == "machine_scope_denied"


def test_gate_accepts_only_registered_query_fields() -> None:
    gate = MachineSecurityGate(
        _Identity(Role.VIEWER, frozenset({"channel.sync"})), frozenset({"testclient"}),
    )
    gate.register_operations(MACHINE_OPERATIONS)
    valid = _scope("GET", "/machine/v1/channel/categories/search")
    valid["query_string"] = b"q=chair&channel_account_key=store-1"
    allowed, error = gate.inspect(valid)
    assert error is None and allowed is not None
    invalid = _scope("GET", "/machine/v1/channel/categories/search")
    invalid["query_string"] = b"q=chair&debug=true"
    denied, error = gate.inspect(invalid)
    assert denied is None and error is not None and error.reason == "machine_query_invalid"


def test_channel_routes_mount_only_exact_shared_handlers_and_scope_filtered_schemas(tmp_path) -> None:
    # Reuse the existing fully synthetic channel harness; no platform API or production data.
    tests_dir = Path(__file__).parent
    sys.path.insert(0, str(tests_dir))
    try:
        import test_channel_api as channel_tests
    finally:
        sys.path.remove(str(tests_dir))
    from commerce_ops.web.api import ChannelApiServices
    from commerce_ops.web.api import InventoryApiServices
    from commerce_ops.web.app import create_app
    from commerce_ops.web.security.roles import FixedUserAccessResolver

    source = channel_tests._Harness(channel_tests.make_store())
    def unused_size_grid_operation(*args, **kwargs):
        raise AssertionError("route-discovery fixture must not execute a size-grid operation")

    size_grids = SimpleNamespace(**{name: unused_size_grid_operation for name in (
        "schema", "discover", "get_grid", "create_draft", "get_draft", "patch_draft", "preview",
        "publish", "get_operation", "reconcile", "managed", "import_managed", "set_enabled",
        "rename", "rename_managed",
    )})
    services = ChannelApiServices(
        query=source.queries, commands=source.commands, account_checks=source.checks,
        live_queries=source.live, catalog=source.catalog, plan_checks=source.plan_checks,
        payload_composer=source.composer, ai=source.ai,
        media_preparation=source.media, clock=source.clock, size_grid_management=size_grids,
    )
    inventory_stub = SimpleNamespace(**{name: (lambda *args, **kwargs: ()) for name in (
        "get_product_inventory", "get_sku_movements", "receive", "issue", "stocktake",
        "record_cost", "get_product_availability", "get_sku_availability",
        "create_reallocation", "query",
    )})
    stock_stub = SimpleNamespace(**{name: (lambda *args, **kwargs: {}) for name in (
        "read", "preview", "confirm", "get", "list", "reconcile",
    )})
    stock_catalog_stub = SimpleNamespace(
        accounts=lambda *args, **kwargs: {"accounts": []},
        catalog=lambda *args, **kwargs: {"listings": []},
    )

    class Identity:
        role = Role.EDITOR
        scopes = frozenset({
            "channel.read", "channel.sync", "channel.ai", "channel.draft", "channel.price",
        })

        def authenticate(self, token: str):
            return SimpleNamespace(actor="machine:synthetic", role=self.role, scopes=self.scopes)

    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(channel_tests.USERS)),
        csrf_secret=channel_tests.SECRET,
        trusted_proxy_hosts={"testclient"}, allowed_hosts={"machine.internal"},
        channel_services=services, machine_identity=Identity(),
        inventory_services=InventoryApiServices(
            inventory_query=inventory_stub, inventory_commands=inventory_stub,
            allocation_query=inventory_stub, allocation_commands=inventory_stub,
            product_workspace_query=inventory_stub,
            channel_stock_catalog=stock_catalog_stub, channel_stock=stock_stub,
        ),
        published_content_service=SimpleNamespace(**{name: (lambda *args, **kwargs: {}) for name in (
            "accounts", "read", "preview", "confirm", "get", "list", "reconcile",
        )}),
        published_content_catalog=SimpleNamespace(catalog=lambda *args, **kwargs: {}),
        family_append_service=SimpleNamespace(**{
            name: (lambda *args, **kwargs: {})
            for name in ("preview", "get", "confirm", "reconcile")
        }),
        hero_shop_service=SimpleNamespace(**{
            name: (lambda *args, **kwargs: {})
            for name in ("choices", "usage", "preview", "get", "confirm", "reconcile")
        }),
        paris_content_service=SimpleNamespace(**{
            name: (lambda *args, **kwargs: {})
            for name in ("read", "preview", "get", "confirm", "reconcile")
        }),
    )
    Identity.scopes = Identity.scopes | frozenset({"channel.stock.read"})
    stock_client = TestClient(app, base_url="http://machine.internal")
    stock_headers = {"Authorization": "Bearer " + MACHINE_TOKEN, TRANSPORT_HEADER: TRANSPORT_VALUE, "Idempotency-Key": "synthetic-paris-read-001"}
    paris_body = {"targets": [{"item_id":"MKTEST0001", "variation_id":"aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"}]}
    stock_response = stock_client.post("/machine/v1/channel/inventory/accounts/synthetic-paris/read", headers=stock_headers, json=paris_body)
    assert stock_response.status_code == 200, stock_response.text
    paris_body["targets"][0]["variation_id"] = "../unsafe"
    assert stock_client.post("/machine/v1/channel/inventory/accounts/synthetic-paris/read", headers=stock_headers, json=paris_body).status_code == 400
    mounted = tuple(app.state.machine_operations)
    optional_association_operations = {
        "channel.external_listing_association_preview",
        "channel.external_listing_association_confirm",
    }
    expected_channel = {
        item.name for item in MACHINE_OPERATIONS
        if item.name.startswith("channel.")
        and (services.external_listing_associations is not None
             or item.name not in optional_association_operations)
    }
    assert {item.name for item in mounted if item.name.startswith("channel.")} == expected_channel

    contexts = []
    for registered in app.routes:
        factory = getattr(registered, "effective_route_contexts", None)
        if callable(factory):
            contexts.extend(factory())
        else:
            contexts.append(registered)
    by_name = {getattr(route, "name", None): route for route in contexts}
    for operation in mounted:
        source_route = by_name[operation.source_route_name]
        machine_route = next(route for route in app.routes if getattr(route, "name", None) == f"machine.{operation.name}")
        assert machine_route.endpoint is source_route.endpoint
        assert machine_route.methods == {operation.method}
        assert machine_route.path == operation.path
    assert next(item for item in mounted if item.name == "channel.category_search").allowed_query_fields == (
        "channel_account_key", "q",
    )

    client = TestClient(app)
    capabilities = client.get("/machine/v1/capabilities", headers={
        "Host": MACHINE_HOST, TRANSPORT_HEADER: TRANSPORT_VALUE,
        "Authorization": f"Bearer {MACHINE_TOKEN}",
    })
    assert capabilities.status_code == 200
    operations = {item["name"]: item for item in capabilities.json()["data"]["operations"] if "name" in item}
    assert not any(name.startswith("channel.size_grid_") for name in operations)
    assert operations["channel.submission_actions"]["input_schema"]["properties"]["action"]["enum"] == ["reconcile"]
    assert operations["channel.submission_actions"]["body_actions"][1]["available"] is False
    plan_schema = operations["channel.plans"]["input_schema"]
    assert "ClonePlanBody" not in str(plan_schema)

    class PublisherIdentity(Identity):
        role = Role.PUBLISHER
        scopes = Identity.scopes | frozenset({"channel.publish"})

    publisher_app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(channel_tests.USERS)),
        csrf_secret=channel_tests.SECRET,
        trusted_proxy_hosts={"testclient"}, allowed_hosts={"machine.internal"},
        channel_services=services, machine_identity=PublisherIdentity(),
    )
    publisher_capabilities = TestClient(publisher_app).get("/machine/v1/capabilities", headers={
        "Host": MACHINE_HOST, TRANSPORT_HEADER: TRANSPORT_VALUE,
        "Authorization": f"Bearer {MACHINE_TOKEN}",
    })
    publisher_operations = {
        item["name"]: item for item in publisher_capabilities.json()["data"]["operations"]
        if "name" in item
    }
    publisher_plan_schema = publisher_operations["channel.plans"]["input_schema"]
    assert "ClonePlanBody" in str(publisher_plan_schema)


def test_inventory_aliases_reuse_only_registered_inventory_handlers(tmp_path) -> None:
    tests_dir = Path(__file__).parent
    sys.path.insert(0, str(tests_dir))
    try:
        import test_inventory_api as inventory_tests
    finally:
        sys.path.remove(str(tests_dir))
    from commerce_ops.web.api import InventoryApiServices
    from commerce_ops.web.app import create_app
    from commerce_ops.web.security.roles import FixedUserAccessResolver

    source = inventory_tests.make_harness()
    services = InventoryApiServices(
        inventory_query=source.queries, inventory_commands=source.commands,
        allocation_query=source.alloc_query, allocation_commands=source.alloc_commands,
        product_workspace_query=source.media_query, clock=inventory_tests.FakeClock(),
    )

    class Identity:
        def authenticate(self, token: str):
            return SimpleNamespace(actor="machine:synthetic", role=Role.EDITOR, scopes=frozenset({
                "inventory.read", "inventory.write", "inventory.allocate",
            }))

    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(inventory_tests.USERS)),
        csrf_secret=inventory_tests.SECRET,
        trusted_proxy_hosts={"testclient"}, allowed_hosts={"machine.internal"},
        inventory_services=services, machine_identity=Identity(),
    )
    mounted = {item.name: item for item in app.state.machine_operations if item.name.startswith("inventory.")}
    assert set(mounted) == {
        "inventory.workspace", "inventory.sku_movements", "inventory.actions", "inventory.reallocations",
    }
    assert mounted["inventory.sku_movements"].allowed_query_fields == ("limit",)
    action_schema = mounted["inventory.actions"].to_public(
        available_scopes=frozenset({"inventory.write"}),
        capabilities=frozenset({Capability.PRODUCT_WRITE}),
    )["input_schema"]
    assert action_schema is not None and "record_cost" not in str(action_schema)
    for operation in mounted.values():
        source_route = next(route for route in app.routes if getattr(route, "name", None) == f"machine.{operation.name}")
        assert source_route.path == operation.path
        assert source_route.methods == {operation.method}


def test_machine_inventory_alias_uses_sqlite_revision_floor_and_idempotency(tmp_path) -> None:
    """机器 alias 经真实 SQLite Application services，覆盖写门禁核心结果。"""
    tests_dir = Path(__file__).parent
    sys.path.insert(0, str(tests_dir))
    try:
        import test_inventory_api as inventory_tests
        import test_inventory_allocation_sqlite as allocation_tests
        import test_sqlite_sku_repository as sku_tests
    finally:
        sys.path.remove(str(tests_dir))

    from datetime import datetime, timezone
    from commerce_ops.application.contracts import PermissionDeniedError
    from commerce_ops.application.inventory.service import InventoryCommandService, InventoryQueryService
    from commerce_ops.infrastructure.sqlite import (
        SQLiteChannelAllocationRepository, SQLiteDatabase, SQLiteInventoryLedgerRepository,
        SQLitePurchaseCostRepository, SQLiteSkuRegistryRepository,
    )
    from commerce_ops.web.api import InventoryApiServices
    from commerce_ops.web.app import create_app
    from commerce_ops.web.security.roles import FixedUserAccessResolver

    db_path = tmp_path / "machine-inventory.db"
    database = SQLiteDatabase(db_path)
    database.migrate()
    allocation = sku_tests._repo(database).allocate_batch(sku_tests._request())
    product_key = allocation.product_key
    internal_sku = allocation.assignments[0].internal_sku
    now = lambda: datetime.now(timezone.utc)
    skus = SQLiteSkuRegistryRepository(database, clock=now, write_guard=lambda: None)
    ledger = SQLiteInventoryLedgerRepository(database)
    costs = SQLitePurchaseCostRepository(database)

    class WritableGate:
        enabled = True

        def require_write_allowed(self, context, operation) -> None:
            if not self.enabled:
                raise PermissionDeniedError(
                    "inventory writes are disabled in this test",
                    details={"reason": "maintenance_read_only"},
                )

    write_gate = WritableGate()

    class Clock:
        def now(self):
            return datetime.now(timezone.utc)

    fake = inventory_tests.make_harness()
    services = InventoryApiServices(
        inventory_query=InventoryQueryService(skus=skus, ledger=ledger, costs=costs),
        inventory_commands=InventoryCommandService(
            ledger=ledger, costs=costs, skus=skus, maintenance_gate=write_gate,
        ),
        allocation_query=fake.alloc_query,
        allocation_commands=fake.alloc_commands,
        product_workspace_query=fake.media_query,
        clock=Clock(),
    )

    identity = SimpleNamespace(
        actor="machine:sqlite-test", role=Role.EDITOR,
        scopes=frozenset({"inventory.read", "inventory.write"}),
    )

    class Identity:
        def authenticate(self, token: str):
            return identity

    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(inventory_tests.USERS)),
        csrf_secret=inventory_tests.SECRET,
        trusted_proxy_hosts={"testclient"}, allowed_hosts={"machine.internal"},
        inventory_services=services, machine_identity=Identity(),
    )
    client = TestClient(app)
    headers = {
        "Host": MACHINE_HOST, TRANSPORT_HEADER: TRANSPORT_VALUE,
        "Authorization": f"Bearer {MACHINE_TOKEN}",
    }
    action_url = f"/machine/v1/products/{product_key}/inventory/actions"
    replay_key = "stocktake-sqlite-001"
    payload = {
        "action": "stocktake", "internal_sku": internal_sku, "actual_quantity": 10,
        "expected_balance_revision": 1, "reason": "machine sqlite test",
    }

    identity.scopes = frozenset({"inventory.read"})
    denied_by_scope = client.post(
        action_url, headers={**headers, "Idempotency-Key": "scope-denied-001"}, json=payload,
    )
    assert denied_by_scope.status_code == 403
    assert denied_by_scope.json()["error"]["details"]["reason"] == "machine_scope_denied"
    identity.scopes = frozenset({"inventory.read", "inventory.write"})

    first = client.post(action_url, headers={**headers, "Idempotency-Key": replay_key}, json=payload)
    assert first.status_code == 200, first.text
    replay = client.post(action_url, headers={**headers, "Idempotency-Key": replay_key}, json=payload)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()

    movements = client.get(
        f"/machine/v1/products/{product_key}/inventory/skus/{internal_sku}/movements?limit=10",
        headers=headers,
    )
    assert movements.status_code == 200, movements.text
    # 初次 SKU 分配写入一条 INITIAL；同键重放不应再追加第三条库存流水。
    assert len(movements.json()["data"]) == 2
    assert movements.json()["data"][-1]["resulting_balance"] == 10

    stale = client.post(
        action_url, headers={**headers, "Idempotency-Key": "stocktake-stale-001"},
        json={**payload, "actual_quantity": 9},
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["details"]["reason"] == "balance_revision_conflict"

    allocations = SQLiteChannelAllocationRepository(database)
    confirmed = allocation_tests._change(
        "machine-occupancy-confirmed", "machine-occupancy-confirmed-op",
        allocation_tests._CHANNEL_A, delta=4, sku=internal_sku,
    )
    confirmed = allocation_tests._to_queued(allocations, confirmed)
    allocation_tests._apply_and_commit(
        allocations, confirmed, allocation_tests.ChannelMutationOutcome.CONFIRMED,
    )
    unknown = allocation_tests._change(
        "machine-occupancy-unknown", "machine-occupancy-unknown-op",
        allocation_tests._CHANNEL_B, delta=3, sku=internal_sku,
    )
    unknown = allocation_tests._to_queued(allocations, unknown)
    allocation_tests._apply_and_commit(
        allocations, unknown, allocation_tests.ChannelMutationOutcome.UNKNOWN,
    )
    assert sum(row.total_exposure_quantity for row in allocations.get_allocations(internal_sku)) == 7

    below_occupancy_issue = client.post(
        action_url, headers={**headers, "Idempotency-Key": "issue-floor-001"},
        json={
            "action": "issue", "internal_sku": internal_sku, "quantity": 4,
            "expected_balance_revision": 2, "reason": "machine floor test",
        },
    )
    assert below_occupancy_issue.status_code == 409
    assert below_occupancy_issue.json()["error"]["details"]["reason"] == "inventory_below_channel_occupancy"
    below_occupancy_stocktake = client.post(
        action_url, headers={**headers, "Idempotency-Key": "stocktake-floor-001"},
        json={
            "action": "stocktake", "internal_sku": internal_sku, "actual_quantity": 6,
            "expected_balance_revision": 2, "reason": "machine stocktake floor test",
        },
    )
    assert below_occupancy_stocktake.status_code == 409
    assert below_occupancy_stocktake.json()["error"]["details"]["reason"] == "inventory_below_channel_occupancy"
    after_floor = client.get(
        f"/machine/v1/products/{product_key}/inventory/skus/{internal_sku}/movements?limit=10",
        headers=headers,
    )
    assert len(after_floor.json()["data"]) == 2
    assert after_floor.json()["data"][-1]["resulting_balance"] == 10

    write_gate.enabled = False
    maintenance_denied = client.post(
        action_url, headers={**headers, "Idempotency-Key": "maintenance-denied-001"},
        json=payload,
    )
    assert maintenance_denied.status_code == 403
    assert maintenance_denied.json()["error"]["details"]["reason"] == "maintenance_read_only"
    after_maintenance = client.get(
        f"/machine/v1/products/{product_key}/inventory/skus/{internal_sku}/movements?limit=10",
        headers=headers,
    )
    assert len(after_maintenance.json()["data"]) == 2


def test_media_machine_aliases_include_scoped_gallery_upload_and_binary_read() -> None:
    tests_dir = Path(__file__).parent
    sys.path.insert(0, str(tests_dir))
    try:
        import test_media_web_composition as media_tests
    finally:
        sys.path.remove(str(tests_dir))

    class Identity:
        def authenticate(self, token: str):
            return SimpleNamespace(actor="machine:synthetic", role=Role.ADMIN, scopes=frozenset({
                "channel.read", "product.media.write",
            }))

    app = media_tests.build_app(media=media_tests.Services().bundle(), machine_identity=Identity())
    mounted = {item.name: item for item in app.state.machine_operations if item.name.startswith("media.")}
    assert set(mounted) == {
        "media.workspace", "media.gallery_list", "media.gallery_read", "media.gallery_upload", "media.hero_list", "media.hero_get", "media.hero_actions",
    }
    upload = mounted["media.gallery_upload"]
    assert upload.required_scopes == frozenset({"product.media.write"})
    assert upload.request_content_types == ("multipart/form-data",)
    assert upload.input_schema["required"] == ["file"]
    route_contexts = []
    for registered in app.routes:
        factory = getattr(registered, "effective_route_contexts", None)
        route_contexts.extend(factory() if callable(factory) else (registered,))
    by_name = {getattr(route, "name", None): route for route in route_contexts}
    assert by_name["machine.media.gallery_upload"].endpoint is by_name["gallery:upload"].endpoint
    assert mounted["media.hero_actions"].body_actions[0].allowed_values == (
        "create_draft", "set_binding", "promote",
    )
    with TestClient(app) as client:
        rejected = client.post(
            "/machine/v1/products/synthetic-product/gallery",
            headers={"Host": MACHINE_HOST, TRANSPORT_HEADER: TRANSPORT_VALUE,
                     "Authorization": f"Bearer {MACHINE_TOKEN}",
                     "Idempotency-Key": "machine-gallery-shape-01"},
            files={"other": ("payload.png", b"synthetic", "image/png")},
        )
        assert rejected.status_code == 400
        assert rejected.json()["error"]["details"]["reason"] == "unknown_field"
        rejected_rendition = client.get(
            "/machine/v1/products/synthetic-product/gallery/" + "a" * 64,
            params={"rendition": "thumbnail"},
            headers={"Host": MACHINE_HOST, TRANSPORT_HEADER: TRANSPORT_VALUE,
                     "Authorization": f"Bearer {MACHINE_TOKEN}"},
        )
        assert rejected_rendition.status_code == 400
        assert rejected_rendition.json()["error"]["details"]["reason"] == "machine_query_invalid"
    binary = mounted["media.gallery_read"]
    assert binary.allowed_query_fields == ()
    assert binary.response_kind == "binary"
    assert binary.content_types == ("image/jpeg", "image/png", "image/webp")


@pytest.mark.parametrize("name,path,source,query", [
    ("channel.paris_family_categories", "/channel/paris/families/{family_id}/categories", "channel:paris_family_categories", ("channel_account_key",)),
    ("channel.paris_variant_attributes", "/channel/paris/families/{family_id}/variant-attributes", "channel:paris_variant_attributes", ("channel_account_key",)),
    ("channel.paris_pricing_options", "/channel/paris/pricing-options", "channel:paris_pricing_options", ("channel_account_key", "category_id")),
])
def test_paris_publish_queries_are_registered_read_only_with_existing_sync_scope(name, path, source, query):
    template = "/machine/v1" + path
    operation = get_machine_operation("GET", template)
    assert operation is not None
    assert (operation.name, operation.source_route_name) == (name, source)
    assert operation.required_scopes == frozenset({"channel.sync"})
    assert operation.allowed_query_fields == query
    assert operation.effect == "external_read"
    request_path = template.replace("{family_id}", "synthetic-family")
    for scopes, allowed in [(frozenset({"channel.sync"}), True), (frozenset({"channel.read"}), False)]:
        gate = MachineSecurityGate(_Identity(Role.VIEWER, scopes), frozenset({"testclient"}))
        gate.register_operations(MACHINE_OPERATIONS)
        context, error = gate.inspect(_scope("GET", request_path))
        assert (context is not None and error is None) is allowed
        _, write_error = gate.inspect(_scope("POST", request_path, key="synthetic-write-1"))
        assert write_error is not None
