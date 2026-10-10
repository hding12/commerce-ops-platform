from __future__ import annotations

from enum import Enum
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from scripts.temporary import meli_listing_copy_correction as copy_tool
from scripts.temporary.meli_material_correction import MeliFamilyClient, CorrectionError


class Value(Enum):
    MERCADO = "mercado_libre"
    ENABLED = "enabled"
    ACTIVE = "active"


def target(item_id: str) -> dict[str, str]:
    return {"account_key": "test-account", "listing_key": f"listing-{item_id}",
            "product_key": "test-product", "revision_id": "rev-1", "item_id": item_id}


class FakeLocal:
    def __init__(self, item_ids):
        self.items = set(item_ids)

    def read_target(self, row):
        return {"account": SimpleNamespace(channel=Value.MERCADO, status=Value.ENABLED,
                    channel_account_key="test-account", credential_ref="fake-credential"),
                "listing": SimpleNamespace(listing_key=row["listing_key"],
                    channel_account_key="test-account", product_key="test-product",
                    external_listing_id=row["item_id"], lifecycle_status=Value.ACTIVE),
                "latest_revision_id": "rev-1"}


class FakeClient:
    def __init__(self, item_ids):
        self.item_ids = list(item_ids)
        self.family_name = "Old family"
        self.items = {item_id: {"id": item_id, "seller_id": 123, "user_product_id": f"up-{item_id}",
            "family_id": "family-1", "status": "active", "family_name": "Old family",
            "price": 100, "currency_id": "CLP", "available_quantity": 2,
            "pictures": [{"id": f"pic-{item_id}"}], "variations": [],
            "attributes": [{"id": "UNITS_PER_PACK", "value_name": "1"}], "category_id": "MLC1"}
            for item_id in self.item_ids}
        self.descriptions = {item_id: "Old copy" for item_id in self.item_ids}
        self.extra_family_item = False
        self.seller_override = None
        self.family_puts = 0
        self.description_puts = 0
        self.raise_after_family_write = False
        self.raise_after_description_write = False
        self.propagate_family_name = False

    def get_current_user(self, *, credential_ref):
        return {"id": 999 if self.seller_override else 123}

    def get_item(self, item_id, *, credential_ref):
        row = dict(self.items[item_id])
        if self.seller_override:
            row["seller_id"] = 456
        return row

    def get_item_description(self, item_id, *, credential_ref):
        return {"plain_text": self.descriptions[item_id]}

    def get_family(self, family_id, *, credential_ref):
        return {"family_id": family_id, "user_id": 123, "domain_id": "domain-1",
                "family_name": self.family_name, "attributes": []}

    def get_family_user_products(self, family_id, *, credential_ref):
        ids = [f"up-{item_id}" for item_id in self.item_ids]
        return {"user_products_ids": ids}

    def get_inventory_user_product_items(self, seller_id, user_product_id, *, credential_ref):
        ids = [item_id for item_id in self.item_ids if f"up-{item_id}" == user_product_id]
        if self.extra_family_item:
            ids.append("foreign-item")
        return {"paging": {"total": len(ids)}, "results": ids}

    def put_family_name(self, family_id, family_name, *, credential_ref):
        self.family_puts += 1
        self.family_name = family_name
        if self.propagate_family_name:
            for item in self.items.values():
                item["family_name"] = family_name
        if self.raise_after_family_write:
            self.raise_after_family_write = False
            raise TimeoutError("synthetic lost response")
        return {"family_id": family_id}

    def put_item_description(self, item_id, payload, *, credential_ref):
        self.description_puts += 1
        self.descriptions[item_id] = payload["plain_text"]
        if self.raise_after_description_write:
            self.raise_after_description_write = False
            raise TimeoutError("synthetic lost description response")
        return {"item_id": item_id}


