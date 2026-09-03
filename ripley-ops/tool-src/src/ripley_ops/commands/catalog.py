"""Catalog metadata cache commands."""

from __future__ import annotations

from argparse import Namespace, _SubParsersAction

from ripley_ops.clients.seller_api import SellerApiClient, SellerApiError
from ripley_ops.core.catalog_cache import CatalogCacheError, cache_summary, fetch_catalog_metadata
from ripley_ops.runtime.catalog_cache import CatalogSnapshotError, save_catalog_snapshot
from ripley_ops.runtime.env import load_store_env
from ripley_ops.runtime.output import format_catalog_cache_output


def register(subparsers: _SubParsersAction) -> None:
    parser = subparsers.add_parser("catalog", help="Catalog metadata cache operations")
    catalog_subparsers = parser.add_subparsers(dest="catalog_command", help="Catalog commands")
    catalog_subparsers.required = True

    cache = catalog_subparsers.add_parser(
        "cache",
        help="Fetch and persist a complete read-only catalog metadata snapshot",
    )
    cache.set_defaults(func=run_catalog_cache_cmd)


def run_catalog_cache_cmd(args: Namespace) -> int:
    try:
        env = load_store_env(args.store, workspace_dir=args.workspace_dir)
        client = SellerApiClient(
            base_url=env["RIPLEY_API_BASE_URL"],
            api_key=env["RIPLEY_API_KEY"],
        )
        fetch = fetch_catalog_metadata(store_key=args.store, env=env, client=client)
        manifest_path = save_catalog_snapshot(
            args.store,
            fetch,
            workspace_dir=args.workspace_dir,
        )
    except (FileNotFoundError, ValueError, SellerApiError, CatalogSnapshotError) as exc:
        print(f"catalog cache failed: {exc}")
        return 1

    summary = cache_summary(fetch, manifest_path=str(manifest_path))
    print(format_catalog_cache_output(summary, args.format))
    return 0
