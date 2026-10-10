from __future__ import annotations

from types import SimpleNamespace
import copy

import pytest

from scripts.temporary.meli_material_correction import MaterialCorrectionApplication, Target


class Local:
    def read_target(self, target):
        account = SimpleNamespace(channel=SimpleNamespace(value="mercado_libre"),
            status=SimpleNamespace(value="enabled"), channel_account_key=target["account_key"],
            credential_ref="synthetic-ref")
        listing = SimpleNamespace(listing_key=target["listing_key"],
            channel_account_key=target["account_key"], product_key=target["product_key"],
            external_listing_id=target["item_id"], lifecycle_status=SimpleNamespace(value="active"))
        return {"account": account, "listing": listing, "latest_revision_id": target["revision_id"]}


class FakeClient:
    def __init__(self):
        self.items = {}
        self.descriptions = {}
        self.puts = []
        self.timeout_after_item_put = False
        self.extra_associated_item = False
        self.extra_associated_after_read = None
        self.association_reads = 0
        self.change_protected_field_after_put = False
        self.drift_title_after_description_for = None
        self.raise_item_failure = None
        self.item_put_attempts = 0
        self.family = {"family_id": "70001", "user_id": 7, "domain_id": "MLC-BELT",
            "family_name": "Cinturón Hombre Cuero Sintético",
            "attributes": [{"id": "MATERIAL", "values": [{"name": "Piel sintética"}]},
                {"id": "COLOR", "values": [{"name": "Negro"}]}]}
        self.family_puts = []
        self.raise_family_after_apply = False
        self.extra_family_member = False
        self.propagate_family_to_items = True

    def add(self, item_id, up_id, material, family, title, description):
        self.items[item_id] = {"id": item_id, "seller_id": 7, "user_product_id": up_id,
            "family_id": "70001",
            "status": "active", "title": title, "family_name": family,
            "attributes": [{"id": "MATERIAL", "value_name": material}, {"id": "COLOR", "value_name": "Negro"}],
            "price": 100, "currency_id": "CLP", "available_quantity": 2,
            "pictures": [{"id": "pic-1"}], "variations": [], "category_id": "MLC123"}
        self.descriptions[item_id] = {"plain_text": description}

    def get_current_user(self, *, credential_ref):
        return {"id": 7}

    def get_item(self, item_id, *, credential_ref):
        return dict(self.items[item_id])

    def get_item_description(self, item_id, *, credential_ref):
        return dict(self.descriptions[item_id])

    def get_inventory_user_product_items(self, seller_id, user_product_id, *, credential_ref):
        self.association_reads += 1
        ids = [item_id for item_id, item in self.items.items() if item["user_product_id"] == user_product_id]
        if self.extra_associated_item or (self.extra_associated_after_read is not None
                                          and self.association_reads >= self.extra_associated_after_read):
            ids.append("MLC-UNAUTHORIZED")
        return {"paging": {"total": len(ids)}, "results": ids}

    def put_item(self, item_id, payload_doc, *, credential_ref):
        self.item_put_attempts += 1
        self.puts.append(("item", item_id, payload_doc))
        if self.raise_item_failure is not None:
            failure, self.raise_item_failure = self.raise_item_failure, None
            raise failure
        item = self.items[item_id]
        assert set(payload_doc) <= {"attributes", "family_name", "title"}
        if "attributes" in payload_doc:
            assert len(payload_doc["attributes"]) == 1 and payload_doc["attributes"][0]["id"] == "MATERIAL"
            ix = next(i for i, attr in enumerate(item["attributes"]) if attr["id"] == "MATERIAL")
            item["attributes"][ix] = payload_doc["attributes"][0]
        if "family_name" in payload_doc:
            item["family_name"] = payload_doc["family_name"]
            item["title"] = payload_doc["family_name"] + " Negro Único"
        if "title" in payload_doc:
            item["title"] = payload_doc["title"]
        if self.change_protected_field_after_put:
            item["price"] = 101
            self.change_protected_field_after_put = False
        if self.timeout_after_item_put:
            self.timeout_after_item_put = False
            raise TimeoutError("synthetic timeout")
        return {"id": item_id}

    def put_item_description(self, item_id, payload_doc, *, credential_ref):
        self.puts.append(("description", item_id, payload_doc))
        assert set(payload_doc) == {"plain_text"}
        self.descriptions[item_id] = dict(payload_doc)
        if self.drift_title_after_description_for == item_id:
            self.items[item_id]["title"] += " altered"
        return {"item_id": item_id}

    def get_family(self, family_id, *, credential_ref):
        assert str(family_id) == self.family["family_id"]
        return copy.deepcopy(self.family)

    def get_family_user_products(self, family_id, *, credential_ref):
        ids = [item["user_product_id"] for item in self.items.values() if item["family_id"] == str(family_id)]
        if self.extra_family_member:
            ids.append("UP-UNAUTHORIZED")
        return {"user_products_ids": ids}

    def put_family(self, family_id, payload_doc, *, credential_ref):
        self.family_puts.append((family_id, copy.deepcopy(payload_doc)))
        assert set(payload_doc) == {"family_name", "attributes"}
        assert payload_doc["attributes"] == [{"id": "MATERIAL", "values": [{"name": "Poliéster"}]}]
        self.family["family_name"] = payload_doc["family_name"]
        for attr in self.family["attributes"]:
            if attr["id"] == "MATERIAL":
                attr["values"] = payload_doc["attributes"][0]["values"]
        for item in self.items.values():
            if self.propagate_family_to_items and item["family_id"] == str(family_id):
                item["family_name"] = payload_doc["family_name"]
                item["title"] = payload_doc["family_name"] + " Negro Único"
                material = next(attr for attr in item["attributes"] if attr["id"] == "MATERIAL")
                material["value_name"] = "Poliéster"
        if self.raise_family_after_apply:
            self.raise_family_after_apply = False
            raise TimeoutError("synthetic family response loss")
        return {"family_id": str(family_id)}


