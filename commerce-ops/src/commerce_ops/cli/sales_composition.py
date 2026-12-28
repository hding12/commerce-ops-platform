"""销售只读生产组合；构造不读取凭证或访问平台。"""
from __future__ import annotations
from .usage_composition import meter


def build_sales_service(runtime, *, credential_resolver=None, transport=None,
                        label_transport=None, clock=None):
    from commerce_ops.application.sales import SalesService
    from commerce_ops.infrastructure.sqlite.sales_aftersales_repository import SQLiteSalesAftersalesRepository
    from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
    from commerce_ops.application.contracts import InvalidStateError, utc_now
    from commerce_ops.application.sales.fixed_bundle_picking import FixedBundlePickingProjection
    from commerce_ops.adapters.product_core.fixed_bundle_picking import project_component_specs
    from commerce_ops.infrastructure.sqlite.sku_repository import SQLiteSkuRegistryRepository
    from commerce_ops.infrastructure.sales import MercadoSalesReader, MercadoSalesTransport
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from .channel_composition import _default_credential_resolver

    resolver = credential_resolver if credential_resolver is not None else _default_credential_resolver(runtime)
    gateway = MercadoSalesReader(
        token_provider=MercadoStringTokenProvider(resolver),
        transport=meter(runtime, transport if transport is not None else MercadoSalesTransport(), "销售与售后"),
        label_transport=meter(runtime, label_transport if label_transport is not None else MercadoSalesTransport(), "物流面单"),
    )
    kwargs = {} if clock is None else {"clock": clock}
    def reject_standalone_sku_allocation():
        raise InvalidStateError("standalone SKU allocation is disabled", details={"reason": "standalone_allocation_disabled"})

    picking_projection = FixedBundlePickingProjection(
        products=ProductCoreRevisionAdapter(runtime.revision_files),
        sku_allocations=SQLiteSkuRegistryRepository(
            runtime.database, clock=utc_now, write_guard=reject_standalone_sku_allocation,
        ),
        component_projector=project_component_specs,
    )
    return SalesService(accounts=runtime.channel_store,
                        store=SQLiteSalesAftersalesRepository(runtime.database),
                        gateway=gateway, write_gate=runtime.maintenance_gate,
                        bundle_picking_projection=picking_projection, **kwargs)


def build_sales_history_service(runtime, *, credential_resolver=None, transport=None, clock=None):
    """历史补查使用独立水位，复用正常销售响应校验与落库。"""
    from commerce_ops.application.sales.history import SalesHistoryService
    from commerce_ops.infrastructure.sqlite.sales_repository import SQLiteSalesRepository
    from commerce_ops.infrastructure.sqlite.sales_history_repository import SQLiteSalesHistoryRepository
    from commerce_ops.infrastructure.sales import MercadoSalesReader, MercadoSalesTransport
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from .channel_composition import _default_credential_resolver

    resolver = credential_resolver if credential_resolver is not None else _default_credential_resolver(runtime)
    gateway = MercadoSalesReader(token_provider=MercadoStringTokenProvider(resolver),
                                 transport=meter(runtime, transport if transport is not None else MercadoSalesTransport(), "销售与售后"))
    kwargs = {} if clock is None else {"clock": clock}
    return SalesHistoryService(accounts=runtime.channel_store, gateway=gateway,
                               orders_store=SQLiteSalesRepository(runtime.database),
                               history_store=SQLiteSalesHistoryRepository(runtime.database),
                               write_gate=runtime.maintenance_gate, **kwargs)


def build_sales_inventory_service(runtime, *, clock=None):
    """构建独立销售记账服务；不在构造时扣库或访问远端。"""
    import uuid
    from commerce_ops.application.contracts.dto import utc_now
    from commerce_ops.application.sales.inventory import SalesInventoryService
    from commerce_ops.infrastructure.sqlite.sales_inventory_repository import SQLiteSalesInventoryRepository

    from commerce_ops.infrastructure.sqlite.existing_listing_binding import SQLiteExistingListingBindingRepository

    return SalesInventoryService(repository=SQLiteSalesInventoryRepository(
                                     runtime.database, binding_resolver=SQLiteExistingListingBindingRepository(runtime.database),
                                     track_local_stock=False),
                                 write_gate=runtime.maintenance_gate, clock=clock or utc_now,
                                 event_id_factory=lambda: str(uuid.uuid4()))
