from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

import product_measure_correction as subject
from core.v2 import (FieldState, FieldValue, FormalText, Product, ProductStatus,
                     SkuBasis, SkuRef, Style, Variant)
from commerce_ops.application.contracts import (
    Capability, ConfigurationError, ConflictError, ExecutionContext, PermissionDeniedError, Role, Source,
    capabilities_for_role,
)
from commerce_ops.application.mutation import MutationExecutor, MutationRequest
from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.cli.bootstrap import SystemClock, initialize_runtime, open_runtime
from commerce_ops.cli.intake_settings import load_intake_product_types
from commerce_ops.config import RuntimeConfig
from product_measure_correction import (
    OPERATION, ProductMeasureCorrection, _target_fingerprint, _updated_product,
)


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
    definition = next(registry.require(key, version)
        for key in registry.type_keys() for version in registry.versions(key)
        if any(f.field_key == "medidas" for f in registry.require(key, version).fields))
    product = Product("synthetic-product", "synthetic-measures", "Alfombra de prueba",
        product_type_key=definition.product_type_key, adapter_version=definition.adapter_version,
        fields={"medidas": FieldValue(FieldState.VALUE, value=FormalText("30 x 40 cm"))},
        styles=[Style("synthetic-style", "DEFAULT", name="Base", variants=[
            Variant("synthetic-variant", "DEFAULT", sku=SkuRef(
                "SYN-0001-DFT-NA-NA", SkuBasis("DEFAULT")))])])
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

    first = products.make_snapshot(product, "seed-rev")
    executor_factory(SimpleNamespace(check=lambda request, latest: None)).execute(MutationRequest(
        mutation_id="seed", operation="product.seed", context=admin_context,
        snapshot=first, revision_number=1, parent_revision_id=None,
        change_reason="synthetic fixture", restored_from_revision_id=None))
    app = ProductMeasureCorrection(metadata=runtime.revision_metadata_repository,
        products=products, snapshots=products, registry=registry,
        executor_factory=lambda checker: executor_factory(checker),
        context=admin_context)
    return runtime, products, registry, product, app, executor_factory


def _preview(app):
    return app.preview(product_key="synthetic-measures", expected_revision_id="seed-rev",
        expected_old="30 x 40 cm", new_value="35 x 45 cm",
        reason="Correct synthetic measurement", idempotency_key="measure-fix-01")


def _apply(app, fingerprint):
    return app.apply(product_key="synthetic-measures", expected_revision_id="seed-rev",
        expected_old="30 x 40 cm", new_value="35 x 45 cm",
        reason="Correct synthetic measurement", idempotency_key="measure-fix-01",
        confirmed_fingerprint=fingerprint)


def test_measurement_revision_changes_only_medidas_and_replay_is_stable(tmp_path):
    runtime, products, _registry, original, app, _factory = _fixture(tmp_path)
    manifest = _preview(app)
    result = _apply(app, manifest["fingerprint"])
    replay = _apply(app, manifest["fingerprint"])
    latest = runtime.revision_metadata_repository.latest(original.product_key)
    updated = products.get(original.product_key, latest.revision_id)
    expected = _updated_product(original, load_intake_product_types(), "35 x 45 cm")
    assert result["status"] == "completed" and not result["replayed"]
    assert replay["replayed"] is True
    assert updated == expected
    assert updated.fields["medidas"].value.value == "35 x 45 cm"
    assert products.get(original.product_key, "seed-rev") == original
    with pytest.raises(ConflictError):
        app.apply(product_key=original.product_key, expected_revision_id="seed-rev",
            expected_old="30 x 40 cm", new_value="37 x 47 cm",
            reason="Stale synthetic correction", idempotency_key="measure-fix-stale",
            confirmed_fingerprint=_target_fingerprint(product_key=original.product_key,
                expected_revision_id="seed-rev", expected_old="30 x 40 cm",
                new_value="37 x 47 cm", reason="Stale synthetic correction",
                idempotency_key="measure-fix-stale"))
    assert runtime.revision_metadata_repository.latest(original.product_key).revision_id == result["revision_id"]
    events = [event for event in runtime.audit_repository.list(limit=50) if event.action == OPERATION]
    assert len(events) == 1


def test_stale_revision_and_wrong_role_are_rejected(tmp_path):
    _runtime, _products, _registry, _original, app, _factory = _fixture(tmp_path)
    with pytest.raises(ConflictError):
        app.preview(product_key="synthetic-measures", expected_revision_id="stale",
            expected_old="30 x 40 cm", new_value="35 x 45 cm",
            reason="Correct synthetic measurement", idempotency_key="stale")
    editor = ExecutionContext(actor="synthetic-editor", source=Source.CLI,
        capabilities=frozenset({Capability.PRODUCT_WRITE}), request_id="editor")
    denied = ProductMeasureCorrection(metadata=app.metadata, products=app.products,
        snapshots=app.snapshots, registry=app.registry, executor_factory=app.executor_factory,
        context=editor)
    with pytest.raises(PermissionDeniedError):
        _preview(denied)


