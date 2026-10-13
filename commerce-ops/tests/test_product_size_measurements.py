"""Focused Application boundary tests for Product size measurement records."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.v2 import Product, Style, Variant, VariantDims
from commerce_ops.application.contracts import InvalidArgumentError, InvalidStateError
from commerce_ops.application.product.size_measurements import (
    SizeMeasurementsCommand,
    SizeMeasurementsPrecondition,
    _validate_changed_refs,
)
from core.v2.size_measurements import records_from_public


def _product(*, records=()):
    return Product(
        "p-measurements", "measurements", "Producto de prueba",
        product_type_key="ropa", adapter_version="1.0",
        styles=[Style("style-main", "DEFAULT", name="Línea principal", variants=[
            Variant("variant-s", "S", dimensions=VariantDims(color="rojo", size="s")),
        ])],
        size_measurements=records,
    )


def _public_record(sku: str, *, label: str = "S", minimum: str = "48", maximum: str = "50"):
    return {
        "record_key": "chest-s",
        "sku_refs": [sku],
        "size_label": label,
        "measurement_type": "garment",
        "values": [{
            "dimension": "chest",
            "label_es": "Contorno de pecho",
            "unit": "cm",
            "minimum": minimum,
            "maximum": maximum,
        }],
    }


class _AllocationReader:
    def __init__(self, assignments):
        self.assignments = tuple(assignments)
        self.calls = 0

    def get_product_allocation(self, product_key):
        self.calls += 1
        return SimpleNamespace(product_key=product_key, assignments=self.assignments)


def _assignment(sku="CAL-000001-ROJO-S", variant_key="S"):
    return SimpleNamespace(internal_sku=sku, variant_key=variant_key)


def test_unchanged_historical_archived_sku_reference_is_preserved_but_edit_is_rejected():
    historical = records_from_public([_public_record("CAL-000001-ROJO-S")])
    product = _product(records=historical)
    # The current allocation belongs to this Product but has no active SKU for S.
    reader = _AllocationReader([_assignment("CAL-000001-ROJO-S", "missing-variant")])

    _validate_changed_refs("measurements", product, historical, historical, reader)
    edited = records_from_public([_public_record("CAL-000001-ROJO-S", maximum="52")])
    with pytest.raises(InvalidArgumentError) as error:
        _validate_changed_refs("measurements", product, historical, edited, reader)
    assert error.value.details == {"field": "records.sku_refs", "reason": "sku_not_active_for_product"}


def test_unknown_sku_is_rejected_without_revealing_value():
    product = _product()
    reader = _AllocationReader([_assignment()])
    proposed = records_from_public([_public_record("CAL-9999-STD")])

    with pytest.raises(InvalidArgumentError) as error:
        _validate_changed_refs("measurements", product, (), proposed, reader)
    assert error.value.details["reason"] == "sku_not_active_for_product"
    assert "CAL-9999-STD" not in str(error.value)


def test_domain_record_conversion_errors_are_mapped_to_stable_application_error():
    with pytest.raises(InvalidArgumentError) as error:
        SizeMeasurementsCommand(
            product_key="measurements",
            expected_revision_id="revision-1",
            records=[{"record_key": "private-value"}],
            change_reason="test",
        )
    assert error.value.details == {"field": "records", "reason": "invalid_records"}
    assert "private-value" not in str(error.value)


def test_command_accepts_domain_record_values_as_well_as_public_records():
    values = records_from_public([_public_record("CAL-000001-ROJO-S")])
    command = SizeMeasurementsCommand(
        product_key="measurements",
        expected_revision_id="revision-1",
        records=values,
        change_reason="test",
    )
    assert command.records == values


def test_command_accepts_domain_record_values_as_well_as_public_records():
    values = records_from_public([_public_record("CAL-000001-ROJO-S")])
    command = SizeMeasurementsCommand(
        product_key="measurements",
        expected_revision_id="revision-1",
        records=values,
        change_reason="test",
    )
    assert command.records == values


def test_product_snapshot_scope_is_fixed_to_size_measurements_only():
    current = _product()
    metadata = SimpleNamespace(revision_id="revision-1", product_key="measurements", media_manifest_sha256="a" * 64)
    reader = SimpleNamespace(get=lambda _key, _revision: current)
    allocations = _AllocationReader([_assignment()])
    proposed = Product(
        current.product_id, current.product_key, "Tampered title",
        product_type_key=current.product_type_key,
        adapter_version=current.adapter_version,
        fields=current.fields,
        styles=current.styles,
        supplementary_facts=current.supplementary_facts,
        source_description=current.source_description,
        size_measurements=(),
    )
    from core.v2 import product_to_json

    request = SimpleNamespace(
        operation="product.size-measurements.update",
        snapshot=SimpleNamespace(
            product_key="measurements",
            media_manifest_sha256="a" * 64,
            product_json=product_to_json(proposed).encode("utf-8"),
        ),
    )
    checker = SizeMeasurementsPrecondition(
        reader=reader,
        allocation_reader=allocations,
        expected_revision_id="revision-1",
        expected_records=(),
    )
    from commerce_ops.application.contracts import ConflictError
    with pytest.raises(ConflictError):
        checker.check(request, metadata)


def test_active_sku_is_rechecked_at_lock_precondition():
    current = _product()
    proposed_records = records_from_public([_public_record("CAL-000001-ROJO-S")])
    proposed = Product(
        current.product_id, current.product_key, current.name,
        product_type_key=current.product_type_key,
        adapter_version=current.adapter_version,
        fields=current.fields,
        styles=current.styles,
        supplementary_facts=current.supplementary_facts,
        source_description=current.source_description,
        size_measurements=proposed_records,
    )
    from core.v2 import product_to_json

    request = SimpleNamespace(
        operation="product.size-measurements.update",
        snapshot=SimpleNamespace(
            product_key="measurements",
            media_manifest_sha256="a" * 64,
            product_json=product_to_json(proposed).encode("utf-8"),
        ),
    )
    # First call models preflight success; the next (inside executor lock) sees
    # a removed/inactive assignment and must fail closed.
    allocations = _AllocationReader([_assignment()])
    _validate_changed_refs("measurements", current, (), proposed_records, allocations)
    allocations.assignments = (_assignment(variant_key="archived-variant"),)
    checker = SizeMeasurementsPrecondition(
        reader=SimpleNamespace(get=lambda _key, _revision: current),
        allocation_reader=allocations,
        expected_revision_id="revision-1",
        expected_records=(),
    )
    with pytest.raises(InvalidArgumentError) as error:
        checker.check(request, SimpleNamespace(revision_id="revision-1", media_manifest_sha256="a" * 64))
    assert error.value.details["reason"] == "sku_not_active_for_product"
