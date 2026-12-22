from dataclasses import replace

import pytest
from core.v2 import FieldState, FieldValue, FormalText
from commerce_ops.application.contracts import ConflictError, InvalidArgumentError, InvalidStateError, PermissionDeniedError
from commerce_ops.application.product.edit import ProductEdits, apply_fields, project
from commerce_ops.application.system.product_access import MCP_EDITS
from commerce_ops.cli.product_fact_mutations_composition import build_product_fact_mutation_services
from commerce_ops.cli.product_management_composition import build_product_management_service
from commerce_ops.cli.source_description_composition import build_source_description_service
from commerce_ops.cli.intake_settings import load_intake_product_types
from commerce_ops.mcp.edit import Proposal
from test_product_facts_write import _fixture, _ctx
from test_product_management import _runtime, PRODUCT_KEY


def editor(rt):
    facts, dims = build_product_fact_mutation_services(rt, load_intake_product_types())
    return ProductEdits(facts, build_product_management_service(rt), dims, build_source_description_service(rt))


def prepare(service, key, changes, idem, scopes=MCP_EDITS):
    latest = service.facts.metadata.latest(key)
    body = Proposal(product_key=key, expected_revision_id=latest.revision_id,
                    changes=changes, change_reason="Corrección")
    return service.prepare(_ctx(idem), scopes, key, body.expected_revision_id, body.change_reason,
                           [c.model_dump() for c in body.changes], preview=True)


def save(prepared):
    before, after, req, checker, factory = prepared
    return factory(checker).execute(req)


def test_atomic_multi_field_and_supplement(tmp_path, monkeypatch):
    rt, facts, p, reader = _fixture(tmp_path, monkeypatch)
    svc = editor(rt)
    edits = [
        dict(kind="name", value="Nombre nuevo"),
        dict(kind="field", key="descripcion_factual", action="set", value="Tejido liviano"),
        dict(kind="field", key="material_visual", action="clear"),
        dict(kind="field", key="estructura", style_id="fact-style", action="set", value="Liso"),
        dict(kind="supplement", key="tejido_extra", action="set", name_es="Tejido",
             value_es="Lino", confidence="medium"),
    ]
    key = p.product_key
    with pytest.raises(PermissionDeniedError):
        prepare(svc, key, edits, "no-access", {"product.mcp.copy"})
    for change in [edits[0], dict(kind="field", key="invented", action="clear"),
                   dict(kind="field", key="estructura", style_id="fact-style", action="inherit")]:
        with pytest.raises(InvalidArgumentError):
            prepare(svc, key, [edits[0], change], "invalid")
    first = prepare(svc, key, edits, "multi")
    stale = prepare(svc, key, edits[:1], "conflict")
    assert facts.metadata.latest(key).revision_id == "facts-source"
    old, new, request, check, factory = first
    with pytest.raises(ConflictError):
        check.check(replace(request, snapshot=stale[2].snapshot), facts.metadata.latest(key))
    result = save(first)
    assert save(first).replayed
    with pytest.raises(ConflictError):
        save(stale)
    assert facts.metadata.latest(key).revision_number == 2
    updated = reader.get(key, result.revision_id)
    assert updated.name.value == "Nombre nuevo"
    assert updated.fields["material_visual"].state is FieldState.UNSET
    assert updated.fields["descripcion_factual"].value.value == "Tejido liviano"
    assert updated.styles[0].fields["estructura"].value.value == "Liso"
    assert updated.supplementary_facts[0].value_es.value == "Lino"
    clear = dict(kind="supplement", key="tejido_extra", action="clear")
    assert not reader.get(key, save(prepare(svc, key, [clear], "clear")).revision_id).supplementary_facts


def test_explicit_inheritance(tmp_path, monkeypatch):
    _, f, p, _ = _fixture(tmp_path, monkeypatch)
    p = replace(p, product_type_key="shawl", adapter_version="1.0.0",
                fields={"marca": FieldValue(FieldState.VALUE, value=FormalText("Marca"))})
    change = dict(kind="field", key="marca", style_id="fact-style", action="inherit")
    new = apply_fields(p, f.product_types, [change])
    assert project(new, change)["state"] == "inherit"
    with pytest.raises(InvalidArgumentError):
        apply_fields(new, f.product_types, [dict(kind="field", key="marca", action="clear")])


