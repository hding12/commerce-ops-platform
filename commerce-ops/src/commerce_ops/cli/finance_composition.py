"""Finance composition: constructing the service never reads secrets or calls ML."""
from __future__ import annotations


def build_finance_service(runtime, *, sales_service=None, credential_resolver=None,
                          transport=None, clock=None):
    from commerce_ops.application.finance.service import FinanceService
    from commerce_ops.infrastructure.finance.mercado_reader import MercadoFinanceReader
    from commerce_ops.infrastructure.sqlite.finance_repository import SQLiteFinanceRepository
    from commerce_ops.infrastructure.sales import MercadoSalesTransport
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from .channel_composition import _default_credential_resolver
    from .sales_composition import build_sales_service

    resolver = credential_resolver if credential_resolver is not None else _default_credential_resolver(runtime)
    gateway = MercadoFinanceReader(token_provider=MercadoStringTokenProvider(resolver),
                                   transport=transport if transport is not None else MercadoSalesTransport())
    kwargs = {} if clock is None else {"clock": clock}
    return FinanceService(accounts=runtime.channel_store,
                          sales=sales_service if sales_service is not None else build_sales_service(runtime),
                          store=SQLiteFinanceRepository(runtime.database), gateway=gateway,
                          write_gate=runtime.maintenance_gate, **kwargs)
