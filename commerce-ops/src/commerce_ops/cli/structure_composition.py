"""正式商品结构追加的真实 Runtime 组合。"""

from commerce_ops.application.contracts import InvalidStateError
from commerce_ops.application.product.structure import (
    ProductStructureService, StructureMutationUnitOfWorkAdapter, ProductStructurePrecondition,
)
from commerce_ops.application.mutation.executor import MutationExecutor
from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.infrastructure.sqlite.sku_repository import SQLiteSkuRegistryRepository
from commerce_ops.cli.bootstrap import SystemClock



def build_product_structure_service(runtime, product_types):
    products = ProductCoreRevisionAdapter(runtime.revision_files)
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
        gallery=runtime.product_gallery,product_types=product_types,maintenance_gate=runtime.maintenance_gate,intent_repository=runtime.mutation_unit_of_work)
    return service
