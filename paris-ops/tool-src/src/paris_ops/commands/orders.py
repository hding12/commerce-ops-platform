"""Orders commands — list and simple order queries.

Migrated from: paris_ops_probe.sh, OpenAPI knowledge

Commands:
- orders simple — GET /v1/orders/simple (lightweight cursor)
- orders list   — GET /v1/orders (full order listing)
"""

from datetime import datetime, timezone
from typing import Any

from paris_ops.clients.public_api import PublicApiClient
from paris_ops.runtime.output import format_output, write_state_json


def register(subparsers):
    """Register orders subcommands."""
    parser = subparsers.add_parser("orders", help="Order queries")
    orders_sub = parser.add_subparsers(dest="orders_command")

    # orders simple
    p = orders_sub.add_parser(
        "simple",
        help="Lightweight order cursor (GET /v1/orders/simple)",
    )
    p.add_argument("--limit", type=int, default=50, help="Max results (default: 50)")
    p.add_argument("--offset", type=int, default=0, help="Pagination offset")
    p.add_argument("--save", action="store_true", help="Save results to state")
    p.set_defaults(func=run_orders_simple)

    # orders list
    p = orders_sub.add_parser(
        "list",
        help="Full order listing (GET /v1/orders)",
    )
    p.add_argument("--limit", type=int, default=50, help="Max results (default: 50)")
    p.add_argument("--offset", type=int, default=0, help="Pagination offset")
    p.add_argument("--save", action="store_true", help="Save results to state")
    p.set_defaults(func=run_orders_list)


def run_orders_simple(args) -> int:
    """Execute orders simple query."""
    store = args.store
    fmt = args.format

    client = PublicApiClient(store, save_raw_dir=getattr(args, 'save_raw_dir', None))
    auth_result = client.authenticate()
    if not auth_result.ok:
        print(format_output({"error": f"Auth failed: {auth_result.error}"}, fmt))
        return 1

    result = client.list_orders_simple(limit=args.limit, offset=args.offset)
    if not result.ok:
        print(format_output({"error": result.error}, fmt))
        return 1

    data = result.data if isinstance(result.data, dict) else {}
    items = data.get("data", [])

    if args.save:
        write_state_json(store, data, "operations", "orders",
                         filename="simple.latest.json")

    headers = ["Order #", "Date", "Updated"]
    rows = []
    for item in items:
        rows.append([
            str(item.get("originOrderNumber", "")),
            str(item.get("originOrderDate", "")),
            str(item.get("updatedAt", "")),
        ])

    print(
        format_output(
            data,
            fmt,
            title=f"Orders Simple ({data.get('total', len(items))} total)",
            headers=headers,
            rows=rows,
        )
    )
    return 0


def run_orders_list(args) -> int:
    """Execute orders list query."""
    store = args.store
    fmt = args.format

    client = PublicApiClient(store, save_raw_dir=getattr(args, 'save_raw_dir', None))
    auth_result = client.authenticate()
    if not auth_result.ok:
        print(format_output({"error": f"Auth failed: {auth_result.error}"}, fmt))
        return 1

    result = client.list_orders(limit=args.limit, offset=args.offset)
    if not result.ok:
        print(format_output({"error": result.error}, fmt))
        return 1

    data = result.data if isinstance(result.data, dict) else {}
    items = data.get("data", [])

    if args.save:
        write_state_json(store, data, "operations", "orders",
                         filename="list.latest.json")

    headers = ["Order #", "Sub-Order", "Date", "Status"]
    rows = []
    for item in items:
        rows.append([
            str(item.get("originOrderNumber", "")),
            str(item.get("subOrderNumber", "")),
            str(item.get("originOrderDate", "")),
            str(item.get("status", {}).get("name", "")),
        ])

    print(
        format_output(
            data,
            fmt,
            title=f"Orders List ({data.get('total', len(items))} total)",
            headers=headers,
            rows=rows,
        )
    )
    return 0
