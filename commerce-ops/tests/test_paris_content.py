from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from datetime import datetime, timezone

import pytest

from commerce_ops.application.channel.paris_content import _patch, _local_binding_fingerprint
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError
from commerce_ops.application.channel.paris_content import ParisContentService
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import NotFoundError, PermissionDeniedError


def snapshot(variants=16):
    return {
        "product": {
            "id": "p-1", "name": "Old title", "sellerSku": "seller-family",
            "family": {"id": "family-1"}, "category": {"id": "category-1"},
            "attributes": [
                {"id": "description", "value": "Original description"},
                {"id": "material", "value": "cotton-id", "optionId": "cotton-id"},
                {"id": "unknown", "value": "opaque"},
            ],
            "variants": [
                {"id": f"v-{index}", "skuSeller": f"SKU-{index}", "status": "Enabled",
                 "attributes": [{"id": "color", "value": "black-id", "optionId": "black-id"},
                                {"id": "size", "value": f"size-{index}"}],
                 "medias": [{"position": 1, "src": f"https://img.invalid/{index}.jpg", "name": f"image-{index}"}]}
                for index in range(variants)
            ],
        },
        "schema": {
            "product": [
                {"id": "description", "type": "text", "editable": True, "options": []},
                {"id": "material", "type": "LIST", "editable": True,
                 "options": [{"id": "cotton-id", "label": "Cotton"}, {"id": "linen-id", "label": "Linen"}]},
                {"id": "unknown", "type": None, "editable": False, "options": [], "reason": "unsupported_or_incomplete_schema"},
            ],
            "variant": [
                {"id": "color", "type": "LIST", "editable": True,
                 "options": [{"id": "black-id", "label": "Black"}, {"id": "blue-id", "label": "Blue"}]},
                {"id": "size", "type": "text", "editable": True, "options": []},
            ],
        },
    }


def test_full_patch_preserves_all_variants_and_non_target_content():
    current = snapshot()
    before = deepcopy(current["product"])
    doc, diff = _patch(current, {
        "title": "New title",
        "product_attributes": {"description": {"text": "Revised description"}, "material": {"option_id": "linen-id"}},
        "variants": [{"variant_id": "v-3", "attributes": {"color": {"option_id": "blue-id"}}}],
    })
    assert len(doc["variants"]) == 16
    assert doc["product"]["name"] == "New title"
    assert doc["product"]["attributes"][1] == {"id": "material", "value": "linen-id"}
    assert doc["product"]["attributes"][2] == {"id": "unknown", "value": "opaque"}
    assert doc["variants"][3]["attributes"][0]["value"] == "blue-id"
    assert doc["variants"][3]["medias"] == [{"position": 1, "src": "https://img.invalid/3.jpg", "name": "image-3"}]
    assert doc["variants"][3]["status"] == "Enabled"
    assert doc["variants"][2] == {
        "skuSeller": "SKU-2", "status": "Enabled",
        "attributes": [{"id": "color", "value": "black-id"}, {"id": "size", "value": "size-2"}],
        "medias": [{"position": 1, "src": "https://img.invalid/2.jpg", "name": "image-2"}],
    }
    assert len(diff) == 4
    assert current["product"] == before


def test_bff_transport_rejects_enum_edits_and_preserves_real_text_and_enum_shapes(tmp_path):
    service, _legacy, gateway, _db = _integrated_service(tmp_path)
    read = service.read(_admin_context(), "acct", "listing-1")
    with pytest.raises(InvalidStateError) as error:
        service.preview(_admin_context("preview-enum"), "acct", "listing-1",
            expected_remote_fingerprint=read["remote_fingerprint"], expected_schema_fingerprint=read["schema_fingerprint"],
            reason="Enum change", changes={"product_attributes": {"color": {"option_id": "option-blue"}}})
    assert error.value.details["reason"] == "bff_enum_update_unsupported"

    plan = service.preview(_admin_context("preview-text-shape"), "acct", "listing-1",
        expected_remote_fingerprint=read["remote_fingerprint"], expected_schema_fingerprint=read["schema_fingerprint"],
        reason="Text change", changes={"product_attributes": {"5682e0f6-0c29-11ec-a00e-0242ac140002": {"text": "New text"}}})
    attrs = plan["rows"][0]["after"]
    assert attrs[0]["after"] == "New text"
    result = service.confirm(_admin_context("confirm-text-shape"), "acct", plan["plan_id"], expected_version=1)
    assert result["rows"][0]["status"] == "SUCCEEDED"
    written = gateway.last_bff_document["product"]["attributes"]
    assert written[0] == {"id": "color", "name": "Color", "value": "Black", "optionId": "option-black", "optionName": "Black"}
    assert written[1] == {"id": "5682e0f6-0c29-11ec-a00e-0242ac140002", "name": "Descripción", "value": "New text"}


