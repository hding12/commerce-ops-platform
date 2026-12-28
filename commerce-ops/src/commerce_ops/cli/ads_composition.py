"""广告只读生产组合：构造零网络、零凭证读取；请求时按账号解析。"""
from __future__ import annotations
from .usage_composition import meter

from datetime import datetime, timezone


def build_ads_read_service(runtime, *, credential_resolver=None, transport=None, clock=None, costing_service=None):
    from commerce_ops.application.ads.read_service import AdsReadService
    from commerce_ops.infrastructure.sqlite.ads_read_repository import SQLiteAdsReadRepository
    from commerce_ops.infrastructure.ads.mercado_reader import MercadoAdsReader
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from mercado_ops.adapters.v2.transport import UrllibJsonTransport
    from .channel_composition import _default_credential_resolver

    resolver = credential_resolver if credential_resolver is not None else _default_credential_resolver(runtime)
    gateway = MercadoAdsReader(
        token_provider=MercadoStringTokenProvider(resolver),
        transport=meter(runtime, transport if transport is not None else UrllibJsonTransport(), "广告"),
    )
    store = SQLiteAdsReadRepository(runtime.database)
    selected_clock = clock if clock is not None else lambda: datetime.now(timezone.utc)
    read = AdsReadService(
        accounts=runtime.channel_store,
        gateway=gateway,
        store=store,
        clock=selected_clock,
        costing_service=costing_service,
    )
    from commerce_ops.application.ads.snapshot_service import AdsSnapshotService, AdsServices
    from commerce_ops.infrastructure.ads.snapshot_exporter import MercadoAdsSnapshotExporter
    snapshot = AdsSnapshotService(accounts=runtime.channel_store, grants=store,
        exporter=MercadoAdsSnapshotExporter(token_provider=MercadoStringTokenProvider(resolver),
            transport=meter(runtime, transport if transport is not None else UrllibJsonTransport(), "广告"), clock=selected_clock),
        clock=selected_clock, costing_service=costing_service)
    from commerce_ops.application.ads.analytics_service import AdsAnalyticsService
    from commerce_ops.infrastructure.ads.analytics_reader import MercadoAdsAnalyticsReader
    from commerce_ops.infrastructure.sqlite.ads_analytics_repository import SQLiteAdsAnalyticsRepository
    analytics = AdsAnalyticsService(accounts=runtime.channel_store, grants=store,
        store=SQLiteAdsAnalyticsRepository(runtime.database),
        collector=MercadoAdsAnalyticsReader(token_provider=MercadoStringTokenProvider(resolver),
            transport=meter(runtime, transport if transport is not None else UrllibJsonTransport(), "广告")),
        write_gate=runtime.maintenance_gate, clock=selected_clock)
    return AdsServices(read, snapshot, analytics)
