"""合成数据验收：来源修改复用真实 Mutation，旧机器权限保持只读。"""
from dataclasses import replace

from fastapi.testclient import TestClient

from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.application.contracts import Role
from commerce_ops.cli.source_description_composition import build_source_description_service
from commerce_ops.web import FixedUserAccessResolver, create_app
from commerce_ops.web.security.machine import MACHINE_HOST
from test_product_text_fields import _fixture
from test_product_text_fields_machine import HEADERS, Identity


def _client(runtime, text_service, scopes):
    app = create_app(
        resolve_user_role=FixedUserAccessResolver({}), csrf_secret="synthetic-csrf-secret",
        trusted_proxy_hosts={"testclient"}, allowed_hosts={"testserver", MACHINE_HOST},
        product_text_fields=text_service,
        source_description=build_source_description_service(runtime),
        machine_identity=Identity(Role.ADMIN, frozenset(scopes)),
    )
    return TestClient(app)


def test_source_machine_commits_reads_and_keeps_original_revision(tmp_path, monkeypatch):
    runtime, text_service, original = _fixture(tmp_path, monkeypatch)
    url = f"/machine/v1/products/{original.product_key}/source-description"
    body = {"expected_revision_id": "text-source-revision",
            "source_description": "合成竹纤维说明\nFibra de bambú sintética",
            "change_reason": "Corrección de prueba"}
    with _client(runtime, text_service, {"product.source.read", "product.source.write"}) as client:
        result = client.post(url, headers=HEADERS, json=body)
        assert result.status_code == 200, result.text
        new_revision = result.json()["data"]["revision_id"]
        read = client.get(url, headers=HEADERS)
        assert read.status_code == 200
        assert read.json()["data"] == {"revision_id": new_revision,
                                       "source_description": body["source_description"]}
        replay = client.post(url, headers=HEADERS, json=body)
        assert replay.status_code == 200 and replay.json()["data"]["replayed"] is True
        changed = client.post(url, headers=HEADERS,
                              json={**body, "source_description": "Otro texto"})
        assert changed.status_code == 409
        stale = client.post(url, headers={**HEADERS, "Idempotency-Key": "source-stale"}, json=body)
        assert stale.status_code == 409
        extra = client.post(url, headers={**HEADERS, "Idempotency-Key": "source-extra"},
                            json={**body, "name": "No autorizado"})
        assert extra.status_code == 400
    reader = ProductCoreRevisionAdapter(runtime.revision_files)
    assert reader.get(original.product_key, "text-source-revision") == original
    assert reader.get(original.product_key, new_revision) == replace(
        original, source_description=body["source_description"])


def test_old_read_scopes_cannot_call_either_write_alias(tmp_path, monkeypatch):
    runtime, text_service, original = _fixture(tmp_path, monkeypatch)
    prefix = f"/machine/v1/products/{original.product_key}"
    with _client(runtime, text_service, {"product.source.read", "product.facts.read"}) as client:
        assert client.get(prefix + "/source-description", headers=HEADERS).status_code == 200
        for path, body in (
            ("/source-description", {"source_description": "No autorizado"}),
            ("/text-fields", {"field_key": "material_visual", "value": "No autorizado"}),
        ):
            result = client.post(prefix + path, headers=HEADERS, json={
                "expected_revision_id": "text-source-revision", "change_reason": "synthetic", **body})
            assert result.status_code == 403
            assert result.json()["error"]["details"]["reason"] == "machine_scope_denied"
    assert runtime.revision_metadata_repository.latest(original.product_key).revision_id == "text-source-revision"
