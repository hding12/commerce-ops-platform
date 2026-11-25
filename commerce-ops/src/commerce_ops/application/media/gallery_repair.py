"""历史 Product Gallery 缺失关联的只读预览与幂等补齐服务。"""

from __future__ import annotations

import json
import hashlib
from dataclasses import dataclass
from typing import Protocol, Sequence, runtime_checkable

from core.v2 import Product

from commerce_ops.application.contracts import (
    Capability, ExecutionContext, InvalidArgumentError, InvalidStateError,
    MediaBlobRepository, PermissionDeniedError, RevisionMetadataRepository,
    RevisionMetadata, RevisionSnapshot, RevisionSnapshotRepository,
)
from commerce_ops.application.contracts._tokens import clean_required_token
from commerce_ops.application.product.catalog import ProductRevisionReader
from commerce_ops.application.media.assets import ProductGalleryAsset, ProductGalleryRepository
from commerce_ops.application.media.gallery_service import (
    GalleryImageFacts, GalleryImageProbe, GalleryMutationSubmitter,
    GalleryRegistrationRequest,
    GalleryRegistrationResult,
)
from commerce_ops.application.media.hero import HeroVersion
from commerce_ops.application.media.repository import HeroVersionRepository
from commerce_ops.application.product.gallery import GalleryAssetFact

GALLERY_REGISTER_OPERATION = "media.gallery.register"


@runtime_checkable
class GalleryRepairWriteGate(Protocol):
    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None: ...


@dataclass(frozen=True, slots=True, repr=False)
class GalleryRepairPreview:
    product_key: str
    revision_id: str
    assets: tuple[GalleryAssetFact, ...]
    missing_sha256: tuple[str, ...]

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<redacted>)"


def _require_product_write(context: ExecutionContext) -> None:
    if not context.has_capability(Capability.PRODUCT_WRITE):
        raise PermissionDeniedError(
            "actor lacks the product.write capability",
            details={"reason": "product_write_required"},
        )