def test_status_transitions(tmp_path, monkeypatch):
    rt, service = _runtime(tmp_path, monkeypatch)
    svc = editor(rt)
    for action, expected in [("archive", "archived"), ("restore", "stopped")]:
        prepared = prepare(svc, PRODUCT_KEY, [dict(kind="status", action=action)], action)
        save(prepared)
        assert service.get(PRODUCT_KEY, _ctx("read")).status.lower() == expected


    # 合成旧商品的类型版本未注册，恢复运营必须被阻止。
    with pytest.raises(InvalidStateError):
        prepare(svc, PRODUCT_KEY, [dict(kind="status", action="resume")], "resume")


def test_dimensions(tmp_path, monkeypatch):
    from test_product_variant_dimensions import _fixture as dimensions
    rt, _, p, v = dimensions(tmp_path, monkeypatch)
    svc = editor(rt)
    change = dict(kind="dimensions", variant_id="v1", dimensions=dict(color="verde", size="m"))
    result = save(prepare(svc, p.product_key, [change], "edit-variant"))
    updated = svc.facts.reader.get(p.product_key, result.revision_id).styles[0].variants[1]
    assert updated.sku == v.sku and updated.dimensions.color == "verde" and updated.dimensions.size == "m"


def test_type_source(tmp_path, monkeypatch):
    rt, f, p, reader = _fixture(tmp_path, monkeypatch)
    svc = editor(rt)
    for i, change in enumerate([
        dict(kind="source", value="内部测试"),
        dict(kind="type", target_key="alfombras", target_version="0.3.0"),
    ]):
        save(prepare(svc, p.product_key, [change], "test-"+str(i)))
    current = reader.get(p.product_key, f.metadata.latest(p.product_key).revision_id)
    assert current.product_type_key == "alfombras"
    assert current.source_description == "内部测试"
    assert current.styles == p.styles


def test_preview_expiry_owner_and_maintenance(tmp_path, monkeypatch):
    rt, _ = _runtime(tmp_path, monkeypatch, enable_writes=False)
    svc = editor(rt)
    before = svc.facts.metadata.latest(PRODUCT_KEY)
    proposal = dict(product_key=PRODUCT_KEY, expected_revision_id=before.revision_id,
                    change_reason="Prueba", changes=[dict(kind="status", action="archive")])
    ctx = _ctx("placeholder")
    code = svc.edit(ctx, MCP_EDITS, proposal)["confirmation_id"]
    with pytest.raises(ConflictError):
        svc.edit(replace(ctx, actor="another"), MCP_EDITS, proposal, code)
    with pytest.raises(PermissionDeniedError):
        svc.edit(ctx, MCP_EDITS, proposal, code)
    assert svc.facts.metadata.latest(PRODUCT_KEY) == before
    import time
    from types import SimpleNamespace
    monkeypatch.setattr("commerce_ops.application.product.edit.time",
                        SimpleNamespace(monotonic=lambda: time.monotonic()+301))
    with pytest.raises(ConflictError):
        svc.edit(ctx, MCP_EDITS, proposal, code)


def test_discovery_matches_field_actions(tmp_path, monkeypatch):
    rt, f, p, reader = _fixture(tmp_path, monkeypatch)
    svc = editor(rt)
    caps = svc.capabilities(_ctx("read"), {"product.mcp.facts"}, p.product_key)
    assert caps["revision_id"] == "facts-source"
    assert caps["type_targets"] == [] and caps["status_candidates"] == []
    assert all(row["required_scope"] == "product.mcp.facts" for row in caps["fields"])
    for row in caps["fields"]:
        assert "inherit" not in row["actions"]
    assert svc.capabilities(_ctx("read"), set(), p.product_key)["fields"] == []
    targets = svc.capabilities(_ctx("read"), {"product.mcp.type"}, p.product_key)["type_targets"]
    assert {"target_key":"alfombras","target_version":"0.3.0"} in targets
