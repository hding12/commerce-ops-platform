"""CLI argument parser and subcommand registration."""

import argparse
from paris_ops.commands import (
    store,
    ops,
    review,
    orders,
    storefront,
    stock,
    media,
    catalog,
    diagnostics,
)


def build_parser() -> argparse.ArgumentParser:
    """Build the full argument parser with all subcommands."""
    parser = argparse.ArgumentParser(
        prog="paris-ops",
        description="Paris Marketplace operational CLI tools",
    )
    parser.add_argument(
        "--store",
        required=True,
        choices=["mingzhao", "longsee"],
        help="Store key (mingzhao|longsee)",
    )
    parser.add_argument(
        "--format",
        default="table",
        choices=["json", "table", "md"],
        help="Output format (default: table)",
    )
    parser.add_argument(
        "--save-raw",
        action="store_true",
        help="Save raw request/response to state/<store>/runs/<date>/",
    )

    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # Register all command groups
    store.register(subparsers)
    ops.register(subparsers)
    review.register(subparsers)
    orders.register(subparsers)
    storefront.register(subparsers)
    stock.register(subparsers)
    media.register(subparsers)
    catalog.register(subparsers)
    diagnostics.register(subparsers)

    return parser
