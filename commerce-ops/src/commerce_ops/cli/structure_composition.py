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
    StructureArchiveGuard,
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
        from core.v2.media_identity import product_media_groups
        groups = product_media_groups(product)
        resolved = replace(version, bindings=version.resolved_bindings(groups))
        if resolved.coverage_gap(active_ids):
            raise InvalidStateError("the selected hero version does not cover the product", details={"field": "hero_version_id", "reason": "hero_coverage_missing"})
        bindings = {binding.variant_id: binding.sha256 for binding in resolved.bindings}
        if any(item not in bindings for item in source_variant_ids):
            raise InvalidStateError("the selected hero version does not cover a source variant", details={"field": "source_variant_ids", "reason": "hero_coverage_missing"})
        shared = {binding.media_group_id for binding in version.group_bindings}
        return SimpleNamespace(version=version, bindings=bindings,
                               shared_sources=frozenset(key for key, group in groups.items() if group in shared))

    def apply(self, *, product_key: str, hero_version_id: str,
              source_variant_ids: tuple[str, ...], new_variant_ids: tuple[str, ...],
              context: Any, prepared: object,
              new_variant_source_ids: tuple[str, ...] | None = None,
              active_variant_ids: tuple[str, ...] | None = None) -> str:
        from commerce_ops.application.media.hero_service import HeroMutationAction, HeroMutationCommand
        from commerce_ops.application.product.hero import HeroVersionBinding

        version = getattr(prepared, "version", None)
        bindings = getattr(prepared, "bindings", None)
        if version is None or not isinstance(bindings, dict):
            raise InvalidStateError("hero coverage preparation is invalid", details={"reason": "hero_coverage_invalid"})
        if set(source_variant_ids).issubset(getattr(prepared, "shared_sources", frozenset())):
            return hero_version_id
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
        if active_variant_ids is not None:
            active = set(active_variant_ids)
            for index, variant_id in enumerate(sorted({b.variant_id for b in version.bindings} - active)):
                self._hero_service.execute(HeroMutationCommand(
                    action=HeroMutationAction.REMOVE_BINDING, context=child(f"remove-{index}"),
                    product_key=product_key, hero_version_id=new_id,
                    mutation_id="size-hero-remove-" + digest[:20] + f"-{index}",
                    variant_id=variant_id,
                ))
        source_for_variant = new_variant_source_ids
        if source_for_variant is None:
            per_source = len(new_variant_ids) // len(source_variant_ids)
            source_for_variant = tuple(source_variant_ids[index // per_source] for index in range(len(new_variant_ids)))
        if len(source_for_variant) != len(new_variant_ids):
            raise InvalidStateError("hero source mapping is invalid", details={"reason": "hero_coverage_invalid"})
        for index, variant_id in enumerate(new_variant_ids):
            source_id = source_for_variant[index]
            if source_id in getattr(prepared, "shared_sources", frozenset()):
                continue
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


class _RuntimeStructureArchiveGuard:
    """归档前在 Mutation 写锁内读取库存、渠道 Listing 和 Plan 的只读事实。"""

    def __init__(self, runtime: Any) -> None:
        from commerce_ops.infrastructure.sqlite.allocation_repository import SQLiteChannelAllocationRepository
        from commerce_ops.infrastructure.sqlite.existing_listing_binding import SQLiteExistingListingBindingRepository
        self._runtime = runtime
        self._allocations = SQLiteChannelAllocationRepository(runtime.database)
        self._bindings = SQLiteExistingListingBindingRepository(runtime.database)

    def _retired_sku_is_fully_rebound(self, *, product_key: str, sku: str) -> bool:
        """Allow retained pre-cutover balance only when every link is safely rebound."""
        from datetime import datetime, timezone

        links = []
        for account in self._runtime.channel_store.list_accounts():
            for listing in self._runtime.channel_store.list_listings_for_account(account.channel_account_key):
                if listing.product_key != product_key:
                    continue
                for member in listing.members:
                    if member.internal_sku == sku:
                        links.append((account.channel_account_key, listing, member))
        if not links:
            return False
        now = datetime.now(timezone.utc)
        conn = self._runtime.database.connect()
        try:
            for account_key, listing, member in links:
                binding = self._bindings.resolve_member(account_key, listing.listing_key,
                                                        member.member_key, as_of=now)
                if (binding is None or not hasattr(binding, "target_kind")
                        or binding.source_product_key != product_key
                        or binding.source_internal_sku != sku):
                    return False
                if binding.target_kind == "single":
                    if binding.target_internal_sku == sku:
                        return False
                    target_skus = (binding.target_internal_sku,)
                elif binding.target_kind == "fixed_bundle":
                    target_skus = tuple(component_sku for component_sku, _ in binding.components)
                    if sku in target_skus:
                        return False
                else:
                    return False
                occupancy = conn.execute(
                    "SELECT confirmed_quantity,unknown_exposure_quantity FROM channel_allocations WHERE internal_sku=?",
                    (sku,),
                ).fetchall()
                if any(int(row[0]) != 0 or int(row[1]) != 0 for row in occupancy):
                    return False
                job = conn.execute(
                    """SELECT 1 FROM channel_jobs j JOIN submissions s ON s.submission_id=j.submission_id
                       WHERE s.channel_account_key=? AND s.listing_key=? AND j.status IN ('pending','running','unknown') LIMIT 1""",
                    (account_key, listing.listing_key),
                ).fetchone()
                if job is not None:
                    return False
                pending_order = conn.execute(
                    """SELECT 1 FROM sales_inventory_order_items WHERE status IN ('pending','needs_review')
                       AND listing_key=? AND member_key=? LIMIT 1""",
                    (listing.listing_key, member.member_key),
                ).fetchone()
                if pending_order is not None:
                    return False
                # Target components must be represented by this exact effective
                # binding's occupancy proof; a target SKU difference alone is
                # never sufficient to retire a source variant.
                for target_sku in target_skus:
                    target_occupancy = conn.execute(
                        """SELECT 1 FROM existing_listing_binding_batch_occupancy
                           WHERE binding_version_id=? AND internal_sku=?""",
                        (binding.binding_version_id, target_sku),
                    ).fetchone()
                    if target_occupancy is None:
                        return False
        finally:
            conn.close()
        return True

    def check(self, *, product_key: str, variant_ids: tuple[str, ...],
              assignments: tuple[Any, ...], context: Any) -> None:
        from commerce_ops.application.channel.listings import ListingLifecycleStatus
        from commerce_ops.application.channel.plans import ListingPlanStatus

        skus = {item.internal_sku for item in assignments}
        for sku in skus:
            balance = self._runtime.inventory_ledger.get_balance(sku)
            rebound = self._retired_sku_is_fully_rebound(product_key=product_key, sku=sku)
            if balance is None or (balance.on_hand != 0 and not rebound):
                raise InvalidStateError("a variant with inventory cannot be archived", details={"reason": "inventory_not_zero"})
            for allocation in self._allocations.get_allocations(sku):
                if not rebound and (allocation.confirmed_quantity > 0 or allocation.unknown_exposure_quantity > 0):
                    raise InvalidStateError("a variant with channel allocation cannot be archived", details={"reason": "channel_allocation_active"})

        for account in self._runtime.channel_store.list_accounts():
            for listing in self._runtime.channel_store.list_listings_for_account(account.channel_account_key):
                if (listing.product_key == product_key
                        and listing.lifecycle_status in (ListingLifecycleStatus.ACTIVE, ListingLifecycleStatus.STOPPING)
                        and any(item.internal_sku in skus for item in listing.members)
                        and not all(self._retired_sku_is_fully_rebound(product_key=product_key, sku=item.internal_sku)
                                    for item in listing.members if item.internal_sku in skus)):
                    raise InvalidStateError("a variant has an active channel listing", details={"reason": "channel_listing_active"})
            for plan in self._runtime.channel_store.list_plans_for_account(account.channel_account_key):
                affected = [item.internal_sku for item in plan.members if item.internal_sku in skus]
                if (plan.product_key == product_key
                        and plan.status not in (ListingPlanStatus.DRAFT, ListingPlanStatus.CANCELED)
                        and any(not self._retired_sku_is_fully_rebound(product_key=product_key, sku=sku)
                                for sku in affected)):
                    raise InvalidStateError("a variant has a non-terminal channel plan", details={"reason": "channel_plan_active"})
                if plan.product_key == product_key and any(item.internal_sku in skus for item in plan.members):
                    for submission in self._runtime.channel_store.list_submissions_for_plan(plan.plan_id):
                        if submission.status.value not in {"succeeded", "failed", "canceled"}:
                            raise InvalidStateError("a variant has an in-flight channel submission", details={"reason": "channel_submission_active"})
                        for job in self._runtime.channel_store.list_jobs_for_submission(submission.submission_id):
                            if job.status.value not in {"succeeded", "failed", "canceled"}:
                                raise InvalidStateError("a variant has an in-flight channel job", details={"reason": "channel_job_active"})

        # External associations are provenance records rather than ChannelListing
        # rows, so include their member SKU mappings in the same archive blocker.
        for association in self._runtime.channel_store.list_external_listing_associations_for_product(product_key):
            if any(member.get("internal_sku") in skus for member in association.get("members", ())):
                raise InvalidStateError("a variant has an external channel association", details={"reason": "channel_listing_active"})



def build_product_structure_service(runtime, product_types):
    products = ProductCoreRevisionAdapter(runtime.revision_files)
    hero_coverage = _RuntimeHeroCoverage(runtime, products)
    archive_guard = _RuntimeStructureArchiveGuard(runtime)
    def reject_standalone_allocation():
        raise InvalidStateError("use structure unit of work",details={"reason":"unsupported_operation"})
    registry = SQLiteSkuRegistryRepository(runtime.database, clock=SystemClock().now, write_guard=reject_standalone_allocation)
    def executor_factory(sku_request, *, operation="product.structure.add", retire_variant_ids=()):
        return MutationExecutor(write_lock=runtime.lock,maintenance_gate=runtime.maintenance_gate,
            journal_repository=runtime.journal_repository,intent_repository=runtime.mutation_unit_of_work,
            revision_metadata_repository=runtime.revision_metadata_repository,snapshot_repository=runtime.revision_files,
            unit_of_work=StructureMutationUnitOfWorkAdapter(runtime.mutation_unit_of_work,sku_request),
            precondition_checker=ProductStructurePrecondition(products,service,sku_request,
                operation=operation, retire_variant_ids=retire_variant_ids,
                archive_guard=archive_guard),clock=SystemClock())
    service = ProductStructureService(product_reader=products,revision_metadata=runtime.revision_metadata_repository,
        snapshot_repository=products,sku_registry=registry,executor_factory=executor_factory,
        gallery=runtime.product_gallery,product_types=product_types,maintenance_gate=runtime.maintenance_gate,
        intent_repository=runtime.mutation_unit_of_work, hero_coverage=hero_coverage,
        archive_guard=archive_guard)
    return service
