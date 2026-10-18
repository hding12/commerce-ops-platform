"""Immutable Product size and measurement facts.

Values are source facts only: no unit conversion, size inference, or SKU creation
is performed here. Application writes must separately validate that newly added
SKU references identify active SKUs; archived references remain representable so
historical records survive lifecycle changes.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Final

from .errors import InvalidArgumentError
from .fields import FormalText

_RECORD_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SOURCE_ROW_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_DIMENSION_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$")
_MEASUREMENT_TYPES: Final[frozenset[str]] = frozenset({"body", "garment", "flat"})
_UNITS: Final[frozenset[str]] = frozenset({"cm", "mm", "in"})
_RECORD_LIMIT: Final[int] = 128
_SKU_REF_LIMIT: Final[int] = 64
_VALUE_LIMIT: Final[int] = 32
_LABEL_MAX: Final[int] = 120
_DECIMAL_TEXT_MAX: Final[int] = 24
_DECIMAL_DIGITS_MAX: Final[int] = 18
_DECIMAL_SCALE_MAX: Final[int] = 6
_SOURCE_TEXT_MAX: Final[int] = 128
_SOURCE_TIMESTAMP_MAX: Final[int] = 64


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    return InvalidArgumentError(message, field=field, details={"reason": reason})


def _clean_label(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise _invalid(field, "invalid_type", "measurement label must be a string")
    try:
        cleaned = FormalText(value).value
    except InvalidArgumentError:
        raise _invalid(field, "invalid_value", "measurement label must be es-CL text") from None
    if len(cleaned) > _LABEL_MAX:
        raise _invalid(field, "too_long", "measurement label is too long")
    return cleaned


def _positive_decimal(value: object, *, field: str) -> tuple[str, Decimal]:
    if not isinstance(value, str):
        raise _invalid(field, "invalid_type", "measurement value must be canonical decimal text")
    if len(value) > _DECIMAL_TEXT_MAX or not _DECIMAL_RE.fullmatch(value):
        raise _invalid(field, "invalid_value", "measurement value is not canonical decimal text")
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise _invalid(field, "invalid_value", "measurement value is invalid") from None
    if not number.is_finite() or number <= 0:
        raise _invalid(field, "out_of_range", "measurement value must be finite and positive")
    sign, digits, exponent = number.as_tuple()
    if sign or len(digits) > _DECIMAL_DIGITS_MAX or max(0, -exponent) > _DECIMAL_SCALE_MAX:
        raise _invalid(field, "out_of_range", "measurement value exceeds supported precision")
    if max(0, len(digits) + exponent) > _DECIMAL_DIGITS_MAX:
        raise _invalid(field, "out_of_range", "measurement value exceeds supported precision")
    return format(number.normalize(), "f"), number


@dataclass(frozen=True, slots=True, init=False)
class SizeMeasurementValue:
    """One named dimension with a canonical positive range and explicit unit."""

    dimension: str
    label_es: str
    unit: str
    minimum: str
    maximum: str

    def __init__(self, dimension: str, label_es: str, unit: str,
                 minimum: str, maximum: str) -> None:
        if not isinstance(dimension, str) or not _DIMENSION_RE.fullmatch(dimension):
            raise _invalid("dimension", "invalid_value", "dimension must be a stable lowercase identifier")
        label = _clean_label(label_es, field="label_es")
        if not isinstance(unit, str) or unit not in _UNITS:
            raise _invalid("unit", "invalid_value", "measurement unit is not supported")
        min_text, min_value = _positive_decimal(minimum, field="minimum")
        max_text, max_value = _positive_decimal(maximum, field="maximum")
        if min_value > max_value:
            raise _invalid("maximum", "invalid_range", "measurement maximum must not be below minimum")
        object.__setattr__(self, "dimension", dimension)
        object.__setattr__(self, "label_es", label)
        object.__setattr__(self, "unit", unit)
        object.__setattr__(self, "minimum", min_text)
        object.__setattr__(self, "maximum", max_text)

    def to_public(self) -> dict[str, str]:
        return {
            "dimension": self.dimension,
            "label_es": self.label_es,
            "unit": self.unit,
            "minimum": self.minimum,
            "maximum": self.maximum,
        }


@dataclass(frozen=True, slots=True, init=False)
class SizeMeasurementSource:
    """Bounded provenance for a measurement imported from a channel grid."""

    channel: str
    grid_id: str
    row_id: str
    original_size_label: str
    imported_at: str

    def __init__(self, channel: str, grid_id: str, row_id: str,
                 original_size_label: str, imported_at: str) -> None:
        if not isinstance(channel, str) or channel != "mercado_libre":
            raise _invalid("source.channel", "invalid_value", "measurement source channel is not supported")
        for field, value, pattern in (
            ("grid_id", grid_id, _RECORD_KEY_RE),
            ("row_id", row_id, _SOURCE_ROW_ID_RE),
        ):
            if (not isinstance(value, str) or not value or len(value) > _SOURCE_TEXT_MAX
                    or not pattern.fullmatch(value)):
                raise _invalid(f"source.{field}", "invalid_value", "measurement source identity is invalid")
        clean_label = _clean_label(original_size_label, field="source.original_size_label")
        if not clean_label:
            raise _invalid("source.original_size_label", "invalid_value", "original size label is required")
        if not isinstance(imported_at, str) or not imported_at or len(imported_at) > _SOURCE_TIMESTAMP_MAX:
            raise _invalid("source.imported_at", "invalid_value", "measurement import time must be an ISO timestamp")
        try:
            parsed = datetime.fromisoformat(imported_at.replace("Z", "+00:00"))
        except ValueError:
            raise _invalid("source.imported_at", "invalid_value", "measurement import time must be an ISO timestamp") from None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise _invalid("source.imported_at", "invalid_value", "measurement import time must include a timezone")
        object.__setattr__(self, "channel", channel)
        object.__setattr__(self, "grid_id", grid_id)
        object.__setattr__(self, "row_id", row_id)
        object.__setattr__(self, "original_size_label", clean_label)
        object.__setattr__(self, "imported_at", parsed.isoformat())

    def to_public(self) -> dict[str, str]:
        return {
            "channel": self.channel,
            "grid_id": self.grid_id,
            "row_id": self.row_id,
            "original_size_label": self.original_size_label,
            "imported_at": self.imported_at,
        }


@dataclass(frozen=True, slots=True, init=False)
class SizeMeasurementRecord:
    """Explicit size-measurement facts for a declared set of internal SKUs."""

    record_key: str
    sku_refs: tuple[str, ...]
    size_label: str
    measurement_type: str
    values: tuple[SizeMeasurementValue, ...]
    source: SizeMeasurementSource | None

    def __init__(self, record_key: str, sku_refs: Sequence[str], size_label: str,
                 measurement_type: str, values: Sequence[SizeMeasurementValue],
                 source: SizeMeasurementSource | Mapping[str, object] | None = None) -> None:
        if not isinstance(record_key, str) or not _RECORD_KEY_RE.fullmatch(record_key):
            raise _invalid("record_key", "invalid_value", "record key must be a stable identifier")
        if not isinstance(sku_refs, Sequence) or isinstance(sku_refs, (str, bytes)):
            raise _invalid("sku_refs", "invalid_type", "sku_refs must be a sequence")
        refs = tuple(sku_refs)
        if not refs or len(refs) > _SKU_REF_LIMIT:
            raise _invalid("sku_refs", "out_of_range", "record must reference between 1 and 64 SKUs")
        if any(not isinstance(ref, str) for ref in refs):
            raise _invalid("sku_refs", "invalid_value", "sku_refs must contain valid internal SKU values")
        # Reuse the canonical core SKU validator without storing or deriving a
        # basis: size measurements only retain the explicitly supplied ref.
        from .models import SkuBasis, SkuRef

        try:
            for ref in refs:
                SkuRef(ref, SkuBasis(style_key="size_measurement"))
        except InvalidArgumentError:
            raise _invalid("sku_refs", "invalid_value", "sku_refs must contain valid internal SKU values") from None
        if len(refs) != len(set(refs)):
            raise _invalid("sku_refs", "duplicate_value", "sku_refs must not contain duplicates")
        clean_size_label = _clean_label(size_label, field="size_label")
        if not isinstance(measurement_type, str) or measurement_type not in _MEASUREMENT_TYPES:
            raise _invalid("measurement_type", "invalid_value", "measurement type is not supported")
        if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
            raise _invalid("values", "invalid_type", "measurement values must be a sequence")
        value_items = tuple(values)
        if not value_items or len(value_items) > _VALUE_LIMIT:
            raise _invalid("values", "out_of_range", "record must contain between 1 and 32 measurements")
        if any(not isinstance(item, SizeMeasurementValue) for item in value_items):
            raise _invalid("values", "invalid_type", "values must contain SizeMeasurementValue objects")
        dimensions = tuple(item.dimension for item in value_items)
        if len(dimensions) != len(set(dimensions)):
            raise _invalid("values", "duplicate_dimension", "measurement dimensions must be unique")
        source_item: SizeMeasurementSource | None
        if source is None or isinstance(source, SizeMeasurementSource):
            source_item = source
        elif isinstance(source, Mapping) and set(source) == {
            "channel", "grid_id", "row_id", "original_size_label", "imported_at",
        }:
            source_item = SizeMeasurementSource(**source)  # type: ignore[arg-type]
        else:
            raise _invalid("source", "invalid_shape", "measurement source has an invalid shape")
        object.__setattr__(self, "record_key", record_key)
        object.__setattr__(self, "sku_refs", refs)
        object.__setattr__(self, "size_label", clean_size_label)
        object.__setattr__(self, "measurement_type", measurement_type)
        object.__setattr__(self, "values", value_items)
        object.__setattr__(self, "source", source_item)

    def to_public(self) -> dict[str, object]:
        result: dict[str, object] = {
            "record_key": self.record_key,
            "sku_refs": list(self.sku_refs),
            "size_label": self.size_label,
            "measurement_type": self.measurement_type,
            "values": [item.to_public() for item in self.values],
        }
        if self.source is not None:
            result["source"] = self.source.to_public()
        return result


def normalize_records(records: Sequence[SizeMeasurementRecord]) -> tuple[SizeMeasurementRecord, ...]:
    if not isinstance(records, Sequence) or isinstance(records, (str, bytes)):
        raise _invalid("size_measurements", "invalid_type", "size_measurements must be a sequence")
    items = tuple(records)
    if len(items) > _RECORD_LIMIT:
        raise _invalid("size_measurements", "out_of_range", "too many size measurement records")
    if any(not isinstance(item, SizeMeasurementRecord) for item in items):
        raise _invalid("size_measurements", "invalid_type", "size_measurements must contain records")
    keys = tuple(item.record_key for item in items)
    if len(keys) != len(set(keys)):
        raise _invalid("size_measurements", "duplicate_record_key", "record keys must be unique")
    return items


def records_to_public(records: Sequence[SizeMeasurementRecord]) -> list[dict[str, object]]:
    return [record.to_public() for record in normalize_records(records)]


def records_from_public(value: object) -> tuple[SizeMeasurementRecord, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise _invalid("size_measurements", "invalid_type", "size_measurements must be a JSON array")
    if len(value) > _RECORD_LIMIT:
        raise _invalid("size_measurements", "out_of_range", "too many size measurement records")
    records: list[SizeMeasurementRecord] = []
    record_keys = {"record_key", "sku_refs", "size_label", "measurement_type", "values"}
    source_keys = {"channel", "grid_id", "row_id", "original_size_label", "imported_at"}
    value_keys = {"dimension", "label_es", "unit", "minimum", "maximum"}
    for record_index, raw_record in enumerate(value):
        path = f"size_measurements[{record_index}]"
        if (
            not isinstance(raw_record, Mapping)
            or not record_keys.issubset(raw_record)
            or set(raw_record) - record_keys not in (set(), {"source"})
        ):
            raise _invalid(path, "invalid_shape", "measurement record has an invalid shape")
        raw_source = raw_record.get("source")
        if "source" in raw_record and (not isinstance(raw_source, Mapping) or set(raw_source) != source_keys):
            raise _invalid(f"{path}.source", "invalid_shape", "measurement source has an invalid shape")
        raw_values = raw_record["values"]
        if not isinstance(raw_values, Sequence) or isinstance(raw_values, (str, bytes)):
            raise _invalid(f"{path}.values", "invalid_type", "measurement values must be an array")
        if len(raw_values) > _VALUE_LIMIT:
            raise _invalid(f"{path}.values", "out_of_range", "too many measurements in record")
        parsed_values: list[SizeMeasurementValue] = []
        for value_index, raw_value in enumerate(raw_values):
            value_path = f"{path}.values[{value_index}]"
            if not isinstance(raw_value, Mapping) or set(raw_value) != value_keys:
                raise _invalid(value_path, "invalid_shape", "measurement value has an invalid shape")
            try:
                parsed_values.append(SizeMeasurementValue(
                    dimension=raw_value["dimension"], label_es=raw_value["label_es"],
                    unit=raw_value["unit"], minimum=raw_value["minimum"], maximum=raw_value["maximum"],
                ))
            except InvalidArgumentError:
                raise _invalid(value_path, "invalid_value", "measurement value is invalid") from None
        try:
            records.append(SizeMeasurementRecord(
                record_key=raw_record["record_key"], sku_refs=raw_record["sku_refs"],
                size_label=raw_record["size_label"], measurement_type=raw_record["measurement_type"],
                values=parsed_values, source=raw_source,
            ))
        except InvalidArgumentError:
            raise _invalid(path, "invalid_value", "measurement record is invalid") from None
    return normalize_records(records)


__all__ = [
    "SizeMeasurementRecord", "SizeMeasurementSource", "SizeMeasurementValue", "normalize_records",
    "records_from_public", "records_to_public",
]
