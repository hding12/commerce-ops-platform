"""Production Runtime composition for Product size measurements."""

from __future__ import annotations

from typing import Any

from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.application.contracts import InvalidStateError
from commerce_ops.application.mutation.executor import MutationExecutor
from commerce_ops.application.product.size_measurements import SizeMeasurementsService
from commerce_ops.cli.bootstrap import SystemClock
from commerce_ops.infrastructure.sqlite.sku_repository import SQLiteSkuRegistryRepository


def _reject_standalone_sku_allocation() -> None:
    raise InvalidStateError("standalone SKU allocation is disabled", details={"reason": "standalone_allocation_disabled"})


def build_size_measurements_service(runtime: Any) -> SizeMeasurementsService:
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

    return SizeMeasurementsService(
        product_reader=products,
        revision_metadata=runtime.revision_metadata_repository,
        snapshot_repository=products,
        executor_factory=executor_factory,
        intent_repository=runtime.mutation_unit_of_work,
        sku_allocations=SQLiteSkuRegistryRepository(
            runtime.database, clock=SystemClock().now,
            write_guard=_reject_standalone_sku_allocation,
        ),
    )


__all__ = ["build_size_measurements_service"]