@pytest.mark.parametrize("changes", [
    {"unexpected": "x"},
    {"title": None},
    {"product_attributes": {"unknown": {"text": "no"}}},
    {"product_attributes": {"unknown": {"option_id": "x"}}},
    {"product_attributes": {"material": {"option_id": "outside-family"}}},
    {"product_attributes": {"description": {"text": ""}}},
    {"product_attributes": {"description": {"text": "   "}}},
    {"product_attributes": {"description": {"text": "x", "option_id": "x"}}},
    {"variants": [{"variant_id": "v-0", "attributes": {"color": {"option_id": "not-an-option"}}}]},
    {"variants": [{"variant_id": "missing", "attributes": {"color": {"option_id": "black-id"}}}]},
    {"variants": [{"variant_id": "v-0", "attributes": {"unknown": {"text": "x"}}}]},
])
def test_invalid_or_unknown_content_changes_fail_closed(changes):
    with pytest.raises(InvalidArgumentError):
        _patch(snapshot(), changes)


def test_read_projection_accepts_no_changes_and_empty_option_id_preserves_value():
    current = snapshot(1)
    current["product"]["attributes"][2]["optionId"] = ""
    current["product"]["attributes"][2]["value"] = "legacy-value"
    doc, diff = _patch(current, require_changes=False)
    assert doc["product"]["attributes"][2]["value"] == "legacy-value"
    assert diff == []


@pytest.mark.parametrize("remote, expected", [("ENABLED", "Enabled"), ("disabled", "Disabled"), ("Disabled", "Disabled")])
def test_variant_status_is_case_normalized_in_full_patch_and_read_projection(remote, expected):
    from commerce_ops.application.channel.paris_content import ParisContentService

    current = snapshot(1)
    current["product"]["variants"][0]["status"] = remote
    document, _ = _patch(current, {"title": "Changed title"})
    assert document["variants"][0]["status"] == expected
    assert ParisContentService._read_variants(current["product"]["variants"], current["schema"]["variant"])[0]["status"] == expected


def test_unknown_variant_status_still_blocks_full_patch():
    current = snapshot(1)
    current["product"]["variants"][0]["status"] = "SUSPENDED"
    with pytest.raises(InvalidStateError) as error:
        _patch(current, {"title": "Changed title"})
    assert error.value.details["reason"] == "variant_status_invalid"


def test_non_target_list_label_without_provable_option_identity_blocks_full_patch():
    current = snapshot(1)
    current["product"]["attributes"][1].pop("optionId")
    current["product"]["attributes"][1]["value"] = "Linen"
    with pytest.raises(Exception) as error:
        _patch(current, {"title": "Changed title"})
    assert error.value.details["reason"] == "remote_option_identity_missing"


def test_local_binding_fingerprint_tracks_product_and_physical_sku_mapping():
    member_row = {"member_key": "m1", "product_key": "p1", "variant_key": "v1", "internal_sku": "SKU-A",
                  "seller_sku": "REMOTE-SKU", "external_variant_id": "remote-1"}
    member = SimpleNamespace(external_variant_id="remote-1", effective_seller_sku="REMOTE-SKU",
                             to_public=lambda: dict(member_row))
    listing = SimpleNamespace(channel_account_key="acct", listing_key="listing", external_listing_id="remote-p",
                              members=(member,))
    first = _local_binding_fingerprint(listing)
    member_row["product_key"] = "p2"
    member_row["internal_sku"] = "SKU-B"
    assert _local_binding_fingerprint(listing) != first


