from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from core.product_types import FieldType, IntegerConstraint, ProductTypeRegistry, ScopeFieldPolicy
from core.v2 import FieldScope, FieldState, FieldValue, FormalText, Product, ProductStatus, Style, Variant, VariantDims
from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import CommerceOpsError
from commerce_ops.application.product.text_fields import ProductTextFieldCommand
from commerce_ops.cli.intake_settings import load_intake_product_types
from commerce_ops.cli.text_fields_composition import build_product_text_field_service
from support.product_catalog_browser_fixture import _seed_revision, build_fixture_runtime


def _context(key: str, *, write: bool = True) -> ExecutionContext:
    capabilities = {Capability.READ}
    if write:
        capabilities.add(Capability.PRODUCT_WRITE)
    return ExecutionContext(actor="synthetic-admin", source=Source.CLI,
        capabilities=frozenset(capabilities), idempotency_key=key)


def _fixture(tmp_path, monkeypatch):
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    runtime, _ = build_fixture_runtime(data_root=str(tmp_path), demo_identity=False)
    runtime._maintenance_gate = SimpleNamespace(require_write_allowed=lambda *args: None)
    product = Product(
        product_id="text-test-product", product_key="text-test-product",
        name="Producto sintético", product_type_key="ai-unclassified", adapter_version="0.3.0",
        fields={"material_visual": FieldValue(FieldState.VALUE, value=FormalText("Algodón suave"))},
        styles=(Style("text-style", "DEFAULT", name="Base", variants=(
            Variant("text-variant", "DEFAULT", name="DEFAULT", dimensions=VariantDims()),
        )),),
        source_description="nota interna",
    )
    _seed_revision(runtime, product, revision_id="text-source-revision", revision_number=1)
    service = build_product_text_field_service(runtime, load_intake_product_types())
    return runtime, service, product


def test_text_field_update_replays_and_preserves_all_other_product_data(tmp_path, monkeypatch):
    runtime, service, original = _fixture(tmp_path, monkeypatch)
    command = ProductTextFieldCommand(
        product_key=original.product_key, expected_revision_id="text-source-revision",
        field_key="material_visual", value="Fibra de bambú suave",
        change_reason="Corrección explícita de composición visual",
    )
    first = service.update(command, _context("text-field-once"))
    replay = service.update(command, _context("text-field-once"))
    assert first.mutation.replayed is False
    assert replay.mutation.replayed is True
    assert first.mutation.revision_id == replay.mutation.revision_id
    latest = runtime.revision_metadata_repository.latest(original.product_key)
    assert latest is not None and latest.revision_id == first.mutation.revision_id
    updated = ProductCoreRevisionAdapter(runtime.revision_files).get(original.product_key, latest.revision_id)
    assert updated.fields["material_visual"].value.value == "Fibra de bambú suave"
    assert updated.name == original.name
    assert updated.source_description == original.source_description
    assert updated.styles == original.styles
    assert updated.supplementary_facts == original.supplementary_facts
    assert updated.size_measurements == original.size_measurements
    assert updated.status == original.status
    old = ProductCoreRevisionAdapter(runtime.revision_files).get(original.product_key, "text-source-revision")
    assert old == original
    with pytest.raises(CommerceOpsError):
        service.update(command, _context("text-field-second-mutation"))


def test_same_key_different_body_conflicts_and_maintenance_gate_blocks(tmp_path, monkeypatch):
    runtime, service, product = _fixture(tmp_path, monkeypatch)
    command = ProductTextFieldCommand(product_key=product.product_key,
        expected_revision_id="text-source-revision", field_key="material_visual",
        value="Fibra de bambú", change_reason="synthetic")
    service.update(command, _context("same-key"))
    with pytest.raises(CommerceOpsError) as conflict:
        service.update(replace(command, value="Otra fibra"), _context("same-key"))
    assert conflict.value.details["reason"] == "duplicate_mutation_id"

    class Blocked:
        def require_write_allowed(self, *args):
            from commerce_ops.application.contracts.errors import PermissionDeniedError
            raise PermissionDeniedError("maintenance", details={"reason": "maintenance_read_only"})

    runtime._maintenance_gate = Blocked()
    fresh_product = replace(product, product_key="text-maintenance-product", product_id="text-maintenance-product")
    _seed_revision(runtime, fresh_product, revision_id="maintenance-source", revision_number=1)
    blocked_service = build_product_text_field_service(runtime, load_intake_product_types())
    blocked_command = replace(command, product_key=fresh_product.product_key,
        expected_revision_id="maintenance-source")
    with pytest.raises(CommerceOpsError) as denied:
        blocked_service.update(blocked_command, _context("maintenance"))
    assert denied.value.details["reason"] == "maintenance_read_only"


