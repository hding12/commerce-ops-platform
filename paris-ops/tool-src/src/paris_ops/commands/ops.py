"""Ops probe command — order/shipment layer probe.

Migrated from: workspace/tmp/paris_ops_probe.sh

Probes:
- GET /v1/orders
- GET /v1/orders/simple
- GET /v3/sub-orders
- GET /v2/shipments (probe only, may not be stable)
"""

from datetime import datetime, timezone
from typing import Any

from paris_ops.clients.public_api import PublicApiClient
from paris_ops.models.result import OpsStatus
from paris_ops.runtime.output import format_output, write_state_json


def register(subparsers):
    """Register ops probe subcommand."""
    parser = subparsers.add_parser("ops", help="Operations/orders commands")
    ops_sub = parser.add_subparsers(dest="ops_command")

    p = ops_sub.add_parser("probe", help="Run operations layer probe")
    p.add_argument(
        "--save",
        action="store_true",
        help="Save results to state/<store>/operations/reports/",
    )
    p.set_defaults(func=run_ops_probe)


def run_ops_probe(args) -> int:
    """Execute operations probe."""
    store = args.store
    fmt = args.format

    client = PublicApiClient(store, save_raw_dir=getattr(args, 'save_raw_dir', None))
    status = OpsStatus(store=store, timestamp=_now())

    # Authenticate
    auth_result = client.authenticate()
    if not auth_result.ok:
        status.errors.append(f"Auth failed: {auth_result.error}")
        _report(status, fmt)
        return 1

    # GET /v1/orders
    orders_result = client.list_orders(limit=10)
    if orders_result.ok and isinstance(orders_result.data, dict):
        status.orders_count = orders_result.data.get("total", 0)
    else:
        status.errors.append(f"Orders: {orders_result.error}")

    # GET /v1/orders/simple
    simple_result = client.list_orders_simple(limit=10)
    if simple_result.ok and isinstance(simple_result.data, dict):
        status.orders_simple_count = simple_result.data.get("total", 0)
    else:
        status.errors.append(f"Orders simple: {simple_result.error}")

    # GET /v3/sub-orders
    sub_result = client.list_sub_orders(limit=10)
    if sub_result.ok and isinstance(sub_result.data, dict):
        status.sub_orders_count = sub_result.data.get("total", 0)
    else:
        status.errors.append(f"Sub-orders: {sub_result.error}")

    # GET /v2/shipments (probe only)
    ship_result = client.list_shipments({"limit": "1"})
    if ship_result.ok:
        status.shipments_available = True
    else:
        status.errors.append(f"Shipments: {ship_result.error}")

    if args.save:
        write_state_json(
            store,
            _status_to_dict(status),
            "operations",
            "reports",
            filename="ops-layer.latest.json",
        )

    _report(status, fmt)
    return 0


def _status_to_dict(status: OpsStatus) -> dict[str, Any]:
    return {
        "store": status.store,
        "orders_count": status.orders_count,
        "orders_simple_count": status.orders_simple_count,
        "sub_orders_count": status.sub_orders_count,
        "shipments_available": status.shipments_available,
        "errors": status.errors,
        "timestamp": status.timestamp,
    }


def _report(status: OpsStatus, fmt: str):
    headers = ["Check", "Result"]
    rows = [
        ["Store", status.store],
        ["Orders", str(status.orders_count)],
        ["Orders (simple)", str(status.orders_simple_count)],
        ["Sub-orders", str(status.sub_orders_count)],
        ["Shipments available", "✅" if status.shipments_available else "❌"],
        ["Timestamp", status.timestamp],
    ]
    if status.errors:
        rows.append(["Errors", "; ".join(status.errors)])

    print(format_output(status, fmt, title="Ops Probe", headers=headers, rows=rows))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