def _integrated_service(tmp_path, *, gateway=None, gate=None, legacy_bff=True):
    from test_paris_description_update import make_sqlite_service, ATTR_ID

    tmp_path.mkdir(parents=True, exist_ok=True)
    legacy, legacy_gateway, db = make_sqlite_service(tmp_path, gateway)
    gateway = gateway or legacy_gateway
    listing = legacy._query.get_listing(None, "acct", "listing-1")
    member = listing.members[0]
    member.effective_seller_sku = "SKU-OS"
    member.to_public = lambda: {"member_key": "member-1", "product_key": member.product_key,
                                "variant_key": "variant-key", "internal_sku": member.internal_sku,
                                "seller_sku": "SKU-OS", "external_variant_id": "variant-1"}
    gateway.current["variants"][0]["status"] = "Enabled"
    gateway.current["attributes"][0].update(name="Color", optionName="Black")
    def content_read(account, listing):
        gateway.reads += 1
        bff_attrs = [{"id": item["id"], "name": item.get("name", "Attribute"), "value": item["value"],
                      **({"optionId": item["optionId"], "optionName": item.get("optionName", "Option")}
                         if item.get("optionId") else {})} for item in gateway.current["attributes"]]
        bff_variants = [{"id": item["id"], "sku": item.get("sku", "remote-sku"), "skuSeller": item["skuSeller"],
                         "status": item.get("status", "ENABLED"), "attributes": [
                             {"id": attr["id"], "name": attr.get("name", "Attribute"), "value": attr["value"],
                              **({"optionId": attr["optionId"], "optionName": attr.get("optionName", "Option")}
                                 if attr.get("optionId") else {})} for attr in item["attributes"]],
                         "prices": [{"id": "price", "value": 123}],
                         "medias": deepcopy(item["medias"])} for item in gateway.current["variants"]]
        bff_document = {"product": {"id": gateway.current["id"], "name": gateway.current["name"],
            "sellerSku": gateway.current["sellerSku"], "familyId": gateway.current["family"]["id"],
            "category": gateway.current["category"]["id"], "attributes": bff_attrs,
            "publish": {"channel": [{"variantSku": "remote-sku", "publish": False, "allowEvent": False}]},
            "schPublish": {"channel": []}}, "variants": bff_variants}
        return {"product": deepcopy(gateway.current),
        "schema": {"product": [
            {"id": "color", "name": "Color", "type": "LIST", "editable": True,
             "options": [{"id": "option-black", "label": "Black"}, {"id": "option-blue", "label": "Blue"}]},
            {"id": ATTR_ID, "name": "Description", "type": "text", "editable": True, "options": [], "max_length": 12000},
        ], "variant": [{"id": "size", "name": "Size", "type": "LIST", "editable": True,
                        "options": [{"id": "size-os", "label": "One size"}]}]},
        "transport": "bff", "bff_document": bff_document,
        "bff_fingerprint": __import__("hashlib").sha256(__import__("json").dumps(
            bff_document, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest(),
        }
    def content_verify(account, listing, document, old_snapshot):
        product = gateway.current
        attrs = [{"id": item["id"], "value": item.get("optionId") or item["value"]} for item in product["attributes"]]
        variants = []
        for variant in product["variants"]:
            attrs_v = [{"id": item["id"], "value": item.get("optionId") or item["value"]} for item in variant["attributes"]]
            media = [{"position": item["position"], "src": item["src"], **({"name": item["name"]} if "name" in item else {})} for item in variant["medias"]]
            item = {"skuSeller": variant["skuSeller"], "attributes": attrs_v, "medias": media}
            if variant.get("status") is not None: item["status"] = variant["status"]
            variants.append(item)
        observed = {"product": {"name": product["name"], "sellerSku": product["sellerSku"],
                    "familyId": product["family"]["id"], "attributes": attrs, "category": product["category"]["id"]},
                    "variants": variants}
        bff_expected = old_snapshot.get("bff_document") if isinstance(old_snapshot, dict) else None
        bff_matches = bff_expected is None or bff_expected == gateway.last_bff_document
        return {"matches": observed == document and bff_matches, "observed": {"difference_paths": [] if observed == document else ["$.product.name"], "bff_difference_paths": [] if bff_matches else ["$"]}}
    gateway.paris_content_update_read = content_read
    gateway.paris_content_update_read_public = content_read
    gateway.paris_content_update_verify = content_verify
    gateway.last_bff_document = None
    def content_write(account, listing, document, expected_fingerprint):
        gateway.writes += 1
        if getattr(gateway, "fail_write", False):
            raise TimeoutError("no response")
        gateway.last_bff_document = deepcopy(document)
        gateway.current["name"] = document["product"]["name"]
        by_product = {item["id"]: item for item in document["product"]["attributes"]}
        for item in gateway.current["attributes"]:
            if item["id"] in by_product and not item.get("optionId"):
                item["value"] = by_product[item["id"]]["value"]
        return {"accepted": True}
    gateway.paris_content_update_write = content_write
    def legacy_public_write(account, listing, document, expected_fingerprint):
        gateway.writes += 1
        if getattr(gateway, "fail_write", False):
            raise TimeoutError("no response")
        gateway.current["name"] = document["product"]["name"]
        for attr in gateway.current["attributes"]:
            updated = next((item for item in document["product"]["attributes"] if item["id"] == attr["id"]), None)
            if updated and not attr.get("optionId"):
                attr["value"] = updated["value"]
    gateway.description_update_write = legacy_public_write
    from commerce_ops.application.channel.paris_content import ParisContentService
    service = ParisContentService(accounts=legacy._accounts, query=legacy._query, gateway=gateway,
        store=legacy._store, write_gate=gate or legacy._gate,
        clock=lambda: datetime(2026, 10, 29, tzinfo=timezone.utc))
    if legacy_bff:
        # Construct frozen pre-migration plans for compatibility tests.
        def legacy_read(account, listing):
            from commerce_ops.application.channel.paris_content import _classified_read_error
            try:
                return gateway.paris_content_update_read(account, listing)
            except Exception as exc:
                mapped = _classified_read_error(exc)
                if mapped is None: raise
                raise mapped from exc
        service._read_remote_content = legacy_read
    else:
        def public_read(account, listing):
            value = content_read(account, listing)
            return {key: val for key, val in value.items() if not key.startswith('bff_')} | {'transport': 'public'}
        gateway.paris_content_update_read_public = public_read
    return service, legacy, gateway, db


def test_new_content_uses_public_when_bff_is_unavailable(tmp_path):
    service, _, gateway, _ = _integrated_service(tmp_path, legacy_bff=False)
    gateway.current['variants'][0]['status'] = 'ENABLED'
    def forbidden(*args, **kwargs):
        raise AssertionError('new plans must never call BFF')
    gateway.paris_content_update_read = forbidden
    gateway.paris_content_update_write = forbidden
    read = service.read(_admin_context(), 'acct', 'listing-1')
    assert read['transport'] == 'public'
    plan = service.preview(_admin_context('public-preview'), 'acct', 'listing-1',
        expected_remote_fingerprint=read['remote_fingerprint'], expected_schema_fingerprint=read['schema_fingerprint'],
        reason='Public API migration', changes={'title':'New public title'})
    assert plan['rows'][0]['transport'] == 'public'
    result = service.confirm(_admin_context('public-confirm'), 'acct', plan['plan_id'], expected_version=1)
    assert result['rows'][0]['status'] == 'SUCCEEDED'
    assert gateway.writes == 1 and gateway.current['name'] == 'New public title'
    assert gateway.current['variants'][0]['status'] == 'ENABLED'


def _admin_context(key=None):
    return ExecutionContext(actor="machine:synthetic-admin", source=Source.WEB,
                            capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE, Capability.CHANNEL_PUBLISH, Capability.ADMIN}),
                            idempotency_key=key)