class Gate:
    def __init__(self, allowed=True):
        self.allowed = allowed
        self.checks = 0

    def require_write_allowed(self, context, operation):
        self.checks += 1
        assert operation == "channel.write"
        if not self.allowed:
            raise RuntimeError("maintenance gate denied")


class Journal:
    def __init__(self):
        self.document = None
        self.locked = False

    class _Lock:
        def __init__(self, owner): self.owner = owner
        def __enter__(self):
            assert not self.owner.locked
            self.owner.locked = True
        def __exit__(self, *_): self.owner.locked = False

    def operation_lock(self): return self._Lock(self)
    def get(self, operation_id): return self.document
    def put(self, operation_id, document): self.document = dict(document)


class Audit:
    def __init__(self): self.events = {}
    def get(self, event_id): return self.events.get(event_id)
    def append(self, event): self.events[event.event_id] = event


class App(MaterialCorrectionApplication):
    def _audit_event(self, *, event_id, action, operation_id, status, target_ids, evidence):
        return SimpleNamespace(event_id=event_id, action=action, result=status, evidence=evidence)


def setup_app(gate=None):
    client = FakeClient()
    client.add("MLC1", "UP1", "Piel sintética", "Cinturón Hombre Cuero Sintético", "Cinturón Hombre Cuero Sintético Negro Único", "Cinturón de cuero sintético")
    client.add("MLC2", "UP2", "Piel sintética", "Cinturón Hombre Cuero Sintético", "Cinturón Hombre Cuero Sintético Negro Único", "Cinturón de cuero sintético")
    from commerce_ops.application.contracts import Capability, ExecutionContext, Source
    context = ExecutionContext(actor="synthetic-admin", source=Source.CLI,
        capabilities=frozenset({Capability.ADMIN}), request_id="synthetic-test")
    app = App(local=Local(), client=client, gate=gate or Gate(), audit=Audit(), journal=Journal(), context=context)
    spec = {"schema_version": 1, "targets": [
        {"account_key": "a1", "listing_key": "l1", "product_key": "p1", "revision_id": "r1", "item_id": "MLC1"},
        {"account_key": "a2", "listing_key": "l2", "product_key": "p2", "revision_id": "r2", "item_id": "MLC2"}]}
    return app, client, spec


