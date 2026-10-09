from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.channel.external_listing_association import (
    ExternalListingAssociationService,
    _fingerprint,
    _normalized_mappings,
)
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, InvalidStateError


def test_machine_alias_authorizes_only_new_admin_scopes_and_honors_write_gate() -> None:
    # Reuse the real channel fixture composition, app factory, middleware, route alias
    # registration, and request-context dependency. Only the external gateway service
    # and machine credential lookup are deterministic fakes.
    import test_channel_web_composition as web_fixture
    from commerce_ops.application.contracts import Role
    from commerce_ops.application.contracts.errors import PermissionDeniedError
    from commerce_ops.application.system.machine_identity import MachineIdentity
    from commerce_ops.web import create_app

    class AssociationService:
        def __init__(self) -> None:
            self.confirm_denied = False
            self.preview_context = None

        def preview(self, context: ExecutionContext, **kwargs: object) -> dict[str, object]:
            self.preview_context = context
            return {"preview": True}

        def confirm(self, context: ExecutionContext, **kwargs: object) -> dict[str, object]:
            if self.confirm_denied:
                raise PermissionDeniedError("writes are disabled", details={"reason": "maintenance_read_only"})
            return {"confirmed": True}

        def read_association(self, context: ExecutionContext, **kwargs: object) -> dict[str, object]:
            return {"listing_key": "external:assoc-123", "external_listing_id": "MLC123",
                    "created_at": "2026-10-10T00:00:00+00:00", "live_status": "changed",
                    "mapping_needs_review": True, "observed_values": {"title": "live title"}}

    class MachineAuth:
        identity: MachineIdentity

        def authenticate(self, token: str) -> MachineIdentity:
            assert token == "M" * 40
            return self.identity

    association = AssociationService()
    composition = web_fixture.fixture.build_fixture_composition()
    base_bundle = web_fixture.channel_bundle_with_media(
        composition, web_fixture.CompositionMediaPreparation()
    )
    bundle = replace(base_bundle, external_listing_associations=association)
    machine_auth = MachineAuth()
    app = create_app(
        channel_services=bundle,
        machine_identity=machine_auth,
        resolve_user_role=web_fixture.FixedUserAccessResolver(dict(web_fixture.USERS)),
        csrf_secret=web_fixture.SECRET,
        trusted_proxy_hosts=set(web_fixture.TRUSTED),
        allowed_hosts=set(web_fixture.ALLOWED),
    )

    def machine_client(role: Role, scopes: frozenset[str]) -> TestClient:
        machine_auth.identity = MachineIdentity("machine:test", role, scopes, "credential-test-0001")
        return TestClient(app, base_url="http://machine.internal", headers={
            "Authorization": "Bearer " + "M" * 40,
            "x-commerce-machine-transport": "loopback-proxy-v1",
        }, raise_server_exceptions=False)

    body = {"channel_account_key": "acct-1", "external_listing_id": "MLC123", "mappings": []}
    path = "/machine/v1/channel/products/product-1/external-listing-associations/preview"
    preview_headers = {"Idempotency-Key": "association-preview-0001"}
    with machine_client(Role.ADMIN, frozenset({"channel.link.read"})) as client:
        response = client.post(path, json=body, headers=preview_headers)
        assert response.status_code == 200 and response.json()["preview"] is True, response.text
        assert association.preview_context is not None
        assert association.preview_context.has_capability(Capability.ADMIN)
    with machine_client(Role.ADMIN, frozenset({"channel.sync"})) as client:
        assert client.post(path, json=body, headers=preview_headers).status_code == 403
    with machine_client(Role.VIEWER, frozenset({"channel.link.read"})) as client:
        assert client.post(path, json=body, headers=preview_headers).status_code == 403

    # Existing listing detail remains on the established channel.sync route and
    # preserves the standard query/snapshot response while showing fresh values.
    with machine_client(Role.ADMIN, frozenset({"channel.sync"})) as client:
        detail = client.get("/machine/v1/channel/listings/acct-1/external:assoc-123")
        assert detail.status_code == 200, detail.text
        payload = detail.json()["data"]
        assert payload["query"]["query_status"] == "succeeded"
        assert payload["query"]["snapshot"]["values"] == {"title": "live title"}
        assert payload["query"]["mapping_needs_review"] is True

    confirm_path = "/machine/v1/channel/products/product-1/external-listing-associations/confirm"
    confirm_body = {**body, "expected_revision_id": "rev-1", "remote_fingerprint": "f" * 64}
    write_headers = {"Idempotency-Key": "association-confirm-0001"}
    with machine_client(Role.ADMIN, frozenset({"channel.link.write"})) as client:
        association.confirm_denied = True
        denied = client.post(confirm_path, json=confirm_body, headers=write_headers)
        assert denied.status_code == 403
        assert denied.json()["error"]["details"]["reason"] == "maintenance_read_only"
        association.confirm_denied = False
        accepted = client.post(confirm_path, json=confirm_body, headers=write_headers)
        assert accepted.status_code == 200 and accepted.json()["confirmed"] is True