@pytest.mark.parametrize("operation", ["read", "preview"])
def test_classified_remote_read_failure_becomes_safe_application_error(tmp_path, operation):
    class ClassifiedFailure(Exception):
        channel_error = SimpleNamespace(kind=SimpleNamespace(value="listing"), code="content_attribute_pagination")

    service, _legacy, gateway, _db = _integrated_service(tmp_path)
    def fail_read(account, listing):
        raise ClassifiedFailure("credential=do-not-leak")
    gateway.paris_content_update_read = fail_read

    with pytest.raises(InvalidStateError) as error:
        if operation == "read":
            service.read(_admin_context(), "acct", "listing-1")
        else:
            service.preview(_admin_context("preview-read-failure"), "acct", "listing-1",
                expected_remote_fingerprint="a" * 64, expected_schema_fingerprint="b" * 64,
                reason="test read failure", changes={"title": "Changed title"})

    assert error.value.details == {
        "reason": "channel_read_failed", "channel_kind": "listing",
        "channel_code": "content_attribute_pagination",
    }
    assert "credential" not in str(error.value)


def test_sqlite_read_preview_confirm_get_and_replay_are_one_patch(tmp_path, monkeypatch):
    import json
    from paris_ops.adapters.v2 import paris_content_bff
    from paris_ops.adapters.v2.adapter import ParisV2Adapter
    from paris_ops.adapters.v2.session import ParisSession
    service, _legacy, gateway, db = _integrated_service(tmp_path)
    adapter = ParisV2Adapter(ParisSession(public=SimpleNamespace()))
    adapter.description_update_read = lambda account, listing: deepcopy(gateway.current)
    monkeypatch.setattr(paris_content_bff, "read_context", lambda _adapter, _account, _listing, _product: {
        "document": deepcopy(gateway.last_bff_document), "fingerprint": "verified-synthetic"})
    gateway.paris_content_update_verify = adapter.paris_content_update_verify
    read = service.read(_admin_context(), "acct", "listing-1")
    assert read["variants"][0]["id"] == "variant-1" and read["transport"] == "bff"
    plan = service.preview(_admin_context("preview-1"), "acct", "listing-1",
        expected_remote_fingerprint=read["remote_fingerprint"], expected_schema_fingerprint=read["schema_fingerprint"],
        reason="Correction", changes={"product_attributes": {"5682e0f6-0c29-11ec-a00e-0242ac140002": {"text": "Updated description"}}})
    assert plan["status"] == "PREVIEW" and gateway.writes == 0
    assert plan["rows"][0]["transport"] == "bff"
    result = service.confirm(_admin_context("confirm-1"), "acct", plan["plan_id"], expected_version=1)
    assert result["rows"][0]["status"] == "SUCCEEDED" and gateway.writes == 1
    assert gateway.last_bff_document["product"]["attributes"][1]["value"] == "Updated description"
    assert gateway.last_bff_document["product"]["attributes"][0]["optionId"] == "option-black"
    json.dumps(result["rows"][0]["observed"], ensure_ascii=False, allow_nan=False)
    assert service.get(_admin_context(), "acct", plan["plan_id"])["rows"][0]["diff"][0]["after"] == "Updated description"
    replay = service.confirm(_admin_context("confirm-1"), "acct", plan["plan_id"], expected_version=1)
    assert replay["rows"][0]["status"] == "SUCCEEDED" and gateway.writes == 1
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM published_content_confirmation_idempotency").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM published_content_locks").fetchone()[0] == 0
        stored = conn.execute("SELECT plan_json FROM published_content_plans WHERE plan_id=?", (plan["plan_id"],)).fetchone()[0]
        assert json.loads(stored)["rows"][0]["status"] == "SUCCEEDED"
    finally:
        conn.close()


