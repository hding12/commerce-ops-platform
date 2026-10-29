"""Production composition for the one-field Product TEXT mutation service."""
from __future__ import annotations

from typing import Any

from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.application.mutation.executor import MutationExecutor
from commerce_ops.application.product.text_fields import ProductTextFieldService
from commerce_ops.cli.bootstrap import SystemClock


def build_product_text_field_service(runtime: Any, product_types: Any) -> ProductTextFieldService:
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

    return ProductTextFieldService(
        product_reader=products,
        revision_metadata=runtime.revision_metadata_repository,
        snapshot_repository=products,
        executor_factory=executor_factory,
        intent_repository=runtime.mutation_unit_of_work,
        product_types=product_types,
    )


__all__ = ["build_product_text_field_service"]
