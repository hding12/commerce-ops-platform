"""独立新scope、共享handler与严格discovery合同。使用合成身份。"""
from types import SimpleNamespace
import pytest
from fastapi.testclient import TestClient
from commerce_ops.application.contracts import Role, Capability, InvalidArgumentError
from commerce_ops.application.system.machine_identity import validate_scopes
from commerce_ops.application.system.machine_operations import get_machine_operation
from commerce_ops.web import FixedUserAccessResolver, create_app
from commerce_ops.web.security.machine import MACHINE_HOST, TRANSPORT_HEADER, TRANSPORT_VALUE

HEADERS = {"Host": MACHINE_HOST, TRANSPORT_HEADER: TRANSPORT_VALUE,
           "Authorization": "Bearer synthetic-fact-mutation-token-0123456789",
           "Idempotency-Key": "fact-machine-test"}
SCOPES = {"product.facts.write", "product.dimensions.write"}
FACT = {"expected_revision_id": "r1", "target": "product", "key": "material",
        "state": "value", "value": {"value": "Algodón", "locale": "es-CL"},
        "change_reason": "Corrección confirmada"}
DIMS = {"expected_revision_id": "r1", "dimensions": {"color": "Azul"},
        "change_reason": "Corrección confirmada"}

class Service:
    def __init__(self): self.calls = []
    def update(self, command, context):
        self.calls.append((command, context))
        return {"revision_id": "r2", "replayed": False}

def app(scopes=SCOPES, role=Role.ADMIN):
    facts, dims = Service(), Service()
    identity = SimpleNamespace(authenticate=lambda token: SimpleNamespace(
        actor="machine:fact-test", role=role, scopes=frozenset(scopes)))
    return create_app(resolve_user_role=FixedUserAccessResolver({}),
        csrf_secret="synthetic-fact-csrf-secret", trusted_proxy_hosts={"testclient"},
        allowed_hosts={"testserver", MACHINE_HOST}, machine_identity=identity,
        product_facts_write=facts, product_variant_dimensions=dims), facts, dims

@pytest.mark.parametrize("scope", sorted(SCOPES))
def test_new_scopes_admin_only(scope):
    assert validate_scopes({scope}, Role.ADMIN) == {scope}
    for role in (Role.VIEWER, Role.EDITOR, Role.PUBLISHER):
        with pytest.raises(InvalidArgumentError): validate_scopes({scope}, role)

@pytest.mark.parametrize("scope,route,name,body", [
    ("product.facts.write", "/products/p/structure/facts", "products.facts_update", FACT),
    ("product.dimensions.write", "/products/p/variants/v/dimensions", "products.variant_dimensions_update", DIMS),
])
def test_discovery_execution_and_no_legacy_scope_expansion(scope, route, name, body):
    application, facts, dims = app({scope})
    with TestClient(application) as client:
        discovery = client.get("/machine/v1/capabilities", headers=HEADERS)
        assert discovery.status_code == 200
        ops = {row["name"]: row for row in discovery.json()["data"]["operations"] if "name" in row}
        assert set(ops) == {name}
        assert ops[name]["required_scopes"] == [scope]
        assert ops[name]["input_schema"]
        response = client.post("/machine/v1" + route, headers=HEADERS, json=body)
        assert response.status_code == 200, response.text
        assert response.json()["data"]["revision_id"] == "r2"
    calls = facts.calls + dims.calls
    assert len(calls) == 1
    assert calls[0][1].has_capability(Capability.PRODUCT_WRITE)
    assert calls[0][1].has_capability(Capability.ADMIN)
    for scopes, role in [({"product.structure.write", "product.text.write"}, Role.ADMIN),
                         ({scope}, Role.EDITOR), (SCOPES - {scope}, Role.ADMIN)]:
        denied_app, denied_facts, denied_dims = app(scopes, role)
        with TestClient(denied_app) as client:
            response = client.post("/machine/v1" + route, headers=HEADERS, json=body)
            assert response.status_code == 403, response.text
        assert not denied_facts.calls and not denied_dims.calls

