from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.channel.published_content_catalog import PublishedContentCatalogService
from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source
from commerce_ops.web.app import create_app
from commerce_ops.web.security import FixedUserAccessResolver
from test_inventory_api import SECRET, USERS


class ContentService:
    def __init__(self):
        self.calls = []

    def accounts(self, ctx):
        return {"accounts": [{"channel_account_key": "account-1"}]}

    def read(self, ctx, account_key, item_ids):
        self.calls.append(("read", account_key, item_ids))
        return {"rows": [{"item_id": item_id} for item_id in item_ids]}

    def preview(self, ctx, account_key, targets, reason):
        self.calls.append(("preview", account_key, targets, reason))
        return {"plan_id": "preview-1", "status": "PREVIEW"}

    def confirm(self, ctx, account_key, plan_id, expected_version):
        self.calls.append(("confirm", account_key, plan_id, expected_version))
        return {"status": "QUEUED"}

    def get(self, ctx, account_key, plan_id):
        return {"plan_id": plan_id}

    def list(self, ctx, account_key, limit=50):
        return []

    def reconcile(self, ctx, account_key, plan_id):
        return {"status": "UNKNOWN"}


class Catalog:
    def __init__(self):
        self.calls = []

    def catalog(self, ctx, account_key, *, product_key=None, cursor=None):
        self.calls.append((account_key, product_key, cursor))
        return {"rows": [], "next_cursor": None}


class Identity:
    role = Role.PUBLISHER
    scopes = frozenset({"channel.content.read", "channel.content.draft", "channel.content.execute"})

    def authenticate(self, token):
        return SimpleNamespace(actor="machine:synthetic", role=self.role, scopes=self.scopes, credential_id="mc_synthetic")


def _app(service=None, catalog=None, machine_identity=None):
    return create_app(
        resolve_user_role=FixedUserAccessResolver({**USERS, "dana": Role.ADMIN}),
        csrf_secret=SECRET,
        trusted_proxy_hosts={"testclient"},
        allowed_hosts={"testserver", "machine.internal"},
        published_content_service=service or ContentService(),
        published_content_catalog=catalog or Catalog(),
        machine_identity=machine_identity or Identity(),
    )


def _browser_headers(app, idem="content-1"):
    return {
        "X-Authenticated-User": "dana", "Origin": "http://testserver",
        "X-CSRF-Token": app.state.csrf.issue(actor="dana", host="testserver"),
        "Idempotency-Key": idem,
    }


def test_api_accounts_catalog_and_read_use_data_envelopes():
    app = _app()
    client = TestClient(app)
    headers = _browser_headers(app)
    assert client.get("/api/v1/channel/content/accounts", headers=headers).json() == {
        "data": {"accounts": [{"channel_account_key": "account-1"}]}
    }
    listing = client.get(
        "/api/v1/channel/content/accounts/account-1/catalog?product_key=prod-1&cursor=next",
        headers=headers,
    )
    assert listing.json() == {"data": {"rows": [], "next_cursor": None}}
    assert app.state.machine_operations
    read = client.post(
        "/api/v1/channel/content/accounts/account-1/read", headers=headers,
        json={"item_ids": ["MLC123"]},
    )
    assert read.status_code == 200
    assert read.json() == {"data": {"rows": [{"item_id": "MLC123"}]}}


@pytest.mark.parametrize("payload", [
    {"item_ids": ["MLC123"], "unexpected": True},
    {"item_ids": ["MLC"]},
    {"item_ids": ["MLC123", "MLC123"]},
])
def test_read_dto_rejects_invalid_or_extra_input(payload):
    service = ContentService()
    app = _app(service=service)
    result = TestClient(app).post(
        "/api/v1/channel/content/accounts/account-1/read",
        headers=_browser_headers(app), json=payload,
    )
    assert result.status_code in (400, 422)
    assert service.calls == []


