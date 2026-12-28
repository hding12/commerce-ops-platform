"""Cost calculations use existing credentials and shared account grants; zero IO at construction."""
from .usage_composition import meter
def build_costing_service(runtime, *, credential_resolver=None, transport=None, clock=None):
    from commerce_ops.infrastructure.sqlite.market_archive import MarketArchive
    from commerce_ops.application.costing.service import CostingService
    from commerce_ops.application.cost_sources import ChannelCostSourceResolver
    from commerce_ops.infrastructure.costing.mercado_gateway import MercadoCostingGateway
    from commerce_ops.infrastructure.sqlite.costing_repository import SQLiteCostingRepository
    from commerce_ops.infrastructure.sqlite.ads_read_repository import SQLiteAdsReadRepository
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from mercado_ops.adapters.v2.transport import UrllibJsonTransport
    from .channel_composition import _default_credential_resolver
    resolver = credential_resolver if credential_resolver is not None else _default_credential_resolver(runtime)
    gateway = MercadoCostingGateway(MercadoStringTokenProvider(resolver), meter(runtime, transport if transport is not None else UrllibJsonTransport(), "成本测算"))
    from .usage_composition import usage_store
    archive = MarketArchive(runtime.data_paths, runtime.database, runtime.maintenance_gate)
    archive.usage = usage_store(runtime)
    return CostingService(accounts=runtime.channel_store, grants=SQLiteAdsReadRepository(runtime.database),
        gateway=gateway, store=SQLiteCostingRepository(runtime.database, audit_repository=runtime.audit_repository),
        market_archive=archive,
        write_gate=runtime.maintenance_gate, clock=clock,
        source_resolver=ChannelCostSourceResolver(channels=runtime.channel_store, purchase_costs=runtime.purchase_costs, gateway=gateway))
