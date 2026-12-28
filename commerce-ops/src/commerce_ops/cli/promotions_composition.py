"""活动模块生产组合：构造时不读取凭证、不访问网络。"""
from __future__ import annotations
from .usage_composition import meter


def build_promotions_service(runtime, *, credential_resolver=None, transport=None, clock=None):
    from commerce_ops.application.promotions.service import PromotionsService
    from commerce_ops.infrastructure.promotions.gateway import MercadoPromotionsGateway
    from commerce_ops.infrastructure.sqlite.promotions_repository import SQLitePromotionsRepository
    from commerce_ops.infrastructure.sqlite.ads_read_repository import SQLiteAdsReadRepository
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from mercado_ops.adapters.v2.transport import UrllibJsonTransport
    from .channel_composition import _default_credential_resolver

    resolver = credential_resolver if credential_resolver is not None else _default_credential_resolver(runtime)
    gateway = MercadoPromotionsGateway(
        token_provider=MercadoStringTokenProvider(resolver),
        transport=meter(runtime, transport if transport is not None else UrllibJsonTransport(), "促销"),
    )
    return PromotionsService(
        accounts=runtime.channel_store,
        grants=SQLiteAdsReadRepository(runtime.database),
        gateway=gateway,
        store=SQLitePromotionsRepository(runtime.database, audit_repository=runtime.audit_repository),
        write_gate=runtime.maintenance_gate,
        clock=clock,
    )
