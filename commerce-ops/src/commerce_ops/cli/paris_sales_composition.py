"""Paris 后台同步与本地销售工作台组合；构造不请求渠道。"""
from __future__ import annotations


def build_sales_workbench(runtime, sales_service):
    from commerce_ops.application.sales.workbench import SalesWorkbenchService
    from commerce_ops.infrastructure.sqlite.sales_workbench_repository import SQLiteSalesWorkbenchRepository
    from commerce_ops.infrastructure.sales.paris_reader import ParisSalesReader, ParisSalesTransport
    from commerce_ops.infrastructure.sales.paris_credentials import ParisSalesCredentials
    from .channel_composition import _default_credential_resolver
    credentials = ParisSalesCredentials(_default_credential_resolver(runtime))
    reader = ParisSalesReader(credentials, credentials.seller_for, ParisSalesTransport())
    from commerce_ops.infrastructure.sqlite.feedback import FeedbackStore
    return SalesWorkbenchService(accounts=runtime.channel_store, sales_service=sales_service,
                                 repository=SQLiteSalesWorkbenchRepository(runtime.database), paris_label_reader=reader,
                                 feedback=FeedbackStore(runtime.database))


def build_paris_sales_sync(runtime, sales_service, *, credential_resolver=None, transport=None):
    from commerce_ops.application.sales.paris_sync import ParisSalesSync
    from commerce_ops.infrastructure.sales.paris_reader import ParisSalesReader, ParisSalesTransport
    from commerce_ops.infrastructure.sales.paris_credentials import ParisSalesCredentials
    from commerce_ops.infrastructure.sqlite.paris_sales_repository import SQLiteParisSalesRepository
    from .channel_composition import _default_credential_resolver
    resolver = credential_resolver if credential_resolver is not None else _default_credential_resolver(runtime)
    credentials = ParisSalesCredentials(resolver)
    reader = ParisSalesReader(credentials, credentials.seller_for, transport or ParisSalesTransport())
    def authorize(context, account_key):
        sales_service._require_identity(context, "sync", account_key)
        return True
    return ParisSalesSync(runtime.channel_store, reader, authorize=authorize,
                          repository=SQLiteParisSalesRepository(runtime.database),
                          write_gate=runtime.maintenance_gate)
