"""正式商品结构追加的真实 Runtime 组合。"""
from __future__ import annotations

import hashlib
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

from commerce_ops.application.contracts import InvalidStateError
from commerce_ops.application.product.structure import (
    ProductStructureService, StructureHeroCoverage,
    StructureMutationUnitOfWorkAdapter, ProductStructurePrecondition,
)
from commerce_ops.application.mutation.executor import MutationExecutor
from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.infrastructure.sqlite.sku_repository import SQLiteSkuRegistryRepository
from commerce_ops.cli.bootstrap import SystemClock


class _RuntimeHeroCoverage:
    """把结构批量追加后的主图覆盖接到既有 Hero Mutation 服务。

    结构 Revision 与 Hero Version 属于两个冻结的 Mutation 家族，因此这里只做
    明确的串联：先验证 source READY/ARCHIVED 的完整覆盖，再 clone/bind/promote
    生成一个新的 READY 版本。每一步都有确定 mutation/idempotency 身份，重试时
    由 Hero service 自身 replay；不直接写 Repository。
    """

    def __init__(self, runtime: Any, products: Any) -> None:
        from commerce_ops.adapters.product_core.media_context_adapter import MediaProductContextAdapter
        from commerce_ops.application.media.hero_service import HeroMutationService
        from commerce_ops.infrastructure.sqlite.hero_mutation_submitter import SQLiteHeroMutationSubmitter
        from commerce_ops.infrastructure.sqlite.media_mutation_ledger import SQLiteMediaMutationLedger

        context = MediaProductContextAdapter(
            metadata=runtime.revision_metadata_repository, products=products,
        )
        ledger = SQLiteMediaMutationLedger(runtime.database)
        submitter = SQLiteHeroMutationSubmitter(
            database=runtime.database, ledger=ledger, hero=runtime.hero_versions,
            audit=runtime.audit_repository, clock=SystemClock().now,
        )
        self._hero_service = HeroMutationService(
            versions=runtime.hero_versions, product_contexts=context,
            media_blobs=runtime.media_blob_files, submitter=submitter,
            maintenance_gate=runtime.maintenance_gate, clock=SystemClock(),
        )
        self._versions = runtime.hero_versions

    def prepare(self, *, product_key: str, hero_version_id: str,
                source_variant_ids: tuple[str, ...], product: Any,
                context: Any) -> object:
        from commerce_ops.application.media.hero import HeroVersionStatus

        version = self._versions.get(hero_version_id)
        if version is None or version.product_key != product_key:
            raise InvalidStateError("the selected hero version is unavailable", details={"field": "hero_version_id", "reason": "hero_version_missing"})
        if version.status not in (HeroVersionStatus.READY, HeroVersionStatus.ARCHIVED):
            raise InvalidStateError("the selected hero version cannot be cloned", details={"field": "hero_version_id", "reason": "hero_version_not_ready"})
        active_ids = tuple(
            variant.variant_id
            for style in product.styles
            if getattr(style.status, "value", style.status) == "active"
            for variant in style.variants
            if getattr(variant.status, "value", variant.status) == "active"
        )
        if version.coverage_gap(active_ids):
            raise InvalidStateError("the selected hero version does not cover the product", details={"field": "hero_version_id", "reason": "hero_coverage_missing"})
        bindings = {binding.variant_id: binding.sha256 for binding in version.bindings}
        if any(item not in bindings for item in source_variant_ids):
            raise InvalidStateError("the selected hero version does not cover a source variant", details={"field": "source_variant_ids", "reason": "hero_coverage_missing"})
        return SimpleNamespace(version=version, bindings=bindings)

    def apply(self, *, product_key: str, hero_version_id: str,
              source_variant_ids: tuple[str, ...], new_variant_ids: tuple[str, ...],
              context: Any, prepared: object) -> str:
        from commerce_ops.application.media.hero_service import HeroMutationAction, HeroMutationCommand
        from commerce_ops.application.product.hero import HeroVersionBinding

        version = getattr(prepared, "version", None)
        bindings = getattr(prepared, "bindings", None)
        if version is None or not isinstance(bindings, dict):
            raise InvalidStateError("hero coverage preparation is invalid", details={"reason": "hero_coverage_invalid"})
        seed = f"{product_key}:{hero_version_id}:{context.idempotency_key or ''}"
        digest = hashlib.sha256(seed.encode()).hexdigest()
        new_id = "hero-size-" + digest[:24]
        name = f"{version.version_name[:40]}-tallas-{digest[:8]}"

        def child(label: str):
            child_digest = hashlib.sha256(f"{digest}:{label}".encode()).hexdigest()[:32]
            return replace(context, idempotency_key="size-hero-" + child_digest)

        self._hero_service.execute(HeroMutationCommand(
            action=HeroMutationAction.CLONE_DRAFT, context=child("clone"),
            product_key=product_key, hero_version_id=new_id,
            mutation_id="size-hero-clone-" + digest[:24],
            source_version_id=hero_version_id, version_name=name,
        ))
        per_source = len(new_variant_ids) // len(source_variant_ids)
        for index, variant_id in enumerate(new_variant_ids):
            source_id = source_variant_ids[index // per_source]
            self._hero_service.execute(HeroMutationCommand(
                action=HeroMutationAction.SET_BINDING, context=child(f"bind-{index}"),
                product_key=product_key, hero_version_id=new_id,
                mutation_id="size-hero-bind-" + digest[:20] + f"-{index}",
                binding=HeroVersionBinding(variant_id=variant_id, sha256=bindings[source_id]),
            ))
        self._hero_service.execute(HeroMutationCommand(
            action=HeroMutationAction.PROMOTE, context=child("promote"),
            product_key=product_key, hero_version_id=new_id,
            mutation_id="size-hero-promote-" + digest[:24],
        ))
        return new_id



def build_product_structure_service(runtime, product_types):
    products = ProductCoreRevisionAdapter(runtime.revision_files)
    hero_coverage = _RuntimeHeroCoverage(runtime, products)
    def reject_standalone_allocation():
        raise InvalidStateError("use structure unit of work",details={"reason":"unsupported_operation"})
    registry = SQLiteSkuRegistryRepository(runtime.database, clock=SystemClock().now, write_guard=reject_standalone_allocation)
    def executor_factory(sku_request):
        return MutationExecutor(write_lock=runtime.lock,maintenance_gate=runtime.maintenance_gate,
            journal_repository=runtime.journal_repository,intent_repository=runtime.mutation_unit_of_work,
            revision_metadata_repository=runtime.revision_metadata_repository,snapshot_repository=runtime.revision_files,
            unit_of_work=StructureMutationUnitOfWorkAdapter(runtime.mutation_unit_of_work,sku_request),
            precondition_checker=ProductStructurePrecondition(products,service,sku_request),clock=SystemClock())
    service = ProductStructureService(product_reader=products,revision_metadata=runtime.revision_metadata_repository,
        snapshot_repository=products,sku_registry=registry,executor_factory=executor_factory,
        gallery=runtime.product_gallery,product_types=product_types,maintenance_gate=runtime.maintenance_gate,
        intent_repository=runtime.mutation_unit_of_work, hero_coverage=hero_coverage)
    return service