def test_preview_requires_nonblank_fields_and_confirm_version():
    service = ContentService()
    app = _app(service=service)
    client = TestClient(app)
    headers = _browser_headers(app)
    invalid = client.post(
        "/api/v1/channel/content/accounts/account-1/preview", headers=headers,
        json={"targets": [{"item_id": "MLC123", "title": "  ", "expected_fingerprint": "a" * 64}], "reason": "reason"},
    )
    assert invalid.status_code in (400, 422)
    for target in (
        {"item_id": "MLC123", "title": None, "expected_fingerprint": "a" * 64},
        {"item_id": "MLC123", "expected_fingerprint": "a" * 64},
    ):
        invalid = client.post(
            "/api/v1/channel/content/accounts/account-1/preview", headers=headers,
            json={"targets": [target], "reason": "reason"},
        )
        assert invalid.status_code in (400, 422)
    preview = client.post(
        "/api/v1/channel/content/accounts/account-1/preview", headers=headers,
        json={"targets": [{"item_id": "MLC123", "title": "Nuevo", "expected_fingerprint": "a" * 64}], "reason": "actualizar título"},
    )
    assert preview.status_code == 200
    assert service.calls[-1] == ("preview", "account-1", [{"item_id": "MLC123", "title": "Nuevo", "expected_fingerprint": "a" * 64}], "actualizar título")
    bad_confirm = client.post(
        "/api/v1/channel/content/accounts/account-1/plans/preview-1/confirm", headers=headers,
        json={"expected_version": 0},
    )
    assert bad_confirm.status_code in (400, 422)


def test_product_catalog_uses_only_local_authorized_remote_ids():
    account = SimpleNamespace(enabled=True, channel=SimpleNamespace(value="mercado_libre"))

    class Query:
        def get_account(self, ctx, account_key):
            assert account_key == "account-1"
            return account

        def list_listings_for_product(self, ctx, product_key):
            assert product_key == "prod-1"
            return [
                SimpleNamespace(channel_account_key="account-1", external_listing_id="MLC123", lifecycle_status=SimpleNamespace(value="active")),
                SimpleNamespace(channel_account_key="account-2", external_listing_id="MLC456", lifecycle_status=SimpleNamespace(value="active")),
                SimpleNamespace(channel_account_key="account-1", external_listing_id="MLC789", lifecycle_status=SimpleNamespace(value="external_deleted")),
            ]

    class Gateway:
        def catalog(self, account, cursor=None):
            return {"rows": [], "next_cursor": cursor}

        def catalog_items(self, account, item_ids):
            self.item_ids = item_ids
            return {"rows": [{"item_id": item_id} for item_id in item_ids], "next_cursor": None}

    gateway = Gateway()
    service = PublishedContentCatalogService(query=Query(), gateway=gateway)
    ctx = ExecutionContext("viewer", Source.WEB, frozenset({Capability.READ}))
    assert service.catalog(ctx, "account-1", product_key="prod-1") == {
        "rows": [{"item_id": "MLC123"}, {"item_id": "MLC789"}], "next_cursor": None
    }
    assert gateway.item_ids == ["MLC123", "MLC789"]


def test_remote_catalog_failure_becomes_a_safe_application_error():
    from commerce_ops.application.contracts.errors import InvalidStateError

    account = SimpleNamespace(enabled=True, channel=SimpleNamespace(value="mercado_libre"))

    class Query:
        def get_account(self, ctx, account_key):
            return account

        def list_listings_for_product(self, ctx, product_key):
            return []

    class Gateway:
        def catalog(self, account, cursor=None):
            raise RuntimeError("sensitive adapter details")

        def catalog_items(self, account, item_ids):
            raise AssertionError("unexpected")

    service = PublishedContentCatalogService(query=Query(), gateway=Gateway())
    ctx = ExecutionContext("viewer", Source.WEB, frozenset({Capability.READ}))
    with pytest.raises(InvalidStateError) as error:
        service.catalog(ctx, "account-1")
    assert error.value.details == {"reason": "channel_read_failed"}
