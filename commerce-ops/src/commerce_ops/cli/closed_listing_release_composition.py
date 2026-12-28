"""Shared runtime composition for controlled closed listing allocation release."""
from .usage_composition import meter
def build_closed_listing_release_service(runtime, *, credential_resolver=None, transport=None, clock_now=None):
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from commerce_ops.application.channel.closed_listing_release import ClosedListingReleaseService
    from commerce_ops.application.channel.services import ChannelQueryService
    from commerce_ops.infrastructure.closed_listing_gateway import MercadoClosedListingGateway, ClosedListingGatewayError
    from mercado_ops.adapters.v2.transport import UrllibJsonTransport
    from .channel_composition import _default_credential_resolver
    resolver = credential_resolver if credential_resolver is not None else _default_credential_resolver(runtime)
    gateway = MercadoClosedListingGateway(MercadoStringTokenProvider(resolver), meter(runtime, transport if transport is not None else UrllibJsonTransport(), "刊登恢复"))
    from commerce_ops.application.contracts import InvalidStateError
    class SafeGateway:
        def inspect(self, account, external_id, expected_seller_sku):
            try:
                return gateway.inspect(account, external_id, expected_seller_sku)
            except ClosedListingGatewayError as exc:
                raise InvalidStateError("Cannot verify closed listing", details={"reason": exc.reason}) from None
    return ClosedListingReleaseService(query=ChannelQueryService(store=runtime.channel_store),
        gateway=SafeGateway(), store=runtime.channel_store, write_gate=runtime.maintenance_gate,
        write_lock=runtime.lock, now=clock_now)
