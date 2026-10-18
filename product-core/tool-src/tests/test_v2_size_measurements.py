from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from core.v2.errors import InvalidArgumentError
from core.v2.size_measurements import (
    SizeMeasurementRecord,
    SizeMeasurementValue,
    records_from_public,
    records_to_public,
)


def value(**overrides: str) -> SizeMeasurementValue:
    fields = {"dimension": "bust", "label_es": "Pecho", "unit": "cm",
              "minimum": "84", "maximum": "88"}
    fields.update(overrides)
    return SizeMeasurementValue(**fields)


def record(**overrides: object) -> SizeMeasurementRecord:
    fields: dict[str, object] = {
        "record_key": "size-s", "sku_refs": ("CAL-0001-AZO-UNI",),
        "size_label": "S", "measurement_type": "garment", "values": (value(),),
    }
    fields.update(overrides)
    return SizeMeasurementRecord(**fields)  # type: ignore[arg-type]


def test_records_are_immutable_and_roundtrip_public_shape() -> None:
    item = record()
    public = records_to_public((item,))
    assert public == [{
        "record_key": "size-s", "sku_refs": ["CAL-0001-AZO-UNI"],
        "size_label": "S", "measurement_type": "garment",
        "values": [{"dimension": "bust", "label_es": "Pecho", "unit": "cm",
                    "minimum": "84", "maximum": "88"}],
    }]
    assert records_from_public(public) == (item,)
    with pytest.raises(FrozenInstanceError):
        item.size_label = "M"  # type: ignore[misc]


def test_optional_source_roundtrips_and_is_omitted_for_legacy_records() -> None:
    item = record()
    assert "source" not in records_to_public((item,))[0]
    imported = record(source={
        "channel": "mercado_libre", "grid_id": "grid-123", "row_id": "12345:1",
        "original_size_label": "Talla S", "imported_at": "2026-10-17T12:30:00-03:00",
    })
    public = records_to_public((imported,))
    assert public[0]["source"] == {
        "channel": "mercado_libre", "grid_id": "grid-123", "row_id": "12345:1",
        "original_size_label": "Talla S", "imported_at": "2026-10-17T12:30:00-03:00",
    }
    assert records_from_public(public) == (imported,)
    assert records_to_public(records_from_public(public)) == public


@pytest.mark.parametrize(("raw", "canonical"), [
    ("2026-10-17T12:30:00-03:00", "2026-10-17T12:30:00-03:00"),
    ("2026-10-17T12:30:00Z", "2026-10-17T12:30:00+00:00"),
    ("2026-10-17 12:30:00+00:00", "2026-10-17T12:30:00+00:00"),
])
def test_imported_at_uses_canonical_datetime_isoformat(raw: str, canonical: str) -> None:
    item = record(source={
        "channel": "mercado_libre", "grid_id": "grid-123", "row_id": "12345:1",
        "original_size_label": "Talla S", "imported_at": raw,
    })
    assert records_to_public((item,))[0]["source"]["imported_at"] == canonical


@pytest.mark.parametrize("source", [
    {"channel": "other", "grid_id": "g", "row_id": "r", "original_size_label": "S", "imported_at": "2026-10-17T12:30:00Z"},
    {"channel": "mercado_libre", "grid_id": "grid:123", "row_id": "12345:1", "original_size_label": "S", "imported_at": "2026-10-17T12:30:00Z"},
    {"channel": "mercado_libre", "grid_id": "", "row_id": "r", "original_size_label": "S", "imported_at": "2026-10-17T12:30:00Z"},
    {"channel": "mercado_libre", "grid_id": "g", "row_id": "r", "original_size_label": "S", "imported_at": "2026-10-17"},
    {"channel": "mercado_libre", "grid_id": "g", "row_id": "r", "original_size_label": "S", "imported_at": "2026-10-17T12:30:00"},
    {"channel": "mercado_libre", "grid_id": "g", "row_id": "r", "original_size_label": "S", "imported_at": "2026-10-17T12:30:00Z", "unexpected": "x"},
])
def test_source_rejects_invalid_identity_or_timestamp(source: dict[str, str]) -> None:
    with pytest.raises(InvalidArgumentError):
        record(source=source)


def test_decoder_accepts_legacy_records_and_rejects_invalid_source() -> None:
    raw = records_to_public((record(),))[0]
    assert records_from_public([raw]) == (record(),)
    raw["source"] = {"channel": "mercado_libre"}
    with pytest.raises(InvalidArgumentError):
        records_from_public([raw])


@pytest.mark.parametrize("kwargs", [
    {"minimum": "0", "maximum": "1"},
    {"minimum": "1e2", "maximum": "200"},
    {"minimum": "2", "maximum": "1"},
    {"unit": "kg"},
])
def test_measurement_values_reject_noncanonical_or_invalid_values(kwargs: dict[str, str]) -> None:
    with pytest.raises(InvalidArgumentError):
        value(**kwargs)


def test_numeric_spellings_normalize_to_one_canonical_value() -> None:
    assert value(minimum="70.0", maximum="70.00").minimum == "70"
    assert value(minimum="70.00", maximum="70.0").maximum == "70"


def test_record_requires_explicit_unique_refs_and_dimensions() -> None:
    with pytest.raises(InvalidArgumentError):
        record(sku_refs=())
    with pytest.raises(InvalidArgumentError):
        record(sku_refs=("CAL-0001-AZO-UNI", "CAL-0001-AZO-UNI"))
    with pytest.raises(InvalidArgumentError):
        record(values=(value(), value()))
    with pytest.raises(InvalidArgumentError):
        records_from_public([records_to_public((record(),))[0]] * 2)


def test_public_decoder_rejects_extra_or_missing_fields() -> None:
    raw = records_to_public((record(),))[0]
    raw["seller_id"] = "private"
    with pytest.raises(InvalidArgumentError):
        records_from_public([raw])