def test_preview_is_read_only_and_captures_protected_projection():
    app, client, spec = setup_app()
    manifest = app.preview(spec)
    assert client.puts == []
    row = manifest["targets"][0]
    assert row["desired"]["material"] == "Poliéster"
    assert row["before"]["protected_projection"] == {
        "price": 100, "currency_id": "CLP", "available_quantity": 2,
        "picture_ids": ["pic-1"], "sku_variations": [],
        "other_attributes": [{"id": "COLOR", "value_name": "Negro"}], "category_id": "MLC123"}


def test_apply_uses_only_allowlisted_fields_and_is_idempotent():
    app, client, spec = setup_app()
    manifest = app.preview(spec)
    result = app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert result["status"] == "completed"
    assert all(set(payload) <= {"attributes", "family_name", "title", "plain_text"} for _, _, payload in client.puts)
    assert len(client.puts) == 4
    app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert len(client.puts) == 4


def test_timeout_reconciles_without_resending_and_gate_blocks_writes():
    app, client, spec = setup_app()
    manifest = app.preview(spec)
    client.timeout_after_item_put = True
    result = app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert result["status"] == "completed"
    assert len([call for call in client.puts if call[0] == "item"]) == 2

    denied, denied_client, denied_spec = setup_app(Gate(allowed=False))
    denied_manifest = denied.preview(denied_spec)
    with pytest.raises(RuntimeError, match="gate denied"):
        denied.apply(denied_manifest, confirmed_fingerprint=denied_manifest["fingerprint"])
    assert denied_client.puts == []


def test_unapproved_fields_and_remote_drift_are_rejected():
    app, client, spec = setup_app()
    manifest = app.preview(spec)
    client.items["MLC1"]["price"] = 101
    with pytest.raises(Exception, match="state changed"):
        app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert client.puts == []

    # The actual request is constrained even when protected values are present.
    client.items["MLC1"]["price"] = 100
    app.journal.document = None
    manifest = app.preview(spec)
    app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert all("price" not in payload for _, _, payload in client.puts)


def test_apply_rejects_non_admin_context_and_tampered_desired_values():
    app, client, spec = setup_app()
    manifest = app.preview(spec)
    from commerce_ops.application.contracts import Capability, ExecutionContext, Source
    app.context = ExecutionContext(actor="synthetic-viewer", source=Source.CLI,
        capabilities=frozenset({Capability.READ}))
    with pytest.raises(Exception, match="Admin CLI"):
        app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert not client.puts

    app, client, spec = setup_app()
    manifest = app.preview(spec)
    manifest["targets"][0]["desired"]["material"] = "Copper"
    from scripts.temporary.meli_material_correction import _manifest_fingerprint
    manifest["fingerprint"] = _manifest_fingerprint(manifest)
    with pytest.raises(Exception, match="desired fields"):
        app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert not client.puts


def test_each_step_has_distinct_audit_and_up_scope_is_rechecked_before_send():
    app, client, spec = setup_app()
    manifest = app.preview(spec)
    client.extra_associated_item = True
    with pytest.raises(Exception, match="outside the authorized"):
        app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert not client.puts

    client.extra_associated_item = False
    app.journal.document = None
    manifest = app.preview(spec)
    client.extra_associated_after_read = client.association_reads + 3
    # Two calls verify the frozen preview during apply; the third is the pre-PUT check.
    with pytest.raises(Exception, match="outside the authorized"):
        app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert not client.puts
    client.extra_associated_after_read = None
    app.journal.document = None
    manifest = app.preview(spec)
    app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    item_events = [event_id for event_id in app.audit.events if ":item:" in event_id and "outcome" in event_id]
    assert len(item_events) >= 2 and len(item_events) == len(set(item_events))


