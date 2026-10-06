from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict

from commerce_ops.application.contracts import Capability, Role
from commerce_ops.application.system.machine_identity import MACHINE_SCOPES, validate_scopes
from commerce_ops.application.system.machine_operations import MACHINE_OPERATIONS, get_machine_operation
from commerce_ops.web.api.machine_operations import create_machine_operations_router
from commerce_ops.web.deps import web_execution_context
from commerce_ops.web.security.machine import MACHINE_HOST, TRANSPORT_HEADER, TRANSPORT_VALUE, MachineSecurityGate


class _SizeGridDraftBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel_account_key: str
    category_id: str
    name: str
    template_attributes: dict[str, str]
    rows: list[dict[str, object]]
    measure_type: str | None = None


def _scope(method: str, path: str, *, key: str | None = None, query: bytes = b"") -> dict:
    headers = [
        (b"host", MACHINE_HOST.encode()),
        (TRANSPORT_HEADER.encode(), TRANSPORT_VALUE.encode()),
        (b"authorization", b"Bearer synthetic-machine-token-0123456789abcdef"),
    ]
    if key is not None:
        headers.append((b"idempotency-key", key.encode()))
    return {"type": "http", "method": method, "path": path, "raw_path": path.encode(),
            "query_string": query, "headers": headers, "client": ("testclient", 10), "state": {}}


class _Identity:
    def __init__(self, role: Role, scopes: frozenset[str]) -> None:
        self.value = SimpleNamespace(actor="machine:test", role=role, scopes=scopes)

    def authenticate(self, token: str):
        return self.value


def test_scope_allowlist_and_role_grants_are_explicit_and_legacy_safe():
    assert {"size_grid.read", "size_grid.draft", "size_grid.publish"} <= MACHINE_SCOPES
    assert validate_scopes({"size_grid.read"}, Role.VIEWER) == {"size_grid.read"}
    assert validate_scopes({"size_grid.read", "size_grid.draft"}, Role.EDITOR) == {"size_grid.read", "size_grid.draft"}
    assert validate_scopes({"size_grid.read", "size_grid.draft", "size_grid.publish"}, Role.PUBLISHER) == {
        "size_grid.read", "size_grid.draft", "size_grid.publish"
    }
    for role, scopes in ((Role.VIEWER, {"size_grid.draft"}), (Role.EDITOR, {"size_grid.publish"})):
        try:
            validate_scopes(scopes, role)
        except Exception:
            pass
        else:
            raise AssertionError(f"{role.value} unexpectedly received {scopes}")
    # Existing channel credentials do not gain any size-grid operation from old scopes.
    old = _Identity(Role.PUBLISHER, frozenset({"channel.read", "channel.draft", "channel.publish"}))
    gate = MachineSecurityGate(old, frozenset({"testclient"})); gate.register_operations(MACHINE_OPERATIONS)
    denied, error = gate.inspect(_scope("POST", "/machine/v1/channel/size-grids/drafts/draft-1/publish", key="publish-key"), body={})
    assert denied is None and error is not None and error.reason == "machine_scope_denied"


def test_machine_size_grid_registry_has_exact_routes_scopes_and_queries():
    expected = {
        ("GET", "/machine/v1/channel/size-grids/schema"): ("size_grid.read", ("channel_account_key", "category_id", "template_attributes")),
        ("GET", "/machine/v1/channel/size-grids/search"): ("size_grid.read", ("channel_account_key", "category_id", "grid_id", "template_attributes")),
        ("GET", "/machine/v1/channel/size-grids/grids/{grid_id}"): ("size_grid.read", ("channel_account_key", "category_id", "template_attributes")),
        ("POST", "/machine/v1/channel/size-grids/drafts"): ("size_grid.draft", ()),
        ("GET", "/machine/v1/channel/size-grids/drafts/{draft_id}"): ("size_grid.read", ()),
        ("PATCH", "/machine/v1/channel/size-grids/drafts/{draft_id}"): ("size_grid.draft", ()),
        ("POST", "/machine/v1/channel/size-grids/drafts/{draft_id}/preview"): ("size_grid.draft", ()),
        ("POST", "/machine/v1/channel/size-grids/drafts/{draft_id}/publish"): ("size_grid.publish", ()),
        ("GET", "/machine/v1/channel/size-grids/operations/{operation_id}"): ("size_grid.read", ()),
        ("POST", "/machine/v1/channel/size-grids/operations/{operation_id}/reconcile"): ("size_grid.publish", ()),
        ("GET", "/machine/v1/channel/size-grids/managed"): ("size_grid.read", ("channel_account_key", "category_id")),
        ("POST", "/machine/v1/channel/size-grids/managed"): ("size_grid.draft", ()),
        ("PATCH", "/machine/v1/channel/size-grids/managed/{grid_id}"): ("size_grid.draft", ()),
        ("POST", "/machine/v1/channel/size-grids/grids/{grid_id}/rename"): ("size_grid.publish", ()),
    }
    for (method, path), (scope, query_fields) in expected.items():
        operation = get_machine_operation(method, path)
        assert operation is not None
        assert operation.required_scopes == frozenset({scope})
        assert operation.allowed_query_fields == query_fields
        assert operation.path.startswith("/machine/v1/")
    assert len([op for op in MACHINE_OPERATIONS if op.name.startswith("channel.size_grid_") or op.name == "channel.size_grid"]) == 14
    assert get_machine_operation("DELETE", "/machine/v1/channel/size-grids/managed/grid-1") is None


