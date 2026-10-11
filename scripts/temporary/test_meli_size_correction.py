from __future__ import annotations

import copy
from contextlib import nullcontext
from enum import Enum
from types import SimpleNamespace

import pytest

from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from scripts.temporary import meli_size_correction as tool
from scripts.temporary.meli_material_correction import CorrectionError


class Value(Enum):
    MERCADO = "mercado_libre"
    ENABLED = "enabled"
    ACTIVE = "active"


def target(item_id: str) -> dict[str, str]:
    return {"account_key": "synthetic-account", "listing_key": f"listing-{item_id}",
            "product_key": "synthetic-product", "revision_id": "rev-1", "item_id": item_id}


class FakeLocal:
    def __init__(self, ids):
        self.ids = set(ids)
        self.revision = "rev-1"

    def read_target(self, row):
        return {"account": SimpleNamespace(channel=Value.MERCADO, status=Value.ENABLED,
                    channel_account_key="synthetic-account", credential_ref="synthetic-ref"),
                "listing": SimpleNamespace(listing_key=row["listing_key"],
                    channel_account_key="synthetic-account", product_key="synthetic-product",
                    external_listing_id=row["item_id"], lifecycle_status=Value.ACTIVE),
                "latest_revision_id": self.revision}


def attr(aid, value):
    return {"id": aid, "value_id": None, "value_name": value}


class FakeClient:
    def __init__(self, ids):
        self.ids = list(ids)
        self.items = {}
        self.descriptions = {}
        self.puts = []
        self.family_extra = False
        self.item_extra = False
        self.seller_override = None
        self.timeout_after_put = False
        self.protected_change_after_put = False
        self.chart = {"id": "90001", "seller_id": "7", "names": {"MLC": "synthetic chart"}, "domain_id": "UNDERPANTS",
            "type": "SPECIFIC", "conversion_type": "manual", "template_id": "template-1", "attributes": [
                {"id": "BRAND", "values": [{"id": "brand-1", "name": "Marca"}]},
                {"id": "GENDER", "values": [{"id": "gender-1", "name": "Mujer"}]},
            ], "rows": [
                {"id": "1", "validate_row": True, "attributes": [
                    {"id": "SIZE", "values": [{"name": "Única"}]},
                    {"id": "HIP_CIRCUMFERENCE_FROM", "values": [{"name": "92 cm", "struct": {"number": 92, "unit": "cm"}}]}]},
                {"id": "2", "validate_row": True, "attributes": [
                    {"id": "SIZE", "values": [{"name": "XL"}]},
                    {"id": "HIP_CIRCUMFERENCE_FROM", "values": [{"name": "102 cm", "struct": {"number": 102, "unit": "cm"}}]}]},
            ]}
        for ix, item_id in enumerate(self.ids):
            self.items[item_id] = {"id": item_id, "seller_id": 7, "site_id": "MLC",
                "domain_id": "MLC-UNDERPANTS", "user_product_id": f"up-{ix}", "family_id": "family-1",
                "status": "active", "title": f"Calzón XL {ix}", "family_name": "Calzón XL",
                "tags": ["user_product_listing", "good_quality_thumbnail"], "price": 5990, "currency_id": "CLP",
                "available_quantity": 3, "seller_custom_field": f"SKU-{ix}",
                "pictures": [{"id": f"picture-{ix}"}], "variations": [], "category_id": "MLC6428",
                "attributes": [attr("BRAND", "Marca"), attr("GENDER", "Mujer"), attr("COLOR", "Negro"),
                    attr("SELLER_SKU", f"SKU-{ix}"), attr("SIZE", "XL"), attr("SIZE_GRID_ID", "89999"),
                    attr("SIZE_GRID_ROW_ID", "89999:2")]}
            self.descriptions[item_id] = {"plain_text": f"Descripción intacta {ix}"}

    def get_current_user(self, *, credential_ref):
        return {"id": 8 if self.seller_override else 7}

    def get_item(self, item_id, *, credential_ref):
        item = copy.deepcopy(self.items[item_id])
        if self.seller_override:
            item["seller_id"] = 9
        return item

    def get_item_description(self, item_id, *, credential_ref):
        return copy.deepcopy(self.descriptions[item_id])

    def get_family(self, family_id, *, credential_ref):
        return {"family_id": "family-1", "user_id": 7, "domain_id": "MLC-UNDERPANTS",
                "family_name": "Calzón XL", "attributes": [{"id": "PARENT_PK", "values": [{"name": "Calzón"}]}]}

    def get_family_user_products(self, family_id, *, credential_ref):
        ids = [self.items[item_id]["user_product_id"] for item_id in self.ids]
        if self.family_extra:
            ids.append("up-unauthorized")
        return {"user_products_ids": ids}

    def get_inventory_user_product_items(self, seller_id, user_product_id, *, credential_ref):
        ids = [item_id for item_id in self.ids if self.items[item_id]["user_product_id"] == user_product_id]
        if self.item_extra:
            ids.append("MLC-UNAUTHORIZED")
        return {"paging": {"total": len(ids)}, "results": ids}

    def get_size_chart(self, grid_id, *, credential_ref):
        chart = copy.deepcopy(self.chart)
        if str(grid_id) != chart["id"]:
            raise AssertionError("unexpected chart lookup")
        return chart

    def put_item(self, item_id, payload_doc, *, credential_ref):
        assert set(payload_doc) == {"attributes"}
        assert {a["id"] for a in payload_doc["attributes"]} == tool.SIZE_FIELDS
        self.puts.append((item_id, copy.deepcopy(payload_doc)))
        current = self.items[item_id]["attributes"]
        replacement = {x["id"]: x for x in payload_doc["attributes"]}
        self.items[item_id]["attributes"] = [replacement.get(x["id"], x) for x in current]
        if self.protected_change_after_put:
            self.items[item_id]["price"] += 1
            self.protected_change_after_put = False
        if self.timeout_after_put:
            self.timeout_after_put = False
            raise TimeoutError("synthetic lost response")
        return {"id": item_id}


