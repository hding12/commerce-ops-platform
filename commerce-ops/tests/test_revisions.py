"""RevisionMetadata 合同测试（S1-01，V2 6.3）。"""

from __future__ import annotations

import datetime as dt
from dataclasses import FrozenInstanceError

import pytest

from commerce_ops.application.contracts.errors import InvalidArgumentError
from commerce_ops.application.contracts.revisions import RevisionMetadata


def _metadata(**overrides: object) -> RevisionMetadata:
    defaults: dict[str, object] = {
        "revision_id": "rev-0001",
        "product_key": "cal-0001",
        "revision_number": 1,
        "parent_revision_id": None,
        "product_sha256": "a" * 64,
        "media_manifest_sha256": "b" * 64,
        "mutation_id": "mut-1",
        "changed_by": "alice",
        "change_reason": None,
        "restored_from_revision_id": None,
    }
    defaults.update(overrides)
    return RevisionMetadata(**defaults)  # type: ignore[arg-type]


def test_minimal_metadata_defaults() -> None:
    metadata = _metadata()
    assert metadata.parent_revision_id is None
    assert metadata.restored_from_revision_id is None
    assert metadata.change_reason is None
    assert metadata.created_at is not None
    assert metadata.created_at.tzinfo is not None
    assert metadata.created_at.utcoffset() == dt.timedelta(0)


def test_rollback_link_recorded() -> None:
    created = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    metadata = _metadata(
        parent_revision_id="rev-0002",
        restored_from_revision_id="rev-0001",
        change_reason="restore older snapshot",
        created_at=created,
    )
    assert metadata.restored_from_revision_id == "rev-0001"
    assert metadata.created_at == created


@pytest.mark.parametrize("sha_field", ["product_sha256", "media_manifest_sha256"])
def test_sha256_must_be_64_hex(sha_field: str) -> None:
    with pytest.raises(InvalidArgumentError):
        _metadata(**{sha_field: "short"})
    with pytest.raises(InvalidArgumentError):
        _metadata(**{sha_field: "z" * 64})  # 非十六进制
    with pytest.raises(InvalidArgumentError):
        _metadata(**{sha_field: "a" * 63})


def test_sha256_uppercase_is_canonicalized_to_lowercase() -> None:
    metadata = _metadata(product_sha256="A" * 64)
    assert metadata.product_sha256 == "a" * 64


def test_revision_number_must_be_positive_integer() -> None:
    with pytest.raises(InvalidArgumentError):
        _metadata(revision_number=0)
    with pytest.raises(InvalidArgumentError):
        _metadata(revision_number=-3)
    with pytest.raises(InvalidArgumentError):
        _metadata(revision_number=True)


def test_empty_tokens_rejected() -> None:
    with pytest.raises(InvalidArgumentError):
        _metadata(revision_id="")
    with pytest.raises(InvalidArgumentError):
        _metadata(product_key="  ")
    with pytest.raises(InvalidArgumentError):
        _metadata(mutation_id="")
    with pytest.raises(InvalidArgumentError):
        _metadata(changed_by="")


def test_naive_created_at_rejected() -> None:
    with pytest.raises(ValueError):
        _metadata(created_at=dt.datetime(2026, 1, 1))


def test_metadata_is_immutable() -> None:
    metadata = _metadata()
    with pytest.raises(FrozenInstanceError):
        metadata.revision_number = 2  # type: ignore[misc]


def test_to_public_is_json_safe() -> None:
    import json

    payload = _metadata().to_public()
    assert payload["revision_id"] == "rev-0001"
    assert payload["revision_number"] == 1
    assert payload["restored_from_revision_id"] is None
    assert json.loads(json.dumps(payload)) == payload