@pytest.mark.parametrize("field_key,value,reason", [
    ("missing", "texto", "field_not_registered"),
    ("material_visual", "  ", "empty"),
    ("material_visual", "x" * 2001, "text_too_long"),
], ids=["unregistered", "blank", "constraint-max-plus-one"])
def test_text_field_rejects_unknown_and_invalid_values(tmp_path, monkeypatch, field_key, value, reason):
    _, service, product = _fixture(tmp_path, monkeypatch)
    command = ProductTextFieldCommand(product_key=product.product_key,
        expected_revision_id="text-source-revision", field_key=field_key,
        value=value, change_reason="synthetic")
    with pytest.raises(CommerceOpsError) as caught:
        service.update(command, _context("invalid-" + field_key + str(len(value))))
    assert caught.value.details["reason"] == reason


def test_text_field_requires_product_write_and_rejects_stale_revision(tmp_path, monkeypatch):
    runtime, service, product = _fixture(tmp_path, monkeypatch)
    command = ProductTextFieldCommand(product_key=product.product_key,
        expected_revision_id="text-source-revision", field_key="material_visual",
        value="Fibra de bambú", change_reason="synthetic")
    with pytest.raises(CommerceOpsError) as denied:
        service.update(command, _context("no-write", write=False))
    assert denied.value.details["reason"] == "product_write_required"
    with pytest.raises(CommerceOpsError) as stale:
        service.update(replace(command, expected_revision_id="not-current"), _context("stale"))
    assert stale.value.details["reason"] == "revision_conflict"
    assert runtime.revision_metadata_repository.latest(product.product_key).revision_id == "text-source-revision"


def test_text_field_archived_product_requires_restore(tmp_path, monkeypatch):
    runtime, service, product = _fixture(tmp_path, monkeypatch)
    archived = replace(product, status=ProductStatus.ARCHIVED)
    _seed_revision(runtime, archived, revision_id="text-archived-revision", revision_number=2,
        parent_revision_id="text-source-revision")
    command = ProductTextFieldCommand(product_key=product.product_key,
        expected_revision_id="text-archived-revision", field_key="material_visual",
        value="Fibra de bambú", change_reason="synthetic")
    with pytest.raises(CommerceOpsError) as caught:
        service.update(command, _context("archived"))
    assert caught.value.details["reason"] == "archived"


def test_text_field_definition_must_be_product_scoped(tmp_path, monkeypatch):
    runtime, _, product = _fixture(tmp_path, monkeypatch)
    registry = load_intake_product_types()
    definition = registry.get("ai-unclassified", "0.3.0")
    field = next(item for item in definition.fields if item.field_key == "material_visual")
    style_only = replace(field, scope_policies=(ScopeFieldPolicy(FieldScope.STYLE, False, frozenset()),))
    custom_definition = replace(definition, fields=tuple(
        style_only if item.field_key == field.field_key else item for item in definition.fields))
    custom_registry = ProductTypeRegistry((custom_definition,))
    service = build_product_text_field_service(runtime, custom_registry)
    command = ProductTextFieldCommand(product_key=product.product_key,
        expected_revision_id="text-source-revision", field_key="material_visual",
        value="Fibra de bambú", change_reason="synthetic")
    with pytest.raises(CommerceOpsError) as caught:
        service.update(command, _context("style-only"))
    assert caught.value.details["reason"] == "field_not_product_text"


def test_text_field_rejects_registered_nontext_definition(tmp_path, monkeypatch):
    runtime, _, product = _fixture(tmp_path, monkeypatch)
    registry = load_intake_product_types()
    definition = registry.get("ai-unclassified", "0.3.0")
    field = next(item for item in definition.fields if item.field_key == "material_visual")
    integer_field = replace(field, field_type=FieldType.INTEGER, constraints=IntegerConstraint())
    custom_definition = replace(definition, fields=tuple(
        integer_field if item.field_key == field.field_key else item for item in definition.fields))
    service = build_product_text_field_service(runtime, ProductTypeRegistry((custom_definition,)))
    command = ProductTextFieldCommand(product_key=product.product_key,
        expected_revision_id="text-source-revision", field_key="material_visual",
        value="Fibra de bambú", change_reason="synthetic")
    with pytest.raises(CommerceOpsError) as caught:
        service.update(command, _context("nontext"))
    assert caught.value.details["reason"] == "field_not_product_text"


def test_facts_projection_includes_formal_product_facts_but_not_source_description(tmp_path, monkeypatch):
    runtime, _, product = _fixture(tmp_path, monkeypatch)
    from commerce_ops.cli.structure_composition import build_product_structure_service

    structure = build_product_structure_service(runtime, load_intake_product_types())
    facts = structure.facts(product.product_key, _context("facts-read"))
    projected = facts["product"]
    assert "supplementary_facts" in projected
    assert "size_measurements" in projected
    assert "source_description" not in projected

