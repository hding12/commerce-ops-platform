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
    return MeteredTransport(transport, usage_store(runtime), module)
