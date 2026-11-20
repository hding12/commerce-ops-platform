from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from commerce_ops.application.contracts import Role
from commerce_ops.application.system.machine_identity import validate_scopes
from commerce_ops.application.system.machine_operations import get_machine_operation
from commerce_ops.web.app import create_app
from commerce_ops.web.security import FixedUserAccessResolver
from commerce_ops.web.security.machine import MACHINE_HOST, TRANSPORT_HEADER, TRANSPORT_VALUE
from test_inventory_api import SECRET, USERS


TOKEN = "synthetic-machine-token-0123456789abcdef"


class Service:
    def read(self, *args): return {"title": "Product"}
    def preview(self, *args, **kwargs): return {"plan_id": "plan", "status": "PREVIEW"}
    def get(self, *args): return {"plan_id": "plan"}
    def confirm(self, *args, **kwargs): return {"status": "SUCCEEDED"}
    def reconcile(self, *args): return {"status": "UNKNOWN"}


class Identity:
    def __init__(self, scopes): self.scopes = frozenset(scopes)
    def authenticate(self, _token): return SimpleNamespace(actor="machine:test", role=Role.ADMIN, scopes=self.scopes)


def app(scopes, paris_service=None):
    return create_app(
        resolve_user_role=FixedUserAccessResolver({**USERS, "dana": Role.ADMIN}),
        csrf_secret=SECRET, trusted_proxy_hosts={"testclient"}, allowed_hosts={"testserver", "machine.internal"},
        machine_identity=Identity(scopes), paris_content_service=paris_service or Service(),
    )


def headers(key=None):
    result = {"Host": MACHINE_HOST, TRANSPORT_HEADER: TRANSPORT_VALUE, "Authorization": f"Bearer {TOKEN}"}
    if key is not None: result["Idempotency-Key"] = key
    return result


def test_paris_content_is_admin_only_with_separate_scopes_and_real_discover_schema():
    for role in (Role.VIEWER, Role.EDITOR, Role.PUBLISHER):
        with pytest.raises(Exception):
            validate_scopes({"channel.paris_content.read"}, role)
    assert validate_scopes({"channel.paris_content.read", "channel.paris_content.draft", "channel.paris_content.execute"}, Role.ADMIN)

    assert get_machine_operation("GET", "/machine/v1/channel/paris-content/accounts/a/listings/l").name == "channel.paris_content_read"
    client = TestClient(app({"channel.paris_content.read", "channel.paris_content.draft", "channel.paris_content.execute"}))
    discovered = client.get("/machine/v1/capabilities", headers=headers()).json()["data"]["operations"]
    by_name = {row["name"]: row for row in discovered if row.get("name", "").startswith("channel.paris_content_")}
    assert set(by_name) == {
        "channel.paris_content_read", "channel.paris_content_preview", "channel.paris_content_plan",
        "channel.paris_content_confirm", "channel.paris_content_reconcile",
    }
    assert by_name["channel.paris_content_preview"]["input_schema"] is not None
    assert by_name["channel.paris_content_read"]["required_scopes"] == ["channel.paris_content.read"]


def test_existing_content_scope_does_not_discover_or_reach_paris_content():
    client = TestClient(app({"channel.content.read", "channel.content.draft", "channel.content.execute"}))
    discovered = client.get("/machine/v1/capabilities", headers=headers()).json()["data"]["operations"]
    assert not any(row.get("name", "").startswith("channel.paris_content_") for row in discovered)
    response = client.get("/machine/v1/channel/paris-content/accounts/acct/listings/listing", headers=headers())
    assert response.status_code == 403
    assert response.json()["error"]["details"]["reason"] == "machine_scope_denied"


def test_paris_read_scope_cannot_preview_confirm_or_reconcile():
    client = TestClient(app({"channel.paris_content.read"}))
    assert client.get("/machine/v1/channel/paris-content/accounts/acct/listings/listing", headers=headers()).status_code == 200
    payload = {"expected_remote_fingerprint": "a" * 64, "expected_schema_fingerprint": "b" * 64,
               "reason": "correction", "changes": {"title": "New title"}}
    preview = client.post("/machine/v1/channel/paris-content/accounts/acct/listings/listing/previews",
                          headers=headers("preview-key"), json=payload)
    confirm = client.post("/machine/v1/channel/paris-content/accounts/acct/plans/plan/confirm",
                          headers=headers("confirm-key"), json={"expected_version": 1})
    reconcile = client.post("/machine/v1/channel/paris-content/accounts/acct/plans/plan/reconcile",
                            headers=headers("reconcile-key"), json={})
    assert preview.status_code == confirm.status_code == reconcile.status_code == 403


def test_machine_route_end_to_end_uses_real_sqlite_paris_service(tmp_path):
    from test_paris_content import _integrated_service

    service, _legacy, gateway, db = _integrated_service(tmp_path, legacy_bff=False)
    gateway.current['variants'][0]['status'] = 'ENABLED'
    gateway.fail_write = True
    scopes = {"channel.paris_content.read", "channel.paris_content.draft", "channel.paris_content.execute"}
    client = TestClient(app(scopes, service))
    read = client.get("/machine/v1/channel/paris-content/accounts/acct/listings/listing-1", headers=headers())
    assert read.status_code == 200
    data = read.json()["data"]
    preview_payload = {
        "expected_remote_fingerprint": data["remote_fingerprint"],
        "expected_schema_fingerprint": data["schema_fingerprint"],
        "reason": "machine correction",
        "changes": {"product_attributes": {"5682e0f6-0c29-11ec-a00e-0242ac140002": {"text": "Updated by API"}}},
    }
    no_key = client.post("/machine/v1/channel/paris-content/accounts/acct/listings/listing-1/previews",
                         headers=headers(), json=preview_payload)
    assert no_key.status_code == 400
    invalid = client.post("/machine/v1/channel/paris-content/accounts/acct/listings/listing-1/previews",
                          headers=headers("bad-preview"), json={**preview_payload, "extra": True})
    explicit_null = client.post("/machine/v1/channel/paris-content/accounts/acct/listings/listing-1/previews",
                                headers=headers("null-preview"), json={**preview_payload, "changes": {"title": None}})
    assert invalid.status_code in (400, 422)
    assert explicit_null.status_code in (400, 422)

    preview = client.post("/machine/v1/channel/paris-content/accounts/acct/listings/listing-1/previews",
                          headers=headers("preview-api"), json=preview_payload)
    assert preview.status_code == 200
    plan = preview.json()["data"]
    assert gateway.writes == 0 and plan["rows"][0]["diff"][0]["after"] == "Updated by API"
    confirm = client.post(f"/machine/v1/channel/paris-content/accounts/acct/plans/{plan['plan_id']}/confirm",
                          headers=headers("confirm-api"), json={"expected_version": plan["version"]})
    assert confirm.status_code == 200 and gateway.writes == 1
    assert confirm.json()["data"]["rows"][0]["status"] == "UNKNOWN"
    fetched = client.get(f"/machine/v1/channel/paris-content/accounts/acct/plans/{plan['plan_id']}", headers=headers())
    assert fetched.status_code == 200 and fetched.json()["data"]["status"] == "UNKNOWN"
    reconciled = client.post(f"/machine/v1/channel/paris-content/accounts/acct/plans/{plan['plan_id']}/reconcile",
                             headers=headers("reconcile-api"), json={})
    assert reconciled.status_code == 200 and reconciled.json()["data"]["status"] == "UNKNOWN"
    assert gateway.writes == 1