class FakeJournal(dict):
    def operation_lock(self):
        return nullcontext()

    def put(self, key, value):
        self[key] = copy.deepcopy(value)


class FakeAudit:
    def __init__(self):
        self.events = {}

    def get(self, event_id):
        return self.events.get(event_id)

    def append(self, event):
        self.events[event.event_id] = event


class Gate:
    def __init__(self, reject=False):
        self.reject = reject
        self.calls = 0

    def require_write_allowed(self, context, operation):
        self.calls += 1
        assert operation == "channel.write"
        if self.reject:
            raise CorrectionError("synthetic maintenance gate refusal")


def make_app(client=None, *, gate=None):
    ids = tuple(f"MLC{i}" for i in range(101, 107))
    client = client or FakeClient(ids)
    local = FakeLocal(ids)
    context = ExecutionContext(actor="synthetic-admin", source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN))
    app = tool.SizeCorrectionApplication(local=local, client=client, gate=gate or Gate(),
        audit=FakeAudit(), journal=FakeJournal(), context=context)
    spec = {"schema_version": 1, "targets": [target(item_id) for item_id in ids],
        "desired": {"size": "Única", "grid_id": "90001", "row_id": "1"}}
    return app, client, local, spec


def test_preview_and_apply_size_only_for_complete_family():
    app, client, _local, spec = make_app()
    manifest = app.preview(spec)
    assert manifest["desired"]["row_id"] == "90001:1"
    result = app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert result["status"] == "completed"
    assert len(client.puts) == 6
    assert all(set(payload) == {"attributes"} for _, payload in client.puts)
    for item in client.items.values():
        values = {a["id"]: a.get("value_name") for a in item["attributes"]}
        assert values["SIZE"] == "Única"
        assert values["SIZE_GRID_ID"] == "90001"
        assert values["SIZE_GRID_ROW_ID"] == "90001:1"
        assert values["COLOR"] == "Negro" and item["price"] == 5990 and item["available_quantity"] == 3
    app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert len(client.puts) == 6


