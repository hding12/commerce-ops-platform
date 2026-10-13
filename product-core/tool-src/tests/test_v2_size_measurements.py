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
