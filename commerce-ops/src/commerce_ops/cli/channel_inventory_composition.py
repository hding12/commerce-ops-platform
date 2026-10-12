"""Read-only Channel inventory catalog composition; imports are lazy."""
from __future__ import annotations


def build_channel_inventory_catalog_service(runtime, *, sales_service=None, clock=None):
    """Compose the account catalog from runtime stores without triggering remote IO."""
    from commerce_ops.application.channel.services import ChannelQueryService
    from commerce_ops.application.inventory.channel_catalog import ChannelInventoryCatalogService
    from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteObservedSnapshotRepository
    from commerce_ops.infrastructure.sqlite.sales_repository import SQLiteSalesRepository

    if sales_service is None:
        from .sales_composition import build_sales_service
        sales_service = build_sales_service(runtime, clock=clock)
    kwargs = {} if clock is None else {"clock": clock}
    return ChannelInventoryCatalogService(
        query=ChannelQueryService(store=runtime.channel_store),
        snapshots=SQLiteObservedSnapshotRepository(runtime.database),
        sales=sales_service,
        sales_repository=SQLiteSalesRepository(runtime.database),
        **kwargs,
    )


__all__ = ["build_channel_inventory_catalog_service"]
