"""Composition root for sales packaging Application service."""

from commerce_ops.adapters.product_core import ProductCoreRevisionAdapter
from commerce_ops.application.product.sales_packaging import SalesPackagingService
from commerce_ops.infrastructure.sqlite.sales_packaging import SQLiteSalesPackagingStore


def build_sales_packaging_service(runtime):
    return SalesPackagingService(
        store=SQLiteSalesPackagingStore(runtime.database, runtime.audit_repository),
        metadata=runtime.revision_metadata_repository,
        products=ProductCoreRevisionAdapter(runtime.revision_files),
        hero_versions=runtime.hero_versions,
        write_lock=runtime.lock,
        write_gate=runtime.maintenance_gate,
    )


__all__ = ["build_sales_packaging_service"]
