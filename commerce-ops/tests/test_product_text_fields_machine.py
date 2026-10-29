from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Capability, Role
from commerce_ops.application.system.machine_identity import MACHINE_SCOPES, validate_scopes
from commerce_ops.application.system.machine_operations import get_machine_operation
from commerce_ops.web import FixedUserAccessResolver, create_app
from commerce_ops.web.security.machine import MACHINE_HOST, TRANSPORT_HEADER, TRANSPORT_VALUE
from test_product_text_fields import _fixture

TOKEN = "synthetic-product-text-token-0123456789"
HEADERS = {
    "Host": MACHINE_HOST,
    TRANSPORT_HEADER: TRANSPORT_VALUE,
    "Authorization": f"Bearer {TOKEN}",
    "Idempotency-Key": "machine-text-update",
}


class Identity:
    def __init__(self, role: Role, scopes: frozenset[str]):
        self.role, self.scopes = role, scopes

    def authenticate(self, token: str):
        return SimpleNamespace(actor="machine:product-text-test", role=self.role, scopes=self.scopes)


def _app(service, identity, source_service=None):
    return create_app(resolve_user_role=FixedUserAccessResolver({}), csrf_secret="synthetic-csrf-secret",
        trusted_proxy_hosts={"testclient"}, allowed_hosts={"testserver", MACHINE_HOST},
        product_text_fields=service, source_description=source_service, machine_identity=identity)


def test_new_write_scopes_are_admin_only_and_operations_are_narrow():
    scopes = {"product.text.write", "product.source.write"}
    assert scopes <= MACHINE_SCOPES
    assert validate_scopes(scopes, Role.ADMIN) == scopes
    for role in (Role.VIEWER, Role.EDITOR, Role.PUBLISHER):
        try:
            validate_scopes(scopes, role)
        except Exception:
            pass
        else:
            raise AssertionError(f"{role} unexpectedly received the new Admin-only scopes")
    text = get_machine_operation("POST", "/machine/v1/products/{product_key}/text-fields")
    source = get_machine_operation("POST", "/machine/v1/products/{product_key}/source-description")
    assert text is not None and text.required_scopes == frozenset({"product.text.write"})
    assert text.required_capability is Capability.ADMIN
    assert source is not None and source.required_scopes == frozenset({"product.source.write"})
    assert source.required_capability is Capability.ADMIN


def test_machine_text_update_uses_strict_schema_and_runtime_admin_gate(tmp_path, monkeypatch):
    _, service, product = _fixture(tmp_path, monkeypatch)
    identity = Identity(Role.ADMIN, frozenset({"product.text.write"}))
    app = _app(service, identity)
    url = f"/machine/v1/products/{product.product_key}/text-fields"
    body = {"expected_revision_id": "text-source-revision", "field_key": "material_visual",
        "value": "Fibra de bambú", "change_reason": "Corrección confirmada"}
    with TestClient(app) as client:
        caps = client.get("/machine/v1/capabilities", headers=HEADERS)
        assert caps.status_code == 200
        operations = {row["name"]: row for row in caps.json()["data"]["operations"] if "name" in row}
        assert set(operations) == {"products.text_fields_update"}
        schema = operations["products.text_fields_update"]["input_schema"]
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(body)
        assert set(schema["properties"]) == set(body)
        first = client.post(url, headers=HEADERS, json=body)
        assert first.status_code == 200, first.text
        assert first.json()["data"]["value"] == "Fibra de bambú"
        assert first.json()["data"]["replayed"] is False
        replay = client.post(url, headers=HEADERS, json=body)
        assert replay.status_code == 200
        assert replay.json()["data"]["replayed"] is True
        extra = client.post(url, headers={**HEADERS, "Idempotency-Key": "extra"},
            json={**body, "product_id": "forbidden"})
        assert extra.status_code == 400

    editor_app = _app(service, Identity(Role.EDITOR, frozenset({"product.text.write"})))
    with TestClient(editor_app) as client:
        denied = client.post(url, headers={**HEADERS, "Idempotency-Key": "editor"}, json=body)
    assert denied.status_code == 403

    legacy_app = _app(service, Identity(Role.ADMIN, frozenset({"product.structure.write"})))
    with TestClient(legacy_app) as client:
        denied = client.post(url, headers={**HEADERS, "Idempotency-Key": "legacy"}, json=body)
    assert denied.status_code == 403