def test_sqlite_drift_blocks_patch_and_unknown_keeps_shared_lock_for_readonly_reconcile(tmp_path):
    service, _legacy, gateway, _db = _integrated_service(tmp_path / "stale")
    read = service.read(_admin_context(), "acct", "listing-1")
    stale = service.preview(_admin_context("preview-stale"), "acct", "listing-1",
        expected_remote_fingerprint=read["remote_fingerprint"], expected_schema_fingerprint=read["schema_fingerprint"],
        reason="Correction", changes={"title": "New title"})
    gateway.current["name"] = "External edit"
    result = service.confirm(_admin_context("confirm-stale"), "acct", stale["plan_id"], expected_version=1)
    assert result["rows"][0]["status"] == "STALE" and gateway.writes == 0

    local, legacy_local, local_gateway, _ = _integrated_service(tmp_path / "stale-local")
    local_read = local.read(_admin_context(), "acct", "listing-1")
    local_plan = local.preview(_admin_context("preview-local"), "acct", "listing-1",
        expected_remote_fingerprint=local_read["remote_fingerprint"], expected_schema_fingerprint=local_read["schema_fingerprint"],
        reason="Correction", changes={"title": "New title"})
    local_listing = legacy_local._query.get_listing(None, "acct", "listing-1")
    local_listing.members[0].product_key = "moved-product"
    local_listing.members[0].internal_sku = "moved-sku"
    local_result = local.confirm(_admin_context("confirm-local"), "acct", local_plan["plan_id"], expected_version=1)
    assert local_result["rows"][0]["status"] == "STALE" and local_gateway.writes == 0

    from test_paris_description_update import FakeGateway
    unknown_gateway = FakeGateway(fail_write=True)
    unknown, legacy, unknown_gateway, db = _integrated_service(tmp_path / "unknown", gateway=unknown_gateway)
    read = unknown.read(_admin_context(), "acct", "listing-1")
    plan = unknown.preview(_admin_context("preview-unknown"), "acct", "listing-1",
        expected_remote_fingerprint=read["remote_fingerprint"], expected_schema_fingerprint=read["schema_fingerprint"],
        reason="Correction", changes={"title": "New title"})
    unknown_result = unknown.confirm(_admin_context("confirm-unknown"), "acct", plan["plan_id"], expected_version=1)
    assert unknown_result["rows"][0]["status"] == "UNKNOWN" and unknown_gateway.writes == 1
    reconciled = unknown.reconcile(_admin_context("reconcile-unknown"), "acct", plan["plan_id"])
    assert reconciled["rows"][0]["status"] == "UNKNOWN" and unknown_gateway.writes == 1
    legacy_plan = legacy.preview(__import__("test_paris_description_update").admin("legacy-preview"), "acct", "listing-1", reason="legacy operation")
    legacy_result = legacy.confirm(__import__("test_paris_description_update").admin("legacy-confirm"), "acct", legacy_plan["plan_id"], expected_version=1)
    assert legacy_result["rows"][0]["status"] == "BLOCKED" and unknown_gateway.writes == 1
    conn = db.connect()
    try:
        locks = conn.execute("SELECT content_identity,state FROM published_content_locks").fetchall()
        assert [(row[0], row[1]) for row in locks] == [(f"paris-description:{gateway.current['id']}", "UNKNOWN")]
    finally:
        conn.close()


