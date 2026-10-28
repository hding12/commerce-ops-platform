"""Production composition for the Paris existing-listing content machine API."""
from __future__ import annotations


def build_paris_content_service(runtime, *, credential_resolver=None, clock=None):
    from commerce_ops.application.channel.accounts import Channel
    from commerce_ops.application.channel.paris_content import ParisContentService
    from commerce_ops.application.channel.services import ChannelQueryService
    from commerce_ops.infrastructure.sqlite.published_content_repository import SQLitePublishedContentRepository
    from commerce_ops.cli.worker_composition import build_channel_adapters
    from commerce_ops.cli.channel_composition import _default_credential_resolver

    resolver = credential_resolver if credential_resolver is not None else _default_credential_resolver(runtime)
    adapters = build_channel_adapters(resolver)
    query = ChannelQueryService(store=runtime.channel_store)
    return ParisContentService(
        accounts=query, query=query, gateway=adapters[Channel.PARIS],
        store=SQLitePublishedContentRepository(runtime.database),
        write_gate=runtime.maintenance_gate, clock=clock.now if clock is not None else None,
    )


__all__ = ["build_paris_content_service"]
