"""库存分配渠道同步服务的生产组合。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from commerce_ops.cli.bootstrap import Runtime, WorkerBundle


class _LatestProductSource:
    """读取最新正式 Revision，供库存写入校验生命周期与 Variant 身份。"""

    __slots__ = ("_metadata", "_products")

    def __init__(self, metadata: object, products: object) -> None:
        self._metadata, self._products = metadata, products

    def get_latest_product(self, product_key: str):
        metadata = self._metadata.latest(product_key)
        if metadata is None:
            return None
        return self._products.get(product_key, metadata.revision_id)


def _dependencies(runtime: object):
    from commerce_ops.application.contracts.errors import ConfigurationError
    from commerce_ops.adapters.channel.inventory_source import ChannelInventorySource
    from commerce_ops.cli.inventory_composition import _SkuRegistryAllocationGate
    from commerce_ops.cli.worker_composition import (
        _default_credential_resolver, build_channel_adapters,
    )
    from commerce_ops.application.inventory.allocation_service import AllocationQueryService
    from commerce_ops.infrastructure.sqlite.allocation_repository import SQLiteReconciliationRepository
    from commerce_ops.infrastructure.sqlite.inventory_distribution_store import SQLiteInventoryDistributionStore
    from commerce_ops.infrastructure.sqlite.reallocation_store import SQLiteReallocationStore
    from commerce_ops.infrastructure.sqlite.sku_repository import SQLiteSkuRegistryRepository
    from commerce_ops.cli.bootstrap import SystemClock
    from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter

    if runtime is None or not callable(getattr(runtime, "worker_bundle", None)):
        raise ConfigurationError("inventory distribution composition requires a Runtime",
                                 details={"field": "runtime", "reason": "dependency_invalid"})
    bundle = runtime.worker_bundle()
    resolver = _default_credential_resolver(bundle)
    from .usage_composition import meter
    adapters = build_channel_adapters(resolver, mercado_transport=meter(runtime,None,"渠道库存"))
    clock = SystemClock()
    skus = SQLiteSkuRegistryRepository(runtime.database, clock=clock.now,
                                       write_guard=_SkuRegistryAllocationGate(runtime))
    reallocation_store = SQLiteReallocationStore(runtime.database)
    reconciliations = SQLiteReconciliationRepository(runtime.database)
    allocations = AllocationQueryService(skus=skus, ledger=runtime.inventory_ledger,
        store=reallocation_store, reconciliations=reconciliations)
    source = ChannelInventorySource(store=runtime.channel_store, adapters=adapters, clock=clock)
    product_source = _LatestProductSource(
        runtime.revision_metadata_repository,
        ProductCoreRevisionAdapter(runtime.revision_files),
    )
    store = SQLiteInventoryDistributionStore(runtime.database)
    return bundle, clock, allocations, source, product_source, store, skus


def build_inventory_distribution_service(runtime: "Runtime"):
    """构造 Web/Application 使用的服务；构造阶段不读凭证、不发网络。"""
    from commerce_ops.application.inventory.distribution import InventoryDistributionService

    _bundle, clock, allocations, source, product_source, store, skus = _dependencies(runtime)
    return InventoryDistributionService(
        store=store, source=source, products=product_source, skus=skus, ledger=runtime.inventory_ledger,
        allocation=allocations, maintenance_gate=runtime.maintenance_gate, clock=clock,
        allow_new_distributions=False,
    )


def build_inventory_distribution_worker(bundle: "WorkerBundle", *, adapters: object,
                                        clock: object | None = None):
    """把分配 Worker 装入既有单 ChannelWorker 进程与同一数据库。"""
    from commerce_ops.adapters.channel.inventory_source import ChannelInventorySource
    from commerce_ops.cli.bootstrap import SystemClock
    from commerce_ops.infrastructure.sqlite.inventory_distribution_store import SQLiteInventoryDistributionStore
    from commerce_ops.worker.inventory_distribution import InventoryDistributionWorker
    from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter

    if bundle is None or getattr(bundle, "database", None) is None:
        raise TypeError("inventory distribution worker requires a WorkerBundle")
    resolved_clock = clock or SystemClock()
    source = ChannelInventorySource(store=bundle.channel_store, adapters=adapters,
                                    clock=resolved_clock)
    return InventoryDistributionWorker(
        store=SQLiteInventoryDistributionStore(bundle.database), source=source,
        channel_store=bundle.channel_store,
        products=_LatestProductSource(bundle.runtime.revision_metadata_repository,
                                      ProductCoreRevisionAdapter(bundle.runtime.revision_files)),
        write_gate=bundle.maintenance_gate,
        clock=resolved_clock,
    )


__all__ = ["build_inventory_distribution_service", "build_inventory_distribution_worker"]