def test_machine_gate_enforces_read_draft_publish_roles_and_write_idempotency():
    viewer = MachineSecurityGate(_Identity(Role.VIEWER, frozenset({"size_grid.read"})), frozenset({"testclient"}))
    viewer.register_operations(MACHINE_OPERATIONS)
    allowed, error = viewer.inspect(_scope("GET", "/machine/v1/channel/size-grids/schema", query=b"channel_account_key=a&category_id=1&template_attributes=%7B%7D"))
    assert error is None and allowed is not None
    denied, error = viewer.inspect(_scope("POST", "/machine/v1/channel/size-grids/drafts", key="draft-key"), body={})
    assert denied is None and error is not None and error.reason == "machine_scope_denied"

    editor = MachineSecurityGate(_Identity(Role.EDITOR, frozenset({"size_grid.read", "size_grid.draft"})), frozenset({"testclient"}))
    editor.register_operations(MACHINE_OPERATIONS)
    denied, error = editor.inspect(_scope("POST", "/machine/v1/channel/size-grids/drafts/draft-1/publish", key="publish-key"), body={})
    assert denied is None and error is not None and error.reason == "machine_scope_denied"
    denied, error = editor.inspect(_scope("POST", "/machine/v1/channel/size-grids/drafts", key=None), body={})
    assert denied is None and error is not None and error.reason == "invalid_idempotency_key"
    allowed, error = editor.inspect(_scope("POST", "/machine/v1/channel/size-grids/drafts", key="draft-key"), body={})
    assert error is None and allowed is not None

    publisher = MachineSecurityGate(_Identity(Role.PUBLISHER, frozenset({"size_grid.publish"})), frozenset({"testclient"}))
    publisher.register_operations(MACHINE_OPERATIONS)
    allowed, error = publisher.inspect(_scope("POST", "/machine/v1/channel/size-grids/drafts/draft-1/publish", key="publish-key"), body={})
    assert error is None and allowed is not None


def test_machine_gate_rejects_extra_or_duplicate_size_grid_query_parameters():
    gate = MachineSecurityGate(_Identity(Role.VIEWER, frozenset({"size_grid.read"})), frozenset({"testclient"}))
    gate.register_operations(MACHINE_OPERATIONS)
    for query in (b"channel_account_key=a&category_id=1&debug=true", b"channel_account_key=a&channel_account_key=b"):
        _, error = gate.inspect(_scope("GET", "/machine/v1/channel/size-grids/schema", query=query))
        assert error is not None and error.reason == "machine_query_invalid"


def test_execution_context_capabilities_follow_only_size_grid_scope_mappings():
    from starlette.requests import Request

    def context(role: Role, scopes: frozenset[str]):
        request = Request({"type": "http", "method": "GET", "path": "/machine/v1/channel/size-grids/schema",
                           "headers": [], "state": {"role": role, "actor": "machine:test", "machine_scopes": scopes}})
        return web_execution_context(request)

    viewer = context(Role.VIEWER, frozenset({"size_grid.read"}))
    assert viewer.capabilities == frozenset({Capability.READ})
    editor = context(Role.EDITOR, frozenset({"size_grid.draft"}))
    assert editor.capabilities == frozenset({Capability.READ, Capability.PRODUCT_WRITE})
    publisher = context(Role.PUBLISHER, frozenset({"size_grid.publish"}))
    assert publisher.capabilities == frozenset({Capability.READ, Capability.CHANNEL_PUBLISH})
    legacy = context(Role.PUBLISHER, frozenset({"channel.publish"}))
    # Existing machine ExecutionContext always retains READ; channel.publish still
    # does not satisfy any new size_grid.* registry scope.
    assert legacy.capabilities == frozenset({Capability.READ, Capability.CHANNEL_PUBLISH})


def test_machine_alias_reuses_registered_handler_and_exposes_forbid_extra_dto():
    app = FastAPI()

    async def create_grid(body: _SizeGridDraftBody):
        return {"data": {"draft": body.model_dump()}}

    app.add_api_route("/api/v1/channel/size-grids/drafts", create_grid, methods=["POST"], name="channel:size_grid_drafts")
    mounted = create_machine_operations_router(app)
    operation = next(op for op in mounted if op.name == "channel.size_grid_drafts")
    route = next(route for route in app.routes if getattr(route, "name", "") == "machine.channel.size_grid_drafts")
    source = next(route for route in app.routes if getattr(route, "name", "") == "channel:size_grid_drafts")
    assert route.endpoint is source.endpoint
    assert route.methods == {"POST"} and route.path == operation.path
    assert operation.input_schema is not None
    assert operation.input_schema["additionalProperties"] is False
    assert set(operation.input_schema["properties"]) == {"channel_account_key", "category_id", "name", "template_attributes", "rows", "measure_type"}