def test_preexisting_public_transport_plan_keeps_public_write_path(tmp_path):
    import json
    service, _legacy, gateway, db = _integrated_service(tmp_path)
    read = service.read(_admin_context(), "acct", "listing-1")
    plan = service.preview(_admin_context("preview-old-shape"), "acct", "listing-1",
        expected_remote_fingerprint=read["remote_fingerprint"], expected_schema_fingerprint=read["schema_fingerprint"],
        reason="Old Public plan", changes={"title": "Old transport title"})
    conn = db.connect()
    try:
        stored = json.loads(conn.execute("SELECT plan_json FROM published_content_plans WHERE plan_id=?", (plan["plan_id"],)).fetchone()[0])
        row = stored["rows"][0]
        row.pop("transport", None)
        row.pop("bff_fingerprint", None)
        row.pop("bff_patch_document", None)
        row["remote_snapshot"] = deepcopy(gateway.current)
        conn.execute("UPDATE published_content_plans SET plan_json=? WHERE plan_id=?", (json.dumps(stored), plan["plan_id"]))
    finally:
        conn.close()
    gateway.paris_content_update_read = lambda *_: pytest.fail("old Public plan must not require BFF read")
    result = service.confirm(_admin_context("confirm-old-shape"), "acct", plan["plan_id"], expected_version=1)
    assert result["rows"][0]["status"] == "SUCCEEDED"
    assert gateway.writes == 1 and gateway.last_bff_document is None

    unknown, _legacy, gateway, db = _integrated_service(tmp_path / "old-unknown", gateway=__import__("test_paris_description_update").FakeGateway(fail_write=True))
    read = unknown.read(_admin_context(), "acct", "listing-1")
    plan = unknown.preview(_admin_context("preview-old-unknown"), "acct", "listing-1",
        expected_remote_fingerprint=read["remote_fingerprint"], expected_schema_fingerprint=read["schema_fingerprint"],
        reason="Old Public unknown", changes={"title": "Unknown title"})
    conn = db.connect()
    try:
        stored = json.loads(conn.execute("SELECT plan_json FROM published_content_plans WHERE plan_id=?", (plan["plan_id"],)).fetchone()[0])
        row = stored["rows"][0]
        row.pop("transport", None); row.pop("bff_fingerprint", None); row.pop("bff_patch_document", None)
        row["remote_snapshot"] = deepcopy(gateway.current)
        conn.execute("UPDATE published_content_plans SET plan_json=? WHERE plan_id=?", (json.dumps(stored), plan["plan_id"]))
    finally:
        conn.close()
    gateway.paris_content_update_read = lambda *_: pytest.fail("old Public reconcile must not require BFF read")
    uncertain = unknown.confirm(_admin_context("confirm-old-unknown"), "acct", plan["plan_id"], expected_version=1)
    assert uncertain["rows"][0]["status"] == "UNKNOWN" and gateway.writes == 1
    reconciled = unknown.reconcile(_admin_context("reconcile-old-unknown"), "acct", plan["plan_id"])
    assert reconciled["rows"][0]["status"] == "UNKNOWN" and gateway.writes == 1


