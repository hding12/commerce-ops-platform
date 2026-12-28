"""指定 Family 追加服务装配；构造不执行渠道调用。"""
from .usage_composition import meter
def build_family_append_service(runtime):
    from commerce_ops.application.channel.family_append import FamilyAppendService
    from commerce_ops.application.channel.services import ChannelQueryService
    from commerce_ops.infrastructure.family_append_gateway import MercadoFamilyAppendGateway
    from commerce_ops.infrastructure.published_content_gateway import MercadoPublishedContentGateway
    from commerce_ops.infrastructure.sqlite.published_content_repository import SQLitePublishedContentRepository
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from mercado_ops.adapters.v2.transport import UrllibJsonTransport
    from .channel_composition import _default_credential_resolver
    return FamilyAppendService(query=ChannelQueryService(store=runtime.channel_store),products=runtime.product_catalog_query,
        gateway=MercadoFamilyAppendGateway(MercadoPublishedContentGateway(MercadoStringTokenProvider(_default_credential_resolver(runtime)),meter(runtime, UrllibJsonTransport(), "商品族"))),
        store=SQLitePublishedContentRepository(runtime.database),write_gate=runtime.maintenance_gate)
