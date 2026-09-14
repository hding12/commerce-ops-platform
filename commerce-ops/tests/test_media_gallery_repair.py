"""历史 Product Gallery 补齐服务回归测试（全部使用合成 Revision/Blob）。"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import dataclass

import pytest
from core.v2 import MediaRef, Product, Style, Variant, VariantDims

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    RevisionMetadata,
    RevisionSnapshot,
    Source,
)
from commerce_ops.application.contracts.errors import InvalidStateError
from commerce_ops.application.media.assets import ProductGalleryAsset
from commerce_ops.application.media.gallery_repair import GalleryRepairService
from commerce_ops.application.media.gallery_service import (
    GalleryImageFacts,
    GalleryRegistrationRequest,
    GalleryRegistrationResult,
)
from commerce_ops.application.media.hero import HeroVersion, HeroVersionStatus
from commerce_ops.application.product.hero import HeroVersionBinding


T0 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
PRODUCT_KEY = "synthetic-product"
REVISION_ID = "revision-1"


def _context() -> ExecutionContext:
    return ExecutionContext(
        actor="alice",
        source=Source.CLI,
        capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE}),
        idempotency_key="gallery-repair-001",
    )


def _product(sha_a: str, sha_b: str) -> Product:
    return Product(
        product_id="product-1",
        product_key=PRODUCT_KEY,
        name="Producto sintético",
        product_type_key="calzado-deportivo",
        adapter_version="1.0",
        styles=[
            Style(
                "style-1",
                "DEFAULT",
                name="Estilo",
                variants=[
                    Variant(
                        "v-1",
                        "NEGRO-42",
                        dimensions=VariantDims(color="negro", size="42"),
                        detail_media_refs=(MediaRef(sha256=sha_a, filename="detail-a.jpg"),),
                    ),
                    Variant(
                        "v-2",
                        "ROJO-42",
                        dimensions=VariantDims(color="rojo", size="42"),
                        detail_media_refs=(MediaRef(sha256=sha_b, filename="detail-b.jpg"),),
                    ),
                ],
            )
        ],
    )


def _hero(sha_a: str, *, product_key: str = PRODUCT_KEY) -> HeroVersion:
    return HeroVersion(
        hero_version_id="hero-1",
        product_key=product_key,
        version_name="version-1",
        created_by="alice",
        created_at=T0,
        updated_at=T0,
        status=HeroVersionStatus.READY,
        bindings=(
            HeroVersionBinding(variant_id="v-1", sha256=sha_a),
            HeroVersionBinding(variant_id="v-2", sha256=sha_a),
        ),
    )


@dataclass
class _Metadata:
    value: RevisionMetadata

    def latest(self, product_key: str) -> RevisionMetadata | None:
        return self.value if product_key == self.value.product_key else None


@dataclass
class _Snapshots:
    value: RevisionSnapshot

    def get(self, product_key: str, revision_id: str) -> RevisionSnapshot | None:
        if (product_key, revision_id) == (self.value.product_key, self.value.revision_id):
            return self.value
        return None


@dataclass
class _Products:
    value: Product

    def get(self, product_key: str, revision_id: str) -> Product | None:
        return self.value if (product_key, revision_id) == (PRODUCT_KEY, REVISION_ID) else None


@dataclass
class _Heroes:
    value: tuple[HeroVersion, ...]

    def list(self, product_key: str) -> tuple[HeroVersion, ...]:
        return self.value


@dataclass
class _Gallery:
    assets: list[ProductGalleryAsset]

    def list(self, product_key: str) -> tuple[ProductGalleryAsset, ...]:
        return tuple(self.assets)


@dataclass
class _Blobs:
    values: dict[str, bytes]

    def get(self, sha256: str) -> bytes | None:
        return self.values.get(sha256)


class _Probe:
    def probe(self, content: bytes) -> GalleryImageFacts:
        return GalleryImageFacts(image_format="jpeg", width=800, height=900)


class _Gate:
    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        assert operation == "media.gallery.register"


class _Submitter:
    def __init__(self, gallery: _Gallery, *, fail_on_second: bool = False) -> None:
        self.gallery = gallery
        self.fail_on_second = fail_on_second
        self.calls: list[GalleryRegistrationRequest] = []

    def submit(self, request: GalleryRegistrationRequest) -> GalleryRegistrationResult:
        self.calls.append(request)
        if self.fail_on_second and len(self.calls) == 2:
            self.fail_on_second = False
            raise RuntimeError("synthetic partial failure")
        self.gallery.assets.append(
            ProductGalleryAsset(
                product_key=request.product_key,
                sha256=request.sha256,
                basename=request.basename,
                image_format=request.image_format,
                width=request.width,
                height=request.height,
                byte_size=request.byte_size,
                created_by=request.context.actor,
                created_at=T0,
            )
        )
        return GalleryRegistrationResult(
            mutation_id=request.mutation_id,
            product_key=request.product_key,
            sha256=request.sha256,
            created_at=T0,
            replayed=False,
        )


def _service(*, hero_product_key: str = PRODUCT_KEY, bad_blob: bool = False):
    content_a = b"synthetic-image-a"
    content_b = b"synthetic-image-b"
    sha_a = hashlib.sha256(content_a).hexdigest()
    sha_b = hashlib.sha256(content_b).hexdigest()
    product = _product(sha_a, sha_b)
    manifest = json.dumps(
        {
            "blobs": [
                {"sha256": sha_a, "filenames": ["detail-a.jpg"]},
                {"sha256": sha_b, "filenames": ["detail-b.jpg"]},
            ]
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    snapshot = RevisionSnapshot(
        product_key=PRODUCT_KEY,
        revision_id=REVISION_ID,
        product_json=b'{"synthetic":true}',
        media_manifest_json=manifest,
    )
    metadata = RevisionMetadata(
        revision_id=REVISION_ID,
        product_key=PRODUCT_KEY,
        revision_number=1,
        parent_revision_id=None,
        product_sha256=snapshot.product_sha256,
        media_manifest_sha256=snapshot.media_manifest_sha256,
        mutation_id="mutation-1",
        changed_by="alice",
        change_reason="test",
        restored_from_revision_id=None,
        created_at=T0,
    )
    gallery = _Gallery([])
    blobs = {sha_a: content_a, sha_b: b"wrong" if bad_blob else content_b}
    submitter = _Submitter(gallery)
    service = GalleryRepairService(
        revisions=_Snapshots(snapshot),
        revision_metadata=_Metadata(metadata),
        products=_Products(product),
        heroes=_Heroes((_hero(sha_a, product_key=hero_product_key),)),
        gallery=gallery,
        media_blobs=_Blobs(blobs),
        image_probe=_Probe(),
        submitter=submitter,
        write_gate=_Gate(),
    )
    return service, gallery, submitter, sha_a, sha_b


def test_repair_partial_retry_uses_stable_sha_idempotency_and_deduplicates_hero_detail() -> None:
    service, gallery, submitter, sha_a, sha_b = _service()
    submitter.fail_on_second = True

    with pytest.raises(RuntimeError):
        service.repair(
            product_key=PRODUCT_KEY,
            context=_context(),
            mutation_id="repair-1",
            expected_revision_id=REVISION_ID,
        )
    assert [request.sha256 for request in submitter.calls] == [sha_a, sha_b]
    assert [asset.sha256 for asset in gallery.assets] == [sha_a]

    service.repair(
        product_key=PRODUCT_KEY,
        context=_context(),
        mutation_id="repair-1",
        expected_revision_id=REVISION_ID,
    )
    assert [request.sha256 for request in submitter.calls] == [sha_a, sha_b, sha_b]
    assert submitter.calls[1].mutation_id == submitter.calls[2].mutation_id
    assert submitter.calls[1].context.idempotency_key == submitter.calls[2].context.idempotency_key
    assert sorted(asset.sha256 for asset in gallery.assets) == sorted((sha_a, sha_b))


def test_repair_rejects_cross_product_hero_before_blob_registration() -> None:
    service, _, submitter, _, _ = _service(hero_product_key="other-product")
    with pytest.raises(InvalidStateError) as exc:
        service.preview(PRODUCT_KEY, _context(), expected_revision_id=REVISION_ID)
    assert exc.value.details == {"reason": "hero_identity_mismatch"}
    assert submitter.calls == []


def test_repair_rejects_blob_content_hash_mismatch() -> None:
    service, _, submitter, _, _ = _service(bad_blob=True)
    with pytest.raises(InvalidStateError) as exc:
        service.preview(PRODUCT_KEY, _context(), expected_revision_id=REVISION_ID)
    assert exc.value.details == {"reason": "blob_identity_mismatch"}
    assert submitter.calls == []