def test_final_readback_reports_protected_drift_without_reverting_it():
    app, client, spec = setup_app()
    manifest = app.preview(spec)
    client.change_protected_field_after_put = True
    result = app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    changed = next(row for row in result["observed"] if row["item_id"] == "MLC1")
    assert changed["protected_projection_changed"] is True
    assert result["protected_changes"][0]["item_id"] == "MLC1"
    assert client.items["MLC1"]["price"] == 101
    assert all("price" not in payload for _, _, payload in client.puts)


def test_final_readback_failure_never_records_completed():
    app, client, spec = setup_app()
    manifest = app.preview(spec)
    client.drift_title_after_description_for = "MLC1"
    with pytest.raises(Exception, match="final remote item verification"):
        app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert app.journal.document["status"] != "completed"
    assert not any(event.action.endswith("finalized") and event.result == "completed"
                   for event in app.audit.events.values())


def test_real_audit_event_contract_accepts_fake_success_flow():
    from commerce_ops.application.contracts import Capability, ExecutionContext, Source
    client = FakeClient()
    client.add("MLC1", "UP1", "Piel sintética", "Cinturón Hombre Cuero Sintético", "Cinturón Hombre Cuero Sintético Negro Único", "Cinturón de cuero sintético")
    client.add("MLC2", "UP2", "Piel sintética", "Cinturón Hombre Cuero Sintético", "Cinturón Hombre Cuero Sintético Negro Único", "Cinturón de cuero sintético")
    audit, journal = Audit(), Journal()
    context = ExecutionContext(actor="synthetic-admin", source=Source.CLI,
        capabilities=frozenset({Capability.ADMIN}), request_id="audit-contract-test")
    app = MaterialCorrectionApplication(local=Local(), client=client, gate=Gate(),
        audit=audit, journal=journal, context=context)
    _, _, spec = setup_app()
    manifest = app.preview(spec)
    result = app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert result["status"] == "completed"
    assert audit.events


def test_unknown_http_failure_keeps_safe_codes_without_raw_response_body():
    from mercado_ops.adapters.v2.transport import HttpFailure
    app, client, spec = setup_app()
    manifest = app.preview(spec)
    secret_marker = "RAW_PRIVATE_RESPONSE_MARKER"
    body = ('{"error":"item_update_denied","message":"MATERIAL value rejected; Authorization: Bearer ' + secret_marker
            + '","cause":[{"code":"material_not_allowed","message":"' + secret_marker + '"}]}').encode()
    client.raise_item_failure = HttpFailure(400, body, method="PUT", endpoint="/items/MLC1")
    with pytest.raises(Exception, match="unknown; no resend"):
        app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    step = app.journal.document["steps"]["item:UP1"]
    assert step["status"] == "unknown"
    assert step["error"]["type"] == "HttpFailure" and step["error"]["status"] == 400
    assert step["error"]["error"] == "item_update_denied"
    assert step["error"]["cause_codes"] == ["material_not_allowed"]
    assert step["error"]["message"] == "MATERIAL value rejected; Authorization: [REDACTED]"
    assert step["error"]["body_format"] == "json" and step["error"]["body_length"] == len(body)
    assert secret_marker not in str(app.journal.document)
    assert secret_marker not in str([event.evidence for event in app.audit.events.values()])
    assert client.item_put_attempts == 1


def test_unknown_transport_failure_keeps_only_reason_token():
    from mercado_ops.adapters.v2.transport import TransportFailure, TransportFailureReason
    app, client, spec = setup_app()
    manifest = app.preview(spec)
    secret_marker = "RAW_TRANSPORT_MESSAGE_MARKER"
    client.raise_item_failure = TransportFailure(TransportFailureReason.TIMEOUT, secret_marker)
    with pytest.raises(Exception, match="unknown; no resend"):
        app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    step = app.journal.document["steps"]["item:UP1"]
    assert step["status"] == "unknown"
    assert step["error"] == {"type": "TransportFailure", "reason": "timeout"}
    assert secret_marker not in str(app.journal.document)
    assert secret_marker not in str([event.evidence for event in app.audit.events.values()])
    assert client.item_put_attempts == 1