def test_reconcile_leaves_unconfirmed_preview_unchanged_and_gate_denies_preview_before_read(tmp_path):
    service, _legacy, gateway, _db = _integrated_service(tmp_path)
    read = service.read(_admin_context(), "acct", "listing-1")
    plan = service.preview(_admin_context("preview-ready"), "acct", "listing-1",
        expected_remote_fingerprint=read["remote_fingerprint"], expected_schema_fingerprint=read["schema_fingerprint"],
        reason="Correction", changes={"title": "New title"})
    result = service.reconcile(_admin_context("reconcile-preview"), "acct", plan["plan_id"])
    assert result["status"] == "PREVIEW" and result["rows"][0]["status"] == "READY"
    assert gateway.writes == 0

    class DeniedGate:
        def require_write_allowed(self, *_): raise PermissionDeniedError("read only", details={"reason": "maintenance_read_only"})
        def require_write_allowed_in_transaction(self, *_): raise PermissionDeniedError("read only")
    denied, _legacy, gateway, _db = _integrated_service(tmp_path / "denied", gate=DeniedGate())
    before_reads = gateway.reads
    read = denied.read(_admin_context(), "acct", "listing-1")
    with pytest.raises(PermissionDeniedError):
        denied.preview(_admin_context("preview-denied"), "acct", "listing-1",
            expected_remote_fingerprint=read["remote_fingerprint"], expected_schema_fingerprint=read["schema_fingerprint"],
            reason="Correction", changes={"title": "New title"})
    assert gateway.reads == before_reads + 1


def test_wrong_account_is_rejected_before_remote_read_and_production_composition_exposes_gateway_methods(tmp_path):
    service, _legacy, gateway, db = _integrated_service(tmp_path)
    with pytest.raises(NotFoundError):
        service.read(_admin_context(), "other-account", "listing-1")
    with pytest.raises(NotFoundError):
        service.read(_admin_context(), "acct", "missing-listing")
    assert gateway.reads == 0

    from commerce_ops.cli.paris_content_composition import build_paris_content_service
    from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelStore

    class Resolver:
        def token_for(self, *_): return "unused"
        def paris_credentials_for(self, *_): return object()

    runtime = SimpleNamespace(channel_store=SQLiteChannelStore(db), database=db, maintenance_gate=service._gate)
    composed = build_paris_content_service(runtime, credential_resolver=Resolver())
    assert callable(composed._gateway.paris_content_update_read)
    assert callable(composed._gateway.description_update_write)
    assert callable(composed._gateway.paris_content_update_verify)

@pytest.mark.parametrize('phase', ['after_write', 'reconcile'])
def test_readback_failure_retains_safe_diagnostic_without_resending(tmp_path, phase):
    service, _legacy, gateway, db = _integrated_service(tmp_path)
    read = service.read(_admin_context(), 'acct', 'listing-1')
    plan = service.preview(_admin_context('preview-diagnostic'), 'acct', 'listing-1',
        expected_remote_fingerprint=read['remote_fingerprint'], expected_schema_fingerprint=read['schema_fingerprint'],
        reason='Correction', changes={'title': 'New title'})
    class ReadFailure(Exception):
        reason = 'timeout'
    def fail(*args):
        raise ReadFailure('credential=must-not-leak')
    if phase == 'after_write':
        gateway.paris_content_update_verify = fail
    else:
        gateway.paris_content_update_verify = lambda *args: {'matches': False}
    result = service.confirm(_admin_context('confirm-diagnostic'), 'acct', plan['plan_id'], expected_version=1)
    if phase == 'reconcile':
        gateway.paris_content_update_verify = fail
        result = service.reconcile(_admin_context('reconcile-diagnostic'), 'acct', plan['plan_id'])
    row = result['rows'][0]
    assert row['status'] == 'UNKNOWN'
    assert row['observed']['read_error']['code'] == 'timeout'
    assert 'must-not-leak' not in str(row)
    assert gateway.writes == 1
    conn = db.connect()
    try:
        assert conn.execute('SELECT COUNT(*) FROM published_content_locks').fetchone()[0] == 1
    finally:
        conn.close()
