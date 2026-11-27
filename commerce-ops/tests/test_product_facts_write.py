from __future__ import annotations

from types import SimpleNamespace
from dataclasses import replace

import pytest

from core.v2 import FieldState, FieldValue, FormalText, ItemStatus, Product, ProductStatus, Style, Variant, VariantDims
from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import CommerceOpsError
from commerce_ops.application.mutation.executor import MutationExecutor
from commerce_ops.application.product.facts_write import ProductFactsWriteCommand, ProductFactsWriteService
from commerce_ops.cli.bootstrap import SystemClock
from commerce_ops.cli.intake_settings import load_intake_product_types
from support.product_catalog_browser_fixture import _seed_revision, build_fixture_runtime


def _ctx(key, write=True):
    caps = {Capability.READ}
    if write: caps.add(Capability.PRODUCT_WRITE)
    return ExecutionContext(actor="synthetic-admin", source=Source.CLI, capabilities=frozenset(caps), idempotency_key=key)


def _fixture(tmp_path, monkeypatch, *, archived_product=False, archived_style=False):
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    rt, _ = build_fixture_runtime(data_root=str(tmp_path), demo_identity=False)
    rt._maintenance_gate = SimpleNamespace(require_write_allowed=lambda *args: None)
    product = Product("fact-product", "fact-product", "Producto sintético", product_type_key="ai-unclassified", adapter_version="0.3.0",
        fields={"material_visual": FieldValue(FieldState.VALUE, value=FormalText("Algodón"))},
        styles=(Style("fact-style", "DEFAULT", name="Base", status=ItemStatus.ARCHIVED if archived_style else ItemStatus.ACTIVE,
            fields={"estructura": FieldValue(FieldState.VALUE, value=FormalText("Tejido"))},
            variants=(Variant("fact-variant", "DEFAULT", name="DEFAULT", dimensions=VariantDims()),)),))
    if archived_product:
        product = Product(product.product_id, product.product_key, product.name, product_type_key=product.product_type_key,
            adapter_version=product.adapter_version, status=ProductStatus.ARCHIVED,
            fields=product.fields, styles=product.styles)
    _seed_revision(rt, product, revision_id="facts-source", revision_number=1)
    reader = ProductCoreRevisionAdapter(rt.revision_files)
    def factory(checker):
        return MutationExecutor(write_lock=rt.lock, maintenance_gate=rt.maintenance_gate,
            journal_repository=rt.journal_repository, intent_repository=rt.mutation_unit_of_work,
            revision_metadata_repository=rt.revision_metadata_repository, snapshot_repository=rt.revision_files,
            unit_of_work=rt.mutation_unit_of_work, precondition_checker=checker, clock=SystemClock())
    svc = ProductFactsWriteService(product_reader=reader, revision_metadata=rt.revision_metadata_repository,
        snapshot_repository=reader, executor_factory=factory, intent_repository=rt.mutation_unit_of_work,
        product_types=load_intake_product_types())
    return rt, svc, product, reader


def _cmd(product, target="product", style_id=None, key="material_visual", value="Fibra sintética"):
    return ProductFactsWriteCommand(product_key=product.product_key, expected_revision_id="facts-source", target=target,
        style_id=style_id, key=key, value=value, change_reason="Corrección confirmada")


def test_product_write_preserves_all_data_replays_and_old_revision(tmp_path, monkeypatch):
    rt, svc, original, reader = _fixture(tmp_path, monkeypatch)
    first = svc.update(_cmd(original), _ctx("fact-product-once"))
    replay = svc.update(_cmd(original), _ctx("fact-product-once"))
    assert first.mutation.replayed is False and replay.mutation.replayed is True
    latest = rt.revision_metadata_repository.latest(original.product_key)
    assert latest
    updated = reader.get(original.product_key, latest.revision_id)
    assert updated.fields["material_visual"].value.value == "Fibra sintética"
    assert updated.name == original.name and updated.styles == original.styles
    assert updated.supplementary_facts == original.supplementary_facts
    assert updated.size_measurements == original.size_measurements
    assert reader.get(original.product_key, "facts-source") == original
    with pytest.raises(CommerceOpsError) as conflict:
        svc.update(_cmd(original, value="Otra fibra"), _ctx("fact-product-once"))
    assert conflict.value.details["reason"] == "duplicate_mutation_id"


def test_style_write_supports_missing_registered_fact_and_preserves_other_data(tmp_path, monkeypatch):
    _, svc, product, reader = _fixture(tmp_path, monkeypatch)
    result = svc.update(_cmd(product, target="style", style_id="fact-style", key="material_visual", value="Textura suave"), _ctx("style-write"))
    updated = reader.get(product.product_key, result.mutation.revision_id)
    assert updated.styles[0].fields["material_visual"].value.value == "Textura suave"
    assert updated.styles[0].fields["estructura"] == product.styles[0].fields["estructura"]
    assert updated.fields == product.fields and updated.name == product.name
    assert updated.styles[0].variants == product.styles[0].variants
    assert reader.get(product.product_key, "facts-source") == product


