"""Compose image updates without opening files or resolving credentials at construction."""
from .usage_composition import meter
def build_hero_shop_service(runtime):
    from commerce_ops.application.channel.accounts import Channel
    from commerce_ops.application.channel.services import ChannelQueryService
    from commerce_ops.application.channel.hero_shop_update import HeroShopCatalog, HeroShopUpdateService
    from commerce_ops.infrastructure.hero_shop_gateway import HeroShopGateway
    from commerce_ops.infrastructure.published_content_gateway import MercadoPublishedContentGateway
    from commerce_ops.infrastructure.sqlite.published_content_repository import SQLitePublishedContentRepository
    from commerce_ops.infrastructure.sqlite.external_listing_association import SQLiteExternalListingAssociationRepository
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from mercado_ops.adapters.v2.client import MeliClient
    from mercado_ops.adapters.v2.transport import UrllibJsonTransport
    from .channel_composition import _default_credential_resolver
    from .worker_composition import build_channel_adapters
    from .media_composition import build_media_api_services
    from .sales_packaging_composition import build_sales_packaging_service

    resolver = _default_credential_resolver(runtime)
    token = MercadoStringTokenProvider(resolver)
    transport = meter(runtime, UrllibJsonTransport(), "商品主图")
    media = build_media_api_services(runtime)
    query = ChannelQueryService(store=runtime.channel_store)
    gateway = HeroShopGateway(mercado=MercadoPublishedContentGateway(token, transport),
        uploader=MeliClient(token_provider=token, transport=transport),
        paris=build_channel_adapters(resolver)[Channel.PARIS], gallery=media.gallery_query)
    return HeroShopUpdateService(query=query,
        catalog=HeroShopCatalog(query=query, media=media, packaging=build_sales_packaging_service(runtime),
            associations=SQLiteExternalListingAssociationRepository(runtime.database)),
        gateway=gateway, store=SQLitePublishedContentRepository(runtime.database), write_gate=runtime.maintenance_gate)
