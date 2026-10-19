"""只接线商品卡归并 Application；调用者须使用受控 Admin 身份。"""
from uuid import uuid4

from commerce_ops.application.channel.existing_listing_binding import ExistingListingBindingService
from commerce_ops.application.channel.services import ChannelQueryService
from commerce_ops.application.contracts import InvalidStateError, utc_now
from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
from commerce_ops.adapters.channel.external_listing_reader import MercadoExternalListingReader, MercadoExternalListingReaderError
from commerce_ops.adapters.channel.existing_listing_binding_reader import BindingRemoteFactsReader
from commerce_ops.infrastructure.sales import MercadoSalesTransport
from commerce_ops.infrastructure.sqlite.existing_listing_binding import SQLiteExistingListingBindingRepository
from commerce_ops.cli.channel_composition import _default_credential_resolver


def build_existing_listing_binding_service(runtime, context):
    reader = MercadoExternalListingReader(MercadoStringTokenProvider(_default_credential_resolver(runtime)), MercadoSalesTransport())

    class Gateway:
        def fetch(self, account, external_id):
            try:
                return reader.fetch(account, external_id)
            except MercadoExternalListingReaderError as exc:
                raise InvalidStateError("无法核对渠道商品，合并尚未执行", details={"reason": exc.code}) from None

    # 原始身份查询用于迁移证据；不将已生效投影当作新迁移来源。
    query = ChannelQueryService(store=runtime.channel_store)
    remote = BindingRemoteFactsReader(query, Gateway(), context)
    store = SQLiteExistingListingBindingRepository(runtime.database, remote_facts=remote,
                                                   now=utc_now, write_lock=runtime.lock)
    return ExistingListingBindingService(store, runtime.maintenance_gate, now=utc_now,
                                         id_factory=lambda: "binding-merge-" + uuid4().hex)