@pytest.mark.parametrize("target,style_id,key,reason", [
    ("product", None, "not_registered", "field_not_registered"),
    ("product", None, "supplementary_facts", "field_not_registered"),
    ("style", "fact-style", "categoria", "field_scope_mismatch"),
    ("style", "unknown-style", "material_visual", "style_missing"),
])
def test_rejections_have_precise_reasons_with_fresh_revisions(tmp_path, monkeypatch, target, style_id, key, reason):
    _, svc, product, _ = _fixture(tmp_path, monkeypatch)
    with pytest.raises(CommerceOpsError) as caught:
        svc.update(_cmd(product, target=target, style_id=style_id, key=key), _ctx("reject-"+key+target))
    assert caught.value.details["reason"] == reason


@pytest.mark.parametrize("archived_product,archived_style,target,style_id,reason", [
    (True, False, "product", None, "archived"),
    (False, True, "style", "fact-style", "style_missing"),
])
def test_archived_product_or_style_is_rejected(tmp_path, monkeypatch, archived_product, archived_style, target, style_id, reason):
    _, svc, product, _ = _fixture(tmp_path, monkeypatch, archived_product=archived_product)
    if archived_style:
        object.__setattr__(product.styles[0], "status", ItemStatus.ARCHIVED)
        svc.reader = SimpleNamespace(get=lambda *args: product)
    with pytest.raises(CommerceOpsError) as caught:
        svc.update(_cmd(product, target=target, style_id=style_id), _ctx("archived"+target))
    assert caught.value.details["reason"] == reason


def test_facts_write_requires_write_capability_and_idempotency(tmp_path, monkeypatch):
    _, svc, product, _ = _fixture(tmp_path, monkeypatch)
    with pytest.raises(CommerceOpsError):
        svc.update(_cmd(product), _ctx("readonly", write=False))
    with pytest.raises(CommerceOpsError):
        svc.update(_cmd(product), _ctx(None))


@pytest.mark.parametrize("value,reason", [("", "empty"), ("中文", "non_es_cl_text"), ("x" * 2001, "text_too_long")])
def test_value_validation_is_strict(tmp_path, monkeypatch, value, reason):
    _, svc, product, _ = _fixture(tmp_path, monkeypatch)
    with pytest.raises(CommerceOpsError) as caught:
        svc.update(_cmd(product, value=value), _ctx("invalid-"+str(len(value))))
    assert caught.value.details["reason"] == reason


def test_maintenance_gate_blocks_write(tmp_path, monkeypatch):
    from commerce_ops.application.contracts import PermissionDeniedError
    rt, svc, product, _ = _fixture(tmp_path, monkeypatch)
    class ReadOnly:
        def require_write_allowed(self, *args):
            raise PermissionDeniedError("maintenance", details={"reason": "maintenance_read_only"})
    rt._maintenance_gate = ReadOnly()
    with pytest.raises(CommerceOpsError) as caught:
        svc.update(_cmd(product), _ctx("maintenance"))
    assert caught.value.details["reason"] == "maintenance_read_only"


def test_registered_non_text_key_is_rejected(tmp_path, monkeypatch):
    from core.product_types import FieldType, IntegerConstraint
    from core.v2 import FieldScope
    _, svc, product, _ = _fixture(tmp_path, monkeypatch)
    policy = SimpleNamespace(scope=FieldScope.PRODUCT)
    fake_definition = SimpleNamespace(fields=(SimpleNamespace(field_key="material_visual", field_type=FieldType.INTEGER,
        constraints=IntegerConstraint(), scope_policies=(policy,)),))
    svc.product_types = SimpleNamespace(get=lambda *args: fake_definition)
    with pytest.raises(CommerceOpsError) as caught:
        svc.update(_cmd(product), _ctx("non-text"))
    assert caught.value.details["reason"] == "field_scope_mismatch"


@pytest.mark.parametrize("tamper", ["name", "media"])
def test_lock_time_precondition_rejects_out_of_scope_snapshot_changes(tmp_path, monkeypatch, tamper):
    from commerce_ops.application.product.facts_write import ProductFactsWritePrecondition, PRODUCT_FACTS_WRITE_OPERATION
    _, svc, product, _ = _fixture(tmp_path, monkeypatch)
    command = _cmd(product)
    current_meta = svc.metadata.get("facts-source")
    proposed_value = FormalText("Otra fibra")
    checker = ProductFactsWritePrecondition(reader=svc.reader, product_types=svc.product_types,
        command=command, previous=product.fields["material_visual"], proposed=proposed_value)
    changed = replace(product, name="Nombre ajeno")
    snapshot = svc.snapshots.make_snapshot(changed, "tampered-snapshot")
    latest = svc.metadata.latest(product.product_key)
    assert current_meta and latest
    request = SimpleNamespace(operation=PRODUCT_FACTS_WRITE_OPERATION,
        snapshot=SimpleNamespace(product_key=product.product_key, product_json=snapshot.product_json,
            media_manifest_sha256="0" * 64 if tamper == "media" else snapshot.media_manifest_sha256))
    with pytest.raises(CommerceOpsError) as caught:
        checker.check(request, latest)
    assert caught.value.details["reason"] == "facts_scope_violation"
