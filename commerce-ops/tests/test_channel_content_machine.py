from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from commerce_ops.application.contracts import Role
from commerce_ops.application.system.machine_identity import validate_scopes
from commerce_ops.application.system.machine_operations import get_machine_operation
from commerce_ops.web.security.machine import MACHINE_HOST, TRANSPORT_HEADER, TRANSPORT_VALUE
from test_channel_content_api import Catalog, ContentService, Identity, _app


TOKEN = "synthetic-machine-token-0123456789abcdef"


def test_content_scopes_follow_viewer_editor_publisher_roles():
    assert validate_scopes({"channel.content.read"}, Role.VIEWER) == frozenset({"channel.content.read"})
    assert validate_scopes({"channel.content.read", "channel.content.draft"}, Role.EDITOR) == frozenset({
        "channel.content.read", "channel.content.draft",
    })
    assert validate_scopes({"channel.content.read", "channel.content.draft", "channel.content.execute"}, Role.PUBLISHER)
    for role, scope in ((Role.VIEWER, "channel.content.draft"), (Role.EDITOR, "channel.content.execute")):
        with pytest.raises(Exception):
            validate_scopes({"channel.content.read", scope}, role)


def _machine_headers():
    return {
        "Host": MACHINE_HOST,
        TRANSPORT_HEADER: TRANSPORT_VALUE,
        "Authorization": f"Bearer {TOKEN}",
        "Idempotency-Key": "content-machine-request-1",
    }


def test_content_machine_operations_are_explicit_and_have_separate_scopes():
    app = _app()
    operations = {op.name: op for op in app.state.machine_operations if op.name.startswith("channel.content_")}
    assert set(operations) == {
        "channel.content_accounts", "channel.content_catalog", "channel.content_read",
        "channel.content_preview", "channel.content_plans", "channel.content_plan",
        "channel.content_confirm", "channel.content_reconcile",
    }
    assert operations["channel.content_read"].required_scopes == frozenset({"channel.content.read"})
    assert operations["channel.content_preview"].required_scopes == frozenset({"channel.content.draft"})
    assert operations["channel.content_confirm"].required_scopes == frozenset({"channel.content.execute"})
    assert operations["channel.content_reconcile"].required_scopes == frozenset({"channel.content.execute"})
    assert operations["channel.content_reconcile"].required_capability.value == "channel.publish"
    assert operations["channel.content_catalog"].allowed_query_fields == ("cursor", "product_key")
    assert get_machine_operation("POST", "/machine/v1/channel/content/accounts/a/read").name == "channel.content_read"

    client = TestClient(app)
    response = client.get("/machine/v1/capabilities", headers=_machine_headers())
    assert response.status_code == 200
    discovered = {row["name"]: row for row in response.json()["data"]["operations"] if "name" in row}
    assert discovered["channel.content_read"]["input_schema"] is not None
    assert discovered["channel.content_read"]["required_scopes"] == ["channel.content.read"]
    assert discovered["channel.content_preview"]["required_scopes"] == ["channel.content.draft"]
    assert discovered["channel.content_confirm"]["required_scopes"] == ["channel.content.execute"]


def test_legacy_machine_scope_cannot_reach_new_content_operations():
    class LegacyIdentity(Identity):
        role = Role.PUBLISHER
        scopes = frozenset({"channel.read", "channel.publish"})

        def authenticate(self, token):
            return SimpleNamespace(actor="machine:legacy", role=self.role, scopes=self.scopes)

    app = _app(machine_identity=LegacyIdentity())
    response = TestClient(app).get(
        "/machine/v1/channel/content/accounts", headers=_machine_headers()
    )
    assert response.status_code == 403
    assert response.json()["error"]["details"]["reason"] == "machine_scope_denied"


def test_machine_post_alias_uses_idempotency_and_registered_handler():
    service = ContentService()
    app = _app(service=service, catalog=Catalog())
    client = TestClient(app)
    no_key = dict(_machine_headers())
    no_key.pop("Idempotency-Key")
    denied = client.post(
        "/machine/v1/channel/content/accounts/account-1/read",
        headers=no_key,
        json={"item_ids": ["MLC123"]},
    )
    assert denied.status_code == 400
    ok = client.post(
        "/machine/v1/channel/content/accounts/account-1/read",
        headers=_machine_headers(),
        json={"item_ids": ["MLC123"]},
    )
    assert ok.status_code == 200
    assert service.calls == [("read", "account-1", ["MLC123"])]