def test_foreign_seller_and_revision_drift_are_rejected_without_writes():
    app, client, _local, spec = make_app()
    client.seller_override = True
    with pytest.raises(CorrectionError, match="ownership"):
        app.preview(spec)
    client.seller_override = None
    manifest = app.preview(spec)
    app2, client2, local2, _ = make_app(client=client)
    manifest = app2.preview(spec)
    local2.revision = "rev-2"
    with pytest.raises(CorrectionError, match="revision"):
        app2.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert not client.puts


def test_chart_row_or_domain_mismatch_fails_closed():
    app, client, _local, spec = make_app()
    client.chart["domain_id"] = "SHOES"
    with pytest.raises(CorrectionError, match="site and domain"):
        app.preview(spec)
    client.chart["domain_id"] = "UNDERPANTS"
    client.chart["rows"][0]["attributes"][0]["values"][0]["name"] = "XL"
    with pytest.raises(CorrectionError, match="does not match"):
        app.preview(spec)
    assert not client.puts


def test_family_expansion_and_item_membership_expansion_are_rejected():
    app, client, _local, spec = make_app()
    client.family_extra = True
    with pytest.raises(CorrectionError, match="family membership"):
        app.preview(spec)
    client.family_extra = False
    client.item_extra = True
    with pytest.raises(CorrectionError, match="associated items"):
        app.preview(spec)
    assert not client.puts


def test_protected_field_change_after_put_stops_unknown_without_next_target():
    app, client, _local, spec = make_app()
    manifest = app.preview(spec)
    client.protected_change_after_put = True
    with pytest.raises(CorrectionError, match="unknown"):
        app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert len(client.puts) == 1


def test_timeout_is_unknown_reconcile_does_not_resend_and_replay_is_safe():
    app, client, _local, spec = make_app()
    manifest = app.preview(spec)
    client.timeout_after_put = True
    with pytest.raises(CorrectionError, match="no resend"):
        app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert len(client.puts) == 1
    reconciled = app.reconcile(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert reconciled["status"] == "ready_to_resume"
    app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert len(client.puts) == 6
    app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert len(client.puts) == 6


def test_maintenance_gate_refusal_prevents_remote_write():
    app, client, _local, spec = make_app(gate=Gate(reject=True))
    manifest = app.preview(spec)
    with pytest.raises(CorrectionError, match="gate refusal"):
        app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert not client.puts


def test_apply_ignores_tag_order_and_only_chart_transient_metadata():
    app, client, _local, spec = make_app()
    manifest = app.preview(spec)
    for item in client.items.values():
        item["tags"].reverse()
    client.chart["conversion_type"] = "automatic"
    client.chart.pop("template_id")
    for row in client.chart["rows"]:
        row.pop("validate_row")
    result = app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert result["status"] == "completed"
    assert len(client.puts) == 6


def test_duplicate_or_invalid_tags_rejected_and_measurement_drift_still_blocks():
    app, client, _local, spec = make_app()
    first = next(iter(client.items.values()))
    first["tags"] = ["user_product_listing", "user_product_listing"]
    with pytest.raises(CorrectionError, match="User Product listing"):
        app.preview(spec)
    first["tags"] = ["user_product_listing", "bad tag"]
    with pytest.raises(CorrectionError, match="User Product listing"):
        app.preview(spec)
    first["tags"] = ["user_product_listing", "good_quality_thumbnail"]
    manifest = app.preview(spec)
    client.chart["rows"][0]["attributes"][1]["values"][0]["struct"]["number"] = 93
    with pytest.raises(CorrectionError, match="changed after preview"):
        app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert not client.puts


def test_readback_attribute_reordering_reconciles_without_resending():
    app, client, _local, spec = make_app()
    manifest = app.preview(spec)
    original_put = client.put_item
    def reordered_put(item_id, payload, *, credential_ref):
        result = original_put(item_id, payload, credential_ref=credential_ref)
        client.items[item_id]["attributes"].reverse()
        return result
    client.put_item = reordered_put
    result = app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert result["status"] == "completed"
    assert len(client.puts) == 6
    assert app.reconcile(manifest, confirmed_fingerprint=manifest["fingerprint"])["status"] == "completed"
    assert len(client.puts) == 6
