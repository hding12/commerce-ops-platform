"""生产 Runtime 里的原始描述服务组合。"""

from __future__ import annotations

from typing import Any

from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.application.mutation.executor import MutationExecutor
from commerce_ops.application.product.source_description import SourceDescriptionService
from commerce_ops.cli.bootstrap import SystemClock


def build_source_description_service(runtime: Any) -> SourceDescriptionService:
    """组装原始描述 Use Case，复用通用 Mutation UoW/锁/恢复链路。"""
    products = ProductCoreRevisionAdapter(runtime.revision_files)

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

    return SourceDescriptionService(
        product_reader=products,
        revision_metadata=runtime.revision_metadata_repository,
        snapshot_repository=products,
        executor_factory=executor_factory,
        intent_repository=runtime.mutation_unit_of_work,
    )


__all__ = ["build_source_description_service"]
