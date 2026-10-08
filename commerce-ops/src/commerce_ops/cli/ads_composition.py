"""广告只读生产组合：构造零网络、零凭证读取；请求时按账号解析。"""
from __future__ import annotations

from datetime import datetime, timezone


def build_ads_read_service(runtime, *, credential_resolver=None, transport=None, clock=None):
    from commerce_ops.application.ads.read_service import AdsReadService
    from commerce_ops.infrastructure.sqlite.ads_read_repository import SQLiteAdsReadRepository
    from commerce_ops.infrastructure.ads.mercado_reader import MercadoAdsReader
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from mercado_ops.adapters.v2.transport import UrllibJsonTransport
    from .channel_composition import _default_credential_resolver

    resolver = credential_resolver if credential_resolver is not None else _default_credential_resolver(runtime)
    gateway = MercadoAdsReader(
        token_provider=MercadoStringTokenProvider(resolver),
        transport=transport if transport is not None else UrllibJsonTransport(),
    )
    return AdsReadService(
        accounts=runtime.channel_store,
        gateway=gateway,
        store=SQLiteAdsReadRepository(runtime.database),
        clock=clock if clock is not None else lambda: datetime.now(timezone.utc),
    )