def test_production_channel_composition_builds_external_association_service(tmp_path) -> None:
    from test_channel_production_composition import _build_default, _init_root
    from commerce_ops.application.channel.external_listing_association import ExternalListingAssociationService
    from commerce_ops.infrastructure.sqlite.external_listing_association import SQLiteExternalListingAssociationRepository

    _config, runtime = _init_root(tmp_path)
    bundle = _build_default(runtime)
    service = bundle.external_listing_associations
    assert isinstance(service, ExternalListingAssociationService)
    assert isinstance(service._store, SQLiteExternalListingAssociationRepository)
    assert service._store._database is runtime.database
    assert service._write_gate is runtime.maintenance_gate
    assert service._write_lock is runtime.lock
    assert callable(service._gateway.fetch)


def test_production_composition_rejects_archived_product_for_association(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    from test_channel_production_composition import _build_default, _init_root
    from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
    from commerce_ops.application.contracts.errors import InvalidStateError
    from commerce_ops.infrastructure.sqlite.repositories import SQLiteRevisionMetadataRepository

    _config, runtime = _init_root(tmp_path)
    monkeypatch.setattr(SQLiteRevisionMetadataRepository, "latest",
                        lambda self, _key: SimpleNamespace(revision_id="archived-revision"))
    monkeypatch.setattr(ProductCoreRevisionAdapter, "get",
                        lambda self, _key, _revision: SimpleNamespace(status=SimpleNamespace(value="archived")))
    service = _build_default(runtime).external_listing_associations
    with pytest.raises(InvalidStateError):
        service._revision("archived-product")


def test_external_association_blocks_variant_archive(tmp_path) -> None:
    from types import SimpleNamespace
    from test_channel_production_composition import _init_root
    from commerce_ops.cli.structure_composition import _RuntimeStructureArchiveGuard

    _config, runtime = _init_root(tmp_path)
    archive_runtime = SimpleNamespace(
        database=runtime.database,
        inventory_ledger=SimpleNamespace(get_balance=lambda _sku: SimpleNamespace(on_hand=0)),
        channel_store=SimpleNamespace(
            list_accounts=lambda: (),
            list_external_listing_associations_for_product=lambda _key: ({
                "members": [{"internal_sku": "SKU-LINKED"}],
            },),
        ),
    )
    guard = _RuntimeStructureArchiveGuard(archive_runtime)
    with pytest.raises(InvalidStateError) as exc:
        guard.check(product_key="product-1", variant_ids=("variant-1",),
                    assignments=(SimpleNamespace(internal_sku="SKU-LINKED"),),
                    context=ExecutionContext(actor="admin", source=Source.CLI,
                                             capabilities=[Capability.ADMIN]))
    assert exc.value.details["reason"] == "channel_listing_active"


def test_remote_fingerprint_uses_identity_structure_but_not_price_or_quantity() -> None:
    base = {"id": "MLC123", "seller_id": 7, "owner_id": 7, "site_id": "MLC",
            "price": 100, "available_quantity": 3,
            "variations": [{"id": 11, "seller_custom_field": "SKU-A",
                            "attribute_combinations": [{"id": "COLOR", "value_id": "red"}],
                            "picture_ids": ["p1"]}]}
    digest, evidence, variants = _fingerprint(base)
    assert evidence["seller_id"] == evidence["owner_id"] == "7"
    assert variants[0]["picture_ids"] == ["p1"]
    assert _fingerprint({**base, "price": 500, "available_quantity": 0})[0] == digest
    changed = {**base, "variations": [{**base["variations"][0], "picture_ids": ["p2"]}]}
    assert _fingerprint(changed)[0] != digest


def test_remote_owner_must_match_verified_account_owner() -> None:
    with pytest.raises(InvalidStateError):
        _fingerprint({"id": "MLC123", "seller_id": 8, "owner_id": 7, "variations": []})


def test_mapping_is_one_to_one_and_single_sku_supports_no_variation() -> None:
    assert _normalized_mappings([{"external_variation_id": None, "internal_sku": "SKU-1"}]) == (
        {"external_variation_id": None, "internal_sku": "SKU-1"},
    )
    with pytest.raises(InvalidArgumentError):
        _normalized_mappings([
            {"external_variation_id": "1", "internal_sku": "SKU-1"},
            {"external_variation_id": "1", "internal_sku": "SKU-2"},
        ])


def test_fingerprint_preserves_explicit_seller_sku_attribute() -> None:
    remote = {"id": "MLC123", "seller_id": 7, "owner_id": 7, "site_id": "MLC",
              "attributes": [{"id": "SELLER_SKU", "value_name": "SINGLE-SKU"}],
              "variations": []}
    _digest, evidence, _variants = _fingerprint(remote)
    assert evidence["variations"][0]["seller_sku"] == "SINGLE-SKU"


def test_reader_preserves_top_level_seller_custom_field_for_single_sku() -> None:
    import json
    from types import SimpleNamespace
    from commerce_ops.adapters.channel.external_listing_reader import MercadoExternalListingReader

    class Tokens:
        def token_for(self, _reference: str) -> str:
            return "synthetic-token"

    class Transport:
        def request(self, method: str, url: str, **kwargs: object) -> object:
            assert method == "GET"
            if url.endswith("/users/me"):
                document = {"id": 7}
            else:
                document = {"id": "MLC123", "seller_id": 7, "site_id": "MLC",
                            "seller_custom_field": "SINGLE-SKU", "attributes": [], "variations": []}
            return SimpleNamespace(status=200, body_bytes=json.dumps(document).encode())

    item = MercadoExternalListingReader(Tokens(), Transport()).fetch(
        SimpleNamespace(credential_ref="synthetic-ref"), "MLC123"
    )
    assert item["seller_custom_field"] == "SINGLE-SKU"


class _Query:
    def get_account(self, context: ExecutionContext, key: str) -> object:
        return key


class _Gateway:
    def __init__(self) -> None:
        self.doc = {"id": "MLC123", "seller_id": 7, "owner_id": 7, "site_id": "MLC",
                    "variations": [{"id": 11, "seller_custom_field": "SKU-A",
                                    "attribute_combinations": [], "picture_ids": []}]}
        self.calls = 0

    def fetch(self, account: object, external_listing_id: str) -> object:
        self.calls += 1
        return self.doc


class _Store:
    def inspect(self, **kwargs: object) -> dict[str, object]:
        return {"inventory_exposure": {"SKU-1": {"confirmed": 4, "unknown": 0}},
                "unresolved_channel_work": {"SKU-1": False}, "valid_mapped_skus": ["SKU-1"]}

    def confirm(self, **kwargs: object) -> dict[str, object]:
        return {"association_id": kwargs["association_id"]}

    def list_for_product(self, product_key: str) -> tuple[dict[str, object], ...]:
        return ()

    def get_idempotent_result(self, **kwargs: object) -> dict[str, object] | None:
        return None


def _service(gateway: _Gateway) -> ExternalListingAssociationService:
    return ExternalListingAssociationService(
        query=_Query(), gateway=gateway, store=_Store(), current_revision=lambda _key: "rev-1",
        write_gate=object(), now=lambda: datetime.now(timezone.utc), id_factory=lambda: "assoc-1",
        active_variant_keys=lambda _key: frozenset({"variant-1"}),
    )


def test_preview_checks_owner_and_confirm_rechecks_remote_fingerprint() -> None:
    gateway = _Gateway()
    service = _service(gateway)
    ctx = ExecutionContext(actor="admin", source=Source.CLI, capabilities=frozenset({Capability.ADMIN}),
                           idempotency_key="idempotency-1")
    preview = service.preview(ctx, product_key="product-1", channel_account_key="acct-1",
                              external_listing_id="MLC123",
                              mappings=[{"external_variation_id": "11", "internal_sku": "SKU-1"}])
    assert preview["mapping_complete"] is True
    assert preview["inventory_management_status"] == "unreconciled"
    gateway.doc = {**gateway.doc, "variations": [{**gateway.doc["variations"][0], "seller_custom_field": "changed"}]}
    with pytest.raises(ConflictError):
        service.confirm(ctx, product_key="product-1", channel_account_key="acct-1",
                        external_listing_id="MLC123", expected_revision_id="rev-1",
                        remote_fingerprint=preview["remote_fingerprint"],
                        mappings=[{"external_variation_id": "11", "internal_sku": "SKU-1"}])
    assert gateway.calls == 2


def test_confirm_idempotent_replay_does_not_read_remote_again() -> None:
    gateway = _Gateway()

    class ReplayedStore(_Store):
        def get_idempotent_result(self, **kwargs: object) -> dict[str, object]:
            return {"association_id": "assoc-committed"}

    service = ExternalListingAssociationService(
        query=_Query(), gateway=gateway, store=ReplayedStore(), current_revision=lambda _key: "rev-1",
        write_gate=object(), now=lambda: datetime.now(timezone.utc), id_factory=lambda: "never-used",
        active_variant_keys=lambda _key: frozenset({"variant-1"}),
    )
    ctx = ExecutionContext(actor="admin", source=Source.CLI, capabilities=frozenset({Capability.ADMIN}),
                           idempotency_key="idempotency-1")
    result = service.confirm(ctx, product_key="product-1", channel_account_key="acct-1",
                             external_listing_id="MLC123", expected_revision_id="rev-1",
                             remote_fingerprint="a" * 64,
                             mappings=[{"external_variation_id": "11", "internal_sku": "SKU-1"}])
    assert result["association_id"] == "assoc-committed"
    assert gateway.calls == 0