class NoWrites:
    def __init__(self):
        self.calls = []

    def put_family_name(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        raise AssertionError("preview must not write")


class FakeJournal(dict):
    def get(self, key):
        return self.getitem(key)

    def getitem(self, key):
        return dict.get(self, key)

    def put(self, key, value):
        self[key] = dict(value)

    def operation_lock(self):
        return nullcontext()


class FakeAudit:
    def __init__(self):
        self.events = {}

    def get(self, event_id):
        return self.events.get(event_id)

    def append(self, event):
        self.events[event.event_id] = event


def make_app(ids=("MLC123", "MLC456"), client=None):
    client = client or FakeClient(ids)
    app = copy_tool.ListingCopyCorrectionApplication(local=FakeLocal(ids), client=client,
        gate=object(), audit=object(), journal=object(), context=object())
    spec = {"schema_version": 1, "targets": [target(x) for x in ids],
            "desired": {"family_name": "New family", "description": "New copy"}}
    return app, client, spec


def test_preview_freezes_full_family_and_protected_attributes():
    app, _client, spec = make_app()
    manifest = app.preview(spec)
    assert manifest["family"]["family_id"] == "family-1"
    assert len(manifest["targets"]) == 2
    assert manifest["targets"][0]["before"]["protected"]["attributes"] == [
        {"id": "UNITS_PER_PACK", "value_name": "1"}]
    assert manifest["fingerprint"] == copy_tool.guards._manifest_fingerprint(manifest)


def test_preview_rejects_family_with_extra_remote_listing():
    client = FakeClient(("MLC123", "MLC456"))
    client.extra_family_item = True
    app, _, spec = make_app(client=client)
    with pytest.raises(CorrectionError, match="complete family"):
        app.preview(spec)


def test_preview_rejects_remote_owner_mismatch():
    client = FakeClient(("MLC123", "MLC456"))
    client.seller_override = True
    app, _, spec = make_app(client=client)
    with pytest.raises(CorrectionError, match="ownership"):
        app.preview(spec)


def test_family_name_adapter_sends_only_allowlisted_field():
    class Transport:
        def __init__(self):
            self.call = None

        def _request_json(self, method, path, **kwargs):
            self.call = (method, path, kwargs)
            return {"family_id": "family-1"}

    transport = Transport()
    client = MeliFamilyClient(transport)
    client.put_family_name("family-1", "New family", credential_ref="fake")
    assert transport.call[0:2] == ("PUT", "/user-products-families/family-1")
    assert transport.call[2]["body_doc"] == {"family_name": "New family"}
    with pytest.raises(CorrectionError):
        client.put_family_name("family-1", "", credential_ref="fake")


def make_writable_app(client, *, gate=None, context=None):
    from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role

    class Gate:
        def require_write_allowed(self, context, operation):
            assert operation == "channel.write"

    app_context = context or ExecutionContext(actor="synthetic-admin", source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN))
    return copy_tool.ListingCopyCorrectionApplication(local=FakeLocal(client.item_ids), client=client,
        gate=gate or Gate(), audit=FakeAudit(), journal=FakeJournal(), context=app_context)


def test_apply_rejects_protected_drift_before_any_write():
    app, client, spec = make_app()
    manifest = app.preview(spec)
    client.items["MLC123"]["price"] = 101
    writable = make_writable_app(client)
    with pytest.raises(CorrectionError, match="changed after preview"):
        writable.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert client.family_puts == client.description_puts == 0


def test_unknown_family_response_is_reconciled_without_duplicate_family_put():
    app, client, spec = make_app()
    manifest = app.preview(spec)
    client.raise_after_family_write = True
    writable = make_writable_app(client)
    with pytest.raises(CorrectionError, match="no resend"):
        writable.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    reconciled = writable.reconcile(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert reconciled["status"] == "ready_to_resume"
    assert client.family_puts == 1 and client.description_puts == 0
    result = writable.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert client.family_puts == 1
    assert client.description_puts == 2
    assert result["status"] == "pending_propagation"


def test_unknown_description_is_reconciled_without_duplicate_put():
    app, client, spec = make_app()
    manifest = app.preview(spec)
    client.raise_after_description_write = True
    writable = make_writable_app(client)
    with pytest.raises(CorrectionError, match="no resend"):
        writable.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    reconciled = writable.reconcile(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert reconciled["status"] == "ready_to_resume"
    result = writable.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert client.family_puts == 1
    assert client.description_puts == 2
    assert result["status"] == "pending_propagation"


def test_successful_12_listing_apply_and_replay_are_idempotent():
    ids = tuple(f"MLC{100 + i}" for i in range(12))
    app, client, spec = make_app(ids)
    client.propagate_family_name = True
    manifest = app.preview(spec)
    writable = make_writable_app(client)
    result = writable.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert result["status"] == "completed"
    assert client.family_puts == 1 and client.description_puts == 12
    replay = writable.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert replay["status"] == "completed"
    assert client.family_puts == 1 and client.description_puts == 12


def test_pending_family_propagation_completes_by_read_only_reconcile():
    app, client, spec = make_app()
    manifest = app.preview(spec)
    writable = make_writable_app(client)
    result = writable.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert result["status"] == "pending_propagation"
    counts = (client.family_puts, client.description_puts)
    for item in client.items.values():
        item["family_name"] = "New family"
    reconciled = writable.reconcile(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert reconciled["status"] == "completed"
    assert (client.family_puts, client.description_puts) == counts


def test_write_gate_and_non_admin_stop_without_remote_writes():
    from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role

    app, client, spec = make_app()
    manifest = app.preview(spec)

    class DenyGate:
        def require_write_allowed(self, context, operation):
            raise CorrectionError("maintenance gate denied")

    denied = make_writable_app(client, gate=DenyGate())
    with pytest.raises(CorrectionError, match="maintenance gate"):
        denied.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    viewer = ExecutionContext(actor="synthetic-viewer", source=Source.CLI,
        capabilities=capabilities_for_role(Role.VIEWER))
    non_admin = make_writable_app(client, context=viewer)
    with pytest.raises(CorrectionError, match="Admin"):
        non_admin.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert client.family_puts == client.description_puts == 0
