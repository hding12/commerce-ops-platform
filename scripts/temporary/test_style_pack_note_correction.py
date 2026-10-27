from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

import style_pack_note_correction as subject
from core.v2 import (
    FieldScope, FieldState, FieldValue, FormalText, Product, ProductStatus,
    SkuBasis, SkuRef, Style, Variant,
)
from commerce_ops.application.contracts import (
    Capability, ConflictError, ExecutionContext, PermissionDeniedError,
    Role, Source, capabilities_for_role,
)
from commerce_ops.application.mutation import MutationExecutor, MutationRequest
from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.cli.bootstrap import SystemClock, initialize_runtime, open_runtime
from commerce_ops.cli.intake_settings import load_intake_product_types
from commerce_ops.config import RuntimeConfig
from style_pack_note_correction import OPERATION, StylePackNoteCorrection


class _AllowGate:
    def require_write_allowed(self, context, operation):
        return None


class _DenyGate:
    def require_write_allowed(self, context, operation):
        raise PermissionDeniedError("writes are disabled", details={"reason": "maintenance_read_only"})


def _fixture(tmp_path, *, context=None, gate=None):
    config = RuntimeConfig(data_root=str(tmp_path / "data"), secrets_root=str(tmp_path / "secrets"))
    initialize_runtime(config)
    runtime = open_runtime(config)
    products = ProductCoreRevisionAdapter(runtime.revision_files)
    registry = load_intake_product_types()
    definition = next(
        registry.require(key, version)
        for key in registry.type_keys() for version in registry.versions(key)
        if any(field.field_key == "parametros_usuario" and any(
            policy.scope is FieldScope.STYLE for policy in field.scope_policies
        ) for field in registry.require(key, version).fields)
    )
    note = lambda value: FieldValue(FieldState.VALUE, value=FormalText(value))
    styles = (
        Style("style-target", "TARGET", name="Alfombra principal",
              fields={"parametros_usuario": note("Nota sintética de empaque anterior")},
              variants=(Variant("variant-target", "TARGET-DEFAULT", sku=SkuRef(
                  "SYN-0001-DFT-NA-NA", SkuBasis("TARGET"))),)),
        Style("style-other", "OTHER", name="Alfombra secundaria",
              fields={"parametros_usuario": note("Nota sintética de otra variedad")},
              variants=(Variant("variant-other", "OTHER-DEFAULT", sku=SkuRef(
                  "SYN-0002-DFT-NA-NA", SkuBasis("OTHER"))),)),
    )
    product = Product("synthetic-product", "synthetic-style-pack", "Alfombra de prueba",
        product_type_key=definition.product_type_key, adapter_version=definition.adapter_version,
        fields={"funcion": note("Uso doméstico")}, styles=styles)
    admin_context = context or ExecutionContext(actor="synthetic-admin", source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN), request_id="fixture-seed")

    def executor_factory(checker, maintenance_gate=None):
        return MutationExecutor(write_lock=runtime.lock,
            maintenance_gate=maintenance_gate or gate or _AllowGate(),
            journal_repository=runtime.journal_repository,
            intent_repository=runtime.mutation_unit_of_work,
            revision_metadata_repository=runtime.revision_metadata_repository,
            snapshot_repository=runtime.revision_files,
            unit_of_work=runtime.mutation_unit_of_work,
            precondition_checker=checker, clock=SystemClock())

    seed_snapshot = products.make_snapshot(product, "seed-rev")
    executor_factory(SimpleNamespace(check=lambda request, latest: None)).execute(MutationRequest(
        mutation_id="seed", operation="product.seed", context=admin_context,
        snapshot=seed_snapshot, revision_number=1, parent_revision_id=None,
        change_reason="synthetic fixture", restored_from_revision_id=None))
    app = StylePackNoteCorrection(metadata=runtime.revision_metadata_repository,
        products=products, snapshots=products, registry=registry,
        executor_factory=lambda checker: executor_factory(checker), context=admin_context)
    return runtime, products, registry, product, app, executor_factory


def _preview(app, **overrides):
    values = dict(product_key="synthetic-style-pack", style_id="style-target",
        expected_revision_id="seed-rev", expected_old="Nota sintética de empaque anterior",
        new_value="Nota sintética corregida", reason="Corregir nota de prueba",
        idempotency_key="style-pack-note-fix-01")
    values.update(overrides)
    return app.preview(**values)


