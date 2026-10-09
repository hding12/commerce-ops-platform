"""销售只读生产组合；构造不读取凭证或访问平台。"""
from __future__ import annotations


def build_sales_service(runtime, *, credential_resolver=None, transport=None,
                        label_transport=None, clock=None):
    from commerce_ops.application.sales import SalesService
    from commerce_ops.infrastructure.sqlite.sales_repository import SQLiteSalesRepository
    from commerce_ops.infrastructure.sales import MercadoSalesReader, MercadoSalesTransport
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from .channel_composition import _default_credential_resolver

    resolver = credential_resolver if credential_resolver is not None else _default_credential_resolver(runtime)
    gateway = MercadoSalesReader(
        token_provider=MercadoStringTokenProvider(resolver),
        transport=transport if transport is not None else MercadoSalesTransport(),
        label_transport=label_transport,
    )
    kwargs = {} if clock is None else {"clock": clock}
    return SalesService(accounts=runtime.channel_store,
                        store=SQLiteSalesRepository(runtime.database),
                        gateway=gateway, write_gate=runtime.maintenance_gate, **kwargs)
