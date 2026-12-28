"""Read-only Channel inventory catalog composition; imports are lazy."""
from __future__ import annotations
from .usage_composition import meter


def build_channel_inventory_catalog_service(runtime, *, sales_service=None, clock=None):
    """Compose the account catalog from runtime stores without triggering remote IO."""
    from commerce_ops.application.channel.services import ChannelQueryService
    from commerce_ops.application.inventory.channel_catalog import ChannelInventoryCatalogService
    from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteObservedSnapshotRepository
    from commerce_ops.infrastructure.sqlite.sales_repository import SQLiteSalesRepository
    from commerce_ops.infrastructure.sqlite.external_listing_association import SQLiteExternalListingAssociationRepository

    if sales_service is None:
        from .sales_composition import build_sales_service
        sales_service = build_sales_service(runtime, clock=clock)
    kwargs = {} if clock is None else {"clock": clock}
    return ChannelInventoryCatalogService(
        query=ChannelQueryService(store=runtime.channel_store),
        snapshots=SQLiteObservedSnapshotRepository(runtime.database),
        sales=sales_service,
        sales_repository=SQLiteSalesRepository(runtime.database),
        packaging=runtime.channel_store,
        associations=SQLiteExternalListingAssociationRepository(runtime.database),
        **kwargs,
    )


__all__ = ["build_channel_inventory_catalog_service"]


def build_direct_channel_stock_service(runtime, *, credential_resolver=None, transport=None, clock=None):
    """专用店铺库存操作；不装配实物库存或分配服务。"""
    from commerce_ops.application.channel.services import ChannelQueryService
    from commerce_ops.application.inventory.direct_stock import DirectChannelStockService
    from commerce_ops.infrastructure.sqlite.direct_stock_repository import SQLiteDirectChannelStockRepository
    from commerce_ops.infrastructure.channel_inventory_gateway import MercadoDirectStockGateway
    from commerce_ops.infrastructure.paris_channel_inventory_gateway import ParisDirectStockGateway, RoutedDirectStockGateway
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from mercado_ops.adapters.v2.transport import UrllibJsonTransport
    from .channel_composition import _default_credential_resolver

    resolver = credential_resolver if credential_resolver is not None else _default_credential_resolver(runtime)
    return DirectChannelStockService(
        accounts=ChannelQueryService(store=runtime.channel_store),
        gateway=RoutedDirectStockGateway(MercadoDirectStockGateway(
            token_provider=MercadoStringTokenProvider(resolver),
            transport=meter(runtime, transport if transport is not None else UrllibJsonTransport(), "渠道库存")),
            ParisDirectStockGateway(resolver)),
        store=SQLiteDirectChannelStockRepository(runtime.database),
        write_gate=runtime.maintenance_gate, clock=clock,
    )
