from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

from core.v2 import (
    DEFAULT_KEY,
    MediaRef,
    Product,
    SizeMeasurementRecord,
    SizeMeasurementValue,
    Style,
    Variant,
    VariantDims,
    product_to_json,
)
from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    RevisionMetadata,
    RevisionSnapshot,
    Source,
)
from commerce_ops.application.mutation.contracts import MutationRequest
from commerce_ops.application.product.catalog import CatalogProductDetail
from commerce_ops.application.product.management import (
    PRODUCT_MANAGEMENT_OPERATION,
    ProductManagementPrecondition,
    _replace_product,
)
from commerce_ops.application.product.source_description import SourceDescriptionPrecondition
from commerce_ops.cli.inventory_composition import _InventoryWorkspaceSkuOverlay


def facts() -> tuple[SizeMeasurementRecord, ...]:
    return (SizeMeasurementRecord(
        "size-s", ("CAL-0001-AZO-UNI",), "S", "garment",
        (SizeMeasurementValue("bust", "Pecho", "cm", "84", "88"),),
        source={
            "channel": "mercado_libre", "grid_id": "grid-123", "row_id": "12345:1",
            "original_size_label": "Talla S", "imported_at": "2026-10-17T12:30:00-03:00",
        },
    ),)


def product(*, measurements: tuple[SizeMeasurementRecord, ...] = ()) -> Product:
    return Product(
        "product-1", "product-1", "Producto", product_type_key="demo", adapter_version="v1",
        size_measurements=measurements,
        styles=(Style("style-1", DEFAULT_KEY, name="Estilo", variants=(
            Variant("variant-1", DEFAULT_KEY, dimensions=VariantDims(),
                    detail_media_refs=(MediaRef("a" * 64, "demo.jpg"),)),
        )),),
    )


def test_product_management_copy_preserves_measurements() -> None:
    current = product(measurements=facts())
    assert _replace_product(current, name="Nuevo nombre").size_measurements == facts()


def test_legacy_empty_measurements_keep_their_optional_canonical_field_omitted() -> None:
    encoded = product_to_json(product())
    assert '"size_measurements"' not in encoded
    assert '"source"' not in encoded


def test_catalog_projection_exposes_public_measurement_facts() -> None:
    item = CatalogProductDetail(
        product_key="product-1", name="Producto", product_type_key="demo", status="active",
        revision_id="revision-1", revision_number=1, style_count=0, variant_count=0,
        active_variant_count=0, thumbnail_sha256=None, styles=(), size_measurements=facts(),
    )
    public = item.to_public()
    assert public["size_measurements"] == [facts()[0].to_public()]


def test_source_description_lock_scope_rejects_measurement_removal() -> None:
    current = product(measurements=facts())
    proposed = Product(
        current.product_id, current.product_key, current.name,
        product_type_key=current.product_type_key, adapter_version=current.adapter_version,
        status=current.status, fields=current.fields, styles=current.styles,
        supplementary_facts=current.supplementary_facts, source_description="new note",
    )
    snapshot = RevisionSnapshot(
        product_key=current.product_key, revision_id="revision-2",
        product_json=product_to_json(proposed).encode(), media_manifest_json=b"{}",
    )
    context = ExecutionContext(
        actor="admin", source=Source.WEB, capabilities=frozenset({Capability.PRODUCT_WRITE}),
        idempotency_key="measurement-lock-scope",
    )
    request = MutationRequest(
        mutation_id="source-description-measurement-scope",
        operation="product.source-description.update", context=context, snapshot=snapshot,
        revision_number=2, parent_revision_id="revision-1", change_reason="edit",
        restored_from_revision_id=None,
    )
    metadata = RevisionMetadata(
        revision_id="revision-1", product_key=current.product_key, revision_number=1,
        parent_revision_id=None, product_sha256="a" * 64,
        media_manifest_sha256=hashlib.sha256(b"{}").hexdigest(), mutation_id="initial",
        changed_by="admin", change_reason="create", restored_from_revision_id=None,
    )

    class Reader:
        def get(self, product_key: str, revision_id: str) -> Product:
            return current

    checker = SourceDescriptionPrecondition(
        reader=Reader(), expected_revision_id="revision-1", expected_value=None,
    )
    with pytest.raises(ConflictError) as exc:
        checker.check(request, metadata)
    assert exc.value.details["reason"] == "source_description_scope_violation"


def test_product_management_lock_scope_rejects_measurement_removal() -> None:
    current = product(measurements=facts())
    proposed = product()
    snapshot = RevisionSnapshot(
        product_key=current.product_key, revision_id="revision-2",
        product_json=product_to_json(proposed).encode(), media_manifest_json=b"{}",
    )
    context = ExecutionContext(
        actor="admin", source=Source.WEB, capabilities=frozenset({Capability.PRODUCT_WRITE}),
        idempotency_key="management-measurement-scope",
    )
    request = MutationRequest(
        mutation_id="product-management-measurement-scope",
        operation=PRODUCT_MANAGEMENT_OPERATION, context=context, snapshot=snapshot,
        revision_number=2, parent_revision_id="revision-1", change_reason="edit",
        restored_from_revision_id=None,
    )
    metadata = RevisionMetadata(
        revision_id="revision-1", product_key=current.product_key, revision_number=1,
        parent_revision_id=None, product_sha256="a" * 64,
        media_manifest_sha256=hashlib.sha256(b"{}").hexdigest(), mutation_id="initial",
        changed_by="admin", change_reason="create", restored_from_revision_id=None,
    )

    class Reader:
        def get(self, product_key: str, revision_id: str) -> Product:
            return current

    checker = ProductManagementPrecondition(
        reader=Reader(), expected_revision_id="revision-1", action="edit",
        product_types=None, media_evidence=None, reference_blockers=lambda _product: (),
    )
    with pytest.raises(ConflictError) as exc:
        checker.check(request, metadata)
    assert exc.value.details["reason"] == "management_scope_violation"


def test_inventory_sku_overlay_preserves_measurements() -> None:
    current = product(measurements=facts())
    overlay = object.__new__(_InventoryWorkspaceSkuOverlay)
    allocation = SimpleNamespace(assignments=(SimpleNamespace(
        variant_id="variant-1", internal_sku="CAL-0001-AZO-UNI",
    ),))
    updated = overlay._overlay(current, allocation)
    assert updated.size_measurements == facts()