def _apply(app, fingerprint, **overrides):
    values = dict(product_key="synthetic-style-pack", style_id="style-target",
        expected_revision_id="seed-rev", expected_old="Nota sintética de empaque anterior",
        new_value="Nota sintética corregida", reason="Corregir nota de prueba",
        idempotency_key="style-pack-note-fix-01", confirmed_fingerprint=fingerprint)
    values.update(overrides)
    return app.apply(**values)


def test_style_field_revision_replay_preserves_other_style_skus_and_audit(tmp_path):
    runtime, products, registry, original, app, _factory = _fixture(tmp_path)
    preview = _preview(app)
    first = _apply(app, preview["fingerprint"])
    replay = _apply(app, preview["fingerprint"])
    latest = runtime.revision_metadata_repository.latest(original.product_key)
    updated = products.get(original.product_key, latest.revision_id)
    expected = subject._updated_product(original, "style-target", registry, "Nota sintética corregida")
    assert first["status"] == "completed" and first["replayed"] is False
    assert replay["replayed"] is True
    assert updated == expected
    assert updated.styles[0].fields["parametros_usuario"].value.value == "Nota sintética corregida"
    assert updated.styles[1] == original.styles[1]
    assert updated.styles[0].variants == original.styles[0].variants
    assert updated.fields == original.fields
    assert products.get(original.product_key, "seed-rev") == original
    events = [event for event in runtime.audit_repository.list(limit=50) if event.action == OPERATION]
    assert len(events) == 1


def test_expected_old_and_revision_conflicts_are_rejected(tmp_path):
    _runtime, _products, _registry, _original, app, _factory = _fixture(tmp_path)
    with pytest.raises(ConflictError):
        _preview(app, expected_old="different confirmed text")
    with pytest.raises(ConflictError):
        _preview(app, expected_revision_id="stale-rev")
    preview = _preview(app)
    _apply(app, preview["fingerprint"])
    with pytest.raises(ConflictError):
        _apply(app, preview["fingerprint"], idempotency_key="different-idem",
               expected_revision_id="seed-rev")


def test_admin_and_product_write_are_both_required(tmp_path):
    _runtime, products, registry, _original, app, factory = _fixture(tmp_path)
    for capabilities in (frozenset({Capability.PRODUCT_WRITE}), frozenset({Capability.ADMIN})):
        denied = StylePackNoteCorrection(metadata=app.metadata, products=products,
            snapshots=app.snapshots, registry=registry, executor_factory=app.executor_factory,
            context=ExecutionContext(actor="synthetic-denied", source=Source.CLI,
                capabilities=capabilities, request_id="denied"))
        with pytest.raises(PermissionDeniedError):
            _preview(denied)


def test_maintenance_gate_blocks_write_without_creating_revision(tmp_path):
    runtime, products, registry, original, _app, factory = _fixture(tmp_path)
    app = StylePackNoteCorrection(metadata=runtime.revision_metadata_repository,
        products=products, snapshots=products, registry=registry,
        executor_factory=lambda checker: factory(checker, maintenance_gate=_DenyGate()),
        context=ExecutionContext(actor="synthetic-admin", source=Source.CLI,
            capabilities=capabilities_for_role(Role.ADMIN), request_id="gate"))
    preview = _preview(app)
    with pytest.raises(PermissionDeniedError):
        _apply(app, preview["fingerprint"])
    assert runtime.revision_metadata_repository.latest(original.product_key).revision_id == "seed-rev"


def test_confirmation_cannot_change_another_style(tmp_path):
    runtime, products, registry, original, app, _factory = _fixture(tmp_path)
    checker = subject.StylePackNoteCorrectionPrecondition(products=products, snapshots=products,
        registry=registry, product_key=original.product_key, style_id="style-target",
        expected_revision_id="seed-rev", expected_old="Nota sintética de empaque anterior",
        new_value="Nota sintética corregida")
    tampered = replace(original, styles=(original.styles[0], replace(
        original.styles[1], fields={"parametros_usuario": FieldValue(
            FieldState.VALUE, value=FormalText("altered other style"))})))
    request = MutationRequest(mutation_id="tamper", operation=OPERATION,
        context=app.context, snapshot=products.make_snapshot(tampered, "tampered-rev"),
        revision_number=2, parent_revision_id="seed-rev", change_reason="tamper",
        restored_from_revision_id=None)
    with pytest.raises(ConflictError):
        checker.check(request, runtime.revision_metadata_repository.latest(original.product_key))