class GalleryRepairService:
    """按显式 product_key 读取已验证 Revision/Blob，并通过既有 submitter 补齐。"""

    def __init__(
        self,
        *,
        revisions: RevisionSnapshotRepository,
        revision_metadata: RevisionMetadataRepository,
        products: ProductRevisionReader,
        heroes: HeroVersionRepository,
        gallery: ProductGalleryRepository,
        media_blobs: MediaBlobRepository,
        image_probe: GalleryImageProbe,
        submitter: GalleryMutationSubmitter,
        write_gate: GalleryRepairWriteGate,
    ) -> None:
        self._revisions = revisions
        self._metadata = revision_metadata
        self._products = products
        self._heroes = heroes
        self._gallery = gallery
        self._blobs = media_blobs
        self._probe = image_probe
        self._submitter = submitter
        self._gate = write_gate

    def preview(
        self,
        product_key: str,
        context: ExecutionContext,
        *,
        expected_revision_id: str | None = None,
    ) -> GalleryRepairPreview:
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError("actor lacks the read capability", details={"reason": "read_required"})
        product_key = clean_required_token(product_key, field="product_key")
        if expected_revision_id is not None:
            expected_revision_id = clean_required_token(expected_revision_id, field="expected_revision_id")
        metadata = self._metadata.latest(product_key)
        if not isinstance(metadata, RevisionMetadata):
            raise InvalidStateError("the requested product has no revision", details={"reason": "product_missing"})
        snapshot = self._revisions.get(product_key, metadata.revision_id)
        if not isinstance(snapshot, RevisionSnapshot):
            raise InvalidStateError("the authoritative revision content is missing", details={"reason": "revision_missing"})
        if expected_revision_id is not None:
            if metadata.revision_id != expected_revision_id:
                raise InvalidStateError(
                    "the requested revision is no longer current",
                    details={"reason": "revision_drift"},
                )
        if snapshot.product_key != product_key or snapshot.revision_id != metadata.revision_id:
            raise InvalidStateError(
                "the authoritative revision identity does not match the product",
                details={"reason": "revision_identity_mismatch"},
            )
        if (metadata.media_manifest_sha256 != snapshot.media_manifest_sha256
                or metadata.product_sha256 != snapshot.product_sha256):
            raise InvalidStateError(
                "revision metadata does not match its authoritative snapshot",
                details={"reason": "revision_hash_mismatch"},
            )
        try:
            manifest = json.loads(snapshot.media_manifest_json.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InvalidStateError(
                "the authoritative media manifest is not decodable",
                details={"reason": "manifest_invalid"},
            ) from exc
        if not isinstance(manifest, dict) or not isinstance(manifest.get("blobs", []), list):
            raise InvalidStateError(
                "the authoritative media manifest has an invalid shape",
                details={"reason": "manifest_invalid"},
            )
        by_sha: dict[str, str] = {}
        manifest_shas: set[str] = set()
        for item in manifest.get("blobs", ()):
            if not isinstance(item, dict) or not isinstance(item.get("sha256"), str):
                raise InvalidStateError(
                    "the authoritative media manifest has an invalid blob reference",
                    details={"reason": "manifest_invalid"},
                )
            manifest_shas.add(item["sha256"])
            filenames = item.get("filenames", ())
            if not isinstance(filenames, list):
                raise InvalidStateError(
                    "the authoritative media manifest has invalid filenames",
                    details={"reason": "manifest_invalid"},
                )
            for basename in filenames:
                if isinstance(basename, str):
                    by_sha.setdefault(item["sha256"], basename)
        product = self._products.get(product_key, metadata.revision_id)
        if not isinstance(product, Product) or product.product_key != product_key:
            raise InvalidStateError(
                "the authoritative product revision is missing or mismatched",
                details={"reason": "product_revision_invalid"},
            )
        for style in product.styles:
            for variant in style.variants:
                for ref in variant.detail_media_refs:
                    if ref.sha256 not in manifest_shas:
                        raise InvalidStateError(
                            "the product detail media is absent from its manifest",
                            details={"reason": "detail_manifest_mismatch"},
                        )
                    by_sha.setdefault(ref.sha256, ref.filename or f"detail-{ref.sha256[:12]}.img")
        heroes = self._heroes.list(product_key)
        if not isinstance(heroes, Sequence) or isinstance(heroes, (str, bytes)):
            raise InvalidStateError(
                "the hero repository returned an invalid listing",
                details={"reason": "hero_repository_invalid"},
            )
        for hero in heroes:
            if not isinstance(hero, HeroVersion) or hero.product_key != product_key:
                raise InvalidStateError(
                    "the hero repository returned a mismatched version",
                    details={"reason": "hero_identity_mismatch"},
                )
            for binding in (*hero.bindings, *hero.group_bindings):
                if binding.sha256 is None:
                    continue
                by_sha.setdefault(binding.sha256, f"hero-{binding.sha256[:12]}.img")
        assets: list[GalleryAssetFact] = []
        missing: list[str] = []
        stored_assets = self._gallery.list(product_key)
        if not isinstance(stored_assets, Sequence) or isinstance(stored_assets, (str, bytes)):
            raise InvalidStateError(
                "the gallery repository returned an invalid listing",
                details={"reason": "gallery_repository_invalid"},
            )
        for stored in stored_assets:
            if not isinstance(stored, ProductGalleryAsset) or stored.product_key != product_key:
                raise InvalidStateError(
                    "the gallery repository returned a mismatched asset",
                    details={"reason": "gallery_identity_mismatch"},
                )
        existing = {asset.sha256 for asset in stored_assets}
        for sha256, basename in by_sha.items():
            content = self._blobs.get(sha256)
            if content is None:
                missing.append(sha256)
                continue
            if not isinstance(content, bytes) or hashlib.sha256(content).hexdigest() != sha256:
                raise InvalidStateError(
                    "the media blob does not match its content address",
                    details={"reason": "blob_identity_mismatch"},
                )
            facts = self._probe.probe(content)
            if not isinstance(facts, GalleryImageFacts):
                raise InvalidStateError("the image probe returned invalid facts", details={"reason": "probe_invalid"})
            if sha256 in existing:
                continue
            assets.append(GalleryAssetFact(
                sha256=sha256, basename=basename,
                image_format=facts.image_format, width=facts.width,
                height=facts.height, byte_size=len(content),
            ))
        return GalleryRepairPreview(product_key, metadata.revision_id, tuple(assets), tuple(missing))

    def repair(
        self,
        *,
        product_key: str,
        context: ExecutionContext,
        mutation_id: str,
        expected_revision_id: str,
    ) -> GalleryRepairPreview:
        product_key = clean_required_token(product_key, field="product_key")
        mutation_id = clean_required_token(mutation_id, field="mutation_id")
        expected_revision_id = clean_required_token(expected_revision_id, field="expected_revision_id")
        if context.idempotency_key is None:
            raise InvalidArgumentError(
                "gallery repair requires an idempotency key",
                details={"field": "idempotency_key", "reason": "missing"},
            )
        _require_product_write(context)
        self._gate.require_write_allowed(context, GALLERY_REGISTER_OPERATION)
        preview = self.preview(
            product_key, context, expected_revision_id=expected_revision_id,
        )
        latest = self._metadata.latest(product_key)
        if latest is None or latest.revision_id != preview.revision_id:
            raise InvalidStateError(
                "the requested revision changed before gallery repair",
                details={"reason": "revision_drift"},
            )
        for asset in preview.assets:
            key = context.idempotency_key
            child_context = ExecutionContext(
                actor=context.actor, source=context.source,
                capabilities=context.capabilities, request_id=context.request_id,
                idempotency_key=f"{key}-gallery-{hashlib.sha256((product_key + ':' + asset.sha256).encode('utf-8')).hexdigest()[:24]}",
                triggered_by=context.triggered_by,
            )
            request = GalleryRegistrationRequest(
                mutation_id=f"{mutation_id}-gallery-{asset.sha256}",
                operation=GALLERY_REGISTER_OPERATION, context=child_context,
                product_key=product_key,
                sha256=asset.sha256, basename=asset.basename,
                image_format=asset.image_format, width=asset.width,
                height=asset.height, byte_size=asset.byte_size,
            )
            result = self._submitter.submit(request)
            if not isinstance(result, GalleryRegistrationResult):
                raise InvalidStateError(
                    "the gallery submitter returned an invalid result",
                    details={"reason": "submitter_invalid"},
                )
            if (result.product_key != product_key or result.sha256 != asset.sha256
                    or result.mutation_id != request.mutation_id):
                raise InvalidStateError(
                    "the gallery submitter returned a mismatched result",
                    details={"reason": "submitter_identity_mismatch"},
                )
        return preview


__all__ = ["GalleryRepairPreview", "GalleryRepairService"]