def test_maintenance_gate_blocks_write_without_creating_revision(tmp_path):
    runtime, products, registry, original, _app, factory = _fixture(tmp_path)
    app = ProductMeasureCorrection(metadata=runtime.revision_metadata_repository,
        products=products, snapshots=products, registry=registry,
        executor_factory=lambda checker: factory(checker, maintenance_gate=_DenyGate()),
        context=ExecutionContext(actor="synthetic-admin", source=Source.CLI,
            capabilities=capabilities_for_role(Role.ADMIN), request_id="gate"))
    manifest = _preview(app)
    with pytest.raises(PermissionDeniedError):
        _apply(app, manifest["fingerprint"])
    assert runtime.revision_metadata_repository.latest(original.product_key).revision_id == "seed-rev"


def test_confirmation_scope_protects_other_fields_and_media(tmp_path):
    runtime, products, registry, original, app, factory = _fixture(tmp_path)
    manifest = _preview(app)
    altered = replace(original, name="tampered")
    snapshot = products.make_snapshot(altered, "tampered-rev")
    checker = __import__("product_measure_correction").MeasureCorrectionPrecondition(
        products=products, snapshots=products, registry=registry,
        product_key=original.product_key, expected_revision_id="seed-rev",
        expected_old="30 x 40 cm", new_value="35 x 45 cm")
    request = MutationRequest(mutation_id="tamper", operation=OPERATION,
        context=app.context, snapshot=snapshot, revision_number=2,
        parent_revision_id="seed-rev", change_reason="tamper",
        restored_from_revision_id=None)
    with pytest.raises(ConflictError):
        checker.check(request, runtime.revision_metadata_repository.latest(original.product_key))
    altered_media = replace(original, fields={**original.fields,
        "medidas": FieldValue(FieldState.VALUE, value=FormalText("35 x 45 cm"))})
    snapshot = products.make_snapshot(altered_media, "media-tamper-rev")
    snapshot = replace(snapshot, media_manifest_json=b'{"tampered":true}')
    request = replace(request, snapshot=snapshot)
    with pytest.raises(ConflictError):
        checker.check(request, runtime.revision_metadata_repository.latest(original.product_key))
    with pytest.raises(ConflictError):
        _apply(app, "0" * 64)


def test_idempotency_key_reuse_with_changed_target_conflicts(tmp_path):
    _runtime, _products, _registry, _original, app, _factory = _fixture(tmp_path)
    manifest = _preview(app)
    _apply(app, manifest["fingerprint"])
    with pytest.raises(ConflictError):
        app.apply(product_key="synthetic-measures", expected_revision_id="seed-rev",
        expected_old="30 x 40 cm", new_value="36 x 46 cm",
        reason="Correct synthetic measurement", idempotency_key="measure-fix-01",
        confirmed_fingerprint=_target_fingerprint(
            product_key="synthetic-measures", expected_revision_id="seed-rev",
            expected_old="30 x 40 cm", new_value="36 x 46 cm",
            reason="Correct synthetic measurement", idempotency_key="measure-fix-01"))


def test_revision_storage_owner_guard_accepts_owner_and_rejects_other_uid(tmp_path):
    storage = tmp_path / "revisions"
    storage.mkdir()
    owner_uid = storage.stat().st_uid
    subject._require_revision_storage_owner(storage, effective_uid=owner_uid)
    with pytest.raises(ConfigurationError) as raised:
        subject._require_revision_storage_owner(storage, effective_uid=owner_uid + 1)
    assert getattr(raised.value, "details", {}).get("reason") == "revision_storage_owner_required"


def test_preview_does_not_require_revision_storage_owner(monkeypatch, capsys):
    calls = []

    class _Auth:
        def require_system_operator(self):
            return None

    class _App:
        def preview(self, **kwargs):
            return {"preview": True}

    monkeypatch.setattr(subject, "_build_application",
                        lambda *, require_write=False: (calls.append(require_write) or _App(), _Auth()))
    assert subject.main(["preview", "--product-key", "synthetic", "--expected-revision", "rev",
        "--expected-old", "old", "--new-value", "new", "--reason", "synthetic test",
        "--idempotency-key", "preview-test"]) == 0
    assert calls == [False]
    assert '"preview": true' in capsys.readouterr().out
