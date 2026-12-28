"""No connections or file creation during startup."""


def usage_store(runtime):
    from commerce_ops.infrastructure.sqlite.api_usage import UsageStore

    return UsageStore(runtime.data_paths, runtime.database, runtime.maintenance_gate)


def meter(runtime, transport, module):
    from commerce_ops.infrastructure.usage_transport import MeteredTransport

    if isinstance(transport, MeteredTransport):
        return transport
    if transport is None:
        from mercado_ops.adapters.v2.transport import UrllibJsonTransport

        transport = UrllibJsonTransport()
    # Unit-level compositions without an assigned data root must never create a ledger.
    if not hasattr(runtime, "data_paths"):
        return transport
    from mercado_ops.adapters.v2.transport import UrllibJsonTransport

    from commerce_ops.infrastructure.sales import MercadoSalesTransport
    from commerce_ops.infrastructure.sqlite.api_dispatch import Dispatch

    store = usage_store(runtime)
    # Injected fake transports can explicitly opt into scheduling in integration tests.
    control = (
        Dispatch(store)
        if isinstance(transport, (UrllibJsonTransport, MercadoSalesTransport))
        else None
    )
    return MeteredTransport(transport, store, module, control)
