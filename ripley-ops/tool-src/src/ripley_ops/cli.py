"""CLI argument parser and subcommand registration."""

from __future__ import annotations

import argparse

from ripley_ops.commands import catalog, publish, store


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ripley-ops",
        description="Ripley Marketplace operational CLI tools",
    )
    parser.add_argument(
        "--store",
        required=True,
        help="Store key, for example ripley-cl",
    )
    parser.add_argument(
        "--workspace-dir",
        default=None,
        help="Optional workspace override. Defaults to ../workspace relative to tool-src.",
    )
    parser.add_argument(
        "--format",
        default="table",
        choices=["json", "table", "md"],
        help="Output format (default: table)",
    )

    subparsers = parser.add_subparsers(dest="command", help="Available commands")
    subparsers.required = True
    store.register(subparsers)
    catalog.register(subparsers)
    publish.register(subparsers)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return 1
    return int(func(args))
