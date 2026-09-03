"""DTO 公开序列化与时间约定测试（S1-01，V2 5.4）。"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import pytest

from commerce_ops.application.contracts import as_public, ensure_aware_datetime, to_iso8601, utc_now


def test_utc_now_is_timezone_aware_utc() -> None:
    now = utc_now()
    assert now.tzinfo is not None
    assert now.utcoffset() == dt.timedelta(0)


def test_ensure_aware_datetime_rejects_naive() -> None:
    with pytest.raises(ValueError):
        ensure_aware_datetime(dt.datetime(2026, 1, 1))


def test_to_iso8601_normalizes_any_aware_time_to_utc() -> None:
    value = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    assert to_iso8601(value) == "2026-01-01T04:00:00+00:00"


def test_to_iso8601_rejects_naive() -> None:
    with pytest.raises(ValueError):
        to_iso8601(dt.datetime(2026, 1, 1))


class _Sample(StrEnum):
    ALPHA = "alpha"


@dataclass(frozen=True)
class _Nested:
    value: str


@dataclass(frozen=True)
class _SampleDto:
    name: str
    count: int
    at: dt.datetime
    kind: _Sample
    tags: frozenset[str]
    child: _Nested | None


def test_as_public_converts_dto_tree_to_json_safe_plain_values() -> None:
    at = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    dto = _SampleDto(name="x", count=3, at=at, kind=_Sample.ALPHA, tags=frozenset({"b", "a"}), child=_Nested(value="y"))
    payload = as_public(dto)
    assert payload == {
        "name": "x",
        "count": 3,
        "at": "2026-01-01T00:00:00+00:00",
        "kind": "alpha",
        "tags": ["a", "b"],
        "child": {"value": "y"},
    }
    assert json.loads(json.dumps(payload)) == payload


def test_as_public_keeps_list_and_dict_order() -> None:
    assert as_public({"b": 1, "a": 2}) == {"b": 1, "a": 2}
    assert as_public([2, 1]) == [2, 1]


def test_as_public_requires_str_mapping_keys() -> None:
    with pytest.raises(TypeError):
        as_public({1: "x"})  # type: ignore[dict-item]


@pytest.mark.parametrize("unsafe", [b"secret-bytes", Path("/tmp/x"), object()])
def test_as_public_rejects_unserializable_types(unsafe: object) -> None:
    with pytest.raises(TypeError):
        as_public(unsafe)


def test_as_public_rejects_non_finite_floats() -> None:
    with pytest.raises(TypeError):
        as_public(float("nan"))


def test_as_public_rejects_nested_unsafe_value() -> None:
    with pytest.raises(TypeError):
        as_public({"ok": 1, "payload": Path("/etc/passwd")})
