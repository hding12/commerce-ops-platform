"""Product management integration checks against a synthetic temporary Runtime."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core.product_types import FieldDefinition, FieldType, ProductTypeDefinition, ProductTypeRegistry, TextConstraint
from core.v2 import ItemStatus, Product, ProductStatus, Style, Variant, VariantDims
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, InvalidStateError, PermissionDeniedError
from commerce_ops.application.mutation.contracts import MutationRequest
from commerce_ops.application.product.management import (
    PRODUCT_MANAGEMENT_OPERATION,
    ProductManagementCommand,
    ProductManagementPrecondition,
)
from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.application.system.write_gate import WriteEnablePreconditions
from commerce_ops.cli.intake_settings import load_intake_product_types
from commerce_ops.cli.product_management_composition import build_product_management_service
from commerce_ops.infrastructure.sqlite.sku_repository import SQLiteSkuRegistryRepository
from support.product_catalog_browser_fixture import build_fixture_runtime
from types import SimpleNamespace


UTC = timezone.utc
PRODUCT_KEY = "calzas-rojas"


def _context(key: str, *, write: bool = True) -> ExecutionContext:
    capabilities = {Capability.READ}
    if write:
        capabilities.add(Capability.PRODUCT_WRITE)
    return ExecutionContext(
        actor="product-manager",
        source=Source.WEB,
        capabilities=frozenset(capabilities),
        request_id="management-test",
        idempotency_key=key,
    )


def _runtime(tmp_path, monkeypatch, *, enable_writes: bool = True):
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    root = tmp_path / "product-management-fixture"
    runtime, _app = build_fixture_runtime(data_root=str(root))
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(root / "data"))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(root / "secrets"))
    if enable_writes:
        runtime.maintenance_gate.enable_writes(
            ExecutionContext(actor="admin", source=Source.CLI, capabilities=frozenset(Capability)),
            reason="synthetic integration test",
            event_id="evt-product-management-test-enable",
            occurred_at=datetime(2026, 10, 7, tzinfo=UTC),
            preconditions=WriteEnablePreconditions(
                migration_complete=True,
                migration_report_sha256="cd" * 32,
                schema_current=True,
                data_root_verified=True,
                write_lock_verified=True,
            ),
        )
    service = build_product_management_service(runtime, load_intake_product_types())
    return runtime, service


def test_archive_restore_uses_revision_and_keeps_sku_assignment(tmp_path, monkeypatch) -> None:
    runtime, service = _runtime(tmp_path, monkeypatch)
    before = service.get(PRODUCT_KEY, _context("read-before"))
    assert before.status == ProductStatus.ACTIVE.value
    assert "archive" in before.actions
    sku_registry = SQLiteSkuRegistryRepository(
        runtime.database,
        clock=lambda: datetime(2026, 10, 7, tzinfo=UTC),
        write_guard=lambda: None,
    )
    allocation_before = sku_registry.get_product_allocation(PRODUCT_KEY)
    assert allocation_before is not None

    archive_command = ProductManagementCommand(
        product_key=PRODUCT_KEY,
        expected_revision_id=before.revision_id,
        action="archive",
        change_reason="合并重复商品后归档旧商品",
    )
    archive_context = _context("archive-old-product")
    archived = service.update(archive_command, archive_context)
    assert archived.status == ProductStatus.ARCHIVED.value
    assert archived.mutation.revision_id != before.revision_id
    assert sku_registry.get_product_allocation(PRODUCT_KEY) == allocation_before
    replay = service.update(archive_command, archive_context)
    assert replay.mutation.replayed is True
    assert replay.mutation.revision_id == archived.mutation.revision_id

    restored = service.update(
        ProductManagementCommand(
            product_key=PRODUCT_KEY,
            expected_revision_id=archived.mutation.revision_id,
            action="restore",
            change_reason="需要继续维护旧商品",
        ),
        _context("restore-old-product"),
    )
    assert restored.status == ProductStatus.STOPPED.value
    assert service.get(PRODUCT_KEY, _context("read-restored")).status == ProductStatus.STOPPED.value


def test_management_get_reports_only_registered_edit_fields(tmp_path, monkeypatch) -> None:
    _runtime_obj, service = _runtime(tmp_path, monkeypatch)
    from commerce_ops.infrastructure.sqlite.product_management_references import SQLiteProductManagementReferenceQuery
    assert isinstance(service._product_reference_query, SQLiteProductManagementReferenceQuery)
    view = service.get(PRODUCT_KEY, _context("read-edit-fields"))
    assert view.to_public()["editable_fields"] in (["name"], ["name", "description"])
    assert view.to_public()["actions"] == list(view.actions)
    command = ProductManagementCommand(
        product_key=PRODUCT_KEY,
        expected_revision_id=view.revision_id,
        action="edit",
        change_reason="edit product name",
        name="Calzas de prueba",
    )
    with pytest.raises(PermissionDeniedError):
        service.update(command, _context("viewer-edit", write=False))
    edited = service.update(command, _context("name-edit"))
    with pytest.raises(ConflictError):
        service.update(
            ProductManagementCommand(
                product_key=PRODUCT_KEY,
                expected_revision_id=view.revision_id,
                action="archive",
                change_reason="stale archive",
            ),
            _context("stale-archive"),
        )
    assert edited.name == "Calzas de prueba"


@pytest.mark.parametrize(
    ("field", "value"),
    (("product_type_key", "changed-type"), ("adapter_version", "9.0"), ("legacy_key", True)),
)
def test_edit_precondition_rejects_identity_field_drift(tmp_path, monkeypatch, field, value) -> None:
    runtime, service = _runtime(tmp_path, monkeypatch)
    metadata = runtime.revision_metadata_repository.latest(PRODUCT_KEY)
    current = service._reader.get(PRODUCT_KEY, metadata.revision_id)
    values = {
        "product_type_key": current.product_type_key,
        "adapter_version": current.adapter_version,
        "legacy_key": current.legacy_key,
    }
    values[field] = value
    forged = Product(
        current.product_id,
        current.product_key,
        current.name,
        product_type_key=values["product_type_key"],
        adapter_version=values["adapter_version"],
        legacy_key=values["legacy_key"],
        status=current.status,
        fields=current.fields,
        styles=current.styles,
        supplementary_facts=current.supplementary_facts,
        source_description=current.source_description,
    )
    snapshot = ProductCoreRevisionAdapter(runtime.revision_files).make_snapshot(forged, "forged-management-snapshot")
    request = MutationRequest(
        mutation_id="forged-management-mutation",
        operation=PRODUCT_MANAGEMENT_OPERATION,
        context=_context("forged-identity-edit"),
        snapshot=snapshot,
        revision_number=metadata.revision_number + 1,
        parent_revision_id=metadata.revision_id,
        change_reason="forged test only",
        restored_from_revision_id=None,
    )
    precondition = ProductManagementPrecondition(
        reader=service._reader,
        expected_revision_id=metadata.revision_id,
        action="edit",
        product_types=service._product_types,
        media_evidence=service._media_evidence,
        reference_blockers=service._reference_blockers,
    )
    with pytest.raises(ConflictError, match="protected identity"):
        precondition.check(request, metadata)


def _registry_with_short_product_description_limit() -> ProductTypeRegistry:
    base_registry = load_intake_product_types()
    base = base_registry.get("ai-unclassified", "0.2.0")
    fields = tuple(
        FieldDefinition(
            item.field_key,
            item.field_type,
            TextConstraint(max_length=8),
            label_es=item.label_es,
            label_zh=item.label_zh,
            explanation_zh=item.explanation_zh,
            scope_policies=item.scope_policies,
        )
        if item.field_key == "descripcion_factual"
        else item
        for item in base.fields
    )
    definition = ProductTypeDefinition(
        product_type_key="calzado-deportivo",
        sku_category_code=base.sku_category_code,
        name_es=base.name_es,
        name_zh=base.name_zh,
        adapter_version="1.0",
        fields=fields,
        dimension_policy=base.dimension_policy,
        uniqueness=base.uniqueness,
        copy_rules=base.copy_rules,
        media_requirements=base.media_requirements,
    )
    return ProductTypeRegistry((definition,))


def test_registered_description_limit_applies_without_full_product_validation(tmp_path, monkeypatch) -> None:
    runtime, _default_service = _runtime(tmp_path, monkeypatch)
    service = build_product_management_service(runtime, _registry_with_short_product_description_limit())
    before = service.get(PRODUCT_KEY, _context("description-read"))
    assert "description" in before.editable_fields
    # The fixture product lacks publication media evidence; a name-only repair is
    # intentionally allowed without running the full activation validator.
    renamed = service.update(
        ProductManagementCommand(
            product_key=PRODUCT_KEY,
            expected_revision_id=before.revision_id,
            action="edit",
            change_reason="repair name on incomplete product",
            name="Calzas reparadas",
        ),
        _context("incomplete-product-name-repair"),
    )
    with pytest.raises(InvalidArgumentError) as error:
        service.update(
            ProductManagementCommand(
                product_key=PRODUCT_KEY,
                expected_revision_id=renamed.mutation.revision_id,
                action="edit",
                change_reason="overlong registered description",
                description="x" * 9,
            ),
            _context("overlong-description"),
        )
    assert error.value.details["reason"] == "max_length"


class _FakeSkuAssignments:
    def __init__(self, assignments, *, product_id: str = "p-calzas-rojas") -> None:
        self.assignments = assignments
        self.product_id = product_id

    def get_product_allocation(self, product_key: str):
        return SimpleNamespace(
            product_key=product_key,
            product_id=self.product_id,
            assignments=self.assignments,
        )


class _EmptyChannelAllocations:
    def get_allocations(self, _internal_sku: str):
        return ()


def _copy_product_with_variant(product: Product, *, status: ItemStatus, variant_id: str) -> Product:
    style = product.styles[0]
    extra = Variant(
        variant_id,
        variant_id,
        status=status,
        dimensions=VariantDims(color="additional-color"),
    )
    styles = (
        Style(
            style.style_id,
            style.style_key,
            name=style.name,
            status=style.status,
            fields=style.fields,
            variants=style.variants + (extra,),
        ),
    ) + product.styles[1:]
    return Product(
        product.product_id,
        product.product_key,
        product.name,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version,
        legacy_key=product.legacy_key,
        status=product.status,
        fields=product.fields,
        styles=styles,
        supplementary_facts=product.supplementary_facts,
        source_description=product.source_description,
    )


def test_sku_assignments_must_cover_active_variants_but_may_include_archived_ones(tmp_path, monkeypatch) -> None:
    _runtime_obj, service = _runtime(tmp_path, monkeypatch)
    view = service.get(PRODUCT_KEY, _context("allocation-read"))
    product = service._reader.get(PRODUCT_KEY, view.revision_id)
    assignments = service._sku_allocations.get_product_allocation(PRODUCT_KEY).assignments

    with_missing_active = _copy_product_with_variant(
        product, status=ItemStatus.ACTIVE, variant_id="unassigned-active-variant"
    )
    service._sku_allocations = _FakeSkuAssignments(assignments, product_id=product.product_id)
    with pytest.raises(InvalidStateError) as missing:
        service._reference_blockers(with_missing_active)
    assert missing.value.details["reason"] == "sku_assignments_incomplete"

    with_archived = _copy_product_with_variant(
        product, status=ItemStatus.ARCHIVED, variant_id="retained-archived-variant"
    )
    archived_assignment = SimpleNamespace(
        product_key=PRODUCT_KEY,
        variant_id="retained-archived-variant",
        internal_sku="retained-archived-sku",
    )
    service._sku_allocations = _FakeSkuAssignments(
        tuple(assignments) + (archived_assignment,), product_id=product.product_id
    )
    service._allocations = _EmptyChannelAllocations()
    assert service._reference_blockers(with_archived) == ()


def test_invalid_channel_allocation_quantity_fails_closed(tmp_path, monkeypatch) -> None:
    _runtime_obj, service = _runtime(tmp_path, monkeypatch)
    view = service.get(PRODUCT_KEY, _context("allocation-invalid-read"))
    product = service._reader.get(PRODUCT_KEY, view.revision_id)

    class InvalidQuantities:
        def get_allocations(self, _internal_sku: str):
            return (SimpleNamespace(confirmed_quantity=True, unknown_exposure_quantity=0),)

    service._allocations = InvalidQuantities()
    with pytest.raises(InvalidStateError) as error:
        service._reference_blockers(product)
    assert error.value.details["reason"] == "allocation_store_invalid"


class _FakeChannelReferences:
    def __init__(self, *, plans=(), listings=()) -> None:
        self.plans = plans
        self.listings = listings

    def list_accounts(self):
        return (SimpleNamespace(channel_account_key="channel-account"),)

    def list_plans_for_account(self, _channel_account_key: str):
        return self.plans

    def list_listings_for_account(self, _channel_account_key: str):
        return self.listings


@pytest.mark.parametrize("reference", ("plan", "listing"))
def test_any_channel_history_blocks_archive_with_truthful_message(tmp_path, monkeypatch, reference) -> None:
    _runtime_obj, service = _runtime(tmp_path, monkeypatch)
    service._product_reference_query = None
    if reference == "plan":
        service._references = _FakeChannelReferences(
            plans=(SimpleNamespace(product_key=PRODUCT_KEY, status="succeeded"),)
        )
    else:
        service._references = _FakeChannelReferences(
            listings=(SimpleNamespace(product_key=PRODUCT_KEY),)
        )
    view = service.get(PRODUCT_KEY, _context(f"read-channel-{reference}"))
    assert "archive" not in view.actions
    assert any("暂不支持移除有关联渠道历史的商品" in item["message"] for item in view.blockers)


@pytest.mark.parametrize(
    ("confirmed", "unknown"),
    ((2, 0), (0, 1)),
)
def test_registry_sku_allocation_exposure_blocks_even_without_revision_sku_ref(
    tmp_path, monkeypatch, confirmed, unknown
) -> None:
    _runtime_obj, service = _runtime(tmp_path, monkeypatch)
    view = service.get(PRODUCT_KEY, _context(f"read-channel-allocation-{confirmed}-{unknown}"))
    product = service._reader.get(PRODUCT_KEY, view.revision_id)
    assert all(variant.sku is None for style in product.styles for variant in style.variants)

    class OccupiedAllocations:
        def get_allocations(self, internal_sku: str):
            return (SimpleNamespace(
                internal_sku=internal_sku,
                confirmed_quantity=confirmed,
                unknown_exposure_quantity=unknown,
            ),)

    service._allocations = OccupiedAllocations()
    blocked = service.get(PRODUCT_KEY, _context(f"read-occupied-{confirmed}-{unknown}"))
    assert "archive" not in blocked.actions
    assert any(item["code"] == "channel_allocation_exists" for item in blocked.blockers)


def test_empty_registry_assignment_fails_closed(tmp_path, monkeypatch) -> None:
    _runtime_obj, service = _runtime(tmp_path, monkeypatch)
    view = service.get(PRODUCT_KEY, _context("read-empty-registry"))
    product = service._reader.get(PRODUCT_KEY, view.revision_id)
    service._sku_allocations = _FakeSkuAssignments((), product_id=product.product_id)
    with pytest.raises(InvalidStateError) as error:
        service._reference_blockers(product)
    assert error.value.details["reason"] == "sku_assignments_invalid"


def test_maintenance_gate_rejects_product_management_without_revision_write(tmp_path, monkeypatch) -> None:
    runtime, service = _runtime(tmp_path, monkeypatch, enable_writes=False)
    before = service.get(PRODUCT_KEY, _context("maintenance-read"))
    with pytest.raises(PermissionDeniedError):
        service.update(
            ProductManagementCommand(
                product_key=PRODUCT_KEY,
                expected_revision_id=before.revision_id,
                action="archive",
                change_reason="should be denied by maintenance gate",
            ),
            _context("maintenance-archive"),
        )
    assert runtime.revision_metadata_repository.latest(PRODUCT_KEY).revision_id == before.revision_id


def test_reusing_idempotency_key_for_different_edit_conflicts(tmp_path, monkeypatch) -> None:
    runtime, service = _runtime(tmp_path, monkeypatch)
    before = service.get(PRODUCT_KEY, _context("idem-read"))
    context = _context("same-edit-idempotency-key")
    first = service.update(
        ProductManagementCommand(
            product_key=PRODUCT_KEY,
            expected_revision_id=before.revision_id,
            action="edit",
            change_reason="first edit",
            name="First name",
        ),
        context,
    )
    with pytest.raises(ConflictError):
        service.update(
            ProductManagementCommand(
                product_key=PRODUCT_KEY,
                expected_revision_id=before.revision_id,
                action="edit",
                change_reason="different edit",
                name="Different name",
            ),
            context,
        )
    assert runtime.revision_metadata_repository.latest(PRODUCT_KEY).revision_id == first.mutation.revision_id


def test_resume_requires_full_product_type_validation(tmp_path, monkeypatch) -> None:
    runtime, _default_service = _runtime(tmp_path, monkeypatch)
    service = build_product_management_service(runtime, _registry_with_short_product_description_limit())
    before = service.get(PRODUCT_KEY, _context("resume-read-active"))
    archived = service.update(
        ProductManagementCommand(
            product_key=PRODUCT_KEY,
            expected_revision_id=before.revision_id,
            action="archive",
            change_reason="test restore path",
        ),
        _context("resume-test-archive"),
    )
    stopped = service.update(
        ProductManagementCommand(
            product_key=PRODUCT_KEY,
            expected_revision_id=archived.mutation.revision_id,
            action="restore",
            change_reason="restore without auto-resume",
        ),
        _context("resume-test-restore"),
    )
    view = service.get(PRODUCT_KEY, _context("resume-read-stopped"))
    assert view.status == ProductStatus.STOPPED.value
    assert "resume" not in view.actions
    assert view.blockers
    assert all(item.get("field") and item.get("code") for item in view.blockers)
    assert all(item.get("message") != "商品尚未通过启用校验" for item in view.blockers)
    with pytest.raises(InvalidStateError) as error:
        service.update(
            ProductManagementCommand(
                product_key=PRODUCT_KEY,
                expected_revision_id=stopped.mutation.revision_id,
                action="resume",
                change_reason="missing media must prevent resume",
            ),
            _context("resume-invalid-product"),
        )
    assert error.value.details["reason"] == "resume_validation_failed"


def test_complete_binding_proof_only_exempts_covered_history(tmp_path, monkeypatch):
    _, service = _runtime(tmp_path, monkeypatch)
    service._product_reference_query = None
    service._references = _FakeChannelReferences(
        plans=(SimpleNamespace(product_key=PRODUCT_KEY, plan_id="historic-plan"),),
        listings=(SimpleNamespace(product_key=PRODUCT_KEY, listing_key="historic-listing"),),
    )
    service._binding_archive_proof = lambda key: {
        "product_key": key, "target_product_key": "synthetic-target",
        "covered_plan_ids": ["historic-plan"], "covered_listing_keys": ["historic-listing"],
    }
    assert "archive" in service.get(PRODUCT_KEY, _context("merged-history")).actions
    service._references.plans += (SimpleNamespace(product_key=PRODUCT_KEY, plan_id="new-plan"),)
    assert "archive" not in service.get(PRODUCT_KEY, _context("new-history")).actions


def test_scoped_reference_query_checks_only_target_rows_and_preserves_proof_coverage(tmp_path, monkeypatch):
    _, service = _runtime(tmp_path, monkeypatch)
    calls = []

    class ScopedReferences:
        def list_product_references(self, product_key):
            calls.append(product_key)
            return {
                "plans": ({"product_key": product_key, "channel_account_key": "acct-a", "plan_id": "covered-plan"},),
                "listings": ({"product_key": product_key, "channel_account_key": "acct-b", "listing_key": "covered-listing"},),
            }

    service._product_reference_query = ScopedReferences()
    service._references = object()  # Fast path must not enumerate account-wide data.
    service._binding_archive_proof = lambda key: {
        "product_key": key, "target_product_key": "synthetic-target",
        "covered_plan_ids": ["covered-plan"], "covered_listing_keys": ["covered-listing"],
    }
    assert "archive" in service.get(PRODUCT_KEY, _context("scoped-covered-history")).actions
    assert calls == [PRODUCT_KEY]

    service._product_reference_query = ScopedReferences()
    service._binding_archive_proof = lambda key: {
        "product_key": key, "target_product_key": "synthetic-target",
        "covered_plan_ids": ["different-plan"], "covered_listing_keys": ["covered-listing"],
    }
    assert "archive" not in service.get(PRODUCT_KEY, _context("scoped-uncovered-history")).actions


def test_scoped_reference_query_malformed_result_fails_closed(tmp_path, monkeypatch):
    _, service = _runtime(tmp_path, monkeypatch)
    service._product_reference_query = SimpleNamespace(
        list_product_references=lambda _key: {"plans": ({"product_key": "other", "plan_id": "p", "channel_account_key": "a"},), "listings": ()}
    )
    with pytest.raises(InvalidStateError) as error:
        service.get(PRODUCT_KEY, _context("scoped-invalid-reference"))
    assert error.value.details["reason"] == "reference_store_invalid"


def test_binding_proof_never_exempts_remaining_inventory_exposure(tmp_path, monkeypatch):
    _, service = _runtime(tmp_path, monkeypatch)
    service._binding_archive_proof = lambda key: {
        "product_key": key, "target_product_key": "synthetic-target",
        "covered_plan_ids": ["historic-plan"], "covered_listing_keys": ["historic-listing"],
    }
    service._allocations = SimpleNamespace(get_allocations=lambda sku: (
        SimpleNamespace(confirmed_quantity=1, unknown_exposure_quantity=0),
    ))
    assert "archive" not in service.get(PRODUCT_KEY, _context("remaining-exposure")).actions


@pytest.mark.parametrize("proof", [
    {"product_key": "other", "target_product_key": "target"},
    {"product_key": PRODUCT_KEY, "target_product_key": PRODUCT_KEY},
    {"product_key": PRODUCT_KEY, "target_product_key": "target", "covered_plan_ids": [], "covered_listing_keys": []},
])
def test_invalid_binding_proof_cannot_bypass_archive_guard(tmp_path, monkeypatch, proof):
    _, service = _runtime(tmp_path, monkeypatch)
    service._binding_archive_proof = lambda key: proof
    with pytest.raises(InvalidStateError):
        service.get(PRODUCT_KEY, _context("bad-proof"))
