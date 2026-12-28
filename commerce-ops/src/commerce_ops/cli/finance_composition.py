"""Finance composition: constructing the service never reads secrets or calls ML."""
from __future__ import annotations


def build_finance_service(runtime, *, sales_service=None, credential_resolver=None,
                          transport=None, clock=None, report_client_factory=None):
    from commerce_ops.application.finance.service import FinanceService
    from commerce_ops.infrastructure.finance.mercado_reader import MercadoFinanceReader
    from commerce_ops.infrastructure.sqlite.finance_repository import SQLiteFinanceRepository
    from commerce_ops.infrastructure.sales import MercadoSalesTransport
    from commerce_ops.cli.usage_composition import meter
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from .channel_composition import _default_credential_resolver
    from .sales_composition import build_sales_service

    resolver = credential_resolver if credential_resolver is not None else _default_credential_resolver(runtime)
    from commerce_ops.infrastructure.finance.payments import read_payment
    gateway = MercadoFinanceReader(token_provider=MercadoStringTokenProvider(resolver),
                                   transport=meter(runtime,transport if transport is not None else MercadoSalesTransport(),"财务"),
                                   payment_reader=read_payment if transport is None else None)
    kwargs = {} if clock is None else {"clock": clock}
    from commerce_ops.infrastructure.sqlite.finance_links import FinanceLinks
    from .ads_composition import build_ads_read_service
    service = FinanceService(profit_links=FinanceLinks(runtime.database),
                          profit_ads=build_ads_read_service(runtime, credential_resolver=resolver).analytics,
                          accounts=runtime.channel_store,
                          sales=sales_service if sales_service is not None else build_sales_service(runtime),
                          store=SQLiteFinanceRepository(runtime.database), gateway=gateway,
                          write_gate=runtime.maintenance_gate, purchase_costs=runtime.purchase_costs, **kwargs)

    from commerce_ops.application.finance.release_reports import FinanceReleaseReports
    from commerce_ops.application.finance.cash import FinanceCashCollector
    from commerce_ops.infrastructure.finance.release_reports import MercadoReleaseReports, CONFIG
    from commerce_ops.infrastructure.finance.release_csv import parse_report
    from commerce_ops.infrastructure.sqlite.finance_report_journal import FinanceReportJournal
    def report_gateway(account):
        from time import monotonic
        gateway._validate_account(account)
        token=gateway._tokens.token_for(account.credential_ref)
        who=gateway._get({"token":token,"started":monotonic(),"calls":0},"/users/me")
        seller=str(who.get("id"));expected=account.config_profile.get("seller_id")
        if who.get("site_id")!="MLC" or not who.get("id") or (expected and str(expected)!=seller):
            from commerce_ops.infrastructure.finance.release_reports import ReleaseReportError
            raise ReleaseReportError("account_owner_mismatch")
        return (report_client_factory or MercadoReleaseReports)(token),seller
    reports=FinanceReleaseReports(service,FinanceReportJournal(runtime.database),report_gateway,CONFIG)
    from commerce_ops.application.finance.settlement_reports import FinanceSettlementReports, SettlementJournal
    from commerce_ops.infrastructure.finance.settlement_reports import MercadoSettlementReports, CONFIG as SETTLEMENT_CONFIG, parse_settlement
    def settlement_gateway(account):
        client,seller=report_gateway(account)
        return MercadoSettlementReports(client._token),seller
    settlements=FinanceSettlementReports(service,SettlementJournal(FinanceReportJournal(runtime.database)),settlement_gateway,SETTLEMENT_CONFIG)
    def pack_reader(context,account_key,pack_ids):
        service._identity(context,sync=True);service._account_keys(context,account_key)
        return gateway.read_pack_members(runtime.channel_store.get_account(account_key),pack_ids)
    def fee_reader(context, account_key, ids):
        service._identity(context,sync=True)
        service._account_keys(context,account_key)
        return gateway.read_order_fees(runtime.channel_store.get_account(account_key),ids)
    service._cash_source=FinanceCashCollector(reports,parse_report,service._clock,wait_seconds=300,
        settlement_reports=settlements,settlement_decoder=parse_settlement,pack_reader=pack_reader,fee_reader=fee_reader)
    return service
