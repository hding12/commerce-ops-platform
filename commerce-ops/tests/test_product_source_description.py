"""原始描述字段的领域/codec/入口安全回归。"""

from __future__ import annotations

import json
import hashlib
from dataclasses import replace

import pytest
from core.v2 import (
    InvalidArgumentError,
    MediaRef,
    Product,
    DEFAULT_KEY,
    Style,
    Variant,
    VariantDims,
    product_from_dict,
    product_to_dict,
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
from commerce_ops.application.product.source_description import SourceDescriptionPrecondition
from commerce_ops.web.api.source_description import _body_value


def _product(source_description: str | None = None) -> Product:
    return Product(
        "product-1", "product-1", "Producto",
        product_type_key="demo", adapter_version="v1",
        source_description=source_description,
        styles=(Style("style-1", DEFAULT_KEY, name="Estilo", variants=(
            Variant("variant-1", "DEFAULT", dimensions=VariantDims(),
                    detail_media_refs=(MediaRef("a" * 64, "demo.jpg"),)),
        )),),
    )


def test_source_description_preserves_mixed_text_and_newlines() -> None:
    value = "中文 descripción\nsegunda línea"
    product = _product(value)
    assert product.source_description == value
    assert product_to_dict(product)["source_description"] == value
    assert json.loads(product_to_json(product))["source_description"] == value


def test_empty_source_description_is_none_and_omitted() -> None:
    product = _product(" \n\t ")
    assert product.source_description is None
    assert "source_description" not in product_to_dict(product)


@pytest.mark.parametrize("value", [123, "bad\x00text", "x" * 200_001])
def test_source_description_rejects_type_controls_and_overflow(value: object) -> None:
    with pytest.raises(InvalidArgumentError):
        _product(value)  # type: ignore[arg-type]


def test_old_snapshot_without_optional_key_is_compatible() -> None:
    document = product_to_dict(_product())
    document.pop("source_description", None)
    restored = product_from_dict(document)
    assert restored.source_description is None
    assert product_to_dict(restored) == document


def test_unknown_product_field_still_rejected() -> None:
    document = product_to_dict(_product())
    document["unexpected"] = "value"
    with pytest.raises(Exception):
        product_from_dict(document)


def test_product_repr_redacts_source_text() -> None:
    secret = "PRIVATE original description"
    assert secret not in repr(_product(secret))


def test_source_description_api_rejects_unknown_body_field() -> None:
    with pytest.raises(Exception) as exc_info:
        _body_value(
            {"expected_revision_id": "revision-1", "source_description": "ok",
             "change_reason": "edit", "unexpected": "ignored?"},
            "source_description",
        )
    assert exc_info.value.details["reason"] == "unknown_field"


def test_source_description_precondition_rejects_tampered_product_snapshot() -> None:
    current = _product("original")
    tampered = replace(current, name="Tampered identity")
    snapshot = RevisionSnapshot(
        product_key=current.product_key,
        revision_id="revision-2",
        product_json=product_to_json(tampered).encode("utf-8"),
        media_manifest_json=b"{}",
    )
    context = ExecutionContext(
        actor="admin", source=Source.WEB,
        capabilities=frozenset({Capability.PRODUCT_WRITE}),
        idempotency_key="source-edit-1",
    )
    request = MutationRequest(
        mutation_id="source-description-edit-1",
        operation="product.source-description.update",
        context=context,
        snapshot=snapshot,
        revision_number=2,
        parent_revision_id="revision-1",
        change_reason="edit",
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
        reader=Reader(), expected_revision_id="revision-1", expected_value="original"
    )
    with pytest.raises(ConflictError) as exc_info:
        checker.check(request, metadata)
    assert exc_info.value.details["reason"] == "source_description_scope_violation"


def test_source_description_precondition_rejects_manifest_and_operation_tampering() -> None:
    current = _product("original")
    snapshot = RevisionSnapshot(
        product_key=current.product_key,
        revision_id="revision-2",
        product_json=product_to_json(current).encode("utf-8"),
        media_manifest_json=b"{}",
    )
    context = ExecutionContext(
        actor="admin", source=Source.WEB,
        capabilities=frozenset({Capability.PRODUCT_WRITE}),
        idempotency_key="source-edit-2",
    )
    request = MutationRequest(
        mutation_id="source-description-edit-2",
        operation="product.source-description.update", context=context,
        snapshot=snapshot, revision_number=2, parent_revision_id="revision-1",
        change_reason="edit", restored_from_revision_id=None,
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
        reader=Reader(), expected_revision_id="revision-1", expected_value="original"
    )
    manifest_tampered = replace(
        request,
        snapshot=RevisionSnapshot(
            product_key=current.product_key, revision_id="revision-2",
            product_json=product_to_json(current).encode("utf-8"),
            media_manifest_json=b'{"changed":true}',
        ),
    )
    with pytest.raises(ConflictError) as manifest_error:
        checker.check(manifest_tampered, metadata)
    assert manifest_error.value.details["reason"] == "source_description_scope_violation"

    product_key_tampered = replace(
        request,
        snapshot=RevisionSnapshot(
            product_key="other-product", revision_id="revision-2",
            product_json=product_to_json(current).encode("utf-8"),
            media_manifest_json=b"{}",
        ),
    )
    with pytest.raises(ConflictError) as product_key_error:
        checker.check(product_key_tampered, metadata)
    assert product_key_error.value.details["reason"] == "source_description_scope_violation"

    operation_tampered = replace(request, operation="product.catalog.update")
    with pytest.raises(ConflictError) as operation_error:
        checker.check(operation_tampered, metadata)
    assert operation_error.value.details["reason"] == "source_description_scope_violation"
