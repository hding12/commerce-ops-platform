"""Production composition for Product management mutations and checks."""

from __future__ import annotations

from typing import Any

from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.application.mutation.executor import MutationExecutor
from commerce_ops.application.product.management import ProductManagementService
from commerce_ops.application.contracts import ConfigurationError
from commerce_ops.cli.bootstrap import SystemClock


class _RuntimeMediaEvidence:
    """Build validator inputs from immutable gallery assets and READY hero bindings."""

    def __init__(self, runtime: Any) -> None:
        self._runtime = runtime

    def __call__(self, product: Any):
        from core.product_types import HeroImageEvidence, ImageEvidence, ProductMediaEvidence
        from core.v2 import ItemStatus
        from commerce_ops.application.media.hero import HeroVersionStatus

        variants = tuple(
            variant
            for style in product.styles
            if style.status is ItemStatus.ACTIVE
            for variant in style.variants
            if variant.status is ItemStatus.ACTIVE
        )
        versions = self._runtime.hero_versions.list(product.product_key)
        if not isinstance(versions, (tuple, list)):
            raise RuntimeError("hero version evidence is unavailable")
        ready = [item for item in versions if item.status is HeroVersionStatus.READY]
        ready.sort(key=lambda item: item.updated_at, reverse=True)
        heroes: dict[str, str] = {}
        for version in ready:
            from core.v2.media_identity import product_media_groups
            for binding in version.resolved_bindings(product_media_groups(product)):
                if any(binding.variant_id == variant.variant_id for variant in variants):
                    heroes.setdefault(binding.variant_id, binding.sha256)

        assets = self._runtime.product_gallery.list(product.product_key)
        if not isinstance(assets, (tuple, list)):
            raise RuntimeError("product media evidence is unavailable")
        by_sha = {asset.sha256: asset for asset in assets}
        images: list[ImageEvidence] = []
        hero_images: list[HeroImageEvidence] = []
        seen: set[tuple[str, str]] = set()
        for variant in variants:
            hero_sha = heroes.get(variant.variant_id)
            if hero_sha is not None:
                hero_images.append(HeroImageEvidence(variant.variant_id, hero_sha))
            shas = [ref.sha256 for ref in variant.detail_media_refs]
            if hero_sha is not None:
                shas.append(hero_sha)
            for sha in shas:
                pair = (variant.variant_id, sha)
                if pair in seen:
                    continue
                seen.add(pair)
                asset = by_sha.get(sha)
                images.append(ImageEvidence(
                    variant.variant_id,
                    sha,
                    getattr(asset, "image_format", None),
                    getattr(asset, "width", None),
                    getattr(asset, "height", None),
                ))
        return ProductMediaEvidence(hero_images=tuple(hero_images), images=tuple(images))


def build_product_management_service(runtime: Any, product_types: Any | None = None) -> ProductManagementService:
    """Assemble the Application service with shared lock, UoW, references and validator."""
    if product_types is None:
        from commerce_ops.cli.intake_settings import load_intake_product_types

        product_types = load_intake_product_types()
    products = ProductCoreRevisionAdapter(runtime.revision_files)
    from commerce_ops.infrastructure.sqlite.allocation_repository import SQLiteChannelAllocationRepository
    from commerce_ops.infrastructure.sqlite.sku_repository import SQLiteSkuRegistryRepository

    allocations = SQLiteChannelAllocationRepository(runtime.database)

    def reject_standalone_allocation() -> None:
        raise ConfigurationError(
            "standalone SKU allocation is disabled for product management",
            details={"reason": "standalone_allocation_disabled"},
        )

    sku_allocations = SQLiteSkuRegistryRepository(
        runtime.database,
        clock=SystemClock().now,
        write_guard=reject_standalone_allocation,
    )

    def executor_factory(precondition_checker):
        return MutationExecutor(
            write_lock=runtime.lock,
            maintenance_gate=runtime.maintenance_gate,
            journal_repository=runtime.journal_repository,
            intent_repository=runtime.mutation_unit_of_work,
            revision_metadata_repository=runtime.revision_metadata_repository,
            snapshot_repository=runtime.revision_files,
            unit_of_work=runtime.mutation_unit_of_work,
            precondition_checker=precondition_checker,
            clock=SystemClock(),
        )

    from commerce_ops.infrastructure.sqlite.existing_listing_binding import SQLiteExistingListingBindingRepository
    bindings = SQLiteExistingListingBindingRepository(runtime.database)
    from commerce_ops.infrastructure.sqlite.product_management_references import SQLiteProductManagementReferenceQuery
    product_reference_query = SQLiteProductManagementReferenceQuery(runtime.database)
    return ProductManagementService(
        product_reader=products,
        revision_metadata=runtime.revision_metadata_repository,
        snapshot_repository=products,
        executor_factory=executor_factory,
        intent_repository=runtime.mutation_unit_of_work,
        product_types=product_types,
        reference_reader=runtime.channel_store,
        allocation_reader=allocations,
        sku_allocation_reader=sku_allocations,
        media_evidence_factory=_RuntimeMediaEvidence(runtime),
        binding_archive_proof=bindings.archive_proof,
        binding_target=bindings.canonical_product_key,
        product_reference_query=product_reference_query,
    )


__all__ = ["build_product_management_service"]
