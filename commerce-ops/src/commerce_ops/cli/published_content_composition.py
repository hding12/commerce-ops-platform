"""Web composition for Mercado Libre published Listing content operations."""
from __future__ import annotations
from .usage_composition import meter


def build_published_content_services(runtime, *, credential_resolver=None, transport=None, clock=None):
    """Build the Application service and its authorized remote catalog query."""
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from commerce_ops.application.channel.published_content import PublishedContentService
    from commerce_ops.application.channel.published_content_catalog import PublishedContentCatalogService
    from commerce_ops.application.channel.services import ChannelQueryService
    from commerce_ops.infrastructure.published_content_gateway import MercadoPublishedContentGateway
    from commerce_ops.infrastructure.sqlite.published_content_repository import SQLitePublishedContentRepository
    from mercado_ops.adapters.v2.transport import UrllibJsonTransport

    from .channel_composition import _default_credential_resolver

    resolver = credential_resolver if credential_resolver is not None else _default_credential_resolver(runtime)
    gateway = MercadoPublishedContentGateway(
        token_provider=MercadoStringTokenProvider(resolver),
        transport=meter(runtime, transport if transport is not None else UrllibJsonTransport(), "在售商品"),
    )
    accounts = ChannelQueryService(store=runtime.channel_store)
    service = PublishedContentService(
        accounts=accounts,
        gateway=gateway,
        store=SQLitePublishedContentRepository(runtime.database),
        write_gate=runtime.maintenance_gate,
        clock=clock,
    )
    catalog = PublishedContentCatalogService(query=accounts, gateway=gateway)
    return service, catalog


__all__ = ["build_published_content_services"]
