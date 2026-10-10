"""Composition root for sales packaging Application service."""

from commerce_ops.adapters.product_core import ProductCoreRevisionAdapter
from commerce_ops.application.contracts import InvalidStateError, utc_now
from commerce_ops.application.product.sales_packaging import SalesPackagingService
from commerce_ops.infrastructure.sqlite.sales_packaging import SQLiteSalesPackagingStore
from commerce_ops.infrastructure.sqlite.sku_repository import SQLiteSkuRegistryRepository


def _reject_standalone_sku_allocation():
    raise InvalidStateError("standalone SKU allocation is disabled", details={"reason": "standalone_allocation_disabled"})


def build_sales_packaging_service(runtime):
    return SalesPackagingService(
        store=SQLiteSalesPackagingStore(runtime.database, runtime.audit_repository),
        metadata=runtime.revision_metadata_repository,
        products=ProductCoreRevisionAdapter(runtime.revision_files),
        sku_allocations=SQLiteSkuRegistryRepository(
            runtime.database, clock=utc_now, write_guard=_reject_standalone_sku_allocation,
        ),
        hero_versions=runtime.hero_versions,
        gallery=runtime.product_gallery,
        media_blobs=runtime.media_blob_files,
        write_lock=runtime.lock,
        write_gate=runtime.maintenance_gate,
    )


__all__ = ["build_sales_packaging_service"]