@pytest.mark.parametrize("route,body", [
    ("/products/p/structure/facts", {**FACT, "style_id": "s"}),
    ("/products/p/structure/facts", {**FACT, "target": "style"}),
    ("/products/p/structure/facts", {**FACT, "state": "inherit"}),
    ("/products/p/structure/facts", {**FACT, "sku": "override"}),
    ("/products/p/structure/facts", {**FACT, "target": []}),
    ("/products/p/structure/facts", {**FACT, "value": {"value": "Algodón", "locale": "en-US"}}),
    ("/products/p/structure/facts", {**FACT, "value": {"value": 42, "locale": "es-CL"}}),
    ("/products/p/variants/v/dimensions", {**DIMS, "dimensions": {}}),
    ("/products/p/variants/v/dimensions", {**DIMS, "dimensions": {"material": "Algodón"}}),
    ("/products/p/variants/v/dimensions", {**DIMS, "internal_sku": "override"}),
])
def test_invalid_payload_never_reaches_application(route, body):
    application, facts, dims = app()
    with TestClient(application) as client:
        result = client.post("/machine/v1" + route, headers=HEADERS, json=body)
        assert result.status_code == 400, result.text
    assert not facts.calls and not dims.calls


def test_discovery_schema_matches_scoped_fact_and_partial_dimensions():
    application, _, _ = app()
    with TestClient(application) as client:
        ops = {r["name"]: r for r in client.get("/machine/v1/capabilities", headers=HEADERS).json()["data"]["operations"] if "name" in r}
    alternatives = ops["products.facts_update"]["input_schema"]["oneOf"]
    assert all(s["additionalProperties"] is False for s in alternatives)
    assert "style_id" not in alternatives[0]["properties"]
    assert "style_id" in alternatives[1]["required"]
    schema = ops["products.variant_dimensions_update"]["input_schema"]["properties"]["dimensions"]
    assert schema["minProperties"] == 1 and schema["additionalProperties"] is False
    assert set(schema["properties"]) == {"color", "size"}


def test_real_application_writes_persist_and_replay_through_machine_handler(tmp_path, monkeypatch):
    from test_product_facts_write import _fixture
    from commerce_ops.cli.product_fact_mutations_composition import build_product_fact_mutation_services
    from commerce_ops.cli.intake_settings import load_intake_product_types
    runtime, _, product, reader = _fixture(tmp_path, monkeypatch)
    facts, dims = build_product_fact_mutation_services(runtime, load_intake_product_types())
    identity = SimpleNamespace(authenticate=lambda token: SimpleNamespace(
        actor="machine:fact-persistence", role=Role.ADMIN, scopes=frozenset(SCOPES)))
    def build():
        return create_app(resolve_user_role=FixedUserAccessResolver({}),
            csrf_secret="synthetic-fact-csrf-secret", trusted_proxy_hosts={"testclient"},
            allowed_hosts={"testserver", MACHINE_HOST}, machine_identity=identity,
            product_facts_write=facts, product_variant_dimensions=dims)
    url = f"/machine/v1/products/{product.product_key}/structure/facts"
    payload = {**FACT, "expected_revision_id": "facts-source", "target": "style", "style_id": "fact-style"}
    with TestClient(build()) as client:
        response = client.post(url, headers=HEADERS, json=payload)
        assert response.status_code == 200, response.text
    with TestClient(build()) as client:
        replay = client.post(url, headers=HEADERS, json=payload)
        assert replay.status_code == 200, replay.text
        assert replay.json()["data"]["replayed"] is True
    updated = reader.get(product.product_key, response.json()["data"]["revision_id"])
    assert updated.styles[0].fields["material"].value.value == "Algodón"
    assert updated.fields == product.fields
    assert updated.styles[0].variants == product.styles[0].variants
