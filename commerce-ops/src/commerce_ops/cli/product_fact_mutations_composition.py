"""正式事实及变体维度的受控 Mutation 服务装配。"""
from __future__ import annotations

from typing import Any
from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.application.mutation.executor import MutationExecutor
from commerce_ops.application.product.facts_write import ProductFactsWriteService
from commerce_ops.application.product.variant_dimensions import VariantDimensionsService
from commerce_ops.cli.bootstrap import SystemClock


def build_product_fact_mutation_services(runtime: Any, product_types: Any):
    products = ProductCoreRevisionAdapter(runtime.revision_files)

    def executor_factory(precondition_checker):
        return MutationExecutor(
            write_lock=runtime.lock, maintenance_gate=runtime.maintenance_gate,
            journal_repository=runtime.journal_repository,
            intent_repository=runtime.mutation_unit_of_work,
            revision_metadata_repository=runtime.revision_metadata_repository,
            snapshot_repository=runtime.revision_files,
            unit_of_work=runtime.mutation_unit_of_work,
            precondition_checker=precondition_checker, clock=SystemClock(),
        )

    shared = dict(product_reader=products,
                  revision_metadata=runtime.revision_metadata_repository,
                  snapshot_repository=products, executor_factory=executor_factory,
                  intent_repository=runtime.mutation_unit_of_work)
    return (ProductFactsWriteService(**shared, product_types=product_types),
            VariantDimensionsService(**shared, hero_repository=runtime.hero_versions))