def test_family_preview_and_apply_use_one_narrow_family_put_then_two_descriptions():
    app, client, spec = setup_app()
    manifest = app.family_preview(spec)
    assert manifest["operation"] == "channel.meli-family-material-correction"
    assert manifest["family"]["family_id"] == "70001"
    assert set(manifest["family"]["user_product_ids"]) == {"UP1", "UP2"}
    result = app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert result["status"] == "completed"
    assert result["family"]["family_id"] == "70001"
    assert set(result["family"]["user_product_ids"]) == {"UP1", "UP2"}
    assert len(client.family_puts) == 1
    assert len([row for row in client.puts if row[0] == "description"]) == 2
    assert not [row for row in client.puts if row[0] == "item"]
    assert client.family_puts[0][1] == {
        "family_name": "Cinturón Hombre Poliéster",
        "attributes": [{"id": "MATERIAL", "values": [{"name": "Poliéster"}]}]}


def test_family_membership_and_gate_block_before_family_put():
    app, client, spec = setup_app()
    client.extra_family_member = True
    with pytest.raises(Exception, match="membership differs"):
        app.family_preview(spec)
    client.extra_family_member = False
    manifest = app.family_preview(spec)
    client.family["user_id"] = 8
    with pytest.raises(Exception, match="owner"):
        app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert not client.family_puts

    app, client, spec = setup_app(Gate(allowed=False))
    manifest = app.family_preview(spec)
    with pytest.raises(RuntimeError, match="gate denied"):
        app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert not client.family_puts


def test_family_timeout_reconciles_by_get_without_second_put():
    app, client, spec = setup_app()
    manifest = app.family_preview(spec)
    client.raise_family_after_apply = True
    result = app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert result["status"] == "completed"
    assert len(client.family_puts) == 1
    assert app.journal.document["steps"]["family:70001"]["status"] == "reconciled"


def test_family_async_item_mismatch_stays_unknown_without_completed_record():
    app, client, spec = setup_app()
    manifest = app.family_preview(spec)
    client.propagate_family_to_items = False
    with pytest.raises(Exception, match="not yet consistent"):
        app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert len(client.family_puts) == 1
    assert app.journal.document["steps"]["family:70001"]["status"] == "unknown"
    assert not [row for row in client.puts if row[0] == "description"]
    assert not any(event.action.endswith("finalized") and event.result == "completed"
                   for event in app.audit.events.values())


def test_family_flow_uses_real_audit_contract():
    from commerce_ops.application.contracts import Capability, ExecutionContext, Source
    client = FakeClient()
    client.add("MLC1", "UP1", "Piel sintética", "Cinturón Hombre Cuero Sintético", "Cinturón Hombre Cuero Sintético Negro Único", "Cinturón de cuero sintético")
    client.add("MLC2", "UP2", "Piel sintética", "Cinturón Hombre Cuero Sintético", "Cinturón Hombre Cuero Sintético Negro Único", "Cinturón de cuero sintético")
    audit, journal = Audit(), Journal()
    context = ExecutionContext(actor="synthetic-admin", source=Source.CLI,
        capabilities=frozenset({Capability.ADMIN}), request_id="family-audit-test")
    app = MaterialCorrectionApplication(local=Local(), client=client, gate=Gate(),
        audit=audit, journal=journal, context=context)
    _, _, spec = setup_app()
    manifest = app.family_preview(spec)
    app.apply(manifest, confirmed_fingerprint=manifest["fingerprint"])
    assert audit.events
    family_events = [event for event in audit.events.values() if ":family:" in event.event_id]
    assert family_events
