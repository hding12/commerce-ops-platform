"""主代理验收：机器持久化、共享媒体竞争与锁内越界。"""
from dataclasses import replace
from types import SimpleNamespace
import pytest
from fastapi.testclient import TestClient
from core.v2 import ProductStatus, VariantDims, MediaRef
from core.v2.media_identity import media_group_id
from commerce_ops.application.contracts import Role, PermissionDeniedError
from commerce_ops.application.contracts.errors import CommerceOpsError
from commerce_ops.application.product.variant_dimensions import (
    VariantDimensionsCommand, Precondition, OPERATION, _check_media_regroup,
)
from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.web import FixedUserAccessResolver, create_app
from commerce_ops.web.security.machine import MACHINE_HOST
from test_product_fact_mutations_machine import HEADERS
from test_product_variant_dimensions import _fixture, _cmd, _ctx


def test_dimensions_machine_roundtrip_and_preserved_old_revision(tmp_path, monkeypatch):
    runtime, service, product, old = _fixture(tmp_path, monkeypatch)
    identity = SimpleNamespace(authenticate=lambda token: SimpleNamespace(
        actor="machine:dimensions", role=Role.ADMIN, scopes=frozenset({"product.dimensions.write"})))
    application = create_app(resolve_user_role=FixedUserAccessResolver({}),
        csrf_secret="synthetic-dimensions-csrf", trusted_proxy_hosts={"testclient"},
        allowed_hosts={"testserver", MACHINE_HOST}, machine_identity=identity,
        product_variant_dimensions=service)
    payload = {"expected_revision_id": "dimensions-r1", "dimensions": {"color": "Verde"},
               "change_reason": "Corrección confirmada"}
    url = f"/machine/v1/products/{product.product_key}/variants/v1/dimensions"
    with TestClient(application) as client:
        response = client.post(url, headers=HEADERS, json=payload)
        assert response.status_code == 200, response.text
        assert response.json()["data"]["dimensions"] == {"color": "verde", "size": "s"}
        replay = client.post(url, headers=HEADERS, json=payload)
        assert replay.status_code == 200 and replay.json()["data"]["replayed"]
    reader = ProductCoreRevisionAdapter(runtime.revision_files)
    assert reader.get(product.product_key, "dimensions-r1") == product
    current = reader.get(product.product_key, response.json()["data"]["revision_id"])
    assert current.styles[0].variants[1].sku == old.sku


def test_dimensions_maintenance_gate_blocks_without_new_revision(tmp_path, monkeypatch):
    runtime, service, product, _ = _fixture(tmp_path, monkeypatch)
    class Gate:
        def require_write_allowed(self, *args):
            raise PermissionDeniedError("maintenance", details={"reason": "maintenance_read_only"})
    runtime._maintenance_gate = Gate()
    with pytest.raises(CommerceOpsError) as error:
        service.update(_cmd(product, {"color": "verde"}), _ctx("blocked"))
    assert error.value.details["reason"] == "maintenance_read_only"
    assert runtime.revision_metadata_repository.latest(product.product_key).revision_id == "dimensions-r1"


def test_shared_hero_added_after_preflight_blocks_at_lock_time(tmp_path, monkeypatch):
    runtime, service, product, old = _fixture(tmp_path, monkeypatch)
    class HeroRace:
        calls = 0
        def list(self, product_key):
            self.calls += 1
            if self.calls == 1:
                return ()
            return (SimpleNamespace(group_bindings=(SimpleNamespace(
                media_group_id=media_group_id(product.styles[0].style_id, old)),)),)
    repo = HeroRace()
    service.heroes = repo
    with pytest.raises(CommerceOpsError) as error:
        service.update(_cmd(product, {"color": "verde"}), _ctx("media-race"))
    assert error.value.details["reason"] == "shared_media_regroup_required"
    assert repo.calls == 2
    assert runtime.revision_metadata_repository.latest(product.product_key).revision_id == "dimensions-r1"


@pytest.mark.parametrize("tamper", ["name", "sku", "detail_media_refs"])
def test_dimensions_precondition_rejects_non_dimension_changes(tmp_path, monkeypatch, tamper):
    runtime, service, product, old = _fixture(tmp_path, monkeypatch)
    changed = replace(old, dimensions=VariantDims("verde", "s"))
    malicious = replace(changed, name="Nombre ajeno") if tamper == "name" else replace(changed, sku=None)
    if tamper == "detail_media_refs": malicious = replace(changed, detail_media_refs=(MediaRef("c"*64),))
    variant_list = tuple(malicious if v.variant_id == old.variant_id else v for v in product.styles[0].variants)
    bad_product = replace(product, styles=(replace(product.styles[0], variants=variant_list),))
    snapshot = service.snapshots.make_snapshot(bad_product, "malicious-snapshot")
    checker = Precondition(service.reader, "dimensions-r1", old.variant_id, old, malicious, service.heroes)
    request = SimpleNamespace(operation=OPERATION, snapshot=snapshot)
    with pytest.raises(CommerceOpsError) as error:
        checker.check(request, runtime.revision_metadata_repository.latest(product.product_key))
    assert error.value.details["reason"] == "dimensions_scope_violation"


def test_size_only_change_with_no_color_preserves_empty_shared_images(tmp_path, monkeypatch):
    _, _, product, old = _fixture(tmp_path, monkeypatch)
    style = product.styles[0]
    before = replace(old, dimensions=VariantDims(None, "s"))
    after = replace(before, dimensions=VariantDims())
    group = media_group_id(style.style_id, before)
    style = replace(style, shared_detail_media={group: ()})
    _check_media_regroup(product, style, before, after, SimpleNamespace(list=lambda key: ()))


def test_completed_dimensions_replay_survives_later_shared_media_changes(tmp_path, monkeypatch):
    runtime, service, product, old = _fixture(tmp_path, monkeypatch)
    command = _cmd(product, {"color": "verde"})
    context = _ctx("replay-after-media")
    first = service.update(command, context)
    def must_not_read_again(product_key):
        raise AssertionError("completed replay must not repeat mutable media preflight")
    service.heroes = SimpleNamespace(list=must_not_read_again)
    replay = service.update(command, context)
    assert replay.mutation.replayed
    assert replay.mutation.revision_id == first.mutation.revision_id
